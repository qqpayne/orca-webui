import os
import uuid
from pathlib import Path

import psycopg
from psycopg import sql
import pytest
from sqlalchemy.engine import make_url


@pytest.fixture
def database_url():
    """An isolated, disposable database on a real test PostgreSQL instance."""
    admin_url = os.environ.get("ORCA_TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("ORCA_TEST_DATABASE_URL is required for PostgreSQL integration tests")
    url = make_url(admin_url)
    db_name = f"orca_test_{uuid.uuid4().hex}"
    dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
        try:
            yield url.set(database=db_name, drivername="postgresql+psycopg").render_as_string(hide_password=False)
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(db_name)))


@pytest.fixture
def file_root(tmp_path):
    from orca_server.files.volume import format_volume

    root = tmp_path / "files"
    root.mkdir()
    format_volume(root)
    return root


@pytest.fixture
def test_executable():
    return Path(__file__).resolve().parents[2] / "tests/fixtures/orca/fake_orca.py"


@pytest.fixture
def api_client():
    from fastapi.testclient import TestClient

    def client(app, **kwargs):
        return TestClient(app, base_url="https://orca.test", **kwargs)

    return client


@pytest.fixture
def settings(database_url, file_root):
    from orca_server.config import Settings, token_hash
    from pwdlib import PasswordHash

    password_hash = PasswordHash.recommended()
    return Settings.model_validate({
        "server": {"public_origin": "https://orca.test", "file_root": file_root},
        "database": {"url": database_url},
        "users": [
            {"username": "alice", "password_hash": password_hash.hash("alice-password")},
            {"username": "bob", "password_hash": password_hash.hash("bob-password")},
        ],
        "computers": [
            {"name": "node-one", "token_hash": token_hash("token-one")},
            {"name": "node-two", "token_hash": token_hash("token-two")},
        ],
    })


@pytest.fixture
def migrated(settings, request):
    from alembic import command
    from orca_server.db import alembic_config, create_db_engine, migrate, session_factory

    if request.node.get_closest_marker("legacy_storage"):
        from orca_server.auth.identity import sync_identities
        from orca_server.models.identity import User
        from orca_server.models.jobs import Project
        from sqlalchemy import select

        command.upgrade(alembic_config(settings), "0006_result_cursors")
        engine = create_db_engine(settings)
        try:
            with session_factory(engine).begin() as db:
                sync_identities(db, settings)
                user = db.scalar(select(User).where(User.username == "alice"))
                db.add(Project(name="Legacy upgrade fixture", created_by=user.id))
        finally:
            engine.dispose()
    migrate(settings)
    return settings
