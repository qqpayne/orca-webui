"""Issue and redeem a one-time credential for a new computer."""

from datetime import datetime, timedelta
import secrets
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, select

from orca_server.api.errors import ApiError
from orca_server.auth.dependencies import browser_user
from orca_server.config import token_hash
from orca_server.db import queue_lock, utcnow
from orca_server.jobs.audit import audit
from orca_server.models.identity import AgentEnrollment, Computer, User

router = APIRouter(tags=["agent enrollment"])

# 8 chars from a 32-symbol alphabet (no I, L, O, U) = 40 bits.
_CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_CODE_LENGTH = 8


class IssueEnrollment(BaseModel):
    name: str = Field(min_length=1, max_length=128, pattern=r"^\S(?:[^\r\n]*\S)?$")


class EnrollmentCode(BaseModel):
    code: str
    expires_at: datetime


class RedeemEnrollment(BaseModel):
    code: str = Field(pattern=r"^[0-9ABCDEFGHJKMNPQRSTVWXYZ]{8}$")
    installation_id: UUID
    token_hash: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("code", mode="before")
    @classmethod
    def normalize_code(cls, value: object) -> object:
        if isinstance(value, str):
            return "".join(value.split()).upper()
        return value


class EnrolledComputer(BaseModel):
    computer_id: UUID


@router.post("/computers/enrollment", status_code=201, response_model=EnrollmentCode)
def issue(data: IssueEnrollment, request: Request, response: Response, user: User = Depends(browser_user)):
    if not request.app.state.settings.can_enroll_agents(user.username):
        raise ApiError(403, "enrollment_forbidden", "Agent enrollment permission required")
    code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LENGTH))
    with request.app.state.sessions.begin() as db:
        queue_lock(db)
        now = utcnow()
        expires_at = now + timedelta(minutes=10)
        if db.scalar(select(Computer.id).where(Computer.name == data.name)):
            raise ApiError(409, "computer_name_exists", "A computer with this name already exists")
        db.execute(delete(AgentEnrollment).where(
            (AgentEnrollment.name == data.name) | (AgentEnrollment.expires_at <= now),
        ))
        db.add(AgentEnrollment(name=data.name, code_hash=token_hash(code), expires_at=expires_at, created_by=user.id))
    response.headers["Cache-Control"] = "no-store"
    return EnrollmentCode(code=code, expires_at=expires_at)


@router.post("/agent/enrollment", status_code=201, response_model=EnrolledComputer)
def redeem(data: RedeemEnrollment, request: Request):
    with request.app.state.sessions.begin() as db:
        queue_lock(db)
        enrollment = db.scalar(select(AgentEnrollment).where(AgentEnrollment.code_hash == token_hash(data.code)))
        if enrollment is None or enrollment.expires_at <= utcnow():
            raise ApiError(401, "invalid_enrollment_code", "Enrollment code is invalid, expired or already used")
        creator = db.get(User, enrollment.created_by)
        if not creator or not creator.active or not request.app.state.settings.can_enroll_agents(creator.username):
            raise ApiError(401, "invalid_enrollment_code", "Enrollment code is no longer available")
        if db.scalar(select(Computer.id).where(
            (Computer.name == enrollment.name) | (Computer.token_hash == data.token_hash),
        )):
            raise ApiError(409, "enrollment_conflict", "Computer name or credential already exists")
        computer = Computer(
            name=enrollment.name, token_hash=data.token_hash, installation_id=data.installation_id, enrolled=True,
        )
        db.add(computer)
        db.flush()
        audit(db, creator.id, "computer", computer.id, "enroll_agent")
        db.delete(enrollment)
    return EnrolledComputer(computer_id=computer.id)
