import os
from contextlib import contextmanager
from pathlib import Path
import ssl
import subprocess
from uuid import uuid4

import httpx
import pytest

from test_dependency_chain import draft as dependency_draft
from test_systemd_stop import submit, wait_for

ROOT = Path(__file__).resolve().parents[2]
BACKUP = ROOT / 'deploy/backup/backup.sh'


def command(path, *args, env=None, check=True):
    return subprocess.run([str(path), *args], cwd=ROOT, env=env, check=check, capture_output=True, text=True)


@contextmanager
def browser(origin, ca):
    client = httpx.Client(base_url=origin + '/api/v1', verify=ssl.create_default_context(cafile=ca),
                          headers={'Origin': origin}, trust_env=False)
    response = client.post('/session', json={'username': 'researcher-one', 'password': 'alice-password'})
    response.raise_for_status()
    client.headers['X-CSRF-Token'] = response.json()['csrf_token']
    try:
        yield client
    finally:
        client.close()


def test_missing_and_overdue_backup_status(tmp_path):
    env = {**os.environ, 'ORCA_BACKUP_DIR': str(tmp_path)}
    assert command(BACKUP, '--status', env=env, check=False).returncode != 0
    snapshot = tmp_path / 'snapshot-1-1'
    snapshot.mkdir()
    (snapshot / 'snapshot_at').write_text('1\n')
    (tmp_path / 'last-verified').write_text(snapshot.name + '\n')
    (tmp_path / 'status').write_text('result=success\n')
    result = command(BACKUP, '--status', env=env, check=False)
    assert result.returncode != 0 and 'age_seconds=' in result.stdout


@pytest.mark.skipif(os.environ.get('ORCA_TEST_BACKUP') != '1', reason='Requires disposable Compose project')
def test_failed_compose_backup_preserves_previous_snapshot():
    origin = os.environ['ORCA_TEST_BACKUP_ORIGIN']
    ca = os.environ['ORCA_TEST_BACKUP_CA']
    backup_dir = Path(os.environ['ORCA_BACKUP_DIR'])
    with browser(origin, ca) as client:
        computer = client.get('/computers').json()[0]['id']
        queue_path = f'/computers/{computer}/queue'
        before_queue = client.get(queue_path).json()
        client.put(queue_path + '/pause', json={'queue_revision': before_queue['queue_revision'], 'paused': True}).raise_for_status()
        try:
            project = client.post('/projects', json={'name': f'Backup {uuid4()}'})
            project.raise_for_status()
            path = submit(client, project.json()['id'], computer, 0)
            before = client.get(path).json()
            result = command(BACKUP)
            assert 'Verified backup:' in result.stdout
            snapshot_id = (backup_dir / 'last-verified').read_text().strip()
            snapshot = backup_dir / snapshot_id
            assert command(BACKUP, '--status').returncode == 0
            failure = command(BACKUP, env={**os.environ, 'ORCA_CONFIG': '/nonexistent/orca-test-config.toml'}, check=False)
            assert failure.returncode != 0
            assert (backup_dir / 'last-verified').read_text().strip() == snapshot_id
            assert command(BACKUP, '--status', check=False).returncode != 0
            subprocess.run(['sha256sum', '-c', 'SHA256SUMS'], cwd=snapshot, check=True, capture_output=True)
            assert client.get(path).json() == before
        finally:
            live = client.get(queue_path).json()
            client.put(queue_path + '/pause', json={'queue_revision': live['queue_revision'], 'paused': before_queue['paused']}).raise_for_status()


@pytest.mark.skipif(os.environ.get('ORCA_TEST_BACKUP_TIMER') != '1', reason='Requires dedicated Linux Docker host with installed test backup timer')
def test_scheduled_backup_uses_same_verified_snapshot():
    """The test host has its timer configured with a short calendar interval and isolated volumes."""
    import time
    backup_dir = Path(os.environ['ORCA_BACKUP_DIR'])
    previous = (backup_dir / 'last-verified').read_text() if (backup_dir / 'last-verified').exists() else None
    subprocess.run(['systemctl', 'start', 'orca-webui-backup.timer'], check=True)
    try:
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            result = command(BACKUP, '--status', check=False)
            marker = backup_dir / 'last-verified'
            if result.returncode == 0 and marker.exists() and marker.read_text() != previous:
                # Read microseconds from D-Bus instead of systemctl's formatted duration.
                trigger = subprocess.run([
                    'busctl', 'get-property', 'org.freedesktop.systemd1',
                    '/org/freedesktop/systemd1/unit/orca_2dwebui_2dbackup_2etimer',
                    'org.freedesktop.systemd1.Timer', 'LastTriggerUSecMonotonic',
                ], check=True, capture_output=True, text=True)
                value_type, microseconds = trigger.stdout.split()
                assert value_type == 't' and int(microseconds) > 0
                return
            time.sleep(2)
        pytest.fail('Scheduled backup did not create a new verified snapshot')
    finally:
        subprocess.run(['systemctl', 'stop', 'orca-webui-backup.timer'], check=True)


@pytest.mark.skipif(os.environ.get("ORCA_TEST_BACKUP") != "1", reason="Requires disposable Compose project")
def test_paired_snapshot_is_readable_and_restores_queue_and_upload(tmp_path):
    from hashlib import sha256
    import json
    import shutil

    origin = os.environ["ORCA_TEST_BACKUP_ORIGIN"]
    ca = os.environ["ORCA_TEST_BACKUP_CA"]
    snapshot_root = Path(os.environ["ORCA_BACKUP_DIR"])
    source_root = Path(os.environ["ORCA_FILES_DIR"])
    unique = uuid4().hex[:8]
    with browser(origin, ca) as client:
        project = client.post("/projects", json={"name": f"Restore {unique}"}).json()
        node = client.get("/computers").json()[0]["id"]
        completed = {}
        if os.environ.get("ORCA_TEST_DEPENDENCY_CHAIN") == "1":
            producer = dependency_draft(client, project["id"], "Source", "SP", "scf/converged.out")
            consumer = dependency_draft(client, project["id"], "Consumer", "SP", "scf/converged.out", producer)
            for job in (producer, consumer):
                client.post(f"/jobs/{job['id']}/submit", json={
                    "revision": job["revision"], "computer_id": node,
                }).raise_for_status()
            for job in (producer, consumer):
                completed[job["title"]] = wait_for(client, f"/jobs/{job['id']}",
                                                   lambda data: data["state"] == "succeeded", seconds=120)
        queue_path = f"/computers/{node}/queue"
        initial = client.get(queue_path).json()
        client.put(queue_path + "/pause", json={"queue_revision": initial["queue_revision"], "paused": True}).raise_for_status()
        try:
            first = submit(client, project["id"], node, 0)
            second = submit(client, project["id"], node, 0)
            expected = client.get(queue_path).json()
            archived = client.post("/projects", json={"name": f"Archive {unique}"}).json()
            (source_root / "projects" / archived["name"] / "empty").mkdir()
            client.post(f"/projects/{archived['id']}/archive", json={"revision": archived["revision"], "archived": True}).raise_for_status()
            draft = client.post("/jobs", json={"project_id": project["id"], "title": "Open upload"}).json()
            contents = b"! SP\n"
            upload = client.post(f"/jobs/{draft['id']}/input/transfers", json={
                "client_transfer_id": str(uuid4()), "relative_path": "main.inp", "revision": draft["revision"],
                "size_bytes": len(contents), "sha256": sha256(contents).hexdigest(),
            }).json()
            partial = contents[:2]
            url = f"/jobs/{draft['id']}/input/transfers/{upload['transfer_id']}"
            client.put(url + "/chunks", content=partial, headers={"Content-Type": "application/octet-stream",
                       "Upload-Offset": "0", "X-Chunk-SHA256": sha256(partial).hexdigest()}).raise_for_status()
            renamed = client.patch(f"/jobs/{draft['id']}/draft", json={
                "revision": draft["revision"], "title": "Renamed during upload",
            })
            renamed.raise_for_status()
            draft = renamed.json()

            command(BACKUP)
            marker = (snapshot_root / "last-verified").read_text()
            snapshot = snapshot_root / marker.strip()
            files = snapshot / "files"
            assert (files / "archive" / archived["name"] / "empty").is_dir()
            metadata = json.loads((files / "projects" / project["name"] / draft["title"] / ".orca-job.json").read_text())
            assert metadata["id"] == draft["id"]
            assert not (files / "projects" / project["name"] / "Open upload").exists()
            payload = files / ".uploads" / draft["id"] / upload["transfer_id"] / "payload.part"
            assert payload.read_bytes() == partial
            metadata_paths = {}
            for title, job in completed.items():
                folder = files / "projects" / project["name"] / title
                metadata_paths[title] = folder / ".orca-job.json"
                row = json.loads(metadata_paths[title].read_text())
                assert (row["id"], row["status"], row["latest_attempt_id"]) == (job["id"], "succeeded", job["latest_attempt_id"])
                assert len(list((folder / "attempts").glob("*/.orca-attempt.json"))) == 1
            if completed:
                row = json.loads(metadata_paths["Consumer"].read_text())
                item = next(file for file in row["manifest"]["files"] if file["relative_path"] == "predecessor.xyz")
                alias = metadata_paths["Consumer"].parent / item["relative_path"]
                assert item["source"]["attempt_id"] == completed["Source"]["latest_attempt_id"]
                assert sha256(alias.read_bytes()).hexdigest() == item["sha256"]

            # Force a copy failure after shutdown and check the previous marker and WebUI.
            marker_path = source_root / f"unsupported-{unique}"
            marker_path.symlink_to(source_root / ".orca-store.json")
            try:
                assert command(BACKUP, check=False).returncode != 0
            finally:
                marker_path.unlink()
            assert (snapshot_root / "last-verified").read_text() == marker
            assert client.get("/health/ready").is_success
            assert client.get(url).json()["committed_offset"] == len(partial)

            copy = tmp_path / "restored-files"
            shutil.copytree(files, copy)
            compose = {**os.environ, "COMPOSE_PROJECT_NAME": f"orca-restore-{unique}", "ORCA_FILES_DIR": str(copy)}
            def run_compose(*args, **kwargs):
                return subprocess.run(["docker", "compose", *args], cwd=ROOT, env=compose, check=True, **kwargs)

            try:
                run_compose("build", "app")
                run_compose("up", "-d", "--wait", "db")
                with (snapshot / "db.dump").open("rb") as dump:
                    run_compose("exec", "-T", "db", "sh", "-ec",
                                'pg_restore --single-transaction --no-owner -U "$POSTGRES_USER" -d "$POSTGRES_DB"', stdin=dump)
                run_compose("run", "--rm", "--no-deps", "-T", "app", "python", "-m", "orca_server.files.verify")
                query = ("SELECT job_id::text FROM queue_entries JOIN computers ON computer_id=computers.id "
                         f"WHERE computer_id='{node}' AND queue_paused AND position IS NOT NULL ORDER BY position")
                rows = run_compose("exec", "-T", "db", "sh", "-ec",
                    'psql -At -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"', "psql", query,
                    capture_output=True, text=True).stdout.splitlines()
                assert rows == [item["id"] for item in expected["waiting"]]
                for path in metadata_paths.values():
                    assert (copy / path.relative_to(files)).read_bytes() == path.read_bytes()
                if completed:
                    assert (copy / alias.relative_to(files)).read_bytes() == alias.read_bytes()
                copied_upload = copy / payload.relative_to(files)
                assert copied_upload.read_bytes() == partial

                verify_resume = """
from hashlib import sha256
import os
from pathlib import Path
from uuid import UUID
from orca_server.config import load_settings
from orca_server.db import create_db_engine, session_factory
from orca_server.files.transfers import append_draft_upload, load_draft_upload
from orca_server.files.volume import open_volume
from orca_server.models.jobs import StorageVolume
settings = load_settings()
with session_factory(create_db_engine(settings)).begin() as db:
    binding = db.get(StorageVolume, 1)
    assert open_volume(settings.server.file_root, expected_id=binding.id)
    item = load_draft_upload(settings.server.file_root, UUID(os.environ["RESTORE_JOB"]), UUID(os.environ["RESTORE_UPLOAD"]))
    assert item.committed_offset == 2 and item.state == "receiving"
    tail = bytes.fromhex(os.environ["RESTORE_TAIL"])
    item = append_draft_upload(settings.server.file_root, item, 2, tail, sha256(tail).hexdigest())
    assert item.committed_offset == item.size_bytes
"""
                run_compose("run", "--rm", "--no-deps", "-T", "-e", f"RESTORE_JOB={draft['id']}",
                            "-e", f"RESTORE_UPLOAD={upload['transfer_id']}",
                            "-e", f"RESTORE_TAIL={contents[2:].hex()}", "app", "python", "-c", verify_resume)
                assert copied_upload.read_bytes() == contents
            finally:
                run_compose("down", "--volumes")
        finally:
            live = client.get(queue_path).json()
            client.put(queue_path + "/pause", json={"queue_revision": live["queue_revision"], "paused": initial["paused"]}).raise_for_status()
