from datetime import datetime, timedelta, timezone
from uuid import UUID
import pytest

from orca_server.main import create_app
from orca_server.models.jobs import JOB_STATES, WAITING_STATES, Job
from test_draft_contract import authenticated, create_draft


@pytest.mark.legacy_storage
def test_creation_sort_keeps_stable_pages_with_ties_and_deleted_cursor(migrated, api_client):
    app = create_app(migrated)
    with api_client(app) as client:
        example = create_draft(client, authenticated(client), legacy=True)
        when = datetime(2026, 12, 25, tzinfo=timezone.utc)
        oldest, earlier_tie, later_tie, newest = (UUID(int=value) for value in (4, 2, 3, 1))
        with app.state.sessions.begin() as db:
            original = db.get(Job, UUID(example["id"]))
            for job_id, created_at in (
                (oldest, when), (earlier_tie, when + timedelta(seconds=1)),
                (later_tie, when + timedelta(seconds=1)), (newest, when + timedelta(seconds=2)),
            ):
                db.add(Job(id=job_id, author_id=original.author_id, project_id=original.project_id,
                           title="Sort fixture", created_at=created_at))

        def page(**params):
            response = client.get("/api/v1/jobs", params={"search": "Sort fixture", "limit": 2, **params})
            response.raise_for_status()
            data = response.json()
            return [UUID(item["id"]) for item in data["items"]], data["next_cursor"]

        assert page() == ([newest, earlier_tie], str(earlier_tie))
        assert page(cursor=str(earlier_tie)) == ([later_tie, oldest], None)
        ascending, cursor = page(sort="created_asc")
        assert ascending == [oldest, earlier_tie]
        assert page(sort="created_asc", cursor=cursor) == ([later_tie, newest], None)

        descending, cursor = page(sort="created_desc")
        assert descending == [newest, later_tie]
        with app.state.sessions.begin() as db:
            db.delete(db.get(Job, later_tie))
        assert page(sort="created_desc", cursor=cursor) == ([earlier_tie, oldest], None)

        invalid = client.get("/api/v1/jobs", params={"sort": "created_desc", "cursor": str(newest)})
        assert invalid.status_code == 422


@pytest.mark.legacy_storage
def test_state_filter_matches_a_group_within_the_selected_view(migrated, api_client):
    app = create_app(migrated)
    with api_client(app) as client:
        example = create_draft(client, authenticated(client), legacy=True)
        computer_id = UUID(client.get("/api/v1/computers").json()[0]["id"])
        with app.state.sessions.begin() as db:
            original = db.get(Job, UUID(example["id"]))
            for position, state in enumerate(JOB_STATES, 1):
                db.add(Job(author_id=original.author_id, project_id=original.project_id, title="State fixture",
                           state=state, computer_id=computer_id, main_input_path="main.inp",
                           queue_position=position if state in WAITING_STATES else None))

        def matching_states(state, view="all"):
            response = client.get("/api/v1/jobs", params={"state": state, "view": view, "search": "State fixture"})
            response.raise_for_status()
            return {item["state"] for item in response.json()["items"]}

        assert matching_states("preparing,running,transferring_results") == {"preparing", "running", "transferring_results"}
        assert matching_states("preparing,running,transferring_results", view="queue") == set()
        assert matching_states("queued,waiting_dependency", view="queue") == {"queued", "waiting_dependency"}
        for state in ("draft", "blocked", "succeeded", "failed", "interrupted", "cancelled"):
            assert matching_states(state) == {state}


def test_discovered_calculation_exposes_inputs_and_stable_uuid(migrated, api_client):
    from orca_server.main import create_app
    from test_draft_contract import authenticated

    base = migrated.server.file_root / "projects/Study/Imported"
    base.mkdir(parents=True)
    (base / "main.inp").write_bytes(b"! SP\n")
    with api_client(create_app(migrated)) as client:
        authenticated(client)
        response = client.get("/api/v1/jobs", params={"search": "Imported"})
        response.raise_for_status()
        job, = response.json()["items"]
        assert job["relative_path"] == "Study/Imported"
        assert job["main_input_path"] == "main.inp"
        path = f"/api/v1/jobs/{job['id']}"
        expected_detail = {
            **job,
            "project_path": [
                {"id": job["project_id"], "name": "Study", "source": "filesystem", "virtual": False},
            ],
        }
        assert client.get(path).json() == expected_detail
        assert client.get(path + "/input/files", params={"relative_path": "main.inp"}).content == b"! SP\n"
    with api_client(create_app(migrated)) as client:
        authenticated(client)
        assert client.get(path).json() == expected_detail
