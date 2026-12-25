"""Record and verify the contents of an ORCA snapshot."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat


def tree_inventory(root: Path, *, snapshot=False) -> list:
    entries = []
    pending = [root]
    while pending:
        parent = pending.pop()
        for path in sorted(parent.iterdir()):
            relative = path.relative_to(root).as_posix()
            if snapshot and relative in {"inventory.json", "SHA256SUMS"}:
                continue
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
                entries.append({"path": relative, "kind": "directory"})
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                with path.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                entries.append({"path": relative, "kind": "file", "size_bytes": info.st_size, "sha256": digest})
            else:
                raise ValueError(f"Unsupported filesystem entry in snapshot: {relative}")
    return sorted(entries, key=lambda item: item["path"])


def verify_snapshot(root: Path) -> None:
    expected = json.loads((root / "inventory.json").read_text())
    actual = tree_inventory(root, snapshot=True)
    if actual != expected:
        before = {item["path"]: item for item in expected}
        after = {item["path"]: item for item in actual}
        first = next((path for path in sorted(before.keys() | after.keys()) if before.get(path) != after.get(path)), "unknown")
        raise ValueError(f"Snapshot inventory mismatch: {first}")


def copy_volume(root: Path):
    compose = json.loads((root / "compose.json").read_text())
    source = next(Path(mount["source"]).resolve() for mount in compose["services"]["app"]["volumes"]
                  if mount["target"] == "/var/lib/orca-server/files" and mount["type"] == "bind")
    if root.resolve().is_relative_to(source):
        raise ValueError("The snapshot directory must be outside the live storage volume")
    inventory = tree_inventory(source)
    target = root / "files"
    shutil.copytree(source, target, symlinks=True)
    if tree_inventory(target) != inventory or tree_inventory(source) != inventory:
        raise ValueError("The live tree changed during backup")
    marker = json.loads((target / ".orca-store.json").read_text())
    (root / "volume_id").write_text(marker["id"] + "\n")


def sync_snapshot(root: Path):
    for directory, _, filenames in os.walk(root, topdown=False):
        for path in [*(Path(directory) / name for name in filenames), Path(directory)]:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("copy", "write", "verify", "sync"))
    parser.add_argument("snapshot", type=Path)
    args = parser.parse_args()
    root = args.snapshot
    if args.command == "copy":
        copy_volume(root)
    elif args.command == "write":
        (root / "inventory.json").write_text(json.dumps(tree_inventory(root, snapshot=True), ensure_ascii=False, indent=2) + "\n")
        verify_snapshot(root)
    elif args.command == "verify":
        verify_snapshot(root)
    else:
        sync_snapshot(root)


if __name__ == "__main__":
    main()
