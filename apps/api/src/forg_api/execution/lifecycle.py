"""Runs one approved execution specification in one locked-down sandbox.

Nothing starts this worker for approved commands: there is no API route, command, or
background task, and ``create_lifecycle_worker`` refuses while sandboxes are disabled. It never completes
a task: a successful execution means only that the approved commands succeeded.

``execution/connectivity.py`` extends it for FORG's own connectivity check, and
``execution/coding.py`` for changes to a repository. Both are started through the API.
"""

import asyncio
from collections.abc import Awaitable
from datetime import timedelta
import hmac
import logging
import sqlite3
from typing import Any, TypeVar

from forg_api.core.config import Settings
from forg_api.execution.authorization import REFUSALS
from forg_api.execution.models import (
    ExecutionEventType,
    ExecutionResult,
    ExecutionState,
    TaskExecutionRun,
)
from forg_api.execution.sandbox.base import SandboxProvider
from forg_api.execution.sandbox.cleanup import SandboxCleanupService
from forg_api.execution.sandbox.errors import SandboxError
from forg_api.execution.sandbox.factory import create_sandbox_provider
from forg_api.execution.sandbox.ledger import (
    InvalidSandboxTransitionError,
    SandboxLedgerConflictError,
    SandboxLedgerState,
    SandboxRecord,
    SandboxRunState,
)
from forg_api.execution.sandbox.models import (
    MAX_COMMAND_OUTPUT_BYTES,
    RepositorySandboxCommand,
    SandboxCommand,
    SandboxCommandResult,
)
from forg_api.execution.sandbox.provisioning import (
    SandboxProvisioningService,
    verify_network_policy,
)
from forg_api.execution.sandbox.transfer import (
    RUN_ENVIRONMENT,
    WORKSPACE_ROOT,
    RepositoryBundle,
    RepositoryTransferError,
    TransferLimits,
    build_bundle,
)
from forg_api.execution.specification import (
    ExecutionCommand,
    ExecutionSpecification,
    SpecificationError,
    SpecificationExpiredError,
    SpecificationNotApprovedError,
    SpecificationRevokedError,
    StoredSpecification,
)
from forg_api.execution.state import InvalidExecutionTransitionError
from forg_api.execution.worker import ExecutionWorkerFoundation
from forg_api.repositories.storage import open_snapshot_storage
from forg_api.repositories.workspaces import (
    SnapshotUnavailableError,
    TaskWorkspaceResolver,
)
from forg_api.storage.database import Database
from forg_api.storage.execution_repository import (
    ExecutionCancelledError,
    ExecutionLeaseLostError,
    ExecutionNotFoundError,
    ExecutionRepository,
)
from forg_api.storage.repository_repository import RepositoryRepository
from forg_api.storage.sandbox_repository import SandboxLedger, error_code
from forg_api.storage.specification_repository import SpecificationRepository

logger = logging.getLogger(__name__)

T = TypeVar("T")

TRANSFER_KEY = "repository-transfer"
DEFAULT_APPROVAL_MAX_AGE = timedelta(hours=24)

_STAGES = (
    ExecutionState.ACCEPTED,
    ExecutionState.PROVISIONING,
    ExecutionState.PREPARING,
    ExecutionState.RUNNING,
    ExecutionState.VERIFYING,
)
# Fixed texts, so nothing from a provider, command, or repository can be stored.
_FAILURES = {
    "approval_expired": "The approval of the execution specification has expired.",
    "approval_mismatch": "The execution was created for a different specification.",
    "approval_missing": "The execution specification is not approved.",
    "approval_revoked": "The approval of the execution specification was revoked.",
    "specification_invalid": "The execution specification could not be verified.",
    "network_policy_unconfirmed": "The sandbox network policy could not be confirmed.",
    "repository_empty": "The repository has no files that can be transferred.",
    "repository_too_large": "The repository exceeds the transfer limits.",
    "repository_transfer_conflict": "A different transfer was already recorded.",
    "repository_transfer_failed": "The repository could not be placed in the sandbox.",
    "repository_transfer_unknown": "It is not known whether the repository transfer "
    "finished.",
    "repository_unsafe": "The repository contains a link or an unsafe path.",
    "sandbox_not_ready": "The sandbox is not ready for commands.",
    "agent_failed": "The agent in the sandbox stopped without a usable result.",
    "agent_out_of_time": "The agent did not finish within its time limit.",
    "connector_denied": "The access policy of the model connector refuses this sandbox.",
    "connector_missing": "No model connector is available to the sandbox. Set one up in "
    "Sprites and allow names that start with forg-.",
    "connector_unreachable": "The sandbox could not reach the connector gateway.",
    "changes_not_applied": "The changes could not be written in the sandbox.",
    "changes_refused": "The proposed changes were not usable or not approved.",
    "checks_failed": "The changes were made, but the approved checks did not pass.",
    "dependencies_missing": "An approved check needs packages that the repository lacks.",
    "diff_too_large": "The changes are too large to review.",
    "diff_untrusted": "The files in the sandbox are not the ones FORG wrote.",
    "file_not_editable": "An approved file is too large, is not text, or was withheld.",
    "model_busy": "The model was overloaded and gave no answer. Try again shortly.",
    "model_quota_exhausted": "The Gemini quota is used up, so waiting a minute does not help. "
    "Daily quotas reset at midnight Pacific time. Whoever runs FORG can use a Gemini project "
    "with billing.",
    "model_rate_limited": "Gemini's limit of requests per minute was reached, also after "
    "waiting. Try again in a few minutes.",
    "generation_failed": "The changes could not be generated. Try again later.",
    **REFUSALS,
    "repository_required": "A coding execution needs a task with a repository.",
    "worker_interrupted": "The execution was interrupted, for example by a restart.",
    "workspace_changed": "A check altered the changed files, so its result means nothing.",
    "command_conflict": "A different command was already recorded for this step.",
    "command_failed": "A command failed.",
    "command_not_run": "A command was refused before it ran.",
    "command_outcome_unknown": "It is not known whether a command finished.",
    "command_timed_out": "A command exceeded its approved time limit.",
    "output_limit_exceeded": "A command returned more output than was approved.",
    "unexpected_output": "The command did not return the expected output.",
    "verification_incomplete": "Not every command is recorded as successful.",
    "worker_error": "The worker failed unexpectedly.",
}


class _RunFailed(Exception):
    def __init__(
        self,
        code: str,
        verification: str = "not_run",
        result: ExecutionResult | None = None,
    ) -> None:
        super().__init__(_FAILURES[code])
        self.code = code
        self.verification = verification
        self.result = result


class SandboxLifecycleWorker(ExecutionWorkerFoundation):
    """Takes claimed executions from provisioning to cleanup, one per call.

    Every write to an execution is fenced by its lease. A worker that loses the lease
    stops without touching the execution or its sandbox, which then belong to whoever
    claims the execution next.
    """

    running_message = "Running the approved commands."
    # How often to notice a cancellation during a long operation, which is then abandoned.
    # None means only between operations.
    cancel_poll_seconds: float | None = None
    success_message = "All approved commands succeeded. This does not complete the task."

    def __init__(
        self,
        database: Database,
        provider: SandboxProvider,
        *,
        lease_seconds: int = 60,
        renew_seconds: float | None = None,
        approval_max_age: timedelta = DEFAULT_APPROVAL_MAX_AGE,
        provider_grace_seconds: float = 60,
        cleanup_lease_seconds: float = 120,
        snapshots: TaskWorkspaceResolver | None = None,
        transfer_limits: TransferLimits = TransferLimits(),
    ) -> None:
        self.executions = ExecutionRepository(database)
        super().__init__(self.executions, lease_seconds)
        self.specifications = SpecificationRepository(database)
        self.ledger = SandboxLedger(database)
        self.provider = provider
        self.provisioning = SandboxProvisioningService(self.ledger, provider)
        self.cleanup = SandboxCleanupService(
            self.ledger, provider, lease_seconds=cleanup_lease_seconds
        )
        self.renew_seconds = lease_seconds / 3 if renew_seconds is None else renew_seconds
        self.approval_max_age = approval_max_age
        # Allowed on top of a command's own limit for the provider to answer.
        self.provider_grace_seconds = provider_grace_seconds
        self.repositories = RepositoryRepository(database)
        self.snapshots = snapshots
        self.transfer_limits = transfer_limits

    async def run_once(self) -> TaskExecutionRun | None:
        """Process at most one execution, then clean up whatever is due."""
        run = self.claim_next()
        if run is None:
            await self.clean_up()
            return None
        return await self.run_claimed(run)

    async def run_claimed(self, run: TaskExecutionRun) -> TaskExecutionRun | None:
        """Carry out an execution that this worker has claimed."""
        await self._process(run)
        await self.clean_up()
        return self.executions.get(run.id)

    async def clean_up(self) -> int:
        """Queue sandboxes of ended executions, then delete those that are due.

        Both steps are persisted, so this also finishes what a crashed worker left.
        """
        self.ledger.request_finished_cleanup()
        return await self.cleanup.run_once()

    # --- One execution ------------------------------------------------------

    async def _process(self, run: TaskExecutionRun) -> None:
        failure: _RunFailed | None = None
        try:
            try:
                await self._execute(run)
                return
            except ExecutionCancelledError:
                pass
            except (ExecutionLeaseLostError, ExecutionNotFoundError):
                raise
            except _RunFailed as error:
                failure = error
            except SpecificationError as error:
                failure = _RunFailed(self._approval_code(error))
            except Exception as error:
                logger.error("Execution %s failed: %s", run.id, error_code(error))
                failure = _RunFailed("worker_error")
            self._finish(run, failure)
        except (ExecutionLeaseLostError, ExecutionNotFoundError) as error:
            # The execution belongs to another worker now, or no longer exists.
            logger.warning("Worker left execution %s: %s", run.id, error_code(error))

    async def _execute(self, run: TaskExecutionRun) -> None:
        commands = self._authorized_commands(run)
        # Checked before provisioning, so an unusable repository creates no sandbox.
        bundle = await self._prepare_repository(run)
        sandbox = await self._open_sandbox(run, bundle)
        self._advance(
            run,
            ExecutionState.RUNNING,
            ExecutionEventType.AGENT_ACTIVITY,
            self.running_message,
        )
        # The last command is always a verification, so this stage is always reached.
        verification_start = len(commands)
        while (
            verification_start and commands[verification_start - 1].required_verification
        ):
            verification_start -= 1
        for index in range(len(commands)):
            if index >= verification_start:
                self._advance(
                    run,
                    ExecutionState.VERIFYING,
                    ExecutionEventType.AGENT_ACTIVITY,
                    "Running the required verification.",
                )
            await self._run_command(run, sandbox, index)
            self.executions.record_progress(
                run.id,
                self._token(run),
                current_step=index + 1,
                total_steps=len(commands),
            )

        self._require_recorded_success(run, sandbox, len(commands), bundle is not None)
        self._authorize_now(run)
        self._transition(
            run,
            ExecutionState.SUCCEEDED,
            ExecutionEventType.COMPLETION,
            self.success_message,
            {"outcome": "succeeded"},
            verification_state="passed",
            cleanup_state="pending",
        )

    async def _open_sandbox(
        self, run: TaskExecutionRun, bundle: RepositoryBundle | None
    ) -> SandboxRecord:
        """Provision the run's only sandbox and place the repository in it."""
        self._advance(
            run,
            ExecutionState.PROVISIONING,
            ExecutionEventType.SANDBOX_PROVISIONING,
            "Provisioning a sandbox.",
            {"provider": self.provider.provider_id},
        )
        sandbox = await self._provision(run)
        self._authorize_now(run)
        self.executions.attach_sandbox(
            run.id,
            self._token(run),
            provider=sandbox.provider,
            sandbox_ref=sandbox.sandbox_ref,
        )
        self._advance(
            run,
            ExecutionState.PREPARING,
            ExecutionEventType.REPOSITORY_PREPARATION,
            "Preparing the workspace.",
        )
        await self._transfer_repository(run, sandbox, bundle)
        return sandbox

    async def _provision(self, run: TaskExecutionRun) -> SandboxRecord:
        try:
            # The key makes a later worker reuse this sandbox, never create a second.
            record = await self._keep_lease(
                run,
                self.provisioning.provision(
                    idempotency_key=f"execution:{run.id}", execution_id=run.id
                ),
            )
        except (InvalidSandboxTransitionError, SandboxLedgerConflictError):
            raise _RunFailed("sandbox_not_ready") from None
        if (
            record.state is not SandboxLedgerState.READY
            or record.execution_id != run.id
            or record.provider != self.provider.provider_id
        ):
            raise _RunFailed("sandbox_not_ready")
        return record

    async def _prepare_repository(
        self, run: TaskExecutionRun
    ) -> RepositoryBundle | None:
        """Pack the approved snapshot, or return None if the task has no repository."""
        if self.repositories.get_task_association(run.task_id) is None:
            return None
        if self.snapshots is None:
            raise _RunFailed("repository_unavailable")
        snapshots = self.snapshots

        def build() -> RepositoryBundle:
            snapshot = snapshots.attached_snapshot(run.task_id)
            if snapshot is None:
                raise RepositoryTransferError("repository_unavailable")
            return build_bundle(*snapshot, self.transfer_limits)

        try:
            return await self._keep_lease(run, asyncio.to_thread(build))
        except SnapshotUnavailableError:
            raise _RunFailed("repository_unavailable") from None
        except RepositoryTransferError as error:
            raise _RunFailed(error.code) from None

    async def _transfer_repository(
        self,
        run: TaskExecutionRun,
        sandbox: SandboxRecord,
        bundle: RepositoryBundle | None,
    ) -> None:
        """Place the snapshot in the sandbox at most once.

        The whole transfer is one ledger record, written before the first upload. If
        it was started but not recorded as successful, nothing is sent again: the
        execution fails and the sandbox is deleted.
        """
        if bundle is None:
            self._record_transfer(
                run, "The task has no repository; nothing was transferred.", "not_required"
            )
            return
        command = bundle.install_command()

        def authorize(connection: sqlite3.Connection) -> None:
            self._authorize(connection, run)
            row = connection.execute(
                "SELECT repository_snapshot_digest FROM tasks WHERE id = ?",
                (run.task_id,),
            ).fetchone()
            # The approval check above bound the task's digest to the approval.
            if row["repository_snapshot_digest"] != bundle.snapshot_digest:
                raise _RunFailed("repository_unavailable")

        try:
            record, is_new = self.ledger.begin_run(
                sandbox.id, TRANSFER_KEY, command, authorize=authorize
            )
        except InvalidSandboxTransitionError:
            raise _RunFailed("sandbox_not_ready") from None
        except SandboxLedgerConflictError:
            raise _RunFailed("repository_transfer_conflict") from None
        if not is_new:
            if record.state is SandboxRunState.SUCCEEDED and record.exit_code == 0:
                return
            raise _RunFailed("repository_transfer_unknown")

        try:
            result = await self._keep_lease(run, self._upload(run, sandbox, bundle))
        except BaseException as error:
            try:
                state = self.ledger.record_run_error(record.id, error).state
            except InvalidSandboxTransitionError:
                state = SandboxRunState.UNKNOWN  # Closed when the sandbox was deleted.
            if isinstance(error, SandboxError | TimeoutError):
                logger.warning(
                    "The transfer of execution %s failed: %s", run.id, error_code(error)
                )
                raise _RunFailed(
                    "repository_transfer_failed"
                    if state is SandboxRunState.NOT_RUN
                    else "repository_transfer_unknown"
                ) from None
            raise
        try:
            state = self.ledger.finish_run(record.id, result).state
        except InvalidSandboxTransitionError:
            raise _RunFailed("repository_transfer_unknown") from None
        if state is not SandboxRunState.SUCCEEDED:
            raise _RunFailed("repository_transfer_failed")
        self._record_transfer(
            run,
            f"Transferred {bundle.file_count} files ({bundle.total_bytes} bytes) and "
            f"verified their hashes. Left out {bundle.withheld_count} sensitive files.",
            "transferred",
        )

    async def _upload(
        self, run: TaskExecutionRun, sandbox: SandboxRecord, bundle: RepositoryBundle
    ) -> SandboxCommandResult:
        """Send every part once, in order, then install. Nothing is retried."""
        async with asyncio.timeout(self.provider_grace_seconds):
            policy = await verify_network_policy(self.provider, sandbox.sandbox_ref)
        if not policy.verified:
            raise _RunFailed("network_policy_unconfirmed")
        for file in bundle.uploads():
            self._authorize_transfer(run, sandbox)
            async with asyncio.timeout(self.provider_grace_seconds):
                await self.provider.write_file(sandbox.sandbox_ref, file)
        self._authorize_transfer(run, sandbox)
        command = bundle.install_command()
        assert command.timeout_seconds is not None
        async with asyncio.timeout(command.timeout_seconds + self.provider_grace_seconds):
            return await self.provider.execute(sandbox.sandbox_ref, command)

    def _authorize_transfer(self, run: TaskExecutionRun, sandbox: SandboxRecord) -> None:
        """Repeat every check before each request that places files in the sandbox."""
        self._authorize_now(run)
        try:
            self.ledger.require_ready(sandbox.id)
        except InvalidSandboxTransitionError:
            raise _RunFailed("sandbox_not_ready") from None

    async def _run_command(
        self, run: TaskExecutionRun, sandbox: SandboxRecord, index: int
    ) -> None:
        # Read again for every command; an earlier answer is never reused.
        approved = self._authorized_commands(run)[index]
        command = self._sandbox_command(approved)
        try:
            record, is_new = self.ledger.begin_run(
                sandbox.id,
                f"command-{index + 1}",
                command,
                authorize=lambda connection: self._authorize(connection, run),
            )
        except InvalidSandboxTransitionError:
            raise _RunFailed("sandbox_not_ready") from None
        except SandboxLedgerConflictError:
            raise _RunFailed("command_conflict") from None
        if is_new:
            state, exit_code, result = await self._send(
                run, sandbox, record.id, command
            )
        else:
            # An earlier worker sent it, so it must not be sent again.
            state, exit_code = record.state, record.exit_code
            result = None

        assert command.max_output_bytes is not None
        limit_kept = result is None or self._within_limit(
            result, command.max_output_bytes
        )
        expected = result is None or self._is_expected(result)
        verifying = approved.required_verification
        succeeded = (
            state is SandboxRunState.SUCCEEDED
            and exit_code == 0
            and limit_kept
            and expected
        )
        if is_new:
            self._record_command_event(
                run, index, verifying, succeeded, exit_code, result
            )
        if succeeded:
            return
        if state in (SandboxRunState.RUNNING, SandboxRunState.UNKNOWN):
            raise _RunFailed(
                "command_outcome_unknown", "unknown" if verifying else "not_run"
            )
        if state is SandboxRunState.NOT_RUN:
            raise _RunFailed("command_not_run")
        if not limit_kept:
            code = "output_limit_exceeded"
        elif state is SandboxRunState.TIMED_OUT:
            code = "command_timed_out"
        elif state is SandboxRunState.SUCCEEDED and not expected:
            code = "unexpected_output"
        else:
            code = "command_failed"
        raise _RunFailed(code, "failed" if verifying else "not_run")

    async def _send(
        self,
        run: TaskExecutionRun,
        sandbox: SandboxRecord,
        record_id: str,
        command: SandboxCommand,
    ) -> tuple[SandboxRunState, int | None, SandboxCommandResult | None]:
        """The only place that executes a command, always after ``begin_run``."""
        assert command.timeout_seconds is not None
        try:
            async with asyncio.timeout(
                command.timeout_seconds + self.provider_grace_seconds
            ):
                result = await self._keep_lease(
                    run, self.provider.execute(sandbox.sandbox_ref, command)
                )
        except BaseException as error:
            try:
                state = self.ledger.record_run_error(record_id, error).state
            except InvalidSandboxTransitionError:
                state = SandboxRunState.UNKNOWN  # Closed when the sandbox was deleted.
            if isinstance(error, SandboxError | TimeoutError):
                logger.warning(
                    "A command of execution %s failed: %s", run.id, error_code(error)
                )
                return state, None, None
            raise
        try:
            record = self.ledger.finish_run(record_id, result)
        except InvalidSandboxTransitionError:
            return SandboxRunState.UNKNOWN, None, None
        return record.state, record.exit_code, result

    # --- Checks -------------------------------------------------------------

    def _authorized_commands(
        self, run: TaskExecutionRun
    ) -> tuple[ExecutionCommand, ...]:
        """Check that the run may continue, and return exactly what it may run."""
        specification = self._authorize_now(run).specification
        if not isinstance(specification, ExecutionSpecification):
            raise _RunFailed("approval_mismatch")
        return specification.commands

    def _authorize_now(self, run: TaskExecutionRun) -> StoredSpecification:
        """Check lease, cancellation, and approval from the database, uncached."""
        current = self.executions.require_active(run.id, self._token(run))
        stored = self.specifications.require_approved(
            run.task_id, max_age=self.approval_max_age
        )
        self._match_digest(current, stored)
        return stored

    def _authorize(self, connection: sqlite3.Connection, run: TaskExecutionRun) -> None:
        """The same checks, inside the transaction that records a command."""
        current = self.executions.check_active(connection, run.id, self._token(run))
        stored = self.specifications.check_approved(
            connection, run.task_id, max_age=self.approval_max_age
        )
        self._match_digest(current, stored)

    @staticmethod
    def _match_digest(run: TaskExecutionRun, stored: StoredSpecification) -> None:
        # The run's digest came from whoever created it; the other was computed here.
        if not hmac.compare_digest(run.plan_digest.encode(), stored.digest.encode()):
            raise _RunFailed("approval_mismatch")

    @staticmethod
    def _approval_code(error: SpecificationError) -> str:
        if isinstance(error, SpecificationRevokedError):
            return "approval_revoked"
        if isinstance(error, SpecificationExpiredError):
            return "approval_expired"
        if isinstance(error, SpecificationNotApprovedError):
            return "approval_missing"
        return "specification_invalid"

    @staticmethod
    def _within_limit(result: SandboxCommandResult, limit: int) -> bool:
        return all(
            len(text.encode("utf-8", errors="replace")) <= limit
            for text in (result.stdout, result.stderr)
        )

    def _is_expected(self, result: SandboxCommandResult) -> bool:
        """Approved commands are judged by exit code and output size only."""
        return True

    def _output_details(
        self, result: SandboxCommandResult
    ) -> dict[str, str | int | float | bool | None]:
        """Output of approved commands is untrusted and is never stored."""
        return {}

    def _require_recorded_success(
        self, run: TaskExecutionRun, sandbox: SandboxRecord, count: int, transferred: bool
    ) -> None:
        """Decide from the ledger, not from this worker's memory."""
        succeeded = {
            record.idempotency_key
            for record in self.ledger.list_runs(sandbox.id)
            if record.state is SandboxRunState.SUCCEEDED and record.exit_code == 0
        }
        expected = {f"command-{number}" for number in range(1, count + 1)}
        if transferred:
            expected.add(TRANSFER_KEY)
        if succeeded != expected:
            raise _RunFailed("verification_incomplete")

    # --- Helpers ------------------------------------------------------------

    @staticmethod
    def _token(run: TaskExecutionRun) -> str:
        if run.lease_token is None:
            raise ExecutionLeaseLostError("The execution was not claimed.")
        return run.lease_token

    @staticmethod
    def _sandbox_command(approved: ExecutionCommand) -> SandboxCommand:
        directory = approved.working_directory
        return RepositorySandboxCommand(
            argv=approved.argv,
            working_directory=(
                WORKSPACE_ROOT if directory == "." else f"{WORKSPACE_ROOT}/{directory}"
            ),
            environment=RUN_ENVIRONMENT,
            timeout_seconds=approved.timeout_seconds,
            max_output_bytes=min(approved.max_output_bytes, MAX_COMMAND_OUTPUT_BYTES),
        )

    async def _keep_lease(self, run: TaskExecutionRun, operation: Awaitable[T]) -> T:
        """Await a provider operation, renewing the lease; abandon it if that fails."""
        task = asyncio.ensure_future(operation)
        clock = asyncio.get_running_loop().time
        pause = min(self.renew_seconds, self.cancel_poll_seconds or self.renew_seconds)
        renew_at = clock() + self.renew_seconds
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=pause)
                if done:
                    return task.result()
                if self.cancel_poll_seconds is not None:
                    self.executions.require_active(run.id, self._token(run))
                if clock() >= renew_at:
                    if not self.renew(run):
                        raise ExecutionLeaseLostError("Execution lease was lost.")
                    renew_at = clock() + self.renew_seconds
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    def _record_transfer(
        self, run: TaskExecutionRun, message: str, outcome: str
    ) -> None:
        self.executions.append_event(
            run.id,
            ExecutionEventType.REPOSITORY_PREPARATION,
            message,
            metadata={"outcome": outcome},
            lease_token=self._token(run),
        )

    def _record_command_event(
        self,
        run: TaskExecutionRun,
        index: int,
        verifying: bool,
        succeeded: bool,
        exit_code: int | None,
        result: SandboxCommandResult | None,
    ) -> None:
        label = f"command-{index + 1}"
        outcome = "succeeded" if succeeded else "did not succeed"
        self.executions.append_event(
            run.id,
            ExecutionEventType.COMMAND_EXECUTION,
            f"Command {index + 1} {outcome}.",
            metadata={
                "command_label": label,
                "exit_code": exit_code,
                "duration_ms": result.duration_ms if result else None,
                **(self._output_details(result) if result else {}),
            },
            lease_token=self._token(run),
        )
        if verifying:
            self.executions.append_event(
                run.id,
                ExecutionEventType.TEST_RESULT,
                f"Required verification {outcome}.",
                metadata={
                    "test_label": label,
                    "outcome": "passed" if succeeded else "failed",
                },
                lease_token=self._token(run),
            )

    def _advance(
        self,
        run: TaskExecutionRun,
        target: ExecutionState,
        event_type: ExecutionEventType,
        message: str,
        metadata: dict[str, str | int | float | bool | None] | None = None,
    ) -> None:
        """Move forward to a stage; a recovered execution may already be past it."""
        current = self.executions.require_active(run.id, self._token(run)).state
        if _STAGES.index(current) < _STAGES.index(target):
            self._transition(run, target, event_type, message, metadata)

    def _transition(
        self,
        run: TaskExecutionRun,
        target: ExecutionState,
        event_type: ExecutionEventType,
        message: str,
        metadata: dict[str, str | int | float | bool | None] | None = None,
        **changes: Any,
    ) -> None:
        try:
            self.executions.transition(
                run.id,
                target,
                lease_token=self._token(run),
                event_type=event_type,
                safe_message=message,
                current_stage=target.value,
                metadata=metadata,
                **changes,
            )
        except InvalidExecutionTransitionError:
            # Usually a cancellation or another worker; report that instead.
            self.executions.require_active(run.id, self._token(run))
            raise

    def _finish(self, run: TaskExecutionRun, failure: _RunFailed | None) -> None:
        """End the execution. ``run_once`` then queues and performs the cleanup."""
        if failure is not None:
            try:
                self.executions.require_active(run.id, self._token(run))
            except ExecutionCancelledError:
                failure = None
        cleanup = self.ledger.cleanup_state(run.id)
        if failure is None:
            # The task may have been cancelled without going through the execution.
            self.executions.request_cancellation(run.id)
            self._transition(
                run,
                ExecutionState.CANCELLED,
                ExecutionEventType.CANCELLATION,
                "Execution cancelled.",
                {"outcome": "cancelled"},
                verification_state="not_run",
                cleanup_state=cleanup,
            )
            return
        self._transition(
            run,
            ExecutionState.FAILED,
            ExecutionEventType.ERROR,
            str(failure),
            {"code": failure.code},
            safe_error_code=failure.code,
            safe_error_message=str(failure),
            verification_state=failure.verification,
            cleanup_state=cleanup,
            result=failure.result,
        )


def create_lifecycle_worker(
    settings: Settings, database: Database
) -> SandboxLifecycleWorker:
    """Build a worker for the configured provider; refuses while sandboxes are off."""
    provider = create_sandbox_provider(settings)
    return SandboxLifecycleWorker(
        database,
        provider,
        provider_grace_seconds=settings.sprites_request_timeout_seconds + 30,
        cleanup_lease_seconds=settings.sprites_request_timeout_seconds + 60,
        # No configured workspace is given, so only attached snapshots are transferred.
        snapshots=TaskWorkspaceResolver(
            RepositoryRepository(database), lambda: open_snapshot_storage(settings)
        ),
    )
