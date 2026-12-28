from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor

import pytest

from forg_api.agent.models import TaskCreate
from forg_api.agent.task_manager import TaskManager
from forg_api.execution.models import (
    ExecutionCreate,
    ExecutionEventType,
    ExecutionState,
)
from forg_api.execution.state import InvalidExecutionTransitionError
from forg_api.storage.database import Database, connection_scope
from forg_api.storage.execution_repository import (
    ActiveExecutionExistsError,
    ExecutionLeaseLostError,
    ExecutionRepository,
    UnsafeExecutionEventError,
)
from forg_api.storage.task_repository import TaskRepository


@pytest.fixture
def runtime(tmp_path):
    database = Database(str(tmp_path / "execution.sqlite"))
    database.initialize()
    tasks = TaskManager(TaskRepository(database))
    execution = ExecutionRepository(database)
    task = tasks.submit(TaskCreate(description="Implement a feature"))
    return database, task, execution


def create_run(task, repository, key="request-1", plan="sha256:plan", ref="repo:main"):
    return repository.create(
        ExecutionCreate(
            task_id=task.id,
            plan_digest=plan,
            repository_ref=ref,
            idempotency_key=key,
        )
    )


def claim(repository):
    run = repository.claim(lease_seconds=60)
    assert run and run.lease_token
    return run


def transition(repository, run, state, event_type=ExecutionEventType.AGENT_ACTIVITY):
    return repository.transition(
        run.id,
        state,
        lease_token=run.lease_token,
        event_type=event_type,
        safe_message=f"Execution moved to {state.value}.",
    )


def test_execution_creation_and_idempotency(runtime):
    _, task, repository = runtime
    run = create_run(task, repository)
    assert run.state is ExecutionState.ACCEPTED
    assert run.task_id == task.id
    assert create_run(task, repository).id == run.id
    assert [event.sequence for event in repository.list_events(run.id)] == [1]
    assert create_run(task, repository, plan="sha256:plan", ref="repo:main").id == run.id


@pytest.mark.parametrize(
    "plan,ref",
    [("sha256:different", "repo:main"), ("sha256:plan", "repo:other")],
)
def test_idempotency_conflicting_inputs_are_rejected(runtime, plan, ref):
    _, task, repository = runtime
    create_run(task, repository)
    with pytest.raises(ValueError, match="different execution inputs"):
        create_run(task, repository, plan=plan, ref=ref)


def test_duplicate_active_execution_is_rejected(runtime):
    _, task, repository = runtime
    create_run(task, repository, "first")
    with pytest.raises(ActiveExecutionExistsError):
        create_run(task, repository, "second")


def test_transitions_and_invalid_transitions(runtime):
    _, task, repository = runtime
    run = create_run(task, repository)
    run = claim(repository)
    run = transition(repository, run, ExecutionState.PROVISIONING)
    assert run.started_at is not None
    run = transition(repository, run, ExecutionState.PREPARING)
    assert run.state is ExecutionState.PREPARING
    with pytest.raises(InvalidExecutionTransitionError):
        transition(repository, run, ExecutionState.SUCCEEDED)


def test_event_ordering_is_durable(runtime):
    _, task, repository = runtime
    run = create_run(task, repository)
    owner = claim(repository)
    repository.append_event(
        run.id, ExecutionEventType.SANDBOX_PROVISIONING, "Preparing sandbox.",
        lease_token=owner.lease_token,
    )
    repository.append_event(
        run.id, ExecutionEventType.AGENT_ACTIVITY, "Agent ready.",
        lease_token=owner.lease_token,
    )
    events = repository.list_events(run.id)
    assert [event.sequence for event in events] == [1, 2, 3]
    assert events[-1].event_type is ExecutionEventType.AGENT_ACTIVITY


def test_claim_lease_expiry_and_fencing(runtime):
    database, task, repository = runtime
    run = create_run(task, repository)
    first = repository.claim(lease_seconds=60)
    assert first and first.id == run.id and first.lease_token
    with pytest.raises(ExecutionLeaseLostError):
        repository.transition(
            run.id,
            ExecutionState.PROVISIONING,
            lease_token="wrong",
            event_type=ExecutionEventType.AGENT_ACTIVITY,
            safe_message="stale",
        )

    expired = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    with connection_scope(database) as connection:
        connection.execute(
            "UPDATE task_execution_runs SET lease_expires_at = ? WHERE id = ?",
            (expired, run.id),
        )
    second = repository.claim(lease_seconds=60)
    assert second and second.lease_token != first.lease_token
    with pytest.raises(ExecutionLeaseLostError):
        repository.append_event(
            run.id,
            ExecutionEventType.AGENT_ACTIVITY,
            "stale worker event",
            lease_token=first.lease_token,
        )
    assert repository.transition(
        run.id,
        ExecutionState.PROVISIONING,
        lease_token=second.lease_token,
        event_type=ExecutionEventType.AGENT_ACTIVITY,
        safe_message="Provisioning.",
    ).state is ExecutionState.PROVISIONING


def test_lease_renewal_and_interruption_recovery(runtime):
    _, task, repository = runtime
    run = create_run(task, repository)
    worker = repository.claim(lease_seconds=60)
    assert worker and worker.lease_token
    assert repository.renew_lease(run.id, worker.lease_token)
    assert repository.claim() is None

    # Simulate a worker interruption by expiring its lease. Claiming resumes the
    # durable run and increments the attempt counter rather than creating a new run.
    expired = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    with connection_scope(repository.database) as connection:
        connection.execute(
            "UPDATE task_execution_runs SET lease_expires_at = ? WHERE id = ?",
            (expired, run.id),
        )
    recovered = repository.claim()
    assert recovered and recovered.id == run.id
    assert recovered.attempt_count == worker.attempt_count + 1


def test_cancellation_request_is_persisted(runtime):
    _, task, repository = runtime
    run = create_run(task, repository)
    cancelled = repository.request_cancellation(run.id)
    assert cancelled.cancellation_requested_at is not None
    assert cancelled.state is ExecutionState.CANCELLING
    assert repository.list_events(run.id)[-1].event_type is ExecutionEventType.CANCELLATION
    timestamp = cancelled.cancellation_requested_at
    repeated = repository.request_cancellation(run.id)
    assert repeated.cancellation_requested_at == timestamp
    assert len(repository.list_events(run.id)) == 2


def test_existing_task_cancel_records_active_execution_request(runtime):
    database, task, repository = runtime
    run = create_run(task, repository)
    manager = TaskManager(TaskRepository(database), execution_repository=repository)
    cancelled_task = manager.cancel(task.id)
    assert cancelled_task.status.value == "cancelled"
    assert repository.get(run.id).state is ExecutionState.CANCELLING
    assert repository.get(run.id).cancellation_requested_at is not None


def test_cancellation_first_wins_over_completion(runtime):
    database, task, repository = runtime
    run = create_run(task, repository)
    owner = claim(repository)
    manager = TaskManager(TaskRepository(database), execution_repository=repository)
    assert manager.cancel(task.id).status.value == "cancelled"
    with pytest.raises(InvalidExecutionTransitionError):
        repository.transition(
            run.id,
            ExecutionState.SUCCEEDED,
            lease_token=owner.lease_token,
            event_type=ExecutionEventType.COMPLETION,
            safe_message="Execution succeeded.",
        )
    cancelled = repository.transition(
        run.id,
        ExecutionState.CANCELLED,
        lease_token=owner.lease_token,
        event_type=ExecutionEventType.COMPLETION,
        safe_message="Execution cancelled.",
    )
    assert cancelled.state is ExecutionState.CANCELLED


def test_completion_first_wins_over_cancellation(runtime):
    database, task, repository = runtime
    run = create_run(task, repository)
    owner = claim(repository)
    for state in (
        ExecutionState.PROVISIONING,
        ExecutionState.PREPARING,
        ExecutionState.RUNNING,
        ExecutionState.VERIFYING,
        ExecutionState.SUCCEEDED,
    ):
        run = repository.transition(
            run.id,
            state,
            lease_token=owner.lease_token,
            event_type=(
                ExecutionEventType.COMPLETION
                if state is ExecutionState.SUCCEEDED
                else ExecutionEventType.AGENT_ACTIVITY
            ),
            safe_message=f"Execution moved to {state.value}.",
        )
    manager = TaskManager(TaskRepository(database), execution_repository=repository)
    task_after_cancel = manager.cancel(task.id)
    assert task_after_cancel.status.value == "queued"
    assert repository.get(run.id).state is ExecutionState.SUCCEEDED
    assert len(repository.list_events(run.id)) == 6


def test_state_transition_rolls_back_if_event_insert_fails(runtime, monkeypatch):
    _, task, repository = runtime
    run = create_run(task, repository)
    owner = claim(repository)

    def fail_event(*args, **kwargs):
        raise RuntimeError("simulated event persistence failure")

    monkeypatch.setattr(repository, "_insert_event", fail_event)
    with pytest.raises(RuntimeError, match="simulated"):
        repository.transition(
            run.id,
            ExecutionState.PROVISIONING,
            lease_token=owner.lease_token,
            event_type=ExecutionEventType.SANDBOX_PROVISIONING,
            safe_message="Starting sandbox.",
        )
    assert repository.get(run.id).state is ExecutionState.ACCEPTED
    assert len(repository.list_events(run.id)) == 1


def test_event_metadata_allowlist_and_secret_rejection(runtime):
    _, task, repository = runtime
    run = create_run(task, repository)
    owner = claim(repository)
    with pytest.raises(UnsafeExecutionEventError):
        repository.append_event(
            run.id,
            ExecutionEventType.COMMAND_EXECUTION,
            "Command started.",
            metadata={"stdout": "raw provider output"},
            lease_token=owner.lease_token,
        )
    with pytest.raises(UnsafeExecutionEventError):
        repository.append_event(
            run.id,
            ExecutionEventType.AGENT_ACTIVITY,
            "token=super-secret",
            metadata={},
            lease_token=owner.lease_token,
        )
    with pytest.raises(UnsafeExecutionEventError):
        repository.append_event(
            run.id,
            ExecutionEventType.AGENT_ACTIVITY,
            "Working.",
            metadata={"activity": "x" * 201},
            lease_token=owner.lease_token,
        )


def test_concurrent_claims_only_claim_one_run(runtime):
    database, task, repository = runtime
    run = create_run(task, repository)
    # Separate repository instances/connections contend on one file-backed DB.
    def try_claim():
        return ExecutionRepository(database).claim(lease_seconds=60)

    with ThreadPoolExecutor(max_workers=8) as pool:
        claims = list(pool.map(lambda _: try_claim(), range(8)))
    winners = [claimed for claimed in claims if claimed is not None]
    assert len(winners) == 1
    assert winners[0].id == run.id


def test_recovery_exhaustion_fails_run_and_unblocks_new_execution(runtime):
    database, task, _ = runtime
    repository = ExecutionRepository(database, max_recovery_attempts=1)
    run = create_run(task, repository, key="exhaust-me")
    first = claim(repository)
    expired = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    with connection_scope(database) as connection:
        connection.execute(
            "UPDATE task_execution_runs SET lease_expires_at = ? WHERE id = ?",
            (expired, run.id),
        )
    second = claim(repository)
    assert second.attempt_count == 2
    with connection_scope(database) as connection:
        connection.execute(
            "UPDATE task_execution_runs SET lease_expires_at = ? WHERE id = ?",
            (expired, run.id),
        )
    assert repository.claim() is None
    failed = repository.get(run.id)
    assert failed.state is ExecutionState.FAILED
    assert failed.safe_error_code == "worker_interrupted"
    assert failed.completed_at is not None
    assert repository.list_events(run.id)[-1].event_type is ExecutionEventType.ERROR
    replacement = create_run(task, repository, key="fresh-run")
    assert replacement.state is ExecutionState.ACCEPTED


def test_v4_upgrade_preserves_existing_database_records(tmp_path):
    database = Database(str(tmp_path / "upgrade.sqlite"))
    database.initialize()
    tasks = TaskManager(TaskRepository(database))
    task = tasks.submit(TaskCreate(description="Existing task"))
    with connection_scope(database) as connection:
        connection.execute("DROP TABLE task_execution_events")
        connection.execute("DROP TABLE task_execution_runs")
        connection.execute("DELETE FROM schema_migrations WHERE version = 4")

    Database(str(tmp_path / "upgrade.sqlite")).initialize()
    preserved = TaskRepository(database).get(task.id)
    assert preserved is not None
    assert preserved.description == "Existing task"
    with connection_scope(database) as connection:
        assert connection.execute(
            "SELECT 1 FROM schema_migrations WHERE version = 4"
        ).fetchone()
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_task_deletion_cascades_execution_records(runtime):
    database, task, repository = runtime
    run = create_run(task, repository)
    manager = TaskManager(TaskRepository(database))
    manager.cancel(task.id)
    manager.delete(task.id)
    assert repository.get(run.id) is None
    assert repository.list_events(run.id) == []
