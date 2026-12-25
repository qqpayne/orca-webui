"""Exercise real agent services with the synthetic, controllable ORCA executable.

Run against a disposable HTTPS server and two Linux agents configured to use
fake_orca.py. Optional container names enable direct systemd/cgroup verification.
"""
from hashlib import sha256
import os
import ssl
import subprocess
import time
from uuid import uuid4

import httpx
import pytest

from conftest import systemd_targets


def wait_for(client, path, predicate, seconds=90):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        response = client.get(path)
        response.raise_for_status()
        data = response.json()
        if predicate(data):
            return data
        time.sleep(0.5)
    pytest.fail(f'Timed out waiting for {path}, last state: {data.get("state")}')


def submit(client, project, computer, delay):
    def post(path, data):
        result = client.post(path, json=data)
        result.raise_for_status()
        return result.json()

    job = post('/jobs', {'project_id': project, 'title': f'Stop test {uuid4()}'})
    base = '/jobs/' + job['id']
    content = f'! SP\n* xyz 0 1\nH 0 0 0\n*\n# ORCA_FAKE_DELAY={delay}\n'.encode()
    digest = sha256(content).hexdigest()
    transfer = post(base + '/input/transfers', {'client_transfer_id': str(uuid4()), 'revision': job['revision'],
                                               'relative_path': 'test.inp', 'size_bytes': len(content), 'sha256': digest})
    url = base + '/input/transfers/' + transfer['transfer_id']
    client.put(url + '/chunks', content=content, headers={'Content-Type': 'application/octet-stream',
               'Upload-Offset': '0', 'X-Chunk-SHA256': digest}).raise_for_status()
    completed = post(url + '/complete', {'revision': job['revision']})
    result = client.patch(base + '/draft', json={'revision': completed['revision'], 'main_input_path': 'test.inp', 'computer_id': computer})
    result.raise_for_status()
    post(base + '/submit', {'revision': result.json()['revision'], 'computer_id': computer})
    return base


@pytest.mark.skipif(os.environ.get('ORCA_TEST_SYSTEMD_STOP') != '1', reason='Requires disposable server and two Linux systemd agents')
def test_stop_running_attempt_preserves_other_computer_and_saves_results():
    origin = os.environ['ORCA_TEST_ORIGIN']
    with httpx.Client(base_url=origin + '/api/v1', verify=ssl.create_default_context(cafile=os.environ.get('ORCA_TEST_CA_FILE')),
                      headers={'Origin': origin}, timeout=15, trust_env=False) as client:
        response = client.post('/session', json={'username': os.environ.get('ORCA_TEST_USERNAME', 'researcher-one'),
                                                'password': os.environ.get('ORCA_TEST_PASSWORD', 'alice-password')})
        response.raise_for_status()
        client.headers['X-CSRF-Token'] = response.json()['csrf_token']
        nodes = client.get('/computers').json()
        assert len(nodes) == 2 and all(node['online'] for node in nodes)
        response = client.post('/projects', json={'name': f'Systemd stop {uuid4()}'})
        response.raise_for_status()
        project = response.json()['id']
        first = submit(client, project, nodes[0]['id'], 60)
        second = submit(client, project, nodes[1]['id'], 60)
        first_running = wait_for(client, first, lambda job: job['state'] == 'running')
        second_running = wait_for(client, second, lambda job: job['state'] == 'running')
        stopped = client.post(first + '/cancel', json={'revision': first_running['revision']})
        stopped.raise_for_status()
        assert stopped.json()['stop_pending']
        replay = client.post(first + '/cancel', json={'revision': first_running['revision']})
        assert replay.status_code == 200
        cancelled = wait_for(client, first, lambda job: job['state'] == 'cancelled')
        assert cancelled['latest_attempt_id'] == first_running['latest_attempt_id']
        assert not cancelled['stop_pending']
        other = client.get(second).json()
        assert other['state'] == 'running' and not other['stop_pending']
        assert other['latest_attempt_id'] == second_running['latest_attempt_id']
        client.post(second + '/cancel', json={'revision': other['revision']}).raise_for_status()
        finished = wait_for(client, second, lambda job: job['state'] == 'cancelled')
        next_job = submit(client, project, nodes[1]['id'], 0)
        wait_for(client, next_job, lambda job: job['state'] == 'succeeded')
        files = client.get(f"/attempts/{cancelled['latest_attempt_id']}/files").json()['result_entries']
        assert {file['kind'] for file in files} >= {'stdout', 'stderr', 'executed_input'}
        for file in files:
            response = client.get(f"/attempts/{cancelled['latest_attempt_id']}/files/{file['id']}")
            response.raise_for_status()
            assert sha256(response.content).hexdigest() == file['sha256']
        for container, job in zip(systemd_targets(), [cancelled, finished]):
            unit = f"orca-attempt@{job['latest_attempt_id']}.service"
            result = subprocess.run([*container, 'systemctl', 'show', unit, '--property=ActiveState', '--value'],
                                    capture_output=True, text=True, check=True)
            assert result.stdout.strip() in {'inactive', 'failed'}
