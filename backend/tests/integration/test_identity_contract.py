from datetime import timedelta
from uuid import uuid4

from fastapi import Depends
from sqlalchemy import select, update

from orca_server.auth.dependencies import agent_computer, bind_installation, require_computer_scope
from orca_server.db import utcnow
from orca_server.main import create_app
from orca_server.models.identity import Computer, Session

ORIGIN = {"Origin": "https://orca.test"}


def login(client, username="alice", password="alice-password"):
    response = client.post("/api/v1/session", headers=ORIGIN, json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return response


def test_session_contract(migrated, api_client):
    with api_client(create_app(migrated)) as client:
        assert client.get("/api/v1/session").status_code == 401
        assert client.post("/api/v1/session", json={"username": "alice", "password": "alice-password"}).status_code == 403
        wrong = client.post("/api/v1/session", headers=ORIGIN, json={"username": "alice", "password": "bad"})
        assert wrong.status_code == 401
        assert set(wrong.json()) >= {"code", "message"}
        unknown = client.post("/api/v1/session", headers=ORIGIN, json={"username": "mallory", "password": "bad"})
        assert unknown.status_code == 401
        assert unknown.json() == wrong.json()
        response = login(client)
        assert response.json()["user"]["username"] == "alice"
        cookie = response.headers["set-cookie"].lower()
        assert all(flag in cookie for flag in ("httponly", "secure", "samesite=lax", "path=/"))
        assert client.get("/api/v1/session").json() == response.json()
        assert client.delete("/api/v1/session", headers=ORIGIN).status_code == 403
        token = response.json()["csrf_token"]
        assert client.delete("/api/v1/session", headers={"Origin": "https://bad.test", "X-CSRF-Token": token}).status_code == 403
        assert client.delete("/api/v1/session", headers={**ORIGIN, "X-CSRF-Token": token}).status_code == 204
        assert client.get("/api/v1/session").status_code == 401


def test_expiry_and_credential_revocation(migrated, api_client):
    app = create_app(migrated)
    with api_client(app) as client:
        login(client)
        with app.state.sessions.begin() as db:
            db.execute(update(Session).values(created_at=utcnow() - timedelta(hours=2), expires_at=utcnow() - timedelta(hours=1)))
        assert client.get("/api/v1/session").status_code == 401
        login(client)
        original_cookie = client.cookies.get("session_id")
    new_settings = migrated.model_copy(update={"users": (migrated.users[1],)})
    with api_client(create_app(new_settings)) as client:
        client.cookies.set("session_id", original_cookie)
        assert client.get("/api/v1/session").status_code == 401
        assert login(client, "bob", "bob-password").json()["user"]["username"] == "bob"


def test_agent_scope_and_installation(migrated, api_client):
    app = create_app(migrated)
    installation = uuid4()

    @app.post("/api/v1/agent/test-bind/{installation_id}")
    def test_bind(installation_id: str, computer: Computer = Depends(agent_computer)):
        from uuid import UUID
        bind_installation(app.state.sessions, computer.id, UUID(installation_id))
        return {"id": str(computer.id)}

    @app.get("/api/v1/agent/test-scope/{computer_id}")
    def scope(computer_id: str, computer: Computer = Depends(agent_computer)):
        from uuid import UUID
        require_computer_scope(computer, UUID(computer_id))
        return {"id": computer_id}

    with api_client(app) as client:
        assert client.post(f"/api/v1/agent/test-bind/{installation}", headers={"Authorization": "Bearer wrong"}).status_code == 401
        headers = {"Authorization": "Bearer token-one"}
        first = client.post(f"/api/v1/agent/test-bind/{installation}", headers=headers)
        assert first.status_code == 200
        computer_id = first.json()["id"]
        assert client.get(f"/api/v1/agent/test-scope/{computer_id}", headers=headers).status_code == 200
        assert client.get(f"/api/v1/agent/test-scope/{computer_id}", headers={"Authorization": "Bearer token-two"}).status_code == 403
        assert client.post(f"/api/v1/agent/test-bind/{uuid4()}", headers=headers).status_code == 409
        with app.state.sessions.begin() as db:
            node = db.scalar(select(Computer).where(Computer.name == "node-one"))
            assert node.installation_id == installation and node.reconciliation_required


def test_password_rotation_and_login_limit(migrated, api_client):
    from pwdlib import PasswordHash
    from pydantic import SecretStr

    with api_client(create_app(migrated)) as client:
        initial_user = login(client).json()["user"]
        previous_cookie = client.cookies.get("session_id")
    changed_user = migrated.users[0].model_copy(update={
        "password_hash": SecretStr(PasswordHash.recommended().hash("new-password")),
    })
    app = create_app(migrated.model_copy(update={"users": (changed_user, migrated.users[1])}))
    with api_client(app) as client:
        client.cookies.set("session_id", previous_cookie)
        assert client.get("/api/v1/session").status_code == 401
        assert login(client, password="new-password").json()["user"] == initial_user
        app.state.login_limiter.capacity = 2
        assert client.post("/api/v1/session", headers=ORIGIN, json={"username": "alice", "password": "alice-password"}).status_code == 401
        assert client.post("/api/v1/session", headers=ORIGIN, json={"username": "alice", "password": "wrong"}).status_code == 429


def test_validation_does_not_disclose_credentials(migrated, api_client):
    with api_client(create_app(migrated)) as client:
        response = client.post("/api/v1/session", headers=ORIGIN, json={"username": "alice", "password": {"secret": "must-not-appear"}})
        assert response.status_code == 422
        assert "must-not-appear" not in response.text
