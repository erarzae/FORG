"""What the API needs for every kind of execution: running, reporting, and cancelling."""

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Literal

from pydantic import BaseModel

from forg_api.core.config import Settings
from forg_api.execution.admission import ExecutionAdmission
from forg_api.execution.lifecycle import SandboxLifecycleWorker
from forg_api.execution.models import (
    ExecutionEventType,
    ExecutionKind,
    ExecutionState,
    TaskExecutionEvent,
    TaskExecutionRun,
)
from forg_api.execution.sandbox.base import SandboxProvider
from forg_api.execution.sandbox.errors import SandboxError
from forg_api.execution.sandbox.factory import create_sandbox_provider
from forg_api.execution.sandbox.ledger import (
    CLEANUP_SANDBOX_STATES,
    SandboxLedgerState,
    SandboxRecord,
)
from forg_api.execution.state import TERMINAL_EXECUTION_STATES
from forg_api.storage.database import Database
from forg_api.storage.execution_repository import ExecutionRepository
from forg_api.storage.sandbox_repository import SandboxLedger, error_code

logger = logging.getLogger(__name__)

# The connectivity check's fixed command, as it is shown.
COMMAND_TEXT = r"printf 'FORG_SPRITES_EXECUTION_OK\n'"
# Long enough for the provider to confirm a deletion, or for one retry of it.
CLEANUP_WAIT_SECONDS = 120
CLEANUP_POLL_SECONDS = 2
# How often to look for a free place, and to note that waiting runs are not forgotten.
QUEUE_POLL_SECONDS = 2.0
QUEUE_NOTE_EVERY = timedelta(seconds=15)
# An unclaimed execution older than this has lost the request that would have started it.
UNCLAIMED_AFTER = timedelta(seconds=60)


def command_details(events: list[TaskExecutionEvent]) -> dict[str, Any]:
    for event in events:
        if event.event_type is ExecutionEventType.COMMAND_EXECUTION:
            return event.metadata
    return {}


class ExecutionStatus(BaseModel):
    """Whether a remote execution can be requested; checked without using the network."""

    state: Literal["not_configured", "ready"]
    provider: str
    message: str
    # Whether the signed-in account may change code in its own repositories, and whether it
    # may run a connectivity check. The routes decide both themselves.
    allowed: bool = False
    may_check: bool = False
    # Whether code may be changed in repositories that people connected.
    connected_repositories: bool = False


class ExecutionView(BaseModel):
    """What the API reports about one run. Lease tokens are never included."""

    id: str
    task_id: str
    kind: ExecutionKind
    state: ExecutionState
    # The latest thing that happened, in FORG's own words.
    message: str | None
    # Which version of the changes is being worked on, for a coding execution.
    round: int
    max_rounds: int
    active: bool
    # Nothing is working on this active run; requesting it again resumes it.
    interrupted: bool
    command: str | None
    sandbox_provider: str | None
    sandbox_state: SandboxLedgerState | None
    # The provider's or FORG's short code for what went wrong with the sandbox.
    sandbox_code: str | None
    requested_at: datetime | None
    started_at: datetime | None
    completed_at: datetime | None
    exit_code: int | None
    stdout: str | None
    stderr: str | None
    output_truncated: bool | None
    timed_out: bool
    duration_ms: int | None
    error_code: str | None
    error_message: str | None
    # Whether a sandbox may still exist: "pending", "deleted", "not_required", "unknown".
    cleanup_state: str


class ExecutionService:
    """Runs and reports executions of one kind."""

    kind: ExecutionKind
    # How many this process carries out side by side.
    parallel = 1

    def __init__(
        self,
        settings: Settings,
        database: Database,
        *,
        provider_factory: Callable[[Settings], SandboxProvider] = create_sandbox_provider,
        cleanup_wait_seconds: float = CLEANUP_WAIT_SECONDS,
    ) -> None:
        self.settings = settings
        self.database = database
        self.executions = ExecutionRepository(database)
        self.admission = ExecutionAdmission(settings)
        self.ledger = SandboxLedger(database)
        self.provider_factory = provider_factory
        self.cleanup_wait_seconds = cleanup_wait_seconds
        self._dispatching = False

    def status(self) -> ExecutionStatus:
        name = self.settings.sandbox_provider
        try:
            self.provider_factory(self.settings)
        except SandboxError as error:
            return ExecutionStatus(
                state="not_configured", provider=name, message=str(error)
            )
        return ExecutionStatus(
            state="ready",
            provider=name,
            message="Enabled. The connection is tested only when a check is requested.",
        )

    def _worker(self) -> SandboxLifecycleWorker:
        raise NotImplementedError

    def _timing(self) -> dict[str, float]:
        return {
            "provider_grace_seconds": self.settings.sprites_request_timeout_seconds + 30,
            "cleanup_lease_seconds": self.settings.sprites_request_timeout_seconds + 60,
        }

    async def run_requested(self) -> None:
        """Run every requested execution of this kind, waiting for places if necessary.

        One call at a time does this for the whole process. Another returns at once,
        because the first looks again after every run and before it stops.
        """
        if self._dispatching:
            return
        self._dispatching = True
        jobs: set[asyncio.Task[None]] = set()
        try:
            worker = self._worker()
            while True:
                while len(jobs) < self.parallel:
                    run = worker.claim_next()
                    if run is None:
                        break
                    jobs.add(asyncio.create_task(self._carry_out(worker, run)))
                if not self.executions.keep_waiting(self.kind, QUEUE_NOTE_EVERY) and not jobs:
                    break
                if jobs:
                    done, jobs = await asyncio.wait(
                        jobs,
                        timeout=QUEUE_POLL_SECONDS,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for job in done:
                        job.result()
                else:
                    await asyncio.sleep(QUEUE_POLL_SECONDS)
        except asyncio.CancelledError:
            for job in jobs:  # The process is stopping.
                job.cancel()
            raise
        except Exception as error:
            # The runs and sandboxes stay recorded, so a later request continues them.
            logger.error("Executions of %s stopped: %s", self.kind, error_code(error))
        finally:
            self._dispatching = False
            if jobs:
                await asyncio.gather(*jobs, return_exceptions=True)

    async def _carry_out(
        self, worker: SandboxLifecycleWorker, run: TaskExecutionRun
    ) -> None:
        await worker.run_claimed(run)
        await self._confirm_cleanup(worker, run.id)

    async def _confirm_cleanup(
        self, worker: SandboxLifecycleWorker, execution_id: str
    ) -> None:
        """Wait until the provider confirms that the execution's sandbox is gone."""
        deadline = asyncio.get_running_loop().time() + self.cleanup_wait_seconds
        while any(
            record.state in CLEANUP_SANDBOX_STATES
            for record in self.ledger.list_for_execution(execution_id)
        ):
            if asyncio.get_running_loop().time() >= deadline:
                logger.warning(
                    "The sandbox of execution %s is not confirmed deleted.", execution_id
                )
                return
            await asyncio.sleep(CLEANUP_POLL_SECONDS)
            await worker.clean_up()

    def _run_of(self, task_id: str, execution_id: str) -> TaskExecutionRun | None:
        run = self.executions.get(execution_id)
        return run if run is not None and run.task_id == task_id else None

    def cancel(self, task_id: str, execution_id: str) -> ExecutionView | None:
        """Ask for a stop. The worker abandons what it is doing and deletes the sandbox."""
        run = self._run_of(task_id, execution_id)
        return self._view(self.executions.request_cancellation(run.id)) if run else None

    def latest(self, task_id: str) -> ExecutionView | None:
        run = self.executions.latest_for_task(task_id)
        return self._view(run) if run else None

    def _view(self, run: TaskExecutionRun) -> ExecutionView:
        events = self.executions.list_events(run.id, limit=500)
        check = run.kind is ExecutionKind.CONNECTIVITY_CHECK
        details = command_details(events) if check else {}
        sandboxes = self.ledger.list_for_execution(run.id)
        sandbox = sandboxes[-1] if sandboxes else None
        active = run.state not in TERMINAL_EXECUTION_STATES
        return ExecutionView(
            id=run.id,
            task_id=run.task_id,
            kind=run.kind,
            state=run.state,
            message=events[-1].safe_message if events else None,
            round=run.current_step,
            max_rounds=run.total_steps,
            active=active,
            interrupted=active and self._interrupted(run),
            command=COMMAND_TEXT if check else None,
            sandbox_provider=sandbox.provider if sandbox else None,
            sandbox_state=sandbox.state if sandbox else None,
            sandbox_code=self._sandbox_problem(run, sandbox) if sandbox else None,
            requested_at=events[0].created_at if events else None,
            started_at=run.started_at,
            completed_at=run.completed_at,
            exit_code=details.get("exit_code"),
            stdout=details.get("stdout"),
            stderr=details.get("stderr"),
            output_truncated=details.get("output_truncated"),
            timed_out=run.safe_error_code == "command_timed_out",
            duration_ms=details.get("duration_ms"),
            error_code=run.safe_error_code,
            error_message=run.safe_error_message,
            cleanup_state=run.cleanup_state,
        )

    def _sandbox_problem(
        self, run: TaskExecutionRun, sandbox: SandboxRecord
    ) -> str | None:
        """Prefer the original cause; cleanup later replaces the record's last code."""
        if run.safe_error_code is not None:
            causes = [record.code for record in self.ledger.list_runs(sandbox.id)]
            causes += [event.code for event in self.ledger.list_events(sandbox.id)]
            for code in causes:
                if code is not None and code != "execution_finished":
                    return code
        if sandbox.state in CLEANUP_SANDBOX_STATES and sandbox.deletion_failures:
            return sandbox.last_code
        return None

    def _interrupted(self, run: TaskExecutionRun) -> bool:
        now = datetime.now(timezone.utc)
        if run.lease_expires_at is not None:
            return run.lease_expires_at <= now
        return not self._dispatching and now - run.updated_at > UNCLAIMED_AFTER
