from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from orca_parse import Parser, read

from orca_server.api import attempts
from orca_server.files.logs import confirmed_attempt_log
from orca_server.monitoring.log import ProgressReader
from orca_server.monitoring.progress import calculation_progress


FIXTURES = Path(__file__).resolve().parents[3] / "tests/fixtures/orca"


def stdout_log(root):
    log = root / "attempt/logs/stdout.log"
    log.parent.mkdir(parents=True)
    return log


def test_progress_keeps_scf_curves_in_their_own_blocks():
    calc = read(FIXTURES / "opt/two_cycles.out")
    root = calculation_progress(calc, calc.id)
    assert root["block"]["charts"] == []
    opt, = root["tree"]["children"]
    first_cycle, second_cycle = opt["children"]
    assert [node["label"] for node in opt["children"]] == ["Cycle 1", "Cycle 2"]
    first_scf, = first_cycle["children"]
    second_scf, = second_cycle["children"]
    assert first_scf["label"] == second_scf["label"] == "SCF"
    assert first_scf["id"] != second_scf["id"]
    for node, energy in [(first_scf, -74.8966506619457135), (second_scf, -74.9639761561221292)]:
        block = calculation_progress(calc, node["id"])["block"]
        assert block["id"] == node["id"]
        assert block["charts"][0]["series"][0]["data"][0] == (1, energy)
        assert len(block["charts"][0]["series"][0]["data"]) == 2
        assert [check["code"] for check in block["checks"]] == ["scf.convergence"]

    optimization = calculation_progress(calc, opt["id"])["block"]
    assert optimization["charts"][0]["series"][0]["data"] == [(1, -74.958498349527), (2, -74.964570188389)]
    assert all(not chart["id"].startswith("scf") for chart in optimization["charts"])


def test_progress_resumes_at_complete_lines_and_respects_the_committed_prefix(tmp_path, monkeypatch):
    log = stdout_log(tmp_path)
    data = (FIXTURES / "scf/converged.out").read_bytes().strip(b"\n")
    prefix = data.index(b"-75.1234500000") + 3
    log.write_bytes(data)
    reader, attempt_id = ProgressReader(), uuid4()
    original_feed = Parser.feed
    parsed_lines = []

    def count_lines(parser, line):
        parsed_lines.append(line)
        return original_feed(parser, line)

    monkeypatch.setattr(Parser, "feed", count_lines)

    def progress(size, sealed=False, node_id=None):
        with confirmed_attempt_log(tmp_path, "attempt", "stdout", size) as (stream, end):
            return reader.read(attempt_id, stream, end, sealed, node_id)

    live = progress(prefix)
    scf_id = live["active_node_id"]
    assert live["block"]["charts"][0]["series"][0]["data"] == [(1, -75.0)]
    assert len(parsed_lines) == data[:prefix].count(b"\n")
    assert progress(prefix) == live
    assert len(parsed_lines) == data[:prefix].count(b"\n")
    after_append = progress(len(data), node_id=scf_id)
    assert len(after_append["block"]["charts"][0]["series"][0]["data"]) == 3
    assert len(parsed_lines) == data.count(b"\n")
    assert after_append["tree"]["open"]
    final = progress(len(data), sealed=True, node_id=scf_id)
    assert not final["tree"]["open"]
    assert parsed_lines[-1] == "****ORCA TERMINATED NORMALLY****"
    assert progress(prefix) == live
    assert progress(len(data), sealed=True, node_id=scf_id) == final

    log.rename(log.with_suffix(".old"))
    log.write_bytes((FIXTURES / "scf/unconverged.out").read_bytes())
    assert progress(log.stat().st_size, sealed=True)["block"]["facts"]["Энергия (Eh)"] == -74.9


def test_attempt_progress_parses_the_open_log_after_releasing_the_tree_transaction(tmp_path, monkeypatch):
    log = stdout_log(tmp_path)
    committed = (FIXTURES / "scf/converged.out").read_bytes()
    log.write_bytes(committed + b"PROGRAM Version 9.9.9\n")
    attempt_id = uuid4()
    record = SimpleNamespace(finalized_at=None, started_at=None, events=[], reserved_at=datetime.now(UTC))
    entry = SimpleNamespace(id=attempt_id, path="attempt", record=record)

    @contextmanager
    def transaction():
        yield object()
        log.rename(log.with_suffix(".moved"))

    state = SimpleNamespace(sessions=SimpleNamespace(begin=transaction), progress=ProgressReader())
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    monkeypatch.setattr(attempts, "tree_attempt", lambda *args: (None, entry))
    monkeypatch.setattr(attempts, "tree_log", lambda *args: (len(committed), True))
    monkeypatch.setattr(attempts, "storage", lambda _: SimpleNamespace(root=tmp_path))
    original_feed = Parser.feed

    def feed_after_move(parser, line):
        assert not log.exists()
        return original_feed(parser, line)

    monkeypatch.setattr(Parser, "feed", feed_after_move)
    result = attempts.progress(attempt_id, request, _user=None)
    assert result["block"]["facts"]["Энергия (Eh)"] == -75.123456789
