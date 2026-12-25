"""Checks the protected agent filesystem and narrow systemd command handling."""
import json
import os
import ssl
import subprocess
from uuid import uuid4

import httpx
import pytest

from conftest import systemd_targets

from test_dependency_chain import draft
from test_systemd_stop import wait_for


@pytest.mark.skipif(os.environ.get('ORCA_TEST_SYSTEMD_ISOLATION') != '1', reason='Requires disposable Linux agents and synthetic isolation probe')
def test_execution_cannot_access_protected_agent_files():
    origin = os.environ['ORCA_TEST_ORIGIN']
    with httpx.Client(base_url=origin + '/api/v1', verify=ssl.create_default_context(cafile=os.environ['ORCA_TEST_CA_FILE']),
                      headers={'Origin': origin}, trust_env=False, timeout=15) as client:
        login = client.post('/session', json={'username': 'researcher-one', 'password': 'alice-password'})
        login.raise_for_status()
        client.headers['X-CSRF-Token'] = login.json()['csrf_token']
        node = client.get('/computers').json()[0]
        project = client.post('/projects', json={'name': f'Isolation {uuid4()}'}).json()['id']
        job = draft(client, project, 'Isolation', 'SP\n# ORCA_FAKE_MODE=isolation', 'scf/converged.out')
        path = f"/jobs/{job['id']}"
        client.post(path + '/submit', json={'revision': job['revision'], 'computer_id': node['id']}).raise_for_status()
        done = wait_for(client, path, lambda data: data['state'] == 'succeeded', seconds=120)
        attempt = done['latest_attempt_id']
        files = client.get(f'/attempts/{attempt}/files').json()['result_entries']
        probe = next(entry for entry in files if entry['relative_path'].endswith('.isolation.json'))
        response = client.get(f"/attempts/{attempt}/files/{probe['id']}")
        response.raise_for_status()
        assert all(response.json().values()), response.json()
        containers = systemd_targets()
        if containers:
            # The sudo rule admits only the validated UUID attempt helper operations.
            result = subprocess.run([*containers[0], 'runuser', '-u', 'orca-agent', '--', 'sudo', '-n',
                                     '/usr/bin/systemctl', 'stop', 'dbus.service'], capture_output=True)
            assert result.returncode != 0
            result = subprocess.run([*containers[0], 'runuser', '-u', 'orca-agent', '--', 'sudo', '-n',
                                     '/opt/orca-agent/.venv/bin/python', '-I', '-m', 'orca_agent.runner', 'control', 'stop', 'not-a-uuid'], capture_output=True)
            assert result.returncode != 0
