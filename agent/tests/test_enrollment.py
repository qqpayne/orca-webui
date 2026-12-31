from hashlib import sha256
import json
from pathlib import Path
import sys
from uuid import uuid4

import httpx
import pytest

from orca_agent import cli, enrollment, protocol
from orca_agent.config import Config, load_config


@pytest.mark.parametrize(
    ("url", "cores", "memory", "message"),
    [
        ("http://orca.test", "1", "16", "Expected an HTTPS server origin"),
        ("orca.test:bad-port", "1", "16", "Expected an HTTPS server origin"),
        ("https://orca.test", "all", "16", "Allocated cores must be a whole number"),
        ("https://orca.test", "1", "16 GiB", "Allocated memory must be a whole number in MiB"),
        ("https://orca.test", "1", "16", "Could not determine ORCA version"),
    ],
)
def test_enrollment_cli_reports_preflight_failure(tmp_path, monkeypatch, capsys, url, cores, memory, message):
    config_path = tmp_path / "agent.toml"
    executable = tmp_path / "orca"
    executable.write_text("#!/bin/sh\nexit 2\n")
    executable.chmod(0o700)
    answers = iter([url, str(executable), "", cores, memory])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(sys, "argv", ["orca-agent", "enroll", "--config", str(config_path)])

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code == 1
    assert message in capsys.readouterr().err
    assert not config_path.exists()


@pytest.mark.parametrize("address", ["orca.test", "https://orca.test/"])
def test_retry_after_lost_enrollment_response(tmp_path, monkeypatch, address):
    config_path = tmp_path / "agent.toml"
    installation = uuid4()
    computer_id = str(uuid4())
    candidate = Config(
        "https://orca.test", "paired-token", Path(sys.executable), 1, 16, installation, tmp_path,
    )
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path.endswith("/enrollment"):
            assert json.loads(request.content)["token_hash"] == sha256(candidate.token.encode()).hexdigest()
            if len(requests) == 1:
                raise httpx.ReadError("Response lost", request=request)
            return httpx.Response(401)
        assert request.headers["Authorization"] == "Bearer paired-token"
        assert json.loads(request.content)["ready_for_assignment"] is False
        return httpx.Response(200, json={"computer_id": computer_id})

    monkeypatch.setattr(
        "builtins.input",
        lambda prompt="": "pair-code" if "One-time code" in prompt else address,
    )

    def prompt_config(url, token, *, ca_file):
        assert url == candidate.server_url
        return candidate

    monkeypatch.setattr(enrollment, "prompt_config", prompt_config)
    monkeypatch.setattr(enrollment, "detect_version", lambda _: "6.1.1")
    monkeypatch.setattr(protocol, "boot_id", lambda: str(uuid4()))
    monkeypatch.setattr(enrollment, "make_client", lambda config: httpx.Client(
        base_url=config.server_url + "/api/v1/agent",
        headers={"Authorization": f"Bearer {config.token}"},
        transport=httpx.MockTransport(handle),
    ))

    with pytest.raises(httpx.ReadError):
        enrollment.enroll(config_path)
    assert not config_path.exists()
    pending = config_path.with_suffix(".pending.toml")
    assert load_config(pending).installation_id == installation
    enrollment.enroll(config_path)
    assert not pending.exists()
    assert load_config(config_path) == candidate
    assert config_path.stat().st_mode & 0o777 == 0o600
