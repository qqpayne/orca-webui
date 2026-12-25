from hashlib import sha256
from uuid import UUID, uuid4

import pytest

from orca_server.files.storage import Storage
from orca_server.main import create_app
from test_draft_contract import authenticated, begin, chunk, create_draft


pytestmark = pytest.mark.legacy_storage

def test_restart_discards_only_uncommitted_tail_and_replays_renamed_blob(migrated, api_client):
    storage = Storage(migrated.server.file_root)
    content = b'confirmed prefix and suffix'
    with api_client(create_app(migrated)) as client:
        headers = authenticated(client)
        job = create_draft(client, headers, legacy=True)
        transfer = begin(client, headers, job, 'source.inp', content)
        object_id = UUID(transfer.split('/')[-1])
        assert chunk(client, headers, transfer, content[:9], 0).status_code == 200
        part = storage.part_path(object_id)
        with part.open('ab') as file:
            file.write(b'uncommitted bytes')
    with api_client(create_app(migrated)) as client:
        headers = authenticated(client)
        assert part.read_bytes() == content[:9]
        assert chunk(client, headers, transfer, content[9:], 9).status_code == 200
        # Simulate storage rename/fsync before database transaction commit.
        storage.seal(object_id, len(content), sha256(content).hexdigest())
    with api_client(create_app(migrated)) as client:
        headers = authenticated(client)
        assert client.get('/api/v1/health/ready').status_code == 200
        result = client.post(transfer + '/complete', headers=headers, json={'revision': job['revision']})
        assert result.status_code == 200, result.text
        assert client.post(transfer + '/complete', headers=headers, json={'revision': job['revision']}).json() == result.json()
        assert storage.blob_path(object_id).read_bytes() == content


def test_restart_diagnoses_missing_confirmed_bytes_without_recreating(migrated, api_client):
    storage = Storage(migrated.server.file_root)
    with api_client(create_app(migrated)) as client:
        headers = authenticated(client)
        job = create_draft(client, headers, legacy=True)
        transfer = begin(client, headers, job, 'source.inp', b'complete')
        assert chunk(client, headers, transfer, b'complete', 0).status_code == 200
        path = storage.part_path(UUID(transfer.split('/')[-1]))
        path.write_bytes(b'part')
    with api_client(create_app(migrated)) as client:
        assert client.get('/api/v1/health/ready').status_code == 503
        assert path.read_bytes() == b'part'


def test_deleting_blob_cannot_gain_reference_during_row_lock_race(migrated, api_client):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from uuid import uuid4
    import pytest
    from orca_server.api.errors import ApiError
    from orca_server.files.manifests import lock_blobs
    from orca_server.files.paths import storage_key
    from orca_server.models.storage import FileBlob

    app = create_app(migrated)
    with api_client(app):
        blob_id = uuid4()
        with app.state.sessions.begin() as db:
            db.add(FileBlob(id=blob_id, storage_key=storage_key(blob_id), size_bytes=0, sha256=sha256(b'').hexdigest()))
        marked = Event()
        trying = Event()

        def mark():
            with app.state.sessions.begin() as db:
                lock_blobs(db, [blob_id])[blob_id].state = 'deleting'
                db.flush()
                marked.set()
                assert trying.wait(5)

        def create_reference():
            assert marked.wait(5)
            with pytest.raises(ApiError, match='unavailable'), app.state.sessions.begin() as db:
                trying.set()
                lock_blobs(db, [blob_id])

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(mark)
            second = pool.submit(create_reference)
            first.result(timeout=10)
            second.result(timeout=10)


def test_disk_full_does_not_advance_durable_cursor(migrated, api_client, monkeypatch):
    import errno
    storage = Storage(migrated.server.file_root)
    content = b'first-second-third'
    with api_client(create_app(migrated)) as client:
        headers = authenticated(client)
        job = create_draft(client, headers, legacy=True)
        transfer = begin(client, headers, job, 'data.bin', content)
        assert chunk(client, headers, transfer, content[:5], 0).status_code == 200
        normal_append = Storage.append
        def disk_full(self, object_id, committed, offset, data, digest):
            # Simulate a partial physical write before an ENOSPC error, before DB commit.
            with self.part_path(object_id).open('ab') as file:
                file.write(data[:3])
            raise OSError(errno.ENOSPC, 'simulated disk full')
        monkeypatch.setattr(Storage, 'append', disk_full)
        assert chunk(client, headers, transfer, content[5:], 5).status_code == 503
        assert client.get(transfer).json()['committed_offset'] == 5
        assert storage.part_path(UUID(transfer.split('/')[-1])).read_bytes().startswith(content[:5])
        monkeypatch.setattr(Storage, 'append', normal_append)
        assert chunk(client, headers, transfer, content[5:], 5).status_code == 200
        complete = client.post(transfer + '/complete', headers=headers, json={'revision': job['revision']})
        assert complete.status_code == 200
        assert storage.blob_path(UUID(transfer.split('/')[-1])).read_bytes() == content


def test_tree_move_recovery_reuses_acknowledgement_after_commit(migrated, api_client, monkeypatch):
    from orca_server.db import utcnow
    from orca_server.files import recovery
    from orca_server.files.storage import move_noreplace
    from orca_server.models.jobs import OperationReceipt

    app = create_app(migrated)
    root = migrated.server.file_root
    with api_client(app):
        (root / "projects/original").write_bytes(b"data")
        operation = recovery.Operation(
            id=uuid4(), kind="draft_file_move", volume_id=app.state.volume_id, created_at=utcnow(),
            entity_ids=(uuid4(),), expected_revisions={}, source="projects/original",
            destination="projects/renamed", sha256=sha256(b"data").hexdigest(),
        )
        recovery.begin_operation(root, operation)
        # A previous process performed the rename and stopped before updating the journal.
        move_noreplace(root, operation.source, operation.destination)
        confirmed = []

        def confirm(_db, applied):
            confirmed.append(applied.id)

        unlink = recovery.os.unlink

        def interrupt_cleanup(path, **kwargs):
            if path == f"{operation.id}.json":
                raise OSError("interrupted journal cleanup")
            unlink(path, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(recovery.os, "unlink", interrupt_cleanup)
            with pytest.raises(OSError, match="interrupted journal cleanup"):
                recovery.resume_move(app.state.sessions, root, operation, confirm)
        with app.state.sessions.begin() as db:
            assert db.get(OperationReceipt, operation.id) is not None
        pending = recovery.read_operations(root, app.state.volume_id)
        assert len(pending) == 1 and pending[0].stage == "moved"
        recovery.resume_move(app.state.sessions, root, pending[0], confirm)
        assert confirmed == [operation.id]
        assert not recovery.read_operations(root, app.state.volume_id)
        assert not (root / operation.source).exists()
        assert (root / operation.destination).read_bytes() == b"data"


def test_restart_completes_filesystem_submission_after_database_rollback(migrated, api_client, monkeypatch):
    from sqlalchemy import select

    from orca_server.files.tree import scan_tree
    from orca_server.jobs import queue
    from orca_server.models.identity import Computer, User
    from orca_server.models.jobs import QueueEntry

    app = create_app(migrated)
    root = migrated.server.file_root
    path = root / "projects/calc"
    path.mkdir()
    (path / "main.inp").write_bytes(b"! SP\n")
    with api_client(app):
        with app.state.sessions.begin() as db:
            actor = db.scalar(select(User).where(User.username == "alice"))
            computer_id = db.scalar(select(Computer.id).where(Computer.name == "node-one"))
        volume_id = app.state.volume_id
        job = next(iter(scan_tree(root, volume_id).entries.values()))
        confirm = queue._confirm_submission

        def rollback(db, files, operation):
            confirm(db, files, operation)
            raise OSError("simulated commit failure")

        with monkeypatch.context() as patch:
            patch.setattr(queue, "_confirm_submission", rollback)
            with pytest.raises(OSError, match="simulated commit failure"):
                queue.submit_tree_job(app.state.sessions, root, volume_id, job.id, actor, job.record.revision, computer_id)
        assert scan_tree(root, volume_id).get(job.id).record.status == "queued"
        with app.state.sessions.begin() as db:
            assert db.get(QueueEntry, job.id) is None
    restarted = create_app(migrated)
    with api_client(restarted):
        with restarted.state.sessions.begin() as db:
            entry = db.get(QueueEntry, job.id)
            assert (entry.computer_id, entry.position) == (computer_id, 1)
        assert not list((root / ".ops").glob("submit-*.json"))
        assert not restarted.state.file_operation_diagnostics


def test_restart_completes_record_move_and_keeps_stable_identity(migrated, api_client):
    from orca_server.db import utcnow
    from orca_server.files.recovery import Operation, begin_operation
    from orca_server.files.storage import file_digest
    from orca_server.models.jobs import OperationReceipt

    root = migrated.server.file_root
    app = create_app(migrated)
    (root / "projects/study").mkdir()
    with api_client(app):
        project = next(iter(app.state.file_tree.entries.values()))
        operation = Operation(
            id=uuid4(), kind="relocate_record", volume_id=app.state.volume_id, created_at=utcnow(),
            entity_ids=(project.id,), expected_revisions={project.id: project.record.revision},
            source=project.path, destination="archive/study", record_name=".orca-project.json",
            sha256=file_digest(root / project.path / ".orca-project.json"),
        )
        begin_operation(root, operation)
    restarted = create_app(migrated)
    with api_client(restarted):
        archived = restarted.state.file_tree.get(project.id)
        assert archived.path == "archive/study" and archived.archived
        assert not (root / project.path).exists()
        assert not (root / operation.path).exists()
        with restarted.state.sessions.begin() as db:
            assert db.get(OperationReceipt, operation.id) is not None


def test_restart_completes_reservation_without_creating_a_second_attempt(migrated, api_client, monkeypatch):
    from sqlalchemy import select

    from orca_server.jobs import dispatch, queue
    from orca_server.models.attempts import Reservation
    from orca_server.models.identity import Computer, User

    app = create_app(migrated)
    root = migrated.server.file_root
    path = root / "projects/calc"
    path.mkdir()
    (path / "main.inp").write_bytes(b"! SP\n")
    installation = uuid4()
    with api_client(app):
        with app.state.sessions.begin() as db:
            actor = db.scalar(select(User).where(User.username == "alice"))
            computer = db.scalar(select(Computer).where(Computer.name == "node-one"))
            computer.installation_id = installation
            computer_id = computer.id
        job = next(iter(app.state.file_tree.entries.values()))
        volume_id = app.state.volume_id
        queue.submit_tree_job(app.state.sessions, root, volume_id, job.id, actor, job.record.revision, computer_id)
        confirm = dispatch._confirm_reservation

        def rollback(db, files, operation):
            confirm(db, files, operation)
            raise OSError("simulated reservation commit failure")

        with monkeypatch.context() as patch:
            patch.setattr(dispatch, "_confirm_reservation", rollback)
            with pytest.raises(OSError, match="simulated reservation commit failure"):
                dispatch.reserve_tree_job(app.state.sessions, root, volume_id, computer_id, installation, {})
        assert (path / "attempts/001/.orca-attempt.json").is_file()
        with app.state.sessions.begin() as db:
            assert db.scalar(select(Reservation.attempt_id)) is None
    restarted = create_app(migrated)
    with api_client(restarted):
        with restarted.state.sessions.begin() as db:
            reservation = db.scalar(select(Reservation))
            assert reservation is not None and reservation.job_id == job.id
            assert restarted.state.file_tree.get(reservation.attempt_id).name == "001"
        replay = dispatch.reserve_tree_job(restarted.state.sessions, root, volume_id, computer_id, installation, {})
        assert replay["attempt_id"] == reservation.attempt_id
        assert [item.name for item in (path / "attempts").iterdir()] == ["001"]
