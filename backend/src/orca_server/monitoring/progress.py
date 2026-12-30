"""Project orca-parse nodes into the calculation tree and one block of detail."""
from math import isfinite

from orca_parse import check, nodes


_POINTS = (nodes.RelaxedScanPoint, nodes.RigidScanPoint)
_ITERATION = "Итерация"
_CYCLE = "Цикл"
_CRITERIA = (
    ("energy_change", "Изменение энергии", "Eh"),
    ("rms_gradient", "RMS градиента", "Eh/bohr"),
    ("max_gradient", "Макс. градиент", "Eh/bohr"),
    ("rms_step", "RMS шага", "bohr"),
    ("max_step", "Макс. шаг", "bohr"),
)


def _label(node):
    label = type(node).__name__
    if isinstance(node, (nodes.Cycle, *_POINTS)):
        return f"{label} {node.number}"
    if isinstance(node, nodes.IRCBranch):
        return f"{label} ({node.direction})"
    return label


def _tree(node):
    return {"id": node.id, "label": _label(node), "open": node.end is None,
            "children": [_tree(child) for child in node.children]}


def _chart(id_, title, unit, axis, series, *, bars=False):
    return {
        "id": id_, "title": title, "unit": unit, "x_label": axis, "bars": bars,
        "series": [{"name": name, "data": data} for name, points in series.items()
                   if (data := [(x, y) for x, y in points
                                if y is not None and isfinite(x) and isfinite(y)])],
    }


def _columns(rows, labels):
    return {label: [(row.number, getattr(row, field)) for row in rows]
            for label, field in labels.items()}


def _optimization_charts(node):
    cycles = node.cycles
    yield _chart("optimization-energy", "Энергия оптимизации", "Eh", _CYCLE,
                 _columns(cycles, {"Энергия": "energy"}))
    for name, label, unit in _CRITERIA:
        values = [(cycle.number, cycle.criteria[name]) for cycle in cycles if name in cycle.criteria]
        series = {label: [(number, criterion.value) for number, criterion in values]}
        tolerance_points = [(number, criterion.tolerance) for number, criterion in values
                            if isfinite(criterion.tolerance)]
        tolerances = {tolerance for _, tolerance in tolerance_points}
        if len(tolerances) > 1:
            series["Допуск"] = tolerance_points
        chart = _chart(name, label, unit, _CYCLE, series)
        if len(tolerances) == 1:
            chart["tolerance"] = tolerances.pop()
        yield chart


def _charts(node):
    if isinstance(node, nodes.SCF):
        yield _chart("scf-energy", "Энергия SCF", "Eh", _ITERATION,
                     _columns(node.iterations, {"Энергия": "energy"}))
        yield _chart("scf-delta", "Изменение энергии SCF", "Eh", _ITERATION,
                     _columns(node.iterations, {"ΔE": "delta_energy"}))
        yield _chart("scf-density", "Сходимость плотности SCF", "", _ITERATION,
                     _columns(node.iterations, {"RMS": "rms_dp", "Max": "max_dp"}))
    elif isinstance(node, nodes.Optimization):
        yield from _optimization_charts(node)
    elif isinstance(node, nodes.Scan):
        profile = node.profile()
        rows = [(number, coords, energy) for number, coords, energy in
                zip(profile.numbers, profile.coordinates, profile.energies)
                if energy is not None]
        by_coordinate = len(node.axes) == 1 and all(coords and coords[0] is not None for _, coords, _ in rows)
        axis = str(node.axes[0].coordinate) if by_coordinate else "Точка"
        yield _chart("scan-energy", "Энергетический профиль SCAN", "Eh", axis, {
            "Энергия": [(coords[0] if by_coordinate else number, energy) for number, coords, energy in rows],
        })
    elif isinstance(node, nodes.NEB):
        yield _chart("neb-force", "Сходимость NEB", "Eh/bohr", _ITERATION,
                     _columns(node.iterations, {"Max": "max_force", "RMS": "rms_force"}))
        yield _chart("neb-barrier", "Барьер NEB", "Eh", _ITERATION,
                     _columns(node.iterations, {"Барьер": "barrier"}))
        yield _chart("neb-profile", "Энергетический профиль NEB", "kcal/mol", "Расстояние, Å", {
            "Относительная энергия": [(image.distance, image.relative_energy) for image in node.profile],
        })
    elif isinstance(node, nodes.Vibrations):
        chart = _chart("frequencies", "Колебательные частоты", "cm⁻¹", "Мода",
                       _columns(node.modes, {"Частота": "frequency"}), bars=True)
        chart["spectrum"] = {
            "imaginary": [mode.number for mode in node.imaginary_modes],
            "intensities": {mode.number: mode.ir_intensity for mode in node.modes
                            if mode.ir_intensity is not None and isfinite(mode.ir_intensity)},
        }
        yield chart
    elif isinstance(node, nodes.IRCBranch):
        yield _chart("irc-energy", "Энергия IRC", "Eh", "Шаг",
                     _columns(node.steps, {"Энергия": "energy"}))
        yield _chart("irc-gradient", "Градиент IRC", "Eh/bohr", "Шаг",
                     _columns(node.steps, {"Max": "max_gradient", "RMS": "rms_gradient"}))


def _facts(node):
    facts = {}
    if isinstance(node, nodes.Calculation):
        facts = {"Версия ORCA": node.version, "Модуль ошибки": node.termination.error_module,
                 "Сообщение ORCA": node.termination.message}
    if isinstance(node, nodes.Evaluation):
        facts.update({"Метод": node.method, "Энергия (Eh)": node.energy})
    if isinstance(node, nodes.Optimization):
        facts.update({"Циклы": len(node.cycles),
                      "Конечная энергия (Eh)": node.final_evaluation.energy if node.final_evaluation else None})
    if isinstance(node, _POINTS):
        facts["Координаты"] = ", ".join(str(value) for value in node.coordinates if value is not None) or None
        facts["Энергия (Eh)"] = node.energy
    if isinstance(node, nodes.SCF):
        facts = {"Итерации": len(node.iterations), "Энергия SCF (Eh)": node.energy}
    if isinstance(node, nodes.Scan):
        points = sum(energy is not None for energy in node.profile().energies)
        facts = {"Точки с энергией": f"{points} / {node.expected_points}" if node.expected_points else points}
        if isinstance(node, nodes.ScanTS):
            facts["Выбранная точка"] = node.selected_point_number
    if isinstance(node, nodes.NEB):
        facts = {"Метод": node.method, "Итерации": len(node.iterations), "Изображения": len(node.profile)}
    if isinstance(node, nodes.Vibrations):
        facts = {"Метод": node.method, "Моды": len(node.modes), "Мнимые моды": len(node.imaginary_modes)}
    if isinstance(node, nodes.Thermochemistry):
        facts = {"Температура (K)": node.temperature, "Давление (atm)": node.pressure,
                 "Нулевая энергия (Eh)": node.zpe, "Энтальпия (Eh)": node.enthalpy,
                 "Энергия Гиббса (Eh)": node.gibbs_free_energy}
    if isinstance(node, nodes.IRCBranch):
        facts = {"Шаги": len(node.steps)}
    return {key: value for key, value in facts.items()
            if value is not None and (not isinstance(value, float) or isfinite(value))}


def _cycle_criteria(node):
    if not isinstance(node, nodes.Cycle):
        return []
    return [
        {"label": label, "unit": unit, "value": criterion.value, "tolerance": criterion.tolerance,
         "converged": criterion.converged}
        for name, label, unit in _CRITERIA
        if (criterion := node.criteria.get(name)) and isfinite(criterion.value) and isfinite(criterion.tolerance)
    ]


def calculation_progress(calc: nodes.Calculation | None, node_id: str | None):
    if calc is None or (not calc.children and calc.version is None and calc.termination.normal is None):
        return {"tree": None, "active_node_id": None, "block": None}
    active = calc
    while active.end is None and (child := next(
        (child for child in reversed(active.children) if child.end is None), None
    )) is not None:
        active = child
    default = active if active is not calc else (calc.children[-1] if calc.children else calc)
    selected = next((node for node in calc.walk() if node.id == node_id), default) if node_id else default
    return {"tree": _tree(calc), "active_node_id": active.id if active is not calc else None,
            "block": {"id": selected.id, "label": _label(selected),
                      "start_line": selected.start.line, "end_line": selected.end.line if selected.end else None,
                      "facts": _facts(selected), "criteria": _cycle_criteria(selected),
                      "charts": [chart for chart in _charts(selected) if chart["series"]],
                      "checks": [{"code": result.code, "status": result.status, "message": result.message}
                                 for result in check(calc).results if result.node_id == selected.id]}}


def final_metrics(calc: nodes.Calculation):
    """Collect the summary fields stored when an attempt is finalized."""
    metrics = {}

    def store(kind, value, unit, node):
        if value is not None and isfinite(value):
            metrics[kind] = {"kind": kind, "value": value, "unit": unit, "stage": type(node).__name__}

    for node in calc.walk():
        if isinstance(node, nodes.Evaluation):
            store("final_energy", node.energy, "Eh", node)
        if isinstance(node, nodes.Cycle):
            for name in ("rms_gradient", "max_gradient"):
                if criterion := node.criteria.get(name):
                    store(f"opt_{name}", criterion.value, "Eh/bohr", node)
        if isinstance(node, nodes.NEB) and node.iterations:
            store("neb_barrier", node.iterations[-1].barrier, "Eh", node)
        if isinstance(node, nodes.Scan):
            store("scan_completed", sum(energy is not None for energy in node.profile().energies), "points", node)
    return tuple(metrics.values())
