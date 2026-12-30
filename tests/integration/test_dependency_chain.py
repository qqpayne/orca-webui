from hashlib import sha256
import os
import ssl
from uuid import uuid4

import httpx
import pytest

from test_systemd_stop import wait_for


def draft(client, project, title, command, fixture, dependency=None):
    def post(path, data):
        result = client.post(path, json=data)
        result.raise_for_status()
        return result.json()
    job = post('/jobs', {'project_id': project, 'title': title})
    base = '/jobs/' + job['id']
    text = f'! {command}\n# ORCA_FAKE_FIXTURE={fixture}\n'
    text += '* xyzfile 0 1 predecessor.xyz\n' if dependency else '* xyz 0 1\nH 0 0 0\n*\n'
    content = text.encode()
    digest = sha256(content).hexdigest()
    transfer = post(base + '/input/transfers', {'client_transfer_id': str(uuid4()), 'revision': job['revision'],
                                               'relative_path': 'main.inp', 'size_bytes': len(content), 'sha256': digest})
    url = base + '/input/transfers/' + transfer['transfer_id']
    client.put(url + '/chunks', content=content, headers={'Content-Type': 'application/octet-stream', 'Upload-Offset': '0', 'X-Chunk-SHA256': digest}).raise_for_status()
    complete = post(url + '/complete', {'revision': job['revision']})
    patched = client.patch(base + '/draft', json={'revision': complete['revision'], 'main_input_path': 'main.inp'})
    patched.raise_for_status()
    if dependency:
        result = client.put(base + '/dependencies', json={'revision': patched.json()['revision'], 'items': [
            {'source_job_id': dependency['id'], 'source_path': 'main.xyz', 'target_path': 'predecessor.xyz'}]})
        result.raise_for_status()
        return result.json()
    return patched.json()


@pytest.mark.skipif(os.environ.get('ORCA_TEST_DEPENDENCY_CHAIN') != '1', reason='Requires two disposable Linux agents using fixture replay')
def test_neb_frequency_irc_chain_on_two_agents():
    origin = os.environ['ORCA_TEST_ORIGIN']
    with httpx.Client(base_url=origin + '/api/v1', verify=ssl.create_default_context(cafile=os.environ['ORCA_TEST_CA_FILE']),
                      headers={'Origin': origin}, trust_env=False, timeout=15) as client:
        login = client.post('/session', json={'username': 'researcher-one', 'password': 'alice-password'})
        login.raise_for_status()
        client.headers['X-CSRF-Token'] = login.json()['csrf_token']
        nodes = client.get('/computers').json()
        assert len(nodes) == 2 and all(node['online'] for node in nodes)
        project = client.post('/projects', json={'name': f'Chain {uuid4()}'}).json()['id']
        neb = draft(client, project, 'NEB-TS', 'NEB-TS', 'neb/neb_ts_converged.out')
        freq = draft(client, project, 'FREQ', 'FREQ', 'freq/imaginary.out', neb)
        irc = draft(client, project, 'IRC', 'IRC', 'irc/complete.out', freq)
        for job, node in [(irc, nodes[0]), (freq, nodes[1]), (neb, nodes[0])]:
            response = client.post(f"/jobs/{job['id']}/submit", json={'revision': job['revision'], 'computer_id': node['id']})
            response.raise_for_status()
            if job != neb:
                assert response.json()['state'] == 'waiting_dependency'
        final = [wait_for(client, f"/jobs/{job['id']}", lambda data: data['state'] == 'succeeded', seconds=120) for job in (neb, freq, irc)]
        for previous, current in zip(final, final[1:]):
            results = client.get(f"/attempts/{previous['latest_attempt_id']}/files").json()['result_entries']
            source = next(entry for entry in results if entry['relative_path'] == 'main.xyz')
            prepared = client.get(f"/attempts/{current['latest_attempt_id']}/files").json()['prepared_input_entries']
            alias = next(entry for entry in prepared if entry['relative_path'] == 'predecessor.xyz')
            assert alias['sha256'] == source['sha256']
            assert alias['provenance']['source_attempt_uuid'] == previous['latest_attempt_id']
            downloaded = client.get(f"/attempts/{current['latest_attempt_id']}/files/{alias['id']}")
            downloaded.raise_for_status()
            assert sha256(downloaded.content).hexdigest() == source['sha256']

        if os.environ.get('ORCA_TEST_DELETE_CHAIN') == '1':
            deleted = client.request('DELETE', f"/jobs/{final[0]['id']}", json={'revision': final[0]['revision'], 'confirm': True})
            assert deleted.status_code == 204, deleted.text
            prepared = client.get(f"/attempts/{final[1]['latest_attempt_id']}/files").json()['prepared_input_entries']
            alias = next(entry for entry in prepared if entry['relative_path'] == 'predecessor.xyz')
            assert alias['provenance']['source_job_uuid'] == final[0]['id']
            assert client.get(f"/jobs/{final[1]['id']}").json()['dependencies'][0]['source_job_id'] is None
            raw = client.get(f"/attempts/{final[1]['latest_attempt_id']}/files/{alias['id']}")
            raw.raise_for_status()
            assert sha256(raw.content).hexdigest() == alias['sha256']
