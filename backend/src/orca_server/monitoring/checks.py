"""Technical status and convergence checks for finalized ORCA calculations."""
from os import SEEK_END
from pathlib import Path
import re

from orca_parse import check, nodes, parse_input
from orca_parse.core.plan import CalculationPlan
from orca_parse.core.report import CheckResult, Report

from orca_server.db import utcnow
from orca_server.monitoring.log import read_sealed_calculation

FAILURE = re.compile(r'ERROR TERMINATION|ORCA FINISHED BY ERROR|(?:SCF|OPTIMIZATION|NEB|IRC|SCAN).*?(?:NOT CONVERGED|DID NOT CONVERGE|FAILED TO CONVERGE|NOT CONVERGE)', re.I)
FREQUENCY = re.compile(r'^\s*\d+\s*:\s*([+-]?\d+(?:\.\d+)?)\s+cm\s*(?:\*\*-1|\^-1|-1)', re.I)


def classify_input(content: str) -> set[str]:
    return _required_checks(parse_input(content.splitlines()), content)


def _required_checks(plan: CalculationPlan, content: str) -> set[str]:
    stages = {stage.node_type for stage in plan.stages}
    if nodes.RelaxedScan in stages:
        return {'scf', 'scan'}
    if nodes.NEB in stages:
        return {'scf', 'neb', 'optimization'} if nodes.TSOptimization in stages else {'scf', 'neb'}
    if stages & {nodes.Optimization, nodes.TSOptimization}:
        return {'scf', 'optimization'}

    # orca-parse 0.2 defaults to a single-point plan for any unrecognized
    # keyword line. Keep WebUI's explicit applicability rules for that case
    # and for calculation keywords the input reader does not model.
    keys = {
        keyword
        for line in content.splitlines() if line.lstrip().startswith('!')
        for keyword in re.findall(r'[a-z][a-z0-9_-]*', re.sub(r'"[^"]*"|#.*', '', line).lower())
    }
    if any(key.startswith('neb-') for key in keys):
        return {'scf', 'neb'}
    if 'copt' in keys:
        return {'scf', 'optimization'}
    if stages & {nodes.Frequencies, nodes.IRC}:
        return set()
    if any(stage.node_type is nodes.Evaluation and stage.method == 'engrad' for stage in plan.stages):
        return {'scf'}
    if keys & {'sp', 'hf', 'rhf', 'uhf', 'rks', 'uks', 'b3lyp', 'pbe', 'pbe0', 'bp86', 'mp2',
               'ccsd', 'r2scan', 'r2scan-3c', 'b97-3c', 'wb97x-d3'}:
        return {'scf'}
    if keys & {'md', 'esd', 'tddft', 'cis', 'plot', 'properties'}:
        return set()
    return {'applicability'}


def _scan_checks(calculation: nodes.Calculation, report: Report, expected_points: int | None) -> tuple[CheckResult, ...]:
    scans = calculation.children_of(nodes.RelaxedScan)
    if len(scans) != 1:
        return ()
    scan, = scans
    completeness = tuple(item for item in report.by_code('scan.complete') if item.node_id == scan.id)
    points = scan.children_of(nodes.RelaxedScanPoint)
    point_ids = {point.id for point in points}
    convergence = tuple(item for item in report.by_code('optimization.convergence') if item.node_id in point_ids)
    # ScanTS can stop at a maximum. WebUI requires every point declared in the input.
    if (not completeness or not expected_points or len(points) != expected_points
            or point_ids != {item.node_id for item in convergence}):
        return tuple(item for item in (*completeness, *convergence) if item.passed is False)
    return completeness + convergence


def _convergence_checks(calculation: nodes.Calculation, plan: CalculationPlan,
                        required: set[str]) -> dict[str, tuple[CheckResult, ...]]:
    report = check(calculation, plan)
    scf = report.by_code('scf.convergence')
    if required == {'scf'}:
        evaluation_ids = {node.id for stage in calculation.children_of(nodes.Evaluation) for node in stage.walk()}
        scf = tuple(item for item in scf if item.node_id in evaluation_ids)
    results = {'scf': scf}
    if 'scan' in required:
        results['scan'] = _scan_checks(calculation, report, plan.scan_points)
    if 'neb' in required:
        neb_ids = {node.id for node in calculation.children_of(nodes.NEB)}
        results['neb'] = tuple(item for item in report.by_code('neb.convergence') if item.node_id in neb_ids)
    if 'optimization' in required:
        stages = calculation.children
        if 'neb' in required:
            expected = {nodes.TSOptimization}
            neb_index = next((index for index, stage in enumerate(stages) if isinstance(stage, nodes.NEB)), len(stages))
            stages = stages[neb_index + 1:]
        else:
            expected = {stage.node_type for stage in plan.stages if issubclass(stage.node_type, nodes.Optimization)}
            expected = expected or {nodes.Optimization}
        stage_ids = {stage.id for stage in stages if type(stage) in expected}
        results['optimization'] = tuple(
            item for item in report.by_code('optimization.convergence') if item.node_id in stage_ids
        )
    return results


def result_checks(attempt, stdout: Path, stderr: Path, input_text: str, *,
                  calculation: nodes.Calculation | None = None) -> tuple[str, list[dict]]:
    plan = parse_input(input_text.splitlines())
    required = _required_checks(plan, input_text)
    if calculation is None:
        with stdout.open('rb') as stream:
            calculation = read_sealed_calculation(stream, stream.seek(0, SEEK_END))
    fatal = None
    frequencies = 0
    imaginary = 0

    for channel, path in (('stdout', stdout), ('stderr', stderr)):
        with path.open('rb') as file:
            while line := file.readline(1024 * 1024):
                text = line.decode('utf-8', errors='replace').upper()
                offset = file.tell() - len(line)
                if FAILURE.search(text):
                    fatal = {'channel': channel, 'offset': offset, 'message': text.strip()[:500]}
                if channel == 'stdout' and (found := FREQUENCY.match(text)):
                    frequencies += 1
                    imaginary += float(found.group(1)) < 0
    exited = attempt.termination_reason == 'exited' and attempt.exit_code == 0
    technical = 'succeeded' if exited and calculation.termination.normal is True else 'failed'
    checked_at = utcnow().isoformat()
    checks = [
        {'key': 'technical', 'required': True, 'status': 'pass' if technical == 'succeeded' else 'fail',
         'evidence': {'message': 'Process exit and normal termination marker'}, 'checked_at': checked_at},
        {'key': 'error_markers', 'required': True, 'status': 'fail' if fatal else 'pass',
         'evidence': fatal or {'message': 'No known error markers'}, 'checked_at': checked_at},
    ]
    results = _convergence_checks(calculation, plan, required) if 'scf' in required else {}
    for key in sorted(required):
        findings = results.get(key, ())
        failure = next((item for item in findings if item.passed is False), None)
        if failure is not None:
            status, message = 'fail', failure.message
        elif findings and all(item.passed is True for item in findings):
            status, message = 'pass', findings[0].message
        else:
            status = 'not_run'
            message = ('Calculation type could not be determined' if key == 'applicability'
                       else 'Required convergence evidence unavailable')
        checks.append({'key': key, 'required': True, 'status': status,
                       'evidence': {'message': message}, 'checked_at': checked_at})
    if frequencies or any(stage.node_type is nodes.Frequencies for stage in plan.stages):
        checks.append({'key': 'frequency', 'required': False, 'status': 'pass' if frequencies else 'not_run',
                       'evidence': {'message': f'{frequencies} frequencies, {imaginary} imaginary', 'count': frequencies, 'imaginary': imaginary},
                       'checked_at': checked_at})
    return technical, sorted(checks, key=lambda item: item['key'])
