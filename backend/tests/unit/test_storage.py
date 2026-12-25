from hashlib import sha256
from uuid import uuid4

import pytest

from orca_server.api.errors import ApiError
from orca_server.files import storage as files
from orca_server.files.paths import PathError
from orca_server.files.storage import Storage


def test_durable_chunk_and_replay(tmp_path):
    storage = Storage(tmp_path)
    object_id = uuid4()
    first, second = b"first", b"second"
    assert storage.append(object_id, 0, 0, first, sha256(first).hexdigest()) == len(first)
    # Simulate a crash after bytes reached disk but before the offset committed.
    with storage.part_path(object_id).open("ab") as file:
        file.write(b"uncommitted")
    assert storage.append(object_id, len(first), 0, first, sha256(first).hexdigest()) == len(first)
    with pytest.raises(ApiError):
        storage.append(object_id, len(first), 0, b"wrong", sha256(b"wrong").hexdigest())
    assert storage.append(object_id, len(first), len(first), second, sha256(second).hexdigest()) == len(first + second)
    digest = sha256(first + second).hexdigest()
    final = storage.seal(object_id, len(first + second), digest)
    assert final.read_bytes() == first + second
    assert storage.seal(object_id, len(first + second), digest) == final
    assert storage.append(object_id, len(first + second), 0, first, sha256(first).hexdigest()) == len(first + second)


def test_missing_confirmed_prefix_is_never_recreated(tmp_path):
    storage = Storage(tmp_path)
    object_id = uuid4()
    with pytest.raises(ApiError) as error:
        storage.append(object_id, 10, 10, b"tail", sha256(b"tail").hexdigest())
    assert error.value.status == 409
    assert not storage.part_path(object_id).exists()


def test_atomic_publication_preserves_existing_destination(tmp_path):
    files.publish(tmp_path, "input.inp", lambda output: output.write(b"original"))
    with pytest.raises(FileExistsError):
        files.publish(tmp_path, "input.inp", lambda output: output.write(b"replacement"))
    assert (tmp_path / "input.inp").read_bytes() == b"original"
    assert {path.name for path in tmp_path.iterdir()} == {"input.inp"}


def test_publication_detects_changed_parent(tmp_path):
    root = tmp_path / "files"
    root.mkdir()
    (root / "project").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    def replace_parent(output):
        output.write(b"staged")
        (root / "project").rename(root / "moved")
        (root / "project").symlink_to(outside, target_is_directory=True)

    with pytest.raises(PathError):
        files.publish(root, "project/main.inp", replace_parent)
    assert list(outside.iterdir()) == []
    assert list((root / "moved").iterdir()) == []


def test_move_preserves_both_directories_on_conflict(tmp_path):
    (tmp_path / "draft").mkdir()
    (tmp_path / "occupied").mkdir()
    (tmp_path / "draft/input.inp").write_bytes(b"input")
    with pytest.raises(FileExistsError):
        files.move_noreplace(tmp_path, "draft", "occupied")
    assert (tmp_path / "draft/input.inp").read_bytes() == b"input"
    assert list((tmp_path / "occupied").iterdir()) == []
    files.move_noreplace(tmp_path, "draft", "renamed")
    assert (tmp_path / "renamed/input.inp").read_bytes() == b"input"
    assert not (tmp_path / "draft").exists()


def test_moves_reject_symlink_and_hardlink_sources(tmp_path):
    source = tmp_path / "source"
    source.write_bytes(b"content")
    (tmp_path / "symbolic").symlink_to(source)
    (tmp_path / "hard").hardlink_to(source)
    for path in ("symbolic", "hard", "source"):
        with pytest.raises(PathError):
            files.move_noreplace(tmp_path, path, "destination")
    assert source.read_bytes() == b"content"
    assert not (tmp_path / "destination").exists()


def test_volume_requires_explicit_format_and_valid_identity(tmp_path):
    from orca_server.files.volume import VolumeError, format_volume, open_volume

    with pytest.raises(VolumeError):
        open_volume(tmp_path)
    marker = format_volume(tmp_path)
    assert format_volume(tmp_path) == open_volume(tmp_path, expected_id=marker.id) == marker
    assert {path.name for path in tmp_path.iterdir()} == {
        ".orca-store.json", "projects", "archive", ".uploads", ".ops",
    }
    with pytest.raises(VolumeError):
        open_volume(tmp_path, expected_id=uuid4())
    (tmp_path / ".orca-store.json").write_text('{"schema_version": 999}')
    with pytest.raises(VolumeError):
        open_volume(tmp_path)


def test_format_preserves_existing_unmarked_data(tmp_path):
    from orca_server.files.volume import VolumeError, format_volume

    path = tmp_path / "legacy.inp"
    path.write_bytes(b"legacy")
    with pytest.raises(VolumeError):
        format_volume(tmp_path)
    assert list(tmp_path.iterdir()) == [path]
    assert path.read_bytes() == b"legacy"
