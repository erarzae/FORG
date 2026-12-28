from fastapi import APIRouter

from forg_api.api.v1.routes import health, knowledge, repositories, tasks

api_router = APIRouter()
api_router.include_router(health.router, tags=["system"])
api_router.include_router(knowledge.router, tags=["knowledge"])
api_router.include_router(tasks.router, prefix="/tasks", tags=["tasks"])
api_router.include_router(repositories.router, tags=["repositories"])
