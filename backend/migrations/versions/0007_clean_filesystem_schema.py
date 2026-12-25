"""Remove empty legacy calculation tables on filesystem-only installations."""

from alembic import context, op
import sqlalchemy as sa

revision = "0007_clean_filesystem_schema"
down_revision = "0006_result_cursors"
branch_labels = None
depends_on = None

TABLES = (
    "attempt_events", "metric_samples", "result_checks", "log_streams",
    "manifest_entries", "file_transfers", "dependencies", "attempts",
    "manifests", "jobs", "projects", "file_blobs",
)


def upgrade():
    if context.is_offline_mode():
        raise RuntimeError("Run this storage migration online so it can verify that the legacy tables are empty")
    bind = op.get_bind()
    names = ", ".join(TABLES)
    op.execute(f"LOCK TABLE {names} IN ACCESS EXCLUSIVE MODE")
    # Retain the complete legacy schema if any historical data exists.
    if any(bind.scalar(sa.text(f"SELECT EXISTS (SELECT 1 FROM {table})")) for table in TABLES):
        return
    op.execute(f"DROP TABLE {names}")


def downgrade():
    from orca_server.models import Base

    bind = op.get_bind()
    Base.metadata.create_all(bind, tables=[Base.metadata.tables[table] for table in TABLES])
