"""Rebuild the in-memory UUID index from a verified filesystem volume."""

from collections import defaultdict
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
import os
from pathlib import Path
import stat
from uuid import UUID, uuid4, uuid5

from sqlalchemy import select

from orca_server.db import tree_lock, utcnow
from orca_server.files.metadata import (
    ATTEMPT_RECORD, JOB_RECORD, PROJECT_RECORD, AttemptRecord, JobRecord, MetadataError, ProjectRecord,
    read_record, save_record,
)
from orca_server.files.paths import PathError, input_path, open_directory, open_regular_at, service_name
from orca_server.files.storage import move_noreplace
from orca_server.files.volume import open_volume
from orca_server.models.attempts import Reservation
from orca_server.models.jobs import QueueEntry


@dataclass(frozen=True)
class TreeEntry:
    id: UUID
    path: str
    parent_id: UUID | None
    record: ProjectRecord | JobRecord | AttemptRecord | None

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1]

    @property
    def relative_path(self) -> str:
        return self.path.split("/", 1)[1]

    @property
    def archived(self) -> bool:
        return self.path.startswith("archive/")


@dataclass(frozen=True)
class TreeIndex:
    entries: dict[UUID, TreeEntry]
    diagnostics: dict[str, str]
    unavailable: dict[UUID, str]

    def problem(self, entity_id: UUID) -> tuple[str, str] | None:
        if entity_id in self.unavailable:
            path = self.unavailable[entity_id]
            return path, self.diagnostics[path]
        entry = self.entries.get(entity_id)
        if entry:
            for path, error in self.diagnostics.items():
                if entry.path == path or entry.path.startswith(path + "/"):
                    return path, error
        return None

    def get(self, entity_id: UUID) -> TreeEntry | None:
        if problem := self.problem(entity_id):
            path, error = problem
            raise MetadataError(f"{path}: {error}")
        return self.entries.get(entity_id)

    def children(self, parent_id: UUID | None, archived: bool):
        for entry in self.entries.values():
            if entry.parent_id == parent_id and entry.archived == archived and not self.problem(entry.id):
                yield entry

    def ancestors(self, entry: TreeEntry) -> list[TreeEntry]:
        parents = []
        parent_id = entry.parent_id
        while parent_id is not None:
            parent = self.entries[parent_id]
            parents.append(parent)
            parent_id = parent.parent_id
        return parents[::-1]


def create_directory_record(root: Path, path: str, record: ProjectRecord | JobRecord | AttemptRecord) -> None:
    """Publish the directory and its initial metadata as one filesystem change."""
    filename = {ProjectRecord: PROJECT_RECORD, JobRecord: JOB_RECORD, AttemptRecord: ATTEMPT_RECORD}[type(record)]
    staging = f".ops/{record.id}"
    children = ("executed", "logs", "results") if isinstance(record, AttemptRecord) else ()
    with open_directory(root, ".ops") as directory:
        os.mkdir(str(record.id), mode=0o750, dir_fd=directory)
        os.fsync(directory)
    try:
        with open_directory(root, staging) as directory:
            for name in children:
                os.mkdir(name, mode=0o750, dir_fd=directory)
        save_record(root, f"{staging}/{filename}", record)
        move_noreplace(root, staging, path)
    finally:
        # A failed publication can only have left the metadata in this private staging directory.
        with open_directory(root, ".ops") as directory, suppress(FileNotFoundError):
            staged = os.open(str(record.id), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            try:
                with suppress(FileNotFoundError):
                    os.unlink(filename, dir_fd=staged)
                for name in children:
                    with suppress(FileNotFoundError):
                        os.rmdir(name, dir_fd=staged)
            finally:
                os.close(staged)
            os.rmdir(str(record.id), dir_fd=directory)
            os.fsync(directory)


def _read_or_register(root: Path, path: str, parent_id: UUID | None, volume_id: UUID, register: bool) -> TreeEntry:
    with open_directory(root, path) as directory:
        names = set(os.listdir(directory))
        record_names = {PROJECT_RECORD, JOB_RECORD, ATTEMPT_RECORD}
        if any(name.casefold() in record_names and name not in record_names for name in names):
            raise MetadataError("A stored entry conflicts with a reserved metadata filename")
        records = names & record_names
        if len(records) > 1 or ATTEMPT_RECORD in records:
            raise MetadataError("Conflicting metadata at the project or job boundary")
        if PROJECT_RECORD in records:
            record = read_record(root, f"{path}/{PROJECT_RECORD}", ProjectRecord)
        elif JOB_RECORD in records:
            record = read_record(root, f"{path}/{JOB_RECORD}", JobRecord)
        elif not register or path.startswith("archive/"):
            # A directory used solely to reach archived descendants has no metadata.
            return TreeEntry(uuid5(volume_id, path), path, parent_id, None)
        else:
            inp_paths = []
            for name in sorted(names):
                if not name.lower().endswith(".inp"):
                    continue
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    continue
                input_path(name)
                with open_regular_at(directory, name):
                    inp_paths.append(name)
            now = utcnow()
            if inp_paths:
                record = JobRecord(id=uuid4(), created_at=now, updated_at=now, status_changed_at=now,
                                   project_id=parent_id, main_input_path=inp_paths[0] if len(inp_paths) == 1 else None)
                save_record(root, f"{path}/{JOB_RECORD}", record)
            else:
                record = ProjectRecord(id=uuid4(), created_at=now)
                save_record(root, f"{path}/{PROJECT_RECORD}", record)
    return TreeEntry(record.id, path, parent_id, record)


def _directories(root: Path, path: str):
    with open_directory(root, path) as directory:
        for name in sorted(os.listdir(directory)):
            if service_name(name):
                continue
            child_path = f"{path}/{name}"
            entry = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISDIR(entry.st_mode) or stat.S_ISLNK(entry.st_mode):
                yield child_path


def _attempt_paths(root: Path, job: TreeEntry):
    with open_directory(root, job.path) as directory:
        if "attempts" not in os.listdir(directory):
            return
    yield from _directories(root, f"{job.path}/attempts")


def scan_tree(root: Path, volume_id: UUID, *, known_paths: dict[UUID, str] | None = None, register=True) -> TreeIndex:
    """Refresh while holding the tree lock; known paths include DB references."""
    open_volume(root, expected_id=volume_id)
    found = defaultdict(list)
    diagnostics: dict[str, str] = {}
    unavailable: dict[UUID, str] = {}
    pending = [(path, None) for area in ("archive", "projects") for path in _directories(root, area)]
    while pending:
        path, parent_id = pending.pop()
        try:
            entry = _read_or_register(root, path, parent_id, volume_id, register)
            found[entry.id].append(entry)
            if isinstance(entry.record, JobRecord):
                for attempt_path in _attempt_paths(root, entry):
                    try:
                        record = read_record(root, f"{attempt_path}/{ATTEMPT_RECORD}", AttemptRecord)
                        if record.job_id != entry.id or attempt_path.rsplit("/", 1)[-1] != f"{record.number:03d}":
                            raise MetadataError("Attempt directory does not match its saved job or number")
                        found[record.id].append(TreeEntry(record.id, attempt_path, entry.id, record))
                    except (MetadataError, PathError, OSError) as exc:
                        diagnostics[attempt_path] = str(exc)
            else:
                pending.extend((child, entry.id) for child in _directories(root, path))
        except (MetadataError, PathError, OSError) as exc:
            diagnostics[path] = str(exc)

    entries = {}
    for entity_id, candidates in found.items():
        if len(candidates) == 1:
            entries[entity_id] = candidates[0]
        else:
            paths = [candidate.path for candidate in candidates]
            unavailable[entity_id] = paths[0]
            for path in paths:
                diagnostics[path] = f"Duplicate UUID {entity_id} in {', '.join(paths)}"
    for entity_id, previous in (known_paths or {}).items():
        if entity_id in unavailable:
            continue
        current = entries.get(entity_id)
        if current is None or current.path != previous:
            unavailable[entity_id] = previous
            diagnostics.setdefault(previous, f"Expected {entity_id} at {previous}; found {current.path if current else 'no record'}")
            if current is not None:
                diagnostics[current.path] = diagnostics[previous]
    return TreeIndex(entries, diagnostics, unavailable)


def refresh_tree(db, root: Path, volume_id: UUID, current_index: Callable[[], TreeIndex] | None = None) -> TreeIndex:
    tree_lock(db)
    # Read the shared snapshot after taking the lock, so a waiting reader sees completed moves.
    previous = current_index() if current_index else None
    known = {entry.id: entry.path for entry in previous.entries.values()} if previous else {}
    if previous:
        known.update(previous.unavailable)
    known.update(db.execute(select(QueueEntry.job_id, QueueEntry.last_path).where(
        QueueEntry.volume_id == volume_id,
    )).all())
    known.update(db.execute(select(Reservation.attempt_id, Reservation.last_path).where(
        Reservation.volume_id == volume_id,
    )).all())
    return scan_tree(root, volume_id, known_paths=known)
