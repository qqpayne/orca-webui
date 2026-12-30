from contextlib import contextmanager, suppress
import os
from pathlib import Path
from typing import BinaryIO
from uuid import UUID, uuid5

from sqlalchemy.orm import Session

from orca_server.api.errors import ApiError
from orca_server.db import utcnow
from orca_server.files.manifests import lock_blobs
from orca_server.files.paths import open_directory, open_regular_at, storage_key
from orca_server.files.storage import Storage, append_prefix, integrity_error, publish, validate_chunk
from orca_server.models.storage import FileBlob, LogStream


def log_line_offset(stream: BinaryIO, size: int, line: int) -> int:
    """Find a one-based physical line within the committed byte prefix."""
    stream.seek(0)
    remaining = line - 1
    offset = 0
    while remaining and offset < size:
        chunk = stream.read(min(1024 * 1024, size - offset))
        if not chunk:
            raise OSError("Committed log prefix is incomplete")
        count = chunk.count(b"\n")
        if count >= remaining:
            index = 0
            for _ in range(remaining):
                index = chunk.index(b"\n", index) + 1
            offset += index
            remaining = 0
        else:
            remaining -= count
            offset += len(chunk)
    if remaining or offset >= size:
        raise ApiError(404, "log_line_not_found", "The requested line is outside the committed log")
    return offset


def log_object_id(attempt_id: UUID, channel: str) -> UUID:
    return uuid5(attempt_id, f"orca-log:{channel}")


def _channel_filename(channel: str) -> str:
    if channel not in {"stdout", "stderr"}:
        raise ApiError(404, "channel_not_found", "Log channel not found")
    return f"{channel}.log"


def append_attempt_log(root: Path, attempt_path: str, channel: str, committed: int,
                       offset: int, data: bytes, digest: str) -> int:
    name = _channel_filename(channel)
    parent = f"{attempt_path}/logs"
    validate_chunk(committed, offset, data, digest)
    if committed == 0:
        with suppress(FileExistsError):
            publish(root, f"{parent}/{name}", lambda _stream: None)
    with open_directory(root, parent) as directory, open_regular_at(directory, name, writable=True) as stream:
        return append_prefix(stream, committed, offset, data)


@contextmanager
def confirmed_attempt_log(root: Path, attempt_path: str, channel: str, committed: int):
    """Yield the log and the exact prefix length the caller may copy."""
    name = _channel_filename(channel)
    with open_directory(root, f"{attempt_path}/logs") as directory, open_regular_at(directory, name) as stream:
        if os.fstat(stream.fileno()).st_size < committed:
            raise integrity_error("Committed log prefix is incomplete", committed)
        yield stream, committed


def get_log(db: Session, attempt_id: UUID, channel: str, lock=False) -> LogStream:
    if channel not in {"stdout", "stderr"}:
        raise ApiError(404, "channel_not_found", "Log channel not found")
    stream = db.get(LogStream, (attempt_id, channel), with_for_update=lock)
    if stream is None:
        raise ApiError(404, "channel_not_found", "Log stream not found")
    return stream


def append_log(storage: Storage, stream: LogStream, offset: int, data: bytes, digest: str) -> int:
    if stream.final_blob_id and offset + len(data) > stream.committed_offset:
        raise integrity_error("Log is sealed", stream.committed_offset)
    stream.committed_offset = storage.append(log_object_id(stream.attempt_id, stream.channel), stream.committed_offset, offset, data, digest)
    stream.updated_at = utcnow()
    return stream.committed_offset


def seal_log(db: Session, storage: Storage, stream: LogStream, size: int, digest: str) -> FileBlob:
    if size != stream.committed_offset:
        raise integrity_error("Log seal size differs from committed offset", stream.committed_offset)
    if stream.final_blob_id:
        blob = lock_blobs(db, [stream.final_blob_id])[stream.final_blob_id]
        if (blob.size_bytes, blob.sha256) != (size, digest):
            raise ApiError(409, "log_seal_conflict", "Sealed log metadata differs")
        return blob
    object_id = log_object_id(stream.attempt_id, stream.channel)
    storage.seal(object_id, size, digest)
    blob = FileBlob(id=object_id, size_bytes=size, sha256=digest, storage_key=storage_key(object_id))
    db.add(blob)
    db.flush()
    stream.final_blob_id = blob.id
    stream.updated_at = utcnow()
    return blob
