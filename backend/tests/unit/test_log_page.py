from base64 import b64decode
from contextlib import nullcontext
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from orca_server.api import attempts
from orca_server.api.errors import ApiError, register_errors
from orca_server.files.logs import log_line_offset


@pytest.mark.parametrize("tree_storage", [True, False])
def test_log_tail_starts_at_the_committed_end_and_resumes_from_the_cursor(tmp_path, monkeypatch, tree_storage):
    attempt_id = uuid4()
    entry = SimpleNamespace(id=attempt_id, path="attempt", record=SimpleNamespace(files=[]))
    log = tmp_path / "attempt/logs/stdout.log"
    log.parent.mkdir(parents=True)
    log.write_bytes(b"start\nlast cycle\nuncommitted")
    committed = len(b"start\nlast cycle\n")
    reservation = SimpleNamespace(stdout_offset=committed)
    db = SimpleNamespace(get=lambda model, key: reservation)
    app = FastAPI()
    register_errors(app)
    app.state.sessions = SimpleNamespace(begin=lambda: nullcontext(db))
    app.dependency_overrides[attempts.browser_user] = lambda: None
    app.include_router(attempts.router)
    storage = SimpleNamespace(root=tmp_path, blob_path=lambda _: tmp_path / "sealed", part_path=lambda _: log)
    monkeypatch.setattr(attempts, "storage", lambda _: storage)
    monkeypatch.setattr(attempts, "tree_attempt", lambda *args: (None, entry) if tree_storage else None)
    if not tree_storage:
        monkeypatch.setattr(attempts, "get_attempt", lambda *args: None)
        monkeypatch.setattr(attempts, "get_log", lambda *args, **kwargs: SimpleNamespace(
            committed_offset=reservation.stdout_offset, final_blob_id=None))

    with TestClient(app) as client:
        url = f"/attempts/{attempt_id}/logs/stdout"
        first = client.get(url, params={"tail": True, "limit_bytes": 11})
        first.raise_for_status()
        page = first.json()
        assert b64decode(page["data_base64"]) == b"last cycle\n"
        assert page["next_offset"] == page["committed_offset"] == committed
        assert page["final"] is False

        located = client.get(url, params={"line": 2, "limit_bytes": 8}).json()
        data = b64decode(located["data_base64"])
        start = located["next_offset"] - len(data)
        assert located["line_offset"] == len(b"start\n")
        assert data[located["line_offset"] - start:] == b"last c"
        missing = client.get(url, params={"line": 3})
        assert missing.status_code == 404
        assert missing.json()["code"] == "log_line_not_found"

        reservation.stdout_offset += 2
        resumed = client.get(url, params={"tail": True, "offset": page["next_offset"], "limit_bytes": 11}).json()
        assert b64decode(resumed["data_base64"]) == b"un"
        assert resumed["next_offset"] == committed + 2

        forward = client.get(url, params={"offset": 0, "limit_bytes": 6}).json()
        assert b64decode(forward["data_base64"]) == b"start\n"
        assert forward["next_offset"] == 6


def test_line_offsets_match_physical_lines_across_chunks_and_byte_encodings():
    header = "строка\r\n".encode()
    long_line = b"x" * (1024 * 1024 - len(header)) + b"\n"
    data = header + long_line + b"\nlast"
    stream = BytesIO(data)
    assert log_line_offset(stream, len(data), 1) == 0
    assert log_line_offset(stream, len(data), 2) == len(header)
    assert log_line_offset(stream, len(data), 3) == len(header + long_line)
    assert log_line_offset(stream, len(data), 4) == len(header + long_line) + 1
    with pytest.raises(ApiError, match="outside the committed log"):
        log_line_offset(stream, len(data), 5)
