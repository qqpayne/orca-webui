import os
from uuid import UUID

import pytest

from orca_server.files.paths import PathError, canonical_path, open_regular, resolve_reference, storage_key, validate_tree
from orca_server.files import paths


@pytest.mark.parametrize("path", ["", "/etc/passwd", "C:x", "a\\b", "a//b", "a/./b", "a/../b", "a/", "a\x00b"])
def test_rejects_unsafe_path(path):
    with pytest.raises(PathError):
        canonical_path(path)


def test_canonical_relative_paths():
    assert canonical_path("folder/геометрия.xyz") == "folder/геометрия.xyz"
    assert resolve_reference("folder/main.inp", "../input.xyz") == "input.xyz"
    with pytest.raises(PathError):
        resolve_reference("folder/main.inp", "../../escape")
    with pytest.raises(PathError):
        validate_tree(["folder", "folder/main.inp"])
    with pytest.raises(PathError):
        validate_tree(["a", "a"])
    validate_tree(["one/a", "two/a"])
    assert storage_key(UUID("12345678-1234-1234-1234-123456789abc")) == "objects/12/12345678-1234-1234-1234-123456789abc"


def test_read_requires_regular_unlinked_file(tmp_path):
    (tmp_path / "folder").mkdir()
    file = tmp_path / "folder" / "file"
    file.write_bytes(b"content")
    with open_regular(tmp_path, "folder/file") as stream:
        assert stream.read() == b"content"
    (tmp_path / "link").symlink_to(file)
    (tmp_path / "alias").symlink_to(tmp_path / "folder", target_is_directory=True)
    for path in ("link", "alias/file", "folder"):
        with pytest.raises(PathError):
            with open_regular(tmp_path, path):
                pass
    (tmp_path / "hard").hardlink_to(file)
    with pytest.raises(PathError):
        with open_regular(tmp_path, "folder/file"):
            pass


@pytest.mark.parametrize("path", [
    ".orca-job.json", "folder/.orca-project.json", "attempts/001/main.inp",
    "ATTEMPTS/001/main.inp", "folder/.orca-store.json", ".uploads/upload",
    ".ops/intent", "nested/.stversions/data", ".orca-tmp-123", "bad\nname",
])
def test_rejects_protected_input_destinations(path):
    with pytest.raises(PathError):
        paths.input_path(path)


def test_input_path_preserves_relative_spelling():
    assert paths.input_path("folder/геометрия.xyz") == "folder/геометрия.xyz"


def test_flat_input_path_accepts_a_single_filename():
    assert paths.flat_input_path("main.inp") == "main.inp"
    assert paths.flat_input_path("геометрия.xyz") == "геометрия.xyz"


@pytest.mark.parametrize("path", [
    "folder/main.inp", "../main.inp", "./main.inp", "attempts", "ATTEMPTS",
    ".orca-job.json", ".uploads", "bad\nname", "", "/main.inp", "a\\b",
])
def test_flat_input_path_rejects_nested_and_reserved_names(path):
    with pytest.raises(PathError):
        paths.flat_input_path(path)


def test_input_file_record_requires_a_flat_path():
    from pydantic import ValidationError

    from orca_server.files.metadata import InputFile

    digest = "0" * 64
    assert InputFile(relative_path="main.inp", size_bytes=1, sha256=digest).relative_path == "main.inp"
    with pytest.raises(ValidationError):
        InputFile(relative_path="folder/main.inp", size_bytes=1, sha256=digest)


def test_special_file_is_rejected_without_waiting(tmp_path):
    os.mkfifo(tmp_path / "pipe")
    with pytest.raises(PathError):
        with open_regular(tmp_path, "pipe"):
            pytest.fail("A named pipe must not be opened as an input file")
