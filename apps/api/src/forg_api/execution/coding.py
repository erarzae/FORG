"""Makes the changes that a task's owner approved, checks them, and keeps them for review.

The agent works inside the sandbox (``agent_runtime.py``) and calls the model through a
Sprites connector, so no key reaches the sandbox. With ``FORG_AGENT_RUNTIME=backend`` the
model is called from here instead. Either way it only proposes edits: FORG checks them here,
writes them with its own fixed scripts, and runs the approved commands without network or
privileges. Nothing is sent to GitHub, and the task is never marked as completed.
"""

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, replace
import json
import logging
from pathlib import PurePosixPath
import sqlite3
from typing import Any, Literal, Protocol, TypeVar

from pydantic import BaseModel

from forg_api.agent.models import TaskPlan
from forg_api.agent.planner import PlannerError, PlannerQuotaError, PlannerRateLimitError
from forg_api.core.config import Settings
from forg_api.execution import sprite_agent
from forg_api.execution.authorization import (
    Authorized,
    NotAuthorizedError,
    RepositoryAccess,
    authorize,
)
from forg_api.execution.changes import (
    INSPECT_COMMAND,
    MAX_PERMITTED_FILES,
    CapturedDiff,
    ChangeRefusedError,
    ChangeRules,
    PreparedChange,
    ProposedChanges,
    UntrustedDiffError,
    apply,
    apply_files,
    for_model,
    is_editable_path,
    prepare,
    read_diff,
    read_inspection,
    read_text,
)
from forg_api.execution.lifecycle import SandboxLifecycleWorker, _RunFailed
from forg_api.execution.models import (
    AgentActivity,
    AgentConnector,
    CheckResult,
    ExecutionCreate,
    ExecutionEventType,
    ExecutionKind,
    ExecutionResult,
    ExecutionState,
    TaskExecutionRun,
)
from forg_api.execution.sandbox.base import SandboxProvider
from forg_api.execution.sandbox.errors import SandboxError
from forg_api.execution.sandbox.factory import create_sandbox_provider
from forg_api.execution.sandbox.ledger import (
    InvalidSandboxTransitionError,
    SandboxLedgerConflictError,
    SandboxRecord,
    SandboxRunState,
)
from forg_api.execution.sandbox.models import (
    MAX_COMMAND_OUTPUT_BYTES,
    SandboxCommand,
    SandboxCommandResult,
    SandboxFile,
)
from forg_api.execution.sandbox.transfer import (
    RepositoryBundle,
    RepositoryTransferError,
    build_bundle,
)
from forg_api.execution.service import ExecutionService, ExecutionView
from forg_api.execution.specification import (
    MAX_CODING_TIMEOUT_SECONDS,
    CodingSpecification,
    ExecutionCommand,
    SpecificationConflictError,
    SpecificationError,
    StoredSpecification,
    is_workspace_path,
    parse_specification,
)
from forg_api.github_app.service import REFUSED
from forg_api.repositories.github import GitHubIntakeError
from forg_api.repositories.workspaces import SnapshotUnavailableError, TaskWorkspaceResolver
from forg_api.repository_inspection.ecosystems import (
    ECOSYSTEMS,
    TYPESCRIPT_CHECK,
    TYPESCRIPT_SCRIPT,
    CheckKind,
    RepositoryFiles,
    RepositoryProfile,
    check_kind,
    detect,
    is_code,
    is_test_file,
    syntax_checks,
)
from forg_api.repository_inspection.service import redact_source
from forg_api.storage.audit_repository import AuditRepository
from forg_api.storage.database import Database, connection_scope
from forg_api.storage.execution_repository import looks_secret
from forg_api.storage.sandbox_repository import error_code
from forg_api.storage.specification_repository import SpecificationRepository

logger = logging.getLogger(__name__)
T = TypeVar("T")

# Text of files that may not be changed, sent to the model for context.
MAX_CONTEXT_CHARACTERS = 200_000
MAX_LISTED_FILES = 1_000
MAX_SUGGESTED_CHECKS = 40
# What is kept of each output stream of a check: its end, where failures are summarized.
KEPT_OUTPUT_CHARACTERS = 8_000
CHECK_TIMEOUT_SECONDS = 120
CHECK_OUTPUT_BYTES = 256 * 1024


LOCKED_MESSAGE = (
    "Code changes on connected repositories are switched off while FORG is being tested. "
    "Your repository can be planned and inspected, but nothing runs on it."
)


class RepositoryLockedError(RuntimeError):
    def __init__(self) -> None:
        super().__init__(LOCKED_MESSAGE)


def confirm_access(access: RepositoryAccess | None, authorized: Authorized) -> None:
    """Ask GitHub now. Without a clear yes, the answer is no."""
    if authorized.synthetic:
        return
    if access is None:
        raise NotAuthorizedError("repository_access_unverified")
    try:
        access.require_access(authorized.owner_id, authorized.repository)
    except GitHubIntakeError as error:
        raise NotAuthorizedError(
            "repository_access_lost"
            if error.code in REFUSED
            else "repository_access_unverified"
        ) from error


class CodeGenerator(Protocol):
    model: str

    async def propose_changes(self, request: dict[str, Any]) -> ProposedChanges: ...


@dataclass(frozen=True)
class _Round:
    number: int
    summary: str
    change: PreparedChange
    diff: CapturedDiff
    checks: tuple[CheckResult, ...]
    agent: AgentActivity | None = None
    # Taken early if the agent goes on working in the same sandbox.
    inspection: tuple[tuple[str, ...], int] | None = None
    untested: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return all(check.passed for check in self.checks)


def shown_output(text: str) -> tuple[str, bool]:
    """Keep the end of untrusted output, without what looks like a credential."""
    text = "".join(c for c in text if c in "\n\t" or c.isprintable())
    kept = text[-KEPT_OUTPUT_CHARACTERS:]
    safe = redact_source(kept)
    if safe is None:
        return "(withheld)", True
    lines = ("(withheld)" if looks_secret(line) else line for line in safe.split("\n"))
    return "\n".join(lines), len(kept) < len(text)


def _relevance(
    path: str, content: bytes, specification: CodingSpecification, wanted: str
) -> tuple[int, int, str]:
    """Order context: what the task names, then what is near the files to change."""
    name = PurePosixPath(path)
    near = {str(PurePosixPath(item).parent) for item in specification.permitted_files}
    stems = {PurePosixPath(item).stem.lower() for item in specification.permitted_files}
    score = (
        8 * (path.lower() in wanted)
        # Tests of a changed file, and modules that it or the plan mentions.
        + 4 * any(stem in name.name.lower() for stem in stems)
        + 3 * (len(name.stem) > 2 and name.stem.lower() in wanted)
        + 2 * (str(name.parent) in near)
        + 2 * any(ecosystem.is_manifest(path) for ecosystem in ECOSYSTEMS)
        - 6 * (name.name.lower().endswith(("lock.json", ".lock", "-lock.yaml", ".min.js")))
    )
    return -score, len(content), path


def unavailable(
    profile: RepositoryProfile,
    argv: tuple[str, ...],
    working_directory: str,
) -> tuple[str, ...] | None:
    """What a check needs and lacks. Empty means it can run; None that it is unknown."""
    if check_kind(argv) == "syntax":
        return ()
    for project in profile.projects:
        for check in project.checks:
            if (check.argv, check.working_directory) == (argv, working_directory):
                return check.needs
    return None


def _verification(
    checks: tuple[CheckResult, ...], profile: RepositoryProfile
) -> Literal["none", "syntax_only", "partial", "checks"]:
    if not checks:
        return "none"
    if all(check.kind == "syntax" for check in checks):
        return "syntax_only"
    incomplete = profile.missing_dependencies or profile.unreadable_dependencies
    return "partial" if incomplete else "checks"


_READY = {
    "none": "No approved check applied to the changes. They are ready for review.",
    "syntax_only": "Only the syntax was checked, not the behavior. Ready for review.",
    "partial": "The checks that can run without packages passed. Ready for review.",
    "checks": "The approved checks passed. The changes are ready for review.",
}


def _ready(result: ExecutionResult) -> str:
    """What happened, without taking passed tests for proof that the task is done right."""
    message = _READY[result.verification]
    if result.verification not in {"partial", "checks"}:
        return message
    if result.untested_requirements:
        count = len(result.untested_requirements)
        message += f" No test was shown for {count} of the plan's requirements."
    elif result.test_author == "agent":
        message += " The agent wrote or changed tests itself, so review what they cover."
    return message


def _test_author(finished: _Round) -> Literal["agent", "repository"] | None:
    if not any(check.kind == "test" for check in finished.checks):
        return None
    changed = any(is_test_file(file.path) for file in finished.diff.files)
    return "agent" if changed else "repository"


def model_request(
    task_description: str,
    plan: Any,
    specification: CodingSpecification,
    files: Mapping[str, bytes],
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Everything the model is told. Files with credentials were already left out."""
    editable, context = {}, {}
    for path in specification.permitted_files:
        if path in files:
            text = read_text(files[path])
            if text is None:
                raise _RunFailed("file_not_editable")
            editable[path] = for_model(text)
    remaining = MAX_CONTEXT_CHARACTERS
    wanted = f"{task_description} {json.dumps(plan)} {' '.join(editable.values())}".lower()
    for path in sorted(files, key=lambda path: _relevance(path, files[path], specification, wanted)):
        content = files[path]
        if path in editable or len(content) > remaining:
            continue
        if text := read_text(content):
            context[path] = for_model(text)
            remaining -= len(text)
    request = {
        "task": task_description,
        "approved_plan": plan,
        "permitted_files": list(specification.permitted_files),
        "allow_deletion": specification.allow_deletion,
        "repository": detect(RepositoryFiles.of(files)).describe(),
        "checks_that_will_run": [
            f"{' '.join(c.argv)} (in {c.working_directory})" for c in specification.commands
        ],
        "files_that_may_change": editable,
        "read_only_files": context,
        "all_paths": sorted(files)[:MAX_LISTED_FILES],
    }
    return request if previous is None else {**request, "previous_attempt": previous}


class CodingWorker(SandboxLifecycleWorker):
    kind = ExecutionKind.CODING
    cancel_poll_seconds = 2.0
    # How often GitHub is asked again while something takes long. It is also asked before
    # each step that sends code anywhere.
    access_poll_seconds = 60.0

    def __init__(
        self,
        database: Database,
        provider: SandboxProvider,
        generator: CodeGenerator | None,
        access: RepositoryAccess | None,
        *,
        agent: sprite_agent.AgentOptions | None = None,
        connected_repositories: bool = False,
        synthetic_snapshots: frozenset[str] = frozenset(),
        **options: Any,
    ) -> None:
        super().__init__(database, provider, **options)
        self.connected_repositories = connected_repositories
        self.synthetic_snapshots = synthetic_snapshots
        self.database = database
        if (generator is None) is (agent is None):
            raise ValueError("The model is called from the backend or from the sandbox.")
        self.generator = generator
        self.agent = agent
        self.access = access
        self.audit = AuditRepository(database)

    # --- What may happen -------------------------------------------------------------

    def _authorize_now(self, run: TaskExecutionRun) -> StoredSpecification:
        with connection_scope(self.database) as connection:
            return self._approved(connection, run)

    def _authorize(self, connection: sqlite3.Connection, run: TaskExecutionRun) -> None:
        self._approved(connection, run)

    def _approved(
        self, connection: sqlite3.Connection, run: TaskExecutionRun
    ) -> StoredSpecification:
        """Lease, cancellation, approval, and that one developer owns and asked for it all.

        It trusts nothing that the API decided: everything is read again here.
        """
        current = self.executions.check_active(connection, run.id, self._token(run))
        stored = self.specifications.check_approved(
            connection, run.task_id, max_age=self.approval_max_age
        )
        self._match_digest(current, stored)
        authorized = self._subject(connection, current)
        if not self.connected_repositories and not authorized.synthetic:
            raise _RunFailed("repository_locked")
        assert stored.approval is not None
        if (
            not isinstance(stored.specification, CodingSpecification)
            or stored.approval.approved_by_user_id != authorized.owner_id
        ):
            raise _RunFailed("approval_mismatch")
        return stored

    def _subject(
        self, connection: sqlite3.Connection, run: TaskExecutionRun
    ) -> Authorized:
        try:
            return authorize(
                connection,
                run.task_id,
                run.requested_by_user_id,
                synthetic_snapshots=self.synthetic_snapshots,
            )
        except NotAuthorizedError as error:
            raise _RunFailed(error.code) from None

    def _confirm_now(self, run: TaskExecutionRun) -> None:
        """Everything in the database, and then GitHub."""
        self._authorize_now(run)
        with connection_scope(self.database) as connection:
            authorized = self._subject(connection, run)
        try:
            confirm_access(self.access, authorized)
        except NotAuthorizedError as error:
            raise _RunFailed(error.code) from None

    async def _confirm(self, run: TaskExecutionRun) -> None:
        await super()._keep_lease(run, asyncio.to_thread(self._confirm_now, run))

    async def _keep_lease(self, run: TaskExecutionRun, operation: Awaitable[T]) -> T:
        """Also abandon a long operation when the owner loses the repository."""
        return await super()._keep_lease(run, self._watched(run, operation))

    async def _watched(self, run: TaskExecutionRun, operation: Awaitable[T]) -> T:
        task = asyncio.ensure_future(operation)
        try:
            while not (await asyncio.wait({task}, timeout=self.access_poll_seconds))[0]:
                await asyncio.to_thread(self._confirm_now, run)
            return task.result()
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    def _finish(self, run: TaskExecutionRun, failure: _RunFailed | None) -> None:
        super()._finish(run, failure)
        if failure is not None and (
            failure.code in {"not_permitted", "approval_mismatch", "consent_required"}
            or failure.code.startswith("repository_access_")
        ):
            self.audit.suspicious(
                "coding.refused_by_worker",
                f"user:{run.requested_by_user_id}",
                reason=failure.code,
                execution=run.id,
            )

    def _coding(self, run: TaskExecutionRun) -> CodingSpecification:
        specification = self._authorize_now(run).specification
        assert isinstance(specification, CodingSpecification)
        return specification

    # --- One execution ---------------------------------------------------------------

    async def _execute(self, run: TaskExecutionRun) -> None:
        specification = self._coding(run)
        await self._confirm(run)
        if self.ledger.list_for_execution(run.id):
            # An earlier worker stopped halfway. What it had proposed is lost, and none
            # of its requests may be repeated, so its sandbox is only deleted.
            raise _RunFailed("worker_interrupted")
        bundle = await self._prepare_repository(run)
        if bundle is None:
            raise _RunFailed("repository_required")
        original = bundle.files
        profile = detect(RepositoryFiles.of(original))
        for command in specification.commands:
            if unavailable(profile, command.argv, command.working_directory) != ():
                raise _RunFailed("dependencies_missing")

        if self.agent is not None:
            sandbox = await self._open_sandbox(run, bundle)
            finished = await self._run_agent(
                run, sandbox, self.agent, specification, original, profile
            )
        else:
            sandbox, finished = await self._run_here(run, specification, bundle)
        result = await self._result(run, sandbox, finished, profile)
        await self._confirm(run)
        self._authorize_now(run)
        if not finished.passed:
            raise _RunFailed("checks_failed", "failed", result)
        self._transition(
            run,
            ExecutionState.SUCCEEDED,
            ExecutionEventType.COMPLETION,
            _ready(result),
            {"outcome": "ready_for_review"},
            verification_state=(
                "passed" if result.verification in {"partial", "checks"} else "not_run"
            ),
            cleanup_state="pending",
            result=result,
        )

    async def _run_agent(
        self,
        run: TaskExecutionRun,
        sandbox: SandboxRecord,
        options: sprite_agent.AgentOptions,
        specification: CodingSpecification,
        original: Mapping[str, bytes],
        profile: RepositoryProfile,
    ) -> _Round:
        """Let the agent work in the sandbox, then verify what it proposes from scratch.

        Nothing that it reports is believed. Its files must pass the same rules as any
        proposal, are written again from root's copy, and every check runs once more.
        """
        self._advance(
            run,
            ExecutionState.RUNNING,
            ExecutionEventType.AGENT_ACTIVITY,
            "The agent is working in the sandbox.",
        )
        with connection_scope(self.database) as connection:
            task = connection.execute(
                "SELECT description, plan_json FROM tasks WHERE id = ?", (run.task_id,)
            ).fetchone()
            synthetic = self._subject(connection, run).synthetic
        # The GitHub connector acts for the operator, not for the developer.
        options = options if synthetic else replace(options, github_repositories=())
        plan = json.loads(task["plan_json"])
        requirements = sprite_agent.requirements_of(plan)
        limit = specification.max_repairs + 1
        used, session = 0, 0
        correction: sprite_agent.AgentCorrection | None = None
        finished: _Round | None = None
        failed: list[Mapping[str, bytes]] = []
        refused: list[Mapping[str, str | None]] = []
        while True:
            session += 1
            start = sprite_agent.prepare_agent(
                options,
                task=task["description"],
                plan=plan,
                repository=profile.describe(),
                specification=specification,
                commands=[
                    (approved, self._sandbox_command(approved))
                    for approved in specification.commands
                ],
                session=session,
                rounds=limit - used,
                correction=correction,
            )
            try:
                report, files = await self._ask_agent(
                    run, sandbox, start, session, limit - used, specification, original
                )
            except _RunFailed:
                if finished is None:
                    raise
                break  # The last version that was verified is still worth a review.
            if files in failed:
                break  # The same changes would only fail again.
            used += report.rounds
            summary, _ = shown_output(report.summary)
            checked = await self._try(
                run, sandbox, specification, session, original, files,
                summary[:2_000] or "The agent did not describe its changes.",
            )
            self.executions.record_progress(
                run.id, self._token(run), current_step=used, total_steps=limit
            )
            cases = sprite_agent.confirm_cases(report.cases, files)
            activity = sprite_agent.combine(
                finished.agent if finished else None,
                report.activity.model_copy(update={"cases": cases}),
            )
            finished = replace(checked, number=used, agent=activity)
            if _test_author(finished) == "agent":
                finished = replace(
                    finished, untested=sprite_agent.untested(requirements, cases)
                )
            if finished.passed or used >= limit:
                break
            # The agent is about to replace the workspace that this result describes.
            finished = replace(finished, inspection=await self._inspect(run, sandbox, finished))
            # Every session uses at least one check run, so this ends with the approval.
            self._progress(
                run, "FORG's own verification failed. The agent gets its output to correct it."
            )
            failed.append(files)
            refused.append(report.changes)
            correction = sprite_agent.AgentCorrection(
                tuple(refused), finished.checks, report.cases
            )
        return finished

    async def _ask_agent(
        self,
        run: TaskExecutionRun,
        sandbox: SandboxRecord,
        start: sprite_agent.AgentStart,
        session: int,
        rounds: int,
        specification: CodingSpecification,
        original: Mapping[str, bytes],
    ) -> tuple[sprite_agent.AgentReport, dict[str, bytes]]:
        """One session of the agent, and its proposal after FORG's rules for changes."""
        await self._confirm(run)
        for file in start.uploads:
            await self._place(run, sandbox, file, "agent_failed")
        key = "agent" if session == 1 else f"agent-{session}"
        answer = await self._script(run, sandbox, key, start.command, "agent_failed")
        try:
            report = sprite_agent.read_report(answer, rounds)
        except sprite_agent.AgentReportError as error:
            logger.warning("Execution %s: the agent stopped: %s", run.id, error)
            self._describe_connectors(run, error.connectors)
            raise _RunFailed(error.code) from None
        self._describe_connectors(run, report.activity.connectors)
        self._progress(run, "The agent finished. Verifying its changes independently.")
        rules = ChangeRules(
            frozenset(specification.permitted_files), specification.allow_deletion
        )
        try:
            return report, apply_files(original, report.changes, rules)
        except ChangeRefusedError:
            logger.info("Execution %s: the agent's changes were refused.", run.id)
            raise _RunFailed("changes_refused") from None

    def _describe_connectors(
        self, run: TaskExecutionRun, connectors: Iterable[AgentConnector]
    ) -> None:
        for connector in connectors:
            self._progress(run, sprite_agent.describe(connector))

    async def _run_here(
        self,
        run: TaskExecutionRun,
        specification: CodingSpecification,
        bundle: RepositoryBundle,
    ) -> tuple[SandboxRecord, _Round]:
        """The older loop: the model is called from the backend."""
        original = bundle.files
        # Before a sandbox exists, so a proposal that cannot be used costs none.
        self._progress(run, "Writing the changes.")
        files, summary = await self._generate(run, specification, original, None)
        sandbox = await self._open_sandbox(run, bundle)
        self._advance(
            run,
            ExecutionState.RUNNING,
            ExecutionEventType.AGENT_ACTIVITY,
            "Making the changes in the sandbox.",
        )
        last_round = specification.max_repairs + 1
        failed: list[Mapping[str, bytes]] = []
        for number in range(1, last_round + 1):
            finished = await self._try(
                run, sandbox, specification, number, original, files, summary
            )
            self.executions.record_progress(
                run.id, self._token(run), current_step=number, total_steps=last_round
            )
            if finished.passed or number == last_round:
                break
            failed.append(files)
            self._progress(run, "A check failed. Correcting the changes.")
            try:
                files, summary = await self._generate(run, specification, files, finished)
                prepare(original, files)
            except (_RunFailed, ChangeRefusedError):
                break  # The last version that was checked is still worth a review.
            if files in failed:
                break  # The same changes would only fail again.
        return sandbox, finished

    async def _open_sandbox(
        self, run: TaskExecutionRun, bundle: RepositoryBundle | None
    ) -> SandboxRecord:
        await self._confirm(run)
        return await super()._open_sandbox(run, bundle)

    async def _transfer_repository(
        self, run: TaskExecutionRun, sandbox: SandboxRecord, bundle: RepositoryBundle | None
    ) -> None:
        await self._confirm(run)
        await super()._transfer_repository(run, sandbox, bundle)

    async def _generate(
        self,
        run: TaskExecutionRun,
        specification: CodingSpecification,
        files: Mapping[str, bytes],
        failed: _Round | None,
    ) -> tuple[dict[str, bytes], str]:
        """Ask for edits, and once more if they cannot be used."""
        assert self.generator is not None
        with connection_scope(self.database) as connection:
            task = connection.execute(
                "SELECT description, plan_json FROM tasks WHERE id = ?", (run.task_id,)
            ).fetchone()
        previous: dict[str, Any] | None = None
        if failed is not None:
            previous = {
                "summary": failed.summary,
                "check_results": [check.model_dump(mode="json") for check in failed.checks],
            }
        rules = ChangeRules(
            frozenset(specification.permitted_files), specification.allow_deletion
        )
        for _ in range(2):
            await self._confirm(run)
            request = model_request(
                task["description"],
                json.loads(task["plan_json"]),
                specification,
                files,
                previous,
            )
            try:
                proposal = await self._keep_lease(
                    run, self.generator.propose_changes(request)
                )
            except PlannerError as error:
                logger.warning(
                    "Generating changes for execution %s failed: %s",
                    run.id,
                    type(error).__name__,
                )
                code = "generation_failed"
                if isinstance(error, PlannerRateLimitError):
                    code = "model_rate_limited"
                elif isinstance(error, PlannerQuotaError):
                    code = "model_quota_exhausted"
                raise _RunFailed(code) from None
            try:
                changed = apply(files, proposal, rules)
                prepare(files, changed)
            except ChangeRefusedError as error:
                logger.info("Execution %s: a proposal was refused.", run.id)
                previous = {**(previous or {}), "refused_because": str(error)}
                continue
            summary, _ = shown_output(proposal.summary)
            return changed, summary[:2_000]
        raise _RunFailed("changes_refused")

    async def _try(
        self,
        run: TaskExecutionRun,
        sandbox: SandboxRecord,
        specification: CodingSpecification,
        number: int,
        original: Mapping[str, bytes],
        files: Mapping[str, bytes],
        summary: str,
    ) -> _Round:
        """Write one version of the changes, capture its diff, and run every check."""
        try:
            change = prepare(original, files)
        except ChangeRefusedError:
            raise _RunFailed("changes_refused") from None
        await self._confirm(run)
        await self._place(run, sandbox, change.upload, "changes_not_applied")
        # The diff is taken before any code from the repository can run on this version.
        written = await self._script(
            run, sandbox, f"round-{number}-changes", change.command, "changes_not_applied"
        )
        if written.output_truncated:
            raise _RunFailed("diff_too_large")
        try:
            diff = read_diff(written.stdout, change)
        except UntrustedDiffError:
            raise _RunFailed("diff_untrusted") from None
        for file in diff.files:
            self.executions.append_event(
                run.id,
                ExecutionEventType.FILE_CHANGE,
                f"A file was {file.action}.",
                metadata={"path": file.path[:200], "change_kind": file.action},
                lease_token=self._token(run),
            )
        self._advance(
            run,
            ExecutionState.VERIFYING,
            ExecutionEventType.AGENT_ACTIVITY,
            "Running the approved checks.",
        )
        checks = [
            await self._check(run, sandbox, number, index, files)
            for index in range(len(specification.commands))
        ]
        return _Round(number, summary, change, diff, tuple(c for c in checks if c))

    async def _check(
        self,
        run: TaskExecutionRun,
        sandbox: SandboxRecord,
        number: int,
        index: int,
        files: Mapping[str, bytes],
    ) -> CheckResult | None:
        # Read again for every command; an earlier answer is never reused.
        approved = self._coding(run).commands[index]
        if check_kind(approved.argv) == "syntax":
            # An approved file may be deleted or never created. Then there is nothing to parse.
            present = tuple(arg for arg in approved.argv if not is_code(arg) or arg in files)
            if not any(is_code(arg) for arg in present):
                return None
            approved = approved.model_copy(update={"argv": present})
        command = self._sandbox_command(approved)
        state, exit_code, result = await self._recorded(
            run, sandbox, f"round-{number}-check-{index + 1}", command
        )
        if result is None or state in (SandboxRunState.NOT_RUN, SandboxRunState.UNKNOWN):
            raise _RunFailed("command_outcome_unknown", "unknown")
        passed = state is SandboxRunState.SUCCEEDED and exit_code == 0
        self._record_command_event(run, index, True, passed, exit_code, result)
        stdout, cut = shown_output(result.stdout)
        stderr, also_cut = shown_output(result.stderr)
        return CheckResult(
            argv=approved.argv,
            working_directory=approved.working_directory,
            kind=check_kind(approved.argv),
            passed=passed,
            exit_code=exit_code,
            timed_out=state is SandboxRunState.TIMED_OUT,
            duration_ms=result.duration_ms,
            stdout=stdout,
            stderr=stderr,
            output_truncated=result.output_truncated or cut or also_cut,
        )

    async def _inspect(
        self, run: TaskExecutionRun, sandbox: SandboxRecord, finished: _Round
    ) -> tuple[tuple[str, ...], int]:
        """What the checks left in the workspace, while it still holds this version."""
        inspected = await self._script(
            run, sandbox, f"inspect-workspace-{finished.number}", INSPECT_COMMAND,
            "workspace_changed",
        )
        try:
            altered, created = read_inspection(inspected.stdout, finished.change)
        except UntrustedDiffError:
            raise _RunFailed("workspace_changed") from None
        if inspected.output_truncated or set(altered) & set(finished.change.expected):
            raise _RunFailed("workspace_changed", "failed")
        return tuple(altered), created

    async def _result(
        self, run: TaskExecutionRun, sandbox: SandboxRecord, finished: _Round,
        profile: RepositoryProfile,
    ) -> ExecutionResult:
        """Describe the last version, unless a check replaced the files it had to check."""
        altered, created = finished.inspection or await self._inspect(run, sandbox, finished)
        return ExecutionResult(
            outcome="ready_for_review" if finished.passed else "checks_failed",
            summary=finished.summary,
            model=(self.agent or self.generator).model,
            rounds=finished.number,
            files=finished.diff.files,
            diff=finished.diff.text,
            checks=finished.checks,
            verification=_verification(finished.checks, profile),
            missing_dependencies=profile.missing_dependencies,
            test_author=_test_author(finished),
            untested_requirements=finished.untested,
            side_effects=tuple(path[:300] for path in altered[:50]),
            created_by_checks=created,
            agent=finished.agent,
        )

    @staticmethod
    def _sandbox_command(approved: ExecutionCommand) -> SandboxCommand:
        if approved.argv[:2] == TYPESCRIPT_CHECK:
            argv = ("node", "-e", TYPESCRIPT_SCRIPT, "--", *approved.argv[2:])
            approved = approved.model_copy(update={"argv": argv})
        return SandboxLifecycleWorker._sandbox_command(approved)

    # --- Helpers ---------------------------------------------------------------------

    async def _place(
        self, run: TaskExecutionRun, sandbox: SandboxRecord, file: SandboxFile, failure: str
    ) -> None:
        """Upload one of FORG's own files, once."""
        self._authorize_transfer(run, sandbox)
        try:
            async with asyncio.timeout(self.provider_grace_seconds):
                await self._keep_lease(run, self.provider.write_file(sandbox.sandbox_ref, file))
        except (SandboxError, TimeoutError) as error:
            logger.warning("Execution %s: upload failed: %s", run.id, error_code(error))
            raise _RunFailed(failure) from None

    async def _script(
        self,
        run: TaskExecutionRun,
        sandbox: SandboxRecord,
        key: str,
        command: SandboxCommand,
        failure: str,
    ) -> SandboxCommandResult:
        """Run one of FORG's own scripts, which must succeed."""
        state, exit_code, result = await self._recorded(run, sandbox, key, command)
        if state is not SandboxRunState.SUCCEEDED or result is None:
            logger.warning("Execution %s: %s ended with %s", run.id, key, exit_code)
            raise _RunFailed(failure)
        return result

    async def _recorded(
        self,
        run: TaskExecutionRun,
        sandbox: SandboxRecord,
        key: str,
        command: SandboxCommand,
    ) -> tuple[SandboxRunState, int | None, SandboxCommandResult | None]:
        """Record a command together with its authorization, then send it once."""
        try:
            record, is_new = self.ledger.begin_run(
                sandbox.id,
                key,
                command,
                authorize=lambda connection: self._authorize(connection, run),
            )
        except InvalidSandboxTransitionError:
            raise _RunFailed("sandbox_not_ready") from None
        except SandboxLedgerConflictError:
            raise _RunFailed("command_conflict") from None
        if not is_new:
            raise _RunFailed("command_outcome_unknown")
        return await self._send(run, sandbox, record.id, command)

    def _progress(self, run: TaskExecutionRun, message: str) -> None:
        self.executions.append_event(
            run.id,
            ExecutionEventType.AGENT_ACTIVITY,
            message,
            lease_token=self._token(run),
        )


# --- What the API uses ----------------------------------------------------------------


class CodingCheck(BaseModel):
    argv: tuple[str, ...]
    working_directory: str = "."


class SuggestedCheck(CodingCheck):
    kind: CheckKind
    # What it needs and the repository lacks. It can be chosen only if this is empty.
    needs: list[str]
    selected: bool


class CodingProposal(BaseModel):
    """A starting point for the approval, taken from the plan and the snapshot."""

    files: list[str]
    # Planned files that FORG will not edit, such as credentials or CI configuration.
    excluded_files: list[str]
    repository: RepositoryProfile
    checks: list[SuggestedCheck]
    # Files among those above whose syntax can be checked without any packages.
    syntax_files: list[str]


class CodingRequest(BaseModel):
    """What the owner chose. It becomes a specification, which is then approved."""

    files: list[str]
    allow_deletion: bool
    max_repairs: int
    check_syntax: bool
    checks: list[CodingCheck]


class ApprovedCheck(CodingCheck):
    kind: CheckKind


class CodingApproval(BaseModel):
    """Exactly what is, or was, approved."""

    revision: int
    digest: str
    permitted_files: tuple[str, ...]
    allow_deletion: bool
    max_repairs: int
    checks: list[ApprovedCheck]
    timeout_seconds: int
    plan_summary: str
    # The digest covers these too, so they are what the approval is for.
    task_description: str
    repository: str
    branch: str | None
    commit: str | None
    approved_by_user_id: str | None = None
    approved_at: str | None = None


class CodingDetail(BaseModel):
    execution: ExecutionView
    approval: CodingApproval | None
    result: ExecutionResult | None


class CodingService(ExecutionService):
    kind = ExecutionKind.CODING

    def __init__(
        self,
        settings: Settings,
        database: Database,
        *,
        generator_factory: Callable[[Settings], CodeGenerator | None],
        snapshots: TaskWorkspaceResolver,
        provider_factory: Callable[[Settings], SandboxProvider] = create_sandbox_provider,
        synthetic_snapshots: frozenset[str] = frozenset(),
        access: RepositoryAccess | None = None,
        **options: Any,
    ) -> None:
        super().__init__(settings, database, provider_factory=provider_factory, **options)
        # Without it, only FORG's own test repositories can be worked on.
        self.access = access
        self.parallel = max(1, settings.max_active_executions)
        self.specifications = SpecificationRepository(database)
        self.generator_factory = generator_factory
        self.snapshots = snapshots
        # Digests of FORG's own test repositories. The API never passes any.
        self.synthetic_snapshots = synthetic_snapshots

    def _require_unlocked(self, task_id: str) -> None:
        if self.settings.coding_on_connected_repositories:
            return
        snapshot = self.snapshots.attached_snapshot(task_id)
        if snapshot is None or snapshot[1] not in self.synthetic_snapshots:
            raise RepositoryLockedError

    def _authorize(self, task_id: str, user_id: str) -> None:
        """The same rule as in the worker, for a clear answer before anything starts."""
        with connection_scope(self.database) as connection:
            authorized = authorize(
                connection, task_id, user_id, synthetic_snapshots=self.synthetic_snapshots
            )
        confirm_access(self.access, authorized)

    def _worker(self) -> CodingWorker:
        in_sandbox = self.settings.agent_runtime == "sprite"
        agent = sprite_agent.options_from(self.settings) if in_sandbox else None
        generator = None if in_sandbox else self.generator_factory(self.settings)
        if agent is None and generator is None:
            raise SandboxError("No model is configured that can write code.")
        worker = CodingWorker(
            self.database,
            self.provider_factory(self.settings),
            generator,
            self.access,
            agent=agent,
            connected_repositories=self.settings.coding_on_connected_repositories,
            synthetic_snapshots=self.synthetic_snapshots,
            snapshots=self.snapshots,
            **self._timing(),
        )
        worker.max_running = self.settings.max_active_executions
        return worker

    def suggest(self, task_id: str, user_id: str) -> CodingProposal:
        self._authorize(task_id, user_id)
        files = self._files(task_id)
        plan = self._plan(task_id)
        planned = list(dict.fromkeys(file.path for file in plan.files_likely_affected))
        allowed = [path for path in planned if self._may_edit(path, files)]
        profile = detect(RepositoryFiles.of(files))
        checks = [
            SuggestedCheck(
                argv=check.argv,
                working_directory=check.working_directory,
                kind=check.kind,
                needs=list(check.needs),
                selected=not check.needs and check.kind == "test",
            )
            for project in profile.projects
            for check in project.checks
            if is_workspace_path(check.working_directory)
        ]
        return CodingProposal(
            files=allowed[:MAX_PERMITTED_FILES],
            excluded_files=[path for path in planned if path not in allowed],
            repository=profile,
            checks=checks[:MAX_SUGGESTED_CHECKS],
            syntax_files=[path for path in allowed if syntax_checks([path])],
        )

    def submit(
        self, task_id: str, user_id: str, request: CodingRequest
    ) -> CodingApproval:
        """Store what would be approved, and return it exactly as it was understood."""
        self._require_unlocked(task_id)
        self._authorize(task_id, user_id)
        files = self._files(task_id)
        for path in request.files:
            if is_editable_path(path) and not self._may_edit(path, files):
                raise SpecificationConflictError(
                    "One of the files cannot be edited: it is too large, is not text, or "
                    "seems to contain a credential."
                )
        profile = detect(RepositoryFiles.of(files))
        for check in request.checks:
            needs = unavailable(profile, check.argv, check.working_directory)
            if needs is None:
                raise SpecificationConflictError(
                    "One of the checks was not found in this repository."
                )
            if needs:
                raise SpecificationConflictError(
                    f"{' '.join(check.argv)} requires a dependency strategy: the repository "
                    f"does not contain {', '.join(needs[:5])}. FORG installs nothing."
                )
        chosen = [(check.argv, check.working_directory) for check in request.checks]
        if request.check_syntax:
            paths = [path for path in request.files if is_workspace_path(path)]
            chosen = [(argv, ".") for argv in syntax_checks(paths)] + chosen
        if not chosen:
            raise SpecificationConflictError(
                "No check can run for these files. FORG needs at least one, even if it only "
                "checks syntax."
            )
        content = {
            "specification_version": 2,
            "permitted_files": request.files,
            "allow_deletion": request.allow_deletion,
            "max_repairs": request.max_repairs,
            "commands": [
                {
                    "argv": argv,
                    "working_directory": directory,
                    "timeout_seconds": min(
                        CHECK_TIMEOUT_SECONDS, MAX_CODING_TIMEOUT_SECONDS // len(chosen)
                    ),
                    "max_output_bytes": min(CHECK_OUTPUT_BYTES, MAX_COMMAND_OUTPUT_BYTES),
                    "required_verification": True,
                }
                for argv, directory in dict.fromkeys(chosen)
            ],
        }
        parse_specification(json.dumps(content))
        return self._approval(self.specifications.submit(task_id, json.dumps(content)))

    def start(
        self, task_id: str, user_id: str, digest: str, idempotency_key: str
    ) -> ExecutionView:
        """Record the owner's approval of exactly this digest, and one execution of it."""
        self._require_unlocked(task_id)
        self._authorize(task_id, user_id)
        self._worker()  # Refuses while the sandbox or the model is not configured.
        stored = self.specifications.get_latest(task_id)
        if not isinstance(stored.specification, CodingSpecification) or stored.digest != digest:
            raise SpecificationConflictError(
                "The approval is for something else than what was last reviewed. Review again."
            )
        # After a lost answer the same request arrives again, already approved.
        if stored.approval is None or stored.approval.approved_by_user_id != user_id:
            self.specifications.approve(
                task_id,
                approved_by=user_id,
                approved_by_user_id=user_id,
                reviewed_digest=digest,
            )
        run = self.executions.create(
            ExecutionCreate(
                task_id=task_id,
                kind=ExecutionKind.CODING,
                plan_digest=digest,
                idempotency_key=idempotency_key,
                requested_by_user_id=user_id,
            ),
            self.admission,
        )
        return self._view(run)

    def latest_detail(self, task_id: str) -> CodingDetail | None:
        run = self.executions.latest_for_task(task_id, self.kind)
        return self.detail(task_id, run.id) if run else None

    def detail(self, task_id: str, execution_id: str) -> CodingDetail | None:
        run = self._run_of(task_id, execution_id)
        if run is None or run.kind is not ExecutionKind.CODING:
            return None
        try:
            stored = self.specifications.find(task_id, run.plan_digest)
        except SpecificationError:
            stored = None  # The task was planned again since, so it cannot be verified.
        return CodingDetail(
            execution=self._view(run),
            approval=self._approval(stored) if stored else None,
            result=self.executions.get_result(run.id),
        )

    # --- Internals -------------------------------------------------------------------

    def _files(self, task_id: str) -> Mapping[str, bytes]:
        try:
            snapshot = self.snapshots.attached_snapshot(task_id)
            if snapshot is None:
                raise SpecificationConflictError(
                    "FORG can only change code for a task that has a repository."
                )
            return build_bundle(*snapshot).files
        except (SnapshotUnavailableError, RepositoryTransferError):
            raise SpecificationConflictError(
                "The task's repository snapshot cannot be used."
            ) from None

    def _may_edit(self, path: str, files: Mapping[str, bytes]) -> bool:
        return is_editable_path(path) and (
            path not in files or read_text(files[path]) is not None
        )

    def _plan(self, task_id: str) -> TaskPlan:
        with connection_scope(self.database) as connection:
            row = connection.execute(
                "SELECT plan_json FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        if row is None or row["plan_json"] is None:
            raise SpecificationConflictError("The task has no plan yet.")
        return TaskPlan.model_validate_json(row["plan_json"])

    def _approval(self, stored: StoredSpecification) -> CodingApproval:
        specification = stored.specification
        assert isinstance(specification, CodingSpecification)
        approval = stored.approval
        with connection_scope(self.database) as connection:
            subject = connection.execute(
                "SELECT t.description, r.display_name, r.owner, r.selected_branch, "
                "r.commit_sha FROM tasks t JOIN repositories r ON r.id = t.repository_id "
                "WHERE t.id = ?",
                (stored.task_id,),
            ).fetchone()
        if subject is None:
            raise SpecificationConflictError("The task's repository is not available.")
        name = subject["display_name"]
        return CodingApproval(
            revision=stored.revision,
            digest=stored.digest,
            permitted_files=specification.permitted_files,
            allow_deletion=specification.allow_deletion,
            max_repairs=specification.max_repairs,
            checks=[
                ApprovedCheck(
                    argv=command.argv,
                    working_directory=command.working_directory,
                    kind=check_kind(command.argv),
                )
                for command in specification.commands
            ],
            timeout_seconds=sum(c.timeout_seconds for c in specification.commands),
            plan_summary=self._plan(stored.task_id).summary,
            task_description=subject["description"],
            repository=f"{subject['owner']}/{name}" if subject["owner"] else name,
            branch=subject["selected_branch"],
            commit=subject["commit_sha"],
            approved_by_user_id=approval.approved_by_user_id if approval else None,
            approved_at=approval.approved_at.isoformat() if approval else None,
        )

