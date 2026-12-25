"""Explicit formatting and validation of a filesystem store."""

import argparse
import fcntl
import os
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, ValidationError

from orca_server.config import ConfigError, load_settings
from orca_server.files.paths import PathError, open_directory, open_regular_at, verify_directory
from orca_server.files.storage import publish

MARKER = ".orca-store.json"
DIRECTORIES = ("projects", "archive", ".uploads", ".ops")


class VolumeError(ValueError):
    pass


class VolumeMarker(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    schema_version: Literal[1]
    id: UUID


def open_volume(root: Path, *, expected_id: UUID | None = None) -> VolumeMarker:
    try:
        with open_directory(root) as directory, open_regular_at(directory, MARKER) as stream:
            marker = VolumeMarker.model_validate_json(stream.read(4096))
            if stream.read(1):
                raise VolumeError(f"Storage marker is too large: {root / MARKER}")
            for name in DIRECTORIES:
                with open_directory(root, name):
                    pass
            verify_directory(root, "", directory)
    except (OSError, PathError, ValidationError) as exc:
        raise VolumeError(f"Cannot open marked storage volume at {root}: {exc}") from exc
    if expected_id is not None and marker.id != expected_id:
        raise VolumeError(f"Storage volume {root} has UUID {marker.id}, expected {expected_id}")
    return marker


def format_volume(root: Path) -> VolumeMarker:
    """Initialize an empty directory, or verify its existing marker on repeat."""
    try:
        with open_directory(root) as directory:
            fcntl.flock(directory, fcntl.LOCK_EX)
            entries = set(os.listdir(directory))
            if MARKER in entries:
                return open_volume(root)
            # Empty layout directories may remain after an interrupted format.
            if entries.difference(DIRECTORIES):
                raise VolumeError(f"Cannot format a nonempty unmarked storage volume at {root}")
            for name in DIRECTORIES:
                if name in entries:
                    with open_directory(root, name) as child:
                        if os.listdir(child):
                            raise VolumeError(f"Cannot format a nonempty unmarked storage volume at {root / name}")
            verify_directory(root, "", directory)
            for name in DIRECTORIES:
                if name not in entries:
                    os.mkdir(name, 0o750, dir_fd=directory)
            os.fsync(directory)
            marker = VolumeMarker(schema_version=1, id=uuid4())
            content = (marker.model_dump_json(indent=2) + "\n").encode()
            publish(root, MARKER, lambda stream: stream.write(content))
            return open_volume(root, expected_id=marker.id)
    except (OSError, PathError) as exc:
        raise VolumeError(f"Cannot format storage volume at {root}: {exc}") from exc


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("init", "check"))
    args = parser.parse_args()
    try:
        root = load_settings().server.file_root
        marker = format_volume(root) if args.command == "init" else open_volume(root)
    except (ConfigError, VolumeError) as exc:
        parser.exit(1, f"orca storage: {exc}\n")
    print(marker.id)


if __name__ == "__main__":
    main()
