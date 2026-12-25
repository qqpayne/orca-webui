from contextlib import asynccontextmanager
import asyncio
import logging
import os
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import SQLAlchemyError

from orca_server.api import health, session, projects, jobs, input, agent, computers, attempts, queues, dashboard, enrollment
from orca_server.api.errors import error_response, register_errors
from orca_server.api.dto import ErrorBody
from orca_server.auth.identity import sync_identities
from orca_server.config import ConfigError, Settings, load_settings
from orca_server.db import bind_volume, create_db_engine, session_factory
from orca_server.files.metadata import MetadataError
from orca_server.files.recovery import reconcile_moves, reconcile_storage
from orca_server.files.cleanup import collect_garbage, cleanup_abandoned, cleanup_trash
from orca_server.files.storage import Storage
from orca_server.files.tree import refresh_tree
from orca_server.files.volume import VolumeError, open_volume
from orca_server.jobs.dispatch import recover_reservations
from orca_server.jobs.queue import recover_submissions
from orca_server.jobs.tree_agent import recover_receipts
from orca_server.monitoring.ingest import recover_progress

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None, static_root: Path | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            app.state.settings = settings or load_settings()
            app.state.engine = create_db_engine(app.state.settings)
            app.state.sessions = session_factory(app.state.engine)
            app.state.login_limiter = session.LoginLimiter()
            storage = Storage(app.state.settings.server.file_root)
            app.state.volume_id = None
            app.state.storage_recovery_failures = 0
            try:
                marker = open_volume(storage.root)
                with app.state.sessions.begin() as db:
                    bind_volume(db, marker.id)
                    sync_identities(db, app.state.settings)
                app.state.file_operation_diagnostics = recover_submissions(app.state.sessions, storage.root, marker.id)
                app.state.file_operation_diagnostics.update(recover_reservations(app.state.sessions, storage.root, marker.id))
                app.state.file_operation_diagnostics.update(reconcile_moves(app.state.sessions, storage.root, marker.id))
                recover_receipts(app.state.sessions, storage.root, marker.id)
                with app.state.sessions.begin() as db:
                    app.state.file_tree = refresh_tree(db, storage.root, marker.id)
                app.state.volume_id = marker.id
                app.state.storage_recovery_failures = reconcile_storage(app.state.sessions, storage)
                if not app.state.storage_recovery_failures:
                    recover_progress(app.state.sessions, storage)
                    collect_garbage(app.state.sessions, storage)
                    cleanup_abandoned(app.state.sessions, storage)
                    cleanup_trash(app.state.sessions, storage.root, marker.id)
            except (MetadataError, VolumeError) as exc:
                logger.error("Storage volume rejected: %s", exc)
        except (ConfigError, SQLAlchemyError, OSError):
            logger.error("Server initialization failed; check configuration and database migration")
            if hasattr(app.state, "engine"):
                app.state.engine.dispose()
            raise RuntimeError("Server initialization failed") from None
        stop = asyncio.Event()

        async def parse_pending():
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=5)
                except TimeoutError:
                    if app.state.volume_id is None or app.state.storage_recovery_failures:
                        continue
                    try:
                        await asyncio.to_thread(open_volume, storage.root, expected_id=app.state.volume_id)
                        await asyncio.to_thread(recover_progress, app.state.sessions, storage)
                        await asyncio.to_thread(collect_garbage, app.state.sessions, storage)
                        await asyncio.to_thread(cleanup_abandoned, app.state.sessions, storage)
                        await asyncio.to_thread(cleanup_trash, app.state.sessions, storage.root, app.state.volume_id)
                    except (SQLAlchemyError, OSError, VolumeError):
                        logger.warning("Deferred progress recovery failed")

        worker = asyncio.create_task(parse_pending())
        try:
            yield
        finally:
            stop.set()
            await worker
            app.state.engine.dispose()

    app = FastAPI(title="ORCA WebUI", version="1", lifespan=lifespan, responses={
        status: {"model": ErrorBody} for status in (400, 401, 403, 404, 409, 410, 413, 422, 429, 503)
    })

    @app.middleware("http")
    async def require_volume(request: Request, call_next):
        path = request.url.path
        if path.startswith("/api/v1/") and not path.startswith("/api/v1/health/"):
            if app.state.volume_id is None:
                return error_response(503, "storage_unavailable", "Configured storage volume is unavailable")
            try:
                await asyncio.to_thread(open_volume, app.state.settings.server.file_root, expected_id=app.state.volume_id)
            except VolumeError:
                return error_response(503, "storage_unavailable", "Configured storage volume is unavailable")
        return await call_next(request)

    register_errors(app)
    app.include_router(health.router, prefix="/api/v1")
    app.include_router(session.router, prefix="/api/v1")
    app.include_router(projects.router, prefix="/api/v1")
    app.include_router(jobs.router, prefix="/api/v1")
    app.include_router(input.router, prefix="/api/v1")
    app.include_router(agent.router, prefix="/api/v1")
    app.include_router(enrollment.router, prefix="/api/v1")
    app.include_router(computers.router, prefix="/api/v1")
    app.include_router(queues.router, prefix="/api/v1")
    app.include_router(dashboard.router, prefix="/api/v1")
    app.include_router(attempts.router, prefix="/api/v1")
    root = (static_root or Path(os.environ.get("ORCA_STATIC_ROOT", "frontend/dist"))).resolve()
    if (root / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=root / "assets"), name="assets")

    @app.exception_handler(404)
    async def spa(request: Request, _error):
        path = request.url.path
        index = root / "index.html"
        if (
            request.method == "GET"
            and path != "/api" and not path.startswith(("/api/", "/assets/"))
            and index.is_file()
        ):
            return FileResponse(index, headers={"Cache-Control": "no-cache"})
        return error_response(404, "not_found", "Resource not found")

    return app


app = create_app()
