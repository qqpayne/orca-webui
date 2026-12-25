from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from orca_server.api.errors import ApiError
from orca_server.auth.dependencies import require_computer_scope
from orca_server.db import has_legacy_storage, utcnow
from orca_server.files.manifests import canonical_digest
from orca_server.files.metadata import ATTEMPT_RECORD, AgentEvent, AttemptRecord, revise, save_record
from orca_server.files.paths import open_directory
from orca_server.files.tree import create_directory_record
from orca_server.jobs.dispatch import assignment, reconcile_problem, stop_info
from orca_server.jobs.audit import audit
from orca_server.jobs.drafts import touch_job
from orca_server.models.attempts import Attempt, AttemptEvent
from orca_server.models.identity import Computer, User
from orca_server.models.jobs import Job, Manifest


def get_attempt(db: Session, attempt_id: UUID, computer: Computer | None = None, lock=False) -> Attempt:
    if not has_legacy_storage(db):
        raise ApiError(404, "attempt_not_found", "Attempt not found")
    attempt = db.get(Attempt, attempt_id, with_for_update=lock)
    if attempt is None:
        raise ApiError(404, "attempt_not_found", "Attempt not found")
    if computer is not None:
        require_computer_scope(computer, attempt.computer_id)
        if attempt.installation_id != computer.installation_id:
            raise ApiError(403, "wrong_installation", "Attempt belongs to a different installation")
    return attempt


def attempt_status(db: Session, attempt: Attempt) -> dict:
    return {"state": attempt.state, "last_acked_seq": attempt.last_event_seq,
            "assignment": assignment(db, attempt), "stop": stop_info(attempt)}


def accept(db: Session, attempt: Attempt, manifest_id: UUID, digest: str) -> dict:
    manifest = db.get(Manifest, attempt.prepared_manifest_id)
    if manifest.id != manifest_id or manifest.digest != digest:
        raise ApiError(409, "manifest_conflict", "Prepared manifest does not match reservation")
    if attempt.state == "reserved":
        attempt.state = "preparing"
        attempt.accepted_at = utcnow()
    return attempt_status(db, attempt)


def authorize(db: Session, attempt: Attempt, descriptor) -> dict:
    manifest = db.get(Manifest, attempt.prepared_manifest_id)
    if descriptor.manifest_digest != manifest.digest:
        raise ApiError(409, "manifest_conflict", "Prepared manifest digest differs")
    fields = ("executed_input_sha256", "orca_version", "nprocs", "memory_budget_mib", "maxcore_mib")
    if attempt.authorization_id is not None:
        if any(getattr(attempt, field) != getattr(descriptor, field) for field in fields):
            raise ApiError(409, "authorization_conflict", "Execution descriptor differs from authorized snapshot")
    elif attempt.state == "preparing" and attempt.stop_command_id is None:
        if descriptor.maxcore_mib != (3 * descriptor.memory_budget_mib) // (4 * descriptor.nprocs):
            raise ApiError(422, "invalid_resources", "Execution resource snapshot is inconsistent")
        for field in fields:
            setattr(attempt, field, getattr(descriptor, field))
        attempt.authorization_id = uuid4()
        attempt.launch_authorized_at = utcnow()
        attempt.state = "launch_authorized"
    elif attempt.stop_command_id is None:
        raise ApiError(409, "invalid_attempt_state", "Attempt is not ready for launch")
    return {
        "authorized": attempt.authorization_id is not None and attempt.stop_command_id is None
                      and attempt.state in ("launch_authorized", "running"),
        "authorization_id": attempt.authorization_id, "stop": stop_info(attempt), "state": attempt.state,
    }


def _event_digest(data) -> str:
    return canonical_digest({"kind": data.kind, "observed_at": data.observed_at.isoformat(), "payload": data.payload})


def _event_transition(state: str, authorization_id: UUID | None, stop_command_id: UUID | None, data):
    payload = data.payload
    if data.kind == "started":
        if state != "launch_authorized" or payload.get("authorization_id") != str(authorization_id):
            raise ApiError(409, "invalid_start", "Start does not match current authorization")
        return {"started_at": data.observed_at, "state": "running"}, "running"
    if data.kind == "terminal":
        if state == "uploading" or payload.get("no_active_process") is not True:
            raise ApiError(409, "invalid_terminal", "Terminal event requires confirmed process absence")
        reason = payload.get("reason")
        if reason not in {"exited", "launch_error", "external_interruption", "user_stop"}:
            raise ApiError(422, "invalid_terminal", "Unknown termination reason")
        if reason == "user_stop" and (stop_command_id is None or payload.get("applied_stop_command_id") != str(stop_command_id)):
            raise ApiError(409, "invalid_stop", "No matching applied stop command")
        exit_code = payload.get("exit_code")
        signal = payload.get("signal")
        if any(value is not None and (not isinstance(value, int) or isinstance(value, bool)) for value in (exit_code, signal)):
            raise ApiError(422, "invalid_terminal", "Invalid exit code or signal")
        return {
            "termination_reason": reason, "exit_code": exit_code, "signal": signal,
            "process_finished_at": data.observed_at, "state": "uploading",
        }, "transferring_results"
    if data.kind == "inventory_complete":
        digest_value = payload.get("manifest_digest")
        if state != "uploading" or not isinstance(digest_value, str) or len(digest_value) != 64:
            raise ApiError(409, "invalid_inventory", "Complete inventory requires a terminal attempt and digest")
    elif data.kind == "stop_applied":
        if stop_command_id is None or payload.get("command_id") != str(stop_command_id) or payload.get("no_active_process") is not True:
            raise ApiError(409, "invalid_stop", "Stop confirmation does not match the command")
    elif data.kind != "agent_problem":
        raise ApiError(422, "unknown_event", "Unsupported attempt event")
    return {}, None


def create_tree_attempt(root: Path, job_path: str, record: AttemptRecord) -> str:
    parent = f"{job_path}/attempts"
    with open_directory(root, parent, create=True):
        pass
    path = f"{parent}/{record.number:03d}"
    create_directory_record(root, path, record)
    return path


def persist_tree_event(root: Path, attempt_path: str, record: AttemptRecord, data,
                       authorization_id: UUID | None, stop_command_id: UUID | None) -> tuple[AttemptRecord, str | None]:
    digest = _event_digest(data)
    expected = len(record.events) + 1
    if data.seq < expected:
        if data.seq > 0 and record.events[data.seq - 1].sha256 == digest:
            state = {("started", "running"): "running", ("terminal", "uploading"): "transferring_results"}
            return record, state.get((data.kind, record.state)) if data.seq == expected - 1 else None
        raise ApiError(409, "event_conflict", "Event payload differs", {"expected_seq": expected})
    if data.seq != expected:
        raise ApiError(409, "event_gap", "Event sequence gap", {"expected_seq": expected})
    if record.finalized_at is not None:
        raise ApiError(409, "attempt_finalized", "Attempt is already finalized")
    changes, job_state = _event_transition(record.state, authorization_id, stop_command_id, data)
    entry = AgentEvent(seq=data.seq, kind=data.kind, at=data.observed_at, payload=data.payload, sha256=digest)
    updated = revise(record, events=(*record.events, entry), **changes)
    save_record(root, f"{attempt_path}/{ATTEMPT_RECORD}", updated, expected_revision=record.revision)
    return updated, job_state


def event(db: Session, attempt: Attempt, data) -> dict:
    payload = data.payload
    digest = _event_digest(data)
    expected = attempt.last_event_seq + 1
    if data.seq < expected:
        previous = db.get(AttemptEvent, (attempt.id, data.seq))
        if previous and previous.payload_digest == digest:
            return attempt_status(db, attempt)
        raise ApiError(409, "event_conflict", "Event payload differs", {"expected_seq": expected})
    if data.seq != expected:
        raise ApiError(409, "event_gap", "Event sequence gap", {"expected_seq": expected})
    if attempt.finalized_at:
        raise ApiError(409, "attempt_finalized", "Attempt is already finalized")
    job = db.get(Job, attempt.job_id, with_for_update=True)
    changes, job_state = _event_transition(attempt.state, attempt.authorization_id, attempt.stop_command_id, data)
    for field, value in changes.items():
        setattr(attempt, field, value)
    if job_state:
        job.state = job_state
        touch_job(job)
    if data.kind == "inventory_complete":
        computer = db.get(Computer, attempt.computer_id)
        if computer.health_message == "inventory_incomplete":
            computer.health_message = None
    elif data.kind == "agent_problem":
        computer = db.get(Computer, attempt.computer_id)
        code = payload.get("code")
        if code == "process_state_unknown":
            reconcile_problem(computer, "process_state_unknown")
        computer.health_message = code if isinstance(code, str) and code in {"process_state_unknown", "inventory_incomplete"} else "agent_problem"
    db.add(AttemptEvent(attempt_id=attempt.id, seq=data.seq, kind=data.kind, timestamp=data.observed_at,
                        payload_digest=digest, payload=payload))
    attempt.last_event_seq = data.seq
    attempt.last_event_digest = digest
    db.flush()
    return attempt_status(db, attempt)


def summary(attempt: Attempt) -> dict:
    return {**{key: getattr(attempt, key) for key in (
        "id", "number", "job_id", "computer_id", "state", "accepted_at", "started_at",
        "process_finished_at", "finalized_at", "orca_version", "technical_status",
    )}, "resources": {"nprocs": attempt.nprocs, "memory_budget_mib": attempt.memory_budget_mib, "maxcore_mib": attempt.maxcore_mib},
        "stop_pending": attempt.stop_command_id is not None and attempt.finalized_at is None}


def request_stop(db: Session, job: Job, attempt: Attempt, actor: User) -> None:
    attempt.stop_command_id = uuid4()
    attempt.stop_requested_at = utcnow()
    attempt.stop_requested_by = actor.id
    touch_job(job)
    computer = db.get(Computer, attempt.computer_id)
    computer.queue_revision += 1
    audit(db, actor.id, "job", job.id, "stop_requested", attempt_id=str(attempt.id), command_id=str(attempt.stop_command_id))
