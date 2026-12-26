import os
from pathlib import PurePosixPath
from urllib.parse import quote
from typing import Literal
from uuid import UUID, uuid5

from fastapi import APIRouter, Depends, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, StreamingResponse
from starlette.background import BackgroundTask
from pydantic import Field
from sqlalchemy import select

from orca_server.api import dto
from orca_server.api.errors import ApiError
from orca_server.api.jobs import Revision, tree_job
from orca_server.api.projects import project_tree
from orca_server.db import lock_jobs
from orca_server.auth.dependencies import browser_user
from orca_server.files.manifests import draft_files, remove_draft_entry
from orca_server.files.paths import PathError, flat_input_path, input_path, open_regular
from orca_server.files.storage import BLOCK_BYTES, Storage
from orca_server.files.transfers import (
    abandon_draft, append_chunk, append_draft_upload, begin_draft_upload, begin_transfer, complete_draft,
    complete_draft_upload, discard_draft_upload, get_transfer, load_draft_upload, pending_draft_uploads, transfer_info,
)
from orca_server.jobs.audit import audit
from orca_server.jobs.drafts import checked_path, get_job, input_info, require_draft, touch_job
from orca_server.models.identity import User
from orca_server.models.jobs import ManifestEntry
from orca_server.models.storage import FileBlob

router = APIRouter(prefix="/jobs/{job_id}/input", tags=["input"])


class TransferRequest(Revision):
    client_transfer_id: UUID
    relative_path: str = Field(min_length=1, max_length=4096)
    size_bytes: int = Field(ge=0, le=2**63-1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class AbandonRequest(Revision):
    confirm: Literal[True]


def storage(request: Request) -> Storage:
    return Storage(request.app.state.settings.server.file_root)


async def read_chunk(request: Request) -> tuple[int, bytes, str]:
    try:
        offset = int(request.headers["upload-offset"])
        length = int(request.headers["content-length"])
        digest = request.headers["x-chunk-sha256"]
    except (ValueError, KeyError):
        raise ApiError(400, "invalid_chunk_headers", "Upload-Offset, Content-Length and X-Chunk-SHA256 are required") from None
    if request.headers.get("content-type") != "application/octet-stream" or offset < 0 or length < 0:
        raise ApiError(400, "invalid_chunk_headers", "Invalid binary upload headers")
    if length > request.app.state.settings.server.chunk_bytes:
        raise ApiError(413, "chunk_too_large", "Chunk exceeds configured size limit")
    body = bytearray()
    async for block in request.stream():
        if len(body) + len(block) > length:
            raise ApiError(400, "length_mismatch", "Chunk exceeds declared length")
        body.extend(block)
    if len(body) != length:
        raise ApiError(400, "length_mismatch", "Chunk length mismatch")
    return offset, bytes(body), digest


def tree_input(request: Request, db, job_id: UUID):
    index = project_tree(request, db)
    lock_jobs(db, (job_id,))
    return index, tree_job(index, job_id)


def require_tree_draft(entry, revision=None):
    if entry.archived or entry.record.status != "draft" or (revision is not None and revision != entry.record.revision):
        raise ApiError(409, "job_conflict", "Job is frozen or its revision changed", {"revision": entry.record.revision})


def tree_transfer_info(upload):
    return {"transfer_id": upload.id, "client_transfer_id": upload.id, "relative_path": upload.relative_path,
            "size_bytes": upload.size_bytes, "sha256": upload.sha256, "committed_offset": upload.committed_offset,
            "expected_revision": upload.expected_revision, "filesystem": True, "state": "receiving" if upload.state == "publishing" else upload.state,
            "published_revision": upload.receipt["revision"] if upload.receipt else None}


def tree_file_info(entry, file):
    source = file.source
    return {"id": uuid5(entry.id, file.relative_path), "relative_path": file.relative_path, "kind": "input",
            "size_bytes": file.size_bytes, "sha256": file.sha256,
            "provenance": {"source_job_uuid": source.job_id, "source_attempt_uuid": source.attempt_id,
                           "source_path": source.relative_path, "source_digest": source.sha256} if source else None}


def tree_file_response(root, path, relative_path, byte_range=None):
    try:
        relative_path = input_path(relative_path)
    except PathError as exc:
        raise ApiError(422, "invalid_path", str(exc)) from exc
    try:
        with open_regular(root, f"{path}/{relative_path}") as source:
            stream = os.fdopen(os.dup(source.fileno()), "rb")
    except PathError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            raise ApiError(404, "entry_not_found", "File not found") from exc
        raise ApiError(409, "entry_unavailable", str(exc)) from exc
    name = quote(PurePosixPath(relative_path).name)
    size = os.fstat(stream.fileno()).st_size
    start, end = 0, size - 1
    headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{name}", "Accept-Ranges": "bytes"}
    if byte_range is not None:
        try:
            unit, bounds = byte_range.split("=", 1)
            first, last = bounds.split("-", 1)
            if unit != "bytes" or (not first and not last):
                raise ValueError
            start = int(first) if first else max(0, size - int(last))
            end = min(end, int(last)) if first and last else end
            if not 0 <= start <= end:
                raise ValueError
        except ValueError:
            stream.close()
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    length = end - start + 1
    headers["Content-Length"] = str(length)

    def blocks():
        remaining = length
        stream.seek(start)
        while remaining:
            data = stream.read(min(BLOCK_BYTES, remaining))
            if not data:
                break
            yield data
            remaining -= len(data)

    return StreamingResponse(blocks(), status_code=206 if byte_range is not None else 200,
                             media_type="application/octet-stream", headers=headers, background=BackgroundTask(stream.close))


@router.get("", response_model=dto.InputInfo, response_model_exclude_unset=True)
def list_input(job_id: UUID, request: Request, _user: User = Depends(browser_user)):
    with request.app.state.sessions.begin() as db:
        from orca_server.jobs.queries import tree_dependencies

        index, entry = tree_input(request, db, job_id)
        if entry:
            job = entry.record
            root = storage(request).root
            files = job.manifest.files if job.manifest else draft_files(root, entry.path)
            entries = [tree_file_info(entry, file) for file in files]
            return {"revision": job.revision, "main_input_path": job.main_input_path, "frozen": job.status != "draft",
                    "uploaded_entries": [item for item in entries if item["provenance"] is None],
                    "prepared_entries": entries if job.manifest and job.manifest.ready else None,
                    "dependencies": tree_dependencies(index, job),
                    "pending_transfers": [tree_transfer_info(item) for item in pending_draft_uploads(root, job_id)]}
        return input_info(db, get_job(db, job_id))


@router.post("/transfers", status_code=201, response_model=dto.TransferInfo, response_model_exclude_unset=True)
def begin(job_id: UUID, data: TransferRequest, request: Request, response: Response, _user: User = Depends(browser_user)):
    with request.app.state.sessions.begin() as db:
        _, entry = tree_input(request, db, job_id)
        if entry:
            try:
                relative = flat_input_path(data.relative_path)
            except PathError as exc:
                raise ApiError(422, "invalid_path", str(exc)) from exc
            upload, created = begin_draft_upload(storage(request).root, entry.path, entry.record, data.client_transfer_id,
                                                 relative, data.size_bytes, data.sha256, data.revision)
            response.status_code = 201 if created else 200
            return tree_transfer_info(upload)
        job = get_job(db, job_id, lock=True)
        require_draft(job)
        try:
            flat_input_path(data.relative_path)
        except PathError as exc:
            raise ApiError(422, "invalid_path", str(exc)) from exc
        transfer, created = begin_transfer(
            db, "draft", job_id, data.client_transfer_id, data.relative_path,
            "input", data.size_bytes, data.sha256, data.revision,
        )
        if created:
            require_draft(job, data.revision)
        response.status_code = 201 if created else 200
        return transfer_info(transfer)


@router.get("/transfers/{transfer_id}", response_model=dto.TransferInfo, response_model_exclude_unset=True)
def status(job_id: UUID, transfer_id: UUID, request: Request, _user: User = Depends(browser_user)):
    with request.app.state.sessions.begin() as db:
        _, entry = tree_input(request, db, job_id)
        if entry:
            return tree_transfer_info(load_draft_upload(storage(request).root, job_id, transfer_id))
        get_job(db, job_id)
        return transfer_info(get_transfer(db, "draft", job_id, transfer_id))


@router.put("/transfers/{transfer_id}/chunks", response_model=dto.OffsetInfo, response_model_exclude_unset=True, openapi_extra=dto.CHUNK_OPENAPI)
async def chunk(job_id: UUID, transfer_id: UUID, request: Request, _user: User = Depends(browser_user)):
    offset, data, digest = await read_chunk(request)

    def write():
        with request.app.state.sessions.begin() as db:
            _, entry = tree_input(request, db, job_id)
            if entry:
                require_tree_draft(entry)
                root = storage(request).root
                upload = append_draft_upload(root, load_draft_upload(root, job_id, transfer_id), offset, data, digest)
                return {"committed_offset": upload.committed_offset}
            job = get_job(db, job_id, lock=True)
            require_draft(job)
            transfer = get_transfer(db, "draft", job_id, transfer_id, lock=True)
            return {"committed_offset": append_chunk(storage(request), transfer, offset, data, digest)}

    return await run_in_threadpool(write)


@router.post("/transfers/{transfer_id}/complete", response_model=dto.PublishedInput, response_model_exclude_unset=True)
def complete(job_id: UUID, transfer_id: UUID, data: Revision, request: Request, user: User = Depends(browser_user)):
    with request.app.state.sessions.begin() as db:
        _, entry = tree_input(request, db, job_id)
        if entry:
            root = storage(request).root
            upload = load_draft_upload(root, job_id, transfer_id)
            if upload.receipt is None:
                require_tree_draft(entry)
            return complete_draft_upload(root, entry.path, entry.record, upload, data.revision)
        job = get_job(db, job_id, lock=True)
        transfer = get_transfer(db, "draft", job_id, transfer_id, lock=True)
        return complete_draft(db, storage(request), job, transfer, data.revision, user)


@router.delete("/transfers/{transfer_id}", response_model=dto.AbandonedTransfer, response_model_exclude_unset=True)
def abandon(job_id: UUID, transfer_id: UUID, data: AbandonRequest, request: Request, user: User = Depends(browser_user)):
    with request.app.state.sessions.begin() as db:
        _, entry = tree_input(request, db, job_id)
        if entry:
            root = storage(request).root
            upload = load_draft_upload(root, job_id, transfer_id)
            if upload.state != "abandoned":
                require_tree_draft(entry, data.revision)
            discard_draft_upload(root, upload)
            return {"state": "abandoned", "revision": entry.record.revision}
        job = get_job(db, job_id, lock=True)
        transfer = get_transfer(db, "draft", job_id, transfer_id, lock=True)
        result, delete_staging = abandon_draft(db, job, transfer, data.revision, user)
    if delete_staging:
        storage(request).abandon(transfer_id)
    return result


@router.delete("/files/{entry_id}", response_model=dto.RevisionInfo, response_model_exclude_unset=True)
def remove_input(job_id: UUID, entry_id: UUID, data: Revision, request: Request, user: User = Depends(browser_user)):
    with request.app.state.sessions.begin() as db:
        _, tree = tree_input(request, db, job_id)
        if tree:
            files = draft_files(storage(request).root, tree.path)
            path = next((file.relative_path for file in files if uuid5(tree.id, file.relative_path) == entry_id), None)
            if path is None:
                raise ApiError(404, "entry_not_found", "File not found")
    if tree:
        return mutate_input(request, user, job_id, path, None, data.revision)
    with request.app.state.sessions.begin() as db:
        job = get_job(db, job_id, lock=True)
        require_draft(job, data.revision)
        entry = db.get(ManifestEntry, entry_id)
        remove_draft_entry(db, job.draft_manifest_id, entry_id)
        if entry.relative_path == job.main_input_path:
            job.main_input_path = None
        from orca_server.jobs.dependencies import validate_targets
        db.flush()
        validate_targets(db, job)
        touch_job(job)
        audit(db, user.id, "job", job.id, "remove_input", relative_path=entry.relative_path)
        return {"revision": job.revision}


@router.get("/files", response_class=StreamingResponse, responses=dto.FILE_RESPONSE)
def download_path(job_id: UUID, relative_path: str, request: Request, _user: User = Depends(browser_user)):
    with request.app.state.sessions.begin() as db:
        _, entry = tree_input(request, db, job_id)
        if entry:
            known = ({file.relative_path for file in entry.record.manifest.files} if entry.record.manifest
                     else {file.relative_path for file in draft_files(storage(request).root, entry.path)})
            if relative_path not in known:
                raise ApiError(404, "entry_not_found", "File not found")
            return tree_file_response(storage(request).root, entry.path, relative_path)
        job = get_job(db, job_id)
        file_id = db.scalar(select(ManifestEntry.id).where(
            ManifestEntry.relative_path == relative_path,
            ManifestEntry.manifest_id == (job.frozen_manifest_id or job.draft_manifest_id),
        ))
        if file_id is None:
            raise ApiError(404, "entry_not_found", "File not found")
    return download_input(job_id, file_id, request, _user)


@router.get("/files/{entry_id}", response_class=FileResponse, responses=dto.FILE_RESPONSE)
def download_input(job_id: UUID, entry_id: UUID, request: Request, _user: User = Depends(browser_user)):
    with request.app.state.sessions.begin() as db:
        _, tree = tree_input(request, db, job_id)
        if tree:
            root = storage(request).root
            files = tree.record.manifest.files if tree.record.manifest else draft_files(root, tree.path)
            path = next((file.relative_path for file in files if uuid5(tree.id, file.relative_path) == entry_id), None)
            if path is None:
                raise ApiError(404, "entry_not_found", "File not found")
            return tree_file_response(root, tree.path, path)
        job = get_job(db, job_id)
        entry = db.get(ManifestEntry, entry_id)
        if entry is None or entry.manifest_id not in {job.frozen_manifest_id or job.draft_manifest_id, job.prepared_manifest_id}:
            raise ApiError(404, "entry_not_found", "File not found")
        blob = db.get(FileBlob, entry.blob_id)
        return FileResponse(storage(request).blob_path(blob.id), filename=PurePosixPath(entry.relative_path).name,
                            media_type="application/octet-stream", headers={"X-File-SHA256": blob.sha256})


class MoveInput(Revision):
    relative_path: str
    new_relative_path: str


def mutate_input(request: Request, user: User, job_id: UUID, relative: str, new_path: str | None, revision: int):
    from orca_server.files.recovery import clear_move
    from orca_server.jobs.history import change_tree_input

    state = request.app.state
    root = state.settings.server.file_root
    with state.sessions.begin() as db:
        index, entry = tree_input(request, db, job_id)
        if entry is None:
            raise ApiError(404, "job_not_found", "Filesystem job not found")
        updated, operation = change_tree_input(db, root, state.volume_id, index, entry, relative, new_path, revision, user)
    if operation:
        clear_move(root, operation)
    return {"revision": updated.record.revision, "relative_path": new_path}


class MovedInput(Revision):
    relative_path: str


@router.patch("/files", response_model=MovedInput)
def move_input_path(job_id: UUID, data: MoveInput, request: Request, user: User = Depends(browser_user)):
    return mutate_input(request, user, job_id, data.relative_path, data.new_relative_path, data.revision)


@router.delete("/files", response_model=dto.RevisionInfo)
def delete_input_path(job_id: UUID, relative_path: str, data: Revision, request: Request, user: User = Depends(browser_user)):
    return mutate_input(request, user, job_id, relative_path, None, data.revision)
