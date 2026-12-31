import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3

import httpx
import pytest

from forg_api.agent.models import TaskCreate
from forg_api.agent.task_manager import TaskManager
from forg_api.core.config import get_settings
from forg_api.execution.models import ExecutionCreate
from forg_api.execution.sandbox import (
    SandboxAuthenticationError,
    SandboxCommand,
    SandboxCommandResult,
    SandboxConflictError,
    SandboxCreateRequest,
    SandboxExecutionError,
    SandboxInfo,
    SandboxInvalidRequestError,
    SandboxNotFoundError,
    SandboxProviderError,
    SandboxStatus,
    SandboxTimeoutError,
)
from forg_api.execution.sandbox import cleanup as cleanup_module
from forg_api.execution.sandbox.cleanup import SandboxCleanupService
from forg_api.execution.sandbox.fake_provider import FakeSandboxProvider
from forg_api.execution.sandbox.ledger import (
    InvalidSandboxTransitionError,
    SandboxCreateOutcome,
    SandboxLeaseLostError,
    SandboxLedgerConflictError,
    SandboxLedgerState as State,
    SandboxRecordNotFoundError,
    SandboxRunState,
)
from forg_api.execution.sandbox.sprites_provider import SpritesSandboxProvider
from forg_api.storage.database import CURRENT_SCHEMA_VERSION, Database, connection_scope
from forg_api.storage.execution_repository import ExecutionRepository
from forg_api.storage.sandbox_repository import SandboxLedger
from forg_api.storage.task_repository import TaskRepository

COMMAND = SandboxCommand(argv=["pytest", "-q"], timeout_seconds=60)
LOST = SandboxTimeoutError("lost", outcome_unknown=True)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def database(tmp_path: Path) -> Database:
    database = Database(str(tmp_path / "ledger.sqlite"))
    database.initialize()
    return database


@pytest.fixture
def ledger(database: Database, clock: Clock) -> SandboxLedger:
    return SandboxLedger(database, clock=clock)


class Provider(FakeSandboxProvider):
    """Finds sandboxes by name, as Sprites does, and can fail deletions."""

    def __init__(self) -> None:
        super().__init__()
        self.present: set[str] = set()
        self.delete_effect = True
        self.deletes: list[str] = []

    async def create(self, request: SandboxCreateRequest) -> SandboxInfo:
        self.present.add(request.name)
        return SandboxInfo(
            sandbox_id=request.name,
            provider="fake",
            name=request.name,
            status=SandboxStatus.STOPPED,
        )

    async def delete(self, sandbox_id: str) -> None:
        self.deletes.append(sandbox_id)
        if failures := self._failures.get("delete"):
            raise failures.popleft()
        if sandbox_id not in self.present:
            raise SandboxNotFoundError("missing", code="not_found")
        if self.delete_effect:
            self.present.discard(sandbox_id)

    async def get_status(self, sandbox_id: str) -> SandboxStatus:
        if failures := self._failures.get("get_status"):
            raise failures.popleft()
        if sandbox_id not in self.present:
            raise SandboxNotFoundError("missing", code="not_found")
        return SandboxStatus.DELETING


def reserve(ledger: SandboxLedger, key: str = "request-1", **values):
    return ledger.reserve(provider="fake", idempotency_key=key, **values)


def created(ledger: SandboxLedger, provider: Provider, key: str = "request-1"):
    record = reserve(ledger, key)
    ledger.begin_create(record.id)
    info = asyncio.run(provider.create(SandboxCreateRequest(name=record.name)))
    return ledger.record_created(record.id, info)


def ready(ledger: SandboxLedger, provider: Provider, key: str = "request-1"):
    record = created(ledger, provider, key)
    ledger.begin_policy(record.id)
    return ledger.record_policy_confirmed(record.id)


def clean(ledger: SandboxLedger, provider) -> int:
    return asyncio.run(SandboxCleanupService(ledger, provider).run_once())


def event_types(ledger: SandboxLedger, sandbox_id: str) -> list[str]:
    return [event.event_type for event in ledger.list_events(sandbox_id)]


def outcomes(ledger: SandboxLedger, sandbox_id: str) -> list[tuple[str, str | None]]:
    return [
        (attempt.outcome.value, attempt.code)
        for attempt in ledger.list_deletion_attempts(sandbox_id)
    ]


# --- Lifecycle and history ----------------------------------------------------


def test_full_lifecycle_is_recorded_and_survives_reopening(
    ledger: SandboxLedger, database: Database
) -> None:
    provider = Provider()
    record = ready(ledger, provider)
    run, is_new = ledger.begin_run(record.id, "run-1", COMMAND)
    assert is_new
    ledger.finish_run(
        run.id,
        SandboxCommandResult(
            sandbox_id=record.name,
            provider="fake",
            exit_code=0,
            stdout="é",
            timeout_seconds=60,
        ),
    )
    ledger.request_cleanup(record.id, "finished")
    clean(ledger, provider)

    reopened = SandboxLedger(Database(database.path))
    final = reopened.get(record.id)
    assert final.state is State.DELETED and final.deleted_at is not None
    assert provider.deletes == [record.name] and not provider.present
    assert reopened.list_unresolved() == []
    assert event_types(reopened, record.id) == [
        "requested",
        "create_started",
        "created",
        "policy_started",
        "policy_confirmed",
        "run_started",
        "run_succeeded",
        "cleanup_requested",
        "deletion_started",
        "deletion_accepted",
        "deleted",
    ]
    assert [e.sequence for e in reopened.list_events(record.id)] == list(range(1, 12))
    stored = reopened.list_runs(record.id)[0]
    assert stored.state is SandboxRunState.SUCCEEDED
    assert (stored.program, stored.argument_count, stored.stdout_bytes) == ("pytest", 1, 2)


def test_steps_cannot_be_skipped_and_rejected_steps_record_nothing(
    ledger: SandboxLedger,
) -> None:
    record = reserve(ledger)
    for step in (ledger.begin_policy, ledger.record_policy_confirmed):
        with pytest.raises(InvalidSandboxTransitionError):
            step(record.id)
    with pytest.raises(InvalidSandboxTransitionError):
        ledger.begin_run(record.id, "run-1", COMMAND)

    assert ledger.get(record.id) == record
    assert event_types(ledger, record.id) == ["requested"]


def test_commands_are_refused_until_the_policy_is_confirmed(
    ledger: SandboxLedger,
) -> None:
    record = created(ledger, Provider())
    with pytest.raises(InvalidSandboxTransitionError):
        ledger.begin_run(record.id, "run-1", COMMAND)
    ledger.begin_policy(record.id)
    with pytest.raises(InvalidSandboxTransitionError):
        ledger.begin_run(record.id, "run-1", COMMAND)
    ledger.record_policy_confirmed(record.id)
    assert ledger.begin_run(record.id, "run-1", COMMAND)[1]


def test_state_and_event_are_written_together(
    ledger: SandboxLedger, database: Database
) -> None:
    record = reserve(ledger)
    with connection_scope(database) as connection:
        connection.execute(
            "CREATE TRIGGER fail_event BEFORE INSERT ON sandbox_events "
            "BEGIN SELECT RAISE(ABORT, 'disk problem'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        ledger.begin_create(record.id)
    assert ledger.get(record.id) == record


def test_event_history_is_append_only(ledger: SandboxLedger, database: Database) -> None:
    record = reserve(ledger)
    for statement in (
        "UPDATE sandbox_events SET code = 'changed'",
        "DELETE FROM sandbox_events",
        "DELETE FROM sandbox_ledger",
    ):
        with pytest.raises(sqlite3.IntegrityError), connection_scope(database) as connection:
            connection.execute(statement)
    assert event_types(ledger, record.id) == ["requested"]


# --- Idempotency and concurrency ----------------------------------------------


def test_reservation_is_idempotent(ledger: SandboxLedger) -> None:
    first = reserve(ledger, "task-1", execution_id="execution-1")
    assert reserve(ledger, "task-1", execution_id="execution-1") == first
    assert len(ledger.list_events(first.id)) == 1
    with pytest.raises(SandboxLedgerConflictError):
        reserve(ledger, "task-1", execution_id="execution-2")
    with pytest.raises(SandboxLedgerConflictError):
        reserve(ledger, "another-key", execution_id="execution-1")
    assert reserve(ledger, "third-key").name != first.name


def test_only_one_caller_may_send_the_create(ledger: SandboxLedger) -> None:
    record = reserve(ledger)

    def attempt(_: int) -> bool:
        try:
            ledger.begin_create(record.id)
            return True
        except InvalidSandboxTransitionError:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(attempt, range(8))) == 1


def test_a_run_key_is_sent_once(ledger: SandboxLedger) -> None:
    record = ready(ledger, Provider())
    run, is_new = ledger.begin_run(record.id, "run-1", COMMAND)
    assert is_new
    assert ledger.begin_run(record.id, "run-1", COMMAND) == (run, False)
    with pytest.raises(SandboxLedgerConflictError):
        ledger.begin_run(record.id, "run-1", SandboxCommand(argv=["ls"]))

    ledger.record_run_error(run.id, SandboxExecutionError("x", outcome_unknown=True))
    replay, is_new = ledger.begin_run(record.id, "run-1", COMMAND)
    assert not is_new and replay.state is SandboxRunState.UNKNOWN
    with pytest.raises(InvalidSandboxTransitionError):
        ledger.record_run_error(run.id, LOST)


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({"exit_code": 0}, SandboxRunState.SUCCEEDED),
        ({"exit_code": 2}, SandboxRunState.FAILED),
        ({"timed_out": True}, SandboxRunState.TIMED_OUT),
    ],
)
def test_run_results(ledger: SandboxLedger, values: dict, expected: str) -> None:
    record = ready(ledger, Provider())
    run, _ = ledger.begin_run(record.id, "run-1", COMMAND)
    result = SandboxCommandResult(
        sandbox_id="x", provider="fake", timeout_seconds=1, **values
    )
    assert ledger.finish_run(run.id, result).state is expected


def test_refused_command_is_recorded_as_not_run(ledger: SandboxLedger) -> None:
    record = ready(ledger, Provider())
    run, _ = ledger.begin_run(record.id, "run-1", COMMAND)
    stored = ledger.record_run_error(run.id, SandboxInvalidRequestError("no"))
    assert stored.state is SandboxRunState.NOT_RUN


# --- Create failures ----------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        SandboxAuthenticationError("no"),
        SandboxConflictError("exists", code="already_exists"),
    ],
)
def test_refused_create_is_final_and_deletes_nothing(
    ledger: SandboxLedger, error: Exception
) -> None:
    provider = Provider()
    record = reserve(ledger)
    ledger.begin_create(record.id)
    # Someone else's sandbox could be the reason for a conflict.
    provider.present.add(record.name)

    failed = ledger.record_create_error(record.id, error)
    ledger.request_cleanup(record.id, "finished")
    clean(ledger, provider)

    assert failed.state is State.CREATE_FAILED
    assert failed.create_outcome is SandboxCreateOutcome.REFUSED
    assert ledger.get(record.id).state is State.CREATE_FAILED
    assert provider.deletes == [] and provider.present == {record.name}


@pytest.mark.parametrize(
    "error",
    [
        LOST,
        SandboxProviderError("x", outcome_unknown=True),
        KeyError("bug"),
        asyncio.CancelledError(),
    ],
)
def test_unknown_create_that_succeeded_is_deleted_by_name(
    ledger: SandboxLedger, error: BaseException
) -> None:
    provider = Provider()
    record = reserve(ledger)
    ledger.begin_create(record.id)
    provider.present.add(record.name)

    assert ledger.record_create_error(record.id, error).state is State.CLEANUP_PENDING
    clean(ledger, provider)

    assert provider.deletes == [record.name]
    assert ledger.get(record.id).state is State.DELETED


def test_unknown_create_that_appears_later_is_still_deleted(
    ledger: SandboxLedger, clock: Clock
) -> None:
    provider = Provider()
    record = reserve(ledger)
    ledger.begin_create(record.id)
    ledger.record_create_error(record.id, LOST)

    clean(ledger, provider)
    waiting = ledger.get(record.id)
    assert waiting.state is State.CLEANUP_PENDING
    assert waiting.last_code == "create_may_still_finish"
    assert waiting.deletion_failures == 0

    provider.present.add(record.name)
    clock.advance(61)
    clean(ledger, provider)
    assert ledger.get(record.id).state is State.DELETED
    assert not provider.present


def test_unknown_create_that_never_appears_closes_after_the_grace_period(
    ledger: SandboxLedger, clock: Clock
) -> None:
    provider = Provider()
    record = reserve(ledger)
    ledger.begin_create(record.id)
    ledger.record_create_error(record.id, LOST)
    for _ in range(15):
        clean(ledger, provider)
        assert ledger.get(record.id).state is State.CLEANUP_PENDING
        clock.advance(60)
    clean(ledger, provider)

    assert ledger.get(record.id).state is State.DELETED
    assert ledger.list_events(record.id)[-1].code == "never_appeared"


def test_late_create_success_reopens_a_closed_record(
    ledger: SandboxLedger, clock: Clock
) -> None:
    provider = Provider()
    record = reserve(ledger)
    ledger.begin_create(record.id)
    ledger.request_cleanup(record.id, "cancelled")
    clock.advance(901)
    clean(ledger, provider)
    assert ledger.get(record.id).state is State.DELETED

    info = asyncio.run(provider.create(SandboxCreateRequest(name=record.name)))
    assert ledger.record_created(record.id, info).state is State.CLEANUP_PENDING
    clean(ledger, provider)
    assert ledger.get(record.id).state is State.DELETED
    assert not provider.present


def test_created_sandbox_must_match_its_record(ledger: SandboxLedger) -> None:
    record = reserve(ledger)
    ledger.begin_create(record.id)
    info = SandboxInfo(
        sandbox_id="x", provider="fake", name="someone-else", status=SandboxStatus.RUNNING
    )
    with pytest.raises(ValueError, match="does not match"):
        ledger.record_created(record.id, info)
    assert ledger.get(record.id).state is State.CREATING


# --- Policy failure and crashes -----------------------------------------------


def test_policy_failure_blocks_commands_and_deletes_the_sandbox(
    ledger: SandboxLedger,
) -> None:
    provider = Provider()
    record = created(ledger, provider)
    ledger.begin_policy(record.id)
    failed = ledger.request_cleanup(record.id, "policy_failed")

    assert (failed.state, failed.last_code) == (State.CLEANUP_PENDING, "policy_failed")
    with pytest.raises(InvalidSandboxTransitionError):
        ledger.record_policy_confirmed(record.id)
    with pytest.raises(InvalidSandboxTransitionError):
        ledger.begin_run(record.id, "run-1", COMMAND)
    clean(ledger, provider)
    assert ledger.get(record.id).state is State.DELETED and not provider.present


@pytest.mark.parametrize("stage", ["requested", "creating", "created", "policy", "ready"])
def test_crash_at_any_stage_is_cleaned_up_after_the_lifetime(
    ledger: SandboxLedger, clock: Clock, stage: str
) -> None:
    provider = Provider()
    if stage == "requested":
        record = reserve(ledger)
    elif stage == "creating":
        record = reserve(ledger)
        ledger.begin_create(record.id)
        provider.present.add(record.name)
    elif stage == "ready":
        record = ready(ledger, provider)
        ledger.begin_run(record.id, "run-1", COMMAND)
    else:
        record = created(ledger, provider)
        if stage == "policy":
            ledger.begin_policy(record.id)

    assert clean(ledger, provider) == 0
    clock.advance(3600)
    clean(ledger, provider)

    final = ledger.get(record.id)
    assert final.state is (State.ABANDONED if stage == "requested" else State.DELETED)
    assert not provider.present
    assert provider.deletes == ([] if stage == "requested" else [record.name])
    if stage == "ready":
        assert ledger.list_runs(record.id)[0].state is SandboxRunState.UNKNOWN


def test_expired_sandbox_accepts_no_new_work(ledger: SandboxLedger, clock: Clock) -> None:
    unsent, active = reserve(ledger, "a"), ready(ledger, Provider(), "b")
    clock.advance(3600)
    with pytest.raises(InvalidSandboxTransitionError, match="lifetime"):
        ledger.begin_create(unsent.id)
    with pytest.raises(InvalidSandboxTransitionError, match="lifetime"):
        ledger.begin_run(active.id, "run-1", COMMAND)


# --- Delete failures ----------------------------------------------------------


def test_failed_deletes_are_recorded_retried_and_flagged(
    ledger: SandboxLedger, clock: Clock
) -> None:
    provider = Provider()
    record = created(ledger, provider)
    ledger.request_cleanup(record.id, "finished")
    for index in range(5):
        assert not ledger.get(record.id).needs_attention
        provider.fail_next(
            "delete", SandboxAuthenticationError("no", code="token_expired")
        )
        assert clean(ledger, provider) == 1
        assert clean(ledger, provider) == 0  # Not due again until the backoff ends.
        clock.advance(30 * 2**index)

    pending = ledger.get(record.id)
    assert pending.state is State.CLEANUP_PENDING and pending.needs_attention
    assert outcomes(ledger, record.id) == [("failed", "token_expired")] * 5

    clean(ledger, provider)
    assert ledger.get(record.id).state is State.DELETED
    assert outcomes(ledger, record.id)[-1] == ("accepted", None)


def test_backoff_is_capped_and_never_gives_up(
    ledger: SandboxLedger, clock: Clock
) -> None:
    provider = Provider()
    record = created(ledger, provider)
    ledger.request_cleanup(record.id, "finished")
    for _ in range(25):
        provider.fail_next("delete", SandboxProviderError("x"))
        assert clean(ledger, provider) == 1
        due = ledger.get(record.id).next_cleanup_at
        assert due is not None and due - clock.now <= timedelta(hours=1)
        clock.now = due


def test_delete_whose_response_was_lost_is_confirmed_by_not_found(
    ledger: SandboxLedger, clock: Clock
) -> None:
    provider = Provider()
    record = created(ledger, provider)
    ledger.request_cleanup(record.id, "finished")
    provider.fail_next("delete", LOST)
    clean(ledger, provider)
    provider.present.clear()
    clock.advance(30)
    clean(ledger, provider)

    assert outcomes(ledger, record.id) == [
        ("unknown", "sandbox_timeout_error"),
        ("not_found", "not_found"),
    ]
    assert ledger.get(record.id).state is State.DELETED


def test_unexplained_not_found_is_not_trusted(
    ledger: SandboxLedger, clock: Clock
) -> None:
    provider = Provider()
    record = created(ledger, provider)
    provider.present.clear()  # Or: the token now belongs to another organization.
    ledger.request_cleanup(record.id, "finished")
    clean(ledger, provider)
    clock.advance(30)
    clean(ledger, provider)

    pending = ledger.get(record.id)
    assert pending.state is State.CLEANUP_PENDING
    assert pending.last_code == "missing_unverified"
    assert ledger.resolve_manually(record.id).state is State.DELETED
    assert ledger.list_events(record.id)[-1].code == "resolved_manually"


def test_accepted_delete_is_not_final_until_the_sandbox_is_gone(
    ledger: SandboxLedger, clock: Clock
) -> None:
    provider = Provider()
    provider.delete_effect = False
    record = created(ledger, provider)
    ledger.request_cleanup(record.id, "finished")
    clean(ledger, provider)
    assert ledger.get(record.id).state is State.DELETING

    clock.advance(5)
    provider.fail_next("get_status", LOST)
    clean(ledger, provider)
    assert ledger.get(record.id).state is State.DELETING

    clock.advance(600)
    clean(ledger, provider)  # Still visible after ten minutes: delete again.
    assert provider.deletes == [record.name] * 2
    assert "deletion_stalled" in event_types(ledger, record.id)

    provider.present.clear()
    clock.advance(5)
    clean(ledger, provider)
    assert ledger.get(record.id).state is State.DELETED


def test_interrupted_cleanup_is_resumed_and_the_attempt_kept(
    ledger: SandboxLedger, clock: Clock
) -> None:
    provider = Provider()
    record = created(ledger, provider)
    ledger.request_cleanup(record.id, "finished")
    provider._failures["delete"] = deque([asyncio.CancelledError()])
    with pytest.raises(asyncio.CancelledError):
        clean(ledger, provider)

    assert outcomes(ledger, record.id) == [("started", None)]
    assert clean(ledger, provider) == 0  # The lease still protects it.
    clock.advance(120)
    clean(ledger, provider)
    assert outcomes(ledger, record.id) == [("unknown", "interrupted"), ("accepted", None)]
    assert ledger.get(record.id).state is State.DELETED


def test_a_worker_that_lost_its_lease_cannot_change_the_record(
    ledger: SandboxLedger, clock: Clock
) -> None:
    record = created(ledger, Provider())
    ledger.request_cleanup(record.id, "finished")
    first = ledger.claim_cleanup("fake")
    assert first is not None and ledger.claim_cleanup("fake") is None
    ledger.begin_deletion(record.id, first.lease_token)
    clock.advance(120)
    second = ledger.claim_cleanup("fake")
    assert second is not None
    with pytest.raises(SandboxLeaseLostError):
        ledger.finish_deletion(record.id, first.lease_token, None)
    assert ledger.get(record.id).state is State.CLEANUP_PENDING


def test_one_failure_does_not_stop_other_deletions(ledger: SandboxLedger) -> None:
    provider = Provider()
    records = [created(ledger, provider, f"request-{n}") for n in range(3)]
    for record in records:
        ledger.request_cleanup(record.id, "finished")
    provider.fail_next("delete", RuntimeError("bug"))
    clean(ledger, provider)
    states = sorted(ledger.get(record.id).state.value for record in records)
    assert states == ["cleanup_pending", "deleted", "deleted"]


def test_cleanup_ignores_sandboxes_of_another_provider(ledger: SandboxLedger) -> None:
    record = ledger.reserve(provider="sprites", idempotency_key="request-1")
    ledger.begin_create(record.id)
    ledger.request_cleanup(record.id, "finished")
    provider = Provider()
    assert clean(ledger, provider) == 0 and provider.deletes == []


def test_sprites_adapter_deletes_a_sprite_whose_create_response_was_lost(
    ledger: SandboxLedger,
) -> None:
    present: set[str] = set()
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.method)
        if request.method == "POST":
            present.add(record.name)
            raise httpx.ReadTimeout("lost")
        name = request.url.path.rsplit("/", 1)[-1]
        if name not in present:
            return httpx.Response(404, json={"error": "x", "code": "not_found"})
        assert request.method == "DELETE"
        present.discard(name)
        return httpx.Response(204)

    provider = SpritesSandboxProvider(
        api_token="fm2_TestOnly",
        api_base_url="https://api.sprites.dev/v1",
        api_version="2026-12-01",
        region="iad",
        request_timeout_seconds=5,
        command_timeout_seconds=5,
        transport=httpx.MockTransport(handler),
    )
    record = ledger.reserve(provider="sprites", idempotency_key="request-1")
    ledger.begin_create(record.id)
    with pytest.raises(SandboxTimeoutError) as captured:
        asyncio.run(provider.create(SandboxCreateRequest(name=record.name)))
    ledger.record_create_error(record.id, captured.value)
    clean(ledger, provider)

    assert requests == ["POST", "DELETE", "GET"]
    assert ledger.get(record.id).state is State.DELETED


# --- Privacy, retention, and migration ----------------------------------------


def test_no_secret_reaches_the_database(ledger: SandboxLedger, database: Database) -> None:
    provider = Provider()
    record = ready(ledger, provider)
    command = SandboxCommand(
        argv=["/opt/bin/deploy", "--token=argv-secret"],
        environment={"API_KEY": "env-secret"},
        working_directory="/srv/path-secret",
    )
    run, _ = ledger.begin_run(record.id, "run-1", command)
    ledger.finish_run(
        run.id,
        SandboxCommandResult(
            sandbox_id="x",
            provider="fake",
            exit_code=1,
            stdout="output-secret",
            stderr="output-secret",
            timeout_seconds=1,
        ),
    )
    program = SandboxCommand(argv=["sk-program-secret"])
    second, _ = ledger.begin_run(record.id, "run-2", program)
    ledger.record_run_error(
        second.id,
        SandboxExecutionError(
            "message-secret", code="Bearer code-secret", partial_stdout="output-secret"
        ),
    )
    ledger.request_cleanup(record.id, "finished")
    provider.fail_next("delete", SandboxProviderError("message-secret"))
    clean(ledger, provider)

    assert run.program == "deploy" and run.environment_names == ("API_KEY",)
    assert second.program == "(withheld)"
    with connection_scope(database) as connection:
        assert "secret" not in "\n".join(connection.iterdump())


@pytest.mark.parametrize("value", ["", "has space", "fm2_abc", "sk-abc", "x" * 129, "a\n"])
def test_unsafe_identifiers_are_refused(ledger: SandboxLedger, value: str) -> None:
    with pytest.raises(ValueError):
        reserve(ledger, value)
    with pytest.raises(ValueError):
        reserve(ledger, "ok", execution_id=value)
    with pytest.raises(ValueError):
        ledger.request_cleanup("any", value)


def test_deleting_a_task_keeps_the_sandbox_record(
    ledger: SandboxLedger, database: Database
) -> None:
    tasks = TaskManager(TaskRepository(database))
    task = tasks.submit(TaskCreate(description="Implement a feature"))
    runs = ExecutionRepository(database)
    run = runs.create(ExecutionCreate(task_id=task.id, plan_digest="sha256:plan"))
    record = reserve(ledger, execution_id=run.id)
    ledger.begin_create(record.id)
    tasks.cancel(task.id)
    tasks.delete(task.id)

    assert runs.get(run.id) is None
    assert [r.id for r in ledger.list_unresolved()] == [record.id]


def test_version_7_database_is_upgraded_without_losing_data(tmp_path: Path) -> None:
    database = Database(str(tmp_path / "upgrade.sqlite"))
    database.initialize()
    task = TaskManager(TaskRepository(database)).submit(TaskCreate(description="Keep"))
    with connection_scope(database) as connection:
        for table in ("events", "runs", "deletion_attempts", "ledger"):
            connection.execute(f"DROP TABLE sandbox_{table}")
        connection.execute("DELETE FROM schema_migrations WHERE version >= 8")

    database.initialize()
    record = reserve(SandboxLedger(database))
    database.initialize()

    assert TaskRepository(database).get(task.id) is not None
    assert SandboxLedger(database).get(record.id).state is State.REQUESTED
    with connection_scope(database) as connection:
        version = connection.execute("SELECT MAX(version) FROM schema_migrations")
        assert version.fetchone()[0] == CURRENT_SCHEMA_VERSION


# --- Operator command ---------------------------------------------------------


@pytest.fixture
def command_line(database: Database, monkeypatch: pytest.MonkeyPatch):
    settings = get_settings().model_copy(
        update={"database_path": database.path, "sandbox_enabled": False}
    )
    monkeypatch.setattr(cleanup_module, "get_settings", lambda: settings)
    return settings


def test_command_refuses_to_delete_while_sandboxes_are_disabled(
    command_line, database: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = SandboxLedger(database)
    record = created(ledger, Provider())
    ledger.request_cleanup(record.id, "finished")

    assert cleanup_module.main(["run"]) == 2
    assert "disabled" in capsys.readouterr().out
    assert ledger.list_deletion_attempts(record.id) == []
    assert cleanup_module.main(["list"]) == 0
    assert record.name in capsys.readouterr().out
    assert cleanup_module.main(["resolve", "missing"]) == 2
    assert cleanup_module.main(["resolve", record.id]) == 0
    assert "0 unresolved" in capsys.readouterr().out


def test_command_deletes_and_reports_what_remains(
    command_line, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger, provider = SandboxLedger(database), Provider()
    record = created(ledger, provider)
    ledger.request_cleanup(record.id, "finished")
    monkeypatch.setattr(cleanup_module, "create_sandbox_provider", lambda _: provider)

    provider.fail_next("delete", SandboxAuthenticationError("no"))
    assert cleanup_module.main(["run"]) == 1
    with connection_scope(database) as connection:
        connection.execute("UPDATE sandbox_ledger SET next_cleanup_at = created_at")
    assert cleanup_module.main(["run"]) == 0
    assert ledger.get(record.id).state is State.DELETED


def test_unknown_records_are_reported(ledger: SandboxLedger) -> None:
    with pytest.raises(SandboxRecordNotFoundError):
        ledger.get("missing")
