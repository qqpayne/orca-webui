from base64 import b64decode, urlsafe_b64encode
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
import json
import os
from pathlib import Path
from typing import Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import Select, func, select

from orca_server.api import dto
from orca_server.auth.dependencies import browser_user
from orca_server.api.errors import ApiError
from orca_server.db import has_legacy_storage
from orca_server.files.metadata import JobRecord, MetadataError, ProjectRecord
from orca_server.files.paths import PathError, open_directory, open_regular_at, regular_stat_at, tree_component
from orca_server.files.tree import TreeEntry, TreeIndex, refresh_tree
from orca_server.files.volume import VolumeError
from orca_server.jobs.drafts import create_tree_project, get_project, project_info
from orca_server.models.identity import User
from orca_server.models.jobs import Job, Project

router = APIRouter(tags=["projects"])

type JobSort = Literal["updated_desc", "updated_asc"]
type ContentsKey = tuple[int, int, str, str, str]
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MICROSECOND = timedelta(microseconds=1)


class NewProject(BaseModel):
    name: str = Field(min_length=1, max_length=256, pattern=r"\S")
    description: str | None = Field(default=None, max_length=10000)
    parent_id: UUID | None = None


class ProjectRename(BaseModel):
    name: str = Field(min_length=1, max_length=256, pattern=r"\S")
    revision: int = Field(ge=0)


class ProjectArchive(BaseModel):
    revision: int = Field(ge=0)
    archived: bool


class ProjectDelete(BaseModel):
    revision: int = Field(ge=0)
    confirm: Literal[True]


class TreeDownloadResponse(FileResponse):
    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            Path(self.path).unlink(missing_ok=True)


class ProjectFileResponse(StreamingResponse):
    def __init__(self, stream, name: str):
        self.stream = stream
        blocks = iter(lambda: stream.read(256 * 1024), b"")
        super().__init__(blocks, media_type="application/octet-stream",
                         headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name, safe='')}"})

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.stream.close()


def project_tree(request: Request, db) -> TreeIndex:
    state = request.app.state
    state.file_tree = refresh_tree(db, state.settings.server.file_root, state.volume_id, lambda: state.file_tree)
    return state.file_tree


def tree_project(index: TreeIndex, project_id: UUID) -> TreeEntry | None:
    try:
        entry = index.get(project_id)
    except MetadataError as exc:
        raise ApiError(409, "project_unavailable", str(exc)) from exc
    if entry and (isinstance(entry.record, ProjectRecord) or entry.record is None):
        return entry
    return None


def tree_project_info(db, index: TreeIndex, entry: TreeEntry) -> dict:
    record = entry.record
    file_job_ids = [item.id for item in index.entries.values()
                    if item.parent_id == entry.id and isinstance(item.record, JobRecord)]
    legacy_count = db.scalar(select(func.count(Job.id)).where(Job.project_id == entry.id, Job.id.not_in(file_job_ids))) if has_legacy_storage(db) else 0
    author = record.author if record else None
    return {
        "id": entry.id, "name": entry.name, "description": record.description if record else None,
        "created_by": author.id if author else None, "created_at": record.created_at if record else None,
        "job_count": len(file_job_ids) + legacy_count, "parent_id": entry.parent_id, "archived": entry.archived,
        "relative_path": entry.relative_path, "revision": record.revision if record else 0, "virtual": record is None,
    }


@router.post("/projects", status_code=201, response_model=dto.ProjectInfo, response_model_exclude_unset=True)
def add_project(data: NewProject, request: Request, user: User = Depends(browser_user)):
    with request.app.state.sessions.begin() as db:
        index = project_tree(request, db)
        if data.parent_id:
            tree_project(index, data.parent_id)
        entry = create_tree_project(request.app.state.settings.server.file_root, index, user,
                                    data.name.strip(), data.description, data.parent_id)
        index.entries[entry.id] = entry
        return tree_project_info(db, index, entry)


@router.get("/projects", response_model=dto.Page[dto.ProjectInfo], response_model_exclude_unset=True)
def list_projects(
    request: Request, search: str | None = None, cursor: UUID | None = None, parent_id: UUID | None = None,
    archived: bool = False, limit: int = Query(50, ge=1, le=200), _user: User = Depends(browser_user),
):
    with request.app.state.sessions.begin() as db:
        index = project_tree(request, db)
        if parent_id:
            parent = tree_project(index, parent_id)
            if parent is None or parent.archived != archived:
                raise ApiError(404, "project_not_found", "Project not found in this area")
        items = {
            entry.id: entry for entry in index.entries.values()
            if (isinstance(entry.record, ProjectRecord) or entry.record is None)
            and entry.parent_id == parent_id and entry.archived == archived
            and (cursor is None or entry.id > cursor)
            and (not search or search.casefold() in entry.name.casefold())
            and entry.id not in index.unavailable
        }
        if has_legacy_storage(db) and not archived and parent_id is None:
            query = select(Project).where(Project.id.not_in(set(index.entries) | set(index.unavailable)))
            if search:
                query = query.where(Project.name.icontains(search, autoescape=True))
            if cursor is not None:
                query = query.where(Project.id > cursor)
            for item in db.scalars(query.order_by(Project.id).limit(limit + 1)):
                items[item.id] = item
        ids = sorted(items)
        return {
            "items": [tree_project_info(db, index, item) if isinstance(item, TreeEntry) else project_info(db, item)
                      for item in (items[key] for key in ids[:limit])],
            "next_cursor": ids[limit - 1] if len(ids) > limit else None,
        }


@dataclass
class ProjectLocation:
    folder: dto.ProjectFolderRow | None
    ancestors: list[dto.ProjectFolderRow]
    directory: str | None


def folder_row(entry: TreeEntry) -> dto.ProjectFolderRow:
    return dto.ProjectFolderRow(kind="project", id=entry.id, name=entry.name, relative_path=entry.relative_path,
                                revision=entry.record.revision if entry.record else 0,
                                virtual=entry.record is None, source="filesystem")


def legacy_folder_row(project: Project) -> dto.ProjectFolderRow:
    return dto.ProjectFolderRow(kind="project", id=project.id, name=project.name, revision=0,
                                virtual=False, source="legacy")


def folder_unavailable(path: str, reason: str) -> ApiError:
    return ApiError(409, "project_unavailable", "Project contents are unavailable",
                    {"relative_path": path.partition("/")[2] or path, "reason": reason})


def checked_project_tree(request: Request, db) -> TreeIndex:
    try:
        return project_tree(request, db)
    except (PathError, VolumeError) as exc:
        raise ApiError(503, "storage_unavailable", "Configured storage volume is unavailable") from exc


def project_location(db, index: TreeIndex, parent_id: UUID | None, archived: bool, legacy: bool) -> ProjectLocation:
    if parent_id is None:
        return ProjectLocation(None, [], "archive" if archived else "projects")
    entry = index.entries.get(parent_id)
    if entry is not None and (entry.archived != archived
                              or (entry.record is not None and not isinstance(entry.record, ProjectRecord))):
        raise ApiError(404, "project_not_found", "Project not found in this area")
    if problem := index.problem(parent_id):
        path, reason = problem
        if path.partition("/")[0] == ("archive" if archived else "projects"):
            raise folder_unavailable(path, reason)
    if entry and (isinstance(entry.record, ProjectRecord) or entry.record is None):
        ancestors = [folder_row(parent) for parent in index.ancestors(entry)]
        return ProjectLocation(folder_row(entry), ancestors, entry.path)
    if legacy and parent_id not in index.unavailable:
        if project := db.get(Project, parent_id):
            return ProjectLocation(legacy_folder_row(project), [], None)
    raise ApiError(404, "project_not_found", "Project not found in this area")


def project_filename(name: str) -> str:
    try:
        name.encode("utf-8")
    except UnicodeError as exc:
        raise PathError("Expected a Unicode filename") from exc
    return tree_component(name)


def project_files(root: Path, path: str):
    try:
        with open_directory(root, path) as directory:
            for name in os.listdir(directory):
                with suppress(PathError, FileNotFoundError):
                    regular_stat_at(directory, project_filename(name))
                    yield dto.ProjectFileRow(kind="file", name=name, relative_path=f"{path}/{name}".split("/", 1)[1])
    except (PathError, OSError) as exc:
        raise folder_unavailable(path, str(exc)) from exc


def populate_folder_counts(db, index: TreeIndex, folders: list[dto.ProjectFolderRow], archived: bool,
                           legacy_jobs: Select[tuple[Job]] | None) -> None:
    by_id = {folder.id: folder for folder in folders}
    if not by_id:
        return
    for folder in folders:
        folder.job_count = 0
        folder.subproject_count = 0
    for entry in index.entries.values():
        folder = by_id.get(entry.parent_id)
        if folder is None or entry.archived != archived or index.problem(entry.id):
            continue
        if isinstance(entry.record, JobRecord):
            folder.job_count += 1
        elif isinstance(entry.record, ProjectRecord) or entry.record is None:
            folder.subproject_count += 1
    if legacy_jobs is not None:
        counts = legacy_jobs.with_only_columns(Job.project_id, func.count(Job.id)).where(
            Job.project_id.in_(by_id),
        ).group_by(Job.project_id)
        for project_id, count in db.execute(counts):
            by_id[project_id].job_count += count


def contents_key(row: dto.ProjectContentsRow, sort: JobSort | None) -> ContentsKey:
    name = row.name.casefold(), row.name
    if isinstance(row, dto.ProjectFileRow):
        return 2, 0, *name, row.relative_path
    if isinstance(row, dto.ProjectFolderRow):
        return 0, 0, *name, str(row.id)
    updated = (row.updated_at - EPOCH) // MICROSECOND if sort else 0
    return 1, -updated if sort == "updated_desc" else updated, *name, str(row.id)


def cursor_boundary(cursor: str, context: list) -> ContentsKey:
    try:
        saved_context, key = json.loads(b64decode(cursor, altchars=b"-_", validate=True))
        if saved_context != context or not isinstance(key, list):
            raise ValueError
        if len(key) == 4 and len(context) == 3:
            key.insert(1, 0)  # Older cursors for the default name order did not include an update rank.
        kind, updated, folded_name, name, row_id = key
        if (type(kind) is not int or kind not in (0, 1, 2) or type(updated) is not int
                or ((kind != 1 or len(context) == 3) and updated != 0)
                or not all(isinstance(value, str) for value in (folded_name, name, row_id))
                or folded_name != name.casefold()):
            raise ValueError
        return kind, updated, folded_name, name, row_id
    except (ValueError, TypeError) as exc:
        raise ApiError(422, "invalid_cursor", "Invalid project contents cursor") from exc


@router.get("/projects/contents", response_model=dto.ProjectContents, response_model_exclude_unset=True)
def project_contents(
    request: Request, parent_id: UUID | None = None, archived: bool = False, search: str = "", sort: JobSort | None = None,
    limit: int = Query(25, ge=1, le=200), cursor: str | None = Query(None, max_length=8192),
    _user: User = Depends(browser_user),
):
    context = [archived, str(parent_id) if parent_id else None, search]
    if sort is not None:
        context.append(sort)
    boundary = cursor_boundary(cursor, context) if cursor is not None else None
    with request.app.state.sessions.begin() as db:
        index = checked_project_tree(request, db)
        legacy = has_legacy_storage(db)
        location = project_location(db, index, parent_id, archived, legacy)
        rows: list[dto.ProjectContentsRow] = []
        for entry in index.children(parent_id, archived):
            record = entry.record
            if isinstance(record, JobRecord):
                rows.append(dto.ProjectJobRow(kind="job", id=entry.id, name=entry.name, state=record.status,
                                              revision=record.revision, updated_at=record.updated_at, source="filesystem",
                                              relative_path=entry.relative_path))
            elif isinstance(record, ProjectRecord) or record is None:
                rows.append(folder_row(entry))
        legacy_jobs = None
        if legacy:
            indexed = set(index.entries) | set(index.unavailable)
            area = Job.archived_at.is_not(None) if archived else Job.archived_at.is_(None)
            legacy_jobs = select(Job).where(area, Job.id.not_in(indexed))
            if parent_id is None:
                query = select(Project).where(Project.id.not_in(indexed))
                if archived:
                    query = query.where(Project.id.in_(legacy_jobs.with_only_columns(Job.project_id)))
                rows.extend(legacy_folder_row(project) for project in db.scalars(query))
            else:
                rows.extend(dto.ProjectJobRow(kind="job", id=job.id, name=job.title, state=job.state,
                                              revision=job.revision, updated_at=job.updated_at, source="legacy")
                            for job in db.scalars(legacy_jobs.where(Job.project_id == parent_id)))
        if location.directory is not None:
            rows.extend(project_files(request.app.state.settings.server.file_root, location.directory))

        folded_search = search.casefold()
        sort_key = partial(contents_key, sort=sort)
        matches = sorted((row for row in rows if folded_search in row.name.casefold()), key=sort_key)
        if boundary is not None:
            matches = [row for row in matches if sort_key(row) > boundary]
        items = matches[:limit]
        folders = [*location.ancestors, *(row for row in items if isinstance(row, dto.ProjectFolderRow))]
        if location.folder is not None:
            folders.append(location.folder)
        populate_folder_counts(db, index, folders, archived, legacy_jobs)

        next_cursor = None
        if len(matches) > limit:
            next_cursor = urlsafe_b64encode(json.dumps([context, sort_key(items[-1])]).encode()).decode()
    return dto.ProjectContents(archived=archived, folder=location.folder, ancestors=location.ancestors,
                               items=items, has_children=bool(rows), next_cursor=next_cursor)


@router.get("/projects/file", response_class=StreamingResponse, responses=dto.FILE_RESPONSE)
def project_file(
    request: Request, name: str, parent_id: UUID | None = None, archived: bool = False,
    _user: User = Depends(browser_user),
):
    try:
        project_filename(name)
    except PathError as exc:
        raise ApiError(422, "invalid_path", str(exc)) from exc

    stream = None
    try:
        with request.app.state.sessions.begin() as db:
            index = checked_project_tree(request, db)
            location = project_location(db, index, parent_id, archived, has_legacy_storage(db))
            if location.directory is None:
                raise ApiError(404, "entry_not_found", "File not found")
            root = request.app.state.settings.server.file_root
            try:
                with open_directory(root, location.directory) as directory:
                    stream = open_regular_at(directory, name)
            except FileNotFoundError as exc:
                raise ApiError(404, "entry_not_found", "File not found") from exc
            except (OSError, PathError) as exc:
                raise folder_unavailable(location.directory, str(exc)) from exc
        return ProjectFileResponse(stream, name)
    except BaseException:
        if stream is not None:
            stream.close()
        raise


@router.get("/projects/{project_id}", response_model=dto.ProjectInfo, response_model_exclude_unset=True)
def project_detail(project_id: UUID, request: Request, _user: User = Depends(browser_user)):
    with request.app.state.sessions.begin() as db:
        index = project_tree(request, db)
        entry = tree_project(index, project_id)
        return tree_project_info(db, index, entry) if entry else project_info(db, get_project(db, project_id))


@router.patch("/projects/{project_id}", response_model=dto.ProjectInfo, response_model_exclude_unset=True)
def rename_project(project_id: UUID, request: Request, data: ProjectRename, _user: User = Depends(browser_user)):
    from orca_server.files.recovery import clear_move
    from orca_server.jobs.history import rename_tree_project

    state = request.app.state
    root = state.settings.server.file_root
    with state.sessions.begin() as db:
        index = checked_project_tree(request, db)
        entry = tree_project(index, project_id)
        if entry is None:
            raise ApiError(404, "project_not_found", "Project not found")
        entry, operation = rename_tree_project(db, root, state.volume_id, index, entry, data.name.strip(), data.revision)
        result = tree_project_info(db, index, entry)
    if operation:
        clear_move(root, operation)
    return result


@router.post("/projects/{project_id}/archive", response_model=dto.ProjectInfo, response_model_exclude_unset=True)
def archive_project(project_id: UUID, request: Request, data: ProjectArchive, user: User = Depends(browser_user)):
    from orca_server.files.recovery import clear_move
    from orca_server.jobs.history import archive_tree

    state = request.app.state
    root = state.settings.server.file_root
    with state.sessions.begin() as db:
        index = project_tree(request, db)
        entry = tree_project(index, project_id)
        if entry is None:
            raise ApiError(404, "project_not_found", "Project not found")
        entry, operation = archive_tree(db, root, state.volume_id, index, entry, data.archived, data.revision, user)
        result = tree_project_info(db, index, entry)
    if operation:
        clear_move(root, operation)
    return result


@router.delete("/projects/{project_id}", status_code=204)
def remove_project(project_id: UUID, request: Request, data: ProjectDelete, _user: User = Depends(browser_user)):
    from orca_server.files.recovery import clear_move
    from orca_server.jobs.history import delete_tree

    state = request.app.state
    root = state.settings.server.file_root
    with state.sessions.begin() as db:
        index = project_tree(request, db)
        entry = tree_project(index, project_id)
        if entry is None:
            raise ApiError(404, "project_not_found", "Project not found")
        operation = delete_tree(db, root, state.volume_id, index, entry, data.revision)
    clear_move(root, operation)
    return Response(status_code=204)


def download_tree(db, request, entry):
    from orca_server.files.download import prepare_download
    from orca_server.files.paths import PathError
    from orca_server.models.attempts import Reservation

    root = request.app.state.settings.server.file_root
    prefixes = {}
    for row in db.scalars(select(Reservation).where(Reservation.last_path.startswith(entry.path + "/", autoescape=True))):
        prefixes[f"{row.last_path}/logs/stdout.log"] = row.stdout_offset
        prefixes[f"{row.last_path}/logs/stderr.log"] = row.stderr_offset
    try:
        path = prepare_download(root, entry.path, prefixes)
    except (OSError, PathError) as exc:
        raise ApiError(503, "download_unavailable", "Could not prepare a consistent download",
                       {"relative_path": entry.relative_path, "reason": str(exc)}) from exc
    return TreeDownloadResponse(path, filename=f"{entry.name}.zip", media_type="application/zip")


@router.get("/projects/{project_id}/download", response_class=Response, responses={200: {"content": {"application/zip": {}}}})
def download_project(project_id: UUID, request: Request, _user: User = Depends(browser_user)):
    with request.app.state.sessions.begin() as db:
        entry = tree_project(project_tree(request, db), project_id)
        if entry is None:
            raise ApiError(404, "project_not_found", "Filesystem project not found")
        return download_tree(db, request, entry)
