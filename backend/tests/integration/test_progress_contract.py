from base64 import b64decode
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from orca_server.main import create_app
from test_draft_contract import authenticated, chunk
from test_queue_contract import queued


def test_progress_replays_partial_line_and_preserves_the_tree_on_restart(migrated, api_client):
    app = create_app(migrated)
    stdout = (Path(__file__).resolve().parents[3] / "tests/fixtures/orca/opt/unconverged.out").read_bytes()
    split = stdout.index(b"-74.9639761561221292") + 5
    prefix, suffix = stdout[:split], stdout[split:]
    with api_client(app) as client:
        headers = authenticated(client)
        node = client.get('/api/v1/computers').json()[0]
        queued(client, headers, node['id'])
        installation = str(uuid4())
        auth = {'Authorization': 'Bearer token-one', 'X-Agent-Installation': installation}
        poll = client.post('/api/v1/agent/poll', headers=auth, json={'installation_id': installation, 'agent_version': '0.1.0',
            'configured_cores': 1, 'configured_memory_mib': 512, 'observed_at': datetime.now(timezone.utc).isoformat(),
            'boot_id': str(uuid4()), 'ready_for_assignment': True})
        poll.raise_for_status()
        attempt = poll.json()['assignment']['attempt_id']
        log_url = f'/api/v1/agent/attempts/{attempt}/logs/stdout'
        progress_url = f'/api/v1/attempts/{attempt}/progress'
        chunk(client, auth, log_url, prefix, 0).raise_for_status()
        progress = client.get(progress_url).json()
        opt, = progress['tree']['children']
        first, second = (cycle['children'][0]['id'] for cycle in opt['children'])
        assert progress['active_node_id'] == second
        assert progress['block']['charts'] == []
    with api_client(create_app(migrated)) as client:
        authenticated(client)
        chunk(client, auth, log_url, suffix, len(prefix)).raise_for_status()
        for node_id, energy in [(first, -74.8966506619457135), (second, -74.9639761561221292)]:
            response = client.get(progress_url, params={'node_id': node_id})
            response.raise_for_status()
            block = response.json()['block']
            assert block['id'] == node_id
            assert block['charts'][0]['series'][0]['data'][0] == [1, energy]
        logs = client.get(f'/api/v1/attempts/{attempt}/logs/stdout?offset=3&limit_bytes=5').json()
        assert b64decode(logs['data_base64']) == stdout[3:8]
        assert logs['next_offset'] == 8
