"""Canonical logical file paths, independent of server storage layout."""

from contextlib import contextmanager
import os
from pathlib import Path
import re
import stat
from uuid import UUID


DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
SERVICE_NAMES = frozenset({
    ".orca-store.json", ".orca-project.json", ".orca-job.json", ".orca-attempt.json",
    ".uploads", ".ops", ".stfolder", ".stversions", ".stignore",
})
STAGING_PREFIX = ".orca-tmp-"


class PathError(ValueError):
    pass


def _validate_spelling(path: str) -> None:
    if not path or path.startswith("/") or "\\" in path or "\x00" in path or re.match(r"^[A-Za-z]:", path):
        raise PathError("Invalid relative path")


def canonical_path(path: str) -> str:
    _validate_spelling(path)
    if any(part in {"", ".", ".."} for part in path.split("/")):
        raise PathError("Expected canonical relative path")
    return path


def service_name(name: str) -> bool:
    name = name.casefold()
    return name in SERVICE_NAMES or name.startswith(STAGING_PREFIX)


def tree_component(name: str) -> str:
    if "/" in canonical_path(name) or not name.strip() or service_name(name):
        raise PathError("Expected an unreserved folder name")
    if any(ord(character) < 32 or ord(character) == 127 for character in name):
        raise PathError("Control characters are not allowed in folder names")
    return name


def input_path(path: str) -> str:
    parts = canonical_path(path).split("/")
    if parts[0].casefold() == "attempts" or any(service_name(part) for part in parts):
        raise PathError("Path is reserved for storage metadata")
    if any(ord(character) < 32 or ord(character) == 127 for character in path):
        raise PathError("Control characters are not allowed in input paths")
    return path


def flat_input_path(path: str) -> str:
    """A single input filename in the calculation root; folders are not input paths."""
    name = canonical_path(path)
    if "/" in name or name.casefold() == "attempts" or service_name(name):
        raise PathError("Expected a single input filename")
    if any(ord(character) < 32 or ord(character) == 127 for character in path):
        raise PathError("Control characters are not allowed in input paths")
    return name


def resolve_reference(main_input_path: str, reference: str) -> str:
    parts = canonical_path(main_input_path).split("/")[:-1]
    _validate_spelling(reference)
    for part in reference.split("/"):
        if part == "":
            raise PathError("Empty reference path segment")
        if part == ".":
            continue
        if part == "..":
            if not parts:
                raise PathError("Reference escapes input root")
            parts.pop()
        else:
            parts.append(part)
    return canonical_path("/".join(parts))


def validate_tree(paths) -> None:
    files = set()
    for path in paths:
        path = canonical_path(path)
        if path in files:
            raise PathError("Duplicate file path")
        files.add(path)
    for path in files:
        parts = path.split("/")
        for index in range(1, len(parts)):
            if "/".join(parts[:index]) in files:
                raise PathError("File and directory paths conflict")


def storage_key(blob_id: UUID) -> str:
    return f"objects/{blob_id.hex[:2]}/{blob_id}"


@contextmanager
def open_directory(root: Path, relative_path: str = "", *, create: bool = False):
    """Open a directory under the storage root without following links or mounts."""
    parts = canonical_path(relative_path).split("/") if relative_path else ()
    try:
        directory = os.open(root, DIRECTORY_FLAGS)
    except OSError as exc:
        raise PathError(f"Cannot open storage root {root}") from exc
    try:
        device = os.fstat(directory).st_dev
        for part in parts:
            try:
                if create:
                    try:
                        os.mkdir(part, mode=0o750, dir_fd=directory)
                    except FileExistsError:
                        pass
                    os.fsync(directory)
                child = os.open(part, DIRECTORY_FLAGS, dir_fd=directory)
            except OSError as exc:
                raise PathError(f"Cannot open directory {relative_path}") from exc
            os.close(directory)
            directory = child
            if os.fstat(directory).st_dev != device:
                raise PathError(f"Directory crosses the storage volume: {relative_path}")
        yield directory
    finally:
        os.close(directory)


def verify_directory(root: Path, relative_path: str, directory: int) -> None:
    with open_directory(root, relative_path) as current:
        if not os.path.samestat(os.fstat(directory), os.fstat(current)):
            raise PathError(f"Directory changed during file operation: {relative_path or root}")


def regular_stat_at(directory: int, name: str) -> os.stat_result:
    if "/" in canonical_path(name):
        raise PathError("Expected a single filename")
    metadata = os.stat(name, dir_fd=directory, follow_symlinks=False)
    device = os.fstat(directory).st_dev
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or metadata.st_dev != device:
        raise PathError(f"Expected a regular file with a single link on the storage volume: {name}")
    return metadata


def open_regular_at(directory: int, name: str, *, writable: bool = False):
    before = regular_stat_at(directory, name)
    access = os.O_RDWR if writable else os.O_RDONLY
    file_descriptor = os.open(name, access | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        metadata = os.fstat(file_descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
            or not os.path.samestat(before, metadata)
        ):
            raise PathError(f"Expected a regular file with a single link on the storage volume: {name}")
        return os.fdopen(file_descriptor, "r+b" if writable else "rb")
    except BaseException:
        os.close(file_descriptor)
        raise


@contextmanager
def open_regular(root: Path, relative_path: str):
    """Open through directory descriptors, refusing symlinks and hardlinks."""
    parent, _, name = canonical_path(relative_path).rpartition("/")
    with open_directory(root, parent) as directory:
        try:
            stream = open_regular_at(directory, name)
        except OSError as exc:
            raise PathError(f"File cannot be opened safely: {relative_path}") from exc
        with stream:
            yield stream
