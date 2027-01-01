from pathlib import Path
import re
from types import SimpleNamespace

import pytest

from orca_server.monitoring.checks import classify_input, result_checks

ROOT = Path(__file__).resolve().parents[3] / 'tests/fixtures/orca'


@pytest.mark.parametrize('command,required', [
    ('! TightIRC', set()),
    ('! EnGrad', {'scf'}),
    ('! B3LYP', {'scf'}),
    ('! COpt Freq', {'scf', 'optimization'}),
    ('! NEB-TS', {'scf', 'neb', 'optimization'}),
    ('! ScanTS\n%geom\n Scan\n G 0 = 0.95, 1.05, 3\n end\nend', {'scf', 'scan'}),
    ('! Opt\n%geom Calc_Hess true end\n* xyzfile 0 1 "scan.xyz"', {'scf', 'optimization'}),
    ('! MD', set()),
    ('! Unidentified # Opt', {'applicability'}),
    ('! Unidentified "copt"', {'applicability'}),
])
def test_classify_input_uses_plan_and_explicit_webui_fallbacks(command, required):
    assert classify_input(command) == required


@pytest.mark.parametrize('fixture,command,exit_code,expected', [
    ('neb/neb_ts_converged.out', '! NEB-TS HF STO-3G', 0, 'succeeded'),
    ('neb/neb_ts_unconverged.out', '! NEB-TS HF STO-3G', 0, 'failed'),
    ('freq/imaginary.out', '! FREQ HF STO-3G', 0, 'succeeded'),
    ('irc/complete.out', '! IRC HF STO-3G', 0, 'succeeded'),
    ('irc/error.out', '! IRC HF STO-3G', 2, 'failed'),
])
def test_specialized_checks(fixture, command, exit_code, expected, tmp_path):
    stderr = tmp_path / 'stderr'
    stderr.touch()
    attempt = SimpleNamespace(termination_reason='exited', exit_code=exit_code, orca_version='6.1.1')
    technical, checks = result_checks(attempt, ROOT / fixture, stderr, command)
    assert technical == expected
    assert all(check['status'] == 'pass' for check in checks if check['required']) == (expected == 'succeeded')
    if fixture == 'neb/neb_ts_unconverged.out':
        assert next(check for check in checks if check['key'] == 'optimization')['status'] == 'fail'
    if 'FREQ' in command:
        assert any(check['key'] == 'frequency' and not check['required'] for check in checks)


@pytest.mark.parametrize('fixture,command,expected', [
    ('opt/converged.out', '! Opt', True),
    ('opt/ts_converged.out', '! OptTS', True),
    ('opt/unconverged.out', '! Opt', False),
    ('neb/neb_converged.out', '! NEB-CI', True),
    ('scan/relaxed_complete.out', '! Opt\n%geom Scan B 0 1 = 0.95, 1.05, 3 end\nend', True),
    ('scan/relaxed_partial.out', '! Opt\n%geom Scan B 0 1 = 0.95, 1.05, 3 end\nend', False),
    ('scan/relaxed_complete.out', '! Opt\n%geom Scan B 0 1 = 0.95, 1.05, 4 end\nend', False),
    ('unsupported.out', '! Opt', False),
    ('unsupported.out', '! MD', True),
    ('unsupported.out', '! Unidentified', False),
])
def test_applicability_and_complete_convergence(fixture, command, expected, tmp_path):
    stderr = tmp_path / 'stderr'
    stderr.touch()
    attempt = SimpleNamespace(termination_reason='exited', exit_code=0, orca_version='6.1.1')
    technical, checks = result_checks(attempt, ROOT / fixture, stderr, command)
    assert technical == ('failed' if fixture == 'scan/relaxed_partial.out' else 'succeeded')
    assert all(check['status'] == 'pass' for check in checks if check['required']) == expected
    if fixture == 'unsupported.out' and 'Opt' in command:
        assert next(check for check in checks if check['key'] == 'optimization')['status'] == 'not_run'


@pytest.mark.parametrize('version,command,fixture,marker,replacement,key,expected_status', [
    ('7.0.0', '! Opt AnFreq', 'opt/converged.out', None, None, 'optimization', 'pass'),
    ('9.9.9', '! Opt AnFreq', 'opt/converged.out',
     '***        THE OPTIMIZATION HAS CONVERGED     ***', 'THE OPTIMIZATION HAS CONVERGED',
     'optimization', 'not_run'),
    ('9.9.9', '! Opt AnFreq', 'opt/unconverged.out', None, None, 'optimization', 'fail'),
    ('9.9.9', '! NEB-CI', 'neb/neb_converged.out', None, None, 'neb', 'pass'),
    ('9.9.9', '! NEB-TS', 'neb/neb_converged.out', None, None, 'optimization', 'not_run'),
    ('9.9.9', '! OptTS', 'opt/converged.out', None, None, 'optimization', 'not_run'),
    ('9.9.9', '! SP', 'scf/converged.out', None, None, 'scf', 'pass'),
    ('9.9.9', '! SP', 'opt/converged.out', None, None, 'scf', 'not_run'),
    (None, '! Opt AnFreq', 'opt/converged.out', None, None, 'optimization', 'pass'),
])
def test_convergence_checks_are_independent_of_version(version, command, fixture, marker, replacement, key,
                                                       expected_status, tmp_path):
    stdout, stderr = tmp_path / 'stdout', tmp_path / 'stderr'
    banner = f'Program Version {version}  -  RELEASE   -' if version else ''
    log = (ROOT / fixture).read_text().replace('Program Version 6.1.1  -  RELEASE   -', banner)
    if marker:
        assert marker in log
        log = log.replace(marker, replacement, 1)
    stdout.write_text(log)
    stderr.touch()
    attempt = SimpleNamespace(termination_reason='exited', exit_code=0)

    technical, checks = result_checks(attempt, stdout, stderr, command)

    assert technical == 'succeeded'
    assert next(check['status'] for check in checks if check['key'] == key) == expected_status
    assert all(check['status'] == 'pass' for check in checks if check['required']) == (expected_status == 'pass')


@pytest.mark.parametrize('points,include_all_convergence_markers,expected_status', [
    (3, True, 'pass'),
    (4, True, 'fail'),
    (3, False, 'fail'),
])
def test_relaxed_scan_requires_all_gic_points(points, include_all_convergence_markers, expected_status, tmp_path):
    stdout, stderr = tmp_path / 'stdout', tmp_path / 'stderr'
    log = (ROOT / 'scan/relaxed_complete.out').read_text().replace('Program Version 6.1.1', 'Program Version 9.9.9')
    if not include_all_convergence_markers:
        log = log.replace('***        THE OPTIMIZATION HAS CONVERGED     ***', '', 1)
    stdout.write_text(re.sub(r'Bond \(\s*1,\s*0\)', 'GRedundant (  0)', log))
    stderr.touch()
    attempt = SimpleNamespace(termination_reason='exited', exit_code=0)
    command = f'! Opt\n%geom\n Scan\n G 0 = 0.95, 1.05, {points}\n end\nend'

    technical, checks = result_checks(attempt, stdout, stderr, command)

    assert technical == 'succeeded'
    assert next(check['status'] for check in checks if check['key'] == 'scan') == expected_status
    assert all(check['status'] == 'pass' for check in checks if check['required']) == (expected_status == 'pass')


def test_stderr_error_still_blocks_converged_calculation(tmp_path):
    stderr = tmp_path / 'stderr'
    stderr.write_text('SCF DID NOT CONVERGE\n')
    attempt = SimpleNamespace(termination_reason='exited', exit_code=0)

    technical, checks = result_checks(attempt, ROOT / 'scf/converged.out', stderr, '! SP')

    assert technical == 'succeeded'
    by_key = {check['key']: check for check in checks}
    assert by_key['scf']['status'] == 'pass'
    assert by_key['error_markers']['status'] == 'fail'
    assert by_key['error_markers']['evidence']['channel'] == 'stderr'
