"""FORG's own connectivity check: one fixed, harmless command in one real sandbox.

It runs only after an explicit request, through the ordinary lifecycle worker, so leases,
cancellation, the locked-down network policy, the ledger, and cleanup all apply. The
command is a constant: nothing a caller, a task, or a plan says can change it, which is
why it needs no approved specification. No repository content is sent.
"""

from dataclasses import dataclass
import sqlite3
from typing import Any

from forg_api.execution.lifecycle import SandboxLifecycleWorker, _RunFailed
from forg_api.execution.models import (
    CONNECTIVITY_CHECK_DIGEST,
    ExecutionCreate,
    ExecutionKind,
    TaskExecutionRun,
)
from forg_api.execution.sandbox.ledger import SandboxRecord
from forg_api.execution.sandbox.models import SandboxCommand, SandboxCommandResult
from forg_api.execution.service import (
    COMMAND_TEXT,
    ExecutionService,
    ExecutionStatus,
    ExecutionView,
    command_details,
)
from forg_api.execution.state import TERMINAL_EXECUTION_STATES
from forg_api.storage.execution_repository import (
    ActiveExecutionExistsError,
    looks_secret,
)

__all__ = [
    "COMMAND_TEXT",
    "ConnectivityCheckService",
    "ConnectivityCheckWorker",
    "ExecutionStatus",
    "ExecutionView",
]

EXPECTED_OUTPUT = "FORG_SPRITES_EXECUTION_OK\n"
# Sent as arguments, without a shell; printf itself turns \n into a newline.
CHECK_COMMAND = SandboxCommand(
    argv=("printf", r"FORG_SPRITES_EXECUTION_OK\n"),
    timeout_seconds=60,
    # Even fully escaped, both streams then fit in one execution event.
    max_output_bytes=150,
)


@dataclass(frozen=True)
class _Check:
    required_verification: bool = True


class ConnectivityCheckWorker(SandboxLifecycleWorker):
    """The lifecycle worker, limited to runs of the connectivity check."""

    running_message = "Running the connectivity check."
    success_message = "The sandbox returned the expected output."

    kind = ExecutionKind.CONNECTIVITY_CHECK

    # --- What may run: the constant above, instead of an approved specification ---

    def _authorized_commands(self, run: TaskExecutionRun) -> tuple[Any, ...]:
        self._authorize_now(run)
        return (_Check(),)

    @staticmethod
    def _sandbox_command(approved: object) -> SandboxCommand:
        return CHECK_COMMAND

    def _authorize_now(self, run: TaskExecutionRun) -> None:  # type: ignore[override]
        self._require_check(self.executions.require_active(run.id, self._token(run)))

    def _authorize(self, connection: sqlite3.Connection, run: TaskExecutionRun) -> None:
        self._require_check(
            self.executions.check_active(connection, run.id, self._token(run))
        )

    @staticmethod
    def _require_check(run: TaskExecutionRun) -> None:
        if run.plan_digest != CONNECTIVITY_CHECK_DIGEST:
            raise _RunFailed("approval_mismatch")

    # --- No repository ------------------------------------------------------------

    async def _prepare_repository(self, run: TaskExecutionRun) -> None:
        return None

    async def _transfer_repository(
        self, run: TaskExecutionRun, sandbox: SandboxRecord, bundle: object
    ) -> None:
        self._record_transfer(
            run, "A connectivity check sends no repository files.", "not_required"
        )

    # --- Result -------------------------------------------------------------------

    def _is_expected(self, result: SandboxCommandResult) -> bool:
        return result.stdout == EXPECTED_OUTPUT

    def _output_details(
        self, result: SandboxCommandResult
    ) -> dict[str, str | int | float | bool | None]:
        # The provider may ignore the limit, so it is applied again before storing.
        limit = CHECK_COMMAND.max_output_bytes
        streams = {}
        for name in ("stdout", "stderr"):
            data = getattr(result, name).encode("utf-8", errors="replace")[:limit]
            text = data.decode("utf-8", errors="ignore")
            streams[name] = "(withheld)" if looks_secret(text) else text
        return {
            **streams,
            "output_truncated": result.output_truncated
            or not self._within_limit(result, limit or 0),
            "timed_out": result.timed_out,
        }

    def _require_recorded_success(
        self, run: TaskExecutionRun, sandbox: SandboxRecord, count: int, transferred: bool
    ) -> None:
        super()._require_recorded_success(run, sandbox, count, transferred)
        # After a crash the ledger can say "exit 0" although no output was recorded.
        if command_details(self.executions.list_events(run.id)).get("stdout") != EXPECTED_OUTPUT:
            raise _RunFailed("verification_incomplete")


class ConnectivityCheckService(ExecutionService):
    kind = ExecutionKind.CONNECTIVITY_CHECK

    def _worker(self) -> ConnectivityCheckWorker:
        return ConnectivityCheckWorker(
            self.database, self.provider_factory(self.settings), **self._timing()
        )

    def request(
        self, task_id: str, idempotency_key: str | None = None, user_id: str | None = None
    ) -> ExecutionView:
        """Record a check, or return the task's active one so that it is resumed.

        A repeated key returns the run it started before, even if that has finished.
        Raises ``SandboxError`` and records nothing while execution is not configured.
        """
        self.provider_factory(self.settings)
        try:
            run = self.executions.create(
                ExecutionCreate(
                    task_id=task_id,
                    plan_digest=CONNECTIVITY_CHECK_DIGEST,
                    idempotency_key=idempotency_key,
                    requested_by_user_id=user_id,
                ),
                self.admission,
            )
        except ActiveExecutionExistsError:
            current = self.executions.latest_for_task(task_id)
            if (
                current is None
                or current.plan_digest != CONNECTIVITY_CHECK_DIGEST
                or current.state in TERMINAL_EXECUTION_STATES
            ):
                raise
            run = current
        return self._view(run)
