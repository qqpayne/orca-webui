"""Prepare and verify a filesystem ZIP before publishing an HTTP response."""

import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from orca_server.files.paths import PathError, canonical_path, open_directory, open_regular
from orca_server.files.storage import BLOCK_BYTES


def _signature(info: os.stat_result) -> tuple:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink


def _entries(root, source, relative=""):
    path = f"{source}/{relative}" if relative else source
    with open_directory(root, path) as folder:
        yield relative, True, _signature(os.fstat(folder))
        for name in sorted(os.listdir(folder)):
            if name in {".stfolder", ".stversions", ".stignore"} or name.startswith(".orca-tmp-"):
                continue
            child = canonical_path(f"{relative}/{name}" if relative else name)
            info = os.stat(name, dir_fd=folder, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                yield from _entries(root, source, child)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                yield child, False, _signature(info)
            else:
                raise PathError(f"Cannot download unsupported filesystem entry {source}/{child}")


def prepare_download(root: Path, source: str, log_prefixes: dict[str, int]) -> Path:
    inventory = list(_entries(root, source))
    basename = source.rsplit("/", 1)[-1]
    with NamedTemporaryFile(prefix="orca-download-", suffix=".zip", delete=False) as staged:
        destination = Path(staged.name)
    try:
        with ZipFile(destination, "w", compression=ZIP_DEFLATED, allowZip64=True) as archive:
            for relative, directory, signature in inventory:
                if directory:
                    archive.mkdir(f"{basename}/{relative}".rstrip("/") + "/")
                    continue
                path = f"{source}/{relative}"
                with open_regular(root, path) as stream:
                    before = os.fstat(stream.fileno())
                    if _signature(before) != signature:
                        raise PathError(f"File changed before download: {path}")
                    remaining = log_prefixes.get(path, before.st_size)
                    if remaining > before.st_size:
                        raise PathError(f"Committed prefix is missing: {path}")
                    member = ZipInfo(f"{basename}/{relative}")
                    member.compress_type = ZIP_DEFLATED
                    member.external_attr = 0o100644 << 16
                    with archive.open(member, "w", force_zip64=True) as output:
                        while remaining:
                            block = stream.read(min(BLOCK_BYTES, remaining))
                            if not block:
                                raise PathError(f"File changed during download: {path}")
                            output.write(block)
                            remaining -= len(block)
                    if _signature(os.fstat(stream.fileno())) != signature:
                        raise PathError(f"File changed during download: {path}")
        if list(_entries(root, source)) != inventory:
            raise PathError(f"Tree changed during download: {source}")
        return destination
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
