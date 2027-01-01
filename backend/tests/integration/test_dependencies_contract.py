from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest

from orca_server.main import create_app
from orca_server.files.manifests import canonical_digest, result_descriptor
from test_draft_contract import authenticated, begin, chunk, create_draft
from test_queue_contract import queued


def draft_input(client, headers, content, path='main.inp', *, legacy=False):
    job = create_draft(client, headers, legacy=legacy)
    transfer = begin(client, headers, job, path, content)
    chunk(client, headers, transfer, content, 0).raise_for_status()
    complete = client.post(transfer + '/complete', headers=headers, json={'revision': job['revision']}).json()
    response = client.patch(f"/api/v1/jobs/{job['id']}/draft", headers=headers,
                            json={'revision': complete['revision'], 'main_input_path': path})
    response.raise_for_status()
    return response.json()


@pytest.mark.parametrize('scf_evidence', [True, False])
def test_dependency_target_alias_cycle_and_ready_after_source_receipt(migrated, api_client, scf_evidence):
    app = create_app(migrated)
    with api_client(app) as client:
        headers = authenticated(client)
        one, two = client.get('/api/v1/computers').json()
        source = queued(client, headers, one['id'])
        target = draft_input(client, headers, b'! SP\n* xyzfile 0 1 geometry.xyz\n')
        base = f"/api/v1/jobs/{target['id']}"
        item = {'source_job_id': source['id'], 'source_path': 'result.xyz', 'target_path': 'geometry.xyz'}
        for path in ('../../escape.xyz', 'main.inp', 'sub/geometry.xyz'):
            response = client.put(base + '/dependencies', headers=headers, json={'revision': target['revision'], 'items': [{**item, 'target_path': path}]})
            assert response.status_code == 422
        response = client.put(base + '/dependencies', headers=headers, json={'revision': target['revision'], 'items': [item]})
        assert response.status_code == 200, response.text
        target = response.json()
        assert target['dependencies'][0]['canonical_target_path'] == 'geometry.xyz'
        submitted = client.post(base + '/submit', headers=headers, json={'revision': target['revision'], 'computer_id': two['id']})
        assert submitted.status_code == 200, submitted.text
        assert submitted.json()['state'] == 'waiting_dependency'
        independent = queued(client, headers, two['id'])
        installs = [str(uuid4()), str(uuid4())]
        def poll(index, ready=True, **extra):
            auth = {'Authorization': f'Bearer token-{["one", "two"][index]}', 'X-Agent-Installation': installs[index]}
            payload = {'installation_id': installs[index], 'agent_version': '0.1.0', 'configured_cores': 1,
                       'configured_memory_mib': 512, 'observed_at': datetime.now(timezone.utc).isoformat(),
                       'boot_id': str(uuid4()), 'ready_for_assignment': ready, **extra}
            response = client.post('/api/v1/agent/poll', headers=auth, json=payload)
            response.raise_for_status()
            return auth, response.json()
        _, result = poll(1)
        assert result['assignment']['job_id'] == independent['id']
        auth, result = poll(0)
        assignment = result['assignment']
        attempt = '/api/v1/agent/attempts/' + assignment['attempt_id']
        def post(path, data):
            result = client.post(attempt + path, headers=auth, json=data)
            assert result.status_code in (200, 201), result.text
            return result.json()
        post('/events', {'seq': 1, 'kind': 'terminal', 'observed_at': datetime.now(timezone.utc).isoformat(),
                         'payload': {'reason': 'exited', 'exit_code': 0, 'no_active_process': True}})
        fixture = Path(__file__).resolve().parents[3] / 'tests/fixtures/orca/scf/converged.out'
        stdout = (fixture.read_bytes().replace(b'Program Version 6.1.1', b'Program Version 9.9.9')
                  if scf_evidence else b'Program Version 9.9.9\nORCA TERMINATED NORMALLY\n')
        files = [('work_file', 'result.xyz', b'1\ngeometry\nH 0 0 0\n'), ('stdout', 'stdout.log', stdout),
                 ('stderr', 'stderr.log', b'')]
        declared = [{'client_transfer_id': str(uuid4()), 'kind': kind, 'relative_path': path, 'size_bytes': len(data), 'sha256': sha256(data).hexdigest()} for kind, path, data in files]
        digest = canonical_digest(result_descriptor(declared, []))
        post('/events', {'seq': 2, 'kind': 'inventory_complete', 'observed_at': datetime.now(timezone.utc).isoformat(), 'payload': {'manifest_digest': digest}})
        manifest = post('/result-manifest', {'manifest_digest': digest, 'entries': declared, 'diagnostics': []})
        transfers = {item['client_transfer_id']: item['transfer_id'] for item in manifest['transfers']}
        for entry, (kind, _, data) in zip(declared, files):
            if kind == 'work_file':
                url = '/transfers/' + transfers[entry['client_transfer_id']]
                chunk(client, auth, attempt + url, data, 0).raise_for_status()
                post(url + '/complete', None)
            else:
                url = '/logs/' + kind
                if data:
                    chunk(client, auth, attempt + url, data, 0).raise_for_status()
                post(url + '/seal', {'size_bytes': len(data), 'sha256': entry['sha256']})
        receipt = post('/finalize', {'manifest_id': manifest['manifest_id'], 'manifest_digest': digest, 'terminal_event_seq': 1})
        if not scf_evidence:
            assert receipt['technical_status'] == 'succeeded'
            assert receipt['outcome'] == 'failed'
            assert next(check for check in receipt['checks'] if check['key'] == 'scf')['status'] == 'not_run'
            blocked = client.get(base).json()
            assert blocked['state'] == 'blocked' and blocked['block_reason']['code'] == 'source_failed'
            return
        assert receipt['outcome'] == 'succeeded'
        assert client.get(base).json()['state'] == 'queued'
        from uuid import UUID
        from orca_server.files.volume import open_volume
        from orca_server.files.tree import scan_tree
        from orca_server.jobs.dependencies import tree_dependents

        root = migrated.server.file_root
        index = scan_tree(root, open_volume(root).id)
        assert UUID(target['id']) in {item.id for item in tree_dependents(index, {UUID(source['id'])})}
        assert (root / index.get(UUID(target['id'])).path / "geometry.xyz").exists() is False
        missing = draft_input(client, headers, b'! SP\n* xyzfile 0 1 alias.xyz\n')
        missing_base = f"/api/v1/jobs/{missing['id']}"
        linked = client.put(missing_base + '/dependencies', headers=headers, json={'revision': missing['revision'], 'items': [
            {'source_job_id': source['id'], 'source_path': 'missing.xyz', 'target_path': 'alias.xyz'}]}).json()
        blocked = client.post(missing_base + '/submit', headers=headers, json={'revision': linked['revision'], 'computer_id': two['id']}).json()
        assert blocked['state'] == 'blocked' and blocked['block_reason']['code'] == 'source_file_missing'
        assert client.put(base + '/dependencies', headers=headers, json={'revision': target['revision'], 'items': []}).status_code == 409


def test_concurrent_cycle_rejected(migrated, api_client):
    with api_client(create_app(migrated)) as client:
        headers = authenticated(client)
        a = draft_input(client, headers, b'! SP\n')
        b = draft_input(client, headers, b'! SP\n')
        def link(pair):
            target, source = pair
            return client.put(f"/api/v1/jobs/{target['id']}/dependencies", headers=headers, json={
                'revision': target['revision'], 'items': [{'source_job_id': source['id'], 'source_path': 'source.xyz', 'target_path': 'alias.xyz'}],
            }).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = sorted(pool.map(link, [(a, b), (b, a)]))
        assert statuses == [200, 422]


@pytest.mark.parametrize('legacy', [False, pytest.param(True, marks=pytest.mark.legacy_storage)])
def test_cancelled_source_blocks_waiting_dependency_until_retry(migrated, api_client, legacy):
    with api_client(create_app(migrated)) as client:
        headers = authenticated(client)
        node = client.get('/api/v1/computers').json()[0]
        source = queued(client, headers, node['id'], legacy=legacy)
        target = draft_input(client, headers, b'! SP\n* xyzfile 0 1 alias.xyz\n', legacy=legacy)
        base = f"/api/v1/jobs/{target['id']}"
        linked = client.put(base + '/dependencies', headers=headers, json={'revision': target['revision'], 'items': [
            {'source_job_id': source['id'], 'source_path': 'geometry.xyz', 'target_path': 'alias.xyz'}]}).json()
        response = client.post(base + '/submit', headers=headers, json={'revision': linked['revision'], 'computer_id': node['id']})
        response.raise_for_status()
        assert response.json()['state'] == 'waiting_dependency'
        source_base = f"/api/v1/jobs/{source['id']}"
        cancelled_source = client.post(source_base + '/cancel', headers=headers, json={'revision': source['revision']})
        cancelled_source.raise_for_status()
        blocked = client.get(base).json()
        assert blocked['state'] == 'blocked' and blocked['block_reason']['code'] == 'source_cancelled'

        cancelled_target = client.post(base + '/cancel', headers=headers, json={'revision': blocked['revision']})
        cancelled_target.raise_for_status()
        retried_target = client.post(base + '/retry', headers=headers, json={'revision': cancelled_target.json()['revision']})
        retried_target.raise_for_status()
        assert retried_target.json()['state'] == 'blocked'
        assert retried_target.json()['block_reason']['code'] == 'source_cancelled'
        assert retried_target.json()['frozen_manifest_id'] == blocked['frozen_manifest_id']
        assert retried_target.json()['attempts'] == []

        retried_source = client.post(source_base + '/retry', headers=headers, json={'revision': cancelled_source.json()['revision']})
        retried_source.raise_for_status()
        assert retried_source.json()['state'] == 'queued'
        assert client.get(base).json()['state'] == 'waiting_dependency'
