from datetime import datetime, timezone
from hashlib import sha256
from uuid import UUID, uuid4

import pytest

from orca_server.files.manifests import canonical_digest, result_descriptor
from orca_server.files.storage import Storage
from orca_server.main import create_app
from orca_server.models.attempts import AttemptReceipt
from orca_server.models.storage import FileBlob
from orca_server.models.jobs import ManifestEntry, Manifest
from sqlalchemy import select
from test_draft_contract import authenticated, chunk
from test_queue_contract import queued
from test_dependencies_contract import draft_input


pytestmark = pytest.mark.legacy_storage

def test_deleted_job_receipt_retained_until_ack_and_gc(migrated, api_client):
    app = create_app(migrated)
    with api_client(app) as client:
        headers = authenticated(client)
        one = client.get('/api/v1/computers').json()[0]
        job = queued(client, headers, one['id'], legacy=True)
        installation = str(uuid4())
        auth = {'Authorization': 'Bearer token-one', 'X-Agent-Installation': installation}
        body = {'installation_id': installation, 'agent_version': '0.1.0', 'configured_cores': 1,
                'configured_memory_mib': 512, 'observed_at': datetime.now(timezone.utc).isoformat(),
                'boot_id': str(uuid4()), 'ready_for_assignment': True}
        assignment = client.post('/api/v1/agent/poll', headers=auth, json=body).json()['assignment']
        attempt = '/api/v1/agent/attempts/' + assignment['attempt_id']
        def post(path, data):
            response = client.post(attempt + path, headers=auth, json=data)
            assert response.status_code in (200, 201), response.text
            return response.json()
        observed = datetime.now(timezone.utc).isoformat()
        post('/events', {'seq': 1, 'kind': 'terminal', 'observed_at': observed,
                         'payload': {'reason': 'external_interruption', 'no_active_process': True}})
        declared = [{'client_transfer_id': str(uuid4()), 'kind': kind, 'relative_path': kind + '.log',
                     'size_bytes': 0, 'sha256': sha256(b'').hexdigest()} for kind in ('stdout', 'stderr')]
        digest = canonical_digest(result_descriptor(declared, []))
        post('/events', {'seq': 2, 'kind': 'inventory_complete', 'observed_at': observed, 'payload': {'manifest_digest': digest}})
        manifest = post('/result-manifest', {'manifest_digest': digest, 'entries': declared, 'diagnostics': []})
        for entry in declared:
            post('/logs/' + entry['kind'] + '/seal', {'size_bytes': 0, 'sha256': entry['sha256']})
        final = {'manifest_id': manifest['manifest_id'], 'manifest_digest': digest, 'terminal_event_seq': 1}
        receipt = post('/finalize', final)
        other = draft_input(client, headers, b'! SP\n', legacy=True)
        other_url = f"/api/v1/jobs/{other['id']}"
        client.put(other_url + '/dependencies', headers=headers, json={'revision': other['revision'], 'items': [
            {'source_job_id': job['id'], 'source_path': 'result.xyz', 'target_path': 'alias.xyz'}]}).raise_for_status()
        base = f"/api/v1/jobs/{job['id']}"
        current = client.get(base).json()
        blocked = client.request('DELETE', base, headers=headers, json={'revision': current['revision'], 'confirm': True})
        assert blocked.status_code == 409 and other['id'] in blocked.json()['details']['blocking_job_ids']
        linked = client.get(other_url).json()
        client.put(other_url + '/dependencies', headers=headers, json={'revision': linked['revision'], 'items': []}).raise_for_status()
        with app.state.sessions.begin() as db:
            ids = set(db.scalars(select(ManifestEntry.blob_id).join(Manifest).where(Manifest.job_id == UUID(job['id']))))
        assert ids
        assert client.request('DELETE', base, headers=headers, json={'revision': current['revision'], 'confirm': True}).status_code == 204
        storage = Storage(migrated.server.file_root)
        with app.state.sessions.begin() as db:
            assert all(db.get(FileBlob, blob_id) is None for blob_id in ids)
        assert all(not storage.blob_path(blob_id).exists() for blob_id in ids)
        assert client.get(attempt + '/receipt', headers=auth).json() == receipt
        assert post('/finalize', final) == receipt
        response = client.post('/api/v1/agent/poll', headers=auth, json={**body, 'ready_for_assignment': False, 'last_receipt_id': receipt['receipt_id']})
        response.raise_for_status()
        compact = client.get(attempt + '/receipt', headers=auth)
        assert compact.status_code == 410 and compact.json()['details']['receipt_digest'] == receipt['receipt_digest']
        assert client.post(attempt + '/finalize', headers=auth, json=final).status_code == 410
        with app.state.sessions.begin() as db:
            row = db.get(AttemptReceipt, UUID(receipt['receipt_id']))
            assert row.file_descriptors is None and row.acknowledged_at is not None


def test_recovery_finishes_deleting_marker_after_crash(migrated, api_client):
    from orca_server.files.paths import storage_key
    app = create_app(migrated)
    storage = Storage(migrated.server.file_root)
    blob_id = uuid4()
    with api_client(app):
        storage.seal(blob_id, 0, sha256(b'').hexdigest())
        with app.state.sessions.begin() as db:
            db.add(FileBlob(id=blob_id, storage_key=storage_key(blob_id), size_bytes=0,
                            sha256=sha256(b'').hexdigest(), state='deleting'))
    restarted = create_app(migrated)
    with api_client(restarted) as client:
        assert client.get('/api/v1/health/ready').status_code == 200
        with restarted.state.sessions.begin() as db:
            assert db.get(FileBlob, blob_id) is None
        assert not storage.blob_path(blob_id).exists()
