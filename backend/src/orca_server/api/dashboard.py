from fastapi import APIRouter, Depends, Request

from orca_server.api import dto
from orca_server.api.projects import project_tree
from orca_server.auth.dependencies import browser_user
from orca_server.jobs.queries import dashboard
from orca_server.models.identity import User

router = APIRouter(tags=['dashboard'])


@router.get('/dashboard', response_model=dto.DashboardInfo, response_model_exclude_unset=True)
def get_dashboard(request: Request, _user: User = Depends(browser_user)):
    with request.app.state.sessions.begin() as db:
        return dashboard(db, request.app.state.settings.server.heartbeat_seconds, project_tree(request, db))
