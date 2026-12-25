from pathlib import PurePosixPath
from typing import Literal
from uuid import UUID
from sqlalchemy import select
from fastapi import APIRouter, Depends, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import AwareDatetime, BaseModel, Field, model_validator

from orca_server.api import dto
from orca_server.api.errors import ApiError
from orca_server.api.input import read_chunk, storage, tree_file_response
from orca_server.api.projects import project_tree
from orca_server.auth.dependencies import agent_computer, bind_installation, installed_computer
from orca_server.db import queue_lock
from orca_server.files.logs import append_log, get_log, log_object_id, seal_log
from orca_server.files.manifests import entries, entry_info, input_descriptor
from orca_server.files.transfers import append_chunk, get_transfer, transfer_info
from orca_server.jobs import attempts, dispatch, finalize, tree_agent
from orca_server.models.attempts import Reservation
from orca_server.models.identity import Computer
from orca_server.models.jobs import Job, Manifest, ManifestEntry
from orca_server.models.storage import FileBlob
from orca_server.monitoring.ingest import parse_progress

router = APIRouter(prefix="/agent", tags=["agent"])


class Poll(BaseModel):
    installation_id: UUID
    agent_version: str = Field(max_length=128)
    orca_version: str | None = Field(default=None, max_length=128)
    configured_cores: int = Field(gt=0, le=2**63-1)
    configured_memory_mib: int = Field(gt=0, le=2**63-1)
    cpu_pct: float | None = Field(default=None, ge=0, le=100)
    ram_used_bytes: int | None = Field(default=None, ge=0, le=2**63-1)
    ram_total_bytes: int | None = Field(default=None, ge=0, le=2**63-1)
    disk_free_bytes: int | None = Field(default=None, ge=0, le=2**63-1)
    disk_total_bytes: int | None = Field(default=None, ge=0, le=2**63-1)
    observed_at: AwareDatetime
    boot_id: UUID
    local_attempt_id: UUID | None = None
    local_state: str | None = None
    ready_for_assignment: bool
    last_receipt_id: UUID | None = None
    health_code: Literal["local_io_error", "server_exchange_deferred", "attempt_processing_deferred"] | None = None

    @model_validator(mode="after")
    def resource_ranges(self):
        for used, total in [(self.ram_used_bytes, self.ram_total_bytes), (self.disk_free_bytes, self.disk_total_bytes)]:
            if used is not None and total is not None and used > total:
                raise ValueError("Resource utilization exceeds total")
        return self


class Accept(BaseModel):
    manifest_id: UUID
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class Authorization(BaseModel):
    manifest_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    executed_input_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    orca_version: str = Field(min_length=1, max_length=128)
    nprocs: int = Field(gt=0, le=2**63-1)
    memory_budget_mib: int = Field(gt=0, le=2**63-1)
    maxcore_mib: int = Field(gt=0, le=2**63-1)


class Event(BaseModel):
    seq: int = Field(gt=0, le=2**63-1)
    kind: Literal["started", "terminal", "stop_applied", "agent_problem", "inventory_complete"]
    observed_at: AwareDatetime
    payload: dict


class FileMetadata(BaseModel):
    size_bytes: int = Field(ge=0, le=2**63-1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class InventoryEntry(FileMetadata):
    client_transfer_id: UUID
    kind: Literal["work_file", "executed_input", "stdout", "stderr"]
    relative_path: str = Field(min_length=1, max_length=4096)


class Diagnostic(BaseModel):
    code: str = Field(max_length=128)
    relative_path: str | None = Field(default=None, max_length=4096)
    message: str = Field(max_length=4096)


class Inventory(BaseModel):
    manifest_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    entries: list[InventoryEntry]
    diagnostics: list[Diagnostic]


class Finalize(BaseModel):
    manifest_id: UUID
    manifest_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    terminal_event_seq: int = Field(gt=0, le=2**63-1)


def tree_attempt(db, request, attempt_id, computer):
    if db.get(Reservation, attempt_id) is None:
        return None
    return tree_agent.lookup(db, storage(request).root, project_tree(request, db), attempt_id, computer)


@router.post("/poll", response_model=dto.PollInfo, response_model_exclude_unset=True)
def poll(data: Poll, request: Request, computer: Computer = Depends(agent_computer)):
    bind_installation(request.app.state.sessions, computer.id, data.installation_id)
    with request.app.state.sessions.begin() as db:
        state = request.app.state
        live = db.scalar(select(Reservation.attempt_id).where(Reservation.computer_id == computer.id))
        index = project_tree(request, db) if live or data.last_receipt_id else None
        result, error = dispatch.poll(db, computer.id, data, state.settings.server.heartbeat_seconds, index)
    if error:
        raise error
    if data.ready_for_assignment and result["assignment"] is None and not data.local_attempt_id and not result["message"]:
        result["assignment"] = dispatch.reserve_tree_job(state.sessions, state.settings.server.file_root, state.volume_id,
                                                         computer.id, data.installation_id, state.file_operation_diagnostics)
    return result


@router.get("/attempts/{attempt_id}", response_model=dto.AgentStatus, response_model_exclude_unset=True)
def attempt_status(attempt_id: UUID, request: Request, computer: Computer = Depends(installed_computer)):
    with request.app.state.sessions.begin() as db:
        active = tree_attempt(db, request, attempt_id, computer)
        if active:
            return active.status()
        receipt = finalize.existing_receipt(db, attempt_id, computer)
        if receipt is not None:
            return {"state": receipt.outcome, "receipt": finalize.receipt_info(receipt), "stop": None}
        return attempts.attempt_status(db, attempts.get_attempt(db, attempt_id, computer))


@router.post("/attempts/{attempt_id}/accept", response_model=dto.AgentStatus, response_model_exclude_unset=True)
def accept(attempt_id: UUID, data: Accept, request: Request, computer: Computer = Depends(installed_computer)):
    with request.app.state.sessions.begin() as db:
        active = tree_attempt(db, request, attempt_id, computer)
        if active:
            return tree_agent.accept(active, data.manifest_id, data.digest)
        queue_lock(db)
        return attempts.accept(db, attempts.get_attempt(db, attempt_id, computer, lock=True), data.manifest_id, data.digest)


@router.get("/attempts/{attempt_id}/input-manifest", response_model=dto.InputManifest, response_model_exclude_unset=True)
def input_manifest(attempt_id: UUID, request: Request, computer: Computer = Depends(installed_computer)):
    with request.app.state.sessions.begin() as db:
        active = tree_attempt(db, request, attempt_id, computer)
        if active:
            return active.describe_input()
        attempt = attempts.get_attempt(db, attempt_id, computer)
        manifest = db.get(Manifest, attempt.prepared_manifest_id)
        job = db.get(Job, attempt.job_id)
        return {**input_descriptor(db, manifest, job.main_input_path), "digest": manifest.digest,
                "provenance": [entry_info(entry, blob) for entry, blob in entries(db, manifest.id) if entry.source_job_uuid]}


@router.get("/attempts/{attempt_id}/input-files/{entry_id}", response_class=FileResponse, responses=dto.FILE_RESPONSE)
def input_file(attempt_id: UUID, entry_id: UUID, request: Request, computer: Computer = Depends(installed_computer)):
    with request.app.state.sessions.begin() as db:
        active = tree_attempt(db, request, attempt_id, computer)
        if active:
            item = next((entry for entry in active.describe_input()["entries"] if entry["entry_id"] == str(entry_id)), None)
            if item is None:
                raise ApiError(404, "entry_not_found", "Input file not found")
            response = tree_file_response(active.root, active.job.path, item["relative_path"], request.headers.get("range"))
            response.headers["X-File-SHA256"] = item["sha256"]
            return response
        attempt = attempts.get_attempt(db, attempt_id, computer)
        entry = db.get(ManifestEntry, entry_id)
        if entry is None or entry.manifest_id != attempt.prepared_manifest_id:
            raise ApiError(404, "entry_not_found", "Input file not found")
        blob = db.get(FileBlob, entry.blob_id)
        return FileResponse(storage(request).blob_path(blob.id), media_type="application/octet-stream",
                            filename=PurePosixPath(entry.relative_path).name, headers={"X-File-SHA256": blob.sha256})


@router.post("/attempts/{attempt_id}/authorize-launch", response_model=dto.LaunchPermission, response_model_exclude_unset=True)
def authorize(attempt_id: UUID, data: Authorization, request: Request, computer: Computer = Depends(installed_computer)):
    with request.app.state.sessions.begin() as db:
        active = tree_attempt(db, request, attempt_id, computer)
        if active:
            return tree_agent.authorize(active, data)
        queue_lock(db)
        return attempts.authorize(db, attempts.get_attempt(db, attempt_id, computer, lock=True), data)


@router.post("/attempts/{attempt_id}/events", response_model=dto.AgentStatus, response_model_exclude_unset=True)
def event(attempt_id: UUID, data: Event, request: Request, computer: Computer = Depends(installed_computer)):
    with request.app.state.sessions.begin() as db:
        active = tree_attempt(db, request, attempt_id, computer)
        if active:
            return tree_agent.event(active, data)
        queue_lock(db)
        return attempts.event(db, attempts.get_attempt(db, attempt_id, computer, lock=True), data)


@router.get("/attempts/{attempt_id}/stop", response_model=dto.StopInfo, response_model_exclude_unset=True)
def stop(attempt_id: UUID, request: Request, computer: Computer = Depends(installed_computer)):
    with request.app.state.sessions.begin() as db:
        active = tree_attempt(db, request, attempt_id, computer)
        if active:
            return {"stop": tree_agent.stop_info(active.reservation)}
        return {"stop": dispatch.stop_info(attempts.get_attempt(db, attempt_id, computer))}


@router.get("/attempts/{attempt_id}/logs/{channel}/status", response_model=dto.LogStatus, response_model_exclude_unset=True)
def log_status(attempt_id: UUID, channel: str, request: Request, computer: Computer = Depends(installed_computer)):
    with request.app.state.sessions.begin() as db:
        active = tree_attempt(db, request, attempt_id, computer)
        if active:
            return tree_agent.log_status(active, channel)
        attempts.get_attempt(db, attempt_id, computer)
        stream = get_log(db, attempt_id, channel)
        blob = db.get(FileBlob, stream.final_blob_id) if stream.final_blob_id else None
        return {"committed_offset": stream.committed_offset, "sealed": blob is not None,
                "sha256": blob.sha256 if blob else None}


@router.put("/attempts/{attempt_id}/logs/{channel}/chunks", response_model=dto.OffsetInfo, response_model_exclude_unset=True, openapi_extra=dto.CHUNK_OPENAPI)
async def log_chunk(attempt_id: UUID, channel: str, request: Request, computer: Computer = Depends(installed_computer)):
    offset, data, digest = await read_chunk(request)

    def write():
        with request.app.state.sessions.begin() as db:
            active = tree_attempt(db, request, attempt_id, computer)
            if active:
                return {"committed_offset": tree_agent.log_chunk(active, channel, offset, data, digest)}
            attempts.get_attempt(db, attempt_id, computer)
            stream = get_log(db, attempt_id, channel, lock=True)
            committed = append_log(storage(request), stream, offset, data, digest)
            return {"committed_offset": committed}

    result = await run_in_threadpool(write)
    # Parse after committing the durable cursor. A parser failure cannot undo that cursor.
    def parse():
        with request.app.state.sessions.begin() as db:
            if db.get(Reservation, attempt_id) is not None:
                return
            stream = get_log(db, attempt_id, channel, lock=True)
            files = storage(request)
            path = files.blob_path(log_object_id(attempt_id, channel)) if stream.final_blob_id else files.part_path(log_object_id(attempt_id, channel))
            parse_progress(db, stream, path)
    await run_in_threadpool(parse)
    return result


@router.post("/attempts/{attempt_id}/logs/{channel}/seal", response_model=dto.LogSeal, response_model_exclude_unset=True)
def log_seal(attempt_id: UUID, channel: str, data: FileMetadata, request: Request, computer: Computer = Depends(installed_computer)):
    with request.app.state.sessions.begin() as db:
        active = tree_attempt(db, request, attempt_id, computer)
        if active:
            return tree_agent.log_seal(active, channel, data.size_bytes, data.sha256)
        attempt = attempts.get_attempt(db, attempt_id, computer, lock=True)
        if attempt.state not in ("uploading", "succeeded", "failed", "interrupted", "cancelled"):
            raise ApiError(409, "invalid_attempt_state", "Logs can be sealed only after process completion")
        stream = get_log(db, attempt_id, channel, lock=True)
        blob = seal_log(db, storage(request), stream, data.size_bytes, data.sha256)
        parse_progress(db, stream, storage(request).blob_path(blob.id))
        return {"file_entry_id": log_object_id(attempt_id, channel), "size_bytes": blob.size_bytes, "sha256": blob.sha256, "sealed": True}


@router.post("/attempts/{attempt_id}/result-manifest", status_code=201, response_model=dto.InventoryInfo, response_model_exclude_unset=True)
def declare(attempt_id: UUID, data: Inventory, request: Request, response: Response, computer: Computer = Depends(installed_computer)):
    with request.app.state.sessions.begin() as db:
        active = tree_attempt(db, request, attempt_id, computer)
        if active:
            result, created = tree_agent.declare(active, data.manifest_digest,
                [entry.model_dump(mode="json") for entry in data.entries],
                [item.model_dump(mode="json", exclude_none=True) for item in data.diagnostics])
            response.status_code = 201 if created else 200
            return result
        attempt = attempts.get_attempt(db, attempt_id, computer, lock=True)
        result, created = finalize.declare_inventory(db, attempt, data.manifest_digest,
            [entry.model_dump(mode="json") for entry in data.entries],
            [item.model_dump(mode="json", exclude_none=True) for item in data.diagnostics])
        response.status_code = 201 if created else 200
        return result


@router.get("/attempts/{attempt_id}/result-manifest", response_model=dto.InventoryInfo, response_model_exclude_unset=True)
def inventory(attempt_id: UUID, request: Request, computer: Computer = Depends(installed_computer)):
    with request.app.state.sessions.begin() as db:
        active = tree_attempt(db, request, attempt_id, computer)
        if active:
            return tree_agent.inventory_info(active)
        attempt = attempts.get_attempt(db, attempt_id, computer)
        if attempt.result_manifest_id is None:
            raise ApiError(409, "inventory_missing", "Result manifest has not been declared")
        return finalize.inventory_info(db, db.get(Manifest, attempt.result_manifest_id))


@router.get("/attempts/{attempt_id}/transfers/{transfer_id}", response_model=dto.TransferInfo, response_model_exclude_unset=True)
def transfer_status(attempt_id: UUID, transfer_id: UUID, request: Request, computer: Computer = Depends(installed_computer)):
    with request.app.state.sessions.begin() as db:
        active = tree_attempt(db, request, attempt_id, computer)
        if active:
            return tree_agent.transfer_status(active, transfer_id)
        attempts.get_attempt(db, attempt_id, computer)
        return transfer_info(get_transfer(db, "attempt", attempt_id, transfer_id))


@router.put("/attempts/{attempt_id}/transfers/{transfer_id}/chunks", response_model=dto.OffsetInfo, response_model_exclude_unset=True, openapi_extra=dto.CHUNK_OPENAPI)
async def transfer_chunk(attempt_id: UUID, transfer_id: UUID, request: Request, computer: Computer = Depends(installed_computer)):
    offset, data, digest = await read_chunk(request)

    def write():
        with request.app.state.sessions.begin() as db:
            active = tree_attempt(db, request, attempt_id, computer)
            if active:
                return {"committed_offset": tree_agent.transfer_chunk(active, transfer_id, offset, data, digest)}
            attempts.get_attempt(db, attempt_id, computer)
            transfer = get_transfer(db, "attempt", attempt_id, transfer_id, lock=True)
            return {"committed_offset": append_chunk(storage(request), transfer, offset, data, digest)}

    return await run_in_threadpool(write)


@router.post("/attempts/{attempt_id}/transfers/{transfer_id}/complete", response_model=dto.PublishedResult, response_model_exclude_unset=True)
def transfer_complete(attempt_id: UUID, transfer_id: UUID, request: Request, computer: Computer = Depends(installed_computer)):
    with request.app.state.sessions.begin() as db:
        active = tree_attempt(db, request, attempt_id, computer)
        if active:
            return tree_agent.transfer_complete(active, transfer_id)
        attempt = attempts.get_attempt(db, attempt_id, computer, lock=True)
        transfer = get_transfer(db, "attempt", attempt_id, transfer_id, lock=True)
        return finalize.publish_result_file(db, storage(request), attempt, transfer)


def replay_finalize(receipt, data: Finalize):
    result = finalize.receipt_info(receipt)
    if receipt.manifest_id != data.manifest_id or receipt.manifest_digest != data.manifest_digest:
        raise ApiError(409, "manifest_conflict", "Finalization differs from saved receipt")
    return result


@router.post("/attempts/{attempt_id}/finalize", response_model=dto.Receipt, response_model_exclude_unset=True)
def finish(attempt_id: UUID, data: Finalize, request: Request, computer: Computer = Depends(installed_computer)):
    with request.app.state.sessions.begin() as db:
        active = tree_attempt(db, request, attempt_id, computer)
        if active:
            return tree_agent.finalize(db, active, data.manifest_id, data.manifest_digest, data.terminal_event_seq)
        receipt = finalize.existing_receipt(db, attempt_id, computer)
        if receipt is not None:
            return replay_finalize(receipt, data)
        try:
            attempt = attempts.get_attempt(db, attempt_id, computer, lock=True)
        except ApiError as exc:
            if exc.status == 404 and (receipt := finalize.existing_receipt(db, attempt_id, computer)) is not None:
                return replay_finalize(receipt, data)
            raise
        receipt = finalize.existing_receipt(db, attempt_id, computer)
        if receipt is not None:
            return replay_finalize(receipt, data)
        technical, checks = finalize.evaluate(db, storage(request), attempt, data.manifest_id, data.manifest_digest, data.terminal_event_seq)
    with request.app.state.sessions.begin() as db:
        queue_lock(db)
        receipt = finalize.existing_receipt(db, attempt_id, computer)
        if receipt is not None:
            return replay_finalize(receipt, data)
        attempt = attempts.get_attempt(db, attempt_id, computer, lock=True)
        return finalize.finalize(db, attempt, data.manifest_id, data.manifest_digest, data.terminal_event_seq, technical, checks)


@router.get("/attempts/{attempt_id}/receipt", response_model=dto.Receipt, response_model_exclude_unset=True)
def receipt(attempt_id: UUID, request: Request, computer: Computer = Depends(installed_computer)):
    with request.app.state.sessions.begin() as db:
        active = tree_attempt(db, request, attempt_id, computer)
        if active:
            if active.record.receipt is None:
                raise ApiError(409, "receipt_incomplete", "Terminal receipt is not yet available")
            return tree_agent.acknowledge_result(db, active, active.record)
        existing = finalize.existing_receipt(db, attempt_id, computer)
        if existing is None:
            attempts.get_attempt(db, attempt_id, computer)
            raise ApiError(409, "receipt_incomplete", "Terminal receipt is not yet available")
        return finalize.receipt_info(existing)
