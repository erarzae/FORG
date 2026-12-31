from typing import Protocol

from forg_api.execution.sandbox.models import (
    SandboxCommand,
    SandboxCommandResult,
    SandboxCreateRequest,
    SandboxFile,
    SandboxInfo,
    SandboxNetworkPolicy,
    SandboxStatus,
)


class SandboxProvider(Protocol):
    """Contract for isolated execution environments.

    ``sandbox_id`` is an opaque provider reference, suitable for storing as an
    execution run's ``sandbox_ref``. Operations on an unknown sandbox raise
    ``SandboxNotFoundError``; other provider failures raise a ``SandboxError``
    whose message is safe to show to users. Operations are never retried: when
    ``SandboxError.outcome_unknown`` is True, the request may have taken effect.
    """

    @property
    def provider_id(self) -> str: ...

    async def create(self, request: SandboxCreateRequest) -> SandboxInfo:
        """Create one sandbox without starting it.

        A new sandbox has unrestricted network access, so apply a network policy
        before anything starts it. Running a command starts it.

        If the outcome is unknown, or the call is cancelled, the sandbox may exist
        or may still appear. Reconcile using the requested name before sending
        another create. A later name conflict does not prove who created it.
        """

    async def get(self, sandbox_id: str) -> SandboxInfo: ...

    async def get_status(self, sandbox_id: str) -> SandboxStatus: ...

    async def set_network_policy(
        self, sandbox_id: str, policy: SandboxNetworkPolicy
    ) -> None:
        """Replace the outbound network policy.

        Returning means only that the provider accepted the request. Read the policy
        back before relying on it. A policy without rules is refused, because it
        would allow all traffic.
        """

    async def get_network_policy(self, sandbox_id: str) -> SandboxNetworkPolicy:
        """Read the configured outbound policy without starting the sandbox."""

    async def execute(
        self, sandbox_id: str, command: SandboxCommand
    ) -> SandboxCommandResult:
        """Run one command.

        A non-zero exit or a command timeout is a normal result, not an
        exception. An exception either means the command did not run or has
        ``outcome_unknown`` set; the latter is a ``SandboxExecutionError`` carrying
        any partial output. Cancelling the call also leaves the outcome unknown.
        """

    async def write_file(self, sandbox_id: str, file: SandboxFile) -> None:
        """Write one file, creating its directories. This starts a stopped sandbox.

        Returning means the provider reported the expected size, not that the
        content was verified. If the outcome is unknown, part of the file may exist.
        """

    async def stop(self, sandbox_id: str) -> SandboxInfo:
        """Stop running processes while keeping the sandbox filesystem."""

    async def delete(self, sandbox_id: str) -> None:
        """Permanently remove the sandbox and its filesystem."""
