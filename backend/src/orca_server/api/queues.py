from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from orca_server.api import dto
from orca_server.api.projects import project_tree
from orca_server.auth.dependencies import browser_user
from orca_server.db import queue_lock
from orca_server.jobs.queue import get_computer, pause, queue_info, reorder
from orca_server.models.identity import User

router = APIRouter(tags=["queues"])


class QueueRevision(BaseModel):
    queue_revision: int = Field(ge=0, le=2**63-1)


class QueueOrder(QueueRevision):
    job_ids: list[UUID]


class QueuePause(QueueRevision):
    paused: bool


@router.get("/computers/{computer_id}/queue", response_model=dto.QueueInfo, response_model_exclude_unset=True)
def get_queue(computer_id: UUID, request: Request, _user: User = Depends(browser_user)):
    with request.app.state.sessions.begin() as db:
        index = project_tree(request, db)
        queue_lock(db)
        return queue_info(db, get_computer(db, computer_id), index)


@router.put("/computers/{computer_id}/queue/order", response_model=dto.QueueInfo, response_model_exclude_unset=True)
def order_queue(computer_id: UUID, data: QueueOrder, request: Request, user: User = Depends(browser_user)):
    with request.app.state.sessions.begin() as db:
        index = project_tree(request, db)
        queue_lock(db)
        computer = get_computer(db, computer_id)
        reorder(db, computer, user, data.queue_revision, data.job_ids)
        db.flush()
        return queue_info(db, computer, index)


@router.put("/computers/{computer_id}/queue/pause", response_model=dto.QueueInfo, response_model_exclude_unset=True)
def pause_queue(computer_id: UUID, data: QueuePause, request: Request, user: User = Depends(browser_user)):
    with request.app.state.sessions.begin() as db:
        index = project_tree(request, db)
        queue_lock(db)
        computer = get_computer(db, computer_id)
        pause(db, computer, user, data.queue_revision, data.paused)
        return queue_info(db, computer, index)
