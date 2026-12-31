"""Local agent configuration. The on-disk token is readable by its owner only."""

from dataclasses import dataclass, field
import fcntl
import json
import os
from pathlib import Path
import tempfile
import tomllib
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import psutil


EDITABLE_KEYS = (
    "orca_executable", "cores", "memory_mib", "mpi_root", "poll_seconds", "ca_file", "server_url", "token",
)


class ConfigError(ValueError):
    """An operator-facing configuration error that omits raw input."""


@dataclass(frozen=True)
class Config:
    server_url: str
    token: str = field(repr=False)
    orca_executable: Path
    cores: int
    memory_mib: int
    installation_id: UUID
    data_root: Path
    poll_seconds: int = 5
    ca_file: Path | None = None
    mpi_root: Path | None = None

    def validate(self):
        try:
            url = urlsplit(self.server_url)
            _ = url.port  # Reject malformed explicit ports.
        except ValueError:
            raise ConfigError("Expected an HTTPS server origin") from None
        if (
            url.scheme != "https" or not url.hostname or url.username is not None
            or url.path not in ("", "/") or url.query or url.fragment
            or any(character.isspace() for character in self.server_url)
        ):
            raise ConfigError("Expected an HTTPS server origin")
        if not self.token:
            raise ConfigError("Missing computer token")
        if not self.orca_executable.is_absolute() or not self.orca_executable.is_file() or not os.access(self.orca_executable, os.X_OK):
            raise ConfigError("ORCA executable must be an absolute executable file")
        if self.cores <= 0 or self.cores > (psutil.cpu_count() or 1):
            raise ConfigError("Allocated cores must be between 1 and the local CPU count")
        total_mib = psutil.virtual_memory().total // (1024 * 1024)
        if self.memory_mib <= 0 or self.memory_mib >= total_mib or (3 * self.memory_mib) // (4 * self.cores) <= 0:
            raise ConfigError("Memory allocation must be positive, allow at least 1 MiB per core, and leave an OS reserve")
        if not self.data_root.is_absolute() or self.poll_seconds < 2 or self.poll_seconds > 60:
            raise ConfigError("Invalid agent storage or poll interval")
        if self.ca_file is not None and not self.ca_file.is_file():
            raise ConfigError("Configured CA file is unavailable")
        if self.mpi_root is not None:
            mpirun = self.mpi_root / "bin" / "mpirun"
            if not self.mpi_root.is_absolute() or not mpirun.is_file() or not os.access(mpirun, os.X_OK):
                raise ConfigError("MPI root must contain an executable bin/mpirun")


def _read_config(path: Path) -> dict:
    if path.stat().st_mode & 0o077:
        raise ConfigError("Agent configuration permissions must be 0600")
    with path.open("rb") as file:
        try:
            return tomllib.load(file)
        except (tomllib.TOMLDecodeError, UnicodeError):
            raise ConfigError("Agent configuration is not valid UTF-8 TOML") from None


def _parse_config(data: dict) -> Config:
    try:
        return Config(
            server_url=data["server_url"].rstrip("/"), token=data["token"],
            orca_executable=Path(data["orca_executable"]), cores=int(data["cores"]),
            memory_mib=int(data["memory_mib"]), installation_id=UUID(data["installation_id"]),
            data_root=Path(data.get("data_root", "/var/lib/orca-agent")),
            poll_seconds=int(data.get("poll_seconds", 5)), ca_file=Path(data["ca_file"]) if data.get("ca_file") else None,
            mpi_root=Path(data["mpi_root"]) if data.get("mpi_root") else None,
        )
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        raise ConfigError("Invalid agent configuration fields") from None


def load_config(path: Path) -> Config:
    config = _parse_config(_read_config(path))
    config.validate()
    return config


def save_config(path: Path, config: Config):
    config.validate()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    values = {
        "server_url": config.server_url, "token": config.token, "orca_executable": str(config.orca_executable),
        "cores": config.cores, "memory_mib": config.memory_mib, "installation_id": str(config.installation_id),
        "data_root": str(config.data_root), "poll_seconds": config.poll_seconds,
    }
    if config.ca_file:
        values["ca_file"] = str(config.ca_file)
    if config.mpi_root:
        values["mpi_root"] = str(config.mpi_root)
    content = "\n".join(f"{key} = {json.dumps(value, ensure_ascii=False)}" for key, value in values.items()) + "\n"
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".agent-")
    try:
        with os.fdopen(fd, "w") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def prompt_server_url() -> str:
    address = input("Server domain or HTTPS URL: ").strip()
    if address and "://" not in address:
        address = f"https://{address}"
    return address.rstrip("/")


def prompt_config(url: str, token: str, *, ca_file: Path | None = None) -> Config:
    executable = Path(input("Absolute ORCA executable: ").strip())
    mpi = input("MPI installation root (leave blank for system MPI): ").strip()
    try:
        cores = int(input("Allocated cores: "))
    except ValueError:
        raise ConfigError("Allocated cores must be a whole number") from None
    try:
        memory = int(input("Allocated memory (MiB): "))
    except ValueError:
        raise ConfigError("Allocated memory must be a whole number in MiB") from None
    return Config(url, token, executable, cores, memory, uuid4(), Path("/var/lib/orca-agent"),
                  ca_file=ca_file, mpi_root=Path(mpi) if mpi else None)


def update_config(path: Path, key: str, value: str):
    if key not in EDITABLE_KEYS:
        raise ConfigError("This agent configuration key cannot be edited individually")
    try:
        directory = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
    except FileNotFoundError:
        raise ConfigError("No agent configuration found. Run sudo ./setup agent first.") from None
    try:
        # Lock the directory so concurrent edits serialize even when the file is replaced.
        fcntl.flock(directory, fcntl.LOCK_EX)
        try:
            data = _read_config(path)
        except FileNotFoundError:
            raise ConfigError("No agent configuration found. Run sudo ./setup agent first.") from None
        data[key] = value
        save_config(path, _parse_config(data))
    finally:
        os.close(directory)
