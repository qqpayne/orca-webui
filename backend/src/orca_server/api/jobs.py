from dataclasses import replace
from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select, tuple_

from orca_server.api import dto
from orca_server.api.errors import ApiError
from orca_server.api.projects import folder_row, project_tree, tree_project
from orca_server.auth.dependencies import browser_user
from orca_server.db import has_legacy_storage, lock_jobs, queue_lock
from orca_server.files.metadata import JobRecord, MetadataError
from orca_server.files.recovery import clear_move
from orca_server.files.storage import Storage
from orca_server.jobs.drafts import create_job, create_tree_draft, get_job, job_info, patch_job, patch_tree_draft, require_draft
from orca_server.jobs.queue import cancel, change_tree_queue, move, move_tree_job, retry, submit, submit_tree_job
from orca_server.models.identity import User
from orca_server.models.jobs import QueueEntry
from orca_server.models.jobs import JOB_STATES, Job, TERMINAL_STATES, WAITING_STATES

router = APIRouter(tags=["jobs"])


class NewJob(BaseModel):
    project_id: UUID
    title: str = Field(min_length=1, max_length=256, pattern=r"\S")


class Revision(BaseModel):
    revision: int = Field(ge=0, le=2**63-1)


class DraftPatch(Revision):
    title: str | None = Field(default=None, min_length=1, max_length=256, pattern=r"\S")
    computer_id: UUID | None = None
    main_input_path: str | None = None

    @model_validator(mode="after")
    def title_required_if_given(self):
        if "title" in self.model_fields_set and self.title is None:
            raise ValueError("title cannot be null")
        return self


class SubmitJob(Revision):
    computer_id: UUID


class JobPage(BaseModel):
    items: list[dto.JobInfo]
    next_cursor: str | None


def tree_job(index, job_id):
    try:
        entry = index.get(job_id)
    except MetadataError as exc:
        raise ApiError(409, "job_unavailable", str(exc)) from exc
    return entry if entry and isinstance(entry.record, JobRecord) else None


@router.post("/jobs", status_code=201, response_model=dto.JobInfo, response_model_exclude_unset=True)
def add_job(data: NewJob, request: Request, user: User = Depends(browser_user)):
    from orca_server.jobs.queries import tree_job_info

    state = request.app.state
    with state.sessions.begin() as db:
        index = project_tree(request, db)
        project = tree_project(index, data.project_id)
        if project is None:
            return job_info(db, create_job(db, user, data.project_id, data.title.strip()))
        draft = create_tree_draft(state.settings.server.file_root, index, user, project.id, data.title.strip())
        index.entries[draft.id] = draft
        return tree_job_info(db, index, draft)


@router.get("/jobs", response_model=JobPage, response_model_exclude_unset=True)
def list_jobs(
    request: Request, cursor: str | None = Query(None, max_length=100), limit: int = Query(50, ge=1, le=200),
    project_id: UUID | None = None, search: str | None = None, state: str | None = None,
    computer_id: UUID | None = None, view: Literal["all", "queue", "active", "completed", "archived"] = "all",
    sort: Literal["created_desc", "created_asc"] | None = None,
    _user: User = Depends(browser_user),
):
    from orca_server.jobs.queries import tree_job_info

    query = select(Job).limit(limit + 1)
    try:
        if sort is None:
            query = query.order_by(Job.id)
            if cursor is not None:
                query = query.where(Job.id > UUID(cursor))
        else:
            newest_first = sort == "created_desc"
            query = query.order_by(Job.created_at.desc(), Job.id.desc()) if newest_first else query.order_by(Job.created_at, Job.id)
            if cursor is not None:
                timestamp, job_id = cursor.split("~", 1)
                created_at = datetime.fromisoformat(timestamp)
                if created_at.tzinfo is None:
                    raise ValueError("Expected timezone in cursor")
                boundary = (created_at, UUID(job_id))
                key = tuple_(Job.created_at, Job.id)
                query = query.where(key < boundary if newest_first else key > boundary)
    except ValueError:
        raise ApiError(422, "invalid_cursor", "Invalid jobs cursor") from None
    if project_id:
        query = query.where(Job.project_id == project_id)
    if computer_id:
        query = query.where(Job.computer_id == computer_id)
    if search:
        query = query.where(Job.title.icontains(search, autoescape=True))
    if state:
        requested_states = set(state.split(","))
        query = query.where(Job.state.in_([value for value in JOB_STATES if value in requested_states]))
    query = query.where(Job.archived_at.is_not(None) if view == "archived" else Job.archived_at.is_(None))
    states = {
        "queue": WAITING_STATES, "active": ("preparing", "running", "transferring_results"),
        "completed": TERMINAL_STATES,
    }
    if view in states:
        query = query.where(Job.state.in_(states[view]))
    with request.app.state.sessions.begin() as db:
        index = project_tree(request, db)
        saved = []
        assigned = set(db.scalars(select(QueueEntry.job_id).where(QueueEntry.computer_id == computer_id))) if computer_id else None
        for entry in index.entries.values():
            record = entry.record
            if (not isinstance(record, JobRecord) or entry.id in index.unavailable
                or entry.archived != (view == "archived") or (project_id and record.project_id != project_id)
                or (search and search.casefold() not in entry.name.casefold())
                or (assigned is not None and entry.id not in assigned)
                or (state and record.status not in requested_states)
                or (view in states and record.status not in states[view])):
                continue
            if cursor:
                if sort is None and entry.id <= UUID(cursor):
                    continue
                if sort == "created_desc" and (record.created_at, entry.id) >= boundary:
                    continue
                if sort == "created_asc" and (record.created_at, entry.id) <= boundary:
                    continue
            if tree_job(index, entry.id):
                saved.append((entry.id, record.created_at, entry))
        query = query.where(Job.id.not_in(set(index.entries) | set(index.unavailable)))
        if has_legacy_storage(db):
            saved.extend((item.id, item.created_at, item) for item in db.scalars(query))
        saved.sort(key=lambda item: item[0] if sort is None else (item[1], item[0]), reverse=sort == "created_desc")
        next_cursor = None
        if len(saved) > limit:
            last_id, last_created, _ = saved[limit - 1]
            next_cursor = str(last_id) if sort is None else f"{last_created.isoformat()}~{last_id}"
        return {"items": [job_info(db, item) if isinstance(item, Job) else tree_job_info(db, index, item)
                          for _, _, item in saved[:limit]], "next_cursor": next_cursor}


@router.get("/jobs/{job_id}", response_model=dto.JobDetail, response_model_exclude_unset=True)
def job_detail(job_id: UUID, request: Request, _user: User = Depends(browser_user)):
    from orca_server.jobs.queries import tree_job_info

    with request.app.state.sessions.begin() as db:
        index = project_tree(request, db)
        entry = tree_job(index, job_id)
        if entry:
            info = tree_job_info(db, index, entry)
            return {**info, "project_path": [folder_row(parent) for parent in index.ancestors(entry)]}
        info = job_info(db, get_job(db, job_id))
        folder = dto.ProjectPathItem(id=info["project_id"], name=info["project_name"], virtual=False, source="legacy")
        return {**info, "project_path": [folder]}


@router.patch("/jobs/{job_id}/draft", response_model=dto.JobInfo, response_model_exclude_unset=True)
def update_draft(job_id: UUID, data: DraftPatch, request: Request, user: User = Depends(browser_user)):
    from orca_server.jobs.history import rename_tree_draft
    from orca_server.jobs.queries import tree_job_info

    operation = None
    state = request.app.state
    root = state.settings.server.file_root
    with state.sessions.begin() as db:
        index = project_tree(request, db)
        entry = tree_job(index, job_id)
        changes = data.model_dump(exclude_unset=True, exclude={"revision"})
        if entry:
            lock_jobs(db, (job_id,))
            if data.title is not None and data.title != entry.name:
                if set(changes) - {"title"}:
                    raise ApiError(422, "rename_fields", "Send the folder rename separately from input and assignment edits")
                entry, operation = rename_tree_draft(db, root, state.volume_id, index, entry, data.title.strip(), data.revision, user)
            else:
                updated = patch_tree_draft(db, root, state.volume_id, entry, user, data.revision, changes)
                entry = replace(entry, record=updated)
            result = tree_job_info(db, index, entry)
        else:
            queue_lock(db)
            job = get_job(db, job_id, lock=True)
            require_draft(job, data.revision)
            patch_job(db, job, user, changes)
            result = job_info(db, job)
    if operation:
        clear_move(root, operation)
    return result


@router.post("/jobs/{job_id}/submit", response_model=dto.JobInfo, response_model_exclude_unset=True)
def submit_job(job_id: UUID, data: SubmitJob, request: Request, user: User = Depends(browser_user)):
    from orca_server.jobs.queries import tree_job_info

    state = request.app.state
    with state.sessions.begin() as db:
        entry = tree_job(project_tree(request, db), job_id)
    if entry:
        if job_id in state.file_operation_diagnostics:
            raise ApiError(409, "job_recovery_required", state.file_operation_diagnostics[job_id])
        submit_tree_job(state.sessions, state.settings.server.file_root, state.volume_id, job_id, user,
                        data.revision, data.computer_id)
        with state.sessions.begin() as db:
            index = project_tree(request, db)
            return tree_job_info(db, index, tree_job(index, job_id))
    with request.app.state.sessions.begin() as db:
        queue_lock(db)
        job = get_job(db, job_id, lock=True)
        submit(db, Storage(request.app.state.settings.server.file_root), job, user, data.revision, data.computer_id)
        return job_info(db, job)


class MoveJob(Revision):
    computer_id: UUID
    from_queue_revision: int = Field(ge=0, le=2**63-1)
    to_queue_revision: int = Field(ge=0, le=2**63-1)
    position: int | None = Field(default=None, gt=0, le=2**63-1)


@router.post("/jobs/{job_id}/move", response_model=dto.MoveInfo, response_model_exclude_unset=True)
def move_job(job_id: UUID, data: MoveJob, request: Request, user: User = Depends(browser_user)):
    with request.app.state.sessions.begin() as db:
        index = project_tree(request, db)
        entry = tree_job(index, job_id)
        if entry:
            lock_jobs(db, (job_id,))
        queue_lock(db)
        if entry:
            return move_tree_job(db, request.app.state.settings.server.file_root, index, entry, data, user)
        return move(db, get_job(db, job_id, lock=True), user, data)


def update_job_queue(request, job_id, user, revision, kind):
    from orca_server.jobs.queries import tree_job_info

    state = request.app.state
    with state.sessions.begin() as db:
        entry = tree_job(project_tree(request, db), job_id)
        if entry is None:
            queue_lock(db)
            job = get_job(db, job_id, lock=True)
            operation = cancel if kind == "cancel" else retry
            operation(db, job, user, revision)
            return job_info(db, job)
    if job_id in state.file_operation_diagnostics:
        raise ApiError(409, "job_recovery_required", state.file_operation_diagnostics[job_id])
    change_tree_queue(state.sessions, state.settings.server.file_root, state.volume_id, job_id, user, revision, kind)
    with state.sessions.begin() as db:
        index = project_tree(request, db)
        return tree_job_info(db, index, tree_job(index, job_id))


@router.post("/jobs/{job_id}/cancel", response_model=dto.JobInfo, response_model_exclude_unset=True)
def cancel_job(job_id: UUID, data: Revision, request: Request, user: User = Depends(browser_user)):
    return update_job_queue(request, job_id, user, data.revision, "cancel")


@router.post("/jobs/{job_id}/retry", response_model=dto.JobInfo, response_model_exclude_unset=True)
def retry_job(job_id: UUID, data: Revision, request: Request, user: User = Depends(browser_user)):
    return update_job_queue(request, job_id, user, data.revision, "retry")


class DependencyItem(BaseModel):
    source_job_id: UUID
    source_path: str = Field(min_length=1, max_length=4096)
    target_path: str = Field(min_length=1, max_length=4096)


class DependencySet(Revision):
    items: list[DependencyItem]


@router.put("/jobs/{job_id}/dependencies", response_model=dto.JobInfo, response_model_exclude_unset=True)
def update_dependencies(job_id: UUID, data: DependencySet, request: Request, user: User = Depends(browser_user)):
    from orca_server.jobs.dependencies import replace_dependencies, replace_tree_dependencies
    from orca_server.jobs.queries import tree_job_info

    with request.app.state.sessions.begin() as db:
        index = project_tree(request, db)
        entry = tree_job(index, job_id)
        if entry:
            lock_jobs(db, (job_id, *(item.source_job_id for item in data.items)))
            root = request.app.state.settings.server.file_root
            updated = replace_tree_dependencies(root, index, entry, user, data.revision, data.items)
            return tree_job_info(db, index, replace(entry, record=updated))
        queue_lock(db)
        job = get_job(db, job_id, lock=True)
        replace_dependencies(db, job, user, data.revision, data.items)
        db.flush()
        return job_info(db, job)


class ArchiveJob(Revision):
    archived: bool


class DeleteJob(Revision):
    confirm: Literal[True]


@router.post("/jobs/{job_id}/archive", response_model=dto.JobInfo, response_model_exclude_unset=True)
def archive_job(job_id: UUID, data: ArchiveJob, request: Request, user: User = Depends(browser_user)):
    from orca_server.jobs.history import archive, archive_tree
    from orca_server.jobs.queries import tree_job_info

    state = request.app.state
    root = state.settings.server.file_root
    with state.sessions.begin() as db:
        index = project_tree(request, db)
        entry = tree_job(index, job_id)
        if entry is None:
            queue_lock(db)
            job = get_job(db, job_id, lock=True)
            archive(db, job, user, data.revision, data.archived)
            return job_info(db, job)
        entry, operation = archive_tree(db, root, state.volume_id, index, entry, data.archived, data.revision, user)
        result = tree_job_info(db, index, entry)
    if operation:
        clear_move(root, operation)
    return result


@router.delete("/jobs/{job_id}", status_code=204)
def remove_job(job_id: UUID, data: DeleteJob, request: Request, user: User = Depends(browser_user)):
    from orca_server.jobs.history import delete_job, delete_tree
    from orca_server.files.cleanup import cleanup_abandoned, collect_garbage

    state = request.app.state
    files = Storage(state.settings.server.file_root)
    operation = None
    with state.sessions.begin() as db:
        index = project_tree(request, db)
        entry = tree_job(index, job_id)
        if entry:
            operation = delete_tree(db, files.root, state.volume_id, index, entry, data.revision)
        else:
            queue_lock(db)
            delete_job(db, get_job(db, job_id, lock=True), user, data.revision)
    if operation:
        clear_move(files.root, operation)
    else:
        collect_garbage(state.sessions, files)
        cleanup_abandoned(state.sessions, files)
    return Response(status_code=204)


@router.get("/jobs/{job_id}/download", response_class=Response, responses={200: {"content": {"application/zip": {}}}})
def download_job(job_id: UUID, request: Request, _user: User = Depends(browser_user)):
    from orca_server.api.projects import download_tree

    with request.app.state.sessions.begin() as db:
        entry = tree_job(project_tree(request, db), job_id)
        if entry is None:
            raise ApiError(404, "job_not_found", "Filesystem calculation not found")
        return download_tree(db, request, entry)
