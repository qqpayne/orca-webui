"""Read the committed stdout prefix with orca-parse."""
from collections import OrderedDict
from dataclasses import dataclass, field
import os
from threading import Lock
from typing import BinaryIO
from uuid import UUID

from orca_parse import Parser

from orca_server.monitoring.progress import calculation_progress


_MAX_LINE = 1024 * 1024
_MAX_LOGS = 8


@dataclass
class _ParsedLog:
    parser: Parser = field(default_factory=Parser)
    offset: int = 0
    committed: int = 0
    sealed: bool = False

    def extend(self, stream: BinaryIO, committed: int, sealed: bool):
        stream.seek(self.offset)
        while stream.tell() < committed:
            start = stream.tell()
            line = stream.readline(min(_MAX_LINE, committed - start))
            if not line:
                break
            oversized = len(line) == _MAX_LINE and not line.endswith(b"\n")
            if oversized:
                while stream.tell() < committed and line and not line.endswith(b"\n"):
                    line = stream.readline(min(_MAX_LINE, committed - stream.tell()))
            if not sealed and not line.endswith(b"\n"):
                break
            self.parser.feed("\n" if oversized else line.decode("utf-8", errors="replace"))
            self.offset = stream.tell()
        if sealed:
            self.parser.finish()
        self.committed = committed
        self.sealed = sealed


def read_sealed_calculation(stream: BinaryIO, size: int):
    log = _ParsedLog()
    log.extend(stream, size, True)
    return log.parser.calculation


class ProgressReader:
    def __init__(self):
        self._logs = OrderedDict()
        self._lock = Lock()
        self._log_locks = tuple(Lock() for _ in range(32))

    def read(self, attempt_id: UUID, stream: BinaryIO | None, committed: int,
             sealed: bool, node_id: str | None):
        if stream is None:
            return calculation_progress(None, node_id)
        stat = os.fstat(stream.fileno())
        key = (attempt_id, stat.st_dev, stat.st_ino)
        with self._log_locks[hash(key) % len(self._log_locks)]:
            with self._lock:
                cached = self._logs.get(key)
            # Concurrent requests can hold different committed prefixes of the same file.
            older = cached is not None and (
                committed < cached.committed or (cached.sealed and not sealed)
            )
            log = _ParsedLog() if cached is None or older else cached
            if log.sealed and committed != log.committed:
                log = _ParsedLog()
            if (committed, sealed) != (log.committed, log.sealed):
                if not older:
                    with self._lock:
                        self._logs.pop(key, None)
                log.extend(stream, committed, sealed)
            if not older:
                with self._lock:
                    self._logs[key] = log
                    self._logs.move_to_end(key)
                    if len(self._logs) > _MAX_LOGS:
                        self._logs.popitem(last=False)
            return calculation_progress(log.parser.calculation, node_id)
