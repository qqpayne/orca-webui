"""Add coordination records keyed by the filesystem volume and entity UUIDs."""

from alembic import op
import sqlalchemy as sa

revision = "0005_filesystem_storage"
down_revision = "0004_computer_archive"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "storage_volume",
        sa.Column("slot", sa.SmallInteger(), primary_key=True),
        sa.Column("id", sa.Uuid(), nullable=False, unique=True),
        sa.CheckConstraint("slot = 1", name="single_storage_volume"),
    )
    op.create_table(
        "queue_entries",
        sa.Column("job_id", sa.Uuid(), primary_key=True),
        sa.Column("volume_id", sa.Uuid(), sa.ForeignKey("storage_volume.id"), nullable=False),
        sa.Column("computer_id", sa.Uuid(), sa.ForeignKey("computers.id"), nullable=False),
        sa.Column("position", sa.BigInteger()),
        sa.Column("last_path", sa.Text(), nullable=False),
        sa.UniqueConstraint("computer_id", "position", name="queue_position_unique", deferrable=True, initially="DEFERRED"),
        sa.CheckConstraint("position IS NULL OR position > 0", name="queue_positive_position"),
    )
    op.create_table(
        "reservations",
        sa.Column("attempt_id", sa.Uuid(), primary_key=True),
        sa.Column("job_id", sa.Uuid(), unique=True, nullable=False),
        sa.Column("volume_id", sa.Uuid(), sa.ForeignKey("storage_volume.id"), nullable=False),
        sa.Column("computer_id", sa.Uuid(), sa.ForeignKey("computers.id"), unique=True, nullable=False),
        sa.Column("installation_id", sa.Uuid(), nullable=False),
        sa.Column("manifest_id", sa.Uuid(), nullable=False),
        sa.Column("last_path", sa.Text(), nullable=False),
        sa.Column("authorization_id", sa.Uuid()),
        sa.Column("stop_command_id", sa.Uuid()),
        sa.Column("stop_requested_at", sa.DateTime(timezone=True)),
        sa.Column("last_event_seq", sa.BigInteger(), nullable=False),
        sa.Column("last_event_digest", sa.String(64)),
        sa.Column("stdout_offset", sa.BigInteger(), nullable=False),
        sa.Column("stderr_offset", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("last_event_seq >= 0", name="reservation_event_seq"),
        sa.CheckConstraint("stdout_offset >= 0 AND stderr_offset >= 0", name="reservation_log_offsets"),
    )
    op.create_table(
        "operation_receipts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("volume_id", sa.Uuid(), sa.ForeignKey("storage_volume.id"), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_table("operation_receipts")
    op.drop_table("reservations")
    op.drop_table("queue_entries")
    op.drop_table("storage_volume")
