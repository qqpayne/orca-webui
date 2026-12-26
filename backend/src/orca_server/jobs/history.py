"""Terminal history operations under the same transaction lock as assignment."""
from dataclasses import replace
from contextlib import suppress
import os
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import select

from orca_server.api.errors import ApiError
from orca_server.db import has_legacy_storage, lock_jobs, utcnow
from orca_server.files.manifests import lock_blobs
from orca_server.files.metadata import JOB_RECORD, PROJECT_RECORD, Author, HistoryEntry, JobRecord, ProjectRecord, revise
from orca_server.files.paths import PathError, flat_input_path, input_path, open_directory, open_regular, tree_component
from orca_server.files.recovery import Operation, _confirm_relocation, acknowledge_move, begin_operation, confirm_move, read_operations
from orca_server.files.storage import sha256_stream
from orca_server.files.transfers import pending_draft_uploads
from orca_server.files.tree import TreeEntry, TreeIndex
from orca_server.jobs.audit import audit
from orca_server.jobs.dependencies import unfinished_dependents
from orca_server.jobs.drafts import touch_job
from orca_server.jobs.queue import check_job_revision
from orca_server.models.attempts import Attempt, AttemptReceipt, Reservation
from orca_server.models.jobs import Job, Manifest, ManifestEntry, QueueEntry, TERMINAL_STATES
from orca_server.models.storage import FileTransfer, LogStream


def require_terminal(job: Job, revision: int):
    check_job_revision(job, revision)
    if job.state not in TERMINAL_STATES:
        raise ApiError(409, 'invalid_job_state', 'Only terminal jobs can be archived or deleted', {'state': job.state, 'revision': job.revision})


def archive(db, job, actor, revision: int, archived: bool):
    require_terminal(job, revision)
    if (job.archived_at is not None) != archived:
        job.archived_at = utcnow() if archived else None
        touch_job(job)
        audit(db, actor.id, 'job', job.id, 'archive' if archived else 'unarchive')


def compact_receipt(receipt: AttemptReceipt) -> None:
    if receipt.acknowledged_at is not None:
        receipt.file_descriptors = None
        receipt.technical_status = None
        receipt.checks = None


def delete_job(db, job, actor, revision: int):
    require_terminal(job, revision)
    blocking = unfinished_dependents(db, job.id)
    if blocking:
        raise ApiError(409, 'dependent_jobs', 'Unfinished jobs depend on this calculation', {'blocking_job_ids': [str(job_id) for job_id in blocking]})
    attempt_ids = list(db.scalars(select(Attempt.id).where(Attempt.job_id == job.id)))
    manifests = select(Manifest.id).where(Manifest.job_id == job.id)
    blob_ids = set(db.scalars(select(ManifestEntry.blob_id).where(ManifestEntry.manifest_id.in_(manifests))))
    if attempt_ids:
        blob_ids.update(db.scalars(select(LogStream.final_blob_id).where(LogStream.attempt_id.in_(attempt_ids), LogStream.final_blob_id.is_not(None))))
    transfers = list(db.scalars(select(FileTransfer).where(
        ((FileTransfer.owner_kind == 'draft') & (FileTransfer.owner_uuid == job.id)) |
        ((FileTransfer.owner_kind == 'attempt') & FileTransfer.owner_uuid.in_(attempt_ids))
    ).with_for_update()))
    blob_ids.update(transfer.blob_id for transfer in transfers if transfer.blob_id is not None)
    lock_blobs(db, blob_ids)
    # Preserve staged records for restart-safe cleanup; no complete transfer can be published again for this job.
    for transfer in transfers:
        transfer.blob_id = None
        transfer.state = 'abandoned'
    receipts = list(db.scalars(select(AttemptReceipt).where(AttemptReceipt.job_uuid == job.id).with_for_update()))
    for receipt in receipts:
        compact_receipt(receipt)
    audit(db, actor.id, 'job', job.id, 'delete', title=job.title)
    db.delete(job)
    db.flush()


def _check_revision(entry: TreeEntry, revision: int) -> None:
    if entry.record is None or entry.record.revision != revision:
        raise ApiError(409, "revision_conflict", "The saved revision differs from this request")


def _subtree(index: TreeIndex, entry: TreeEntry) -> tuple[TreeEntry, ...]:
    return tuple(item for item in index.entries.values()
                 if item.path == entry.path or item.path.startswith(entry.path + "/"))


def check_tree_mutation(db, root: Path, volume_id: UUID, index: TreeIndex, entry: TreeEntry,
                        *, delete: bool = False, drafts_only: bool = False) -> tuple[UUID, ...]:
    subtree = _subtree(index, entry)
    ids = {item.id for item in subtree}
    lock_jobs(db, ids)
    for path, error in index.diagnostics.items():
        if path == entry.path or path.startswith(entry.path + "/"):
            raise ApiError(409, "tree_unavailable", error, {"relative_path": path})
    for operation in read_operations(root, volume_id):
        if ids.intersection(operation.entity_ids):
            raise ApiError(409, "tree_recovery_required", "A filesystem operation is pending", {"relative_path": operation.path})
    if not drafts_only and has_legacy_storage(db):
        legacy = db.scalar(select(Job.id).where(Job.project_id.in_(ids)).limit(1))
        if legacy:
            raise ApiError(409, "legacy_job", "This tree still contains a calculation in the legacy store",
                           {"job_id": str(legacy), "relative_path": entry.relative_path})
    for item in subtree:
        if not isinstance(item.record, JobRecord):
            continue
        if drafts_only:
            if item.record.status != "draft" or entry.archived:
                raise ApiError(409, "invalid_job_state", "Only working drafts can be edited", {"job_id": str(item.id)})
            continue
        slot = db.get(QueueEntry, item.id)
        active = db.scalar(select(Reservation.attempt_id).where(Reservation.job_id == item.id))
        if (slot and slot.position is not None) or active or item.record.status not in (*TERMINAL_STATES, "draft"):
            raise ApiError(409, "active_job", "A calculation in this tree is active or queued",
                           {"job_id": str(item.id), "relative_path": item.relative_path})
        if pending_draft_uploads(root, item.id):
            raise ApiError(409, "pending_transfers", "Complete or abandon uploads before moving the tree",
                           {"job_id": str(item.id), "relative_path": item.relative_path})
    if delete:
        blocking = [item for item in index.entries.values() if item.id not in ids and isinstance(item.record, JobRecord)
                    and item.record.status not in TERMINAL_STATES
                    and any(dep.source_job_id in ids for dep in item.record.dependencies)]
        if blocking:
            raise ApiError(409, "dependent_jobs", "Unfinished outside calculations depend on this tree",
                           {"blocking_job_ids": [str(item.id) for item in blocking], "relative_path": blocking[0].relative_path})
    return tuple(sorted(ids))


def _free_destination(root: Path, destination: str, *, create_parents: bool = False) -> None:
    parent, _, name = destination.rpartition("/")
    try:
        with open_directory(root, parent, create=create_parents) as directory:
            with suppress(FileNotFoundError):
                os.stat(name, dir_fd=directory, follow_symlinks=False)
                raise ApiError(409, "path_conflict", "The destination path is occupied", {"relative_path": destination})
    except PathError as exc:
        raise ApiError(409, "destination_unavailable", str(exc), {"relative_path": destination}) from exc


def _start_move(db, root, volume_id, kind, source, destination, entry, ids, *, record_name=None,
                metadata_path=None, metadata_update=None, action_id=None):
    observed = f"{source}/{record_name}" if record_name else source
    with open_regular(root, observed) as file:
        digest = sha256_stream(file)
    operation = Operation(id=action_id or uuid4(), volume_id=volume_id, kind=kind, created_at=utcnow(),
                          entity_ids=ids, expected_revisions={entry.id: entry.record.revision},
                          source=source, destination=destination, record_name=record_name, sha256=digest,
                          metadata_path=metadata_path, metadata_update=metadata_update)
    begin_operation(root, operation)
    operation = confirm_move(db, root, operation)
    if operation.stage != "moved":
        raise ApiError(409, "tree_move_conflict", operation.reason or "The saved paths changed",
                       {"relative_path": operation.source})
    acknowledge_move(db, operation, _confirm_relocation)
    db.flush()
    return operation


def _changed_record(entry, actor, action, **changes):
    now = utcnow()
    record = entry.record
    if isinstance(record, JobRecord):
        changes.update(updated_at=now, history=(*record.history, HistoryEntry(
            action=action, at=now, actor=Author(id=actor.id, username=actor.username),
        )))
    return revise(record, **changes)


def _rebase_index(index: TreeIndex, entry: TreeEntry, destination: str, parent_id, record) -> TreeEntry:
    for old in _subtree(index, entry):
        index.entries[old.id] = replace(old, path=destination + old.path[len(entry.path):])
    new_entry = replace(index.entries[entry.id], parent_id=parent_id, record=record)
    index.entries[entry.id] = new_entry
    return new_entry


def rename_tree_draft(db, root, volume_id, index, entry, title, revision, actor):
    _check_revision(entry, revision)
    ids = check_tree_mutation(db, root, volume_id, index, entry, drafts_only=True)
    try:
        name = tree_component(title)
    except PathError as exc:
        raise ApiError(422, "invalid_folder_name", str(exc)) from exc
    if name == entry.name:
        return entry, None
    destination = f"{entry.path.rpartition('/')[0]}/{name}"
    _free_destination(root, destination)
    record = _changed_record(entry, actor, "rename_draft")
    operation = _start_move(db, root, volume_id, "rename_draft", entry.path, destination, entry, ids, record_name=JOB_RECORD,
                            metadata_path=f"{destination}/{JOB_RECORD}", metadata_update=record)
    return _rebase_index(index, entry, destination, entry.parent_id, record), operation


def rename_tree_project(db, root, volume_id, index, entry, name, revision):
    if entry.archived or not isinstance(entry.record, ProjectRecord):
        raise ApiError(409, "rename_unavailable", "Only working project folders can be renamed",
                       {"relative_path": entry.relative_path})
    _check_revision(entry, revision)
    try:
        tree_component(name)
    except PathError as exc:
        raise ApiError(422, "invalid_folder_name", str(exc)) from exc
    if name == entry.name:
        return entry, None
    ids = check_tree_mutation(db, root, volume_id, index, entry)
    destination = f"{entry.path.rpartition('/')[0]}/{name}"
    _free_destination(root, destination)
    record = revise(entry.record)
    operation = _start_move(db, root, volume_id, "rename_project", entry.path, destination, entry, ids,
                            record_name=PROJECT_RECORD, metadata_path=f"{destination}/{PROJECT_RECORD}",
                            metadata_update=record)
    return _rebase_index(index, entry, destination, entry.parent_id, record), operation


def change_tree_input(db, root, volume_id, index, entry, relative, destination, revision, actor):
    _check_revision(entry, revision)
    ids = check_tree_mutation(db, root, volume_id, index, entry, drafts_only=True)
    try:
        input_path(relative)
        if destination is not None:
            flat_input_path(destination)
    except PathError as exc:
        raise ApiError(422, "invalid_path", str(exc)) from exc
    if destination == relative:
        return entry, None
    affected = {relative, destination}
    if any(upload.relative_path in affected or any(path and (
        upload.relative_path.startswith(path + "/") or path.startswith(upload.relative_path + "/")
    ) for path in affected) for upload in pending_draft_uploads(root, entry.id)):
        raise ApiError(409, "pending_transfers", "An upload uses one of these paths")
    source = f"{entry.path}/{relative}"
    try:
        with open_regular(root, source):
            pass
    except PathError as exc:
        raise ApiError(404 if isinstance(exc.__cause__, FileNotFoundError) else 409, "entry_unavailable", str(exc)) from exc
    main = entry.record.main_input_path
    if main == relative:
        main = destination if destination and destination.lower().endswith(".inp") else None
    action_id = uuid4()
    action = "move_input" if destination else "delete_input"
    target = f"{entry.path}/{destination}" if destination else f".ops/trash/{action_id}"
    _free_destination(root, target, create_parents=True)
    record = _changed_record(entry, actor, action, main_input_path=main)
    operation = _start_move(db, root, volume_id, action, source, target, entry, ids, metadata_path=f"{entry.path}/{JOB_RECORD}",
                            metadata_update=record, action_id=action_id)
    updated = replace(entry, record=record)
    index.entries[entry.id] = updated
    return updated, operation


def archive_tree(db, root, volume_id, index, entry, archived, revision, actor):
    _check_revision(entry, revision)
    if entry.archived == archived:
        return entry, None
    ids = check_tree_mutation(db, root, volume_id, index, entry)
    record_name = JOB_RECORD if isinstance(entry.record, JobRecord) else PROJECT_RECORD
    destination = f"{'archive' if archived else 'projects'}/{entry.relative_path}"
    parent_path = destination.rpartition("/")[0]
    original_parent_id = None
    if not archived:
        original_parent_id = entry.record.project_id if isinstance(entry.record, JobRecord) else entry.record.archived_parent_id
    # A separately archived item's original working parent can have a new path.
    parent = (index.entries.get(original_parent_id) if original_parent_id else
              next((item for item in index.entries.values() if item.path == parent_path), None))
    if not archived and (original_parent_id or parent_path != "projects") and (
        parent is None or parent.archived or not isinstance(parent.record, ProjectRecord)
        or index.problem(parent.id) or (isinstance(entry.record, JobRecord) and entry.record.project_id != parent.id)
    ):
        raise ApiError(409, "parent_unavailable", "Restore requires the original working parent", {"relative_path": parent_path})
    if not archived and parent is not None:
        destination = f"{parent.path}/{entry.name}"
    _free_destination(root, destination, create_parents=archived)
    changes = {"archived_parent_id": entry.parent_id if archived else None} if isinstance(entry.record, ProjectRecord) else {}
    record = _changed_record(entry, actor, "archive" if archived else "unarchive", **changes)
    operation = _start_move(db, root, volume_id, "archive_tree", entry.path, destination, entry, ids, record_name=record_name,
                            metadata_path=f"{destination}/{record_name}", metadata_update=record)
    return _rebase_index(index, entry, destination, parent.id if parent else None, record), operation


def delete_tree(db, root, volume_id, index, entry, revision):
    _check_revision(entry, revision)
    ids = check_tree_mutation(db, root, volume_id, index, entry, delete=True)
    action_id = uuid4()
    target = f".ops/trash/{action_id}"
    _free_destination(root, target, create_parents=True)
    record_name = JOB_RECORD if isinstance(entry.record, JobRecord) else PROJECT_RECORD
    operation = _start_move(db, root, volume_id, "delete_tree", entry.path, target, entry, ids, record_name=record_name,
                            action_id=action_id)
    for entity_id in ids:
        index.entries.pop(entity_id, None)
    return operation
