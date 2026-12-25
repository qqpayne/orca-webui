from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import select

from orca_server.main import create_app
from orca_server.models.jobs import UserAction
from test_draft_contract import authenticated, begin, chunk, create_draft


def queued(client, headers, computer_id, *, legacy=False):
    job = create_draft(client, headers, legacy=legacy)
    data = b'! SP\n* xyz 0 1\nH 0 0 0\n*\n'
    transfer = begin(client, headers, job, 'main.inp', data)
    assert chunk(client, headers, transfer, data, 0).status_code == 200
    completed = client.post(transfer + '/complete', headers=headers, json={'revision': job['revision']}).json()
    base = f"/api/v1/jobs/{job['id']}"
    job = client.patch(base + '/draft', headers=headers, json={
        'revision': completed['revision'], 'main_input_path': 'main.inp', 'computer_id': computer_id,
    }).json()
    response = client.post(base + '/submit', headers=headers, json={'revision': job['revision'], 'computer_id': computer_id})
    assert response.status_code == 200, response.text
    return response.json()


def test_queue_order_move_pause_cancel_and_concurrent_poll(migrated, api_client):
    app = create_app(migrated)
    with api_client(app) as client:
        headers = authenticated(client)
        one, two = client.get('/api/v1/computers').json()
        first = queued(client, headers, one['id'])
        second = queued(client, headers, one['id'])
        third = queued(client, headers, two['id'])
        url = f"/api/v1/computers/{one['id']}/queue"
        other = f"/api/v1/computers/{two['id']}/queue"
        queue = client.get(url).json()
        assert [row['id'] for row in queue['waiting']] == [first['id'], second['id']]
        data = {'queue_revision': queue['queue_revision'], 'job_ids': [second['id'], first['id']]}
        assert client.put(url + '/order', headers=headers, json={**data, 'job_ids': [first['id']]*2}).status_code == 409
        result = client.put(url + '/order', headers=headers, json=data)
        assert result.status_code == 200, result.text
        assert [row['id'] for row in result.json()['waiting']] == data['job_ids']
        assert client.put(url + '/order', headers=headers, json=data).status_code == 409
        queue = result.json()
        moved = client.post(f"/api/v1/jobs/{first['id']}/move", headers=headers, json={
            'revision': queue['waiting'][1]['revision'], 'from_queue_revision': queue['queue_revision'],
            'to_queue_revision': client.get(other).json()['queue_revision'], 'computer_id': two['id'], 'position': 1,
        })
        assert moved.status_code == 200, moved.text
        assert moved.json()['job']['frozen_manifest_id'] == first['frozen_manifest_id']
        assert [row['id'] for row in moved.json()['to_queue']['waiting']] == [first['id'], third['id']]
        queue = moved.json()['from_queue']
        pause = client.put(url + '/pause', headers=headers, json={'queue_revision': queue['queue_revision'], 'paused': True}).json()
        install = str(uuid4())
        auth = {'Authorization': 'Bearer token-one', 'X-Agent-Installation': install}
        payload = {'installation_id': install, 'agent_version': '0.1.0', 'configured_cores': 2,
                   'configured_memory_mib': 1024, 'observed_at': datetime.now(timezone.utc).isoformat(),
                   'boot_id': str(uuid4()), 'ready_for_assignment': True}
        poll = '/api/v1/agent/poll'
        assert client.post(poll, headers=auth, json=payload).json()['assignment'] is None
        client.put(url + '/pause', headers=headers, json={'queue_revision': pause['queue_revision'], 'paused': False}).raise_for_status()
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: client.post(poll, headers=auth, json=payload), range(2)))
        assignments = [r.json()['assignment'] for r in responses]
        assert assignments[0] == assignments[1] and assignments[0]['job_id'] == second['id']
        attempt = assignments[0]
        current = client.get(f"/api/v1/jobs/{second['id']}").json()
        cancel = f"/api/v1/jobs/{second['id']}/cancel"
        result = client.post(cancel, headers=headers, json={'revision': current['revision']})
        assert result.status_code == 200 and result.json()['stop_pending']
        assert client.post(cancel, headers=headers, json={'revision': current['revision']}).json() == result.json()
        status = client.post(poll, headers=auth, json=payload).json()
        assert status['assignment']['attempt_id'] == attempt['attempt_id']
        assert status['stop']['attempt_id'] == attempt['attempt_id']
        base = f"/api/v1/agent/attempts/{attempt['attempt_id']}"
        client.post(base + '/accept', headers=auth, json={'manifest_id': attempt['prepared_manifest_id'], 'digest': attempt['manifest_digest']}).raise_for_status()
        denied = client.post(base + '/authorize-launch', headers=auth, json={
            'manifest_digest': attempt['manifest_digest'], 'executed_input_sha256': '0'*64, 'orca_version': '6.1.1',
            'nprocs': 2, 'memory_budget_mib': 1024, 'maxcore_mib': 384,
        }).json()
        assert not denied['authorized'] and denied['stop'] == status['stop']
        observed = datetime.now(timezone.utc).isoformat()
        proof = {'seq': 1, 'kind': 'stop_applied', 'observed_at': observed,
                 'payload': {'command_id': status['stop']['command_id'], 'no_active_process': True}}
        assert client.post(base + '/events', headers=auth, json={**proof, 'payload': {**proof['payload'], 'no_active_process': False}}).status_code == 409
        applied = client.post(base + '/events', headers=auth, json=proof)
        assert applied.status_code == 200
        assert client.post(base + '/events', headers=auth, json=proof).json() == applied.json()
        terminal = {'seq': 2, 'kind': 'terminal', 'observed_at': observed,
                    'payload': {'reason': 'user_stop', 'no_active_process': True, 'applied_stop_command_id': status['stop']['command_id']}}
        assert client.post(base + '/events', headers=auth, json=terminal).status_code == 200
        assert client.get(url).json()['active_attempt']['state'] == 'uploading'
        assert client.post(poll, headers=auth, json={**payload, 'local_attempt_id': attempt['attempt_id']}).json()['assignment']['attempt_id'] == attempt['attempt_id']
        cancel_waiting = client.post(f"/api/v1/jobs/{third['id']}/cancel", headers=headers,
                                     json={'revision': client.get(f"/api/v1/jobs/{third['id']}").json()['revision']})
        assert cancel_waiting.json()['state'] == 'cancelled'
        assert [row['queue_position'] for row in client.get(other).json()['waiting']] == [1]
        from orca_server.files.metadata import JobRecord
        from orca_server.files.tree import scan_tree

        index = scan_tree(migrated.server.file_root, app.state.volume_id)
        actions = [item.action for entry in index.entries.values() if isinstance(entry.record, JobRecord)
                   for item in entry.record.history]
        assert actions.count('stop_requested') == 1 and 'move' in actions and 'cancel' in actions
