"""Shared FastAPI dependencies that are not owned by a single route module."""

from functools import lru_cache
from typing import Annotated

from fastapi import Depends, HTTPException

from forg_api.core.config import get_settings
from forg_api.execution.sandbox import (
    SandboxError,
    SandboxProvider,
    create_sandbox_provider,
)


@lru_cache
def _configured_sandbox_provider() -> SandboxProvider:
    return create_sandbox_provider(get_settings())


def get_sandbox_provider() -> SandboxProvider:
    """Resolve the provider on demand, so disabled sandboxes affect no other route."""
    try:
        return _configured_sandbox_provider()
    except SandboxError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


SandboxProviderDependency = Annotated[SandboxProvider, Depends(get_sandbox_provider)]
