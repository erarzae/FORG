"""The status of a task follows its coding execution, and nothing else moves it."""

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
from typing import Any

import pytest

from forg_api.agent.planner import PlannerQuotaError, PlannerRateLimitError
from forg_api.agent.state import TaskStatus
from forg_api.agent.task_manager import InvalidTaskTransitionError
from forg_api.api.v1.routes import executions as routes
from forg_api.execution.models import ExecutionEventType, ExecutionState
from forg_api.execution.sandbox.fake_provider import FakeCommandOutcome
from forg_api.execution.state import task_status_of
from forg_api.storage.execution_repository import ExecutionLeaseLostError
from forg_api.storage.task_repository import TaskDeletion
from test_coding import (  # noqa: F401
    BODY, FAILED, FIX, GOOD, World, crash_during_check, outcome, recover, world,
)

T, E = TaskStatus, ExecutionState


def status(world: World) -> TaskStatus:
    return world.tasks.get(world.task_id).status


def states(world: World) -> tuple[str, str]:
    """What the API shows of the task and of its newest execution."""
    task = world.http.get(f"/api/v1/tasks/{world.task_id}").json()
    return task["status"], world.call("GET", "executions/latest").json()["state"]


def fail(world: World) -> dict[str, Any]:
    world.model.answers = [GOOD, FIX]
    world.provider.set_outcome(("npm", "run", "test"), FAILED)
    detail = world.go()
    assert outcome(detail) == ("failed", "checks_failed")
    world.provider.set_outcome(("npm", "run", "test"), FakeCommandOutcome(exit_code=0))
    return detail


def new_sandbox(world: World) -> None:
    """A real one starts empty, but the folder that plays it still holds the last run."""
    for name in ("workspace", "var/lib"):
        shutil.rmtree(world.provider.root / name, ignore_errors=True)
    (world.provider.root / "var/lib").mkdir(parents=True)


def lose_the_worker(world: World) -> None:
    long_ago = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    world.sql("UPDATE task_execution_runs SET lease_expires_at = ? WHERE lease_token IS NOT NULL", long_ago)


@pytest.mark.parametrize(
    ("state", "verified", "stopped", "expected"),
    [
        (E.ACCEPTED, False, False, T.EXECUTING),
        (E.PROVISIONING, False, False, T.EXECUTING),
        (E.PREPARING, False, False, T.EXECUTING),
        (E.RUNNING, False, False, T.EXECUTING),
        (E.VERIFYING, False, False, T.TESTING),
        (E.CANCELLING, False, True, None),
        (E.SUCCEEDED, True, False, T.COMPLETED),
        (E.SUCCEEDED, False, False, T.PLANNING),
        (E.FAILED, False, False, T.FAILED),
        (E.FAILED, True, False, T.FAILED),
        (E.FAILED, False, True, T.CANCELLED),
        (E.CLEANUP_FAILED, False, False, T.FAILED),
        (E.CANCELLED, False, True, T.CANCELLED),
        (E.CANCELLED, False, False, T.CANCELLED),
    ],
)
def test_every_state_has_one_status(
    state: ExecutionState, verified: bool, stopped: bool, expected: TaskStatus | None
) -> None:
    assert task_status_of(state, verified=verified, cancellation_requested=stopped) is expected
    assert set(E) == {
        E.ACCEPTED, E.PROVISIONING, E.PREPARING, E.RUNNING, E.VERIFYING, E.CANCELLING,
        E.SUCCEEDED, E.FAILED, E.CLEANUP_FAILED, E.CANCELLED,
    }


def test_a_verified_success_completes_the_task(world: World) -> None:
    seen: list[tuple[str, TaskStatus]] = []
    transition = world.executions.__class__.transition

    def watch(self: Any, execution_id: str, target: ExecutionState, **values: Any) -> Any:
        run = transition(self, execution_id, target, **values)
        seen.append((target.value, status(world)))
        return run

    world.executions.__class__.transition = watch  # type: ignore[method-assign]
    try:
        run = world.record()
        assert status(world) is T.EXECUTING  # From the moment it is approved.
        world.model.answers = [GOOD]
        asyncio.run(world.worker().run_once())
    finally:
        world.executions.__class__.transition = transition  # type: ignore[method-assign]
    assert world.executions.get(run.id).state is E.SUCCEEDED
    assert seen == [
        ("provisioning", T.EXECUTING), ("preparing", T.EXECUTING), ("running", T.EXECUTING),
        ("verifying", T.TESTING), ("succeeded", T.COMPLETED),
    ]
    assert world.tasks.get(world.task_id).error is None
    # The history of the execution ends with what completed the task.
    events = world.executions.list_events(run.id, limit=500)
    assert events[-1].event_type is ExecutionEventType.COMPLETION
    assert [e.sequence for e in events] == list(range(1, len(events) + 1))


def test_failed_verification_fails_the_task_and_says_why(world: World) -> None:
    fail(world)
    assert states(world) == ("failed", "failed")
    task = world.tasks.get(world.task_id)
    assert task.error == "The changes were made, but the approved checks did not pass."


@pytest.mark.parametrize("ending", ["completed", "failed"])
def test_a_retry_needs_a_new_approval_and_starts_clean(world: World, ending: str) -> None:
    first = fail(world) if ending == "failed" else world.go()
    assert states(world)[0] == ending
    # The used approval starts nothing, and repeating the old request changes nothing.
    digest = first["approval"]["digest"]
    assert world.start(digest, "key-00001").json()["id"] == first["execution"]["id"]
    assert world.start(digest, "key-00002").status_code == 409
    assert states(world)[0] == ending
    # Preparing another one does not reopen the task either. Only starting it does.
    renewed = world.review()["digest"]
    assert states(world)[0] == ending
    seen: list[tuple[str, str | None]] = []

    def during(workspace: Path) -> None:
        task = world.tasks.get(world.task_id)
        seen.append((task.status.value, task.error))
        # No second one can be prepared or started meanwhile.
        assert world.call("POST", "coding/specification", BODY).status_code == 409

    world.provider.during_check = during
    world.model.answers = [GOOD]
    new_sandbox(world)
    second = world.start(renewed, "key-00002")
    assert second.status_code == 202
    assert set(seen) == {("testing", None)}
    assert states(world) == ("completed", "succeeded")
    # The earlier execution and its history stay as they were.
    assert world.detail(first["execution"]["id"])["execution"]["state"] == first["execution"]["state"]


@pytest.mark.parametrize("way", ["execution", "task"])
def test_stopping_cancels_the_task_for_good(world: World, way: str) -> None:
    async def scenario() -> str:
        run = world.record()
        never, reached = asyncio.Event(), asyncio.Event()

        async def wait() -> Any:
            reached.set()
            await never.wait()

        world.model.answers = [wait]
        work = asyncio.create_task(world.worker(cancel_poll_seconds=0.01).run_once())
        await asyncio.wait_for(reached.wait(), 20)
        if way == "execution":
            world.service.cancel(world.task_id, run.id)
            assert status(world) is T.EXECUTING  # Until it has really stopped.
        else:
            assert world.tasks.cancel(world.task_id).status is T.CANCELLED
        await asyncio.wait_for(work, 20)
        return run.id

    run_id = asyncio.run(scenario())
    assert states(world) == ("cancelled", "cancelled")
    assert world.tasks.get(world.task_id).error is None
    events = [e.event_type for e in world.executions.list_events(run_id, limit=500)]
    assert events[-2:] == [ExecutionEventType.CANCELLATION] * 2
    assert world.call("POST", "coding/specification", BODY).status_code == 409
    assert world.start("sha256:" + "0" * 64, "key-00031").status_code == 409


def test_stopping_before_a_worker_starts(world: World) -> None:
    run = world.record()
    assert world.call("POST", f"executions/{run.id}/cancel").status_code == 200
    assert states(world) == ("cancelled", "cancelled")


def test_success_and_cancellation_do_not_contradict_each_other(world: World) -> None:
    """Whichever was stored first decides both."""
    world.go()
    with pytest.raises(InvalidTaskTransitionError, match="completed"):
        world.tasks.cancel(world.task_id)
    assert states(world) == ("completed", "succeeded")


def test_cancelling_a_task_survives_a_worker_that_moves_it_on(world: World, monkeypatch) -> None:
    world.tasks.transition(world.task_id, T.EXECUTING)
    get, moved = world.tasks.repository.transition, []

    def race(**values: Any) -> bool:
        if not moved:
            moved.append(1)
            world.sql("UPDATE tasks SET status = 'testing' WHERE id = ?", world.task_id)
        return get(**values)

    monkeypatch.setattr(world.tasks.repository, "transition", race)
    assert world.tasks.cancel(world.task_id).status is T.CANCELLED


def test_an_interrupted_execution_fails_the_task_and_can_be_tried_again(world: World) -> None:
    crash_during_check(world)
    assert status(world) is T.TESTING
    recover(world)
    assert status(world) is T.TESTING  # Its lease holds, so it may only be slow.
    lose_the_worker(world)
    recover(world)
    assert states(world) == ("failed", "failed")
    assert "interrupted" in world.tasks.get(world.task_id).error
    world.model.answers = [GOOD]
    new_sandbox(world)
    assert world.start(key="key-00077").status_code == 202
    assert states(world) == ("completed", "succeeded")


def test_an_interrupted_cancellation_ends_as_cancelled(world: World) -> None:
    run = crash_during_check(world)
    world.executions.request_cancellation(run.id)
    lose_the_worker(world)
    recover(world)
    assert states(world) == ("cancelled", "cancelled")


@pytest.mark.parametrize("stopped", [False, True])
def test_a_run_that_lost_too_many_workers(world: World, stopped: bool) -> None:
    run = world.record()
    if stopped:
        world.executions.request_cancellation(run.id)
    world.sql("UPDATE task_execution_runs SET attempt_count = 9")
    assert asyncio.run(world.worker().run_once()) is None
    assert states(world) == (("cancelled",) * 2 if stopped else ("failed",) * 2)


def test_a_stale_worker_changes_neither_the_execution_nor_the_task(world: World) -> None:
    run = crash_during_check(world)
    [(token,)] = world.sql("SELECT lease_token FROM task_execution_runs")

    def late_success() -> None:
        with pytest.raises((ExecutionLeaseLostError, ValueError)):
            world.executions.transition(
                run.id, E.SUCCEEDED, lease_token=token, verification_state="passed",
                event_type=ExecutionEventType.COMPLETION, safe_message="Done.",
            )

    lose_the_worker(world)
    late_success()
    assert status(world) is T.TESTING
    recover(world)
    late_success()
    assert states(world) == ("failed", "failed")
    # Nor while a newer execution of the same task runs, or after it.
    world.model.answers = [GOOD]
    seen: list[TaskStatus] = []
    world.provider.during_check = lambda workspace: (late_success(), seen.append(status(world)))
    new_sandbox(world)
    assert world.start(key="key-00077").status_code == 202
    late_success()
    assert set(seen) == {T.TESTING} and states(world) == ("completed", "succeeded")


def test_changes_that_nothing_tested_do_not_complete_the_task(world: World) -> None:
    detail = world.go(checks=[], check_syntax=True)
    assert outcome(detail) == ("succeeded", None)
    assert detail["result"]["verification"] == "syntax_only"
    # It stays open, with its plan, so that a run with tests can be approved.
    assert states(world) == ("planning", "succeeded")


def test_a_connectivity_check_decides_nothing_about_the_task(world: World) -> None:
    world.go()
    world.http.app.dependency_overrides[routes.may_check] = lambda: True
    check = world.call("POST", "executions", {"kind": "connectivity_check"}, "key-00042")
    assert check.status_code == 202
    assert status(world) is T.COMPLETED


def test_only_an_execution_can_complete_a_task(world: World) -> None:
    world.tasks.transition(world.task_id, T.EXECUTING)
    world.tasks.transition(world.task_id, T.TESTING)
    with pytest.raises(InvalidTaskTransitionError, match="only FORG's verifier"):
        world.tasks.transition(world.task_id, T.COMPLETED)


def test_a_failed_plan_cannot_be_run(world: World) -> None:
    world.tasks.transition(world.task_id, T.FAILED, error="No plan.")
    assert world.call("POST", "coding/specification", BODY).status_code == 409


def test_a_task_is_deletable_only_when_nothing_works_on_it(world: World) -> None:
    delete = lambda: world.tasks.repository.delete([world.task_id], "ada")[world.task_id]  # noqa: E731
    seen: list[TaskDeletion] = []
    world.provider.during_check = lambda workspace: seen.append(delete())
    world.go()
    assert set(seen) == {TaskDeletion.EXECUTING}
    assert world.tasks.clear_history("ada") == 1


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (PlannerRateLimitError("x", 30), "model_rate_limited"),
        (PlannerQuotaError("x"), "model_quota_exhausted"),
    ],
)
def test_the_limits_of_the_model_are_named(world: World, error: Exception, code: str) -> None:
    world.model.answers = [error]
    assert outcome(world.go()) == ("failed", code)
    task = world.tasks.get(world.task_id)
    assert task.status is T.FAILED and "Gemini" in task.error
    assert world.sandbox_states() == []  # Nothing was created for it.
