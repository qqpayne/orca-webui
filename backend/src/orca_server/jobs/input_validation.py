"""Validation of declared input-file references in supported ORCA keywords."""

import re
from pathlib import Path
from uuid import uuid4

from sqlalchemy.orm import Session

from orca_server.api.errors import ApiError
from orca_server.files.manifests import draft_files, entries
from orca_server.files.metadata import InputManifest, JobRecord
from orca_server.files.paths import PathError, flat_input_path, open_regular, resolve_reference
from orca_server.files.storage import Storage
from orca_server.models.jobs import Job
from orca_server.jobs.dependencies import dependencies, validate_targets

REFERENCE_PATTERNS = (
    re.compile(r'^\s*\*\s*xyzfile\s+[+-]?\d+\s+\d+\s+("[^"]+"|\S+)', re.I),
    re.compile(r'\b(?:%moinp|inhessname|hessfile|neb_end_xyzfile|neb_ts_xyzfile)\s+("[^"]+"|\S+)', re.I),
)
MAX_INPUT_TEXT_BYTES = 4 * 1024 * 1024


def validate_input(db: Session, storage: Storage, job: Job) -> None:
    available = {entry.relative_path: blob for entry, blob in entries(db, job.draft_manifest_id)}
    items = dependencies(db, job.id)
    try:
        for path in available:
            flat_input_path(path)
        for item in items:
            flat_input_path(item.canonical_target_path)
    except PathError as exc:
        raise ApiError(422, "invalid_input_path", str(exc)) from exc
    validate_targets(db, job)
    declared_paths = set(available) | {item.canonical_target_path for item in items}
    main = job.main_input_path
    if main is None or not main.lower().endswith(".inp") or main not in available:
        raise ApiError(422, "main_input_required", "Select a saved .inp file")
    blob = available[main]
    if blob.size_bytes > MAX_INPUT_TEXT_BYTES:
        raise ApiError(422, "input_too_large", "Main input exceeds the validation limit")
    try:
        content = storage.blob_path(blob.id).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise ApiError(422, "invalid_input", "Main input is not readable UTF-8 text") from None
    validate_references(content, main, declared_paths)


def freeze_input_files(root: Path, job_path: str, record: JobRecord) -> InputManifest:
    main = record.main_input_path
    files = draft_files(root, job_path)
    paths = {file.relative_path for file in files}
    if main is None or not main.lower().endswith(".inp") or main not in paths:
        raise ApiError(422, "main_input_required", "Select a saved .inp file")
    aliases = [item.target_path for item in record.dependencies]
    from orca_server.files.paths import validate_tree

    validate_tree([*paths, *aliases])
    try:
        with open_regular(root, f"{job_path}/{main}") as stream:
            content = stream.read(MAX_INPUT_TEXT_BYTES + 1)
        if len(content) > MAX_INPUT_TEXT_BYTES:
            raise ApiError(422, "input_too_large", "Main input exceeds the validation limit")
        text = content.decode("utf-8")
    except (OSError, PathError, UnicodeError) as exc:
        raise ApiError(422, "invalid_input", "Main input is not readable UTF-8 text") from exc
    validate_references(text, main, paths.union(aliases))
    return InputManifest(id=uuid4(), main_input_path=main, files=files, ready=not aliases)


def validate_references(content: str, main: str, declared_paths: set[str]) -> None:
    if not content.strip():
        raise ApiError(422, "empty_input", "Main input is empty")
    for line in content.splitlines():
        code = line.split("#", 1)[0]
        for pattern in REFERENCE_PATTERNS:
            for match in pattern.finditer(code):
                reference = match.group(1).strip('"')
                try:
                    path = resolve_reference(main, reference)
                except PathError:
                    raise ApiError(422, "unsafe_input_reference", "Input reference escapes the working tree", {"reference": reference}) from None
                if path not in declared_paths:
                    raise ApiError(422, "missing_input_reference", "Referenced input file is missing", {"reference": reference})
