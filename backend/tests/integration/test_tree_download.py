import asyncio
from errno import ENOSPC
from io import BytesIO
from zipfile import ZipFile

import pytest

from orca_server.api.projects import TreeDownloadResponse
from orca_server.files import download
from orca_server.main import create_app
from test_draft_contract import authenticated


def test_project_zip_contains_relative_paths_empty_directories_and_metadata(migrated, api_client):
    folder = migrated.server.file_root / "projects/Lab/Run"
    (folder / "empty").mkdir(parents=True)
    (folder / "main.inp").write_bytes(b"! SP\n")
    with api_client(create_app(migrated)) as client:
        authenticated(client)
        project, = client.get("/api/v1/projects").json()["items"]
        url = f"/api/v1/projects/{project['id']}/download"
        result = client.get(url)
        assert result.status_code == 200, result.text
        assert result.headers["content-type"] == "application/zip"
        assert result.headers["content-disposition"].startswith("attachment")
        with ZipFile(BytesIO(result.content)) as archive:
            assert archive.testzip() is None
            assert archive.read("Lab/Run/main.inp") == b"! SP\n"
            assert archive.getinfo("Lab/Run/main.inp").extract_version >= 45
            assert archive.getinfo("Lab/Run/empty/").is_dir()
            assert "Lab/Run/.orca-job.json" in archive.namelist()
        (folder / "unsafe.inp").symlink_to(folder / "main.inp")
        failure = client.get(url)
        assert failure.status_code == 503
        assert failure.json()["code"] == "download_unavailable"


def test_download_log_stops_at_confirmed_prefix(tmp_path):
    source = "projects/Lab/Calculation"
    relative = "attempts/001/logs/stdout.log"
    log = tmp_path / source / relative
    log.parent.mkdir(parents=True)
    log.write_bytes(b"confirmed\nuncommitted tail\n")
    (log.parents[3] / ".stfolder").mkdir()
    zip_path = download.prepare_download(tmp_path, source, {f"{source}/{relative}": len(b"confirmed\n")})
    try:
        with ZipFile(zip_path) as archive:
            assert archive.read(f"Calculation/{relative}") == b"confirmed\n"
            assert "Calculation/.stfolder/" not in archive.namelist()
    finally:
        zip_path.unlink()


def test_download_fails_before_response_on_space_or_inventory_change(migrated, api_client, monkeypatch):
    folder = migrated.server.file_root / "projects/Lab/Calculation"
    folder.mkdir(parents=True)
    (folder / "main.inp").write_bytes(b"! SP\n")
    with api_client(create_app(migrated)) as client:
        assert client.get("/api/v1/projects").status_code == 401
        authenticated(client)
        project, = client.get("/api/v1/projects").json()["items"]
        url = f"/api/v1/projects/{project['id']}/download"

        def no_space(**_kwargs):
            raise OSError(ENOSPC, "Injected disk exhaustion")

        with monkeypatch.context() as unavailable_disk:
            unavailable_disk.setattr(download, "NamedTemporaryFile", no_space)
            failure = client.get(url)
        assert failure.status_code == 503
        assert failure.json()["code"] == "download_unavailable"

        open_regular = download.open_regular

        def add_unexpected_file(root, path):
            (folder / "late.txt").touch()
            return open_regular(root, path)

        monkeypatch.setattr(download, "open_regular", add_unexpected_file)
        failure = client.get(url)
        assert failure.status_code == 503
        assert failure.json()["code"] == "download_unavailable"


def test_temporary_download_is_removed_when_the_client_disconnects(tmp_path):
    path = tmp_path / "snapshot.zip"
    path.write_bytes(b"prepared ZIP")
    response = TreeDownloadResponse(path)

    async def disconnected(_message):
        raise BrokenPipeError()

    scope = {"type": "http", "asgi": {"spec_version": "2.4"}, "method": "GET", "headers": []}
    with pytest.raises(BrokenPipeError):
        asyncio.run(response(scope, None, disconnected))
    assert not path.exists()
