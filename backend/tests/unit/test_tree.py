from hashlib import sha256
from shutil import copyfile
from types import SimpleNamespace
from uuid import uuid4

import pytest

from orca_server.api.errors import ApiError
from orca_server.db import utcnow
from orca_server.files.logs import append_attempt_log, confirmed_attempt_log
from orca_server.files.manifests import draft_files, prepare_input_files, verify_input_files
from orca_server.files.metadata import (
    AttemptRecord, DependencyRecord, JobRecord, MetadataError, ResultFile, RevisionConflict, revise, save_record,
)
from orca_server.files.storage import move_noreplace
from orca_server.files.transfers import append_draft_upload, begin_draft_upload, complete_draft_upload, load_draft_upload
from orca_server.files.tree import scan_tree
from orca_server.files.volume import open_volume
from orca_server.jobs.attempts import create_tree_attempt, persist_tree_event
from orca_server.jobs.drafts import create_tree_draft, create_tree_project
from orca_server.jobs.input_validation import freeze_input_files
from orca_server.models.identity import User


def test_discovery_preserves_directory_type_and_identity(file_root):
    empty = file_root / "projects/study/series/empty"
    empty.mkdir(parents=True)
    one = empty.parent / "one"
    one.mkdir()
    (one / "one.inp").touch()
    (one / "input-data").mkdir()
    (one / "input-data/other.inp").touch()
    multiple = empty.parent / "multiple"
    multiple.mkdir()
    for name in ("one.inp", "two.inp"):
        (multiple / name).touch()

    volume = open_volume(file_root)
    index = scan_tree(file_root, volume.id)
    by_name = {entry.name: entry for entry in index.entries.values()}
    assert set(by_name) == {"study", "series", "empty", "one", "multiple"}
    assert by_name["empty"].parent_id == by_name["series"].id
    assert by_name["one"].record.main_input_path == "one.inp"
    assert by_name["multiple"].record.main_input_path is None
    assert not (one / "input-data/.orca-job.json").exists()

    (empty / "plain-project-file.inp").touch()
    assert scan_tree(file_root, volume.id).entries == index.entries


def test_duplicate_ids_and_changed_paths_are_unavailable(file_root):
    original = file_root / "projects/original"
    original.mkdir()
    (original / "main.inp").touch()
    volume = open_volume(file_root)
    first = scan_tree(file_root, volume.id)
    entity_id = next(iter(first.entries))

    duplicate = file_root / "archive/copied"
    duplicate.mkdir()
    copyfile(original / ".orca-job.json", duplicate / ".orca-job.json")
    with pytest.raises(MetadataError, match="Duplicate UUID"):
        scan_tree(file_root, volume.id).get(entity_id)

    (duplicate / ".orca-job.json").unlink()
    original.rename(original.with_name("moved"))
    with pytest.raises(MetadataError, match="projects/original.*projects/moved"):
        scan_tree(file_root, volume.id, known_paths={entity_id: "projects/original"}).get(entity_id)


def test_revision_conflict_preserves_saved_record(file_root):
    job = file_root / "projects/run"
    job.mkdir()
    (job / "first.inp").touch()
    volume = open_volume(file_root)
    index = scan_tree(file_root, volume.id)
    original = next(iter(index.entries.values())).record
    assert isinstance(original, JobRecord)
    path = "projects/run/.orca-job.json"
    updated = revise(original, main_input_path="second.inp")
    save_record(file_root, path, updated, expected_revision=original.revision)
    with pytest.raises(RevisionConflict):
        save_record(file_root, path, revise(original, id=uuid4()), expected_revision=original.revision)
    assert scan_tree(file_root, volume.id).get(original.id).record == updated


def test_created_empty_draft_survives_refresh(file_root):
    volume = open_volume(file_root)
    user = User(id=uuid4(), username="jane")
    index = scan_tree(file_root, volume.id)
    project = create_tree_project(file_root, index, user, "Study", "SCF", None)
    index = scan_tree(file_root, volume.id)
    subproject = create_tree_project(file_root, index, user, "Series", None, project.id)
    index = scan_tree(file_root, volume.id)
    draft = create_tree_draft(file_root, index, user, subproject.id, "Single point")
    assert scan_tree(file_root, volume.id).get(draft.id) == draft
    assert draft.relative_path == "Study/Series/Single point"
    assert draft.record.status == "draft" and draft.record.main_input_path is None
    with pytest.raises(ApiError) as error:
        create_tree_draft(file_root, index, user, subproject.id, "Single point")
    assert error.value.status == 409
    assert scan_tree(file_root, volume.id).get(draft.id) == draft


def test_frozen_inventory_detects_modified_bytes_and_recovers(file_root):
    path = "projects/run"
    job = file_root / path
    job.mkdir()
    data = b"! SP\n* xyzfile 0 1 geom.xyz\n"
    (job / "main.inp").write_bytes(data)
    (job / "geom.xyz").write_bytes(b"first")
    volume = open_volume(file_root)
    record = next(iter(scan_tree(file_root, volume.id).entries.values())).record
    manifest = freeze_input_files(file_root, path, record)
    assert manifest.ready
    verify_input_files(file_root, path, manifest)
    (job / "geom.xyz").write_bytes(b"other")
    with pytest.raises(ApiError) as error:
        verify_input_files(file_root, path, manifest)
    assert error.value.code == "input_changed"
    assert error.value.details["relative_path"] == "geom.xyz"
    (job / "geom.xyz").unlink()
    with pytest.raises(ApiError) as error:
        verify_input_files(file_root, path, manifest)
    assert error.value.code == "input_unavailable"
    (job / "geom.xyz").write_bytes(b"first")
    verify_input_files(file_root, path, manifest)


def test_draft_files_ignore_subfolder_contents(file_root):
    path = "projects/run"
    job = file_root / path
    (job / "geometry").mkdir(parents=True)
    (job / "main.inp").write_bytes(b"! SP\n")
    (job / "geometry" / "molecule.xyz").write_bytes(b"xyz")
    assert [entry.relative_path for entry in draft_files(file_root, path)] == ["main.inp"]


def test_upload_restarts_after_draft_folder_is_moved(file_root):
    volume = open_volume(file_root)
    user = User(id=uuid4(), username="jane")
    project = create_tree_project(file_root, scan_tree(file_root, volume.id), user, "Study", None, None)
    draft = create_tree_draft(file_root, scan_tree(file_root, volume.id), user, project.id, "Draft")
    content = b"input bytes"
    record = draft.record
    upload, created = begin_draft_upload(file_root, draft.path, record, uuid4(), "input.inp",
                                         len(content), sha256(content).hexdigest(), record.revision)
    assert created
    first, second = content[:5], content[5:]
    upload = append_draft_upload(file_root, upload, 0, first, sha256(first).hexdigest())
    with (file_root / upload.folder / "payload.part").open("ab") as stream:
        stream.write(b"unconfirmed")

    new_path = "projects/Study/Renamed"
    move_noreplace(file_root, draft.path, new_path)
    restarted = scan_tree(file_root, volume.id).get(draft.id)
    assert restarted.path == new_path
    upload = load_draft_upload(file_root, restarted.id, upload.id)
    assert (file_root / upload.folder / "payload.part").read_bytes() == first
    upload = append_draft_upload(file_root, upload, 5, second, sha256(second).hexdigest())
    receipt = complete_draft_upload(file_root, new_path, restarted.record, upload, record.revision)
    assert (file_root / new_path / "input.inp").read_bytes() == content
    completed = load_draft_upload(file_root, restarted.id, upload.id)
    assert complete_draft_upload(file_root, new_path, restarted.record, completed, record.revision) == receipt
    assert not (file_root / draft.path).exists()


def test_attempt_record_and_confirmed_log_survive_replay(file_root):
    (file_root / "projects/run").mkdir()
    (file_root / "projects/run/main.inp").touch()
    volume = open_volume(file_root)
    job = next(iter(scan_tree(file_root, volume.id).entries.values()))
    authorization = uuid4()
    attempt = AttemptRecord(
        id=uuid4(), job_id=job.id, number=1, computer_id=uuid4(), computer_name="node-one",
        state="launch_authorized", reserved_at=utcnow(), prepared_manifest_id=uuid4(),
    )
    attempt_path = create_tree_attempt(file_root, job.path, attempt)
    data = SimpleNamespace(seq=1, kind="started", observed_at=utcnow(), payload={"authorization_id": str(authorization)})
    stored, state = persist_tree_event(file_root, attempt_path, attempt, data, authorization, None)
    assert state == stored.state == "running"
    restarted = scan_tree(file_root, volume.id).get(attempt.id)
    assert restarted.name == "001"
    assert persist_tree_event(file_root, attempt_path, restarted.record, data, authorization, None)[0] == stored
    assert len(stored.events) == 1

    payload = b"one iteration"
    committed = append_attempt_log(file_root, attempt_path, "stdout", 0, 0, payload, sha256(payload).hexdigest())
    with (file_root / attempt_path / "logs/stdout.log").open("ab") as stream:
        stream.write(b"uncommitted")
    with confirmed_attempt_log(file_root, attempt_path, "stdout", committed) as (stream, length):
        assert stream.read(length) == payload
    assert append_attempt_log(file_root, attempt_path, "stdout", committed, 0, payload, sha256(payload).hexdigest()) == committed
    assert (file_root / attempt_path / "logs/stdout.log").read_bytes() == payload


def test_dependency_preparation_copies_the_pinned_result(file_root):
    for folder in ("source", "consumer"):
        (file_root / f"projects/{folder}").mkdir()
        (file_root / f"projects/{folder}/main.inp").write_bytes(b"! SP\n")
    volume = open_volume(file_root)
    by_name = {entry.name: entry for entry in scan_tree(file_root, volume.id).entries.values()}
    source, consumer = by_name["source"], by_name["consumer"]
    geometry = b"H 0 0 0\n"
    output = ResultFile(id=uuid4(), kind="work_file", relative_path="geometry.xyz", stored_path="results/geometry.xyz",
                        size_bytes=len(geometry), sha256=sha256(geometry).hexdigest())
    attempt = AttemptRecord(id=uuid4(), job_id=source.id, number=1, computer_id=uuid4(), computer_name="node-one",
                            reserved_at=utcnow(), finalized_at=utcnow(), state="succeeded", prepared_manifest_id=uuid4(),
                            result_manifest_id=uuid4(), receipt={"outcome": "succeeded"}, files=(output,))
    attempt_path = create_tree_attempt(file_root, source.path, attempt)
    (file_root / attempt_path / output.stored_path).write_bytes(geometry)
    succeeded = revise(source.record, status="succeeded", latest_attempt_id=attempt.id)
    save_record(file_root, f"{source.path}/.orca-job.json", succeeded, expected_revision=source.record.revision)
    declaration = DependencyRecord(id=uuid4(), source_job_id=source.id, source_path="geometry.xyz", target_path="copy.xyz")
    draft = revise(consumer.record, dependencies=(declaration,))
    frozen = freeze_input_files(file_root, consumer.path, draft)
    queued = revise(consumer.record, dependencies=(declaration,), manifest=frozen, status="queued")
    save_record(file_root, f"{consumer.path}/.orca-job.json", queued, expected_revision=consumer.record.revision)

    prepared = prepare_input_files(file_root, consumer.path, queued, scan_tree(file_root, volume.id))
    assert prepared.manifest.ready
    copied = next(file for file in prepared.manifest.files if file.source)
    assert copied.source.file_id == output.id
    (file_root / attempt_path / output.stored_path).unlink()
    assert (file_root / consumer.path / copied.relative_path).read_bytes() == geometry
    assert prepare_input_files(file_root, consumer.path, prepared, scan_tree(file_root, volume.id)) == prepared
