"""Configuration synchronization and session credentials."""

from datetime import timedelta
import secrets

from pwdlib import PasswordHash
from sqlalchemy import delete, select
from sqlalchemy.orm import Session as DbSession

from orca_server.config import Settings, token_hash
from orca_server.db import queue_lock, utcnow
from orca_server.models.identity import Computer, Session, User

PASSWORDS = PasswordHash.recommended()
DUMMY_PASSWORD_HASH = PASSWORDS.hash(secrets.token_urlsafe(32))


def sync_identities(db: DbSession, settings: Settings) -> None:
    queue_lock(db)
    configured_users = {item.username: item for item in settings.users}
    for user in db.scalars(select(User).with_for_update()):
        config = configured_users.pop(user.username, None)
        active = config is not None
        changed = active and user.password_hash != config.password_hash.get_secret_value()
        if not active or changed:
            db.execute(delete(Session).where(Session.user_id == user.id))
        user.active = active
        if changed:
            user.password_hash = config.password_hash.get_secret_value()
    for config in configured_users.values():
        db.add(User(username=config.username, password_hash=config.password_hash.get_secret_value()))

    configured_computers = {item.name: item for item in settings.computers}
    for computer in db.scalars(select(Computer).with_for_update()):
        config = configured_computers.pop(computer.name, None)
        if computer.enrolled or computer.archived_at is not None:
            continue
        computer.active = config is not None
        if config is not None:
            computer.token_hash = config.token_hash.get_secret_value()
    for config in configured_computers.values():
        db.add(Computer(name=config.name, token_hash=config.token_hash.get_secret_value()))


def authenticate_user(db: DbSession, username: str, password: str) -> User | None:
    user = db.scalar(select(User).where(User.username == username, User.active).with_for_update())
    # Verify against a dummy hash for an absent user so timing does not reveal whether it exists.
    if user is None:
        PASSWORDS.verify(password, DUMMY_PASSWORD_HASH)
        return None
    if not PASSWORDS.verify(password, user.password_hash):
        return None
    return user


def create_session(db: DbSession, user: User, ttl: int) -> tuple[str, Session]:
    token = secrets.token_urlsafe(32)
    now = utcnow()
    session = Session(
        user_id=user.id,
        token_hash=token_hash(token),
        csrf_token=secrets.token_urlsafe(32),
        created_at=now,
        expires_at=now + timedelta(seconds=ttl),
    )
    db.add(session)
    db.flush()
    return token, session
