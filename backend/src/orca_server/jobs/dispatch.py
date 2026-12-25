"""Reservation and reconnect handling under the scheduler transaction lock."""

from contextlib import suppress
import os
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from orca_server.api.errors import ApiError
from orca_server.db import has_legacy_storage, lock_jobs, queue_lock, utcnow
from orca_server.files.manifests import canonical_digest, clone_input, prepare_input_files, prepared_descriptor
from orca_server.files.metadata import (
    ATTEMPT_RECORD, JOB_RECORD, AttemptRecord, JobRecord, MetadataError, Record, RelativePath,
    read_record, revise, save_record,
)
from orca_server.files.paths import open_directory
from orca_server.files.tree import refresh_tree
from orca_server.jobs.drafts import touch_job
from orca_server.models.attempts import Attempt, AttemptReceipt, Reservation
from orca_server.models.identity import Computer
from orca_server.models.jobs import Job, Manifest, OperationReceipt, QueueEntry, WAITING_STATES
from orca_server.models.storage import LogStream


class ReservationIntent(Record):
    volume_id: UUID
    job_path: RelativePath
    previous_revision: int
    job: JobRecord
    attempt: AttemptRecord
    installation_id: UUID
    queue_revision: int
    position: int

    @property
    def path(self) -> str:
        return f".ops/reserve-{self.id}.json"

    @property
    def attempt_path(self) -> str:
        return f"{self.job_path}/attempts/{self.attempt.number:03d}"


def _confirm_reservation(db: Session, root: Path, intent: ReservationIntent) -> None:
    from orca_server.jobs.attempts import create_tree_attempt

    receipt = db.get(OperationReceipt, intent.id)
    if receipt is not None:
        if receipt.kind != "reserve" or receipt.volume_id != intent.volume_id:
            raise MetadataError(f"Reservation receipt conflicts with {intent.path}")
        return
    computer = db.get(Computer, intent.attempt.computer_id, with_for_update=True)
    slot = db.get(QueueEntry, intent.job.id, with_for_update=True)
    active = db.scalar(select(Reservation.attempt_id).where(
        (Reservation.computer_id == intent.attempt.computer_id) | (Reservation.job_id == intent.job.id),
    ))
    if (computer is None or not computer.active or computer.queue_paused or computer.reconciliation_required
        or computer.installation_id != intent.installation_id or computer.queue_revision != intent.queue_revision
        or slot is None or slot.volume_id != intent.volume_id or slot.computer_id != computer.id
        or slot.position != intent.position or active is not None or reservation(db, computer.id) is not None):
        raise MetadataError(f"Queue or computer changed before reservation for {intent.job_path}")
    record_path = f"{intent.job_path}/{JOB_RECORD}"
    current = read_record(root, record_path, JobRecord)
    if current.id != intent.job.id or (current != intent.job and current.revision != intent.previous_revision):
        raise MetadataError(f"Job changed before reservation for {intent.job_path}")
    try:
        existing = read_record(root, f"{intent.attempt_path}/{ATTEMPT_RECORD}", AttemptRecord)
    except FileNotFoundError:
        create_tree_attempt(root, intent.job_path, intent.attempt)
    else:
        if existing != intent.attempt:
            raise MetadataError(f"Conflicting saved attempt at {intent.attempt_path}")
    if current != intent.job:
        save_record(root, record_path, intent.job, expected_revision=intent.previous_revision)
    slot.position = None
    db.add(Reservation(attempt_id=intent.attempt.id, job_id=intent.job.id, volume_id=intent.volume_id,
                       computer_id=computer.id, installation_id=intent.installation_id,
                       manifest_id=intent.attempt.prepared_manifest_id, last_path=intent.attempt_path))
    computer.queue_revision += 1
    db.add(OperationReceipt(id=intent.id, volume_id=intent.volume_id, kind="reserve"))


def _remove_reservation_intent(root: Path, intent: ReservationIntent) -> None:
    with open_directory(root, ".ops") as directory, suppress(FileNotFoundError):
        os.unlink(intent.path.rsplit("/", 1)[-1], dir_fd=directory)
        os.fsync(directory)


def tree_assignment(job: JobRecord, attempt: AttemptRecord) -> dict:
    manifest = job.manifest
    return {
        "attempt_id": attempt.id, "job_id": job.id, "attempt_number": attempt.number,
        "computer_id": attempt.computer_id, "prepared_manifest_id": manifest.id,
        "manifest_digest": canonical_digest(prepared_descriptor(manifest)), "main_input_path": manifest.main_input_path,
        "reserved_at": attempt.reserved_at, "state": attempt.state,
    }


def reserve_tree_job(sessions, root: Path, volume_id: UUID, computer_id: UUID, installation_id: UUID,
                     blocked_jobs: dict[UUID, str]) -> dict | None:
    """Prepare bytes outside the queue lock and publish a recoverable reservation."""
    intent = None
    with sessions.begin() as db:
        index = refresh_tree(db, root, volume_id)
        computer = db.get(Computer, computer_id)
        current = db.scalar(select(Reservation).where(Reservation.computer_id == computer_id))
        if current:
            job = index.get(current.job_id)
            attempt = index.get(current.attempt_id)
            if (computer and not computer.reconciliation_required and current.installation_id == installation_id
                and job and attempt and isinstance(attempt.record, AttemptRecord) and attempt.record.state == "reserved"):
                return tree_assignment(job.record, attempt.record)
            return None
        if (computer is None or not computer.active or computer.installation_id != installation_id
            or computer.queue_paused or computer.reconciliation_required):
            return None
        queue_revision = computer.queue_revision
        waiting = db.scalars(select(QueueEntry).where(QueueEntry.computer_id == computer_id,
                             QueueEntry.volume_id == volume_id, QueueEntry.position.is_not(None)).order_by(QueueEntry.position)).all()
        for slot in waiting:
            if slot.job_id in blocked_jobs:
                continue
            try:
                entry = index.get(slot.job_id)
                if entry is None or not isinstance(entry.record, JobRecord) or entry.archived or entry.record.status not in WAITING_STATES:
                    continue
                lock_jobs(db, (entry.id, *(item.source_job_id for item in entry.record.dependencies)))
                job = prepare_input_files(root, entry.path, entry.record, index)
            except ApiError as exc:
                status = "waiting_dependency" if exc.code == "source_pending" else "blocked"
                details = exc.details or {}
                path = details.get("relative_path") or details.get("source_path")
                reason = f"{path}: {exc.message}" if path else exc.message
                if (entry.record.status, entry.record.reason) != (status, reason):
                    now = utcnow()
                    updated = revise(entry.record, status=status, reason=reason, updated_at=now, status_changed_at=now)
                    save_record(root, f"{entry.path}/{JOB_RECORD}", updated, expected_revision=entry.record.revision)
                continue
            except MetadataError:
                continue
            number = max((item.record.number for item in index.entries.values()
                          if isinstance(item.record, AttemptRecord) and item.record.job_id == job.id), default=0) + 1
            now = utcnow()
            attempt = AttemptRecord(id=uuid4(), job_id=job.id, number=number, computer_id=computer_id,
                                    computer_name=computer.name, state="reserved", reserved_at=now,
                                    prepared_manifest_id=job.manifest.id)
            updated = revise(job, status="preparing", updated_at=now, status_changed_at=now,
                             latest_attempt_id=attempt.id, reason=None, block_reason=None)
            intent = ReservationIntent(id=uuid4(), volume_id=volume_id, job_path=entry.path, previous_revision=job.revision,
                                       job=updated, attempt=attempt, installation_id=installation_id,
                                       queue_revision=queue_revision, position=slot.position)
            queue_lock(db)
            db.refresh(computer)
            db.refresh(slot)
            if computer.queue_revision != queue_revision or slot.position != intent.position:
                return None
            save_record(root, intent.path, intent)
            _confirm_reservation(db, root, intent)
            break
    if intent is None:
        return None
    _remove_reservation_intent(root, intent)
    return tree_assignment(intent.job, intent.attempt)


def recover_reservations(sessions, root: Path, volume_id: UUID) -> dict[UUID, str]:
    with open_directory(root, ".ops") as directory:
        names = sorted(name for name in os.listdir(directory) if name.startswith("reserve-") and name.endswith(".json"))
    conflicts = {}
    for name in names:
        intent = read_record(root, f".ops/{name}", ReservationIntent)
        if intent.volume_id != volume_id or intent.path != f".ops/{name}":
            raise MetadataError(f"Reservation intent conflicts with .ops/{name}")
        try:
            with sessions.begin() as db:
                index = refresh_tree(db, root, volume_id)
                lock_jobs(db, (intent.job.id,))
                if db.get(OperationReceipt, intent.id) is None:
                    from orca_server.files.manifests import verify_input_files

                    entry = index.get(intent.job.id)
                    if entry is None or entry.path != intent.job_path:
                        raise MetadataError(f"Reservation calculation missing from {intent.job_path}")
                    verify_input_files(root, intent.job_path, intent.job.manifest)
                queue_lock(db)
                _confirm_reservation(db, root, intent)
        except (ApiError, MetadataError, OSError) as exc:
            conflicts[intent.job.id] = exc.message if isinstance(exc, ApiError) else str(exc)
        else:
            _remove_reservation_intent(root, intent)
    return conflicts


def reservation(db: Session, computer_id: UUID):
    if not has_legacy_storage(db):
        return None
    return db.scalar(select(Attempt).where(Attempt.computer_id == computer_id, Attempt.finalized_at.is_(None)))


def assignment(db: Session, attempt: Attempt) -> dict:
    job = db.get(Job, attempt.job_id)
    manifest = db.get(Manifest, attempt.prepared_manifest_id)
    return {
        "attempt_id": attempt.id, "job_id": job.id, "attempt_number": attempt.number,
        "computer_id": attempt.computer_id, "prepared_manifest_id": manifest.id,
        "manifest_digest": manifest.digest, "main_input_path": job.main_input_path,
        "reserved_at": attempt.reserved_at, "state": attempt.state,
    }


def stop_info(attempt: Attempt) -> dict | None:
    if attempt.stop_command_id is None:
        return None
    return {"command_id": attempt.stop_command_id, "attempt_id": attempt.id, "requested_at": attempt.stop_requested_at}


def reserve(db: Session, computer: Computer) -> Attempt | None:
    if not has_legacy_storage(db) or not computer.active or computer.queue_paused or computer.reconciliation_required:
        return None
    if db.scalar(select(Reservation.attempt_id).where(Reservation.computer_id == computer.id)) is not None:
        return None
    from orca_server.jobs.dependencies import readiness, refresh_waiting
    from orca_server.jobs.queue import renumber, waiting_jobs

    waiting = waiting_jobs(db, computer.id)
    refresh_waiting(db, waiting)
    job = next((item for item in waiting if item.state == "queued"), None)
    if job is None:
        return None
    if job.prepared_manifest_id is None:
        _, _, aliases = readiness(db, job)
        prepared = clone_input(db, job.frozen_manifest_id, job.id, "prepared", job.main_input_path, aliases)
        job.prepared_manifest_id = prepared.id
    number = db.scalar(select(func.coalesce(func.max(Attempt.number), 0)).where(Attempt.job_id == job.id)) + 1
    attempt = Attempt(job_id=job.id, number=number, computer_id=computer.id,
                      installation_id=computer.installation_id, prepared_manifest_id=job.prepared_manifest_id, state="reserved")
    db.add(attempt)
    db.flush()
    for channel in ("stdout", "stderr"):
        db.add(LogStream(attempt_id=attempt.id, channel=channel))
    job.latest_attempt_id = attempt.id
    job.state = "preparing"
    job.queue_position = None
    touch_job(job)
    db.flush()
    renumber(waiting_jobs(db, computer.id))
    computer.queue_revision += 1
    return attempt


def reconcile_problem(computer: Computer, reason: str) -> ApiError:
    if not computer.reconciliation_required or computer.reconciliation_reason != reason:
        computer.queue_revision += 1
    computer.reconciliation_required = True
    computer.reconciliation_reason = reason
    return ApiError(409, "reconciliation_required", "Computer state requires operator reconciliation", {"reason": reason})


def poll(db: Session, computer_id: UUID, data, heartbeat: int, index=None):
    from orca_server.jobs.finalize import receipt_info
    from orca_server.jobs.tree_agent import stop_info as tree_stop

    queue_lock(db)
    computer = db.get(Computer, computer_id, with_for_update=True)
    if computer is None or not computer.active:
        raise ApiError(401, "agent_authentication_required", "Computer disabled")
    if computer.installation_id != data.installation_id:
        return None, reconcile_problem(computer, "installation_mismatch")
    computer.last_seen_at = utcnow()
    for name in ("orca_version", "configured_cores", "configured_memory_mib", "cpu_pct", "ram_used_bytes",
                 "ram_total_bytes", "disk_free_bytes", "disk_total_bytes", "observed_at"):
        setattr(computer, name, getattr(data, name))
    if data.health_code is not None or computer.health_message in {"local_io_error", "server_exchange_deferred", "attempt_processing_deferred"}:
        computer.health_message = data.health_code
    result = {
        "computer_id": computer.id, "server_time": utcnow(), "poll_after_ms": heartbeat * 1000,
        "assignment": None, "stop": None, "receipt": None,
        "message": computer.reconciliation_reason if computer.reconciliation_required else None,
    }
    if data.last_receipt_id:
        receipt = db.get(AttemptReceipt, data.last_receipt_id, with_for_update=True)
        if receipt is None or receipt.computer_id != computer.id or receipt.installation_id != data.installation_id:
            return None, reconcile_problem(computer, "unknown_receipt")
        if receipt.acknowledged_at is None:
            receipt.acknowledged_at = utcnow()
        if (not has_legacy_storage(db) or db.get(Job, receipt.job_uuid) is None) and (index is None or receipt.job_uuid not in index.entries):
            from orca_server.jobs.history import compact_receipt
            compact_receipt(receipt)
    active = reservation(db, computer.id)
    filesystem = db.scalar(select(Reservation).where(Reservation.computer_id == computer.id))
    if filesystem is not None:
        if index is None:
            return result, None
        job = index.get(filesystem.job_id)
        attempt = index.get(filesystem.attempt_id)
        if not job or not attempt or attempt.path != filesystem.last_path or filesystem.installation_id != data.installation_id:
            return None, reconcile_problem(computer, "filesystem_reservation_mismatch")
        if data.local_attempt_id == attempt.id or (data.local_attempt_id is None and attempt.record.state == "reserved"):
            result.update(assignment=tree_assignment(job.record, attempt.record), stop=tree_stop(filesystem))
            return result, None
        return None, reconcile_problem(computer, "local_attempt_missing" if not data.local_attempt_id else "unknown_local_attempt")
    if data.local_attempt_id:
        local = db.get(Attempt, data.local_attempt_id) if has_legacy_storage(db) else None
        if local is not None and local.computer_id == computer.id and local.installation_id == data.installation_id and local.finalized_at is None:
            result.update(assignment=assignment(db, local), stop=stop_info(local))
            return result, None
        receipt = db.scalar(select(AttemptReceipt).where(AttemptReceipt.attempt_uuid == data.local_attempt_id))
        if receipt is not None and receipt.computer_id == computer.id and receipt.installation_id == data.installation_id and receipt.file_descriptors is not None:
            result["receipt"] = receipt_info(receipt)
            return result, None
        return None, reconcile_problem(computer, "unknown_local_attempt")
    if active:
        if active.state != "reserved":
            return None, reconcile_problem(computer, "local_attempt_missing")
        result.update(assignment=assignment(db, active), stop=stop_info(active))
    elif data.ready_for_assignment and not computer.reconciliation_required:
        active = reserve(db, computer)
        if active is not None:
            result["assignment"] = assignment(db, active)
    return result, None
