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


def test_queued_descendant_blocks_archive_and_delete(migrated, api_client):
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
