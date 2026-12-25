from orca_server.files.recovery import read_operations
from orca_server.jobs import history
from orca_server.main import create_app
from test_draft_contract import authenticated


def test_rename_subproject_keeps_its_tree_and_rejects_invalid_changes(migrated, api_client):
    root = migrated.server.file_root
    folder = root / "projects/Lab/Series"
    run = folder / "Stage/Run"
    run.mkdir(parents=True)
    (run / "main.inp").write_bytes(b"! SP\n")
    (folder.parent / "occupied.txt").write_text("keep this file")
    with api_client(create_app(migrated)) as client:
        auth = authenticated(client)
        contents = "/api/v1/projects/contents"
        lab, = client.get("/api/v1/projects").json()["items"]
        project, = client.get("/api/v1/projects", params={"parent_id": lab["id"]}).json()["items"]
        job, = client.get("/api/v1/jobs").json()["items"]
        endpoint = f"/api/v1/projects/{project['id']}"
        revision = project["revision"]

        for rejected_name, status, code in (("occupied.txt", 409, "path_conflict"), ("other/branch", 422, "invalid_folder_name")):
            rejected = client.patch(endpoint, headers=auth, json={"name": rejected_name, "revision": revision})
            assert rejected.status_code == status
            assert rejected.json()["code"] == code
        assert (run / "main.inp").read_bytes() == b"! SP\n"
        assert (folder.parent / "occupied.txt").read_text() == "keep this file"

        renamed = client.patch(endpoint, headers=auth, json={"name": "  New Series  ", "revision": revision})
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["id"] == project["id"]
        assert renamed.json()["parent_id"] == lab["id"]
        assert renamed.json()["revision"] == revision + 1
        assert renamed.json()["relative_path"] == "Lab/New Series"
        assert not folder.exists()
        assert (folder.parent / "New Series/Stage/Run/main.inp").read_bytes() == b"! SP\n"

        page = client.get(contents, params={"parent_id": project["id"]}).json()
        assert page["folder"]["name"] == "New Series"
        detail = client.get(f"/api/v1/jobs/{job['id']}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["relative_path"] == "Lab/New Series/Stage/Run"
        assert [item["name"] for item in detail.json()["project_path"]] == ["Lab", "New Series", "Stage"]
        stale = client.patch(endpoint, headers=auth, json={"name": "Another name", "revision": revision})
        assert stale.status_code == 409
        assert stale.json()["code"] == "revision_conflict"


def test_restart_finishes_project_rename_and_updates_saved_job_path(migrated, api_client, monkeypatch):
    app = create_app(migrated)
    root = migrated.server.file_root
    run = root / "projects/Original/Run"
    run.mkdir(parents=True)
    (run / "main.inp").write_bytes(b"! SP\n")
    with api_client(app) as client:
        auth = authenticated(client)
        project, = client.get("/api/v1/projects").json()["items"]
        job, = client.get("/api/v1/jobs").json()["items"]
        job_url = f"/api/v1/jobs/{job['id']}"
        node = client.get("/api/v1/computers").json()[0]
        client.patch(job_url + "/draft", headers=auth,
                     json={"revision": job["revision"], "computer_id": node["id"]}).raise_for_status()

        def interrupt_acknowledgement(*_args):
            raise OSError("interrupted before acknowledgement")

        endpoint = f"/api/v1/projects/{project['id']}"
        with monkeypatch.context() as patch:
            patch.setattr(history, "acknowledge_move", interrupt_acknowledgement)
            response = client.patch(endpoint, headers=auth, json={"name": "Renamed", "revision": project["revision"]})
        assert response.status_code == 503, response.text
        operation, = read_operations(root, app.state.volume_id)
        assert operation.stage == "moved"

    with api_client(create_app(migrated)) as client:
        authenticated(client)
        renamed = client.get(endpoint).json()
        assert renamed["revision"] == project["revision"] + 1
        assert renamed["name"] == "Renamed"
        detail = client.get(job_url)
        assert detail.status_code == 200, detail.text
        assert detail.json()["relative_path"] == "Renamed/Run"
        assert detail.json()["computer_id"] == node["id"]
        assert not read_operations(root, app.state.volume_id)


def test_archived_items_restore_to_their_renamed_parent(migrated, api_client):
    root = migrated.server.file_root
    (root / "projects/Lab/Folder").mkdir(parents=True)
    with api_client(create_app(migrated)) as client:
        auth = authenticated(client)
        parent, = client.get("/api/v1/projects").json()["items"]
        project, = client.get("/api/v1/projects", params={"parent_id": parent["id"]}).json()["items"]
        job = client.post("/api/v1/jobs", headers=auth, json={"project_id": parent["id"], "title": "Run"})
        job.raise_for_status()

        def archive(endpoint, revision, archived):
            response = client.post(endpoint + "/archive", headers=auth, json={"revision": revision, "archived": archived})
            response.raise_for_status()
            return response.json()

        project_url = f"/api/v1/projects/{project['id']}"
        job_url = f"/api/v1/jobs/{job.json()['id']}"
        archived_project = archive(project_url, project["revision"], True)
        archived_job = archive(job_url, job.json()["revision"], True)
        refused = client.patch(project_url, headers=auth, json={"name": "Other", "revision": archived_project["revision"]})
        assert refused.status_code == 409
        assert refused.json()["code"] == "rename_unavailable"

        client.patch(f"/api/v1/projects/{parent['id']}", headers=auth,
                     json={"name": "New Lab", "revision": parent["revision"]}).raise_for_status()
        client.post("/api/v1/projects", headers=auth, json={"name": "Lab"}).raise_for_status()
        for endpoint, item, new_path in (
            (project_url, archived_project, "New Lab/Folder"), (job_url, archived_job, "New Lab/Run"),
        ):
            restored = archive(endpoint, item["revision"], False)
            assert restored["id"] == item["id"]
            assert restored["relative_path"] == new_path
            assert (root / "projects" / new_path).is_dir()
