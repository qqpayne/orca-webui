import argparse
from getpass import getpass
from importlib.metadata import version
import json
import logging
from pathlib import Path
import subprocess
import sys
from uuid import UUID

import httpx

from orca_agent.config import EDITABLE_KEYS, ConfigError, load_config, update_config
from orca_agent.enrollment import EnrollmentError, enroll
from orca_agent.protocol import OrcaVersionError, detect_version, make_client, poll_payload, run, send
from orca_agent.runner import boot_id, systemctl, unit_active
from orca_agent.state import State

DEFAULT_CONFIG = Path("/etc/orca-agent/agent.toml")



def inspect_local(state: State) -> dict:
    row = state.active()
    units = systemctl("list-units", "orca-attempt@*.service", "--all", "--no-legend", "--plain").stdout.splitlines()
    active_units = []
    for line in units:
        name = line.split()[0]
        attempt = str(UUID(name.removeprefix("orca-attempt@").removesuffix(".service")))
        if unit_active(attempt):
            active_units.append(name)
    if row is not None and unit_active(row["attempt_id"]):
        if row["unit_name"] not in active_units:
            active_units.append(row["unit_name"])
    result = {"installation_id": str(state.installation_id), "computer_id": state.identity()["computer_id"],
              "last_receipt_id": state.identity()["last_receipt_id"], "boot_id": boot_id(),
              "active_attempt_id": row["attempt_id"] if row else None, "active_unit": bool(active_units),
              "active_units": active_units, "state": row["state"] if row else None,
              "authorization_id": row["authorization_id"] if row else None}
    if row is not None:
        result["manifest_digest"] = row["digest"]
        metadata = Path(row["local_work_root"]) / "metadata"
        result["markers"] = {name: json.loads((metadata / name).read_text()) for name in
                             ("launch.json", "started.json", "terminal.json", "stop-applied.json") if (metadata / name).is_file()}
    return result


def reconcile(config, args):
    with State(config.data_root / "state.sqlite3", config.installation_id) as state:
        report = inspect_local(state)
        if args.inspect:
            print(json.dumps(report, indent=2))
            return
        if not args.confirm or not args.reason or report["active_attempt_id"] or report["active_unit"]:
            raise ValueError("Receipt reconciliation requires an idle agent, reason and explicit confirmation")
        receipt_id = None if args.receipt.lower() == "none" else str(UUID(args.receipt))
        if receipt_id:
            row = state.db.execute("SELECT attempt_id, receipt_digest FROM local_attempt WHERE receipt_id=? AND state='closed'", (receipt_id,)).fetchone()
            if row is None:
                raise ValueError("Receipt cursor must identify a locally closed attempt")
            with make_client(config) as client:
                response = client.get(f"/attempts/{row['attempt_id']}/receipt")
                if response.status_code == 410:
                    body = response.json()["details"]
                else:
                    response.raise_for_status()
                    body = response.json()
                if body.get("receipt_id") != receipt_id or body.get("receipt_digest") != row["receipt_digest"]:
                    raise ValueError("Server receipt does not match local journal")
        state.reconcile_cursor(receipt_id, args.reason)
        print("Receipt cursor reconciled; verified local journal copy retained")

def main() -> None:
    parser = argparse.ArgumentParser(description="ORCA calculation agent")
    parser.add_argument("--version", action="version", version=version("orca-agent"))
    commands = parser.add_subparsers(dest="command", required=True)
    configure_command = commands.add_parser(
        "configure", description="Update one setting on a configured agent",
        epilog="For initial setup and enrollment, run sudo ./setup agent.",
    )
    configure_command.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    configure_command.add_argument("key", metavar="KEY", choices=EDITABLE_KEYS,
                                   help="Key to update: " + ", ".join(EDITABLE_KEYS))
    configure_command.add_argument("value", metavar="VALUE", nargs="?",
                                   help="New value (prompted if omitted). Enter token at the prompt.")
    enroll_command = commands.add_parser("enroll")
    enroll_command.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    enroll_command.add_argument("--ca-file", type=Path)
    for name in ("check", "run", "status"):
        commands.add_parser(name).add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    command = commands.add_parser("reconcile")
    command.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    operation = command.add_mutually_exclusive_group(required=True)
    operation.add_argument("--inspect", action="store_true")
    operation.add_argument("--receipt")
    command.add_argument("--confirm", action="store_true")
    command.add_argument("--reason")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        if args.command == "configure":
            if args.key == "token" and args.value is not None:
                configure_command.error("omit VALUE to enter the token at the prompt")
            value = args.value
            if value is None:
                value = getpass("Computer token: ") if args.key == "token" else input(f"New {args.key}: ")
            update_config(args.config, args.key, value)
            print(f"Updated {args.key}")
            return
        if args.command == "enroll":
            enroll(args.config, args.ca_file)
            return
        config = load_config(args.config)
        if args.command == "run":
            run(args.config)
        elif args.command == "reconcile":
            reconcile(config, args)
        elif args.command == "status":
            with State(config.data_root / "state.sqlite3", config.installation_id) as state:
                identity = dict(state.identity())
                row = state.active()
                print(json.dumps({**identity, "active_attempt_id": row["attempt_id"] if row else None,
                                  "active_state": row["state"] if row else None}))
        elif args.command == "check":
            orca_version = detect_version(config)
            systemctl("cat", "orca-attempt@.service")
            with State(config.data_root / "state.sqlite3", config.installation_id) as state, make_client(config) as client:
                result = send(client, "POST", "/poll", poll_payload(config, state, orca_version, ready=False))
                state.register(result["computer_id"])
                print(f"Registered computer {result['computer_id']}; ORCA {orca_version}")
    except EnrollmentError as exc:
        print(f"Agent enrollment failed: {exc}", file=sys.stderr)
        sys.exit(1)
    except (ConfigError, OrcaVersionError) as exc:
        print(f"Agent {args.command} failed: {exc}", file=sys.stderr)
        sys.exit(1)
    except (ValueError, RuntimeError, OSError, EOFError, httpx.HTTPError, subprocess.SubprocessError) as exc:
        print(f"Agent command failed ({type(exc).__name__})", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
