from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import inspect, select

from orca_server.config import ConfigError, load_settings
from orca_server.db import alembic_config, create_db_engine
from orca_server.files.volume import format_volume
from orca_server.main import create_app
from orca_server.models.identity import User, Computer


def test_migration_and_restart(migrated, api_client):
    app = create_app(migrated)
    with api_client(app) as client:
        assert client.get("/api/v1/health/live").status_code == 200
        assert client.get("/api/v1/health/ready").status_code == 200
        with app.state.sessions.begin() as db:
            before = list(db.scalars(select(User.id).order_by(User.username)))
            computers = list(db.scalars(select(Computer.id).order_by(Computer.name)))
    app = create_app(migrated)
    with api_client(app):
        with app.state.sessions.begin() as db:
            assert list(db.scalars(select(User.id).order_by(User.username))) == before
            assert list(db.scalars(select(Computer.id).order_by(Computer.name))) == computers


def test_migration_rollback(settings):
    cfg = alembic_config(settings)
    engine = create_db_engine(settings)
    try:
        command.upgrade(cfg, "0001_identity")
        assert {"users", "sessions", "computers"} <= set(inspect(engine).get_table_names())
        command.downgrade(cfg, "base")
        assert not ({"users", "sessions", "computers"} & set(inspect(engine).get_table_names()))
        command.upgrade(cfg, "head")
    finally:
        engine.dispose()


def test_file_and_db_readiness(migrated, api_client, monkeypatch):
    app = create_app(migrated)
    with api_client(app) as client:
        root = migrated.server.file_root
        disconnected = root.rename(root.with_name("disconnected-files"))
        assert client.get("/api/v1/health/ready").status_code == 503
        root.mkdir()
        assert client.get("/api/v1/health/ready").status_code == 503
        format_volume(root)
        assert client.get("/api/v1/health/ready").status_code == 503
        root.rename(root.with_name("replacement-files"))
        disconnected.rename(root)
        assert client.get("/api/v1/health/ready").status_code == 200

        def unavailable():
            raise OSError("private connection diagnostic")

        monkeypatch.setattr(app.state.engine, "connect", unavailable)
        response = client.get("/api/v1/health/ready")
        assert response.status_code == 503
        assert "private" not in response.text
        assert client.get("/api/v1/health/live").status_code == 200


def test_restart_refuses_different_volume(migrated, api_client):
    with api_client(create_app(migrated)) as client:
        assert client.get("/api/v1/health/ready").status_code == 200
    root = migrated.server.file_root
    root.rename(root.with_name("original-files"))
    root.mkdir()
    format_volume(root)
    with api_client(create_app(migrated)) as client:
        assert client.get("/api/v1/health/live").status_code == 200
        assert client.get("/api/v1/health/ready").status_code == 503
        assert client.get("/api/v1/jobs").status_code == 503


def test_invalid_config_is_masked(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text('[server]\npublic_origin = "https://secret.invalid/path"\n')
    with pytest.raises(ConfigError) as error:
        load_settings(config)
    assert "secret.invalid" not in str(error.value)


def test_compose_origin_overrides_legacy_toml(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    config.write_text("""
        users = []
        [server]
        public_origin = "https://old.example"
        file_root = "/var/lib/orca-server/files"
        [database]
        url = "postgresql://orca@db/orca"
    """)
    monkeypatch.setenv("ORCA_HOST", "192.0.2.10")
    assert load_settings(config).server.public_origin == "https://192.0.2.10"
    monkeypatch.setenv("ORCA_ORIGIN_PORT", "18453")
    assert load_settings(config).server.public_origin == "https://192.0.2.10:18453"
    monkeypatch.delenv("ORCA_HOST")
    assert load_settings(config).server.public_origin == "https://old.example"


def test_compose_database_password_replaces_legacy_file(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    config.write_text("""
        users = []
        [server]
        public_origin = "https://orca.test"
        file_root = "/var/lib/orca-server/files"
        [database]
        host = "db"
        name = "orca"
        user = "orca"
        password_file = "/unmounted/legacy-secret"
    """)
    monkeypatch.delenv("ORCA_DATABASE_URL", raising=False)
    monkeypatch.setenv("ORCA_DB_PASSWORD", "direct-password")
    connection = load_settings(config).database.connection_url()
    assert connection.host == "db"
    assert connection.password == "direct-password"
