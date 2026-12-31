from fastapi import APIRouter, Depends

from forg_api.api.v1.routes import (
    admin,
    executions,
    github,
    health,
    knowledge,
    me,
    repositories,
    tasks,
)
from forg_api.auth.dependencies import require_admin, require_identity, require_member

# Routes that work before someone has access to FORG. Keep this list short.
_open = APIRouter()
_open.include_router(me.router, tags=["account"])

# Everything else. This also checks who owns the {task_id} or {repository_id} in a path,
# so that new routes are protected without having to remember it.
_members = APIRouter(dependencies=[Depends(require_member)])
_members.include_router(health.router, tags=["system"])
_members.include_router(knowledge.router, tags=["knowledge"])
_members.include_router(executions.router, tags=["executions"])
_members.include_router(tasks.router, prefix="/tasks", tags=["tasks"])
_members.include_router(github.router, prefix="/github", tags=["github"])
_members.include_router(repositories.router, tags=["repositories"])

_administrators = APIRouter(dependencies=[Depends(require_admin)])
_administrators.include_router(admin.router, tags=["administration"])

# Every route needs a signed-in user whose account is not suspended.
api_router = APIRouter(dependencies=[Depends(require_identity)])
for _router in (_open, _members, _administrators):
    api_router.include_router(_router)
