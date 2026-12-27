from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

from orca_server.api import attempts
from orca_server.files.logs import confirmed_attempt_log
from orca_server.monitoring.ingest import filesystem_progress
from orca_server.monitoring.parser import OrcaParser


def stdout_log(root):
    log = root / "attempt/logs/stdout.log"
    log.parent.mkdir(parents=True)
    return log


def progress(root, size, cursor=0, *, final=False, limit=1000):
    with confirmed_attempt_log(root, "attempt", "stdout", size) as (stream, end):
        return filesystem_progress(root, stream, end, final, datetime.now(UTC), cursor, limit)


def test_progress_parses_long_optts_history_once_and_reads_only_the_appended_lines(tmp_path, monkeypatch):
    log = stdout_log(tmp_path)
    stdout = b"Program Version 6.1.0\nTS OPTIMIZATION\n" + b"".join(
        f"GEOMETRY OPTIMIZATION CYCLE {cycle}\nSCF ITERATIONS\n".encode()
        + b"".join(f"{iteration} -75.001 -0.001 0.0002 0.0003\n".encode() for iteration in range(1, 19))
        + b"SCF CONVERGED\nFINAL SINGLE POINT ENERGY -75.001\n"
        + b"CARTESIAN GRADIENT AND GEOMETRY DETAILS\n" * 20
        for cycle in range(1, 261)
    )
    log.write_bytes(stdout)
    original_feed = OrcaParser.feed
    parsed_lines = 0

    def count_lines(parser, line):
        nonlocal parsed_lines
        parsed_lines += 1
        return original_feed(parser, line)

    monkeypatch.setattr(OrcaParser, "feed", count_lines)
    cursors = []
    cursor = 0
    while True:
        page = progress(tmp_path, len(stdout), cursor, limit=999)
        cursors.extend(sample["cursor"] for sample in page["samples"])
        cursor = page["next_cursor"]
        if len(page["samples"]) < 999:
            break

    assert len(cursors) == 260 * (18 * 4 + 2)
    assert cursors == sorted(set(cursors))
    assert page["iteration"] == 260
    assert parsed_lines == stdout.count(b"\n")
    for _ in range(2):
        assert progress(tmp_path, len(stdout), cursor)["samples"] == []
        assert parsed_lines == stdout.count(b"\n")

    appended = b"GEOMETRY OPTIMIZATION CYCLE 261\nFINAL SINGLE POINT ENERGY -75.002\n"
    with log.open("ab") as stream:
        stream.write(appended)
    page = progress(tmp_path, len(stdout) + len(appended), cursor)
    assert [(sample["kind"], sample["value"]) for sample in page["samples"]] == [
        ("opt_energy", -75.002), ("final_energy", -75.002),
    ]
    assert page["iteration"] == 261
    assert parsed_lines == (stdout + appended).count(b"\n")


def test_progress_respects_committed_prefix_with_cached_partial_line_and_older_cursors(tmp_path):
    log = stdout_log(tmp_path)
    first = b"TS OPTIMIZATION\nGEOMETRY OPTIMIZATION CYCLE 1\nFINAL SINGLE POINT ENERGY -14.0\n"
    rest = b"GEOMETRY OPTIMIZATION CYCLE 2\nFINAL SINGLE POINT ENERGY -14.1"
    log.write_bytes(first + rest)

    page = progress(tmp_path, len(first), limit=1)
    assert [sample["kind"] for sample in page["samples"]] == ["opt_energy"]
    second = progress(tmp_path, len(first) + len(rest), page["next_cursor"])
    assert [sample["kind"] for sample in second["samples"]] == ["final_energy"]
    assert second["iteration"] == 2
    sealed = progress(tmp_path, len(first) + len(rest), second["next_cursor"], final=True)
    assert [sample["value"] for sample in sealed["samples"]] == [-14.1, -14.1]
    assert progress(tmp_path, len(first) + len(rest), second["next_cursor"])["samples"] == []
    older = progress(tmp_path, len(first))
    assert [sample["value"] for sample in older["samples"]] == [-14.0, -14.0]
    assert older["iteration"] == 1

    replacement = b"TS OPTIMIZATION\nGEOMETRY OPTIMIZATION CYCLE 1\nFINAL SINGLE POINT ENERGY -99.0\n"
    log.rename(log.with_suffix(".old"))
    log.write_bytes(replacement)
    assert [sample["value"] for sample in progress(tmp_path, len(replacement))["samples"]] == [-99.0, -99.0]


def test_attempt_progress_parses_the_open_log_after_releasing_the_tree_transaction(tmp_path, monkeypatch):
    log = stdout_log(tmp_path)
    committed = b"FINAL SINGLE POINT ENERGY -14.0\n"
    log.write_bytes(committed + b"FINAL SINGLE POINT ENERGY -99.0\n")
    attempt_id = uuid4()
    record = SimpleNamespace(finalized_at=None, started_at=None, events=[], reserved_at=datetime.now(UTC))
    entry = SimpleNamespace(id=attempt_id, path="attempt", record=record)

    @contextmanager
    def transaction():
        yield object()
        log.rename(log.with_suffix(".moved"))

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(sessions=SimpleNamespace(begin=transaction))))
    monkeypatch.setattr(attempts, "tree_attempt", lambda *args: (None, entry))
    monkeypatch.setattr(attempts, "tree_log", lambda *args: (len(committed), False))
    monkeypatch.setattr(attempts, "tree_checks", lambda *args: [])
    monkeypatch.setattr(attempts, "storage", lambda _: SimpleNamespace(root=tmp_path))
    original_feed = OrcaParser.feed

    def feed_after_move(parser, line):
        assert not log.exists()
        return original_feed(parser, line)

    monkeypatch.setattr(OrcaParser, "feed", feed_after_move)
    page = attempts.progress(attempt_id, request, after_cursor=0, limit=1000, _user=None)
    assert [sample["value"] for sample in page["samples"]] == [-14.0]
