import os
from tempfile import NamedTemporaryFile

from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from fastapi import APIRouter, Request
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from orca_server.api.errors import ApiError
from orca_server.db import alembic_config
from orca_server.files.volume import VolumeError, open_volume

router = APIRouter(tags=["health"])


@router.get("/health/live")
def live():
    return {"status": "ok"}


@router.get("/health/ready")
def ready(request: Request):
    settings = request.app.state.settings
    volume_id = request.app.state.volume_id
    if volume_id is None:
        raise ApiError(503, "storage_unavailable", "Configured storage volume is unavailable")
    if request.app.state.storage_recovery_failures:
        raise ApiError(503, "storage_recovery_required", "Saved file integrity requires operator inspection")
    try:
        with request.app.state.engine.connect() as connection:
            connection.execute(text("SELECT 1"))
            actual_heads = MigrationContext.configure(connection).get_current_heads()
            expected_heads = ScriptDirectory.from_config(alembic_config(settings)).get_heads()
            if set(actual_heads) != set(expected_heads):
                raise ApiError(503, "migration_required", "Database migration is required")
    except (SQLAlchemyError, OSError):
        raise ApiError(503, "database_unavailable", "Database is unavailable") from None
    try:
        open_volume(settings.server.file_root, expected_id=volume_id)
        with NamedTemporaryFile(dir=settings.server.file_root, prefix=".health-") as probe:
            probe.write(b"ready")
            probe.flush()
            os.fsync(probe.fileno())
    except (OSError, VolumeError):
        raise ApiError(503, "storage_unavailable", "File storage is unavailable") from None
    return {"status": "ok"}
