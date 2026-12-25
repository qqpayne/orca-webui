from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError

from orca_server.db import alembic_config, create_db_engine, session_factory
from orca_server.models.attempts import Attempt, Reservation
from orca_server.models.identity import Computer, User
from orca_server.models.jobs import Job, Manifest, Project, QueueEntry, StorageVolume


def test_upgrade_preserves_identities_and_enforces_reservations(settings):
    config = alembic_config(settings)
    command.upgrade(config, "0001_identity")
    engine = create_db_engine(settings)
    sessions = session_factory(engine)
    try:
        with sessions.begin() as db:
            db.add_all(User(username=user.username, password_hash=user.password_hash.get_secret_value())
                       for user in settings.users)
            for computer in settings.computers:
                # Seed revision 0001 using its columns, independently of the current ORM.
                db.execute(
                    text("INSERT INTO computers (id, name, token_hash) VALUES (:id, :name, :token_hash)"),
                    {"id": uuid4(), "name": computer.name, "token_hash": computer.token_hash.get_secret_value()},
                )
            user_ids = list(db.scalars(select(User.id).order_by(User.username)))
            computer_ids = list(db.scalars(select(Computer.id).order_by(Computer.name)))
        command.upgrade(config, "0006_result_cursors")
        with sessions.begin() as db:
            assert list(db.scalars(select(User.id).order_by(User.username))) == user_ids
            assert list(db.scalars(select(Computer.id).order_by(Computer.name))) == computer_ids
            project = Project(name="Study", created_by=user_ids[0])
            db.add(project)
            db.flush()
            jobs = []
            for i in range(2):
                job = Job(project_id=project.id, author_id=user_ids[0], title=f"Job {i}", state="draft")
                db.add(job)
                db.flush()
                manifest = Manifest(kind="prepared", job_id=job.id)
                db.add(manifest)
                db.flush()
                jobs.append((job.id, manifest.id))
            db.add(Attempt(job_id=jobs[0][0], prepared_manifest_id=jobs[0][1], number=1,
                           computer_id=computer_ids[0], installation_id=uuid4(), state="reserved"))
        with pytest.raises(IntegrityError), sessions.begin() as db:
            db.add(Attempt(job_id=jobs[1][0], prepared_manifest_id=jobs[1][1], number=1,
                           computer_id=computer_ids[0], installation_id=uuid4(), state="reserved"))
        with pytest.raises(IntegrityError), sessions.begin() as db:
            db.add(Attempt(job_id=jobs[0][0], prepared_manifest_id=jobs[0][1], number=2,
                           computer_id=computer_ids[1], installation_id=uuid4(), state="reserved"))
        command.upgrade(config, "head")
        # Validate the deferred FK/queue constraints in the preserved legacy schema.
        schema = inspect(engine)
        assert {"fk_job_draft_manifest", "fk_job_frozen_manifest", "fk_job_prepared_manifest", "fk_job_latest_attempt"} <= {
            item["name"] for item in schema.get_foreign_keys("jobs")
        }
        with sessions.begin() as db:
            assert db.execute(text("SELECT condeferrable FROM pg_constraint WHERE conname = 'job_queue_position_unique'")).scalar_one()
        command.downgrade(config, "0001_identity")
        with sessions.begin() as db:
            assert list(db.scalars(select(User.id).order_by(User.username))) == user_ids
    finally:
        engine.dispose()


def test_filesystem_coordination_uses_stable_ids_without_calculation_rows(migrated, api_client):
    from orca_server.main import create_app

    app = create_app(migrated)
    with api_client(app):
        sessions = app.state.sessions
        job_id, attempt_id, installation_id, manifest_id = (uuid4() for _ in range(4))
        with sessions.begin() as db:
            volume = db.get(StorageVolume, 1).id
            computer = db.scalar(select(Computer.id).where(Computer.name == "node-one"))
            db.add(QueueEntry(job_id=job_id, volume_id=volume, computer_id=computer, position=1,
                              last_path="projects/study/job"))
            db.add(Reservation(attempt_id=attempt_id, job_id=job_id, volume_id=volume, computer_id=computer,
                               installation_id=installation_id, manifest_id=manifest_id,
                               last_path="projects/study/job/attempts/001"))
        with sessions.begin() as db:
            schema = inspect(db.connection())
            assert not schema.has_table("jobs")
            assert not schema.has_table("attempts")
            assert not schema.has_table("file_blobs")
            assert db.get(Reservation, attempt_id).manifest_id == manifest_id
        with pytest.raises(IntegrityError), sessions.begin() as db:
            db.add(Reservation(attempt_id=uuid4(), job_id=uuid4(), volume_id=volume, computer_id=computer,
                               installation_id=installation_id, manifest_id=manifest_id,
                               last_path="projects/study/job-2/attempts/001"))
