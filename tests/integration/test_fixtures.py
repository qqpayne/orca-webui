import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize("mode,returncode", [
    ("success", 0),
    ("unconverged", 0),
    ("failure", 1),
    ("interrupt", -15),
])
def test_fake_orca(two_agents, mode, returncode):
    agent = two_agents[0]
    input_path = agent["work_root"] / "sample.inp"
    input_path.write_text("! SP\n")
    size = 9 * 1024 * 1024 + 3
    result = subprocess.run(
        [sys.executable, str(agent["orca_executable"]), str(input_path)],
        env={**os.environ, "ORCA_FAKE_MODE": mode, "ORCA_FAKE_BINARY_BYTES": str(size)},
        capture_output=True,
        check=False,
    )
    assert result.returncode == returncode
    assert b"Iteration    Energy (Eh)" in result.stdout
    assert (b"ORCA TERMINATED NORMALLY" in result.stdout) == (mode == "success")
    if mode == "unconverged":
        assert b"SCF NOT CONVERGED AFTER" in result.stdout
        assert b"ORCA finished by error termination in LEANSCF" in result.stdout
    assert b"diagnostic on stderr" in result.stderr
    assert input_path.with_suffix(".gbw").stat().st_size == size
    assert input_path.with_suffix(".xyz").is_file()
    assert not list(two_agents[1]["work_root"].iterdir())
