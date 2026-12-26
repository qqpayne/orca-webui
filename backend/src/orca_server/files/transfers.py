"""Idempotent file transfer metadata. Object row locks serialize durable writes."""

from contextlib import suppress
import os
from pathlib import Path
from shutil import copyfileobj
from typing import Literal
from uuid import UUID, uuid5

from pydantic import Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from orca_server.api.errors import ApiError
from orca_server.db import utcnow
from orca_server.files.manifests import lock_blobs, publish_draft
from orca_server.files.metadata import (
    JOB_RECORD, HistoryEntry, InputFile, InputPath, JobRecord, MetadataError, Record, Sha256, read_record, revise, save_record,
)
from orca_server.files.paths import PathError, flat_input_path, input_path, open_directory, open_regular_at, storage_key
from orca_server.files.storage import BLOCK_BYTES, Storage, append_prefix, integrity_error, publish, reconcile_prefix, sha256_stream, validate_chunk
from orca_server.jobs.audit import audit
from orca_server.jobs.drafts import require_draft, touch_job, checked_path
from orca_server.models.identity import User
from orca_server.models.jobs import Job
from orca_server.models.storage import FileBlob, FileTransfer


class DraftUpload(Record):
    job_id: UUID
    relative_path: InputPath
    size_bytes: int = Field(ge=0)
    sha256: Sha256
    expected: InputFile | None
    expected_revision: int = Field(ge=0)
    committed_offset: int = Field(default=0, ge=0)
    state: Literal["receiving", "publishing", "complete", "abandoned"] = "receiving"
    receipt: dict | None = None

    @model_validator(mode="after")
    def valid_cursor(self):
        if self.committed_offset > self.size_bytes or (self.state == "complete") != (self.receipt is not None):
            raise ValueError("Invalid upload cursor or receipt")
        return self

    @property
    def folder(self) -> str:
        return f".uploads/{self.job_id}/{self.id}"

    @property
    def path(self) -> str:
        return f"{self.folder}/transfer.json"


def _destination(root: Path, job_path: str, relative_path: str) -> tuple[InputFile | None, os.stat_result | None]:
    parent, _, name = f"{job_path}/{input_path(relative_path)}".rpartition("/")
    try:
        with open_directory(root, parent) as folder, open_regular_at(folder, name) as stream:
            info = os.fstat(stream.fileno())
            digest = sha256_stream(stream)
            return InputFile(relative_path=relative_path, size_bytes=info.st_size, sha256=digest), info
    except FileNotFoundError:
        return None, None
    except PathError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            return None, None
        raise


def begin_draft_upload(root: Path, job_path: str, job: JobRecord, transfer_id: UUID, relative_path: str,
                       size: int, digest: str, revision: int) -> tuple[DraftUpload, bool]:
    try:
        flat_input_path(relative_path)
    except PathError as exc:
        raise ApiError(422, "invalid_path", str(exc)) from exc
    path = f".uploads/{job.id}/{transfer_id}/transfer.json"
    with open_directory(root, path.rpartition("/")[0], create=True):
        pass
    try:
        existing = read_record(root, path, DraftUpload)
    except FileNotFoundError:
        if job.status != "draft" or job.revision != revision:
            raise ApiError(409, "job_conflict", "Draft changed before upload could start", {"revision": job.revision})
        expected, _ = _destination(root, job_path, relative_path)
        upload = DraftUpload(id=transfer_id, job_id=job.id, relative_path=relative_path, size_bytes=size,
                             sha256=digest, expected=expected, expected_revision=revision)
        save_record(root, path, upload)
        return upload, True
    if (existing.job_id, existing.id, existing.relative_path, existing.size_bytes, existing.sha256) != (
        job.id, transfer_id, relative_path, size, digest,
    ):
        raise ApiError(409, "transfer_conflict", "Transfer identity has different metadata")
    return existing, False


def load_draft_upload(root: Path, job_id: UUID, transfer_id: UUID) -> DraftUpload:
    path = f".uploads/{job_id}/{transfer_id}/transfer.json"
    try:
        upload = read_record(root, path, DraftUpload)
    except FileNotFoundError as exc:
        raise ApiError(404, "transfer_not_found", "Transfer not found") from exc
    except MetadataError as exc:
        raise ApiError(404, "transfer_not_found", "Transfer not found") from exc
    if (upload.job_id, upload.id) != (job_id, transfer_id):
        raise ApiError(409, "transfer_conflict", "Upload metadata does not match its saved location")
    if upload.state in {"receiving", "publishing"}:
        try:
            with open_directory(root, upload.folder) as folder, open_regular_at(folder, "payload.part", writable=True) as data:
                reconcile_prefix(data, upload.committed_offset)
        except FileNotFoundError as exc:
            if upload.committed_offset:
                raise integrity_error("Committed file prefix is missing", upload.committed_offset) from exc
    return upload


def append_draft_upload(root: Path, upload: DraftUpload, offset: int, data: bytes, digest: str) -> DraftUpload:
    committed = upload.committed_offset
    if upload.state != "receiving" or offset + len(data) > upload.size_bytes:
        raise integrity_error("Upload cannot accept this chunk", committed)
    validate_chunk(committed, offset, data, digest)
    if committed == 0:
        with suppress(FileExistsError):
            publish(root, f"{upload.folder}/payload.part", lambda _stream: None)
    with open_directory(root, upload.folder) as folder, open_regular_at(folder, "payload.part", writable=True) as stream:
        next_offset = append_prefix(stream, committed, offset, data)
    if next_offset == committed:
        return upload
    updated = revise(upload, committed_offset=next_offset)
    save_record(root, upload.path, updated, expected_revision=upload.revision)
    return updated


def _remove_upload_payload(root: Path, upload: DraftUpload) -> None:
    with open_directory(root, upload.folder) as folder:
        with suppress(FileNotFoundError):
            os.unlink("payload.part", dir_fd=folder)
        os.fsync(folder)


def complete_draft_upload(root: Path, job_path: str, job: JobRecord, upload: DraftUpload, revision: int) -> dict:
    """Complete under the draft lock using the current path of the original job UUID."""
    if upload.receipt is not None:
        _remove_upload_payload(root, upload)
        return upload.receipt
    if job.status != "draft" or job.id != upload.job_id or upload.state == "abandoned" or revision != upload.expected_revision:
        raise ApiError(409, "job_conflict", "Upload no longer matches an editable draft")
    if upload.committed_offset != upload.size_bytes:
        raise integrity_error("Upload is incomplete", upload.committed_offset)

    observed, version = _destination(root, job_path, upload.relative_path)
    uploaded = InputFile(relative_path=upload.relative_path, size_bytes=upload.size_bytes, sha256=upload.sha256)
    already_published = upload.state == "publishing" and observed == uploaded
    if not already_published:
        if observed != upload.expected:
            raise ApiError(409, "upload_destination_changed", "Upload destination has changed", {
                "relative_path": upload.relative_path,
            })
        destination = f"{job_path}/{upload.relative_path}"
        if upload.size_bytes == 0:
            with suppress(FileExistsError):
                publish(root, f"{upload.folder}/payload.part", lambda _stream: None)
        with open_directory(root, upload.folder) as folder, open_regular_at(folder, "payload.part", writable=True) as stream:
            reconcile_prefix(stream, upload.committed_offset)
            if sha256_stream(stream) != upload.sha256:
                raise integrity_error("Full checksum mismatch", upload.committed_offset)
            if upload.state == "receiving":
                pending = revise(upload, state="publishing")
                save_record(root, upload.path, pending, expected_revision=upload.revision)
                upload = pending
            with open_directory(root, destination.rpartition("/")[0], create=True):
                pass
            stream.seek(0)
            publish(root, destination, lambda output: copyfileobj(stream, output, length=BLOCK_BYTES), expected=version)

    transfer_id = str(upload.id)
    published = next((entry for entry in job.history if entry.details.get("transfer_id") == transfer_id), None)
    if published is None:
        now = utcnow()
        job_update = revise(job, updated_at=now, history=(*job.history, HistoryEntry(
            action="publish_input", at=now, details={"transfer_id": transfer_id, "revision": job.revision + 1},
        )))
        save_record(root, f"{job_path}/{JOB_RECORD}", job_update, expected_revision=job.revision)
        published_revision = job_update.revision
    else:
        published_revision = published.details["revision"]
    receipt = {"entry": {**uploaded.model_dump(exclude={"source"}), "kind": "input",
                         "id": str(uuid5(job.id, upload.relative_path))}, "revision": published_revision}
    completed = revise(upload, state="complete", receipt=receipt)
    save_record(root, upload.path, completed, expected_revision=upload.revision)
    _remove_upload_payload(root, completed)
    return receipt


def discard_draft_upload(root: Path, upload: DraftUpload) -> DraftUpload:
    if upload.state not in {"receiving", "abandoned"}:
        raise ApiError(409, "already_published", "Published or publishing uploads cannot be abandoned")
    if upload.state != "abandoned":
        updated = revise(upload, state="abandoned")
        save_record(root, upload.path, updated, expected_revision=upload.revision)
        upload = updated
    _remove_upload_payload(root, upload)
    return upload


def pending_draft_uploads(root: Path, job_id: UUID) -> tuple[DraftUpload, ...]:
    parent = f".uploads/{job_id}"
    try:
        with open_directory(root, parent) as directory:
            transfer_ids = tuple(UUID(name) for name in sorted(os.listdir(directory)))
    except PathError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            return ()
        raise
    pending = []
    for transfer_id in transfer_ids:
        path = f"{parent}/{transfer_id}/transfer.json"
        try:
            record = read_record(root, path, DraftUpload)
        except (FileNotFoundError, MetadataError):
            continue  # Folder creation can precede publication; invalid records are orphaned leftovers.
        if (record.job_id, record.id) != (job_id, transfer_id):
            raise ApiError(409, "transfer_conflict", "Upload metadata does not match its saved location")
        if record.state in {"receiving", "publishing"}:
            pending.append(record)
    return tuple(pending)


def transfer_info(transfer: FileTransfer) -> dict:
    return {
        "transfer_id": transfer.id, "client_transfer_id": transfer.client_transfer_id,
        "relative_path": transfer.relative_path, "size_bytes": transfer.total_bytes,
        "sha256": transfer.sha256, "committed_offset": transfer.committed_offset,
        "expected_revision": transfer.expected_revision, "state": transfer.state,
        "published_revision": transfer.published_revision,
    }


def get_transfer(db: Session, owner_kind: str, owner_id: UUID, transfer_id: UUID, lock=False) -> FileTransfer:
    transfer = db.get(FileTransfer, transfer_id, with_for_update=lock)
    if transfer is None or transfer.owner_kind != owner_kind or transfer.owner_uuid != owner_id:
        raise ApiError(404, "transfer_not_found", "Transfer not found")
    return transfer


def begin_transfer(
    db: Session, owner_kind: str, owner_id: UUID, client_id: UUID, path: str,
    file_kind: str, size: int, digest: str, revision: int | None = None,
) -> tuple[FileTransfer, bool]:
    checked_path(path)
    existing = db.scalar(select(FileTransfer).where(
        FileTransfer.owner_kind == owner_kind, FileTransfer.owner_uuid == owner_id,
        FileTransfer.client_transfer_id == client_id,
    ).with_for_update())
    if existing is not None:
        if (existing.relative_path, existing.file_kind, existing.total_bytes, existing.sha256) != (path, file_kind, size, digest):
            raise ApiError(409, "transfer_conflict", "Transfer identity has different metadata")
        return existing, False
    transfer = FileTransfer(
        owner_kind=owner_kind, owner_uuid=owner_id, client_transfer_id=client_id,
        relative_path=path, file_kind=file_kind, total_bytes=size, sha256=digest, expected_revision=revision,
    )
    db.add(transfer)
    db.flush()
    return transfer, True


def append_chunk(storage: Storage, transfer: FileTransfer, offset: int, data: bytes, digest: str) -> int:
    if transfer.state == "abandoned":
        raise ApiError(409, "transfer_abandoned", "Transfer was abandoned")
    if transfer.state == "complete" and transfer.blob_id is None:
        raise ApiError(409, "transfer_complete", "Transfer has already been published")
    if offset + len(data) > transfer.total_bytes:
        raise integrity_error("Chunk exceeds file size", transfer.committed_offset)
    transfer.committed_offset = storage.append(transfer.id, transfer.committed_offset, offset, data, digest)
    transfer.updated_at = utcnow()
    return transfer.committed_offset


def complete_blob(db: Session, storage: Storage, transfer: FileTransfer) -> FileBlob:
    if transfer.state == "abandoned":
        raise ApiError(409, "transfer_abandoned", "Transfer was abandoned")
    if transfer.committed_offset != transfer.total_bytes:
        raise integrity_error("Upload is incomplete", transfer.committed_offset)
    if transfer.blob_id is not None:
        return lock_blobs(db, [transfer.blob_id])[transfer.blob_id]
    storage.seal(transfer.id, transfer.total_bytes, transfer.sha256)
    blob = FileBlob(
        id=transfer.id, storage_key=storage_key(transfer.id),
        size_bytes=transfer.total_bytes, sha256=transfer.sha256, state="committed",
    )
    db.add(blob)
    db.flush()
    transfer.blob_id = blob.id
    transfer.state = "complete"
    transfer.updated_at = utcnow()
    return blob


def publication(transfer: FileTransfer) -> dict:
    return {
        "entry": {"id": transfer.published_entry_uuid, "relative_path": transfer.relative_path,
                  "kind": "input", "size_bytes": transfer.total_bytes, "sha256": transfer.sha256},
        "revision": transfer.published_revision,
    }


def complete_draft(db: Session, storage: Storage, job: Job, transfer: FileTransfer, revision: int, actor: User) -> dict:
    if transfer.published_revision is not None:
        return publication(transfer)
    require_draft(job, revision)
    blob = complete_blob(db, storage, transfer)
    entry = publish_draft(db, job.draft_manifest_id, transfer.relative_path, blob.id)
    from orca_server.jobs.dependencies import validate_targets
    validate_targets(db, job)
    touch_job(job)
    transfer.published_entry_uuid = entry.id
    transfer.published_revision = job.revision
    audit(db, actor.id, "job", job.id, "publish_input", relative_path=transfer.relative_path, sha256=transfer.sha256)
    return publication(transfer)


def abandon_draft(db: Session, job: Job, transfer: FileTransfer, revision: int, actor: User) -> tuple[dict, bool]:
    if transfer.state == "abandoned":
        return {"revision": job.revision, "state": "abandoned"}, db.get(FileBlob, transfer.id) is None
    require_draft(job, revision)
    if transfer.published_revision is not None:
        raise ApiError(409, "already_published", "Published files cannot be abandoned")
    delete_staging = db.get(FileBlob, transfer.id) is None
    if transfer.blob_id is not None:
        lock_blobs(db, [transfer.blob_id])
        transfer.blob_id = None
    transfer.state = "abandoned"
    transfer.updated_at = utcnow()
    touch_job(job)
    audit(db, actor.id, "job", job.id, "abandon_transfer", relative_path=transfer.relative_path)
    return {"revision": job.revision, "state": "abandoned"}, delete_staging
