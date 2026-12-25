from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, Text, UniqueConstraint, Uuid, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from orca_server.db import utcnow
from orca_server.models import Base
from orca_server.models.jobs import TERMINAL_STATES, choices


class Attempt(Base):
    __tablename__ = "attempts"
    __table_args__ = (
        UniqueConstraint("job_id", "number", name="attempt_job_number_unique"),
        Index("attempt_one_active_job", "job_id", unique=True, postgresql_where=text("finalized_at IS NULL")),
        Index("attempt_one_active_computer", "computer_id", unique=True, postgresql_where=text("finalized_at IS NULL")),
        CheckConstraint("number > 0 AND last_event_seq >= 0", name="attempt_number_seq"),
        CheckConstraint("nprocs > 0 AND memory_budget_mib > 0 AND maxcore_mib > 0", name="attempt_positive_resources"),
        CheckConstraint("(state IN ('succeeded','failed','interrupted','cancelled')) = (finalized_at IS NOT NULL)", name="attempt_finalized_state"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    job_id: Mapped[UUID] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"))
    number: Mapped[int] = mapped_column(BigInteger)
    computer_id: Mapped[UUID] = mapped_column(ForeignKey("computers.id"))
    installation_id: Mapped[UUID] = mapped_column(Uuid)
    prepared_manifest_id: Mapped[UUID] = mapped_column(ForeignKey("manifests.id"))
    result_manifest_id: Mapped[UUID | None] = mapped_column(ForeignKey("manifests.id"))
    state: Mapped[str] = mapped_column(choices("attempt_state", ("reserved", "preparing", "launch_authorized", "running", "uploading") + TERMINAL_STATES))
    reserved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    launch_authorized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    authorization_id: Mapped[UUID | None] = mapped_column(Uuid)
    executed_input_sha256: Mapped[str | None] = mapped_column(String(64))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    process_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finalized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    orca_version: Mapped[str | None] = mapped_column(Text)
    nprocs: Mapped[int | None] = mapped_column(BigInteger)
    memory_budget_mib: Mapped[int | None] = mapped_column(BigInteger)
    maxcore_mib: Mapped[int | None] = mapped_column(BigInteger)
    stop_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    stop_command_id: Mapped[UUID | None] = mapped_column(Uuid)
    stop_requested_by: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"))
    exit_code: Mapped[int | None] = mapped_column(BigInteger)
    signal: Mapped[int | None] = mapped_column(BigInteger)
    termination_reason: Mapped[str | None] = mapped_column(choices("termination_reason", ("exited", "launch_error", "external_interruption", "user_stop")))
    technical_status: Mapped[str | None] = mapped_column(Text)
    last_event_seq: Mapped[int] = mapped_column(BigInteger, default=0)
    last_event_digest: Mapped[str | None] = mapped_column(String(64))
    receipt_id: Mapped[UUID | None] = mapped_column(Uuid)
    receipt_digest: Mapped[str | None] = mapped_column(String(64))


class AttemptReceipt(Base):
    __tablename__ = "attempt_receipts"

    receipt_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    attempt_uuid: Mapped[UUID] = mapped_column(Uuid, unique=True)
    job_uuid: Mapped[UUID] = mapped_column(Uuid, index=True)
    computer_id: Mapped[UUID] = mapped_column(ForeignKey("computers.id"))
    installation_id: Mapped[UUID] = mapped_column(Uuid)
    manifest_id: Mapped[UUID] = mapped_column(Uuid)
    manifest_digest: Mapped[str] = mapped_column(String(64))
    receipt_digest: Mapped[str] = mapped_column(String(64))
    outcome: Mapped[str] = mapped_column(choices("receipt_outcome", TERMINAL_STATES))
    finalized_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    file_descriptors: Mapped[list | None] = mapped_column(JSONB(none_as_null=True))
    technical_status: Mapped[str | None] = mapped_column(Text)
    checks: Mapped[list | None] = mapped_column(JSONB(none_as_null=True))
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AttemptEvent(Base):
    __tablename__ = "attempt_events"
    __table_args__ = (CheckConstraint("seq > 0", name="event_positive_seq"),)

    attempt_id: Mapped[UUID] = mapped_column(ForeignKey("attempts.id", ondelete="CASCADE"), primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    kind: Mapped[str] = mapped_column(Text)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    payload_digest: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSONB)


class Reservation(Base):
    """Exclusive live execution and protocol cursors for a filesystem attempt UUID."""

    __tablename__ = "reservations"
    __table_args__ = (
        CheckConstraint("last_event_seq >= 0", name="reservation_event_seq"),
        CheckConstraint("stdout_offset >= 0 AND stderr_offset >= 0", name="reservation_log_offsets"),
    )

    attempt_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    job_id: Mapped[UUID] = mapped_column(Uuid, unique=True)
    volume_id: Mapped[UUID] = mapped_column(ForeignKey("storage_volume.id"))
    computer_id: Mapped[UUID] = mapped_column(ForeignKey("computers.id"), unique=True)
    installation_id: Mapped[UUID] = mapped_column(Uuid)
    manifest_id: Mapped[UUID] = mapped_column(Uuid)
    last_path: Mapped[str] = mapped_column(Text)
    authorization_id: Mapped[UUID | None] = mapped_column(Uuid)
    stop_command_id: Mapped[UUID | None] = mapped_column(Uuid)
    stop_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_event_seq: Mapped[int] = mapped_column(BigInteger, default=0)
    last_event_digest: Mapped[str | None] = mapped_column(String(64))
    stdout_offset: Mapped[int] = mapped_column(BigInteger, default=0)
    stderr_offset: Mapped[int] = mapped_column(BigInteger, default=0)
    result_offsets: Mapped[dict] = mapped_column(JSONB, default=dict)
