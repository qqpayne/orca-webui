from base64 import b64encode
from contextlib import ExitStack
from pathlib import PurePosixPath
from uuid import UUID, uuid5

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse
from sqlalchemy import select

from orca_server.api import dto
from orca_server.api.errors import ApiError
from orca_server.api.input import storage, tree_file_info, tree_file_response
from orca_server.api.jobs import tree_job
from orca_server.api.projects import project_tree
from orca_server.auth.dependencies import browser_user
from orca_server.db import utcnow
from orca_server.files.logs import confirmed_attempt_log, get_log, log_line_offset, log_object_id
from orca_server.files.metadata import AttemptRecord, MetadataError
from orca_server.files.paths import open_regular
from orca_server.files.manifests import entries, entry_info
from orca_server.jobs.attempts import get_attempt, summary
from orca_server.jobs.drafts import get_job
from orca_server.models.attempts import Attempt, Reservation
from orca_server.models.identity import User
from orca_server.models.jobs import ManifestEntry, Job
from orca_server.models.monitoring import ResultCheck
from orca_server.models.storage import FileBlob
from orca_server.monitoring.summary import stored_final_metrics
from orca_server.monitoring.checks import classify_input

router = APIRouter(tags=["attempts"])


def elapsed(attempt: Attempt):
    return (max(0, ((attempt.process_finished_at or utcnow()) - attempt.started_at).total_seconds())
            if attempt.started_at else None)


def checks(db, attempt_id):
    return [{"key": check.check_key, "required": check.required, "status": check.status,
             "evidence": check.evidence, "checked_at": check.checked_at}
            for check in db.scalars(select(ResultCheck).where(ResultCheck.attempt_id == attempt_id).order_by(ResultCheck.check_key))]


def current_checks(db, attempt: Attempt, files):
    result = checks(db, attempt.id)
    if result:
        return result
    job = db.get(Job, attempt.job_id)
    entry = db.scalar(select(ManifestEntry).where(ManifestEntry.manifest_id == attempt.prepared_manifest_id,
                                                  ManifestEntry.relative_path == job.main_input_path))
    required = {"technical", "error_markers"}
    if entry is not None:
        try:
            text = files.blob_path(entry.blob_id).read_text(encoding="utf-8")
            required.update(classify_input(text))
        except (OSError, UnicodeError):
            required.add("applicability")
    return [{"key": key, "required": True, "status": "not_run", "evidence": {"message": "Awaiting complete result inventory and log"},
             "checked_at": None} for key in sorted(required)]



def scoped_entry(db, attempt: Attempt, entry_id: UUID):
    entry = db.get(ManifestEntry, entry_id)
    if entry is None or entry.manifest_id not in {attempt.prepared_manifest_id, attempt.result_manifest_id}:
        raise ApiError(404, "entry_not_found", "File does not belong to this attempt")
    return entry, db.get(FileBlob, entry.blob_id)


def tree_attempt(db, request, attempt_id):
    index = project_tree(request, db)
    try:
        entry = index.get(attempt_id)
    except MetadataError as exc:
        raise ApiError(409, "attempt_unavailable", str(exc)) from exc
    if entry and isinstance(entry.record, AttemptRecord):
        job = tree_job(index, entry.parent_id)
        if job is None:
            raise ApiError(409, "attempt_unavailable", "Calculation metadata is unavailable")
        return job, entry
    return None


def tree_attempt_summary(db, record):
    active = db.get(Reservation, record.id)
    return {**{field: getattr(record, field) for field in (
        "id", "number", "job_id", "computer_id", "state", "accepted_at", "started_at",
        "process_finished_at", "finalized_at", "orca_version", "technical_status",
    )}, "resources": {field: getattr(record, field) for field in ("nprocs", "memory_budget_mib", "maxcore_mib")},
        "stop_pending": bool(active and active.stop_command_id), "computer_name": record.computer_name}


def tree_attempt_files(job, attempt):
    prepared = []
    if job.record.manifest and job.record.manifest.id == attempt.record.prepared_manifest_id:
        prepared = [{"id": uuid5(attempt.id, "input:" + item.relative_path), **{
            key: value for key, value in tree_file_info(job, item).items() if key != "id"
        }} for item in job.record.manifest.files]
    result = [file.model_dump(exclude={"stored_path"}) for file in attempt.record.files]
    return {"prepared_input_entries": prepared, "result_entries": result,
            "executed_input_entry": next((item for item in result if item["kind"] == "executed_input"), None)}


def tree_attempt_file(job, attempt, entry_id):
    file = next((item for item in attempt.record.files if item.id == entry_id), None)
    if file:
        return attempt.path, file.stored_path, file.relative_path, file.size_bytes, file.sha256
    manifest = job.record.manifest
    if manifest and manifest.id == attempt.record.prepared_manifest_id:
        saved = next((item for item in manifest.files if uuid5(attempt.id, "input:" + item.relative_path) == entry_id), None)
        if saved:
            return job.path, saved.relative_path, saved.relative_path, saved.size_bytes, saved.sha256
    raise ApiError(404, "entry_not_found", "File does not belong to this attempt")


def tree_log(db, entry, channel):
    if channel not in {"stdout", "stderr"}:
        raise ApiError(404, "channel_not_found", "Log channel not found")
    sealed = next((file for file in entry.record.files if file.kind == channel), None)
    if sealed:
        return sealed.size_bytes, True
    active = db.get(Reservation, entry.id)
    return (getattr(active, f"{channel}_offset") if active else 0), False


def tree_checks(request, job, attempt):
    if attempt.record.checks:
        return attempt.record.checks
    required = {"technical", "error_markers"}
    try:
        if job.record.main_input_path:
            with open_regular(storage(request).root, f"{job.path}/{job.record.main_input_path}") as stream:
                required.update(classify_input(stream.read(4 * 1024 * 1024).decode("utf-8")))
    except (OSError, ValueError):
        required.add("applicability")
    return [{"key": key, "required": True, "status": "not_run", "evidence": None, "checked_at": None}
            for key in sorted(required)]


@router.get("/jobs/{job_id}/attempts", response_model=dto.Page[dto.AttemptSummary], response_model_exclude_unset=True)
def list_attempts(job_id: UUID, request: Request, cursor: int | None = Query(None, ge=0),
                  limit: int = Query(50, ge=1, le=200), _user: User = Depends(browser_user)):
    with request.app.state.sessions.begin() as db:
        index = project_tree(request, db)
        if tree_job(index, job_id):
            rows = sorted((entry.record for entry in index.entries.values()
                           if entry.parent_id == job_id and isinstance(entry.record, AttemptRecord)
                           and entry.record.number > (cursor or 0) and entry.id not in index.unavailable),
                          key=lambda record: record.number)
            return {"items": [tree_attempt_summary(db, record) for record in rows[:limit]],
                    "next_cursor": rows[limit - 1].number if len(rows) > limit else None}
        get_job(db, job_id)
        query = select(Attempt).where(Attempt.job_id == job_id).order_by(Attempt.number).limit(limit + 1)
        if cursor:
            query = query.where(Attempt.number > cursor)
        rows = db.scalars(query).all()
        return {"items": [summary(row) for row in rows[:limit]], "next_cursor": rows[limit - 1].number if len(rows) > limit else None}


@router.get("/attempts/{attempt_id}", response_model=dto.AttemptDetail, response_model_exclude_unset=True)
def detail(attempt_id: UUID, request: Request, _user: User = Depends(browser_user)):
    with request.app.state.sessions.begin() as db:
        if pair := tree_attempt(db, request, attempt_id):
            job, entry = pair
            record = entry.record
            return {**tree_attempt_summary(db, record), "checks": tree_checks(request, job, entry),
                    "provenance": [item for item in tree_attempt_files(job, entry)["prepared_input_entries"] if item.get("provenance")],
                    "elapsed_seconds": elapsed(record), "last_update": record.finalized_at or record.process_finished_at or record.started_at or record.reserved_at,
                "final_metrics": record.final_metrics}
        attempt = get_attempt(db, attempt_id)
        return {**summary(attempt), "checks": current_checks(db, attempt, storage(request)),
                "provenance": [entry_info(entry, blob) for entry, blob in entries(db, attempt.prepared_manifest_id) if entry.source_job_uuid],
                "elapsed_seconds": elapsed(attempt), "last_update": attempt.process_finished_at or attempt.started_at or attempt.reserved_at,
                "final_metrics": stored_final_metrics(db, attempt)}


@router.get("/attempts/{attempt_id}/files", response_model=dto.AttemptFiles, response_model_exclude_unset=True)
def files(attempt_id: UUID, request: Request, _user: User = Depends(browser_user)):
    with request.app.state.sessions.begin() as db:
        if pair := tree_attempt(db, request, attempt_id):
            return tree_attempt_files(*pair)
        attempt = get_attempt(db, attempt_id)
        prepared = [entry_info(entry, blob) for entry, blob in entries(db, attempt.prepared_manifest_id)]
        result = [entry_info(entry, blob) for entry, blob in entries(db, attempt.result_manifest_id)]
        return {"prepared_input_entries": prepared, "result_entries": result,
                "executed_input_entry": next((item for item in result if item["kind"] == "executed_input"), None)}


@router.get("/attempts/{attempt_id}/files/{entry_id}", response_class=FileResponse, responses=dto.FILE_RESPONSE)
def download(attempt_id: UUID, entry_id: UUID, request: Request, _user: User = Depends(browser_user)):
    with request.app.state.sessions.begin() as db:
        if pair := tree_attempt(db, request, attempt_id):
            parent, path, name, _, digest = tree_attempt_file(*pair, entry_id)
            response = tree_file_response(storage(request).root, parent, path, request.headers.get("range"))
            response.headers["X-File-SHA256"] = digest
            return response
        attempt = get_attempt(db, attempt_id)
        entry, blob = scoped_entry(db, attempt, entry_id)
        return FileResponse(storage(request).blob_path(blob.id), media_type="application/octet-stream",
                            filename=PurePosixPath(entry.relative_path).name, headers={"X-File-SHA256": blob.sha256})


def read_prefix(path, offset: int, count: int):
    if count == 0:
        return b""
    try:
        with path.open("rb") as stream:
            stream.seek(offset)
            data = stream.read(count)
        if len(data) != count:
            raise OSError
        return data
    except OSError:
        raise ApiError(503, "storage_unavailable", "Committed file bytes unavailable") from None


@router.get("/attempts/{attempt_id}/files/{entry_id}/text", response_model=dto.TextPage)
def text_file(attempt_id: UUID, entry_id: UUID, request: Request, offset: int = Query(0, ge=0),
              limit_bytes: int = Query(65536, ge=1, le=1024*1024), _user: User = Depends(browser_user)):
    with request.app.state.sessions.begin() as db:
        if pair := tree_attempt(db, request, attempt_id):
            parent, path, _, size, _ = tree_attempt_file(*pair, entry_id)
            position = min(offset, size)
            with open_regular(storage(request).root, f"{parent}/{path}") as stream:
                stream.seek(position)
                data = stream.read(min(limit_bytes, size - position))
            next_offset = position + len(data)
            return {"text": data.decode("utf-8", errors="replace"), "next_offset": next_offset, "eof": next_offset == size, "encoding": "utf-8"}
        attempt = get_attempt(db, attempt_id)
        _, blob = scoped_entry(db, attempt, entry_id)
        data = read_prefix(storage(request).blob_path(blob.id), offset, min(limit_bytes, max(0, blob.size_bytes - offset)))
        next_offset = min(blob.size_bytes, offset + len(data))
        return {"text": data.decode("utf-8", errors="replace"), "next_offset": next_offset, "eof": next_offset == blob.size_bytes, "encoding": "utf-8"}


def log_page_start(offset: int, size: int, limit_bytes: int, tail: bool) -> int:
    if tail:
        offset = max(offset, size - limit_bytes)
    return min(offset, size)


@router.get("/attempts/{attempt_id}/logs/{channel}", response_model=dto.LogPage, response_model_exclude_unset=True)
def log_page(attempt_id: UUID, channel: str, request: Request, offset: int = Query(0, ge=0),
             limit_bytes: int = Query(65536, ge=1, le=1024*1024), tail: bool = False,
             line: int | None = Query(None, ge=1),
             _user: User = Depends(browser_user)):
    """Read a byte range, a tail, or a window around a one-based line number."""
    with ExitStack() as opened:
        stream = None
        with request.app.state.sessions.begin() as db:
            if pair := tree_attempt(db, request, attempt_id):
                _, entry = pair
                size, sealed = tree_log(db, entry, channel)
                position = log_page_start(offset, size, limit_bytes, tail)
                if size and (line is not None or position < size):
                    stream, _ = opened.enter_context(confirmed_attempt_log(storage(request).root, entry.path, channel, size))
            else:
                get_attempt(db, attempt_id)
                log = get_log(db, attempt_id, channel, lock=True)
                size, sealed = log.committed_offset, log.final_blob_id is not None
                position = log_page_start(offset, size, limit_bytes, tail)
                if size and (line is not None or position < size):
                    files = storage(request)
                    blob_id = log_object_id(attempt_id, channel)
                    path = files.blob_path(blob_id)
                    if not path.exists():
                        path = files.part_path(blob_id)
                    stream = opened.enter_context(path.open("rb"))

        # The open descriptor pins the committed prefix while finding the requested line.
        location = {}
        if line is not None:
            if stream is None:
                raise ApiError(404, "log_line_not_found", "The requested line is outside the committed log")
            line_offset = log_line_offset(stream, size, line)
            location["line_offset"] = line_offset
            position = max(0, line_offset - min(4096, limit_bytes // 4))
        data = b""
        if stream is not None:
            count = min(limit_bytes, size - position)
            stream.seek(position)
            data = stream.read(count)
            if len(data) != count:
                raise OSError("Committed log prefix is incomplete")
        return {"data_base64": b64encode(data).decode("ascii"), "next_offset": position + len(data),
                "committed_offset": size, "final": sealed, **location}


@router.get("/attempts/{attempt_id}/progress", response_model=dto.ProgressInfo)
def progress(attempt_id: UUID, request: Request, node_id: str | None = None,
             _user: User = Depends(browser_user)):
    with ExitStack() as opened:
        stream = None
        with request.app.state.sessions.begin() as db:
            pair = tree_attempt(db, request, attempt_id)
            files = storage(request)
            if pair:
                _, entry = pair
                record = entry.record
                updated = record.finalized_at or (record.events[-1].at if record.events else record.reserved_at)
                size, sealed = tree_log(db, entry, "stdout")
                if size:
                    stream, size = opened.enter_context(confirmed_attempt_log(files.root, entry.path, "stdout", size))
            else:
                record = get_attempt(db, attempt_id)
                log = get_log(db, attempt_id, "stdout", lock=True)
                updated, size, sealed = log.updated_at, log.committed_offset, log.final_blob_id is not None
                if size:
                    object_id = log_object_id(attempt_id, "stdout")
                    path = files.blob_path(object_id)
                    if not path.exists():
                        path = files.part_path(object_id)
                    stream = opened.enter_context(path.open("rb"))
        # The open descriptor pins the confirmed prefix across project moves or deletion.
        return {**request.app.state.progress.read(attempt_id, stream, size, sealed, node_id),
                "elapsed_seconds": elapsed(record),
                "last_update": updated, "final": record.finalized_at is not None}
