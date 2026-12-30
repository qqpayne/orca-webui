"""Pair a fresh agent while keeping its credential across interrupted setup."""

from dataclasses import replace
import fcntl
from hashlib import sha256
import os
from pathlib import Path
import secrets

import httpx

from orca_agent.config import load_config, prompt_config, save_config
from orca_agent.protocol import detect_version, make_client, poll_payload, send
from orca_agent.state import State


class EnrollmentError(ValueError):
    pass


def enroll(path: Path, ca_file: Path | None = None):
    with path.with_suffix(".enrollment.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists():
            raise EnrollmentError("This agent already has a configuration")
        pending = path.with_suffix(".pending.toml")
        resuming = pending.exists()
        if resuming:
            config = load_config(pending)
            if ca_file and config.ca_file != ca_file:
                config = replace(config, ca_file=ca_file)
                save_config(pending, config)
            print(f"Resuming enrollment at {config.server_url}")
        else:
            url = input("Server HTTPS URL: ").strip().rstrip("/")
            config = prompt_config(url, secrets.token_urlsafe(32), ca_file=ca_file)
            if (config.data_root / "state.sqlite3").exists():
                raise EnrollmentError("Existing agent journal found. Restore its configuration before continuing")
            save_config(pending, config)
        version = detect_version(config)
        code = "".join(input("One-time code from Computers: ").split()).upper()
        payload = {
            "code": code,
            "installation_id": str(config.installation_id),
            "token_hash": sha256(config.token.encode()).hexdigest(),
        }
        with make_client(config) as client:
            response = client.post("/enrollment", json=payload)
            if response.status_code == 401:
                invalid_code = "Code is invalid, expired or already used. Generate a new code and retry"
                if not resuming:
                    raise EnrollmentError(invalid_code)
                # The server may have committed the enrollment before the response was lost.
                try:
                    with State(config.data_root / "state.sqlite3", config.installation_id) as state:
                        result = send(client, "POST", "/poll", poll_payload(config, state, version, ready=False))
                        state.register(result["computer_id"])
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 401:
                        raise EnrollmentError(invalid_code) from None
                    raise
            else:
                response.raise_for_status()
        os.link(pending, path)
        pending.unlink()
        directory = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
