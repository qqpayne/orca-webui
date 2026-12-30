from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from orca_parse import Parser, nodes, read

from orca_server.api import attempts, dto
from orca_server.files.logs import confirmed_attempt_log
from orca_server.monitoring.log import ProgressReader
from orca_server.monitoring.progress import calculation_progress


FIXTURES = Path(__file__).resolve().parents[3] / "tests/fixtures/orca"


def stdout_log(root):
    log = root / "attempt/logs/stdout.log"
    log.parent.mkdir(parents=True)
    return log


def test_progress_keeps_scf_curves_in_their_own_blocks():
    calc = read(FIXTURES / "opt/unconverged.out")
    root = calculation_progress(calc, calc.id)
    assert root["block"]["charts"] == []
    opt, = root["tree"]["children"]
    first_cycle, second_cycle = opt["children"]
    assert [node["label"] for node in opt["children"]] == ["Cycle 1", "Cycle 2"]
    first_scf, = first_cycle["children"]
    second_scf, = second_cycle["children"]
    assert first_scf["label"] == second_scf["label"] == "SCF"
    assert first_scf["id"] != second_scf["id"]
    for node, energy, iterations in [(first_scf, -74.8966506619457135, 10), (second_scf, -74.9639761561221292, 9)]:
        block = calculation_progress(calc, node["id"])["block"]
        assert block["id"] == node["id"]
        assert block["charts"][0]["series"][0]["data"][0] == (1, energy)
        assert len(block["charts"][0]["series"][0]["data"]) == iterations
        assert [check["code"] for check in block["checks"]] == ["scf.convergence"]

    optimization = calculation_progress(calc, opt["id"])["block"]
    assert optimization["charts"][0]["series"][0]["data"] == [(1, -74.958498349527), (2, -74.964570188389)]
    assert all(not chart["id"].startswith("scf") for chart in optimization["charts"])


def test_optimization_progress_separates_measurements_from_tolerance():
    calc = read(FIXTURES / "opt/unconverged.out")
    opt, = calc.find_all(nodes.Optimization)
    optimization = dto.ProgressBlock.model_validate(calculation_progress(calc, opt.id)["block"])
    charts = {chart.id: chart for chart in optimization.charts}
    assert charts["rms_gradient"].tolerance == 0.0001
    gradient, = charts["rms_gradient"].series
    assert gradient.data == [(1, 0.0521249846), (2, 0.0254172298)]
    assert charts["energy_change"].tolerance == 5e-6
    delta, = charts["energy_change"].series
    assert delta.data == [(2, -0.0060718389)]

    first, second = opt.cycles
    first_block = dto.ProgressBlock.model_validate(calculation_progress(calc, first.id)["block"])
    assert len(first_block.criteria) == 4  # ORCA has no energy change for the first cycle.
    second_block = dto.ProgressBlock.model_validate(calculation_progress(calc, second.id)["block"])
    assert second_block.criteria[0].model_dump() == {
        "label": "Изменение энергии", "unit": "Eh", "value": -0.0060718389,
        "tolerance": 5e-6, "converged": False,
    }
    assert "Изменение энергии (Eh)" not in second_block.facts


@pytest.mark.parametrize("fixture,node_type,chart_id,point", [
    ("neb/neb_ts_converged.out", nodes.NEB, "neb-barrier", (1, 0.016527)),
    ("scan/relaxed_complete.out", nodes.RelaxedScan, "scan-energy", (1.05, -74.962098865437)),
    ("freq/imaginary.out", nodes.Frequencies, "frequencies", (6, -1117.83)),
    ("irc/complete.out", nodes.IRCBranch, "irc-energy", (4, -55.455416)),
])
def test_progress_charts_include_values_from_orca_logs(fixture, node_type, chart_id, point):
    calc = read(FIXTURES / fixture)
    selected, *_ = calc.find_all(node_type)
    block = calculation_progress(calc, selected.id)["block"]
    chart = next(chart for chart in block["charts"] if chart["id"] == chart_id)
    assert point in chart["series"][0]["data"]


def test_frequency_spectrum_keeps_mode_numbers_and_zero_intensity():
    calc = read(FIXTURES / "freq/imaginary.out")
    freq, *_ = calc.find_all(nodes.Frequencies)
    block = dto.ProgressBlock.model_validate(calculation_progress(calc, freq.id)["block"])
    spectrum = block.charts[0].spectrum
    assert spectrum.imaginary == [6]
    assert spectrum.intensities == {7: 9.97, 8: 9.98, 9: 0, 10: 7.15, 11: 7.15}


def test_progress_resumes_at_complete_lines_and_respects_the_committed_prefix(tmp_path, monkeypatch):
    log = stdout_log(tmp_path)
    data = (FIXTURES / "scf/converged.out").read_bytes().strip(b"\n")
    prefix = data.index(b"-74.9155911854512055") + 3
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
    assert live["block"]["charts"][0]["series"][0]["data"] == [(1, -74.8966506619457135)]
    assert len(parsed_lines) == data[:prefix].count(b"\n")
    assert progress(prefix) == live
    assert len(parsed_lines) == data[:prefix].count(b"\n")
    after_append = progress(len(data), node_id=scf_id)
    assert len(after_append["block"]["charts"][0]["series"][0]["data"]) == 10
    assert len(parsed_lines) == data.count(b"\n")
    assert after_append["tree"]["open"]
    final = progress(len(data), sealed=True, node_id=scf_id)
    assert not final["tree"]["open"]
    assert parsed_lines[-1].startswith("TOTAL RUN TIME:")
    assert progress(prefix) == live
    assert progress(len(data), sealed=True, node_id=scf_id) == final

    log.rename(log.with_suffix(".old"))
    log.write_bytes((FIXTURES / "scf/unconverged.out").read_bytes())
    replacement = progress(log.stat().st_size, sealed=True, node_id=scf_id)
    assert replacement["block"]["charts"][0]["series"][0]["data"][-1] == (2, -74.9155911854512)
    assert replacement["block"]["checks"][0]["status"] == "fail"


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
    assert result["block"]["facts"]["Энергия (Eh)"] == -74.958498349527
