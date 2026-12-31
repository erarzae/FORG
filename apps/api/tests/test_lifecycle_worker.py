"""The lifecycle worker against the real database with the fake provider."""

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import logging
from pathlib import Path
import socket
from threading import Barrier
from typing import Any

import httpx
import pytest

from forg_api.agent.models import TaskCreate, TaskPlan
from forg_api.agent.state import TaskStatus
from forg_api.agent.task_manager import (
    ActiveTaskDeletionError,
    InvalidTaskTransitionError,
    TaskManager,
)
from forg_api.core.config import Settings
from forg_api.execution.lifecycle import SandboxLifecycleWorker, create_lifecycle_worker
from forg_api.execution.models import (
    ExecutionCreate,
    ExecutionEventType,
    ExecutionState as RunState,
    TaskExecutionRun,
)
from forg_api.execution.sandbox import (
    SandboxAuthenticationError,
    SandboxCommand,
    SandboxCommandResult,
    SandboxConfigurationError,
    SandboxDomainRule,
    SandboxErrorInfo,
    SandboxInvalidRequestError,
    SandboxNetworkPolicy,
    SandboxNotFoundError,
    SandboxProviderError,
    SandboxTimeoutError,
    SandboxUnavailableError,
)
from forg_api.execution.sandbox.fake_provider import (
    FakeCommandOutcome,
    FakeSandboxProvider,
)
from forg_api.execution.sandbox.ledger import SandboxLedgerState, SandboxRunState
from forg_api.execution.sandbox.models import RepositorySandboxCommand
from forg_api.execution.sandbox.transfer import RUN_ENVIRONMENT
from forg_api.execution.sandbox.sprites_provider import SpritesSandboxProvider
from forg_api.execution.specification import (
    MAX_OUTPUT_BYTES,
    MAX_TIMEOUT_SECONDS,
)
from forg_api.storage.database import CURRENT_SCHEMA_VERSION, Database, connection_scope
from forg_api.storage.execution_repository import (
    ExecutionLeaseLostError,
    ExecutionRepository,
)
from forg_api.storage.sandbox_repository import SandboxLedger
from forg_api.storage.specification_repository import SpecificationRepository
from forg_api.storage.task_repository import TaskRepository

LOST = SandboxTimeoutError("private-detail", outcome_unknown=True)
PROVISIONING = ["create", "set_network_policy", "get_network_policy"]


@pytest.fixture(autouse=True)
def refuse_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("Worker tests must not use the network.")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


def command(*argv: str, **changes: Any) -> dict[str, Any]:
    return {
        "argv": list(argv),
        "working_directory": ".",
        "timeout_seconds": 60,
        "max_output_bytes": 1000,
        "required_verification": False,
        **changes,
    }


# Two ordinary commands, then the required verification.
COMMANDS = [
    command("ruff", "check"),
    command("mypy", "src", working_directory="apps/api", timeout_seconds=30),
    command("pytest", "-q", required_verification=True),
]


def spec(commands: list[dict[str, Any]]) -> str:
    return json.dumps(
        {
            "specification_version": 1,
            "allowed_executables": sorted({c["argv"][0] for c in commands}),
            "commands": commands,
        }
    )


def plan(summary: str = "Fix it") -> TaskPlan:
    return TaskPlan.model_validate(
        {
            "summary": summary,
            "requirements": [],
            "repository_facts": [],
            "assumptions": [],
            "files_likely_affected": [],
            "implementation_steps": [{"order": 1, "action": "rm -rf / # plan-text"}],
            "potential_risks": [],
            "verification_strategy": ["bash -c 'plan-text'"],
            "clarifying_questions": [],
        }
    )


class World:
    """One approved task with an accepted execution."""

    def __init__(self, path: Path, commands: list[dict[str, Any]]) -> None:
        self.database = Database(str(path))
        self.database.initialize()
        self.executions = ExecutionRepository(self.database)
        self.specifications = SpecificationRepository(self.database)
        self.ledger = SandboxLedger(self.database)
        self.tasks = TaskManager(
            TaskRepository(self.database), execution_repository=self.executions
        )
        self.provider = FakeSandboxProvider()
        self.commands = commands
        self.task_id = self.tasks.submit(TaskCreate(description="Fix it")).id
        self.prepare_task()
        self.tasks.transition(self.task_id, TaskStatus.ANALYZING)
        self.tasks.transition(self.task_id, TaskStatus.PLANNING)
        self.tasks.save_plan(self.task_id, plan())
        self.digest = self.approve().digest
        self.run_id = self.create_run(self.digest).id

    def prepare_task(self) -> None:
        """Change the task while it is still queued."""

    def approve(self, commands: list[dict[str, Any]] | None = None):
        stored = self.specifications.submit(
            self.task_id, spec(self.commands if commands is None else commands)
        )
        return self.specifications.approve(
            self.task_id, approved_by="ada", reviewed_digest=stored.digest
        )

    def create_run(self, digest: str) -> TaskExecutionRun:
        return self.executions.create(
            ExecutionCreate(task_id=self.task_id, plan_digest=digest)
        )

    def revoke(self) -> None:
        self.specifications.revoke(
            self.task_id, revoked_by="ada", reason="Stop", reviewed_digest=self.digest
        )

    def worker(self, **options: Any) -> SandboxLifecycleWorker:
        return SandboxLifecycleWorker(self.database, self.provider, **options)

    def go(self, **options: Any) -> TaskExecutionRun:
        run = asyncio.run(self.worker(**options).run_once())
        assert run is not None and run.id == self.run_id
        return run

    @property
    def run(self) -> TaskExecutionRun:
        run = self.executions.get(self.run_id)
        assert run is not None
        return run

    @property
    def sandbox(self):
        [record] = self.ledger.list_for_execution(self.run_id)
        return record

    def sent(self, operation: str = "execute") -> list[str | None]:
        return [
            o.program for o in self.provider.operations if o.operation == operation
        ]

    def expire_lease(self) -> None:
        self.sql("UPDATE task_execution_runs SET lease_expires_at = '2000-01-01'")

    def sql(self, statement: str, *values: object) -> list[tuple]:
        with connection_scope(self.database) as connection:
            return [tuple(row) for row in connection.execute(statement, values)]

    def before_execute(self, number: int, action: Callable[[], object]) -> None:
        """Run ``action`` while command ``number`` is being executed."""
        original = self.provider.execute
        calls = 0

        async def execute(sandbox_id: str, sent: SandboxCommand):
            nonlocal calls
            calls += 1
            if calls == number:
                action()
            return await original(sandbox_id, sent)

        self.provider.execute = execute  # type: ignore[method-assign]


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path / "worker.sqlite", COMMANDS)


def assert_failed(world: World, run: TaskExecutionRun, code: str) -> None:
    assert (run.state, run.safe_error_code) == (RunState.FAILED, code)
    assert run.lease_token is None and run.verification_state != "passed"
    records = world.ledger.list_for_execution(run.id)
    assert all(r.state is not SandboxLedgerState.READY for r in records)
    assert world.tasks.get(world.task_id).status is TaskStatus.PLANNING


# --- Successful lifecycle -----------------------------------------------------


def test_approved_commands_run_in_order_in_one_verified_sandbox(world: World) -> None:
    seen: list[SandboxCommand] = []
    original = world.provider.execute

    async def record(sandbox_id: str, sent: SandboxCommand):
        assert world.sandbox.state is SandboxLedgerState.READY
        assert world.sandbox.sandbox_ref == sandbox_id == world.run.sandbox_ref
        seen.append(sent)
        return await original(sandbox_id, sent)

    world.provider.execute = record  # type: ignore[method-assign]
    run = world.go()

    assert run.state is RunState.SUCCEEDED
    assert (run.verification_state, run.current_step, run.total_steps) == ("passed", 3, 3)
    assert (run.sandbox_provider, run.sandbox_ref) == ("fake", "fake-sandbox-1")
    assert run.started_at is not None and run.completed_at is not None
    assert seen == [
        # Never the image's default user, which can become root.
        RepositorySandboxCommand(
            argv=item["argv"],
            working_directory=directory,
            environment=RUN_ENVIRONMENT,
            timeout_seconds=item["timeout_seconds"],
            max_output_bytes=1000,
        )
        for item, directory in zip(
            COMMANDS, ["/workspace", "/workspace/apps/api", "/workspace"], strict=True
        )
    ]
    operations = [o.operation for o in world.provider.operations]
    assert operations == [*PROVISIONING, *["execute"] * 3, "delete", "get_status"]
    assert world.sandbox.state is SandboxLedgerState.DELETED
    # Recorded with the confirmed deletion, not only in the ledger.
    assert (run.cleanup_state, world.run.cleanup_state) == ("deleted", "deleted")
    assert [r.state for r in world.ledger.list_runs(world.sandbox.id)] == [
        SandboxRunState.SUCCEEDED
    ] * 3
    stages = [event.stage for event in world.executions.list_events(run.id)]
    assert [stage for stage in stages if stage] == [
        "provisioning",
        "preparing",
        "running",
        "verifying",
        "succeeded",
    ]


def test_success_does_not_complete_the_task(world: World) -> None:
    assert world.go().state is RunState.SUCCEEDED
    assert world.tasks.get(world.task_id).status is TaskStatus.PLANNING
    world.tasks.transition(world.task_id, TaskStatus.EXECUTING)
    world.tasks.transition(world.task_id, TaskStatus.TESTING)
    with pytest.raises(InvalidTaskTransitionError, match="disabled"):
        world.tasks.transition(world.task_id, TaskStatus.COMPLETED)


def test_nothing_to_claim_still_cleans_up(world: World) -> None:
    world.go()
    assert asyncio.run(world.worker().run_once()) is None


# --- Approval -----------------------------------------------------------------


def edited(world: World, statement: str) -> Callable[[], object]:
    """Change protected rows as someone with database access could."""

    def apply() -> None:
        for (name,) in world.sql(
            "SELECT name FROM sqlite_master WHERE type = 'trigger' "
            "AND name LIKE 'trg_execution_specification%'"
        ):
            world.sql(f"DROP TRIGGER {name}")
        world.sql(statement)

    return apply


APPROVAL_PROBLEMS: dict[str, tuple[Callable[[World], Callable[[], object]], str]] = {
    "revoked": (lambda w: w.revoke, "approval_revoked"),
    "new-revision": (
        lambda w: lambda: w.specifications.submit(w.task_id, spec(COMMANDS[1:])),
        "approval_missing",
    ),
    "new-approved-revision": (
        lambda w: lambda: w.approve(COMMANDS[2:]),
        "approval_mismatch",
    ),
    "new-plan": (
        lambda w: lambda: w.tasks.save_plan(w.task_id, plan("Other")),
        "specification_invalid",
    ),
    "run-digest": (
        lambda w: lambda: w.sql("UPDATE task_execution_runs SET plan_digest = 'é'"),
        "approval_mismatch",
    ),
    "approval-deleted": (
        lambda w: edited(w, "DELETE FROM execution_specification_approvals"),
        "approval_missing",
    ),
    "approval-inconsistent": (
        lambda w: edited(
            w, "UPDATE execution_specification_approvals SET digest = 'sha256:x'"
        ),
        "specification_invalid",
    ),
    "specification-edited": (
        lambda w: edited(
            w,
            "UPDATE execution_specifications "
            "SET document_json = replace(document_json, '\"-q\"', '\"-v\"')",
        ),
        "specification_invalid",
    ),
    "expired": (
        lambda w: edited(
            w,
            "UPDATE execution_specification_approvals "
            "SET approved_at = '2020-01-01T00:00:00+00:00'",
        ),
        "approval_expired",
    ),
    "future": (
        lambda w: edited(
            w,
            "UPDATE execution_specification_approvals "
            "SET approved_at = '2999-01-01T00:00:00+00:00'",
        ),
        "approval_expired",
    ),
}


@pytest.mark.parametrize("problem", APPROVAL_PROBLEMS)
def test_nothing_is_provisioned_without_a_valid_approval(
    world: World, problem: str
) -> None:
    prepare, code = APPROVAL_PROBLEMS[problem]
    prepare(world)()
    run = world.go()
    assert_failed(world, run, code)
    assert run.cleanup_state == "not_required"
    assert world.provider.operations == ()


@pytest.mark.parametrize("problem", APPROVAL_PROBLEMS)
@pytest.mark.parametrize("number", [1, 2])
def test_approval_is_checked_again_before_every_command(
    world: World, problem: str, number: int
) -> None:
    prepare, code = APPROVAL_PROBLEMS[problem]
    world.before_execute(number, prepare(world))
    run = world.go()
    assert_failed(world, run, code)
    # The command in progress finishes; the next one is never sent.
    assert world.sent() == ["ruff", "mypy"][:number]
    assert world.sandbox.state is SandboxLedgerState.DELETED


def test_revocation_during_provisioning_prevents_every_command(world: World) -> None:
    async def scenario() -> None:
        hold = world.provider.hold_next("get_network_policy")
        task = asyncio.create_task(world.worker().run_once())
        await hold.reached.wait()
        world.revoke()
        hold.release.set()
        await task

    asyncio.run(scenario())
    assert_failed(world, world.run, "approval_revoked")
    assert world.sent() == []


def test_revocation_during_the_last_command_prevents_success(world: World) -> None:
    world.before_execute(3, world.revoke)
    assert_failed(world, world.go(), "approval_revoked")


def test_change_after_the_check_is_caught_when_the_command_is_recorded(
    world: World,
) -> None:
    worker = world.worker()
    begin_run = worker.ledger.begin_run

    def late_revocation(*args: Any, **kwargs: Any):
        world.revoke()  # After the worker's own check, before the transaction.
        return begin_run(*args, **kwargs)

    worker.ledger.begin_run = late_revocation  # type: ignore[method-assign]
    asyncio.run(worker.run_once())
    assert_failed(world, world.run, "approval_revoked")
    assert world.sent() == [] and world.ledger.list_runs(world.sandbox.id) == []


def test_approval_age_limit_is_configurable(world: World) -> None:
    run = world.go(approval_max_age=timedelta(0))
    assert_failed(world, run, "approval_expired")


def test_plan_text_is_never_executed_or_stored_by_the_worker(world: World) -> None:
    world.go()
    assert world.sent() == ["ruff", "mypy", "pytest"]
    stored = world.sql("SELECT * FROM task_execution_events") + world.sql(
        "SELECT * FROM sandbox_runs"
    )
    assert "plan-text" not in repr(stored)


# --- Sandbox readiness --------------------------------------------------------


@pytest.mark.parametrize(
    "prepare",
    [
        lambda p: p.fail_next("create", SandboxAuthenticationError("private-detail")),
        lambda p: p.fail_next("create", LOST),
        lambda p: p.lose_response("create", LOST),
        lambda p: p.fail_next("set_network_policy", SandboxProviderError("x")),
        lambda p: p.lose_response("set_network_policy", LOST),
        lambda p: p.fail_next("get_network_policy", LOST),
        lambda p: p.report_policy(SandboxNetworkPolicy(rules=())),
        lambda p: p.report_policy(
            SandboxNetworkPolicy(rules=(SandboxDomainRule(domain="*", action="allow"),))
        ),
    ],
)
def test_provisioning_failure_runs_nothing_and_queues_cleanup(
    world: World, prepare: Callable[[FakeSandboxProvider], None]
) -> None:
    prepare(world.provider)
    run = world.go()
    assert_failed(world, run, "sandbox_not_ready")
    assert world.sent() == [] and len(world.sent("create")) == 1
    assert world.sandbox.state in {
        SandboxLedgerState.CREATE_FAILED,
        SandboxLedgerState.CLEANUP_PENDING,
        SandboxLedgerState.DELETED,
    }
    # Another pass neither revives the execution nor creates anything.
    assert asyncio.run(world.worker().run_once()) is None
    assert len(world.sent("create")) == 1


def test_cleanup_between_commands_stops_the_execution(world: World) -> None:
    world.before_execute(
        1, lambda: world.ledger.request_cleanup(world.sandbox.id, "operator")
    )
    assert_failed(world, world.go(), "sandbox_not_ready")
    assert world.sent() == ["ruff"]


def test_late_create_response_cannot_make_the_sandbox_ready(world: World) -> None:
    async def scenario() -> None:
        hold = world.provider.hold_next("create")
        task = asyncio.create_task(world.worker().run_once())
        await hold.reached.wait()
        world.ledger.request_cleanup(world.sandbox.id, "operator")
        hold.release.set()
        await task

    asyncio.run(scenario())
    assert_failed(world, world.run, "sandbox_not_ready")
    events = [e.event_type for e in world.ledger.list_events(world.sandbox.id)]
    assert "created_during_cleanup" in events and "policy_confirmed" not in events
    assert world.sandbox.state is SandboxLedgerState.DELETED


# --- Command outcomes ---------------------------------------------------------


@pytest.mark.parametrize("number", [1, 3])
@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        (FakeCommandOutcome(exit_code=1), "command_failed"),
        (FakeCommandOutcome(exit_code=-9), "command_failed"),
        (FakeCommandOutcome(timed_out=True), "command_timed_out"),
        (
            FakeCommandOutcome(error=SandboxErrorInfo(code="oom", message="m")),
            "command_failed",
        ),
    ],
)
def test_unsuccessful_command_stops_the_execution(
    world: World, number: int, outcome: FakeCommandOutcome, code: str
) -> None:
    for _ in range(number - 1):
        world.provider.queue_outcome(FakeCommandOutcome())
    world.provider.queue_outcome(outcome)
    run = world.go()
    assert_failed(world, run, code)
    assert len(world.sent()) == number
    assert run.verification_state == ("failed" if number == 3 else "not_run")
    results = [
        e.metadata["outcome"]
        for e in world.executions.list_events(run.id)
        if e.event_type is ExecutionEventType.TEST_RESULT
    ]
    assert results == (["failed"] if number == 3 else [])


@pytest.mark.parametrize(
    ("error", "code", "state"),
    [
        (LOST, "command_outcome_unknown", SandboxRunState.UNKNOWN),
        (
            SandboxInvalidRequestError("private-detail"),
            "command_not_run",
            SandboxRunState.NOT_RUN,
        ),
        (SandboxNotFoundError("x"), "command_not_run", SandboxRunState.NOT_RUN),
    ],
)
def test_provider_error_is_never_retried(
    world: World, error: Exception, code: str, state: SandboxRunState
) -> None:
    world.provider.fail_next("execute", error)
    run = world.go()
    assert_failed(world, run, code)
    assert world.sent() == ["ruff"]
    assert [r.state for r in world.ledger.list_runs(world.sandbox.id)] == [state]
    assert asyncio.run(world.worker().run_once()) is None
    assert world.sent() == ["ruff"]


def test_unknown_verification_is_not_a_pass(world: World) -> None:
    world.before_execute(3, lambda: world.provider.fail_next("execute", LOST))
    run = world.go()
    assert_failed(world, run, "command_outcome_unknown")
    assert run.verification_state == "unknown"


def test_provider_that_never_answers_is_abandoned(tmp_path: Path) -> None:
    world = World(
        tmp_path / "w.sqlite",
        [command("pytest", required_verification=True, timeout_seconds=1)],
    )
    world.provider.hold_next("execute")  # Never released.
    # The deadline is the approved limit plus the grace period: 0.05 seconds here.
    run = world.go(provider_grace_seconds=-0.95)
    assert_failed(world, run, "command_outcome_unknown")
    assert world.sent() == ["pytest"]


def test_unexpected_error_ends_the_execution_safely(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    async def bug(*args: object) -> None:
        raise KeyError("private-detail")

    world.provider.execute = bug  # type: ignore[method-assign]
    assert_failed(world, world.go(), "worker_error")
    [record] = world.ledger.list_runs(world.sandbox.id)
    assert record.state is SandboxRunState.UNKNOWN
    assert "private-detail" not in caplog.text


# --- Output limits ------------------------------------------------------------


def test_output_is_cut_at_the_approved_limit(world: World) -> None:
    world.provider.queue_outcome(FakeCommandOutcome(stdout="x" * 5000, stderr="y" * 1000))
    assert world.go().state is RunState.SUCCEEDED
    first = world.ledger.list_runs(world.sandbox.id)[0]
    assert (first.stdout_bytes, first.stderr_bytes) == (1000, 1000)
    assert first.output_truncated


def test_provider_that_ignores_the_output_limit_fails_the_command(world: World) -> None:
    async def execute(sandbox_id: str, sent: SandboxCommand) -> SandboxCommandResult:
        return SandboxCommandResult(
            sandbox_id=sandbox_id,
            provider="fake",
            exit_code=0,
            stderr="x" * 1001,
            timeout_seconds=1,
        )

    world.provider.execute = execute  # type: ignore[method-assign]
    assert_failed(world, world.go(), "output_limit_exceeded")
    assert len(world.ledger.list_runs(world.sandbox.id)) == 1


@pytest.mark.parametrize(
    ("limit", "sent"), [(5, 5), (None, MAX_OUTPUT_BYTES), (MAX_OUTPUT_BYTES, MAX_OUTPUT_BYTES)]
)
def test_sprites_enforces_the_command_output_limit(limit: int | None, sent: int) -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "type": "exec",
                "exit_status": 0,
                "stdout": "x" * (sent + 1),
                "stderr": "ok",
            },
        )

    provider = SpritesSandboxProvider(
        api_token="fm2_TestOnly",
        api_base_url="https://api.sprites.dev/v1",
        api_version="2026-12-01",
        region="iad",
        request_timeout_seconds=5,
        command_timeout_seconds=5,
        transport=httpx.MockTransport(handler),
    )
    result = asyncio.run(
        provider.execute("name", SandboxCommand(argv=["true"], max_output_bytes=limit))
    )
    assert bodies[0]["max_output_bytes"] == sent
    assert len(result.stdout) == sent and result.output_truncated


def test_global_ceilings_cannot_be_raised() -> None:
    with pytest.raises(ValueError):
        SandboxCommand(argv=["true"], max_output_bytes=MAX_OUTPUT_BYTES + 1)
    assert MAX_TIMEOUT_SECONDS == 600


# --- Cancellation -------------------------------------------------------------


@pytest.mark.parametrize("through_task", [True, False])
def test_cancellation_before_the_claim(world: World, through_task: bool) -> None:
    if through_task:
        world.tasks.cancel(world.task_id)
    else:
        world.executions.request_cancellation(world.run_id)
    run = world.go()
    assert (run.state, run.cleanup_state) == (RunState.CANCELLED, "not_required")
    assert world.provider.operations == ()


@pytest.mark.parametrize(
    "stage",
    [RunState.PROVISIONING, RunState.PREPARING, RunState.RUNNING, RunState.VERIFYING],
)
def test_cancellation_at_every_stage(world: World, stage: RunState) -> None:
    worker = world.worker()
    transition = worker.executions.transition

    def cancel_after(run_id: str, target: RunState, **values: Any):
        result = transition(run_id, target, **values)
        if target is stage:
            world.tasks.cancel(world.task_id)
        return result

    worker.executions.transition = cancel_after  # type: ignore[method-assign]
    run = asyncio.run(worker.run_once())

    assert run is not None and run.state is RunState.CANCELLED
    assert run.verification_state == "not_run"
    assert len(world.sent()) == (2 if stage is RunState.VERIFYING else 0)
    assert world.sandbox.state is SandboxLedgerState.DELETED
    assert world.tasks.get(world.task_id).status is TaskStatus.CANCELLED


@pytest.mark.parametrize("operation", PROVISIONING)
def test_cancellation_during_provisioning(world: World, operation: str) -> None:
    async def scenario() -> None:
        hold = world.provider.hold_next(operation)
        task = asyncio.create_task(world.worker().run_once())
        await hold.reached.wait()
        world.tasks.cancel(world.task_id)
        hold.release.set()
        await task

    asyncio.run(scenario())
    assert world.run.state is RunState.CANCELLED
    assert world.sent() == []
    assert world.sandbox.state is SandboxLedgerState.DELETED


@pytest.mark.parametrize("number", [1, 2, 3])
def test_cancellation_during_a_command(world: World, number: int) -> None:
    world.before_execute(number, lambda: world.tasks.cancel(world.task_id))
    assert world.go().state is RunState.CANCELLED
    assert len(world.sent()) == number


def test_cancellation_just_before_success_wins(world: World) -> None:
    worker = world.worker()
    transition = worker.executions.transition

    def cancel_first(run_id: str, target: RunState, **values: Any):
        if target is RunState.SUCCEEDED:
            world.tasks.cancel(world.task_id)
        return transition(run_id, target, **values)

    worker.executions.transition = cancel_first  # type: ignore[method-assign]
    run = asyncio.run(worker.run_once())
    assert run is not None and run.state is RunState.CANCELLED


def test_cancelling_only_the_task_also_stops_the_execution(world: World) -> None:
    unlinked = TaskManager(TaskRepository(world.database))
    world.before_execute(1, lambda: unlinked.cancel(world.task_id))
    assert world.go().state is RunState.CANCELLED
    assert world.sent() == ["ruff"]


def test_task_deleted_while_running_still_cleans_up(world: World) -> None:
    def delete() -> None:
        world.tasks.cancel(world.task_id)
        # The API refuses this, but cleanup must not depend on that.
        with pytest.raises(ActiveTaskDeletionError):
            world.tasks.delete(world.task_id)
        assert world.tasks.clear_history() == 0
        with connection_scope(world.database) as connection:
            connection.execute("DELETE FROM tasks WHERE id = ?", (world.task_id,))

    world.before_execute(1, delete)
    assert asyncio.run(world.worker().run_once()) is None
    assert world.executions.get(world.run_id) is None
    assert world.sent() == ["ruff"]
    assert world.sandbox.state is SandboxLedgerState.DELETED


# --- Leases, fencing, and recovery --------------------------------------------


def crash_during(world: World, operation: str, skip: int = 0) -> None:
    """Stop a worker the way a killed process would, then let its lease expire."""

    async def scenario() -> None:
        reached = asyncio.Event()
        original = getattr(world.provider, operation)
        calls = 0

        async def hang(*args: Any):
            nonlocal calls
            calls += 1
            if calls <= skip:
                return await original(*args)
            await original(*args)  # It takes effect, but nobody learns of it.
            reached.set()
            await asyncio.Event().wait()

        setattr(world.provider, operation, hang)
        worker = world.worker()
        # A killed process records nothing more.
        for name in ("record_create_error", "record_run_error", "request_cleanup"):
            setattr(worker.ledger, name, _die)
        task = asyncio.create_task(worker.run_once())
        await reached.wait()
        task.cancel()
        with pytest.raises((asyncio.CancelledError, Killed)):
            await task
        setattr(world.provider, operation, original)

    asyncio.run(scenario())
    world.expire_lease()


class Killed(BaseException):
    """Not an ``Exception``, so that no handler can treat it as a failure."""


def _die(*args: object, **kwargs: object) -> None:
    raise Killed


@pytest.mark.parametrize("skip", [0, 1, 2])
def test_command_interrupted_by_a_crash_is_never_sent_again(
    world: World, skip: int
) -> None:
    crash_during(world, "execute", skip)
    assert world.ledger.list_runs(world.sandbox.id)[-1].state is SandboxRunState.RUNNING

    run = world.go()
    assert_failed(world, run, "command_outcome_unknown")
    assert run.attempt_count == 2
    assert world.sent() == ["ruff", "mypy", "pytest"][: skip + 1]
    assert world.ledger.list_runs(world.sandbox.id)[-1].state is SandboxRunState.UNKNOWN
    assert world.sandbox.state is SandboxLedgerState.DELETED


@pytest.mark.parametrize("operation", PROVISIONING)
def test_crash_during_provisioning_never_creates_a_second_sandbox(
    world: World, operation: str
) -> None:
    crash_during(world, operation)
    assert_failed(world, world.go(), "sandbox_not_ready")
    assert len(world.sent("create")) == 1 and world.sent() == []


def test_crash_between_commands_resumes_after_the_last_finished_one(
    world: World,
) -> None:
    worker = world.worker()
    progress = worker.executions.record_progress

    def crash(*args: Any, **values: Any) -> None:
        if values["current_step"] == 2:
            raise KeyboardInterrupt
        progress(*args, **values)

    worker.executions.record_progress = crash  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(worker.run_once())
    assert world.sent() == ["ruff", "mypy"]
    assert asyncio.run(world.worker().run_once()) is None  # Still leased.

    world.expire_lease()
    run = world.go()
    assert (run.state, run.attempt_count) == (RunState.SUCCEEDED, 2)
    assert world.sent() == ["ruff", "mypy", "pytest"]
    assert len(world.sent("create")) == 1


def test_recovered_execution_still_needs_its_approval(world: World) -> None:
    crash_during(world, "execute", 1)
    world.revoke()
    assert_failed(world, world.go(), "approval_revoked")
    assert world.sent() == ["ruff", "mypy"]


def test_crash_after_the_end_leaves_cleanup_to_the_next_pass(world: World) -> None:
    worker = world.worker()

    async def crash() -> int:
        raise KeyboardInterrupt

    worker.clean_up = crash  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(worker.run_once())
    assert world.run.state is RunState.SUCCEEDED
    assert world.sandbox.state is SandboxLedgerState.READY

    asyncio.run(world.worker().clean_up())
    assert world.sandbox.state is SandboxLedgerState.DELETED


def test_repeated_crashes_end_the_execution_and_its_sandbox(world: World) -> None:
    crash_during(world, "execute")
    world.sql("UPDATE task_execution_runs SET attempt_count = 4")
    assert asyncio.run(world.worker().run_once()) is None
    assert_failed(world, world.run, "worker_interrupted")
    assert world.sandbox.state is SandboxLedgerState.DELETED


def test_a_cancelled_execution_ends_as_cancelled_after_repeated_crashes(world: World) -> None:
    crash_during(world, "execute")
    world.executions.request_cancellation(world.run.id)
    world.sql("UPDATE task_execution_runs SET attempt_count = 4, lease_expires_at = '2000-01-01'")
    assert asyncio.run(world.worker().run_once()) is None
    assert (world.run.state, world.run.safe_error_code) == (RunState.CANCELLED, None)
    assert world.sandbox.state is SandboxLedgerState.DELETED


def test_concurrent_workers_run_each_command_once(world: World) -> None:
    barrier = Barrier(6)

    def work(_: int) -> bool:
        worker = world.worker()
        barrier.wait(timeout=30)
        return asyncio.run(worker.run_once()) is not None

    with ThreadPoolExecutor(max_workers=6) as pool:
        assert sum(pool.map(work, range(6))) == 1
    assert world.run.state is RunState.SUCCEEDED
    assert world.sent() == ["ruff", "mypy", "pytest"]
    assert len(world.sent("create")) == 1


def test_lease_is_renewed_while_a_command_runs(world: World) -> None:
    async def scenario() -> None:
        worker = world.worker(renew_seconds=0.001)
        renewed = asyncio.Event()
        renew = worker.renew

        def count(run: TaskExecutionRun) -> bool:
            result = renew(run)
            assert result
            renewed.set()
            return result

        worker.renew = count  # type: ignore[method-assign]
        hold = world.provider.hold_next("execute")
        task = asyncio.create_task(worker.run_once())
        await hold.reached.wait()
        renewed.clear()
        before = world.run.lease_expires_at
        await renewed.wait()
        assert world.run.lease_expires_at > before
        hold.release.set()
        await task

    asyncio.run(scenario())
    assert world.run.state is RunState.SUCCEEDED


@pytest.mark.parametrize("operation", [*PROVISIONING, "execute"])
def test_stale_worker_stops_and_leaves_the_execution_alone(
    world: World, operation: str
) -> None:
    async def scenario() -> None:
        hold = world.provider.hold_next(operation)
        task = asyncio.create_task(world.worker(renew_seconds=0.001).run_once())
        await hold.reached.wait()
        world.expire_lease()
        newer = world.executions.claim()
        assert newer is not None
        events = len(world.executions.list_events(world.run_id))
        await task  # The next renewal fails, which abandons the operation.
        assert world.run == newer
        assert len(world.executions.list_events(world.run_id)) == events

    asyncio.run(scenario())
    if operation == "execute":
        # The sandbox belongs to the newer worker, so it was not touched.
        assert world.sandbox.state is SandboxLedgerState.READY
        [record] = world.ledger.list_runs(world.sandbox.id)
        assert record.state is SandboxRunState.UNKNOWN
    else:
        assert world.sandbox.state is not SandboxLedgerState.READY


def test_stale_worker_cannot_record_or_start_a_command(world: World) -> None:
    newer: list[TaskExecutionRun] = []

    def take_over() -> None:
        world.expire_lease()
        claimed = world.executions.claim()
        assert claimed is not None
        newer.append(claimed)

    world.before_execute(1, take_over)
    asyncio.run(world.worker().run_once())
    assert world.run == newer[0]
    assert world.sent() == ["ruff"]
    assert world.sandbox.state is SandboxLedgerState.READY


def test_takeover_after_the_check_is_caught_when_the_command_is_recorded(
    world: World,
) -> None:
    worker = world.worker()
    begin_run = worker.ledger.begin_run

    def late_takeover(*args: Any, **kwargs: Any):
        world.expire_lease()
        assert world.executions.claim() is not None
        return begin_run(*args, **kwargs)

    worker.ledger.begin_run = late_takeover  # type: ignore[method-assign]
    asyncio.run(worker.run_once())
    assert world.sent() == [] and world.ledger.list_runs(world.sandbox.id) == []


def test_every_worker_write_is_fenced(world: World) -> None:
    world.executions.claim()
    values = (world.run_id, "stale-token")
    for write in (
        lambda: world.executions.require_active(*values),
        lambda: world.executions.record_progress(*values, current_step=1, total_steps=1),
        lambda: world.executions.attach_sandbox(*values, provider="a", sandbox_ref="b"),
    ):
        with pytest.raises(ExecutionLeaseLostError):
            write()


def test_execution_cannot_switch_sandboxes(world: World) -> None:
    run = world.executions.claim()
    assert run is not None and run.lease_token is not None
    for _ in range(2):
        world.executions.attach_sandbox(
            run.id, run.lease_token, provider="fake", sandbox_ref="one"
        )
    with pytest.raises(ValueError, match="different sandbox"):
        world.executions.attach_sandbox(
            run.id, run.lease_token, provider="fake", sandbox_ref="two"
        )


# --- Cleanup ------------------------------------------------------------------


def test_cleanup_leaves_other_sandboxes_alone(world: World) -> None:
    running = world.ledger.reserve(
        provider="fake", idempotency_key="other", execution_id=world.run_id
    )
    unowned = world.ledger.reserve(provider="fake", idempotency_key="unowned")
    ended = world.ledger.reserve(
        provider="fake", idempotency_key="ended", execution_id="deleted-execution"
    )
    assert world.ledger.request_finished_cleanup() == 1
    assert world.ledger.get(running.id) == running
    assert world.ledger.get(unowned.id) == unowned
    assert world.ledger.get(ended.id).state is SandboxLedgerState.ABANDONED


def test_failed_deletion_waits_for_its_backoff(world: World) -> None:
    world.provider.fail_next("delete", SandboxProviderError("private-detail"))
    assert world.go().state is RunState.SUCCEEDED
    assert world.sandbox.state is SandboxLedgerState.CLEANUP_PENDING
    assert asyncio.run(world.worker().clean_up()) == 0  # Not due yet.
    assert len(world.sent("delete")) == 1

    world.sql("UPDATE sandbox_ledger SET next_cleanup_at = created_at")
    asyncio.run(world.worker().clean_up())
    assert world.sandbox.state is SandboxLedgerState.DELETED
    assert len(world.ledger.list_deletion_attempts(world.sandbox.id)) == 2


def test_unexplained_not_found_is_not_treated_as_deleted(world: World) -> None:
    world.provider.fail_next("delete", SandboxNotFoundError("missing"))
    world.go()
    assert world.sandbox.state is SandboxLedgerState.CLEANUP_PENDING
    assert world.sandbox.last_code == "missing_unverified"


# --- Privacy, configuration, and database -------------------------------------


@pytest.mark.parametrize("failing", [False, True])
def test_output_and_errors_never_reach_logs_or_the_database(
    world: World, caplog: pytest.LogCaptureFixture, failing: bool
) -> None:
    world.provider.queue_outcome(
        FakeCommandOutcome(stdout="output-secret", stderr="output-secret")
    )
    if failing:
        world.before_execute(
            2,
            lambda: world.provider.fail_next(
                "execute",
                SandboxProviderError(
                    "Bearer fm2_secret", code="fm2_secret", outcome_unknown=True
                ),
            ),
        )
    with caplog.at_level(logging.DEBUG):
        run = world.go()
    with connection_scope(world.database) as connection:
        stored = "\n".join(connection.iterdump())
    assert run.state is (RunState.FAILED if failing else RunState.SUCCEEDED)
    assert "secret" not in stored + caplog.text + repr(run)


def settings(monkeypatch: pytest.MonkeyPatch, **values: Any) -> Settings:
    for name in ("SPRITES_TOKEN", "FORG_SANDBOX_PROVIDER", "FORG_SANDBOX_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FORG_ENVIRONMENT", values.pop("environment", "development"))
    return Settings(_env_file=None, **values)


def test_worker_needs_sandboxes_enabled_and_an_allowed_provider(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = {"FORG_SANDBOX_PROVIDER": "fake"}
    default = settings(monkeypatch, **fake)
    assert default.sandbox_enabled is False
    with pytest.raises(SandboxUnavailableError, match="disabled"):
        create_lifecycle_worker(default, world.database)
    with pytest.raises(SandboxConfigurationError, match="FORG_ENVIRONMENT"):
        create_lifecycle_worker(
            settings(
                monkeypatch, environment="production", FORG_SANDBOX_ENABLED=True, **fake
            ),
            world.database,
        )
    worker = create_lifecycle_worker(
        settings(monkeypatch, FORG_SANDBOX_ENABLED=True, **fake), world.database
    )
    assert isinstance(worker.provider, FakeSandboxProvider)
    assert world.run.state is RunState.ACCEPTED


def test_application_never_starts_the_worker_for_approved_commands() -> None:
    source = Path(__file__).parents[1] / "src" / "forg_api"
    code = {
        path.relative_to(source).as_posix(): path.read_text(encoding="utf-8")
        for path in source.rglob("*.py")
    }
    # The worker for approved specifications still has no way to be started.
    assert sorted(name for name in code if "execution.lifecycle" in code[name]) == [
        "execution/coding.py",
        "execution/connectivity.py",
        "execution/service.py",
    ]
    assert sorted(name for name in code if "SandboxLifecycleWorker" in code[name]) == [
        "execution/coding.py",  # These extend it for their own kind.
        "execution/connectivity.py",
        "execution/lifecycle.py",
        "execution/service.py",
    ]
    assert [name for name in code if "create_lifecycle_worker" in code[name]] == [
        "execution/lifecycle.py"
    ]
    assert [name for name in code if "execution.connectivity" in code[name]] == [
        "api/v1/routes/executions.py"
    ]
    from forg_api.main import app

    paths = app.openapi()["paths"]
    assert {path: set(paths[path]) for path in paths if "execut" in path} == {
        "/api/v1/execution/status": {"get"},
        "/api/v1/tasks/{task_id}/executions": {"post"},
        "/api/v1/tasks/{task_id}/executions/latest": {"get"},
        "/api/v1/tasks/{task_id}/executions/{execution_id}/cancel": {"post"},
        "/api/v1/tasks/{task_id}/executions/{execution_id}/coding": {"get"},
    }


def test_database_stays_valid(world: World) -> None:
    world.go()
    before = world.run
    world.database.initialize()
    assert world.run == before
    assert world.sql("PRAGMA integrity_check") == [("ok",)]
    assert world.sql("PRAGMA foreign_key_check") == []
    assert world.sql("SELECT MAX(version) FROM schema_migrations") == [
        (CURRENT_SCHEMA_VERSION,)
    ]
