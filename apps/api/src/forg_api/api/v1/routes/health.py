from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel

from forg_api.agent.providers.factory import create_planning_provider
from forg_api.core.config import Settings, get_settings
from forg_api.execution.sandbox.errors import SandboxError
from forg_api.execution.sandbox.factory import create_sandbox_provider

router = APIRouter()


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    service: str = "forg-api"
    # What the configuration selects. Nothing here says that a provider would answer.
    agent_runtime: Literal["sprite", "backend", "not_configured"]
    planner: Literal["configured", "not_configured"]


def _agent_runtime(settings: Settings) -> Literal["sprite", "backend", "not_configured"]:
    try:
        create_sandbox_provider(settings)
    except SandboxError:
        return "not_configured"
    return settings.agent_runtime


def _planner(settings: Settings) -> Literal["configured", "not_configured"]:
    return "configured" if create_planning_provider(settings).configured else "not_configured"


@router.get("/health", response_model=HealthResponse)
async def health_check() -> HealthResponse:
    """Report that the API answers and what is configured, without contacting a provider."""
    settings = get_settings()
    return HealthResponse(agent_runtime=_agent_runtime(settings), planner=_planner(settings))
