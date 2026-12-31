from contextlib import suppress
import os
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import select, func
from sqlalchemy.orm import Session

from orca_server.api.errors import ApiError
from orca_server.db import has_legacy_storage, lock_jobs, queue_lock, utcnow
from orca_server.files.manifests import clone_input, verify_input_files
from orca_server.files.metadata import Author, HistoryEntry, JOB_RECORD, JobRecord, MetadataError, Record, RelativePath, read_record, revise, save_record
from orca_server.files.paths import open_directory
from orca_server.files.storage import Storage
from orca_server.files.transfers import pending_draft_uploads
from orca_server.files.tree import refresh_tree
from orca_server.files.volume import open_volume
from orca_server.jobs.audit import audit
from orca_server.jobs.drafts import job_info, pending_transfers, require_draft, touch_job, validate_computer
from orca_server.jobs.input_validation import freeze_input_files, validate_input
from orca_server.models.identity import Computer, User
from orca_server.models.attempts import Reservation
from orca_server.models.jobs import Job, OperationReceipt, QueueEntry, WAITING_STATES


RETRYABLE_STATES = {'interrupted', 'failed', 'cancelled'}
RETRY_STATE_ERROR = 'Only an unarchived failed, interrupted, or cancelled calculation with frozen input files can be retried'


class Submission(Record):
    volume_id: UUID
    job_path: RelativePath
    previous_revision: int
    job: JobRecord
    computer_id: UUID
    queue_revision: int
    position: int | None
    previous_position: int | None = None
    kind: Literal["submit", "retry", "cancel"] = "submit"

    @property
    def path(self) -> str:
        return f".ops/submit-{self.id}.json"


def _confirm_submission(db: Session, root: Path, operation: Submission) -> None:
    existing = db.get(OperationReceipt, operation.id)
    if existing is not None:
        if existing.kind != operation.kind or existing.volume_id != operation.volume_id:
            raise ApiError(409, "submission_conflict", "Submission receipt has a different identity")
        return
    computer = get_computer(db, operation.computer_id) if operation.kind == "cancel" else validate_computer(db, operation.computer_id)
    check_queue_revision(computer, operation.queue_revision)
    record_path = f"{operation.job_path}/{JOB_RECORD}"
    current = read_record(root, record_path, JobRecord)
    if current.id != operation.job.id or (current != operation.job and current.revision != operation.previous_revision):
        raise ApiError(409, "submission_conflict", "The saved draft has changed since submission")
    entry = db.get(QueueEntry, current.id)
    if (entry and (entry.position != operation.previous_position or entry.volume_id != operation.volume_id)) or (entry is None and operation.previous_position is not None):
        raise ApiError(409, "submission_conflict", "The calculation already has an active queue position")
    if current != operation.job:
        save_record(root, record_path, operation.job, expected_revision=operation.previous_revision)
    if entry is None:
        db.add(QueueEntry(job_id=current.id, volume_id=operation.volume_id, computer_id=computer.id,
                          position=operation.position, last_path=operation.job_path))
    else:
        entry.computer_id = computer.id
        entry.position = operation.position
        entry.last_path = operation.job_path
    computer.queue_revision += 1
    db.add(OperationReceipt(id=operation.id, volume_id=operation.volume_id, kind=operation.kind))


def _remove_submission(root: Path, operation: Submission) -> None:
    with open_directory(root, ".ops") as directory:
        with suppress(FileNotFoundError):
            os.unlink(operation.path.rsplit("/", 1)[-1], dir_fd=directory)
            os.fsync(directory)


def submit_tree_job(sessions, root: Path, volume_id: UUID, job_id: UUID, actor: User,
                    revision: int, computer_id: UUID) -> JobRecord:
    from orca_server.jobs.dependencies import retarget_dependencies, tree_readiness

    with sessions.begin() as db:
        index = refresh_tree(db, root, volume_id)
        lock_jobs(db, (job_id,))
        entry = index.get(job_id)
        if entry is None or not isinstance(entry.record, JobRecord):
            raise ApiError(404, "job_not_found", "Job not found")
        job = entry.record
        if entry.archived or job.status != "draft" or job.revision != revision:
            raise ApiError(409, "job_conflict", "Draft changed before submission", {"revision": job.revision})
        if pending_draft_uploads(root, job.id):
            raise ApiError(409, "pending_transfers", "Complete or abandon pending transfers before submit")
        resolved = retarget_dependencies(root, entry, job.main_input_path, job.dependencies)
        proposed = job.model_copy(update={"dependencies": resolved})
        manifest = freeze_input_files(root, entry.path, proposed)
        state, blocked = tree_readiness(index, proposed)
        now = utcnow()
        updated = revise(job, manifest=manifest, dependencies=resolved, status=state, block_reason=blocked,
                         reason=blocked["message"] if blocked else None, updated_at=now, status_changed_at=now,
                         history=(*job.history, HistoryEntry(action="submit", at=now,
                                                            actor=Author(id=actor.id, username=actor.username),
                                                            details={"computer_id": str(computer_id)})))
        queue_lock(db)
        computer = validate_computer(db, computer_id)
        position = _next_position(db, computer_id)
        operation = Submission(id=uuid4(), volume_id=volume_id, job_path=entry.path, previous_revision=revision,
                               job=updated, computer_id=computer_id, queue_revision=computer.queue_revision, position=position)
        save_record(root, operation.path, operation)
        _confirm_submission(db, root, operation)
    _remove_submission(root, operation)
    return updated


def recover_submissions(sessions, root: Path, volume_id: UUID) -> dict[UUID, str]:
    open_volume(root, expected_id=volume_id)
    with open_directory(root, ".ops") as directory:
        names = sorted(name for name in os.listdir(directory) if name.startswith("submit-") and name.endswith(".json"))
    conflicts = {}
    for name in names:
        operation = read_record(root, f".ops/{name}", Submission)
        if operation.volume_id != volume_id or operation.path != f".ops/{name}":
            raise ApiError(409, "submission_conflict", f"Submission metadata conflicts with .ops/{name}")
        try:
            with sessions.begin() as db:
                index = refresh_tree(db, root, volume_id)
                lock_jobs(db, (operation.job.id,))
                if db.get(OperationReceipt, operation.id) is None:
                    entry = index.get(operation.job.id)
                    if entry is None or entry.path != operation.job_path:
                        raise MetadataError(f"Submission calculation missing from {operation.job_path}")
                    if operation.kind != "cancel":
                        verify_input_files(root, operation.job_path, operation.job.manifest)
                queue_lock(db)
                _confirm_submission(db, root, operation)
        except (ApiError, MetadataError, OSError) as exc:
            conflicts[operation.job.id] = exc.message if isinstance(exc, ApiError) else str(exc)
        else:
            _remove_submission(root, operation)
    return conflicts


def enqueue(db: Session, job: Job, computer_id: UUID) -> None:
    computer = validate_computer(db, computer_id)
    job.queue_position = _next_position(db, computer_id)
    job.computer_id = computer.id
    job.state = "queued"
    computer.queue_revision += 1


def submit(db: Session, storage: Storage, job: Job, actor: User, revision: int, computer_id: UUID) -> None:
    require_draft(job, revision)
    if pending_transfers(db, job.id):
        raise ApiError(409, "pending_transfers", "Complete or abandon pending transfers before submit", {"revision": job.revision})
    validate_computer(db, computer_id)
    validate_input(db, storage, job)
    frozen = clone_input(db, job.draft_manifest_id, job.id, "frozen", job.main_input_path)
    job.frozen_manifest_id = frozen.id
    enqueue(db, job, computer_id)
    from orca_server.jobs.dependencies import readiness
    job.state = readiness(db, job)[0]
    touch_job(job)
    audit(db, actor.id, "job", job.id, "submit", computer_id=str(computer_id))


def get_computer(db: Session, computer_id: UUID) -> Computer:
    computer = db.get(Computer, computer_id)
    if computer is None:
        raise ApiError(404, "computer_not_found", "Computer not found")
    return computer


def waiting_jobs(db: Session, computer_id: UUID) -> list[Job]:
    if not has_legacy_storage(db):
        return []
    return list(db.scalars(select(Job).where(Job.computer_id == computer_id, Job.state.in_(WAITING_STATES))
                           .order_by(Job.queue_position)))


def waiting_slots(db: Session, computer_id: UUID):
    tree = db.scalars(select(QueueEntry).where(QueueEntry.computer_id == computer_id, QueueEntry.position.is_not(None)))
    return sorted([*waiting_jobs(db, computer_id), *tree],
                  key=lambda item: (item.position, item.job_id) if isinstance(item, QueueEntry) else (item.queue_position, item.id))


def queue_info(db: Session, computer: Computer, index=None) -> dict:
    from orca_server.api.attempts import tree_attempt_summary
    from orca_server.jobs.attempts import summary
    from orca_server.jobs.dispatch import reservation
    from orca_server.jobs.queries import tree_job_info

    active = reservation(db, computer.id)
    active_info = summary(active) if active else None
    waiting = []
    diagnostics = []
    for item in waiting_slots(db, computer.id):
        if isinstance(item, Job):
            waiting.append(job_info(db, item))
            continue
        if index is None:
            continue
        try:
            entry = index.get(item.job_id)
            if entry is None or entry.archived or not isinstance(entry.record, JobRecord):
                raise MetadataError("Calculation is unavailable in the working tree")
            waiting.append(tree_job_info(db, index, entry))
        except MetadataError as exc:
            diagnostics.append({"job_id": item.job_id, "relative_path": item.last_path, "position": item.position, "reason": str(exc)})
    if index and active_info is None:
        row = db.scalar(select(Reservation).where(Reservation.computer_id == computer.id))
        if row:
            attempt = index.entries.get(row.attempt_id)
            if attempt and attempt.id not in index.unavailable:
                active_info = tree_attempt_summary(db, attempt.record)
    return {"computer_id": computer.id, "queue_revision": computer.queue_revision, "paused": computer.queue_paused,
            "active_attempt": active_info, "waiting": waiting, "diagnostics": diagnostics}


def check_queue_revision(computer: Computer, revision: int) -> None:
    if computer.queue_revision != revision:
        raise ApiError(409, "queue_conflict", "Queue revision changed", {
            "computer_id": str(computer.id), "queue_revision": computer.queue_revision,
        })


def check_job_revision(job: Job, revision: int) -> None:
    if job.revision != revision:
        raise ApiError(409, "job_conflict", "Job revision changed", {"revision": job.revision, "state": job.state})


def renumber(jobs: list[Job]) -> None:
    for position, job in enumerate(jobs, 1):
        if isinstance(job, QueueEntry):
            job.position = position
        elif job.queue_position != position:
            job.queue_position = position
            touch_job(job)


def reorder(db: Session, computer: Computer, actor: User, revision: int, job_ids: list[UUID]) -> None:
    check_queue_revision(computer, revision)
    indexed = {job.job_id if isinstance(job, QueueEntry) else job.id: job for job in waiting_slots(db, computer.id)}
    if len(job_ids) != len(indexed) or set(job_ids) != set(indexed):
        raise ApiError(409, "queue_membership_changed", "Order must contain every waiting job exactly once", {
            "queue_revision": computer.queue_revision, "job_ids": [str(job_id) for job_id in indexed],
        })
    if list(indexed) != job_ids:
        renumber([indexed[job_id] for job_id in job_ids])
        computer.queue_revision += 1
        audit(db, actor.id, "computer", computer.id, "reorder", job_ids=[str(job_id) for job_id in job_ids])


def pause(db: Session, computer: Computer, actor: User, revision: int, paused: bool) -> None:
    check_queue_revision(computer, revision)
    if computer.queue_paused != paused:
        computer.queue_paused = paused
        computer.queue_revision += 1
        audit(db, actor.id, "computer", computer.id, "pause" if paused else "resume")


def move(db: Session, job: Job, actor: User, data) -> dict:
    check_job_revision(job, data.revision)
    if job.state not in WAITING_STATES:
        raise ApiError(409, "invalid_job_state", "Only waiting jobs can be moved", {"state": job.state, "revision": job.revision})
    source = get_computer(db, job.computer_id)
    target = validate_computer(db, data.computer_id)
    check_queue_revision(source, data.from_queue_revision)
    check_queue_revision(target, data.to_queue_revision)
    if source.id == target.id:
        raise ApiError(422, "same_computer", "Use queue order to move within a computer")
    remaining = [item for item in waiting_slots(db, source.id) if item is not job]
    destination = waiting_slots(db, target.id)
    position = data.position if data.position is not None else len(destination) + 1
    if not 1 <= position <= len(destination) + 1:
        raise ApiError(409, "invalid_position", "Destination queue position is no longer valid", {"queue_revision": target.queue_revision})
    job.computer_id = target.id
    job.queue_position = position
    touch_job(job)
    destination.insert(position - 1, job)
    renumber(remaining)
    renumber(destination)
    source.queue_revision += 1
    target.queue_revision += 1
    audit(db, actor.id, "job", job.id, "move", from_computer=str(source.id), to_computer=str(target.id), position=position)
    db.flush()
    return {"job": job_info(db, job), "from_queue": queue_info(db, source), "to_queue": queue_info(db, target)}


def cancel(db: Session, job: Job, actor: User, revision: int) -> None:
    from orca_server.jobs.attempts import request_stop
    from orca_server.models.attempts import Attempt

    if job.state == "cancelled":
        return
    if job.state in WAITING_STATES:
        check_job_revision(job, revision)
        computer = get_computer(db, job.computer_id)
        job.state = "cancelled"
        job.queue_position = None
        touch_job(job)
        db.flush()
        renumber(waiting_slots(db, computer.id))
        computer.queue_revision += 1
        audit(db, actor.id, "job", job.id, "cancel")
        from orca_server.jobs.dependencies import refresh_dependents
        refresh_dependents(db, job.id)
        return
    attempt = db.get(Attempt, job.latest_attempt_id) if job.latest_attempt_id else None
    if attempt is not None and attempt.stop_command_id is not None and attempt.finalized_at is None:
        return
    check_job_revision(job, revision)
    if attempt is None or attempt.state not in ("reserved", "preparing", "launch_authorized", "running"):
        raise ApiError(409, "invalid_job_state", "Job cannot be cancelled in its current state", {"state": job.state, "revision": job.revision})
    request_stop(db, job, attempt, actor)


def retry(db: Session, job: Job, actor: User, revision: int) -> None:
    from orca_server.jobs.dependencies import readiness, refresh_dependents

    check_job_revision(job, revision)
    if job.state not in RETRYABLE_STATES or job.archived_at is not None or job.frozen_manifest_id is None:
        raise ApiError(409, "invalid_job_state", RETRY_STATE_ERROR, {
            "state": job.state, "revision": job.revision,
        })
    enqueue(db, job, job.computer_id)
    job.state = readiness(db, job)[0]
    touch_job(job)
    audit(db, actor.id, "job", job.id, "retry",
          previous_attempt_id=str(job.latest_attempt_id) if job.latest_attempt_id else None)
    refresh_dependents(db, job.id)



def _next_position(db: Session, computer_id: UUID) -> int:
    legacy_max = db.scalar(select(func.coalesce(func.max(Job.queue_position), 0)).where(Job.computer_id == computer_id)) if has_legacy_storage(db) else 0
    file_max = db.scalar(select(func.coalesce(func.max(QueueEntry.position), 0)).where(QueueEntry.computer_id == computer_id))
    return max(legacy_max, file_max) + 1


def move_tree_job(db: Session, root: Path, index, entry, data, actor: User) -> dict:
    from dataclasses import replace

    from orca_server.jobs.queries import tree_job_info

    job = entry.record
    slot = db.get(QueueEntry, job.id)
    if entry.archived or job.revision != data.revision or job.status not in WAITING_STATES or not slot or slot.position is None:
        raise ApiError(409, "job_conflict", "Only the current revision of a waiting job can be moved")
    source = get_computer(db, slot.computer_id)
    target = validate_computer(db, data.computer_id)
    check_queue_revision(source, data.from_queue_revision)
    check_queue_revision(target, data.to_queue_revision)
    if source.id == target.id:
        raise ApiError(422, "same_computer", "Use queue order to move within a computer")
    remaining = [item for item in waiting_slots(db, source.id) if item is not slot]
    destination = waiting_slots(db, target.id)
    position = data.position if data.position is not None else len(destination) + 1
    if not 1 <= position <= len(destination) + 1:
        raise ApiError(409, "invalid_position", "Destination queue position is no longer valid")
    slot.computer_id = target.id
    destination.insert(position - 1, slot)
    renumber(remaining)
    renumber(destination)
    source.queue_revision += 1
    target.queue_revision += 1
    now = utcnow()
    updated = revise(job, updated_at=now, history=(*job.history, HistoryEntry(
        action="move", at=now, actor=Author(id=actor.id, username=actor.username),
        details={"from_computer": str(source.id), "to_computer": str(target.id), "position": position},
    )))
    save_record(root, f"{entry.path}/{JOB_RECORD}", updated, expected_revision=job.revision)
    entry = replace(entry, record=updated)
    index.entries[entry.id] = entry
    db.flush()
    return {"job": tree_job_info(db, index, entry), "from_queue": queue_info(db, source, index), "to_queue": queue_info(db, target, index)}


def change_tree_queue(sessions, root: Path, volume_id: UUID, job_id: UUID, user: User, revision: int, kind: Literal["retry", "cancel"]):
    from orca_server.jobs.dependencies import refresh_tree_dependents, tree_readiness

    with sessions.begin() as db:
        index = refresh_tree(db, root, volume_id)
        lock_jobs(db, (job_id,))
        entry = index.get(job_id)
        if entry is None or not isinstance(entry.record, JobRecord):
            raise ApiError(404, "job_not_found", "Job not found")
        job = entry.record
        slot = db.get(QueueEntry, job.id)
        active = db.get(Reservation, job.latest_attempt_id) if job.latest_attempt_id else None
        if kind == "cancel" and (job.status == "cancelled" or (active and active.stop_command_id)):
            return
        if entry.archived or job.revision != revision or slot is None:
            raise ApiError(409, "job_conflict", "Job state or revision has changed")
        status, block_reason = "cancelled", None
        if kind == "retry":
            if job.status not in RETRYABLE_STATES or job.manifest is None:
                raise ApiError(409, "invalid_job_state", RETRY_STATE_ERROR)
            verify_input_files(root, entry.path, job.manifest)
            status, block_reason = tree_readiness(index, job)
        queue_lock(db)
        computer = validate_computer(db, slot.computer_id) if kind == "retry" else get_computer(db, slot.computer_id)
        if kind == "cancel" and active:
            if job.status not in {"preparing", "running"}:
                raise ApiError(409, "invalid_job_state", "Job cannot be stopped in its current state")
            active.stop_command_id = uuid4()
            now = utcnow()
            active.stop_requested_at = now
            updated = revise(job, updated_at=now, history=(*job.history, HistoryEntry(
                action="stop_requested", at=now, actor=Author(id=user.id, username=user.username),
                details={"command_id": str(active.stop_command_id), "attempt_id": str(active.attempt_id)},
            )))
            save_record(root, f"{entry.path}/{JOB_RECORD}", updated, expected_revision=job.revision)
            computer.queue_revision += 1
            return
        if kind == "cancel" and (job.status not in WAITING_STATES or slot.position is None):
            raise ApiError(409, "invalid_job_state", "Only waiting calculations or an active process can be cancelled")
        now = utcnow()
        saved = revise(job, status=status, reason=block_reason["message"] if block_reason else None,
                       block_reason=block_reason, updated_at=now,
                       status_changed_at=now, history=(*job.history, HistoryEntry(
                           action=kind, at=now, actor=Author(id=user.id, username=user.username))))
        operation = Submission(id=uuid4(), volume_id=volume_id, job_path=entry.path, previous_revision=revision,
                               job=saved, computer_id=computer.id, queue_revision=computer.queue_revision,
                               previous_position=slot.position, position=_next_position(db, computer.id) if kind == "retry" else None,
                               kind=kind)
        save_record(root, operation.path, operation)
        _confirm_submission(db, root, operation)
        refresh_tree_dependents(db, root, volume_id, job.id)
    _remove_submission(root, operation)
