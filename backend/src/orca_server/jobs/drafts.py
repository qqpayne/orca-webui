from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import select, func
from sqlalchemy.orm import Session

from orca_server.api.errors import ApiError
from orca_server.db import has_legacy_storage, utcnow
from orca_server.files.manifests import entries, entry_info
from orca_server.files.metadata import JOB_RECORD, Author, HistoryEntry, JobRecord, ProjectRecord, revise, save_record
from orca_server.files.paths import PathError, canonical_path, flat_input_path, open_regular, tree_component
from orca_server.files.tree import TreeEntry, TreeIndex, create_directory_record
from orca_server.jobs.audit import audit
from orca_server.models.identity import Computer, User
from orca_server.models.attempts import Attempt
from orca_server.models.jobs import Job, Project, Manifest, QueueEntry
from orca_server.models.storage import FileTransfer


def _new_folder(root: Path, parent_path: str, name: str, record: ProjectRecord | JobRecord) -> str:
    try:
        path = f"{parent_path}/{tree_component(name)}"
        create_directory_record(root, path, record)
    except PathError as exc:
        raise ApiError(422, "invalid_folder_name", str(exc), {"name": name}) from exc
    except FileExistsError as exc:
        raise ApiError(409, "path_conflict", "Folder already exists", {"relative_path": path}) from exc
    return path


def create_tree_project(
    root: Path, index: TreeIndex, user: User, name: str, description: str | None, parent_id: UUID | None,
) -> TreeEntry:
    parent = index.get(parent_id) if parent_id else None
    if parent_id and (parent is None or parent.archived or not isinstance(parent.record, ProjectRecord)):
        raise ApiError(409, "project_unavailable", "Select a parent in the working projects tree")
    record = ProjectRecord(id=uuid4(), description=description, created_at=utcnow(),
                           author=Author(id=user.id, username=user.username))
    path = _new_folder(root, parent.path if parent else "projects", name, record)
    return TreeEntry(record.id, path, parent_id, record)


def create_tree_draft(root: Path, index: TreeIndex, user: User, project_id: UUID, title: str) -> TreeEntry:
    parent = index.get(project_id)
    if parent is None or parent.archived or not isinstance(parent.record, ProjectRecord):
        raise ApiError(409, "project_unavailable", "Select a project in the working tree")
    now = utcnow()
    author = Author(id=user.id, username=user.username)
    record = JobRecord(
        id=uuid4(), author=author, created_at=now, updated_at=now, status_changed_at=now,
        project_id=project_id, history=(HistoryEntry(action="create", at=now, actor=author),),
    )
    path = _new_folder(root, parent.path, title, record)
    return TreeEntry(record.id, path, project_id, record)


def patch_tree_draft(db: Session, root: Path, volume_id: UUID, entry: TreeEntry, user: User,
                     revision: int, updates: dict) -> JobRecord:
    job = entry.record
    if job.status != "draft" or entry.archived or job.revision != revision:
        raise ApiError(409, "job_conflict", "Job is frozen or its revision changed", {"revision": job.revision})
    if updates.get("title", entry.name) != entry.name:
        raise ApiError(409, "rename_unavailable", "This edit cannot change the calculation folder name")
    changes = {}
    if "main_input_path" in updates:
        from orca_server.jobs.dependencies import retarget_dependencies

        main = updates["main_input_path"]
        if main is not None:
            try:
                if not flat_input_path(main).lower().endswith(".inp"):
                    raise PathError("Select an .inp file")
                with open_regular(root, f"{entry.path}/{main}"):
                    pass
            except PathError as exc:
                raise ApiError(422, "invalid_input", str(exc)) from exc
        changes["main_input_path"] = main
        changes["dependencies"] = retarget_dependencies(root, entry, main, job.dependencies)
    if "computer_id" in updates:
        computer_id = updates["computer_id"]
        current = db.get(QueueEntry, job.id)
        if computer_id is None and current is not None:
            db.delete(current)
        if computer_id is not None:
            validate_computer(db, computer_id)
            if current is None:
                db.add(QueueEntry(job_id=job.id, volume_id=volume_id, computer_id=computer_id, last_path=entry.path))
            else:
                current.computer_id = computer_id
    now = utcnow()
    updated = revise(job, **changes, updated_at=now, history=(*job.history, HistoryEntry(
        action="edit_draft", at=now, actor=Author(id=user.id, username=user.username), details={"fields": sorted(updates)},
    )))
    save_record(root, f"{entry.path}/{JOB_RECORD}", updated, expected_revision=revision)
    return updated


def get_project(db: Session, project_id: UUID) -> Project:
    if not has_legacy_storage(db):
        raise ApiError(404, "project_not_found", "Project not found")
    project = db.get(Project, project_id)
    if project is None:
        raise ApiError(404, "project_not_found", "Project not found")
    return project


def get_job(db: Session, job_id: UUID, lock=False) -> Job:
    if not has_legacy_storage(db):
        raise ApiError(404, "job_not_found", "Job not found")
    job = db.get(Job, job_id, with_for_update=lock)
    if job is None:
        raise ApiError(404, "job_not_found", "Job not found")
    return job


def require_draft(job: Job, revision: int | None = None) -> None:
    if job.state != "draft" or (revision is not None and job.revision != revision):
        raise ApiError(409, "job_conflict", "Job is frozen or its revision changed", {"revision": job.revision, "state": job.state})


def touch_job(job: Job) -> None:
    job.revision += 1
    job.updated_at = utcnow()


def create_job(db: Session, user: User, project_id: UUID, title: str) -> Job:
    get_project(db, project_id)
    job = Job(project_id=project_id, author_id=user.id, title=title)
    db.add(job)
    db.flush()
    manifest = Manifest(kind="draft", job_id=job.id)
    db.add(manifest)
    db.flush()
    job.draft_manifest_id = manifest.id
    audit(db, user.id, "job", job.id, "create")
    return job


def validate_computer(db: Session, computer_id: UUID) -> Computer:
    computer = db.get(Computer, computer_id)
    if computer is None or not computer.active:
        raise ApiError(422, "invalid_computer", "Select a registered, enabled computer")
    return computer


def checked_path(path: str) -> str:
    try:
        return canonical_path(path)
    except PathError as exc:
        raise ApiError(403, "unsafe_path", str(exc)) from None


def patch_job(db: Session, job: Job, actor: User, updates: dict) -> None:
    for key, value in updates.items():
        if key == "computer_id" and value is not None:
            validate_computer(db, value)
        if key == "main_input_path" and value is not None:
            try:
                flat_input_path(value)
            except PathError as exc:
                raise ApiError(422, "invalid_input", str(exc)) from exc
            if not value.lower().endswith(".inp") or value not in {entry.relative_path for entry, _ in entries(db, job.draft_manifest_id)}:
                raise ApiError(422, "invalid_input", "Select an existing .inp file")
        setattr(job, key, value)
    from orca_server.jobs.dependencies import validate_targets

    validate_targets(db, job)
    touch_job(job)
    audit(db, actor.id, "job", job.id, "edit_draft", fields=list(updates))


def pending_transfers(db: Session, job_id: UUID):
    return db.scalars(select(FileTransfer).where(
        FileTransfer.owner_kind == "draft", FileTransfer.owner_uuid == job_id,
        FileTransfer.state != "abandoned", FileTransfer.published_revision.is_(None),
    ).order_by(FileTransfer.created_at)).all()


def project_info(db: Session, project: Project) -> dict:
    return {
        "id": project.id, "name": project.name, "description": project.description,
        "created_by": project.created_by, "created_at": project.created_at,
        "job_count": db.scalar(select(func.count()).select_from(Job).where(Job.project_id == project.id)),
    }


def job_info(db: Session, job: Job) -> dict:
    from orca_server.jobs.attempts import summary
    from orca_server.monitoring.summary import stored_final_metrics
    from orca_server.jobs.dependencies import dependencies, dependency_info, readiness

    project = get_project(db, job.project_id)
    attempts = db.scalars(select(Attempt).where(Attempt.job_id == job.id).order_by(Attempt.number)).all()
    author = db.get(User, job.author_id)
    latest = attempts[-1] if attempts else None
    return {
        "id": job.id, "title": job.title, "project_id": job.project_id,
        "project_name": project.name, "author": {"id": author.id, "username": author.username},
        "created_at": job.created_at, "updated_at": job.updated_at,
        "state": job.state, "revision": job.revision, "computer_id": job.computer_id,
        "queue_position": job.queue_position, "archived_at": job.archived_at,
        "latest_attempt_id": job.latest_attempt_id, "main_input_path": job.main_input_path,
        "draft_manifest_id": job.draft_manifest_id, "frozen_manifest_id": job.frozen_manifest_id,
        "prepared_manifest_id": job.prepared_manifest_id, "dependencies": [dependency_info(item) for item in dependencies(db, job.id)], "attempts": [summary(attempt) for attempt in attempts],
        "final_metrics": stored_final_metrics(db, latest) if latest else [],
        "termination_reason": latest.termination_reason if latest else None,
        "finalized_at": latest.finalized_at if latest else None,
        "started_at": latest.started_at if latest else None,
        "process_finished_at": latest.process_finished_at if latest else None,
        "elapsed_seconds": max(0, ((latest.process_finished_at or utcnow()) - latest.started_at).total_seconds())
            if latest and latest.started_at else None,
        "stop_pending": bool(latest and latest.stop_command_id and latest.finalized_at is None), "block_reason": readiness(db, job)[1] if job.state in ("waiting_dependency", "blocked") else None,
    }


def input_info(db: Session, job: Job) -> dict:
    from orca_server.files.transfers import transfer_info
    from orca_server.jobs.dependencies import dependencies, dependency_info

    return {
        "revision": job.revision, "main_input_path": job.main_input_path, "frozen": job.state != "draft",
        "uploaded_entries": [entry_info(entry, blob) for entry, blob in entries(db, job.frozen_manifest_id or job.draft_manifest_id)],
        "prepared_entries": [entry_info(entry, blob) for entry, blob in entries(db, job.prepared_manifest_id)] if job.prepared_manifest_id else None,
        "dependencies": [dependency_info(item) for item in dependencies(db, job.id)],
        "pending_transfers": [transfer_info(transfer) for transfer in pending_transfers(db, job.id)],
    }
