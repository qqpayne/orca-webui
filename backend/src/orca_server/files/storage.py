"""Durable publication, copies, and transfers within a local file volume."""

import ctypes
from functools import lru_cache
from hashlib import sha256
import os
from pathlib import Path
from shutil import copyfileobj
import stat
import sys
from uuid import UUID, uuid4

from orca_server.api.errors import ApiError
from orca_server.files.paths import (
    DIRECTORY_FLAGS, STAGING_PREFIX, PathError, canonical_path, open_directory, open_regular_at,
    storage_key, verify_directory,
)

BLOCK_BYTES = 1024 * 1024


def fsync_directory(path: Path) -> None:
    descriptor = os.open(path, DIRECTORY_FLAGS)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@lru_cache(maxsize=1)
def _exclusive_rename():
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "linux":
        rename, flags = libc.renameat2, 1  # RENAME_NOREPLACE
    elif sys.platform == "darwin":
        rename, flags = libc.renameatx_np, 4  # RENAME_EXCL
    else:
        raise OSError("Atomic rename without replacement is unavailable")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    return rename, flags


def _rename_noreplace(source_dir: int, source: str, dest_dir: int, dest: str) -> None:
    rename, flags = _exclusive_rename()
    if rename(source_dir, os.fsencode(source), dest_dir, os.fsencode(dest), flags):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), dest)


def _file_version(info: os.stat_result) -> tuple:
    return info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _verify_file_version(directory: int, name: str, expected: os.stat_result) -> None:
    actual = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1 or _file_version(actual) != _file_version(expected):
        raise PathError(f"File changed during operation: {name}")


def publish(root: Path, relative_path: str, write, *, expected: os.stat_result | None = None) -> None:
    """Publish synced bytes atomically. Replacing a file requires its observed version."""
    parent, _, name = canonical_path(relative_path).rpartition("/")
    with open_directory(root, parent) as directory:
        staging = f"{STAGING_PREFIX}{uuid4().hex}"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        descriptor = os.open(staging, flags, 0o600, dir_fd=directory)
        published = False
        try:
            with os.fdopen(descriptor, "wb") as stream:
                write(stream)
                stream.flush()
                os.fsync(stream.fileno())
                staged_info = os.fstat(stream.fileno())
            verify_directory(root, parent, directory)
            _verify_file_version(directory, staging, staged_info)
            if expected is None:
                _rename_noreplace(directory, staging, directory, name)
            else:
                _verify_file_version(directory, name, expected)
                os.replace(staging, name, src_dir_fd=directory, dst_dir_fd=directory)
            published = True
            os.fsync(directory)
        finally:
            if not published:
                try:
                    os.unlink(staging, dir_fd=directory)
                except FileNotFoundError:
                    pass


def move_noreplace(root: Path, source: str, destination: str) -> None:
    source_parent, _, source_name = canonical_path(source).rpartition("/")
    dest_parent, _, dest_name = canonical_path(destination).rpartition("/")
    with open_directory(root, source_parent) as source_dir, open_directory(root, dest_parent) as dest_dir:
        verify_directory(root, source_parent, source_dir)
        verify_directory(root, dest_parent, dest_dir)
        info = os.stat(source_name, dir_fd=source_dir, follow_symlinks=False)
        regular = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        if not (regular or stat.S_ISDIR(info.st_mode)) or info.st_dev != os.fstat(source_dir).st_dev:
            raise PathError(f"Cannot move an unsafe entry: {source}")
        _rename_noreplace(source_dir, source_name, dest_dir, dest_name)
        os.fsync(dest_dir)
        if not os.path.samestat(os.fstat(source_dir), os.fstat(dest_dir)):
            os.fsync(source_dir)


def copy_regular(root: Path, source: str, destination: str, *, size: int | None = None, digest: str | None = None) -> None:
    parent, _, name = canonical_path(source).rpartition("/")
    with open_directory(root, parent) as directory, open_regular_at(directory, name) as stream:
        before = os.fstat(stream.fileno())
        if size is not None and before.st_size != size:
            raise PathError(f"File size differs from the saved size: {source}")

        def copy(output):
            if digest is None:
                copyfileobj(stream, output, length=BLOCK_BYTES)
            else:
                copied = sha256()
                for block in iter(lambda: stream.read(BLOCK_BYTES), b""):
                    output.write(block)
                    copied.update(block)
                if copied.hexdigest() != digest:
                    raise PathError(f"File checksum differs from the saved checksum: {source}")
            verify_directory(root, parent, directory)
            _verify_file_version(directory, name, before)

        publish(root, destination, copy)


def file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return sha256_stream(stream)


def sha256_stream(stream) -> str:
    digest = sha256()
    for block in iter(lambda: stream.read(BLOCK_BYTES), b""):
        digest.update(block)
    return digest.hexdigest()


def integrity_error(message: str, offset: int) -> ApiError:
    return ApiError(409, "storage_conflict", message, {"committed_offset": offset})


def reconcile_prefix(stream, committed: int) -> None:
    actual = os.fstat(stream.fileno()).st_size
    if actual < committed:
        raise integrity_error("Committed file prefix is incomplete", committed)
    if actual > committed:
        stream.truncate(committed)
        stream.flush()
        os.fsync(stream.fileno())


def validate_chunk(committed: int, offset: int, data: bytes, digest: str) -> None:
    if sha256(data).hexdigest() != digest:
        raise integrity_error("Chunk checksum mismatch", committed)
    if offset < 0 or offset > committed or (offset < committed < offset + len(data)):
        raise integrity_error("Unexpected upload offset", committed)


def append_prefix(stream, committed: int, offset: int, data: bytes) -> int:
    reconcile_prefix(stream, committed)
    stream.seek(offset)
    if offset < committed:
        if stream.read(len(data)) != data:
            raise integrity_error("Repeated bytes differ", committed)
        return committed
    stream.write(data)
    stream.flush()
    os.fsync(stream.fileno())
    return offset + len(data)


class Storage:
    def __init__(self, root: Path):
        self.root = root

    def blob_path(self, object_id: UUID) -> Path:
        return self.root / storage_key(object_id)

    def part_path(self, object_id: UUID) -> Path:
        return self.blob_path(object_id).with_suffix(".part")

    def ensure_parent(self, path: Path) -> None:
        for directory in (self.root / "objects", path.parent):
            directory.mkdir(exist_ok=True)
            # fsync even after an interrupted earlier directory creation.
            fsync_directory(directory.parent)

    def append(self, object_id: UUID, committed: int, offset: int, data: bytes, digest: str) -> int:
        validate_chunk(committed, offset, data, digest)
        final = self.blob_path(object_id)
        part = self.part_path(object_id)
        path = final if final.exists() else part
        if not path.exists() and committed:
            raise integrity_error("Committed file prefix is missing", committed)
        if path == final:
            if final.stat().st_size != committed or offset + len(data) > committed:
                raise integrity_error("Sealed file differs from committed prefix", committed)
            with final.open("rb") as stream:
                stream.seek(offset)
                if stream.read(len(data)) != data:
                    raise integrity_error("Repeated bytes differ", committed)
            return committed
        self.ensure_parent(part)
        try:
            stream = part.open("r+b")
        except FileNotFoundError:
            stream = part.open("x+b")
            fsync_directory(part.parent)
        with stream:
            return append_prefix(stream, committed, offset, data)

    def seal(self, object_id: UUID, size: int, digest: str) -> Path:
        final = self.blob_path(object_id)
        part = self.part_path(object_id)
        self.ensure_parent(final)
        if final.exists():
            self.verify(final, size, digest)
            fsync_directory(final.parent)
            return final
        if not part.exists() and size == 0:
            with part.open("xb") as stream:
                stream.flush()
                os.fsync(stream.fileno())
        if not part.exists():
            raise integrity_error("Upload has no saved bytes", size)
        with part.open("r+b") as stream:
            actual = os.fstat(stream.fileno()).st_size
            if actual < size:
                raise integrity_error("Upload is incomplete", actual)
            if actual > size:
                stream.truncate(size)
            stream.seek(0)
            if sha256_stream(stream) != digest:
                raise integrity_error("Full checksum mismatch", size)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(part, final)
        fsync_directory(final.parent)
        return final

    @staticmethod
    def verify(path: Path, size: int, digest: str) -> None:
        if not path.is_file() or path.stat().st_size != size or file_digest(path) != digest:
            raise integrity_error("Saved object failed integrity verification", size)

    def abandon(self, object_id: UUID) -> None:
        part = self.part_path(object_id)
        part.unlink(missing_ok=True)
        # A rename before a rolled-back publication may have left staging bytes at the final path.
        self.blob_path(object_id).unlink(missing_ok=True)
        if part.parent.exists():
            fsync_directory(part.parent)

    def reconcile_prefix(self, object_id: UUID, committed: int, digest: str | None = None) -> None:
        """Recover only bytes beyond the committed database cursor."""
        final, part = self.blob_path(object_id), self.part_path(object_id)
        if final.exists():
            if part.exists() or final.stat().st_size != committed:
                raise integrity_error("Sealed object differs from committed cursor", committed)
            if digest is not None:
                self.verify(final, committed, digest)
            return
        if not part.exists():
            if committed:
                raise integrity_error("Committed file prefix is missing", committed)
            return
        with part.open("r+b") as stream:
            size = os.fstat(stream.fileno()).st_size
            if size < committed:
                raise integrity_error("Committed file prefix is incomplete", committed)
            if size > committed:
                stream.truncate(committed)
                stream.flush()
                os.fsync(stream.fileno())
            if digest is not None:
                stream.seek(0)
                if sha256_stream(stream) != digest:
                    raise integrity_error("Committed full checksum differs", committed)
