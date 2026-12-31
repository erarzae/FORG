"""Provisioning against the real ledger with the fake or a mocked Sprites API."""

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import socket
from threading import Barrier

import httpx
import pytest

from forg_api.execution.sandbox import (
    DENY_ALL_NETWORK_POLICY,
    SandboxAuthenticationError,
    SandboxCommand,
    SandboxConflictError,
    SandboxCreateRequest,
    SandboxDomainRule,
    SandboxError,
    SandboxNetworkPolicy,
    SandboxPermissionError,
    SandboxPresetRule,
    SandboxProviderError,
    SandboxStatus,
    SandboxTimeoutError,
)
from forg_api.execution.sandbox.cleanup import SandboxCleanupService
from forg_api.execution.sandbox.fake_provider import FakeSandboxProvider
from forg_api.execution.sandbox.ledger import (
    InvalidSandboxTransitionError,
    SandboxCreateOutcome,
    SandboxLedgerConflictError,
    SandboxLedgerState as State,
    SandboxRecord,
)
from forg_api.execution.sandbox.provisioning import (
    SandboxProvisioningService,
    verify_network_policy,
)
from forg_api.execution.sandbox.sprites_provider import SpritesSandboxProvider
from forg_api.storage.database import CURRENT_SCHEMA_VERSION, Database, connection_scope
from forg_api.storage.sandbox_repository import SandboxLedger

COMMAND = SandboxCommand(argv=["true"])
DENY = SandboxDomainRule(domain="*", action="deny")
LOST = SandboxTimeoutError("lost", outcome_unknown=True)
TOKEN = "fm2_TestOnlyToken"
FULL_SEQUENCE = ["create", "set_network_policy", "get_network_policy"]


@pytest.fixture(autouse=True)
def refuse_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("Sandbox tests must not use the network.")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


@pytest.fixture
def database(tmp_path: Path) -> Database:
    database = Database(str(tmp_path / "ledger.sqlite"))
    database.initialize()
    return database


@pytest.fixture
def ledger(database: Database) -> SandboxLedger:
    return SandboxLedger(database)


@pytest.fixture
def provider() -> FakeSandboxProvider:
    return FakeSandboxProvider()


@pytest.fixture
def service(
    ledger: SandboxLedger, provider: FakeSandboxProvider
) -> SandboxProvisioningService:
    return SandboxProvisioningService(ledger, provider)


def provision(service: SandboxProvisioningService, key: str = "k") -> SandboxRecord:
    return asyncio.run(service.provision(idempotency_key=key))


def sent(provider: FakeSandboxProvider) -> list[str]:
    return [operation.operation for operation in provider.operations]


def events(ledger: SandboxLedger, record: SandboxRecord) -> list[str]:
    return [event.event_type for event in ledger.list_events(record.id)]


def assert_blocked(ledger: SandboxLedger, record: SandboxRecord) -> None:
    with pytest.raises(InvalidSandboxTransitionError):
        ledger.begin_run(record.id, "run-1", COMMAND)
    assert ledger.list_runs(record.id) == []


# --- Success ------------------------------------------------------------------


def test_verified_sandbox_becomes_ready(
    ledger: SandboxLedger,
    provider: FakeSandboxProvider,
    service: SandboxProvisioningService,
) -> None:
    record = provision(service)

    assert record.state is State.READY
    assert record.provider_ref == "fake-sandbox-1"
    assert record.create_outcome is SandboxCreateOutcome.CONFIRMED
    assert sent(provider) == FULL_SEQUENCE
    assert [o.sandbox for o in provider.operations[1:]] == ["fake-sandbox-1"] * 2
    assert events(ledger, record) == [
        "requested",
        "create_started",
        "created",
        "policy_started",
        "policy_confirmed",
    ]
    assert (
        asyncio.run(provider.get_network_policy("fake-sandbox-1"))
        == DENY_ALL_NETWORK_POLICY
    )
    assert asyncio.run(provider.get_status("fake-sandbox-1")) is SandboxStatus.STOPPED
    assert ledger.begin_run(record.id, "run-1", COMMAND)[1]


def test_each_step_is_persisted_before_its_request(
    ledger: SandboxLedger,
    provider: FakeSandboxProvider,
    service: SandboxProvisioningService,
) -> None:
    async def scenario() -> None:
        holds = [provider.hold_next(operation) for operation in FULL_SEQUENCE]
        task = asyncio.create_task(service.provision(idempotency_key="k"))
        seen = []
        for hold in holds:
            await hold.reached.wait()
            [current] = ledger.list_unresolved()
            seen.append((current.state, current.provider_ref))
            assert_blocked(ledger, current)
            hold.release.set()
        assert seen == [
            (State.CREATING, None),
            (State.APPLYING_POLICY, "fake-sandbox-1"),
            (State.APPLYING_POLICY, "fake-sandbox-1"),
        ]
        assert (await task).state is State.READY

    asyncio.run(scenario())


# --- Verification -------------------------------------------------------------


@pytest.mark.parametrize(
    "rules",
    [
        (),
        (SandboxDomainRule(domain="*", action="allow"),),
        (SandboxDomainRule(domain="*.example.com", action="deny"),),
        (DENY, SandboxDomainRule(domain="a.example", action="allow")),
        (SandboxPresetRule(include="defaults"), DENY),
        (SandboxDomainRule(domain="*", action="deny", methods=("GET",)),),
        (SandboxDomainRule(domain="*", action="deny", paths=()),),
        (DENY, DENY),
    ],
)
def test_policy_mismatch_prevents_readiness_and_queues_cleanup(
    ledger: SandboxLedger,
    provider: FakeSandboxProvider,
    service: SandboxProvisioningService,
    rules: tuple,
) -> None:
    provider.report_policy(SandboxNetworkPolicy(rules=rules))
    record = provision(service)

    assert (record.state, record.last_code) == (State.CLEANUP_PENDING, "policy_mismatch")
    assert "policy_confirmed" not in events(ledger, record)
    assert_blocked(ledger, record)


def test_verification_is_an_explicit_result(provider: FakeSandboxProvider) -> None:
    async def scenario() -> list[tuple[bool, str | None]]:
        info = await provider.create(SandboxCreateRequest(name="one"))
        results = [await verify_network_policy(provider, info.sandbox_id)]
        await provider.set_network_policy(info.sandbox_id, DENY_ALL_NETWORK_POLICY)
        results.append(await verify_network_policy(provider, info.sandbox_id))
        provider.fail_next("get_network_policy", SandboxProviderError("down"))
        results.append(await verify_network_policy(provider, info.sandbox_id))
        return [(result.verified, result.code) for result in results]

    assert asyncio.run(scenario()) == [
        (False, "policy_mismatch"),
        (True, None),
        (False, "policy_read_failed"),
    ]


# --- Failures -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("operation", "code"),
    [
        ("set_network_policy", "policy_apply_failed"),
        ("get_network_policy", "policy_read_failed"),
    ],
)
@pytest.mark.parametrize("error", [SandboxPermissionError("no"), LOST])
def test_policy_failure_persists_cleanup_before_anything_is_deleted(
    ledger: SandboxLedger,
    provider: FakeSandboxProvider,
    service: SandboxProvisioningService,
    operation: str,
    code: str,
    error: SandboxError,
) -> None:
    provider.fail_next(operation, error)
    record = provision(service)

    assert (record.state, record.last_code) == (State.CLEANUP_PENDING, code)
    assert record.next_cleanup_at is not None
    assert "delete" not in sent(provider)
    assert sent(provider).count(operation) == 1
    assert_blocked(ledger, record)

    asyncio.run(SandboxCleanupService(ledger, provider).run_once())
    assert ledger.get(record.id).state is State.DELETED
    assert [o.sandbox for o in provider.operations if o.operation == "delete"] == [
        "fake-sandbox-1"
    ]


def test_policy_that_was_applied_but_not_acknowledged_is_not_trusted(
    provider: FakeSandboxProvider, service: SandboxProvisioningService
) -> None:
    provider.lose_response("set_network_policy", LOST)
    assert provision(service).state is State.CLEANUP_PENDING
    assert "get_network_policy" not in sent(provider)


@pytest.mark.parametrize(
    "error",
    [
        SandboxAuthenticationError("no", code="token_expired"),
        SandboxConflictError("exists", code="already_exists"),
    ],
)
def test_refused_create_is_recorded_and_never_deleted(
    ledger: SandboxLedger,
    provider: FakeSandboxProvider,
    service: SandboxProvisioningService,
    error: SandboxError,
) -> None:
    provider.fail_next("create", error)
    record = provision(service)

    assert (record.state, record.last_code) == (State.CREATE_FAILED, error.code)
    assert_blocked(ledger, record)
    assert provision(service) == record
    asyncio.run(SandboxCleanupService(ledger, provider).run_once())
    assert sent(provider) == ["create"]


@pytest.mark.parametrize("exists", [True, False])
def test_unknown_create_is_cleaned_up_and_never_repeated(
    ledger: SandboxLedger,
    provider: FakeSandboxProvider,
    service: SandboxProvisioningService,
    exists: bool,
) -> None:
    (provider.lose_response if exists else provider.fail_next)("create", LOST)
    record = provision(service)

    assert record.state is State.CLEANUP_PENDING
    assert record.create_outcome is SandboxCreateOutcome.UNKNOWN
    assert record.provider_ref is None
    assert_blocked(ledger, record)
    assert provision(service) == record
    assert sent(provider) == ["create"]


def test_sandbox_that_is_not_stopped_gets_no_policy_and_is_cleaned_up(
    ledger: SandboxLedger,
) -> None:
    class Started(FakeSandboxProvider):
        async def create(self, request):
            info = await super().create(request)
            return info.model_copy(update={"status": SandboxStatus.RUNNING})

    provider = Started()
    record = provision(SandboxProvisioningService(ledger, provider))
    assert (record.state, record.last_code) == (State.CLEANUP_PENDING, "not_stopped")
    assert record.provider_ref == "fake-sandbox-1"
    assert sent(provider) == ["create"]


@pytest.mark.parametrize("operation", FULL_SEQUENCE)
def test_cancellation_is_recorded_and_raised(
    ledger: SandboxLedger,
    provider: FakeSandboxProvider,
    service: SandboxProvisioningService,
    operation: str,
) -> None:
    async def scenario() -> None:
        hold = provider.hold_next(operation)
        task = asyncio.create_task(service.provision(idempotency_key="k"))
        await hold.reached.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    [record] = ledger.list_unresolved()
    assert record.state is State.CLEANUP_PENDING
    assert_blocked(ledger, record)


def test_unexpected_error_is_recorded_and_raised(
    ledger: SandboxLedger,
    service: SandboxProvisioningService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def bug(*args: object) -> None:
        raise KeyError("bug")

    monkeypatch.setattr(service.provider, "set_network_policy", bug)
    with pytest.raises(KeyError):
        provision(service)
    [record] = ledger.list_unresolved()
    assert (record.state, record.last_code) == (
        State.CLEANUP_PENDING,
        "provisioning_interrupted",
    )


def test_expired_reservation_is_not_used(database: Database) -> None:
    now = datetime(2026, 12, 28, tzinfo=timezone.utc)
    provider = FakeSandboxProvider()
    SandboxLedger(database, clock=lambda: now).reserve(
        provider="fake", idempotency_key="k"
    )
    later = SandboxLedger(database, clock=lambda: now + timedelta(hours=1))
    with pytest.raises(InvalidSandboxTransitionError, match="lifetime"):
        provision(SandboxProvisioningService(later, provider))
    assert provider.operations == ()


# --- Duplicates and concurrency -----------------------------------------------


def test_repeated_request_sends_nothing(
    provider: FakeSandboxProvider, service: SandboxProvisioningService
) -> None:
    record = provision(service)
    assert provision(service) == record
    assert sent(provider) == FULL_SEQUENCE


def test_an_execution_cannot_get_a_second_sandbox(
    provider: FakeSandboxProvider, service: SandboxProvisioningService
) -> None:
    async def scenario() -> None:
        await service.provision(idempotency_key="a", execution_id="execution-1")
        with pytest.raises(SandboxLedgerConflictError):
            await service.provision(idempotency_key="b", execution_id="execution-1")

    asyncio.run(scenario())
    assert sent(provider) == FULL_SEQUENCE


@pytest.mark.parametrize(
    ("operation", "state"),
    [
        ("create", State.CREATING),
        ("set_network_policy", State.APPLYING_POLICY),
        ("get_network_policy", State.APPLYING_POLICY),
    ],
)
def test_overlapping_request_cannot_skip_or_repeat_a_step(
    ledger: SandboxLedger,
    provider: FakeSandboxProvider,
    service: SandboxProvisioningService,
    operation: str,
    state: State,
) -> None:
    async def scenario() -> None:
        hold = provider.hold_next(operation)
        first = asyncio.create_task(service.provision(idempotency_key="k"))
        await hold.reached.wait()
        overlapping = await service.provision(idempotency_key="k")
        assert overlapping.state is state
        assert_blocked(ledger, overlapping)
        hold.release.set()
        assert (await first).state is State.READY

    asyncio.run(scenario())
    assert sent(provider) == FULL_SEQUENCE


def test_parallel_workers_create_one_sandbox(database: Database) -> None:
    workers = 8
    barrier = Barrier(workers)
    provider = FakeSandboxProvider()

    class Ledger(SandboxLedger):
        def begin_create(self, sandbox_id: str) -> SandboxRecord:
            barrier.wait(timeout=30)  # Every worker saw an unsent reservation.
            return super().begin_create(sandbox_id)

    def work(_: int) -> SandboxRecord:
        return provision(SandboxProvisioningService(Ledger(database), provider))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        records = list(pool.map(work, range(workers)))

    assert len({record.id for record in records}) == 1
    assert State.READY in {record.state for record in records}
    assert sent(provider) == FULL_SEQUENCE


@pytest.mark.parametrize("operation", FULL_SEQUENCE)
def test_late_response_cannot_undo_cleanup(
    ledger: SandboxLedger,
    provider: FakeSandboxProvider,
    service: SandboxProvisioningService,
    operation: str,
) -> None:
    async def scenario() -> SandboxRecord:
        hold = provider.hold_next(operation)
        task = asyncio.create_task(service.provision(idempotency_key="k"))
        await hold.reached.wait()
        [current] = ledger.list_unresolved()
        ledger.request_cleanup(current.id, "cancelled")
        hold.release.set()
        return await task

    record = asyncio.run(scenario())
    assert record.state is State.CLEANUP_PENDING
    assert record.provider_ref == "fake-sandbox-1"
    assert "policy_confirmed" not in events(ledger, record)
    if operation == "create":
        assert sent(provider) == ["create"]
    assert_blocked(ledger, record)


def test_response_after_deletion_leaves_the_record_deleted(
    ledger: SandboxLedger,
    provider: FakeSandboxProvider,
    service: SandboxProvisioningService,
) -> None:
    async def scenario() -> SandboxRecord:
        hold = provider.hold_next("set_network_policy")
        task = asyncio.create_task(service.provision(idempotency_key="k"))
        await hold.reached.wait()
        [current] = ledger.list_unresolved()
        ledger.request_cleanup(current.id, "cancelled")
        await SandboxCleanupService(ledger, provider).run_once()
        hold.release.set()  # The provider now answers "not found".
        return await task

    assert asyncio.run(scenario()).state is State.DELETED


# --- Sprites adapter, privacy, and database -----------------------------------


def sprites(handler: Callable[[httpx.Request], httpx.Response]):
    return SpritesSandboxProvider(
        api_token=TOKEN,
        api_base_url="https://api.sprites.dev/v1",
        api_version="2026-12-01",
        region="iad",
        request_timeout_seconds=5,
        command_timeout_seconds=5,
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.parametrize("effective", ["same", "unrestricted"])
def test_sprites_exchange_is_exact_and_an_accepted_update_is_not_proof(
    ledger: SandboxLedger, effective: str
) -> None:
    deny_all = {"rules": [{"domain": "*", "action": "deny"}]}
    requests: list[tuple[str, str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        requests.append((request.method, request.url.path, body))
        if request.url.path == "/v1/sprites":
            return httpx.Response(201, json={"name": body["name"], "status": "cold"})
        if request.method == "POST":
            return httpx.Response(200, json=deny_all)
        return httpx.Response(
            200, json=deny_all if effective == "same" else {"rules": []}
        )

    record = provision(SandboxProvisioningService(ledger, sprites(handler)))

    path = f"/v1/sprites/{record.name}/policy/network"
    assert requests == [
        ("POST", "/v1/sprites", {"name": record.name, "start": False}),
        ("POST", path, deny_all),
        ("GET", path, None),
    ]
    assert record.provider_ref == record.name
    assert record.state is (
        State.READY if effective == "same" else State.CLEANUP_PENDING
    )


@pytest.mark.parametrize("failing", ["create", "set", "get"])
def test_sensitive_values_never_reach_logs_or_the_database(
    ledger: SandboxLedger,
    database: Database,
    caplog: pytest.LogCaptureFixture,
    failing: str,
) -> None:
    leak = {"error": {"code": "fm2_leaked", "message": f"private-detail {TOKEN}"}}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/sprites":
            step, name = "create", json.loads(request.content)["name"]
            good = httpx.Response(201, json={"name": name, "status": "cold"})
        else:
            step = "set" if request.method == "POST" else "get"
            good = httpx.Response(200, json={"rules": []})
        return httpx.Response(403, json=leak) if step == failing else good

    with caplog.at_level(logging.DEBUG):
        record = provision(SandboxProvisioningService(ledger, sprites(handler)))

    assert record.state is not State.READY
    with connection_scope(database) as connection:
        stored = "\n".join(connection.iterdump())
    for text in (stored, caplog.text, repr(record)):
        assert not any(value in text for value in (TOKEN, "fm2_", "private-detail"))


def test_provisioning_keeps_the_database_valid(
    ledger: SandboxLedger,
    database: Database,
    provider: FakeSandboxProvider,
    service: SandboxProvisioningService,
) -> None:
    ready = provision(service, "a")
    provider.fail_next("get_network_policy", LOST)
    provision(service, "b")
    before = events(ledger, ready)
    database.initialize()

    assert ledger.get(ready.id) == ready and events(ledger, ready) == before
    with connection_scope(database) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        versions = connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall()
    assert max(row[0] for row in versions) == CURRENT_SCHEMA_VERSION


# --- A Sprite that is unavailable right after its policy was set -----------------------


@pytest.mark.parametrize(
    ("failures", "code", "state", "reads"),
    [
        (1, "sprite_unavailable", State.READY, 2),
        (3, "sprite_unavailable", State.READY, 4),
        (4, "sprite_unavailable", State.CLEANUP_PENDING, 4),
        # Nothing else is read again.
        (1, "other_problem", State.CLEANUP_PENDING, 1),
        (1, None, State.CLEANUP_PENDING, 1),
    ],
)
def test_only_an_unavailable_policy_is_read_again(
    ledger: SandboxLedger, provider: FakeSandboxProvider, service: SandboxProvisioningService,
    monkeypatch: pytest.MonkeyPatch, failures: int, code: str | None, state: State, reads: int,
) -> None:
    read, attempts, pauses = provider.get_network_policy, [], []

    async def flaky(sandbox_id: str) -> SandboxNetworkPolicy:
        attempts.append(sandbox_id)
        if len(attempts) <= failures:
            raise SandboxProviderError("busy", code=code)
        return await read(sandbox_id)

    async def pause(seconds: float) -> None:
        pauses.append(seconds)

    monkeypatch.setattr(provider, "get_network_policy", flaky)
    monkeypatch.setattr(asyncio, "sleep", pause)
    record = provision(service)
    assert (record.state, len(attempts), len(pauses)) == (state, reads, reads - 1)
    assert sent(provider).count("set_network_policy") == 1
    if state is not State.READY:
        assert_blocked(ledger, record)


def test_a_wrong_policy_after_a_repeated_read_still_blocks(
    ledger: SandboxLedger, provider: FakeSandboxProvider, service: SandboxProvisioningService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers = [
        SandboxProviderError("busy", code="sprite_unavailable"),
        SandboxNetworkPolicy(rules=(SandboxDomainRule(domain="*", action="allow"),)),
    ]

    async def read(sandbox_id: str) -> SandboxNetworkPolicy:
        answer = answers.pop(0)
        if isinstance(answer, SandboxError):
            raise answer
        return answer

    async def pause(seconds: float) -> None:
        pass

    monkeypatch.setattr(provider, "get_network_policy", read)
    monkeypatch.setattr(asyncio, "sleep", pause)
    record = provision(service)
    assert record.state is State.CLEANUP_PENDING and answers == []
    assert_blocked(ledger, record)
