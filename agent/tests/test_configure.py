from dataclasses import replace
from pathlib import Path
import sys
from uuid import uuid4

import pytest

from orca_agent import cli
from orca_agent.config import Config, load_config, save_config


@pytest.fixture
def agent_config(tmp_path):
    path = tmp_path / "agent.toml"
    config = Config("https://orca.test", "private-token", Path(sys.executable), 1, 128, uuid4(), tmp_path)
    save_config(path, config)
    return path, config


def test_configure_requires_a_key(agent_config, monkeypatch, capsys):
    path, original = agent_config
    monkeypatch.setattr(sys, "argv", ["orca-agent", "configure", "--config", str(path)])

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code == 2
    assert "required: KEY" in capsys.readouterr().err
    assert load_config(path) == original


def test_configure_updates_only_the_selected_key(agent_config, monkeypatch):
    path, original = agent_config
    monkeypatch.setattr(sys, "argv", ["orca-agent", "configure", "cores", "2", "--config", str(path)])
    monkeypatch.setattr("orca_agent.config.psutil.cpu_count", lambda: 4)

    cli.main()

    assert load_config(path) == replace(original, cores=2)
    assert path.stat().st_mode & 0o777 == 0o600


def test_configure_replaces_an_executable_that_has_been_removed(agent_config, tmp_path, monkeypatch):
    path, original = agent_config
    obsolete = tmp_path / "obsolete-orca"
    obsolete.touch(mode=0o700)
    save_config(path, replace(original, orca_executable=obsolete))
    obsolete.unlink()
    monkeypatch.setattr(sys, "argv", ["orca-agent", "configure", "orca_executable", "--config", str(path)])
    prompts = iter([str(original.orca_executable)])
    monkeypatch.setattr("builtins.input", lambda _: next(prompts))

    cli.main()

    assert load_config(path) == original


def test_configure_does_not_save_an_invalid_value(agent_config, monkeypatch, capsys):
    path, original = agent_config
    monkeypatch.setattr(sys, "argv", ["orca-agent", "configure", "cores", "0", "--config", str(path)])

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code == 1
    assert "Allocated cores" in capsys.readouterr().err
    assert load_config(path) == original
