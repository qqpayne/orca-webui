import pytest
from sqlalchemy import select

from orca_server.db import utcnow
from orca_server.models.identity import Computer
from orca_server.models.jobs import Job, Project
from orca_server.main import create_app
from test_draft_contract import authenticated


def test_project_archive_restores_the_original_subtree_and_ids(migrated, api_client):
    root = migrated.server.file_root
    folder = root / "projects/Lab/Project/Run"
    folder.mkdir(parents=True)
    (folder / "main.inp").write_bytes(b"! SP\n")
    with api_client(create_app(migrated)) as client:
        auth = authenticated(client)
        lab, = client.get("/api/v1/projects").json()["items"]
        project, = client.get("/api/v1/projects", params={"parent_id": lab["id"]}).json()["items"]
        job, = client.get("/api/v1/jobs").json()["items"]
        path = f"/api/v1/projects/{project['id']}/archive"
        response = client.post(path, headers=auth, json={"revision": project["revision"], "archived": True})
        assert response.status_code == 200, response.text
        archived = response.json()
        assert archived["archived"]
        assert not folder.exists()
        assert (root / "archive/Lab/Project/Run/main.inp").is_file()
        assert client.get(f"/api/v1/jobs/{job['id']}").json()["archived"]
        (root / "projects/Lab/Project").mkdir()
        blocked = client.post(path, headers=auth, json={"revision": archived["revision"], "archived": False})
        assert blocked.status_code == 409
        # The refreshed tree records the newly discovered conflicting directory.
        duplicate, = client.get("/api/v1/projects", params={"parent_id": lab["id"]}).json()["items"]
        assert client.request("DELETE", f"/api/v1/projects/{duplicate['id']}", headers=auth,
                             json={"revision": duplicate["revision"], "confirm": True}).status_code == 204
        restored = client.post(path, headers=auth, json={"revision": archived["revision"], "archived": False})
        assert restored.status_code == 200, restored.text
        assert restored.json()["id"] == project["id"]
        assert (folder / "main.inp").read_bytes() == b"! SP\n"


def test_queued_descendant_blocks_rename_archive_and_delete(migrated, api_client):
    folder = migrated.server.file_root / "projects/Lab/Project/Run"
    folder.mkdir(parents=True)
    (folder / "main.inp").write_bytes(b"! SP\n")
    with api_client(create_app(migrated)) as client:
        auth = authenticated(client)
        lab, = client.get("/api/v1/projects").json()["items"]
        project, = client.get("/api/v1/projects", params={"parent_id": lab["id"]}).json()["items"]
        job, = client.get("/api/v1/jobs").json()["items"]
        node = client.get("/api/v1/computers").json()[0]
        client.post(f"/api/v1/jobs/{job['id']}/submit", headers=auth,
                    json={"computer_id": node["id"], "revision": job["revision"]}).raise_for_status()
        path = f"/api/v1/projects/{project['id']}"
        renamed = client.patch(path, headers=auth, json={"revision": project["revision"], "name": "Renamed"})
        assert renamed.status_code == 409 and renamed.json()["details"]["job_id"] == job["id"]
        archived = client.post(path + "/archive", headers=auth, json={"revision": project["revision"], "archived": True})
        assert archived.status_code == 409 and archived.json()["details"]["job_id"] == job["id"]
        deleted = client.request("DELETE", path, headers=auth, json={"revision": project["revision"], "confirm": True})
        assert deleted.status_code == 409 and deleted.json()["details"]["job_id"] == job["id"]
        assert (folder / "main.inp").read_bytes() == b"! SP\n"


def test_archived_projects_keep_full_paths_and_require_original_parent(migrated, api_client):
    root = migrated.server.file_root
    with api_client(create_app(migrated)) as client:
        auth = authenticated(client)
        archived = []
        for name in ("East", "West"):
            parent = client.post("/api/v1/projects", headers=auth, json={"name": name}).json()
            child = client.post("/api/v1/projects", headers=auth,
                                json={"name": "Shared", "parent_id": parent["id"]}).json()
            url = f"/api/v1/projects/{child['id']}/archive"
            moved = client.post(url, headers=auth, json={"revision": child["revision"], "archived": True})
            assert moved.status_code == 200, moved.text
            archived.append(moved.json())
            if name == "East":
                deleted = client.request("DELETE", f"/api/v1/projects/{parent['id']}", headers=auth,
                                         json={"revision": parent["revision"], "confirm": True})
                assert deleted.status_code == 204, deleted.text
                refused = client.post(url, headers=auth, json={"revision": moved.json()["revision"], "archived": False})
                assert refused.status_code == 409, refused.text
        assert {item["relative_path"] for item in archived} == {"East/Shared", "West/Shared"}
        assert (root / "archive/East/Shared/.orca-project.json").is_file()
        assert (root / "archive/West/Shared/.orca-project.json").is_file()


def test_contents_distinguishes_archived_projects_and_physical_job_parents(migrated, api_client):
    app = create_app(migrated)
    contents = "/api/v1/projects/contents"
    with api_client(app) as client:
        auth = authenticated(client)

        def create_project(name, parent_id=None):
            response = client.post("/api/v1/projects", headers=auth, json={"name": name, "parent_id": parent_id})
            response.raise_for_status()
            return response.json()

        def move(kind, item, archived=True):
            response = client.post(f"/api/v1/{kind}/{item['id']}/archive", headers=auth,
                                   json={"revision": item["revision"], "archived": archived})
            response.raise_for_status()
            return response.json()

        east, west = create_project("East"), create_project("West")
        east_shared = create_project("Shared", east["id"])
        west_shared = create_project("Shared", west["id"])

        def draft(project):
            response = client.post("/api/v1/jobs", headers=auth, json={"project_id": project["id"], "title": "Run"})
            response.raise_for_status()
            return response.json()

        east_job = draft(east_shared)
        west_job = draft(west_shared)
        move("projects", east_shared)
        archived_job = move("jobs", west_job)

        params = {"archived": True}
        root = client.get(contents, params=params).json()
        east_archive, west_archive = root["items"]
        assert all(item["virtual"] for item in (east_archive, west_archive))
        east_page = client.get(contents, params={**params, "parent_id": east_archive["id"]}).json()
        east_folder, = east_page["items"]
        west_page = client.get(contents, params={**params, "parent_id": west_archive["id"]}).json()
        west_folder, = west_page["items"]
        assert east_folder["id"] == east_shared["id"] and not east_folder["virtual"]
        assert west_folder["id"] != west_shared["id"] and west_folder["virtual"]
        for ancestor, folder, job in ((east_archive, east_folder, east_job), (west_archive, west_folder, west_job)):
            result = client.get(contents, params={**params, "parent_id": folder["id"]}).json()
            assert result["ancestors"] == [ancestor]
            row, = result["items"]
            assert row["id"] == job["id"] and row["relative_path"] == f"{folder['relative_path']}/Run"
            detail = client.get(f"/api/v1/jobs/{job['id']}").json()
            assert detail["project_path"] == [
                {key: item[key] for key in ("id", "name", "virtual", "source")} for item in (ancestor, folder)
            ]
        restored = move("jobs", archived_job, archived=False)
        assert restored["project_id"] == west_shared["id"]
        assert restored["relative_path"] == "West/Shared/Run"


@pytest.mark.legacy_storage
def test_archived_legacy_job_appears_under_its_original_project(migrated, api_client):
    app = create_app(migrated)
    with api_client(app) as client:
        authenticated(client)
        with app.state.sessions.begin() as db:
            project = db.scalar(select(Project).where(Project.name == "Legacy upgrade fixture"))
            node = db.scalar(select(Computer).where(Computer.name == "node-one"))
            job = Job(title="Legacy finished", project_id=project.id, author_id=project.created_by,
                      state="succeeded", computer_id=node.id, main_input_path="test.inp", archived_at=utcnow())
            db.add(job)
        root = client.get("/api/v1/projects/contents", params={"archived": True}).json()
        folder, = root["items"]
        assert folder["id"] == str(project.id) and folder["source"] == "legacy"
        page = client.get("/api/v1/projects/contents", params={"archived": True, "parent_id": str(project.id)}).json()
        row, = page["items"]
        assert row["id"] == str(job.id) and row["source"] == "legacy"
        assert "relative_path" not in row
        detail = client.get(f"/api/v1/jobs/{job.id}").json()
        assert detail["project_path"] == [
            {"id": str(project.id), "name": project.name, "virtual": False, "source": "legacy"},
        ]
