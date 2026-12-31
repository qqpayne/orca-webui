"""Agent polling/control and independent durable attempt processing."""

from datetime import datetime, timezone
from hashlib import sha256
from importlib.metadata import version as package_version
import json
import logging
import os
from pathlib import Path
import re
import ssl
import sqlite3
import stat
import subprocess
import threading
import time

import httpx
import psutil

from orca_agent.config import Config, load_config
from orca_agent.orca_input import rewrite_resources
from orca_agent.runner import boot_id, control, unit_active, unit_name
from orca_agent.state import State
from orca_agent.transfers import (
    InventoryError, cleanup, fsync_directory, hash_file, inventory, materialize, result_path, upload, verify_receipt,
)

logger = logging.getLogger(__name__)


class OrcaVersionError(ValueError):
    pass


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def make_client(config: Config) -> httpx.Client:
    verify = ssl.create_default_context(cafile=str(config.ca_file)) if config.ca_file else True
    return httpx.Client(base_url=config.server_url.rstrip("/") + "/api/v1/agent", timeout=30, verify=verify,
                        headers={"Authorization": f"Bearer {config.token}", "X-Agent-Installation": str(config.installation_id)})


def send(client: httpx.Client, method: str, path: str, data=None):
    response = client.request(method, path, json=data)
    response.raise_for_status()
    return response.json()


def detect_version(config: Config) -> str:
    result = subprocess.run([str(config.orca_executable), "--version"], capture_output=True, text=True, timeout=15, check=False)
    match = re.search(r"(?:version|fake orca)\s+(\d+\.\d+(?:\.\d+)?)", result.stdout + result.stderr, re.I)
    if match is None:
        raise OrcaVersionError(
            "Could not determine ORCA version. Check that the ORCA executable and its libraries "
            "are available to the orca-agent user"
        )
    return match.group(1)


def poll_payload(config: Config, state: State, orca_version: str, *, ready: bool = True) -> dict:
    if config.installation_id != state.installation_id:
        raise ValueError("Agent installation differs from persistent journal")
    row = state.active()
    identity = state.identity()
    ram = psutil.virtual_memory()
    disk = psutil.disk_usage(config.data_root)
    return {
        "installation_id": str(config.installation_id), "agent_version": package_version("orca-agent"),
        "orca_version": orca_version, "configured_cores": config.cores, "configured_memory_mib": config.memory_mib,
        "cpu_pct": psutil.cpu_percent(), "ram_used_bytes": ram.used, "ram_total_bytes": ram.total,
        "disk_free_bytes": disk.free, "disk_total_bytes": disk.total, "observed_at": now(), "boot_id": boot_id(),
        "local_attempt_id": row["attempt_id"] if row else None, "local_state": row["state"] if row else None,
        "ready_for_assignment": ready and row is None, "last_receipt_id": identity["last_receipt_id"],
        "health_code": state.health(),
    }


def reload_config(config_path: Path, initial: Config) -> Config:
    current = load_config(config_path)
    if (current.installation_id, current.data_root, current.server_url) != (
        initial.installation_id, initial.data_root, initial.server_url
    ):
        raise ValueError("Agent identity or storage changed; inspect journal before restarting")
    return current

def persist_file(path: Path, data: bytes):
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)
    fsync_directory(path.parent)


def flush_events(client, state: State, attempt_id: str):
    for row in state.pending_events(attempt_id):
        body = json.loads(row["payload"])
        result = send(client, "POST", f"/attempts/{attempt_id}/events", body)
        state.acknowledge(attempt_id, result["last_acked_seq"], now())


def report_problem(client, state: State, attempt_id: str, code: str, message: str):
    previous = state.latest_event(attempt_id, {"agent_problem", "inventory_complete"})
    payload = {"code": code, "message": message}
    if previous is None or previous["kind"] != "agent_problem" or previous["payload"] != payload:
        state.add_event(attempt_id, "agent_problem", now(), payload)
    flush_events(client, state, attempt_id)


def prepare(state: State, client, config: Config, row):
    attempt_id = row["attempt_id"]
    root = Path(row["local_work_root"])
    assignment = json.loads(row["assignment"])
    metadata = root / "metadata"
    metadata.mkdir(parents=True, exist_ok=True, mode=0o700)
    (root / "work").mkdir(exist_ok=True)
    for channel in ("stdout", "stderr"):
        log = metadata / f"{channel}.log"
        if not log.exists():
            persist_file(log, b"")
    send(client, "POST", f"/attempts/{attempt_id}/accept", {"manifest_id": row["prepared_manifest_id"], "digest": row["digest"]})
    if row["execution_descriptor"] is None:
        manifest = send(client, "GET", f"/attempts/{attempt_id}/input-manifest")
        materialize(client, assignment, manifest, root)
        original = root / "work" / manifest["main_input_path"]
        executed = rewrite_resources(original.read_text(encoding="utf-8"), config.cores, config.memory_mib).encode("utf-8")
        persist_file(metadata / "executed.inp", executed)
        descriptor = {
            "prepared_manifest_id": row["prepared_manifest_id"], "manifest_digest": row["digest"],
            "main_input_path": manifest["main_input_path"], "orca_executable": str(config.orca_executable.resolve()),
            "mpi_root": str(config.mpi_root.resolve()) if config.mpi_root is not None else None,
            "orca_version": detect_version(config), "nprocs": config.cores, "memory_budget_mib": config.memory_mib,
            "maxcore_mib": (3 * config.memory_mib) // (4 * config.cores),
            "executed_input_sha256": sha256(executed).hexdigest(),
            "unit_name": unit_name(attempt_id),
        }
        state.set_once(attempt_id, "execution_descriptor", descriptor)
    else:
        descriptor = json.loads(row["execution_descriptor"])
    executed = (metadata / "executed.inp").read_bytes()
    if sha256(executed).hexdigest() != descriptor["executed_input_sha256"]:
        raise InventoryError("Protected executed input differs from descriptor")
    persist_file(root / "work" / descriptor["main_input_path"], executed)
    state.set_fields(attempt_id, state="preparing")
    fields = {key: descriptor[key] for key in ("manifest_digest", "executed_input_sha256", "orca_version", "nprocs", "memory_budget_mib", "maxcore_mib")}
    permission = send(client, "POST", f"/attempts/{attempt_id}/authorize-launch", fields)
    if permission["authorization_id"]:
        state.set_once(attempt_id, "authorization_id", permission["authorization_id"])
    if not permission["authorized"]:
        if permission.get("stop"):
            state.set_fields(attempt_id, stop_command_id=permission["stop"]["command_id"])
            terminal(state, state.attempt(attempt_id), {"reason": "user_stop", "no_active_process": True,
                      "applied_stop_command_id": permission["stop"]["command_id"]})
            return
        raise InventoryError("Launch permission denied")
    row = state.attempt(attempt_id)
    if row["stop_command_id"]:
        terminal(state, row, {"reason": "user_stop", "applied_stop_command_id": row["stop_command_id"]})
        return
    state.set_fields(attempt_id, launch_intent_at=now(), boot_id=boot_id(), unit_name=unit_name(attempt_id), state="launch_intent")
    control("start", attempt_id)


def terminal(state: State, row, payload: dict):
    attempt_id = row["attempt_id"]
    root = Path(row["local_work_root"])
    metadata = root / "metadata"
    (root / "work").mkdir(parents=True, exist_ok=True)
    metadata.mkdir(exist_ok=True, mode=0o700)
    for channel in ("stdout", "stderr"):
        if not (metadata / f"{channel}.log").exists():
            persist_file(metadata / f"{channel}.log", b"")
    body = {**payload, "no_active_process": True}
    if body["reason"] == "user_stop":
        record_stop_applied(state, row)
    elif body["reason"] == "external_interruption" and state.latest_event(attempt_id, {"stop_applied"}):
        body.update(reason="user_stop", applied_stop_command_id=row["stop_command_id"])
    state.add_event(attempt_id, "terminal", body.get("process_finished_at", now()), body, state="uploading")


def record_stop_applied(state: State, row):
    attempt_id = row["attempt_id"]
    if state.latest_event(attempt_id, {"stop_applied"}) is None:
        state.add_event(attempt_id, "stop_applied", now(), {
            "command_id": row["stop_command_id"], "no_active_process": True,
        })


def read_marker(path: Path) -> dict | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "r") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 65536:
            raise InventoryError("Invalid protected marker file")
        value = json.load(stream)
    if not isinstance(value, dict):
        raise InventoryError("Invalid protected marker payload")
    return value


def check_marker(row, marker):
    if any(marker.get(key) != row[field] for key, field in (
        ("attempt_id", "attempt_id"), ("authorization_id", "authorization_id"),
        ("boot_id", "boot_id"), ("unit_name", "unit_name"),
    )):
        raise InventoryError("Marker differs from persisted launch identity")


def supervise(state: State, client, row):
    attempt_id = row["attempt_id"]
    root = Path(row["local_work_root"])
    metadata = root / "metadata"
    active = unit_active(attempt_id)
    launch = read_marker(metadata / "launch.json")
    started = read_marker(metadata / "started.json")
    for marker in (launch, started):
        if marker is not None:
            check_marker(row, marker)
    if active and row["boot_id"] != boot_id():
        raise InventoryError("Active unit belongs to a different boot")
    if active and row["stop_command_id"]:
        control("stop", attempt_id)
        active = unit_active(attempt_id)
    if row["state"] == "launch_intent" and started is not None:
        state.add_event(attempt_id, "started", started["started_at"],
                        {key: started[key] for key in ("authorization_id", "boot_id", "unit_name", "started_at")}, state="running")
    proof = read_marker(metadata / "stop-applied.json")
    if not active and proof is not None:
        if proof != {"attempt_id": attempt_id, "command_id": row["stop_command_id"], "no_active_process": True}:
            raise InventoryError("Stop proof differs from requested command")
        record_stop_applied(state, row)
    flush_events(client, state, attempt_id)
    for channel in ("stdout", "stderr"):
        path = metadata / f"{channel}.log"
        if path.exists():
            status = send(client, "GET", f"/attempts/{attempt_id}/logs/{channel}/status")
            upload(client, path, f"/attempts/{attempt_id}/logs/{channel}", status["committed_offset"], path.stat().st_size,
                   lambda offset: state.log_cursor(attempt_id, channel, offset))
    if not active:
        # Recheck after log transfer. No automatic restart of a launch-intent UUID.
        if unit_active(attempt_id):
            return
        marker = read_marker(metadata / "terminal.json")
        if marker is not None:
            if "attempt_id" in marker:
                check_marker(row, marker)
            elif launch is None and marker.get("reason") != "launch_error":
                raise InventoryError("Legacy terminal marker lacks verified launch identity")
            payload = marker
        else:
            payload = {"reason": "external_interruption", "process_finished_at": now(),
                       "diagnostics": [{"code": "missing_terminal_marker", "message": "No active attempt unit"}]}
        terminal(state, state.attempt(attempt_id), payload)


def deliver(state: State, client, row):
    attempt_id = row["attempt_id"]
    assignment = json.loads(row["assignment"])
    root = Path(row["local_work_root"])
    flush_events(client, state, attempt_id)
    try:
        scanned = inventory(attempt_id, root, assignment["main_input_path"])
        if row["result_manifest"] and scanned != json.loads(row["result_manifest"]):
            raise InventoryError("Terminal inventory changed")
    except (InventoryError, OSError, ValueError):
        report_problem(client, state, attempt_id, "inventory_incomplete", "Complete stable result inventory cannot be established")
        return
    state.set_once(attempt_id, "result_manifest", scanned)
    last_inventory = state.latest_event(attempt_id, {"inventory_complete", "agent_problem"})
    payload = {"manifest_digest": scanned["manifest_digest"]}
    if last_inventory is None or last_inventory["kind"] != "inventory_complete" or last_inventory["payload"] != payload:
        state.add_event(attempt_id, "inventory_complete", now(), payload)
    flush_events(client, state, attempt_id)
    api_path = f"/attempts/{attempt_id}"
    response = send(client, "POST", api_path + "/result-manifest", scanned)
    transfers = {str(transfer["client_transfer_id"]): transfer for transfer in response["transfers"]}
    try:
        for entry in scanned["entries"]:
            path = result_path(root, entry)
            if hash_file(path) != (entry["size_bytes"], entry["sha256"]):
                raise InventoryError("File changed since terminal inventory")
            identity = transfers[entry["client_transfer_id"]]
            kind = entry["kind"]
            if kind in ("stdout", "stderr"):
                url = api_path + f"/logs/{kind}"
                status = send(client, "GET", url + "/status")
                upload(client, path, url, status["committed_offset"], entry["size_bytes"],
                       lambda offset: state.log_cursor(attempt_id, kind, offset))
                send(client, "POST", url + "/seal", {key: entry[key] for key in ("size_bytes", "sha256")})
            else:
                url = api_path + f"/transfers/{identity['transfer_id']}"
                status = send(client, "GET", url)
                upload(client, path, url, status["committed_offset"], entry["size_bytes"],
                       lambda offset: state.transfer_cursor(attempt_id, entry, identity["transfer_id"], offset))
                send(client, "POST", url + "/complete")
        if inventory(attempt_id, root, assignment["main_input_path"]) != scanned:
            raise InventoryError("Terminal result inventory changed during upload")
    except (InventoryError, OSError, ValueError):
        report_problem(client, state, attempt_id, "inventory_incomplete", "Result files changed or could not be read")
        return
    event = state.latest_event(attempt_id, {"terminal"})
    receipt = send(client, "POST", api_path + "/finalize", {
        "manifest_id": response["manifest_id"], "manifest_digest": scanned["manifest_digest"], "terminal_event_seq": event["seq"],
    })
    verify_receipt(attempt_id, scanned, receipt)
    state.store_receipt(attempt_id, receipt)


def processing(config_path: Path, config: Config, stop: threading.Event):
    # Independent connection and HTTP client. All process state is durable in SQLite.
    with State(config.data_root / "state.sqlite3", config.installation_id) as state:
        delay = 2
        while not stop.is_set():
            try:
                current = reload_config(config_path, config)
                row = state.active()
                if row is None:
                    stop.wait(1)
                    continue
                with make_client(current) as client:
                    if row["state"] in ("reserved", "preparing"):
                        if row["stop_command_id"]:
                            terminal(state, row, {"reason": "user_stop", "applied_stop_command_id": row["stop_command_id"]})
                        else:
                            try:
                                prepare(state, client, current, row)
                            except (ValueError, InventoryError) as exc:
                                latest = state.attempt(row["attempt_id"])
                                if latest["launch_intent_at"] is None:
                                    terminal(state, latest, {"reason": "launch_error", "diagnostics": [{"code": "prepare_failed", "message": str(exc)}]})
                                else:
                                    raise
                    elif row["state"] in ("launch_intent", "running"):
                        try:
                            supervise(state, client, row)
                        except (InventoryError, ValueError, RuntimeError, OSError):
                            report_problem(client, state, row["attempt_id"], "process_state_unknown", "Cannot verify protected marker or process state")
                            raise
                    elif row["state"] == "uploading":
                        # Finalize replay after a lost response is safe; retrieve existing receipt first.
                        response = client.get(f"/attempts/{row['attempt_id']}/receipt")
                        if response.status_code == 200 and row["result_manifest"]:
                            receipt = response.json()
                            verify_receipt(row["attempt_id"], json.loads(row["result_manifest"]), receipt)
                            state.store_receipt(row["attempt_id"], receipt)
                        elif response.status_code == 409:
                            deliver(state, client, row)
                        else:
                            response.raise_for_status()
                    elif row["state"] == "cleanup":
                        assignment = json.loads(row["assignment"])
                        cleanup(row["attempt_id"], Path(row["local_work_root"]), assignment["main_input_path"],
                                json.loads(row["result_manifest"]), json.loads(row["receipt_payload"]))
                        state.close_attempt(row["attempt_id"])
                    if state.health() is not None:
                        state.set_health(None)
                delay = 2
            except (httpx.HTTPError, RuntimeError, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
                logger.warning("Attempt processing deferred (%s)", type(exc).__name__)
                if isinstance(exc, (OSError, sqlite3.Error)):
                    code = "local_io_error"
                elif isinstance(exc, httpx.HTTPError):
                    code = "server_exchange_deferred"
                else:
                    code = "attempt_processing_deferred"
                try:
                    state.set_health(code)
                except (OSError, sqlite3.Error):
                    logger.warning("Cannot persist local diagnostic")
                delay = min(30, delay * 2)
            stop.wait(delay)


def run(config_path: Path):
    config = load_config(config_path)
    if config.data_root != Path("/var/lib/orca-agent"):
        raise ValueError("Installed systemd units require /var/lib/orca-agent")
    # Initialize the schema and WAL before opening worker connections.
    with State(config.data_root / "state.sqlite3", config.installation_id):
        pass
    stop = threading.Event()
    thread = threading.Thread(target=processing, args=(config_path, config, stop), daemon=True)
    thread.start()
    try:
        with State(config.data_root / "state.sqlite3", config.installation_id) as state:
            current = config
            executable = None
            orca_version = None
            delay = config.poll_seconds
            while True:
                try:
                    current = reload_config(config_path, config)
                    if executable != current.orca_executable:
                        orca_version = detect_version(current)
                        executable = current.orca_executable
                    body = poll_payload(current, state, orca_version)
                    with make_client(current) as client:
                        result = send(client, "POST", "/poll", body)
                    state.register(result["computer_id"])
                    if result.get("assignment"):
                        assignment = result["assignment"]
                        state.accept_assignment(assignment, config.data_root / "attempts" / assignment["attempt_id"])
                    if result.get("stop"):
                        command = result["stop"]
                        local = state.attempt(command["attempt_id"])
                        if local is not None:
                            state.set_fields(local["attempt_id"], stop_command_id=command["command_id"])
                    delay = current.poll_seconds
                except (httpx.HTTPError, RuntimeError, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
                    logger.warning("Agent poll deferred (%s)", type(exc).__name__)
                    delay = min(60, max(current.poll_seconds, delay * 2))
                time.sleep(delay)
    finally:
        stop.set()
        thread.join(timeout=35)
