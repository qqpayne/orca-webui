from datetime import timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select

from orca_server.api import dto
from orca_server.api.errors import ApiError
from orca_server.api.projects import project_tree
from orca_server.auth.dependencies import browser_user
from orca_server.db import has_legacy_storage, queue_lock, utcnow
from orca_server.jobs.audit import audit
from orca_server.jobs.dispatch import reservation
from orca_server.models.identity import Computer, User
from orca_server.models.attempts import Reservation
from orca_server.models.jobs import Job, QueueEntry, WAITING_STATES

router = APIRouter(tags=["computers"])


def computer_info(db, computer: Computer, heartbeat: int, index=None) -> dict:
    info = {field: getattr(computer, field) for field in (
        "id", "name", "active", "archived_at", "last_seen_at", "orca_version", "configured_cores", "configured_memory_mib",
        "cpu_pct", "ram_used_bytes", "ram_total_bytes", "disk_free_bytes", "disk_total_bytes",
        "queue_paused", "queue_revision", "reconciliation_required", "reconciliation_reason", "health_message", "observed_at",
    )}
    info["queue_link"] = f"/jobs/queue?computer={computer.id}"
    info["online"] = computer.active and computer.last_seen_at is not None and computer.last_seen_at >= utcnow() - timedelta(seconds=heartbeat * 3)
    active = reservation(db, computer.id)
    if active is not None:
        job = db.get(Job, active.job_id)
        info["active_job"] = {"id": job.id, "title": job.title, "state": job.state, "attempt_id": active.id}
    else:
        info["active_job"] = None
        if index is not None:
            row = db.scalar(select(Reservation).where(Reservation.computer_id == computer.id))
            entry = index.entries.get(row.job_id) if row else None
            if entry:
                info["active_job"] = {"id": entry.id, "title": entry.name, "state": entry.record.status,
                                      "attempt_id": row.attempt_id}
    return info


@router.get("/computers", response_model=list[dto.ComputerInfo], response_model_exclude_unset=True)
def computers(request: Request, include_archived: bool = False, _user: User = Depends(browser_user)):
    query = select(Computer).order_by(Computer.name)
    if not include_archived:
        query = query.where(Computer.archived_at.is_(None))
    with request.app.state.sessions.begin() as db:
        index = project_tree(request, db)
        return [computer_info(db, computer, request.app.state.settings.server.heartbeat_seconds, index)
                for computer in db.scalars(query)]


@router.get("/computers/{computer_id}", response_model=dto.ComputerInfo, response_model_exclude_unset=True)
def computer_detail(computer_id: UUID, request: Request, _user: User = Depends(browser_user)):
    with request.app.state.sessions.begin() as db:
        computer = db.get(Computer, computer_id)
        if computer is None:
            raise ApiError(404, "computer_not_found", "Computer not found")
        return computer_info(db, computer, request.app.state.settings.server.heartbeat_seconds, project_tree(request, db))


@router.post("/computers/{computer_id}/archive", response_model=dto.ComputerInfo, response_model_exclude_unset=True)
def archive_computer(computer_id: UUID, request: Request, user: User = Depends(browser_user)):
    settings = request.app.state.settings
    if not settings.can_enroll_agents(user.username):
        raise ApiError(403, "computer_archive_forbidden", "Permission to manage agents required")
    with request.app.state.sessions.begin() as db:
        index = project_tree(request, db)
        queue_lock(db)
        computer = db.get(Computer, computer_id, with_for_update=True)
        if computer is None:
            raise ApiError(404, "computer_not_found", "Computer not found")
        if computer.archived_at is None:
            if reservation(db, computer.id) is not None or db.scalar(select(Reservation.attempt_id).where(Reservation.computer_id == computer.id)) is not None:
                raise ApiError(409, "computer_has_active_attempt", "Wait for the active attempt to finish before archiving")
            waiting = select(Job.id).where(Job.computer_id == computer.id, Job.state.in_(WAITING_STATES)).limit(1)
            if (has_legacy_storage(db) and db.scalar(waiting) is not None) or db.scalar(select(QueueEntry.job_id).where(
                QueueEntry.computer_id == computer.id, QueueEntry.position.is_not(None)).limit(1)) is not None:
                raise ApiError(409, "computer_has_waiting_jobs", "Move or cancel waiting jobs before archiving")
            computer.archived_at = utcnow()
            computer.active = False
            computer.queue_revision += 1
            audit(db, user.id, "computer", computer.id, "archive")
        return computer_info(db, computer, settings.server.heartbeat_seconds, index)
