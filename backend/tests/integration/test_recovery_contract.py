from datetime import datetime, timezone
from hashlib import sha256
from io import StringIO
import json
import sys
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from orca_server import admin
from orca_server.db import queue_lock
from orca_server.files.manifests import canonical_digest, result_descriptor
from orca_server.main import create_app
from orca_server.models.identity import Computer, User
from orca_server.models.jobs import UserAction
from test_draft_contract import authenticated
from test_queue_contract import queued


@pytest.mark.parametrize(('outcome', 'reason'), [
    ('interrupted', 'external_interruption'), ('failed', 'launch_error'), ('cancelled', 'user_stop'),
])
@pytest.mark.parametrize('legacy', [False, pytest.param(True, marks=pytest.mark.legacy_storage)])
def test_retry_retains_prepared_manifest_and_history(migrated, api_client, outcome, reason, legacy):
    app = create_app(migrated)
    with api_client(app) as client:
        headers = authenticated(client)
        node = client.get('/api/v1/computers').json()[0]
        job = queued(client, headers, node['id'], legacy=legacy)
        install = str(uuid4())
        auth = {'Authorization': 'Bearer token-one', 'X-Agent-Installation': install}
        payload = {'installation_id': install, 'agent_version': '0.1.0', 'configured_cores': 1,
                   'configured_memory_mib': 1024, 'observed_at': datetime.now(timezone.utc).isoformat(),
                   'boot_id': str(uuid4()), 'ready_for_assignment': True}
        url = '/api/v1/agent/poll'
        assignment = client.post(url, headers=auth, json=payload).json()['assignment']
        attempt_id = UUID(assignment['attempt_id'])
        attempt_url = f"/api/v1/agent/attempts/{attempt_id}"
        def post(path, data):
            r = client.post(attempt_url + path, headers=auth, json=data)
            assert r.status_code in (200, 201), r.text
            return r.json()
        observed = datetime.now(timezone.utc).isoformat()
        base = f"/api/v1/jobs/{job['id']}"
        terminal_seq = 1
        terminal = {'reason': reason, 'no_active_process': True}
        if outcome == 'cancelled':
            current = client.get(base).json()
            client.post(base + '/cancel', headers=headers, json={'revision': current['revision']}).raise_for_status()
            stop = client.post(url, headers=auth, json=payload).json()['stop']
            post('/events', {'seq': 1, 'kind': 'stop_applied', 'observed_at': observed,
                             'payload': {'command_id': stop['command_id'], 'no_active_process': True}})
            terminal_seq += 1
            terminal['applied_stop_command_id'] = stop['command_id']
        post('/events', {'seq': terminal_seq, 'kind': 'terminal', 'observed_at': observed, 'payload': terminal})
        entries = [{'client_transfer_id': str(uuid4()), 'kind': kind, 'relative_path': kind + '.log',
                    'size_bytes': 0, 'sha256': sha256(b'').hexdigest()} for kind in ('stdout', 'stderr')]
        digest = canonical_digest(result_descriptor(entries, []))
        post('/events', {'seq': terminal_seq + 1, 'kind': 'inventory_complete', 'observed_at': observed, 'payload': {'manifest_digest': digest}})
        manifest = post('/result-manifest', {'manifest_digest': digest, 'entries': entries, 'diagnostics': []})
        for entry in entries:
            post('/logs/' + entry['kind'] + '/seal', {'size_bytes': 0, 'sha256': entry['sha256']})
        final = {'manifest_id': manifest['manifest_id'], 'manifest_digest': digest, 'terminal_event_seq': terminal_seq}
        receipt = post('/finalize', final)
        assert receipt['outcome'] == outcome
        assert post('/finalize', final) == receipt
        assert client.post(url, headers=auth, json={**payload, 'ready_for_assignment': False, 'last_receipt_id': receipt['receipt_id']}).status_code == 200
        current = client.get(base).json()
        result = client.post(base + '/retry', headers=headers, json={'revision': current['revision']})
        assert result.status_code == 200, result.text
        assert result.json()['prepared_manifest_id'] == assignment['prepared_manifest_id']
        assert len(result.json()['attempts']) == 1
        assert client.post(base + '/retry', headers=headers, json={'revision': current['revision']}).status_code == 409
        renewed = client.post(url, headers=auth, json=payload).json()['assignment']
        assert renewed['attempt_id'] != str(attempt_id) and renewed['attempt_number'] == 2
        assert renewed['prepared_manifest_id'] == assignment['prepared_manifest_id']
        assert client.get(base).json()['attempts'][0]['state'] == outcome


def set_reconcile_input(monkeypatch, settings, computer_id, report, confirmation='yes', author='bob'):
    monkeypatch.setattr(admin, 'load_settings', lambda: settings)
    monkeypatch.setattr(sys, 'argv', ['orca_server.admin', 'reconcile', '--computer', str(computer_id), '--author', author])
    monkeypatch.setattr(sys, 'stdin', StringIO(json.dumps(report, indent=2) + f'\n\nRecovered node\n{confirmation}\n'))


def test_unknown_receipt_hold_and_interactive_rebind(migrated, api_client, monkeypatch, capsys):
    app = create_app(migrated)
    with api_client(app) as client:
        headers = authenticated(client)
        computer_id = UUID(client.get('/api/v1/computers').json()[0]['id'])
        installation = uuid4()
        body = {'installation_id': str(installation), 'agent_version': '0.1.0', 'configured_cores': 1,
                'configured_memory_mib': 1024, 'observed_at': datetime.now(timezone.utc).isoformat(),
                'boot_id': str(uuid4()), 'ready_for_assignment': True, 'last_receipt_id': str(uuid4())}
        auth = {'Authorization': 'Bearer token-one'}
        assert client.post('/api/v1/agent/poll', json=body, headers=auth).status_code == 409
        queued(client, headers, str(computer_id))
        assert client.post('/api/v1/agent/poll', json={**body, 'last_receipt_id': None}, headers=auth).json()['assignment'] is None
        new_installation = uuid4()
        report = {'installation_id': str(new_installation), 'computer_id': None, 'authorization_id': None,
                  'active_attempt_id': None, 'active_unit': False, 'active_units': [], 'last_receipt_id': body['last_receipt_id']}
        set_reconcile_input(monkeypatch, migrated, computer_id, report, author='unknown')
        with pytest.raises(SystemExit):
            admin.main()
        assert 'unknown_author' in capsys.readouterr().err

        set_reconcile_input(monkeypatch, migrated, computer_id, report)
        with pytest.raises(SystemExit):
            admin.main()
        assert 'unknown_receipt' in capsys.readouterr().err

        report['last_receipt_id'] = None
        set_reconcile_input(monkeypatch, migrated, computer_id, report, confirmation='no')
        admin.main()
        assert 'Reconciliation cancelled' in capsys.readouterr().out

        def change_queue_during_confirmation(prompt=''):
            if prompt.startswith('Apply'):
                with app.state.sessions.begin() as db:
                    queue_lock(db)
                    db.get(Computer, computer_id).queue_revision += 1
            return read_input(prompt)

        set_reconcile_input(monkeypatch, migrated, computer_id, report)
        read_input = input
        with monkeypatch.context() as context:
            context.setattr('builtins.input', change_queue_during_confirmation)
            with pytest.raises(SystemExit):
                admin.main()
        assert 'reconciliation_conflict' in capsys.readouterr().err
        with app.state.sessions.begin() as db:
            assert db.get(Computer, computer_id).reconciliation_required
            assert db.scalar(select(UserAction).where(UserAction.action == 'reconcile')) is None

        set_reconcile_input(monkeypatch, migrated, computer_id, report)
        admin.main()
        output = capsys.readouterr().out
        assert f'Bind installation {new_installation}' in output
        assert 'Reconciliation applied' in output
        result = client.post('/api/v1/agent/poll', json={**body, 'installation_id': str(new_installation), 'last_receipt_id': None}, headers=auth)
        assert result.status_code == 200 and result.json()['assignment']
        with app.state.sessions.begin() as db:
            assert db.get(Computer, computer_id).installation_id == new_installation
            entry = db.scalars(select(UserAction).where(UserAction.action == 'reconcile')).one()
            assert entry.actor_id == db.scalar(select(User.id).where(User.username == 'bob'))
            assert entry.details['reason'] == 'Recovered node'


def test_reservation_and_reconciliation_survive_app_restart(migrated, api_client, monkeypatch, capsys):
    installation = uuid4()
    auth = {'Authorization': 'Bearer token-one'}
    body = {'installation_id': str(installation), 'agent_version': '0.1.0', 'configured_cores': 1,
            'configured_memory_mib': 1024, 'observed_at': datetime.now(timezone.utc).isoformat(),
            'boot_id': str(uuid4()), 'ready_for_assignment': True}
    app = create_app(migrated)
    with api_client(app) as client:
        headers = authenticated(client)
        node = UUID(client.get('/api/v1/computers').json()[0]['id'])
        job = queued(client, headers, str(node))
        assignment = client.post('/api/v1/agent/poll', headers=auth, json=body).json()['assignment']
        attempt = UUID(assignment['attempt_id'])
        client.post(f'/api/v1/agent/attempts/{attempt}/accept', headers={**auth, 'X-Agent-Installation': str(installation)},
                    json={'manifest_id': assignment['prepared_manifest_id'], 'digest': assignment['manifest_digest']}).raise_for_status()
        assert client.post('/api/v1/agent/poll', headers=auth, json=body).status_code == 409
    restarted = create_app(migrated)
    with api_client(restarted) as client:
        authenticated(client)
        snapshot = client.get(f'/api/v1/computers/{node}').json()
        assert snapshot['reconciliation_required'] and snapshot['active_job']['attempt_id'] == str(attempt)
        report = {'installation_id': str(installation), 'computer_id': str(node), 'authorization_id': None,
                  'active_attempt_id': None, 'active_unit': False, 'active_units': [], 'last_receipt_id': None}
        set_reconcile_input(monkeypatch, migrated, node, report)
        with pytest.raises(SystemExit):
            admin.main()
        assert 'unsafe_resume' in capsys.readouterr().err

        report['active_attempt_id'] = str(attempt)
        set_reconcile_input(monkeypatch, migrated, node, report)
        admin.main()
        assert f'Resume exchange for attempt {attempt}' in capsys.readouterr().out
        recovered = client.post('/api/v1/agent/poll', headers=auth, json={**body, 'local_attempt_id': str(attempt), 'ready_for_assignment': False})
        assert recovered.status_code == 200
        assert recovered.json()['assignment']['attempt_id'] == str(attempt)
        assert client.get(f"/api/v1/jobs/{job['id']}").json()['latest_attempt_id'] == str(attempt)
