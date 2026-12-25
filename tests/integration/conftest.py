import os
from pathlib import Path
from uuid import uuid4

import pytest


@pytest.fixture
def compose_environment(tmp_path):
    """Keep the live tree, snapshots and Compose volumes private to each test."""
    files = tmp_path / "files"
    files.mkdir()
    backups = tmp_path / "backups"
    backups.mkdir()
    return {
        **os.environ,
        "COMPOSE_PROJECT_NAME": f"orca-test-{uuid4().hex}",
        "ORCA_FILES_DIR": str(files),
        "ORCA_BACKUP_DIR": str(backups),
    }


@pytest.fixture
def test_executable():
    return Path(__file__).resolve().parents[1] / "fixtures/orca/fake_orca.py"


@pytest.fixture
def two_agents(tmp_path, test_executable):
    agents = []
    for index in range(2):
        root = tmp_path / f"agent-{index + 1}"
        root.mkdir()
        agents.append({
            "installation_id": uuid4(),
            "root": root,
            "state_path": root / "state.sqlite3",
            "work_root": root / "work",
            "orca_executable": test_executable,
        })
        agents[-1]["work_root"].mkdir()
    return agents


def systemd_targets():
    machines = os.environ.get("ORCA_TEST_ORBSTACK_AGENTS", "").split()
    if machines:
        return [["orb", "-m", machine, "-u", "root"] for machine in machines]
    return [["docker", "exec", name] for name in os.environ.get("ORCA_TEST_SYSTEMD_CONTAINERS", "").split()]
