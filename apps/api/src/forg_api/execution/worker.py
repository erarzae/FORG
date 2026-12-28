from typing import Protocol

from forg_api.execution.models import TaskExecutionRun


class ExecutionWorkerStore(Protocol):
    """Worker-facing lease surface; administrative cancellation is not exposed."""

    def claim(self, lease_seconds: int = 60) -> TaskExecutionRun | None: ...

    def renew_lease(
        self, execution_id: str, lease_token: str, lease_seconds: int = 60
    ) -> bool: ...


class SandboxProcessController(Protocol):
    """Future sandbox adapter must support cooperative process termination."""

    def terminate_execution_process(self, sandbox_ref: str, execution_id: str) -> None:
        """Request termination of the active process tree for this execution."""


class ExecutionWorkerFoundation:
    """Small durable worker boundary; intentionally performs no execution."""

    def __init__(self, repository: ExecutionWorkerStore, lease_seconds: int = 60) -> None:
        self.repository = repository
        self.lease_seconds = lease_seconds

    def claim_next(self) -> TaskExecutionRun | None:
        return self.repository.claim(self.lease_seconds)

    def renew(self, run: TaskExecutionRun) -> bool:
        if run.lease_token is None:
            return False
        return self.repository.renew_lease(
            run.id, run.lease_token, self.lease_seconds
        )

    def recover_interrupted(self) -> TaskExecutionRun | None:
        """Reclaims one run whose prior worker lease is absent or expired."""
        return self.claim_next()
