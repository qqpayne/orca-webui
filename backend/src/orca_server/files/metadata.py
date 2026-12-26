"""Versioned records stored beside the files they describe."""

import os
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator

from orca_server.files.paths import PathError, canonical_path, flat_input_path, open_directory, open_regular_at, validate_tree
from orca_server.files.storage import publish
from orca_server.models.jobs import JOB_STATES

PROJECT_RECORD = ".orca-project.json"
JOB_RECORD = ".orca-job.json"
ATTEMPT_RECORD = ".orca-attempt.json"

RelativePath = Annotated[str, AfterValidator(canonical_path)]
InputPath = Annotated[str, AfterValidator(flat_input_path)]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class MetadataError(ValueError):
    pass


class RevisionConflict(MetadataError):
    pass


class RecordModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class Record(RecordModel):
    schema_version: Literal[1] = 1
    id: UUID
    revision: int = Field(default=0, ge=0)


class Author(RecordModel):
    id: UUID
    username: str


class ProjectRecord(Record):
    description: str | None = None
    archived_parent_id: UUID | None = None
    author: Author | None = None
    created_at: AwareDatetime


class DependencyRecord(RecordModel):
    id: UUID
    source_job_id: UUID
    source_path: RelativePath
    target_path: InputPath
    declared_target_path: str | None = None
    result_id: UUID | None = None


class Provenance(RecordModel):
    job_id: UUID
    attempt_id: UUID
    file_id: UUID
    relative_path: RelativePath
    sha256: Sha256


class InputFile(RecordModel):
    relative_path: InputPath
    size_bytes: int = Field(ge=0)
    sha256: Sha256
    source: Provenance | None = None


class InputManifest(RecordModel):
    id: UUID
    main_input_path: InputPath
    files: tuple[InputFile, ...]
    ready: bool = False

    @model_validator(mode="after")
    def validate_paths(self):
        paths = {file.relative_path for file in self.files}
        validate_tree(file.relative_path for file in self.files)
        if self.main_input_path not in paths or not self.main_input_path.lower().endswith(".inp"):
            raise ValueError("The input manifest must include its main .inp file")
        return self


class HistoryEntry(RecordModel):
    action: str
    at: AwareDatetime
    actor: Author | None = None
    details: dict = Field(default_factory=dict)


class JobRecord(Record):
    author: Author | None = None
    created_at: AwareDatetime
    updated_at: AwareDatetime
    status: Literal[*JOB_STATES] = "draft"
    reason: str | None = None
    block_reason: dict | None = None
    status_changed_at: AwareDatetime
    main_input_path: InputPath | None = None
    project_id: UUID | None = None
    dependencies: tuple[DependencyRecord, ...] = ()
    manifest: InputManifest | None = None
    latest_attempt_id: UUID | None = None
    history: tuple[HistoryEntry, ...] = ()


class AgentEvent(RecordModel):
    seq: int = Field(gt=0)
    kind: str
    at: AwareDatetime
    payload: dict
    sha256: Sha256


class ResultFile(RecordModel):
    id: UUID
    kind: Literal["work_file", "stdout", "stderr", "executed_input"]
    relative_path: RelativePath
    stored_path: RelativePath
    size_bytes: int = Field(ge=0)
    sha256: Sha256


class AttemptRecord(Record):
    job_id: UUID
    number: int = Field(gt=0)
    computer_id: UUID
    computer_name: str
    state: Literal["reserved", "preparing", "launch_authorized", "running", "uploading",
                   "succeeded", "failed", "interrupted", "cancelled"]
    reserved_at: AwareDatetime
    accepted_at: AwareDatetime | None = None
    started_at: AwareDatetime | None = None
    process_finished_at: AwareDatetime | None = None
    finalized_at: AwareDatetime | None = None
    orca_version: str | None = None
    nprocs: int | None = Field(default=None, gt=0)
    maxcore_mib: int | None = Field(default=None, gt=0)
    memory_budget_mib: int | None = Field(default=None, gt=0)
    executed_input_sha256: Sha256 | None = None
    authorization_id: UUID | None = None
    exit_code: int | None = None
    signal: int | None = None
    termination_reason: str | None = None
    technical_status: str | None = None
    checks: tuple[dict, ...] = ()
    final_metrics: tuple[dict, ...] = ()
    events: tuple[AgentEvent, ...] = ()
    prepared_manifest_id: UUID
    result_manifest_id: UUID | None = None
    result_manifest_digest: Sha256 | None = None
    declared_entries: tuple[dict, ...] = ()
    inventory_diagnostics: tuple[dict, ...] = ()
    files: tuple[ResultFile, ...] = ()
    receipt: dict | None = None

    @model_validator(mode="after")
    def ordered_events(self):
        if any(event.seq != seq for seq, event in enumerate(self.events, 1)):
            raise ValueError("Attempt events must be consecutive")
        return self


def _read_record[T: Record](root: Path, path: str, model: type[T]) -> tuple[T, os.stat_result]:
    parent, _, name = canonical_path(path).rpartition("/")
    try:
        with open_directory(root, parent) as directory, open_regular_at(directory, name) as stream:
            info = os.fstat(stream.fileno())
            record = model.model_validate_json(stream.read())
    except FileNotFoundError:
        raise
    except PathError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            raise FileNotFoundError(path) from exc
        raise MetadataError(f"Invalid storage record at {path}: {exc}") from exc
    except (OSError, ValidationError) as exc:
        raise MetadataError(f"Invalid storage record at {path}: {exc}") from exc
    if "schema_version" not in record.model_fields_set:
        raise MetadataError(f"Storage record has no schema version: {path}")
    return record, info


def read_record[T: Record](root: Path, path: str, model: type[T]) -> T:
    return _read_record(root, path, model)[0]


def save_record[T: Record](root: Path, path: str, record: T, *, expected_revision: int | None = None) -> None:
    """Publish one revision. The caller serializes mutations of the entity."""
    expected_file = None
    if expected_revision is None:
        if record.revision != 0:
            raise RevisionConflict(f"A new record must start at revision zero: {path}")
    else:
        current, expected_file = _read_record(root, path, type(record))
        if current.id != record.id or current.revision != expected_revision or record.revision != expected_revision + 1:
            raise RevisionConflict(f"Storage record identity or revision has changed: {path}")
    data = (record.model_dump_json(indent=2) + "\n").encode()
    publish(root, path, lambda stream: stream.write(data), expected=expected_file)


def revise[T: Record](record: T, **changes) -> T:
    """Validate the new revision instead of bypassing validation with model_copy."""
    return type(record).model_validate({**record.model_dump(), **changes, "revision": record.revision + 1})
