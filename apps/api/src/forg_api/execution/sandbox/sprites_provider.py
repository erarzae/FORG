from typing import NoReturn

from forg_api.execution.sandbox.errors import SandboxUnavailableError
from forg_api.execution.sandbox.models import (
    SandboxCommand,
    SandboxCommandResult,
    SandboxCreateRequest,
    SandboxInfo,
    SandboxStatus,
)


class SpritesSandboxProvider:
    """Configured Fly.io Sprites 2 adapter placeholder.

    It performs no network access. Every operation fails explicitly until the
    HTTP client is implemented; the token is backend-only and never logged.
    """

    provider_id = "sprites"

    def __init__(
        self,
        *,
        api_token: str,
        api_base_url: str,
        api_version: str,
        region: str,
        request_timeout_seconds: float,
        command_timeout_seconds: float,
    ) -> None:
        self._api_token = api_token
        self.api_base_url = api_base_url
        self.api_version = api_version
        self.region = region
        self.request_timeout_seconds = request_timeout_seconds
        self.command_timeout_seconds = command_timeout_seconds

    async def create(self, request: SandboxCreateRequest) -> SandboxInfo:
        self._not_implemented("create")

    async def get(self, sandbox_id: str) -> SandboxInfo:
        self._not_implemented("get")

    async def get_status(self, sandbox_id: str) -> SandboxStatus:
        self._not_implemented("get_status")

    async def execute(
        self, sandbox_id: str, command: SandboxCommand
    ) -> SandboxCommandResult:
        self._not_implemented("execute")

    async def stop(self, sandbox_id: str) -> SandboxInfo:
        self._not_implemented("stop")

    async def delete(self, sandbox_id: str) -> None:
        self._not_implemented("delete")

    @staticmethod
    def _not_implemented(operation: str) -> NoReturn:
        raise SandboxUnavailableError(
            f"Sprites sandbox operation '{operation}' is not implemented yet."
        )
