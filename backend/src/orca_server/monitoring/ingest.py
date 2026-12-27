"""Transactionally extend metric samples from the recorded committed stdout prefix."""
from collections import OrderedDict
from copy import copy
from dataclasses import dataclass
import os
from threading import Lock

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from orca_server.db import has_legacy_storage
from orca_server.models.attempts import Attempt
from orca_server.models.monitoring import MetricSample
from orca_server.models.storage import LogStream
from orca_server.monitoring.parser import MAX_LINE, OrcaParser, Sample


_contexts = OrderedDict()
_context_lock = Lock()
_MAX_CONTEXTS = 128


@dataclass(frozen=True)
class _ProgressCheckpoint:
    cursor: int
    offset: int
    parser: OrcaParser
    # A page can end in the middle of the samples emitted by a single log line.
    pending: tuple[tuple[int, Sample], ...]
    needs_seal: bool


_filesystem_contexts = OrderedDict()
_filesystem_context_lock = Lock()
_MAX_CHECKPOINTS_PER_LOG = 128


def _progress_checkpoint(key, end, final, after_cursor):
    with _filesystem_context_lock:
        checkpoints = _filesystem_contexts.get(key)
        if checkpoints is None:
            return None
        _filesystem_contexts.move_to_end(key)
        return max((checkpoint for checkpoint in checkpoints.values()
                    if checkpoint.cursor <= after_cursor and checkpoint.offset <= end
                    and (not checkpoint.needs_seal or (final and checkpoint.offset == end))),
                   key=lambda checkpoint: (checkpoint.cursor, checkpoint.offset), default=None)


def _remember_progress(key, checkpoint):
    with _filesystem_context_lock:
        checkpoints = _filesystem_contexts.setdefault(key, OrderedDict())
        entry = (checkpoint.cursor, checkpoint.needs_seal)
        previous = checkpoints.get(entry)
        # A slower request for an older committed prefix must not replace newer state.
        if previous is None or previous.offset <= checkpoint.offset:
            checkpoints[entry] = checkpoint
        checkpoints.move_to_end(entry)
        _filesystem_contexts.move_to_end(key)
        if len(checkpoints) > _MAX_CHECKPOINTS_PER_LOG:
            checkpoints.popitem(last=False)
        if len(_filesystem_contexts) > _MAX_CONTEXTS:
            _filesystem_contexts.popitem(last=False)


def parse_progress(db: Session, stream: LogStream, path) -> OrcaParser:
    key = (stream.attempt_id, str(path))
    with _context_lock:
        cached = _contexts.get(key)
        if cached is not None and cached[0] == stream.parser_offset:
            parser = copy(cached[1])
            start = cached[0]
        else:
            parser = OrcaParser()
            start = 0
    if stream.channel != 'stdout' or not path.exists():
        return parser
    # Replaying the committed prefix reconstructs stage context even after server restart.
    # Only lines beyond parser_offset publish samples, in the same transaction as the cursor.
    pending_samples = 0
    with path.open('rb') as file:
        file.seek(start)
        while file.tell() < stream.committed_offset:
            offset = file.tell()
            remaining = stream.committed_offset - offset
            line = file.readline(min(remaining, MAX_LINE))
            if not line:
                break
            oversized = len(line) == MAX_LINE and not line.endswith(b'\n')
            if oversized:
                while file.tell() < stream.committed_offset and not line.endswith(b'\n'):
                    line = file.readline(min(stream.committed_offset - file.tell(), MAX_LINE))
                    if not line:
                        break
            if not line.endswith(b'\n') and stream.final_blob_id is None:
                break
            samples = [] if oversized else parser.feed(line.decode('utf-8', errors='replace'))
            if offset >= stream.parser_offset:
                for ordinal, sample in enumerate(samples):
                    db.add(MetricSample(attempt_id=stream.attempt_id, channel=stream.channel, source_offset=offset,
                                        sample_ordinal=ordinal, kind=sample.kind, stage=sample.stage,
                                        iteration=sample.iteration, point=sample.point, value=sample.value, unit=sample.unit))
                    pending_samples += 1
                stream.parser_offset = file.tell()
                if pending_samples >= 500:
                    db.flush()
                    pending_samples = 0
    with _context_lock:
        _contexts[key] = (stream.parser_offset, copy(parser))
        _contexts.move_to_end(key)
        while len(_contexts) > _MAX_CONTEXTS:
            _contexts.popitem(last=False)
    return parser


def recover_progress(sessions, storage):
    from sqlalchemy import select
    from orca_server.files.logs import log_object_id

    with sessions.begin() as db:
        if not has_legacy_storage(db):
            return
        attempt_ids = list(db.scalars(select(LogStream.attempt_id).where(
            LogStream.channel == 'stdout', LogStream.parser_offset < LogStream.committed_offset)))
    for attempt_id in attempt_ids:
        with sessions.begin() as db:
            stream = db.get(LogStream, (attempt_id, 'stdout'), with_for_update=True)
            if stream is not None:
                object_id = log_object_id(attempt_id, 'stdout')
                path = storage.blob_path(object_id) if stream.final_blob_id or storage.blob_path(object_id).exists() else storage.part_path(object_id)
                parse_progress(db, stream, path)


def final_metrics(db, attempt: Attempt):
    if attempt.finalized_at is None:
        return []
    latest_ids = select(func.max(MetricSample.id)).where(MetricSample.attempt_id == attempt.id,
                      MetricSample.kind.in_(["final_energy", "neb_barrier", "scan_completed", "opt_rms_gradient", "opt_max_gradient"])).group_by(MetricSample.kind)
    rows = db.scalars(select(MetricSample).where(MetricSample.id.in_(latest_ids)).order_by(MetricSample.kind))
    return [{"kind": row.kind, "value": row.value, "unit": row.unit, "stage": row.stage} for row in rows]


def _filesystem_lines(stream, end, final):
    while stream.tell() < end:
        offset = stream.tell()
        line = stream.readline(min(MAX_LINE, end - offset))
        if not line:
            break
        oversized = len(line) == MAX_LINE and not line.endswith(b"\n")
        if oversized:
            while stream.tell() < end and line and not line.endswith(b"\n"):
                line = stream.readline(min(MAX_LINE, end - stream.tell()))
        if not line.endswith(b"\n") and not final:
            # The next append can complete this line, including an oversized one.
            stream.seek(offset)
            break
        yield offset, line, oversized


def _sample_info(cursor, sample, timestamp):
    return {"cursor": cursor,
            **{field: getattr(sample, field) for field in ("kind", "stage", "iteration", "point", "value", "unit")},
            "observed_at": timestamp}


def filesystem_samples(root, attempt_path, committed, final, timestamp, parser):
    """Derive stable cursors from byte offsets in the committed stdout prefix."""
    from orca_server.files.logs import confirmed_attempt_log

    if not committed:
        return
    with confirmed_attempt_log(root, attempt_path, "stdout", committed) as (stream, end):
        for offset, line, oversized in _filesystem_lines(stream, end, final):
            if oversized:
                continue
            for ordinal, sample in enumerate(parser.feed(line.decode("utf-8", errors="replace")), 1):
                yield _sample_info((offset << 16) + ordinal, sample, timestamp)


def _read_progress(stream, end, final, after_cursor, limit, checkpoint):
    parser = copy(checkpoint.parser) if checkpoint else OrcaParser()
    cursor = checkpoint.cursor if checkpoint else 0
    needs_seal = checkpoint.needs_seal if checkpoint else False
    pending = checkpoint.pending if checkpoint else ()
    stream.seek(checkpoint.offset if checkpoint else 0)
    batch = [pair for pair in pending if pair[0] > after_cursor]
    if pending:
        cursor = pending[-1][0]

    if len(batch) < limit:
        for offset, line, oversized in _filesystem_lines(stream, end, final):
            needs_seal = not line.endswith(b"\n")
            if oversized:
                continue
            for ordinal, sample in enumerate(parser.feed(line.decode("utf-8", errors="replace")), 1):
                cursor = (offset << 16) + ordinal
                if cursor > after_cursor:
                    batch.append((cursor, sample))
            if len(batch) >= limit:
                break
    if batch:
        cursor = batch[min(limit, len(batch)) - 1][0]
    return batch[:limit], _ProgressCheckpoint(cursor, stream.tell(), parser, tuple(batch[limit:]), needs_seal)


def filesystem_progress(root, attempt_path, committed, final, timestamp, after_cursor, limit):
    from orca_server.files.logs import confirmed_attempt_log

    samples = []
    parser = OrcaParser()
    if committed:
        with confirmed_attempt_log(root, attempt_path, "stdout", committed) as (stream, end):
            identity = os.fstat(stream.fileno())
            key = (root, attempt_path, identity.st_dev, identity.st_ino)
            checkpoint = _progress_checkpoint(key, end, final, after_cursor)
            batch, checkpoint = _read_progress(stream, end, final, after_cursor, limit, checkpoint)
        _remember_progress(key, checkpoint)
        parser = checkpoint.parser
        samples = [_sample_info(cursor, sample, timestamp) for cursor, sample in batch]
    return {"samples": samples, "next_cursor": samples[-1]["cursor"] if samples else after_cursor,
            "current_stage": parser.stage if parser.stage != "unknown" else None,
            "iteration": parser.iteration, "completed_points": parser.completed_points or None,
            "total_points": parser.total_points}
