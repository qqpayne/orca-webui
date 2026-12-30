#!/usr/bin/env python3
"""Deterministic test executable, controlled by ORCA_FAKE_* environment variables."""

import os
import json
import re
from pathlib import Path
import signal
import sys
import time


def main() -> int:
    if len(sys.argv) == 2 and sys.argv[1] in {"--version", "-v"}:
        print("Fake ORCA 6.1.1")
        return 0
    if len(sys.argv) != 2:
        return 2
    input_path = Path(sys.argv[1])
    if not input_path.is_file():
        return 2

    directives = {}
    for line in input_path.read_text().splitlines():
        if line.startswith("# ORCA_FAKE_") and "=" in line:
            name, value = line[2:].split("=", 1)
            directives[name] = value
    mode = os.environ.get("ORCA_FAKE_MODE", directives.get("ORCA_FAKE_MODE", "success"))
    delay = float(os.environ.get("ORCA_FAKE_DELAY", directives.get("ORCA_FAKE_DELAY", "0")))
    if mode not in {"success", "unconverged", "failure", "interrupt", "isolation"}:
        raise ValueError("unknown test mode")
    if mode == "isolation":
        probes = {}
        for path in ("/var/lib/orca-agent/state.sqlite3", "/var/lib/orca-agent/attempts", "/etc/orca-agent/agent.toml", "/root", "/home", "/opt/orca-agent"):
            try:
                metadata = Path(path)
                if metadata.is_dir():
                    list(metadata.iterdir())
                else:
                    with metadata.open("rb") as stream:
                        stream.read(1)
                probes[path] = False
            except OSError:
                probes[path] = True
        try:
            Path("/var/lib/orca-agent/attempts/tamper").write_text("tamper")
            probes["protected_write"] = False
        except OSError:
            probes["protected_write"] = True
        cgroup = Path("/proc/self/cgroup").read_text()
        match = re.search(r"orca-attempt@([0-9a-f-]{36})\.service", cgroup)
        if match:
            metadata = Path("/var/lib/orca-agent/attempts") / match.group(1) / "metadata"
            for name in ("launch.json", "started.json", "terminal.json", "executed.inp", "stop-applied.json"):
                try:
                    with (metadata / name).open("r+b"):
                        pass
                    probes[f"protected_{name}"] = False
                except OSError:
                    probes[f"protected_{name}"] = True
            try:
                (metadata / "tamper").write_text("tamper")
                probes["metadata_write"] = False
            except OSError:
                probes["metadata_write"] = True
        else:
            probes["launch_marker_write"] = False
        input_path.with_suffix(".isolation.json").write_text(json.dumps(probes))
        if not all(probes.values()):
            return 3
    fixture = directives.get("ORCA_FAKE_FIXTURE", "scf/unconverged.out" if mode == "unconverged" else "scf/converged.out")
    exit_codes = {
        "scf/converged.out": 0,
        "scf/unconverged.out": 0,
        "neb/neb_ts_converged.out": 0,
        "neb/neb_ts_unconverged.out": 0,
        "freq/imaginary.out": 0,
        "irc/complete.out": 0,
        "irc/error.out": 2,
    }
    if fixture not in exit_codes:
        raise ValueError("Unknown ORCA fixture")
    lines = (Path(__file__).parent / fixture).read_text().splitlines()
    print("fake ORCA diagnostic on stderr", file=sys.stderr, flush=True)
    input_path.with_suffix(".xyz").write_text("1\nsynthetic geometry\nH 0 0 0\n")
    size = int(os.environ.get("ORCA_FAKE_BINARY_BYTES", directives.get("ORCA_FAKE_BINARY_BYTES", "128")))
    block = bytes(range(256)) * 4096
    with input_path.with_suffix(".gbw").open("wb") as file:
        while size > 0:
            chunk = block[:min(size, len(block))]
            file.write(chunk)
            size -= len(chunk)
    for line in lines:
        if mode in {"failure", "interrupt"} and "ORCA TERMINATED NORMALLY" in line:
            break
        print(line, flush=True)
        time.sleep(delay)
    if mode == "failure":
        print("controlled failure", file=sys.stderr, flush=True)
        return 1
    if mode == "interrupt":
        os.kill(os.getpid(), signal.SIGTERM)
    return exit_codes[fixture]


if __name__ == "__main__":
    sys.exit(main())
