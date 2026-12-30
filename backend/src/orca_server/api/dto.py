"""Public response schemas; UUIDs and timestamps are serialized by FastAPI."""
from datetime import datetime
from typing import Annotated, Generic, Literal, TypeVar
from uuid import UUID

from pydantic import BaseModel, Field

T = TypeVar('T')
JobState = Literal['draft', 'queued', 'waiting_dependency', 'blocked', 'preparing', 'running', 'transferring_results',
                   'succeeded', 'failed', 'interrupted', 'cancelled']
AttemptState = Literal['reserved', 'preparing', 'launch_authorized', 'running', 'uploading', 'succeeded', 'failed', 'interrupted', 'cancelled']
TransferState = Literal['receiving', 'complete', 'abandoned']
FileKind = Literal['input', 'work_file', 'stdout', 'stderr', 'executed_input']


class ErrorBody(BaseModel):
    code: str
    message: str
    details: dict | None = None


class Page(BaseModel, Generic[T]):
    items: list[T]
    next_cursor: UUID | int | None


class UserInfo(BaseModel):
    id: UUID
    username: str


class ProjectInfo(BaseModel):
    id: UUID
    name: str
    description: str | None
    created_by: UUID | None
    created_at: datetime | None
    job_count: int
    parent_id: UUID | None = None
    relative_path: str | None = None
    archived: bool = False
    virtual: bool = False
    revision: int = 0


class ProjectPathItem(BaseModel):
    id: UUID
    name: str
    virtual: bool
    source: Literal["filesystem", "legacy"]


class ProjectFolderRow(ProjectPathItem):
    kind: Literal["project"] = "project"
    relative_path: str | None = None
    revision: int
    job_count: int = 0
    subproject_count: int = 0


class ProjectJobRow(BaseModel):
    kind: Literal["job"] = "job"
    id: UUID
    name: str
    relative_path: str | None = None
    revision: int
    state: JobState
    updated_at: datetime
    source: Literal["filesystem", "legacy"]


class ProjectFileRow(BaseModel):
    kind: Literal["file"] = "file"
    name: str
    relative_path: str


ProjectContentsRow = Annotated[ProjectFolderRow | ProjectJobRow | ProjectFileRow, Field(discriminator="kind")]


class ProjectContents(BaseModel):
    archived: bool
    folder: ProjectFolderRow | None
    ancestors: list[ProjectFolderRow]
    items: list[ProjectContentsRow]
    has_children: bool
    next_cursor: str | None


class Resources(BaseModel):
    nprocs: int | None
    memory_budget_mib: int | None
    maxcore_mib: int | None


class AttemptSummary(BaseModel):
    id: UUID
    number: int
    job_id: UUID
    computer_id: UUID
    computer_name: str | None = None
    state: AttemptState
    accepted_at: datetime | None
    started_at: datetime | None
    process_finished_at: datetime | None
    finalized_at: datetime | None
    orca_version: str | None
    resources: Resources
    technical_status: str | None
    stop_pending: bool


class DependencyInfo(BaseModel):
    id: UUID
    source_job_id: UUID | None
    source_job_uuid: UUID
    source_job_label: str
    source_path: str
    target_path: str
    canonical_target_path: str


class BlockReason(BaseModel):
    source_job_id: UUID
    source_path: str
    code: str
    message: str


class FinalMetric(BaseModel):
    kind: str
    value: float
    unit: str | None
    stage: str


class JobInfo(BaseModel):
    id: UUID
    title: str
    project_id: UUID | None
    project_name: str
    author: UserInfo | None
    created_at: datetime
    updated_at: datetime
    state: JobState
    revision: int
    computer_id: UUID | None
    queue_position: int | None
    archived_at: datetime | None
    latest_attempt_id: UUID | None
    main_input_path: str | None
    draft_manifest_id: UUID | None
    frozen_manifest_id: UUID | None
    prepared_manifest_id: UUID | None
    dependencies: list[DependencyInfo]
    attempts: list[AttemptSummary]
    final_metrics: list[FinalMetric]
    termination_reason: str | None
    finalized_at: datetime | None
    started_at: datetime | None
    process_finished_at: datetime | None
    elapsed_seconds: float | None
    stop_pending: bool
    block_reason: BlockReason | None
    relative_path: str | None = None
    archived: bool = False
    storage_reason: str | None = None


class JobDetail(JobInfo):
    project_path: list[ProjectPathItem]


class ActiveJob(BaseModel):
    id: UUID
    title: str
    state: JobState
    attempt_id: UUID


class ComputerInfo(BaseModel):
    id: UUID
    name: str
    active: bool
    archived_at: datetime | None
    online: bool
    last_seen_at: datetime | None
    orca_version: str | None
    configured_cores: int | None
    configured_memory_mib: int | None
    cpu_pct: float | None
    ram_used_bytes: int | None
    ram_total_bytes: int | None
    disk_free_bytes: int | None
    disk_total_bytes: int | None
    queue_paused: bool
    queue_revision: int
    reconciliation_required: bool
    reconciliation_reason: str | None
    health_message: str | None
    observed_at: datetime | None
    active_job: ActiveJob | None
    queue_link: str


class DashboardCounts(BaseModel):
    waiting: int
    blocked: int
    completed: int


class DashboardInfo(BaseModel):
    active_jobs: list[JobInfo]
    counts: DashboardCounts
    latest_results: list[JobInfo]
    computers: list[ComputerInfo]


class QueueInfo(BaseModel):
    computer_id: UUID
    queue_revision: int
    paused: bool
    active_attempt: AttemptSummary | None
    waiting: list[JobInfo]
    diagnostics: list[dict] = Field(default_factory=list)


class MoveInfo(BaseModel):
    job: JobInfo
    from_queue: QueueInfo
    to_queue: QueueInfo


class Provenance(BaseModel):
    source_job_uuid: UUID
    source_attempt_uuid: UUID
    source_path: str
    source_digest: str


class FileDescriptor(BaseModel):
    kind: FileKind
    relative_path: str
    size_bytes: int
    sha256: str


class FileEntry(FileDescriptor):
    id: UUID
    provenance: Provenance | None = None


class TransferInfo(BaseModel):
    transfer_id: UUID
    client_transfer_id: UUID
    relative_path: str
    size_bytes: int
    sha256: str
    committed_offset: int
    expected_revision: int | None
    filesystem: bool = False
    state: TransferState
    published_revision: int | None


class InputInfo(BaseModel):
    revision: int
    main_input_path: str | None
    frozen: bool
    uploaded_entries: list[FileEntry]
    prepared_entries: list[FileEntry] | None
    dependencies: list[DependencyInfo]
    pending_transfers: list[TransferInfo]


class PublishedInput(BaseModel):
    entry: FileEntry
    revision: int


class OffsetInfo(BaseModel):
    committed_offset: int


class RevisionInfo(BaseModel):
    revision: int


class AbandonedTransfer(RevisionInfo):
    state: Literal['abandoned']


class ResultCheck(BaseModel):
    key: str
    required: bool
    status: Literal['pass', 'fail', 'not_run']
    evidence: dict | None
    checked_at: datetime | str | None


class AttemptDetail(AttemptSummary):
    checks: list[ResultCheck]
    provenance: list[FileEntry]
    elapsed_seconds: float | None
    last_update: datetime
    final_metrics: list[FinalMetric]


class AttemptFiles(BaseModel):
    prepared_input_entries: list[FileEntry]
    result_entries: list[FileEntry]
    executed_input_entry: FileEntry | None


class LogPage(BaseModel):
    data_base64: str
    next_offset: int
    committed_offset: int
    final: bool
    line_offset: int | None = None


class TextPage(BaseModel):
    text: str
    next_offset: int
    eof: bool
    encoding: str


class ProgressNode(BaseModel):
    id: str
    label: str
    open: bool
    children: list["ProgressNode"]


class ProgressSeries(BaseModel):
    name: str
    data: list[tuple[float, float]]


class VibrationalSpectrum(BaseModel):
    imaginary: list[int]
    intensities: dict[int, float]


class ProgressChart(BaseModel):
    id: str
    title: str
    unit: str
    x_label: str
    bars: bool
    series: list[ProgressSeries]
    spectrum: VibrationalSpectrum | None = None
    tolerance: float | None = None


class ProgressCriterion(BaseModel):
    label: str
    unit: str
    value: float
    tolerance: float
    converged: bool


class ProgressCheck(BaseModel):
    code: str
    status: Literal["pass", "fail", "unknown"]
    message: str


class ProgressBlock(BaseModel):
    id: str
    label: str
    start_line: int
    end_line: int | None
    facts: dict[str, str | int | float]
    criteria: list[ProgressCriterion] = Field(default_factory=list)
    charts: list[ProgressChart]
    checks: list[ProgressCheck]


class ProgressInfo(BaseModel):
    tree: ProgressNode | None
    active_node_id: str | None
    block: ProgressBlock | None
    elapsed_seconds: float | None
    last_update: datetime
    final: bool


class Assignment(BaseModel):
    attempt_id: UUID
    job_id: UUID
    attempt_number: int
    computer_id: UUID
    prepared_manifest_id: UUID
    manifest_digest: str
    main_input_path: str
    reserved_at: datetime
    state: AttemptState


class StopCommand(BaseModel):
    command_id: UUID
    attempt_id: UUID
    requested_at: datetime


class ReceiptCheck(BaseModel):
    key: str
    required: bool
    status: str
    evidence: dict | None
    checked_at: str


class Receipt(BaseModel):
    # Timestamp strings are already canonical and are covered by receipt_digest.
    receipt_id: UUID
    attempt_id: UUID
    manifest_id: UUID
    manifest_digest: str
    outcome: Literal['succeeded', 'failed', 'interrupted', 'cancelled']
    finalized_at: str
    receipt_digest: str
    files: list[FileDescriptor]
    technical_status: str
    checks: list[ReceiptCheck]


class PollInfo(BaseModel):
    computer_id: UUID
    server_time: datetime
    poll_after_ms: int
    assignment: Assignment | None
    stop: StopCommand | None
    receipt: Receipt | None
    message: str | None


class AgentStatus(BaseModel):
    state: AttemptState
    last_acked_seq: int | None = None
    assignment: Assignment | None = None
    stop: StopCommand | None
    receipt: Receipt | None = None


class LaunchPermission(BaseModel):
    authorized: bool
    authorization_id: UUID | None
    stop: StopCommand | None
    state: AttemptState


class StopInfo(BaseModel):
    stop: StopCommand | None


class InputFile(BaseModel):
    entry_id: UUID
    relative_path: str
    size_bytes: int
    sha256: str


class InputManifest(BaseModel):
    manifest_id: UUID
    main_input_path: str
    entries: list[InputFile]
    digest: str
    provenance: list[FileEntry]


class LogStatus(OffsetInfo):
    sealed: bool
    sha256: str | None


class LogSeal(BaseModel):
    file_entry_id: UUID
    size_bytes: int
    sha256: str
    sealed: bool


class InventoryEntry(FileDescriptor):
    client_transfer_id: UUID


class InventoryDiagnostic(BaseModel):
    code: str
    relative_path: str | None = None
    message: str


class InventoryTransfer(OffsetInfo):
    client_transfer_id: UUID
    transfer_id: UUID | None
    state: TransferState


class InventoryInfo(BaseModel):
    manifest_id: UUID
    digest: str
    entries: list[InventoryEntry]
    diagnostics: list[InventoryDiagnostic]
    transfers: list[InventoryTransfer]


class PublishedResult(BaseModel):
    file_entry_id: UUID
    size_bytes: int
    sha256: str
    state: TransferState


CHUNK_OPENAPI = {
    'requestBody': {'required': True, 'content': {'application/octet-stream': {'schema': {'type': 'string', 'format': 'binary'}}}},
    'parameters': [
        {'name': 'Upload-Offset', 'in': 'header', 'required': True, 'schema': {'type': 'integer', 'format': 'int64', 'minimum': 0}},
        {'name': 'Content-Length', 'in': 'header', 'required': True, 'schema': {'type': 'integer', 'format': 'int64', 'minimum': 0}},
        {'name': 'X-Chunk-SHA256', 'in': 'header', 'required': True, 'schema': {'type': 'string', 'pattern': '^[0-9a-f]{64}$'}},
    ],
}
FILE_RESPONSE = {200: {'content': {'application/octet-stream': {'schema': {'type': 'string', 'format': 'binary'}}},
                       'headers': {'X-File-SHA256': {'schema': {'type': 'string'}}, 'Content-Length': {'schema': {'type': 'integer'}}}}}
