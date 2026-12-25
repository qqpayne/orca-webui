"""Database sessions and migration entry points."""

from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session, sessionmaker

from orca_server.config import Settings

QUEUE_LOCK = 0x4F524341
TREE_LOCK = 0x4F524342


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def create_db_engine(settings: Settings):
    return create_engine(settings.database.connection_url(), pool_pre_ping=True, hide_parameters=True)


def session_factory(engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False, info={"legacy_storage": inspect(engine).has_table("jobs")})


def has_legacy_storage(db: Session) -> bool:
    return db.info.get("legacy_storage", True)


def queue_lock(db: Session) -> None:
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": QUEUE_LOCK})


def tree_lock(db: Session) -> None:
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": TREE_LOCK})


def lock_jobs(db: Session, job_ids) -> None:
    for job_id in sorted(set(job_ids)):
        db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:id, 1))"), {"id": str(job_id)})


def bind_volume(db: Session, volume_id: UUID) -> None:
    from orca_server.files.volume import VolumeError
    from orca_server.models.jobs import StorageVolume

    tree_lock(db)
    binding = db.get(StorageVolume, 1)
    if binding is None:
        db.add(StorageVolume(id=volume_id))
    elif binding.id != volume_id:
        raise VolumeError(f"Database belongs to storage volume {binding.id}, connected {volume_id}")


def alembic_config(settings: Settings) -> Config:
    root = Path(__file__).resolve().parents[2]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.attributes["settings"] = settings
    return cfg


def migrate(settings: Settings) -> None:
    command.upgrade(alembic_config(settings), "head")
