from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Enum, ForeignKey, SmallInteger, String, Text, UniqueConstraint, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from orca_server.db import utcnow
from orca_server.models import Base

JOB_STATES = (
    "draft", "queued", "waiting_dependency", "blocked", "preparing", "running",
    "transferring_results", "succeeded", "failed", "interrupted", "cancelled",
)
WAITING_STATES = ("queued", "waiting_dependency", "blocked")
TERMINAL_STATES = ("succeeded", "failed", "interrupted", "cancelled")
FILE_KINDS = ("input", "work_file", "stdout", "stderr", "executed_input")


def choices(name: str, values: tuple[str, ...]) -> Enum:
    return Enum(*values, name=name, native_enum=False, create_constraint=True)


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (CheckConstraint("length(trim(name)) > 0", name="project_name_nonempty"),)


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("computer_id", "queue_position", name="job_queue_position_unique", deferrable=True, initially="DEFERRED"),
        CheckConstraint("revision >= 0", name="job_revision_nonnegative"),
        CheckConstraint("length(trim(title)) > 0", name="job_title_nonempty"),
        CheckConstraint("queue_position IS NULL OR queue_position > 0", name="positive_queue_position"),
        CheckConstraint("(state IN ('queued','waiting_dependency','blocked')) = (queue_position IS NOT NULL)", name="waiting_queue_position"),
        CheckConstraint("state = 'draft' OR (computer_id IS NOT NULL AND main_input_path IS NOT NULL)", name="submitted_job_input"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    project_id: Mapped[UUID] = mapped_column(ForeignKey("projects.id"), index=True)
    author_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    title: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    revision: Mapped[int] = mapped_column(BigInteger, default=0)
    state: Mapped[str] = mapped_column(choices("job_state", JOB_STATES), default="draft", index=True)
    computer_id: Mapped[UUID | None] = mapped_column(ForeignKey("computers.id"), index=True)
    queue_position: Mapped[int | None] = mapped_column(BigInteger)
    main_input_path: Mapped[str | None] = mapped_column(Text)
    draft_manifest_id: Mapped[UUID | None] = mapped_column(ForeignKey("manifests.id", use_alter=True, name="fk_job_draft_manifest"))
    frozen_manifest_id: Mapped[UUID | None] = mapped_column(ForeignKey("manifests.id", use_alter=True, name="fk_job_frozen_manifest"))
    prepared_manifest_id: Mapped[UUID | None] = mapped_column(ForeignKey("manifests.id", use_alter=True, name="fk_job_prepared_manifest"))
    latest_attempt_id: Mapped[UUID | None] = mapped_column(ForeignKey("attempts.id", use_alter=True, name="fk_job_latest_attempt"))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Dependency(Base):
    __tablename__ = "dependencies"
    __table_args__ = (UniqueConstraint("target_job_id", "canonical_target_path", name="dependency_target_unique"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    target_job_id: Mapped[UUID] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    source_job_id: Mapped[UUID | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"), index=True)
    source_job_uuid: Mapped[UUID] = mapped_column(Uuid)
    source_job_label: Mapped[str] = mapped_column(Text)
    source_path: Mapped[str] = mapped_column(Text)
    target_path: Mapped[str] = mapped_column(Text)
    canonical_target_path: Mapped[str] = mapped_column(Text)


class Manifest(Base):
    __tablename__ = "manifests"
    __table_args__ = (CheckConstraint("(sealed_at IS NULL) = (digest IS NULL) OR kind = 'result'", name="manifest_seal_digest"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    kind: Mapped[str] = mapped_column(choices("manifest_kind", ("draft", "frozen", "prepared", "result")))
    job_id: Mapped[UUID | None] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    attempt_id: Mapped[UUID | None] = mapped_column(ForeignKey("attempts.id", use_alter=True, name="fk_manifest_attempt", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    sealed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    digest: Mapped[str | None] = mapped_column(String(64))
    declared_entries: Mapped[list | None] = mapped_column(JSONB(none_as_null=True))
    diagnostics: Mapped[list | None] = mapped_column(JSONB(none_as_null=True))


class ManifestEntry(Base):
    __tablename__ = "manifest_entries"
    __table_args__ = (UniqueConstraint("manifest_id", "file_kind", "relative_path", name="manifest_entry_unique"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    manifest_id: Mapped[UUID] = mapped_column(ForeignKey("manifests.id", ondelete="CASCADE"), index=True)
    relative_path: Mapped[str] = mapped_column(Text)
    file_kind: Mapped[str] = mapped_column(choices("manifest_file_kind", FILE_KINDS))
    blob_id: Mapped[UUID] = mapped_column(ForeignKey("file_blobs.id"), index=True)
    source_job_uuid: Mapped[UUID | None] = mapped_column(Uuid)
    source_attempt_uuid: Mapped[UUID | None] = mapped_column(Uuid)
    source_path: Mapped[str | None] = mapped_column(Text)
    source_digest: Mapped[str | None] = mapped_column(String(64))


class UserAction(Base):
    __tablename__ = "user_actions"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    actor_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    target_kind: Mapped[str] = mapped_column(Text)
    target_uuid: Mapped[UUID] = mapped_column(Uuid, index=True)
    action: Mapped[str] = mapped_column(Text)
    happened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    details: Mapped[dict] = mapped_column(JSONB, default=dict)


class StorageVolume(Base):
    __tablename__ = "storage_volume"
    __table_args__ = (CheckConstraint("slot = 1", name="single_storage_volume"),)

    slot: Mapped[int] = mapped_column(SmallInteger, primary_key=True, default=1)
    id: Mapped[UUID] = mapped_column(Uuid, unique=True)


class QueueEntry(Base):
    """Current assignment and order for a filesystem job UUID."""

    __tablename__ = "queue_entries"
    __table_args__ = (
        UniqueConstraint("computer_id", "position", name="queue_position_unique", deferrable=True, initially="DEFERRED"),
        CheckConstraint("position IS NULL OR position > 0", name="queue_positive_position"),
    )

    job_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    volume_id: Mapped[UUID] = mapped_column(ForeignKey("storage_volume.id"))
    computer_id: Mapped[UUID] = mapped_column(ForeignKey("computers.id"))
    position: Mapped[int | None] = mapped_column(BigInteger)
    last_path: Mapped[str] = mapped_column(Text)


class OperationReceipt(Base):
    """Durable DB-side acknowledgement of a compound filesystem operation."""

    __tablename__ = "operation_receipts"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    volume_id: Mapped[UUID] = mapped_column(ForeignKey("storage_volume.id"))
    kind: Mapped[str] = mapped_column(Text)
    acknowledged_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
