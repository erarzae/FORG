from typing import Protocol

from forg_api.execution.sandbox.models import (
    SandboxCommand,
    SandboxCommandResult,
    SandboxCreateRequest,
    SandboxInfo,
    SandboxStatus,
)


class SandboxProvider(Protocol):
    """Contract for isolated execution environments.

    ``sandbox_id`` is an opaque provider reference, suitable for storing as an
    execution run's ``sandbox_ref``. Operations on an unknown sandbox raise
    ``SandboxNotFoundError``; other provider failures raise a ``SandboxError``
    whose message is safe to show to users.
    """

    @property
    def provider_id(self) -> str: ...

    async def create(self, request: SandboxCreateRequest) -> SandboxInfo: ...

    async def get(self, sandbox_id: str) -> SandboxInfo: ...

    async def get_status(self, sandbox_id: str) -> SandboxStatus: ...

    async def execute(
        self, sandbox_id: str, command: SandboxCommand
    ) -> SandboxCommandResult:
        """Run one command.

        A non-zero exit or a command timeout is a normal result, not an
        exception. Exceptions mean the outcome could not be determined.
        """

    async def stop(self, sandbox_id: str) -> SandboxInfo:
        """Stop running processes while keeping the sandbox filesystem."""

    async def delete(self, sandbox_id: str) -> None:
        """Permanently remove the sandbox and its filesystem."""
