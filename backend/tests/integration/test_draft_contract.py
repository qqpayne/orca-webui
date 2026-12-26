from hashlib import sha256
from uuid import uuid4

import pytest

from orca_server.main import create_app
from orca_server.models.identity import Computer
from sqlalchemy import select


def authenticated(client):
    origin = {"Origin": "https://orca.test"}
    result = client.post("/api/v1/session", json={"username": "alice", "password": "alice-password"}, headers=origin)
    assert result.status_code == 200
    return {**origin, "X-CSRF-Token": result.json()["csrf_token"]}


def create_draft(client, headers, *, legacy=False):
    if legacy:
        from fastapi.encoders import jsonable_encoder
        from orca_server.jobs.drafts import create_job, job_info
        from orca_server.models.identity import User
        from orca_server.models.jobs import Project

        with client.app.state.sessions.begin() as db:
            user = db.scalar(select(User).where(User.username == "alice"))
            project = Project(name=f"Legacy study {uuid4()}", created_by=user.id)
            db.add(project)
            db.flush()
            return jsonable_encoder(job_info(db, create_job(db, user, project.id, "Single point")))
    project = client.post("/api/v1/projects", headers=headers, json={"name": f"Study {uuid4()}", "description": "SCF"})
    assert project.status_code == 201, project.text
    job = client.post("/api/v1/jobs", headers=headers, json={"project_id": project.json()["id"], "title": "Single point"})
    assert job.status_code == 201, job.text
    return job.json()


def begin(client, headers, job, path, data):
    base = f"/api/v1/jobs/{job['id']}/input/transfers"
    result = client.post(base, headers=headers, json={
        "client_transfer_id": str(uuid4()), "revision": job["revision"], "relative_path": path,
        "size_bytes": len(data), "sha256": sha256(data).hexdigest(),
    })
    assert result.status_code == 201, result.text
    return base + "/" + result.json()["transfer_id"]


def chunk(client, headers, url, data, offset):
    return client.put(url + "/chunks", headers={
        **headers, "Content-Type": "application/octet-stream", "Upload-Offset": str(offset),
        "X-Chunk-SHA256": sha256(data).hexdigest(),
    }, content=data)


def test_known_calculation_reports_damaged_metadata(migrated, api_client):
    with api_client(create_app(migrated)) as client:
        headers = authenticated(client)
        job = create_draft(client, headers)
        metadata = migrated.server.file_root / "projects" / job["relative_path"] / ".orca-job.json"
        original = metadata.read_bytes()
        metadata.write_text("{")
        url = f"/api/v1/jobs/{job['id']}"
        response = client.get(url)
        assert response.status_code == 409, response.text
        assert job["relative_path"] in response.json()["message"]
        metadata.write_bytes(original)
        assert client.get(url).json()["id"] == job["id"]


def test_draft_resume_publish_submit(migrated, api_client):
    app = create_app(migrated)
    with api_client(app) as client:
        headers = authenticated(client)
        job = create_draft(client, headers)
        data = b"! SP\n* xyz 0 1\nH 0 0 0\n*\n"
        transfer = begin(client, headers, job, "main.inp", data)
        assert chunk(client, headers, transfer, data[:5], 0).json()["committed_offset"] == 5
        assert chunk(client, headers, transfer, data[:5], 0).json()["committed_offset"] == 5
        assert chunk(client, headers, transfer, b"bad", 9).status_code == 409
        base = f"/api/v1/jobs/{job['id']}"
        assert len(client.get(base + "/input").json()["pending_transfers"]) == 1
        assert client.get(transfer).json()["committed_offset"] == 5
        with app.state.sessions.begin() as db:
            computer_id = str(db.scalar(select(Computer.id)))
        assert client.post(base + "/submit", headers=headers, json={"revision": job["revision"], "computer_id": computer_id}).status_code == 409
        assert chunk(client, headers, transfer, data[5:], 5).status_code == 200
        complete = client.post(transfer + "/complete", headers=headers, json={"revision": job["revision"]})
        assert complete.status_code == 200, complete.text
        entry = complete.json()["entry"]
        revision = complete.json()["revision"]
        assert client.post(transfer + "/complete", headers=headers, json={"revision": job["revision"]}).json() == complete.json()
        assert client.get(base + "/input/files/" + entry["id"]).content == data
        assert client.patch(base + "/draft", headers=headers, json={"revision": job["revision"], "main_input_path": "main.inp"}).status_code == 409
        patched = client.patch(base + "/draft", headers=headers, json={"revision": revision, "main_input_path": "main.inp", "computer_id": computer_id})
        assert patched.status_code == 200, patched.text
        submitted = client.post(base + "/submit", headers=headers, json={"revision": patched.json()["revision"], "computer_id": computer_id})
        assert submitted.status_code == 200, submitted.text
        assert submitted.json()["state"] == "queued"
        assert client.patch(base + "/draft", headers=headers, json={"revision": submitted.json()["revision"], "title": "late"}).status_code == 409


def test_abandon_and_unsafe_path(migrated, api_client):
    with api_client(create_app(migrated)) as client:
        headers = authenticated(client)
        job = create_draft(client, headers)
        base = f"/api/v1/jobs/{job['id']}/input/transfers"
        data = b"input"
        invalid = client.post(base, headers=headers, json={
            "client_transfer_id": str(uuid4()), "revision": job["revision"], "relative_path": "../escape",
            "size_bytes": len(data), "sha256": sha256(data).hexdigest(),
        })
        assert invalid.status_code in (403, 422)
        transfer = begin(client, headers, job, "one.inp", data)
        response = client.request("DELETE", transfer, headers=headers, json={"revision": job["revision"], "confirm": True})
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "abandoned"
        assert chunk(client, headers, transfer, data, 0).status_code == 409
        assert client.post(transfer + "/complete", headers=headers, json={"revision": response.json()["revision"]}).status_code == 409


def test_concurrent_publish_and_abandon(migrated, api_client):
    from concurrent.futures import ThreadPoolExecutor

    with api_client(create_app(migrated)) as client:
        headers = authenticated(client)
        job = create_draft(client, headers)
        transfer = begin(client, headers, job, "job.inp", b"input")
        assert chunk(client, headers, transfer, b"input", 0).status_code == 200
        with ThreadPoolExecutor(max_workers=2) as pool:
            publishing = pool.submit(client.post, transfer + "/complete", headers=headers, json={"revision": job["revision"]})
            abandoning = pool.submit(client.request, "DELETE", transfer, headers=headers, json={"revision": job["revision"], "confirm": True})
            outcomes = [publishing.result(), abandoning.result()]
        assert sorted(response.status_code for response in outcomes) == [200, 409]
        info = client.get(f"/api/v1/jobs/{job['id']}/input").json()
        assert info["pending_transfers"] == []
        assert len(info["uploaded_entries"]) == (1 if outcomes[0].status_code == 200 else 0)


def test_submit_missing_reference_and_checksum_conflict(migrated, api_client):
    app = create_app(migrated)
    with api_client(app) as client:
        headers = authenticated(client)
        job = create_draft(client, headers)
        data = b"! SP\n* xyzfile 0 1 missing.xyz\n"
        transfer = begin(client, headers, job, "main.inp", data)
        invalid = client.put(transfer + "/chunks", headers={
            **headers, "Content-Type": "application/octet-stream", "Upload-Offset": "0",
            "X-Chunk-SHA256": "0" * 64,
        }, content=data)
        assert invalid.status_code == 409
        assert invalid.json()["details"]["committed_offset"] == 0
        assert chunk(client, headers, transfer, data, 0).status_code == 200
        result = client.post(transfer + "/complete", headers=headers, json={"revision": job["revision"]})
        assert result.status_code == 200
        with app.state.sessions.begin() as db:
            computer_id = str(db.scalar(select(Computer.id)))
        base = f"/api/v1/jobs/{job['id']}"
        result = client.patch(base + "/draft", headers=headers, json={"revision": result.json()["revision"], "main_input_path": "main.inp"})
        result = client.post(base + "/submit", headers=headers, json={"revision": result.json()["revision"], "computer_id": computer_id})
        assert result.status_code == 422
        assert result.json()["code"] == "missing_input_reference"
        assert client.get(base).json()["state"] == "draft"


def test_nested_project_api_refreshes_the_filesystem_tree(migrated, api_client):
    with api_client(create_app(migrated)) as client:
        headers = authenticated(client)
        root = client.post("/api/v1/projects", headers=headers, json={"name": "Study"}).json()
        response = client.post("/api/v1/projects", headers=headers, json={"name": "Series", "parent_id": root["id"]})
        assert response.status_code == 201
        child = response.json()
        assert child["parent_id"] == root["id"]
        assert child["relative_path"] == "Study/Series"
        assert child["revision"] == 0
        assert client.post("/api/v1/projects", headers=headers, json={"name": "Series", "parent_id": root["id"]}).status_code == 409
        assert (migrated.server.file_root / "projects/Study/Series/.orca-project.json").is_file()
        (migrated.server.file_root / "projects/Study/External").mkdir()
        children = client.get("/api/v1/projects", params={"parent_id": root["id"]}).json()["items"]
        assert {item["name"] for item in children} == {"Series", "External"}
        assert [item["id"] for item in client.get("/api/v1/projects").json()["items"]] == [root["id"]]
    with api_client(create_app(migrated)) as client:
        authenticated(client)
        assert client.get(f"/api/v1/projects/{child['id']}").json() == child


def test_filesystem_upload_resume_and_selection_are_persisted(migrated, api_client):
    root = migrated.server.file_root / "projects/Existing"
    root.mkdir()
    (root / "first.inp").write_bytes(b"! SP\n")
    data = b"! OPT\n"
    with api_client(create_app(migrated)) as client:
        headers = authenticated(client)
        job, = client.get("/api/v1/jobs").json()["items"]
        upload = begin(client, headers, job, "main.inp", data)
        assert chunk(client, headers, upload, data[:3], 0).json()["committed_offset"] == 3
        assert not (root / "main.inp").exists()
    with api_client(create_app(migrated)) as client:
        headers = authenticated(client)
        assert client.get(upload).json()["committed_offset"] == 3
        assert chunk(client, headers, upload, data[3:], 3).json()["committed_offset"] == len(data)
        complete = client.post(upload + "/complete", headers=headers, json={"revision": job["revision"]})
        assert complete.status_code == 200, complete.text
        assert client.post(upload + "/complete", headers=headers, json={"revision": job["revision"]}).json() == complete.json()
        base = f"/api/v1/jobs/{job['id']}"
        assert client.get(base + "/input/files", params={"relative_path": "main.inp"}).content == data
        edited = client.patch(base + "/draft", headers=headers, json={
            "revision": complete.json()["revision"], "main_input_path": "main.inp",
        })
        assert edited.status_code == 200, edited.text
        assert edited.json()["main_input_path"] == "main.inp"


def test_upload_publication_and_draft_rename_preserve_both_operations(migrated, api_client):
    from concurrent.futures import ThreadPoolExecutor

    with api_client(create_app(migrated)) as client:
        headers = authenticated(client)
        job = create_draft(client, headers)
        content = b"! SP\n"
        upload = begin(client, headers, job, "main.inp", content)
        assert chunk(client, headers, upload, content, 0).status_code == 200
        path = f"/api/v1/jobs/{job['id']}"
        edit = {"revision": job["revision"], "title": "Renamed"}
        with ThreadPoolExecutor(max_workers=2) as pool:
            rename = pool.submit(client.patch, path + "/draft", headers=headers, json=edit)
            publish = pool.submit(client.post, upload + "/complete", headers=headers, json={"revision": job["revision"]})
            renamed, published = rename.result(), publish.result()
        assert published.status_code == 200, published.text
        if renamed.status_code == 409:
            current = client.get(path).json()
            renamed = client.patch(path + "/draft", headers=headers, json={**edit, "revision": current["revision"]})
        assert renamed.status_code == 200, renamed.text
        updated = client.get(path).json()
        assert updated["title"] == "Renamed"
        assert (migrated.server.file_root / "projects" / updated["relative_path"] / "main.inp").read_bytes() == content
        assert client.get(path + "/input/files", params={"relative_path": "main.inp"}).content == content


def test_input_path_mutation_checks_revision_and_preserves_a_fixed_input(migrated, api_client):
    with api_client(create_app(migrated)) as client:
        headers = authenticated(client)
        job = create_draft(client, headers)
        transfer = begin(client, headers, job, "main.inp", b"! SP\n")
        assert chunk(client, headers, transfer, b"! SP\n", 0).status_code == 200
        published = client.post(transfer + "/complete", headers=headers, json={"revision": job["revision"]}).json()
        base = f"/api/v1/jobs/{job['id']}"
        selected = client.patch(base + "/draft", headers=headers, json={
            "revision": published["revision"], "main_input_path": "main.inp",
        }).json()
        path = base + "/input/files"
        move = {"relative_path": "main.inp", "new_relative_path": "new.inp", "revision": selected["revision"]}
        assert client.patch(path, json=move).status_code == 403
        assert client.patch(path, headers=headers, json={**move, "revision": 0}).status_code == 409
        moved = client.patch(path, headers=headers, json=move)
        assert moved.status_code == 200, moved.text
        assert client.get(path, params={"relative_path": "main.inp"}).status_code == 404
        assert client.get(path, params={"relative_path": "new.inp"}).content == b"! SP\n"
        assert client.get(base).json()["main_input_path"] == "new.inp"
        node = client.get("/api/v1/computers").json()[0]
        queued = client.post(base + "/submit", headers=headers, json={"computer_id": node["id"], "revision": moved.json()["revision"]})
        assert queued.status_code == 200, queued.text
        assert client.patch(path, headers=headers, json={**move, "relative_path": "new.inp",
                             "new_relative_path": "late.inp", "revision": queued.json()["revision"]}).status_code == 409
        assert client.get(path, params={"relative_path": "new.inp"}).content == b"! SP\n"


def test_nested_input_paths_are_rejected_on_every_creation_route(migrated, api_client):
    with api_client(create_app(migrated)) as client:
        headers = authenticated(client)
        data = b"! SP\n"
        job = create_draft(client, headers)
        rejected = client.post(f"/api/v1/jobs/{job['id']}/input/transfers", headers=headers, json={
            "client_transfer_id": str(uuid4()), "revision": job["revision"], "relative_path": "folder/main.inp",
            "size_bytes": len(data), "sha256": sha256(data).hexdigest(),
        })
        assert rejected.status_code == 422, rejected.text

        job = create_draft(client, headers)
        transfer = begin(client, headers, job, "main.inp", data)
        assert chunk(client, headers, transfer, data, 0).status_code == 200
        published = client.post(transfer + "/complete", headers=headers, json={"revision": job["revision"]}).json()
        base = f"/api/v1/jobs/{job['id']}"
        nested_move = client.patch(base + "/input/files", headers=headers, json={
            "relative_path": "main.inp", "new_relative_path": "folder/new.inp", "revision": published["revision"],
        })
        assert nested_move.status_code == 422, nested_move.text
        assert client.get(base + "/input").json()["uploaded_entries"][0]["relative_path"] == "main.inp"


@pytest.mark.legacy_storage
def test_nested_input_paths_are_rejected_for_legacy_drafts(migrated, api_client):
    with api_client(create_app(migrated)) as client:
        headers = authenticated(client)
        job = create_draft(client, headers, legacy=True)
        data = b"! SP\n"
        rejected = client.post(f"/api/v1/jobs/{job['id']}/input/transfers", headers=headers, json={
            "client_transfer_id": str(uuid4()), "revision": job["revision"], "relative_path": "folder/main.inp",
            "size_bytes": len(data), "sha256": sha256(data).hexdigest(),
        })
        assert rejected.status_code == 422, rejected.text
