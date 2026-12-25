import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from orca_server.jobs import drafts
from orca_server.main import create_app
from orca_server.models.identity import User
from orca_server.models.jobs import Job, Project
from test_draft_contract import authenticated

CONTENTS = "/api/v1/projects/contents"
FILE = "/api/v1/projects/file"


def test_updated_order_spans_pages_and_keeps_projects_and_files_in_place(migrated, api_client, monkeypatch):
    folder = migrated.server.file_root / "projects/Lab"
    (folder / "Subproject").mkdir(parents=True)
    (folder / "notes.txt").touch()
    old_time = datetime(2025, 12, 1, tzinfo=UTC)
    updated_time = old_time + timedelta(days=2)

    with api_client(create_app(migrated)) as client:
        auth = authenticated(client)
        lab, = client.get(CONTENTS).json()["items"]
        monkeypatch.setattr(drafts, "utcnow", lambda: old_time)
        for name in ("Run Alpha", "Run Bravo", "Run Zulu"):
            response = client.post("/api/v1/jobs", headers=auth, json={"project_id": lab["id"], "title": name})
            response.raise_for_status()
        zulu = response.json()
        monkeypatch.setattr(drafts, "utcnow", lambda: updated_time)
        response = client.patch(f"/api/v1/jobs/{zulu['id']}/draft", headers=auth,
                                json={"revision": zulu["revision"], "main_input_path": None})
        response.raise_for_status()

        params = {"parent_id": lab["id"], "limit": 2}
        newest = client.get(CONTENTS, params={**params, "sort": "updated_desc"}).json()
        assert [row["name"] for row in newest["items"]] == ["Subproject", "Run Zulu"]
        assert newest["items"][1]["updated_at"] == response.json()["updated_at"]
        assert datetime.fromisoformat(newest["items"][1]["updated_at"]) == updated_time
        cursor = newest["next_cursor"]
        second = client.get(CONTENTS, params={**params, "sort": "updated_desc", "cursor": cursor}).json()
        assert [row["name"] for row in second["items"]] == ["Run Alpha", "Run Bravo"]
        assert all(datetime.fromisoformat(row["updated_at"]) == old_time for row in second["items"])
        third = client.get(CONTENTS, params={**params, "sort": "updated_desc", "cursor": second["next_cursor"]}).json()
        assert [row["name"] for row in third["items"]] == ["notes.txt"]
        oldest = {**params, "sort": "updated_asc", "search": "rUn", "limit": 1}
        first = client.get(CONTENTS, params=oldest).json()
        second = client.get(CONTENTS, params={**oldest, "cursor": first["next_cursor"]}).json()
        third = client.get(CONTENTS, params={**oldest, "cursor": second["next_cursor"]}).json()
        assert [page["items"][0]["name"] for page in (first, second, third)] == ["Run Alpha", "Run Bravo", "Run Zulu"]
        assert third["next_cursor"] is None
        assert client.get(CONTENTS, params={**params, "sort": "updated_asc", "cursor": cursor}).status_code == 422


def test_mixed_contents_uses_physical_folders_and_filters_before_paging(migrated, api_client):
    folder = migrated.server.file_root / "projects/Lab/Series"
    (folder / "empty").mkdir(parents=True)
    (folder / "Calculation").mkdir()
    (folder / "Calculation/main.inp").write_text("! SP\n")
    (folder / "b.txt").touch()
    (folder / "a.txt").touch()
    with api_client(create_app(migrated)) as client:
        auth = authenticated(client)
        root = client.get(CONTENTS).json()
        assert root["folder"] is None and root["ancestors"] == [] and not root["archived"]
        lab, = root["items"]
        assert (lab["job_count"], lab["subproject_count"]) == (0, 1)
        series, = client.get(CONTENTS, params={"parent_id": lab["id"], "search": "series", "limit": 1}).json()["items"]
        assert (series["job_count"], series["subproject_count"]) == (1, 1)
        draft = client.post("/api/v1/jobs", headers=auth, json={
            "project_id": series["id"], "title": "Draft",
        }).json()
        params = {"parent_id": series["id"], "limit": 2}
        first = client.get(CONTENTS, params=params).json()
        assert first["folder"] == {**series, "job_count": 2} and first["ancestors"] == [lab]
        assert [(row["kind"], row["name"]) for row in first["items"]] == [
            ("project", "empty"), ("job", "Calculation"),
        ]
        empty = client.get(CONTENTS, params={"parent_id": first["items"][0]["id"]}).json()
        assert not empty["has_children"] and empty["items"] == []
        assert (empty["folder"]["job_count"], empty["folder"]["subproject_count"]) == (0, 0)
        cursor = first["next_cursor"]
        second = client.get(CONTENTS, params={**params, "cursor": cursor}).json()
        assert [(row["kind"], row["name"]) for row in second["items"]] == [("job", "Draft"), ("file", "a.txt")]
        assert second["items"][0]["state"] == "draft" and second["items"][0]["id"] == draft["id"]
        last = client.get(CONTENTS, params={**params, "cursor": second["next_cursor"]}).json()
        assert last["next_cursor"] is None and [row["name"] for row in last["items"]] == ["b.txt"]
        matched = client.get(CONTENTS, params={**params, "search": "dRaFt"}).json()
        assert [row["id"] for row in matched["items"]] == [draft["id"]]
        missing = client.get(CONTENTS, params={**params, "search": "absent"}).json()
        assert missing["has_children"] and missing["items"] == []
        for query in ({"search": "draft"}, {"archived": True}, {"parent_id": lab["id"]}):
            assert client.get(CONTENTS, params={**params, **query, "cursor": cursor}).status_code == 422
        for query in ({"limit": 0}, {"limit": 201}, {"cursor": "bad"}):
            assert client.get(CONTENTS, params=query).status_code == 422


def test_project_file_checks_type_and_opens_before_returning_attachment(migrated, api_client):
    folder = migrated.server.file_root / "projects/Lab"
    folder.mkdir()
    name = "условия опыта.txt"
    payload = b"binary\x00data"
    (folder / name).write_bytes(payload)
    (folder / "gone").touch()
    (folder / ".stignore").touch()
    (folder / "link").symlink_to(folder / name)
    (folder / "original").touch()
    os.link(folder / "original", folder / "hardlink")
    os.mkfifo(folder / "fifo")
    with api_client(create_app(migrated)) as client:
        authenticated(client)
        lab, = client.get(CONTENTS).json()["items"]
        params = {"parent_id": lab["id"]}
        assert [row["name"] for row in client.get(CONTENTS, params=params).json()["items"]] == ["gone", name]
        response = client.get(FILE, params={**params, "name": name})
        assert response.content == payload
        assert response.headers["content-disposition"].lower().startswith("attachment; filename*=utf-8''%d1")
        (folder / "gone").unlink()
        assert client.get(FILE, params={**params, "name": "gone"}).status_code == 404
        for excluded in ("link", "hardlink", "fifo"):
            response = client.get(FILE, params={**params, "name": excluded})
            assert response.status_code == 409
            assert response.json()["details"]["relative_path"] == "Lab"
        for invalid in (".stignore", "../outside", "nested/file"):
            assert client.get(FILE, params={**params, "name": invalid}).status_code == 422
        assert client.get(CONTENTS, params={"parent_id": str(uuid4())}).status_code == 404
        assert client.get(CONTENTS, params={**params, "archived": True}).status_code == 404
        (folder / ".orca-project.json").write_text("broken")
        refused = client.get(CONTENTS, params=params)
        assert refused.status_code == 409
        assert refused.json()["details"]["relative_path"] == "Lab"
        assert refused.json()["details"]["reason"]
        (folder.parent.parent / ".orca-store.json").unlink()
        assert client.get(CONTENTS).status_code == 503


@pytest.mark.legacy_storage
def test_compatibility_rows_use_index_priority(migrated, api_client):
    app = create_app(migrated)
    with api_client(app) as client:
        auth = authenticated(client)
        current = client.post("/api/v1/projects", headers=auth, json={"name": "Filesystem"}).json()
        with app.state.sessions.begin() as db:
            user = db.scalar(select(User).where(User.username == "alice"))
            old = db.scalar(select(Project).where(Project.name == "Legacy upgrade fixture"))
            db.add(Project(id=current["id"], name="Shadow", created_by=user.id))
            db.flush()
            db.add(Job(project_id=old.id, title="Legacy run", author_id=user.id))
            db.add(Job(project_id=current["id"], title="Legacy run in filesystem project", author_id=user.id))
        root = client.get(CONTENTS).json()["items"]
        assert [(row["name"], row["source"]) for row in root] == [
            ("Filesystem", "filesystem"), ("Legacy upgrade fixture", "legacy"),
        ]
        assert [(row["job_count"], row["subproject_count"]) for row in root] == [(1, 0), (1, 0)]
        jobs = client.get(CONTENTS, params={"parent_id": root[1]["id"]}).json()["items"]
        assert [(row["name"], row["source"]) for row in jobs] == [("Legacy run", "legacy")]
        assert datetime.fromisoformat(jobs[0]["updated_at"]).tzinfo is not None
        (migrated.server.file_root / "projects/Filesystem/.orca-project.json").write_text("broken")
        assert client.get(CONTENTS, params={"parent_id": current["id"]}).status_code == 409


def test_folder_refresh_waiting_for_tree_lock_does_not_resurrect_deleted_path(migrated, api_client, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from orca_server.files import tree

    read_waiting = Event()
    deletion_finished = Event()
    lock_tree = tree.tree_lock

    def pause_first_refresh(db):
        if not read_waiting.is_set():
            read_waiting.set()
            assert deletion_finished.wait(5)
        lock_tree(db)

    with api_client(create_app(migrated)) as client:
        auth = authenticated(client)
        response = client.post("/api/v1/projects", headers=auth, json={"name": "Lab"})
        response.raise_for_status()
        project = response.json()
        response = client.post("/api/v1/jobs", headers=auth, json={"project_id": project["id"], "title": "Draft"})
        response.raise_for_status()
        job = response.json()
        job_url = f"/api/v1/jobs/{job['id']}"
        monkeypatch.setattr(tree, "tree_lock", pause_first_refresh)
        with ThreadPoolExecutor(max_workers=1) as pool:
            read = pool.submit(client.get, CONTENTS, params={"parent_id": project["id"]})
            try:
                assert read_waiting.wait(5)
                response = client.request("DELETE", job_url, headers=auth, json={
                    "revision": job["revision"], "confirm": True,
                })
                assert response.status_code == 204, response.text
            finally:
                deletion_finished.set()
            page = read.result(timeout=5)
        assert page.json()["items"] == []
        after = client.get(job_url)
        assert after.status_code == 404, after.text
