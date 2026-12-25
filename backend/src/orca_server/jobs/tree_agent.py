"""Agent protocol operations for reservations backed by filesystem records."""

from contextlib import suppress
from dataclasses import dataclass
import os
from pathlib import Path
from uuid import UUID, uuid4, uuid5

from sqlalchemy import select

from orca_server.api.errors import ApiError
from orca_server.auth.dependencies import require_computer_scope
from orca_server.db import lock_jobs, queue_lock, utcnow
from orca_server.files.logs import append_attempt_log, confirmed_attempt_log, log_object_id
from orca_server.files.manifests import canonical_digest, prepared_descriptor, result_descriptor, verify_input_files
from orca_server.files.metadata import ATTEMPT_RECORD, JOB_RECORD, AttemptRecord, JobRecord, ResultFile, revise, save_record
from orca_server.files.paths import PathError, canonical_path, open_directory, open_regular, open_regular_at, validate_tree
from orca_server.files.storage import append_prefix, copy_regular, integrity_error, publish, reconcile_prefix, sha256_stream, validate_chunk
from orca_server.files.tree import TreeEntry, TreeIndex, refresh_tree
from orca_server.jobs.attempts import persist_tree_event
from orca_server.jobs.dispatch import tree_assignment
from orca_server.models.attempts import AttemptReceipt, Reservation
from orca_server.monitoring.checks import result_checks
from orca_server.monitoring.ingest import filesystem_samples
from orca_server.monitoring.parser import OrcaParser
from orca_server.models.identity import Computer


def stop_info(row: Reservation) -> dict | None:
    if row.stop_command_id is None:
        return None
    return {"command_id": row.stop_command_id, "attempt_id": row.attempt_id, "requested_at": row.stop_requested_at}


@dataclass
class TreeAttempt:
    root: Path
    job: TreeEntry
    attempt: TreeEntry
    reservation: Reservation

    @property
    def record(self) -> AttemptRecord:
        return self.attempt.record

    def change(self, **fields) -> AttemptRecord:
        updated = revise(self.record, **fields)
        save_record(self.root, f"{self.attempt.path}/{ATTEMPT_RECORD}", updated, expected_revision=self.record.revision)
        return updated

    def describe_input(self) -> dict:
        descriptor = prepared_descriptor(self.job.record.manifest)
        provenance = []
        for entry, file in zip(descriptor["entries"], sorted(self.job.record.manifest.files, key=lambda item: item.relative_path), strict=True):
            if file.source:
                provenance.append({"id": entry["entry_id"], "kind": "input", "relative_path": file.relative_path,
                                   "size_bytes": file.size_bytes, "sha256": file.sha256,
                                   "provenance": {"source_job_uuid": file.source.job_id, "source_attempt_uuid": file.source.attempt_id,
                                                  "source_path": file.source.relative_path, "source_digest": file.source.sha256}})
        return {**descriptor, "digest": canonical_digest(descriptor), "provenance": provenance}

    def status(self, attempt: AttemptRecord | None = None) -> dict:
        attempt = attempt or self.record
        return {"state": attempt.state, "last_acked_seq": self.reservation.last_event_seq,
                "assignment": tree_assignment(self.job.record, attempt), "stop": stop_info(self.reservation)}


def lookup(db, root: Path, index: TreeIndex, attempt_id: UUID, computer: Computer) -> TreeAttempt | None:
    row = db.get(Reservation, attempt_id, populate_existing=True)
    if row is None:
        return None
    require_computer_scope(computer, row.computer_id)
    if row.installation_id != computer.installation_id or computer.reconciliation_required:
        raise ApiError(409, "reconciliation_required", "Installation requires reconciliation")
    lock_jobs(db, (row.job_id,))
    attempt = index.get(attempt_id)
    job = index.get(row.job_id)
    if (attempt is None or not isinstance(attempt.record, AttemptRecord) or job is None
        or not isinstance(job.record, JobRecord) or job.archived or attempt.record.computer_id != row.computer_id
        or attempt.record.prepared_manifest_id != row.manifest_id or job.record.manifest is None
        or job.record.manifest.id != row.manifest_id or attempt.path != row.last_path):
        raise ApiError(409, "reservation_conflict", "Filesystem records differ from the saved reservation")
    return TreeAttempt(root, job, attempt, row)


def accept(active: TreeAttempt, manifest_id: UUID, digest: str) -> dict:
    descriptor = active.describe_input()
    if descriptor["manifest_id"] != str(manifest_id) or descriptor["digest"] != digest:
        raise ApiError(409, "manifest_conflict", "Prepared manifest does not match reservation")
    attempt = active.record
    if attempt.state == "reserved":
        attempt = active.change(state="preparing", accepted_at=utcnow())
    return active.status(attempt)


def authorize(active: TreeAttempt, descriptor) -> dict:
    if descriptor.manifest_digest != active.describe_input()["digest"]:
        raise ApiError(409, "manifest_conflict", "Prepared manifest digest differs")
    attempt = active.record
    row = active.reservation
    fields = ("executed_input_sha256", "orca_version", "nprocs", "memory_budget_mib", "maxcore_mib")
    if attempt.authorization_id is not None:
        if any(getattr(attempt, field) != getattr(descriptor, field) for field in fields):
            raise ApiError(409, "authorization_conflict", "Execution descriptor differs from authorized snapshot")
        if row.authorization_id is not None and row.authorization_id != attempt.authorization_id:
            raise ApiError(409, "authorization_conflict", "Saved launch authorization differs")
        row.authorization_id = attempt.authorization_id
    elif attempt.state == "preparing" and not row.stop_command_id and not row.authorization_id:
        if descriptor.maxcore_mib != (3 * descriptor.memory_budget_mib) // (4 * descriptor.nprocs):
            raise ApiError(422, "invalid_resources", "Execution resource snapshot is inconsistent")
        verify_input_files(active.root, active.job.path, active.job.record.manifest)
        attempt = active.change(state="launch_authorized", authorization_id=uuid4(),
                                **{field: getattr(descriptor, field) for field in fields})
        row.authorization_id = attempt.authorization_id
    elif row.stop_command_id is None:
        raise ApiError(409, "invalid_attempt_state", "Attempt is not ready for launch")
    return {"authorized": row.authorization_id is not None and row.stop_command_id is None
                          and attempt.state in ("launch_authorized", "running"),
            "authorization_id": row.authorization_id, "stop": stop_info(row), "state": attempt.state}


def event(active: TreeAttempt, data) -> dict:
    row = active.reservation
    attempt, status = persist_tree_event(active.root, active.attempt.path, active.record, data,
                                         row.authorization_id, row.stop_command_id)
    job = active.job.record
    if status is not None and job.status != status:
        now = utcnow()
        saved = revise(job, status=status, status_changed_at=now, updated_at=now)
        save_record(active.root, f"{active.job.path}/{JOB_RECORD}", saved, expected_revision=job.revision)
    row.last_event_seq = len(attempt.events)
    row.last_event_digest = attempt.events[-1].sha256
    return active.status(attempt)


def _sealed(active: TreeAttempt, kind: str) -> ResultFile | None:
    return next((file for file in active.record.files if file.kind == kind), None)


def _log_offset(active: TreeAttempt, channel: str) -> int:
    if channel not in {"stdout", "stderr"}:
        raise ApiError(404, "channel_not_found", "Log channel not found")
    return getattr(active.reservation, f"{channel}_offset")


def log_status(active: TreeAttempt, channel: str) -> dict:
    offset = _log_offset(active, channel)
    saved = _sealed(active, channel)
    return {"committed_offset": offset, "sealed": saved is not None, "sha256": saved.sha256 if saved else None}


def log_chunk(active: TreeAttempt, channel: str, offset: int, data: bytes, digest: str) -> int:
    committed = _log_offset(active, channel)
    if _sealed(active, channel) and offset + len(data) > committed:
        raise integrity_error("Log is sealed", committed)
    next_offset = append_attempt_log(active.root, active.attempt.path, channel, committed, offset, data, digest)
    setattr(active.reservation, f"{channel}_offset", next_offset)
    return next_offset


def log_seal(active: TreeAttempt, channel: str, size: int, digest: str) -> dict:
    committed = _log_offset(active, channel)
    if active.record.state != "uploading" or committed != size:
        raise integrity_error("Log must match the committed terminal prefix", committed)
    saved = _sealed(active, channel)
    if saved is not None and (saved.size_bytes, saved.sha256) != (size, digest):
        raise integrity_error("Sealed log metadata differs", committed)
    if saved is None:
        filename = f"logs/{channel}.log"
        if size == 0:
            with suppress(FileExistsError):
                publish(active.root, f"{active.attempt.path}/{filename}", lambda _: None)
        with open_directory(active.root, f"{active.attempt.path}/logs") as folder:
            with open_regular_at(folder, f"{channel}.log", writable=True) as stream:
                reconcile_prefix(stream, committed)
        with confirmed_attempt_log(active.root, active.attempt.path, channel, committed) as (stream, _):
            if sha256_stream(stream) != digest:
                raise integrity_error("Log checksum differs", committed)
        saved = ResultFile(id=log_object_id(active.record.id, channel), kind=channel,
                           relative_path=f"{channel}.log", stored_path=filename, size_bytes=size, sha256=digest)
        active.change(files=(*active.record.files, saved))
    return {"file_entry_id": saved.id, "size_bytes": size, "sha256": digest, "sealed": True}


def _transfer_entry(attempt: AttemptRecord, transfer_id: UUID) -> dict:
    result = next((entry for entry in attempt.declared_entries if entry["client_transfer_id"] == str(transfer_id)
                   and entry["kind"] not in {"stdout", "stderr"}), None)
    if result is None:
        raise ApiError(404, "transfer_not_found", "Result transfer not found")
    return result


def _result_id(attempt: AttemptRecord, transfer_id: UUID) -> UUID:
    return uuid5(attempt.id, f"result:{transfer_id}")


def transfer_status(active: TreeAttempt, transfer_id: UUID, attempt: AttemptRecord | None = None) -> dict:
    attempt = attempt or active.record
    entry = _transfer_entry(attempt, transfer_id)
    saved = any(file.id == _result_id(attempt, transfer_id) for file in attempt.files)
    committed = entry["size_bytes"] if saved else active.reservation.result_offsets.get(str(transfer_id), 0)
    return {"transfer_id": transfer_id, "client_transfer_id": transfer_id, "relative_path": entry["relative_path"],
            "size_bytes": entry["size_bytes"], "sha256": entry["sha256"], "committed_offset": committed,
            "expected_revision": None, "published_revision": 0 if saved else None,
            "state": "complete" if saved else "receiving"}


def inventory_info(active: TreeAttempt, attempt: AttemptRecord | None = None) -> dict:
    attempt = attempt or active.record
    if attempt.result_manifest_id is None:
        raise ApiError(409, "inventory_missing", "Result manifest has not been declared")
    rows = []
    for item in attempt.declared_entries:
        client_id = UUID(item["client_transfer_id"])
        if item["kind"] in {"stdout", "stderr"}:
            log = log_status(active, item["kind"])
            rows.append({"client_transfer_id": client_id, "transfer_id": None, "committed_offset": log["committed_offset"],
                         "state": "complete" if log["sealed"] else "receiving"})
        else:
            rows.append(transfer_status(active, client_id, attempt))
    return {"manifest_id": attempt.result_manifest_id, "digest": attempt.result_manifest_digest,
            "entries": attempt.declared_entries, "diagnostics": attempt.inventory_diagnostics, "transfers": rows}


def _require_inventory(attempt: AttemptRecord, digest: str) -> None:
    proof = next((event for event in reversed(attempt.events)
                  if event.kind == "inventory_complete" or (event.kind == "agent_problem" and event.payload.get("code") == "inventory_incomplete")), None)
    if proof is None or proof.kind != "inventory_complete" or proof.payload.get("manifest_digest") != digest:
        raise ApiError(409, "inventory_incomplete", "A complete current result inventory is required")


def declare(active: TreeAttempt, digest: str, entries: list[dict], diagnostics: list[dict]) -> tuple[dict, bool]:
    attempt = active.record
    if attempt.state != "uploading":
        raise ApiError(409, "invalid_attempt_state", "Result inventory requires terminal process state")
    _require_inventory(attempt, digest)
    document = result_descriptor(entries, diagnostics)
    if canonical_digest(document) != digest:
        raise ApiError(409, "manifest_digest_mismatch", "Result manifest digest differs")
    if attempt.result_manifest_id:
        if attempt.result_manifest_digest != digest:
            raise ApiError(409, "manifest_conflict", "A different terminal manifest has already been accepted")
        return inventory_info(active), False
    if len({item["client_transfer_id"] for item in entries}) != len(entries):
        raise ApiError(422, "duplicate_transfer_id", "Result transfer identities must be unique")
    try:
        for kind in ("work_file", "executed_input", "stdout", "stderr"):
            validate_tree([canonical_path(item["relative_path"]) for item in entries if item["kind"] == kind])
    except PathError as exc:
        raise ApiError(422, "invalid_inventory", str(exc)) from exc
    if any(sum(item["kind"] == channel for item in entries) != 1 for channel in ("stdout", "stderr")):
        raise ApiError(422, "invalid_inventory", "Both independent log channels are required")
    executed = [item for item in entries if item["kind"] == "executed_input"]
    if len(executed) > 1 or (attempt.authorization_id and (
        len(executed) != 1 or executed[0]["sha256"] != attempt.executed_input_sha256
        or executed[0]["relative_path"] != active.job.record.main_input_path
    )):
        raise ApiError(409, "executed_input_mismatch", "Executed input differs from authorization")
    saved = active.change(result_manifest_id=uuid4(), result_manifest_digest=digest,
                          declared_entries=document["entries"], inventory_diagnostics=document["diagnostics"])
    return inventory_info(active, saved), True


def _part_directory(active: TreeAttempt) -> str:
    return f".ops/result-{active.record.id}"


def transfer_chunk(active: TreeAttempt, transfer_id: UUID, offset: int, data: bytes, digest: str) -> int:
    status = transfer_status(active, transfer_id)
    committed = status["committed_offset"]
    if active.record.state != "uploading" or status["state"] == "complete" or offset + len(data) > status["size_bytes"]:
        raise integrity_error("Result transfer cannot accept this chunk", committed)
    validate_chunk(committed, offset, data, digest)
    folder = _part_directory(active)
    name = f"{transfer_id}.part"
    with open_directory(active.root, folder, create=True):
        if committed == 0:
            with suppress(FileExistsError):
                publish(active.root, f"{folder}/{name}", lambda _: None)
    with open_directory(active.root, folder) as directory, open_regular_at(directory, name, writable=True) as stream:
        committed = append_prefix(stream, committed, offset, data)
    active.reservation.result_offsets = {**active.reservation.result_offsets, str(transfer_id): committed}
    return committed


def _verify_saved_file(root: Path, path: str, size: int, digest: str) -> None:
    with open_regular(root, path) as stream:
        if os.fstat(stream.fileno()).st_size != size or sha256_stream(stream) != digest:
            raise ApiError(409, "result_integrity", "Saved result differs from the inventory", {"relative_path": path})


def transfer_complete(active: TreeAttempt, transfer_id: UUID) -> dict:
    item = _transfer_entry(active.record, transfer_id)
    status = transfer_status(active, transfer_id)
    size, digest = item["size_bytes"], item["sha256"]
    result_id = _result_id(active.record, transfer_id)
    if status["state"] != "complete":
        if active.record.state != "uploading" or status["committed_offset"] != size:
            raise integrity_error("Result upload is incomplete", status["committed_offset"])
        folder = _part_directory(active)
        name = f"{transfer_id}.part"
        part = f"{folder}/{name}"
        path = f"{'executed' if item['kind'] == 'executed_input' else 'results'}/{item['relative_path']}"
        target = f"{active.attempt.path}/{path}"
        with open_directory(active.root, folder, create=True):
            if size == 0:
                with suppress(FileExistsError):
                    publish(active.root, part, lambda _: None)
        with open_directory(active.root, folder) as directory, open_regular_at(directory, name, writable=True) as stream:
            reconcile_prefix(stream, size)
        with open_directory(active.root, target.rpartition("/")[0], create=True):
            try:
                copy_regular(active.root, part, target, size=size, digest=digest)
            except FileExistsError:
                _verify_saved_file(active.root, target, size, digest)
            except PathError as exc:
                raise ApiError(409, "result_integrity", str(exc)) from exc
        record = ResultFile(id=result_id, kind=item["kind"], relative_path=item["relative_path"], stored_path=path,
                            size_bytes=size, sha256=digest)
        active.change(files=(*active.record.files, record))
        with open_directory(active.root, folder) as directory, suppress(FileNotFoundError):
            os.unlink(name, dir_fd=directory)
            os.fsync(directory)
    return {"file_entry_id": result_id, "size_bytes": size, "sha256": digest, "state": "complete"}


def acknowledge_result(db, active: TreeAttempt, attempt: AttemptRecord) -> dict:
    receipt = attempt.receipt
    if receipt is None or attempt.finalized_at is None:
        raise ApiError(409, "receipt_incomplete", "Terminal receipt is not yet available")
    queue_lock(db)
    job = active.job.record
    if job.status != receipt["outcome"]:
        now = attempt.finalized_at
        saved = revise(job, status=receipt["outcome"], updated_at=now, status_changed_at=now, reason=None, block_reason=None)
        save_record(active.root, f"{active.job.path}/{JOB_RECORD}", saved, expected_revision=job.revision)
    if db.get(AttemptReceipt, UUID(receipt["receipt_id"])) is None:
        row = active.reservation
        db.add(AttemptReceipt(receipt_id=UUID(receipt["receipt_id"]), attempt_uuid=attempt.id, job_uuid=job.id,
                             computer_id=row.computer_id, installation_id=row.installation_id,
                             manifest_id=attempt.result_manifest_id, manifest_digest=receipt["manifest_digest"],
                             receipt_digest=receipt["receipt_digest"], outcome=receipt["outcome"],
                             finalized_at=attempt.finalized_at, file_descriptors=receipt["files"],
                             technical_status=receipt["technical_status"], checks=receipt["checks"]))
        computer = db.get(Computer, row.computer_id, with_for_update=True)
        computer.queue_revision += 1
        db.delete(row)
        from orca_server.jobs.dependencies import refresh_tree_dependents

        refresh_tree_dependents(db, active.root, row.volume_id, job.id)
    return receipt


def finalize(db, active: TreeAttempt, manifest_id: UUID, digest: str, terminal_seq: int) -> dict:
    attempt = active.record
    if (attempt.result_manifest_id, attempt.result_manifest_digest) != (manifest_id, digest):
        raise ApiError(409, "manifest_conflict", "Finalization differs from saved inventory")
    if attempt.receipt:
        return acknowledge_result(db, active, attempt)
    if attempt.state != "uploading":
        raise ApiError(409, "invalid_attempt_state", "Attempt is not in the terminal upload phase")
    _require_inventory(attempt, digest)
    if not 0 < terminal_seq <= len(attempt.events) or attempt.events[terminal_seq - 1].kind != "terminal":
        raise ApiError(409, "terminal_proof_missing", "Terminal event is required")
    files = []
    descriptors = []
    logs = {}
    for entry in attempt.declared_entries:
        kind = entry["kind"]
        file_id = log_object_id(attempt.id, kind) if kind in {"stdout", "stderr"} else _result_id(attempt, UUID(entry["client_transfer_id"]))
        saved = next((file for file in attempt.files if file.id == file_id), None)
        if saved is None or (saved.size_bytes, saved.sha256) != (entry["size_bytes"], entry["sha256"]):
            raise ApiError(409, "results_incomplete", "A declared result or sealed log is missing", {"relative_path": entry["relative_path"]})
        path = f"{active.attempt.path}/{saved.stored_path}"
        _verify_saved_file(active.root, path, saved.size_bytes, saved.sha256)
        if kind in {"stdout", "stderr"}:
            logs[kind] = active.root / path
        files.append(ResultFile.model_validate({**saved.model_dump(), "relative_path": entry["relative_path"]}))
        descriptors.append({key: entry[key] for key in ("kind", "relative_path", "size_bytes", "sha256")})
    with open_regular(active.root, f"{active.job.path}/{active.job.record.main_input_path}") as stream:
        main_input = stream.read(4 * 1024 * 1024 + 1)
    if len(main_input) > 4 * 1024 * 1024:
        raise ApiError(409, "input_changed", "Main input has changed")
    technical, checks = result_checks(attempt, logs["stdout"], logs["stderr"], main_input.decode("utf-8"))
    last_metrics = {}
    metric_names = {"final_energy", "neb_barrier", "scan_completed", "opt_rms_gradient", "opt_max_gradient"}
    for sample in filesystem_samples(active.root, active.attempt.path, active.reservation.stdout_offset,
                                     True, attempt.process_finished_at or utcnow(), OrcaParser()):
        if sample["kind"] in metric_names:
            last_metrics[sample["kind"]] = {key: sample[key] for key in ("kind", "value", "unit", "stage")}
    outcome = {"external_interruption": "interrupted", "user_stop": "cancelled"}.get(attempt.termination_reason)
    if outcome is None:
        outcome = "succeeded" if (technical == "succeeded" and not attempt.inventory_diagnostics
                                   and all(item["status"] == "pass" for item in checks if item["required"])) else "failed"
    now = utcnow()
    receipt = {"receipt_id": str(uuid4()), "attempt_id": str(attempt.id), "manifest_id": str(manifest_id),
               "manifest_digest": digest, "outcome": outcome, "finalized_at": now.isoformat(),
               "files": sorted(descriptors, key=lambda item: (item["kind"], item["relative_path"])),
               "technical_status": technical, "checks": checks}
    receipt["receipt_digest"] = canonical_digest(receipt)
    saved = active.change(state=outcome, finalized_at=now, technical_status=technical,
                          files=tuple(files), checks=tuple(checks), final_metrics=tuple(last_metrics.values()), receipt=receipt)
    return acknowledge_result(db, active, saved)


def recover_receipts(sessions, root: Path, volume_id: UUID) -> None:
    with sessions.begin() as db:
        index = refresh_tree(db, root, volume_id)
        rows = list(db.scalars(select(Reservation).where(Reservation.volume_id == volume_id)))
        for row in rows:
            attempt = index.entries.get(row.attempt_id)
            if attempt is None or not isinstance(attempt.record, AttemptRecord) or not attempt.record.receipt:
                continue
            job = index.get(row.job_id)
            if job is None or not isinstance(job.record, JobRecord):
                raise ApiError(409, "reservation_conflict", "Finalized attempt has no matching calculation")
            lock_jobs(db, (row.job_id,))
            acknowledge_result(db, TreeAttempt(root, job, attempt, row), attempt.record)
