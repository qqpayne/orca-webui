"""Persist result transfer offsets for filesystem attempts."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0006_result_cursors"
down_revision = "0005_filesystem_storage"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("reservations", sa.Column("result_offsets", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")))


def downgrade():
    op.drop_column("reservations", "result_offsets")
