"""The connectivity check from the HTTP API to a mocked Sprites server and back."""

import asyncio
from collections.abc import Callable, Iterator
from datetime import timedelta
import json
import logging
from pathlib import Path
import re
import socket
import subprocess
from typing import Any

from conftest import UNLIMITED, sign_in
from fastapi import FastAPI
from fastapi.testclient import TestClient
from uuid import uuid4

import httpx
import pytest

from forg_api.agent.models import TaskCreate
from forg_api.agent.orchestrator import AgentOrchestrator
from forg_api.agent.state import TaskStatus
from forg_api.agent.task_manager import TaskManager
from forg_api.api.v1.router import api_router
from forg_api.api.v1.routes import executions as execution_routes
from forg_api.api.v1.routes import health as health_route
from forg_api.api.v1.routes import tasks as task_routes
from forg_api.core.config import Settings
from forg_api.execution import connectivity, service as service_module
from forg_api.execution.connectivity import (
    CHECK_COMMAND,
    EXPECTED_OUTPUT,
    ConnectivityCheckService,
    ConnectivityCheckWorker,
)
from forg_api.execution.lifecycle import SandboxLifecycleWorker
from forg_api.execution.models import (
    CONNECTIVITY_CHECK_DIGEST,
    ExecutionCreate,
    ExecutionState,
)
from forg_api.execution.sandbox import (
    SandboxCommandResult,
    SandboxTimeoutError,
    create_sandbox_provider,
)
from forg_api.execution.sandbox.fake_provider import (
    FakeCommandOutcome,
    FakeSandboxProvider,
)
from forg_api.execution.sandbox.sprites_provider import SpritesSandboxProvider
from forg_api.storage.database import Database, connection_scope
from forg_api.storage.execution_repository import ExecutionRepository
from forg_api.storage.sandbox_repository import SandboxLedger
from forg_api.storage.task_repository import TaskRepository
from forg_api.storage.user_repository import UserRepository

TOKEN = "private-token-value"
BODY = {"kind": "connectivity_check"}
GOOD = FakeCommandOutcome(stdout=EXPECTED_OUTPUT)


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    """No real network, no local process, and no settings from this computer."""

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("The check must not use the network or run locally.")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", refuse)
    monkeypatch.setattr(service_module, "CLEANUP_POLL_SECONDS", 0.01)
    monkeypatch.setenv("FORG_ENVIRONMENT", "test")
    for name in ("SPRITES_TOKEN", "SPRITES_ENABLED", "FORG_SANDBOX_ENABLED"):
        monkeypatch.delenv(name, raising=False)


class SpritesServer:
    """Answers like the documented API, and remembers every request."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, Any]] = []
        self.sprites: dict[str, list[dict[str, Any]]] = {}
        self.replies: dict[str, httpx.Response] = {}
        self.events: list[dict[str, Any]] = [
            {"type": "exec_status", "status": "running"},
            {"type": "stdout", "data": EXPECTED_OUTPUT},
            {"type": "exec", "exit_status": 0, "stdout": EXPECTED_OUTPUT, "stderr": ""},
        ]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        assert request.headers["Sprites-Api-Version"] == "2026-12-01"
        body = json.loads(request.content) if request.content else None
        path = request.url.path.removeprefix("/v1/sprites")
        name = path.split("/")[1] if path else body["name"]
        operation = f"{request.method} {path.removeprefix(f'/{name}') or '/'}"
        if not path:
            operation = "POST create"
        self.requests.append((operation, name, body))
        if operation in self.replies:
            return self.replies[operation]
        if operation == "POST create":
            self.sprites[name] = []
            return httpx.Response(201, json={"name": name, "status": "cold"})
        if name not in self.sprites:
            return httpx.Response(404, json={"error": {"code": "not_found"}})
        if operation == "POST /policy/network":
            self.sprites[name] = body["rules"]
        if operation.endswith("/policy/network"):
            return httpx.Response(200, json={"rules": self.sprites[name]})
        if operation == "POST /exec":
            lines = "".join(json.dumps(event) + "\n" for event in self.events)
            return httpx.Response(200, content=lines.encode())
        if operation == "DELETE /":
            del self.sprites[name]
            return httpx.Response(204)
        return httpx.Response(200, json={"name": name, "status": "running"})

    @property
    def operations(self) -> list[str]:
        return [operation for operation, _, _ in self.requests]


class Api:
    def __init__(self, path: Path) -> None:
        self.database = Database(str(path))
        self.database.initialize()
        self.executions = ExecutionRepository(self.database)
        self.ledger = SandboxLedger(self.database)
        self.tasks = TaskManager(
            TaskRepository(self.database), execution_repository=self.executions
        )
        self.server = SpritesServer()
        self.app = FastAPI()
        self.app.include_router(api_router, prefix="/api/v1")
        sign_in(self.app)
        self.app.dependency_overrides[task_routes.get_orchestrator] = lambda: (
            AgentOrchestrator(self.tasks)
        )
        self.configure()
        self.client = TestClient(self.app)
        self.task_id = self.tasks.submit(TaskCreate(description="Fix it")).id

    def configure(self, factory: Callable | None = None, **changes: Any) -> None:
        settings = Settings(
            _env_file=None,
            **{
                "FORG_SANDBOX_ENABLED": True,
                "SPRITES_ENABLED": True,
                "SPRITES_TOKEN": TOKEN,
                **UNLIMITED,
                **changes,
            },
        )

        def create(current: Settings):
            provider = create_sandbox_provider(current)
            assert isinstance(provider, SpritesSandboxProvider)
            provider._transport = httpx.MockTransport(self.server)
            return provider

        self.service = ConnectivityCheckService(
            settings,
            self.database,
            provider_factory=factory or create,
            cleanup_wait_seconds=0.2,
        )
        self.app.dependency_overrides[execution_routes.get_connectivity_service] = (
            lambda: self.service
        )

    def request(self, body: Any = BODY) -> httpx.Response:
        return self.client.post(
            f"/api/v1/tasks/{self.task_id}/executions",
            json=body,
            headers={"Idempotency-Key": uuid4().hex},
        )

    def latest(self) -> dict[str, Any]:
        reply = self.client.get(f"/api/v1/tasks/{self.task_id}/executions/latest")
        assert reply.status_code == 200
        return reply.json()

    def dump(self) -> str:
        with connection_scope(self.database) as connection:
            return "\n".join(connection.iterdump())


@pytest.fixture
def api(tmp_path: Path) -> Iterator[Api]:
    value = Api(tmp_path / "check.sqlite")
    with value.client:
        yield value


def failed(view: dict[str, Any], code: str) -> None:
    assert (view["state"], view["error_code"]) == ("failed", code)
    assert view["active"] is False and view["error_message"]


# --- The round trip -----------------------------------------------------------


def test_round_trip_reports_what_the_sprite_returned(api: Api) -> None:
    accepted = api.request()
    assert accepted.status_code == 202
    assert (accepted.json()["state"], accepted.json()["stdout"]) == ("accepted", None)

    view = api.latest()
    assert view["id"] == accepted.json()["id"]
    assert (view["state"], view["exit_code"]) == ("succeeded", 0)
    assert (view["stdout"], view["stderr"]) == (EXPECTED_OUTPUT, "")
    assert view["output_truncated"] is view["timed_out"] is view["active"] is False
    assert isinstance(view["duration_ms"], int)
    assert view["command"] == r"printf 'FORG_SPRITES_EXECUTION_OK\n'"
    assert (view["sandbox_provider"], view["sandbox_state"]) == ("sprites", "deleted")
    assert view["requested_at"] and view["started_at"] and view["completed_at"]
    assert view["error_code"] is view["sandbox_code"] is None

    assert api.server.operations == [
        "POST create",
        "POST /policy/network",
        "GET /policy/network",
        "POST /exec",
        "DELETE /",
        "GET /",
    ]
    assert len({name for _, name, _ in api.server.requests}) == 1
    assert api.server.requests[0][2]["start"] is False
    assert api.server.requests[3][2] == {
        "argv": ["printf", r"FORG_SPRITES_EXECUTION_OK\n"],
        "timeout_ms": 60_000,
        "max_output_bytes": 150,
    }
    assert api.server.sprites == {}
    assert api.tasks.get(api.task_id).status is TaskStatus.QUEUED


def test_the_result_is_read_from_the_database(api: Api) -> None:
    api.request()
    before = api.latest()
    api.configure()  # A new service, as after a restart.
    assert api.latest() == before
    assert "lease" not in json.dumps(before)


def test_the_token_is_never_exposed(
    api: Api, caplog: pytest.LogCaptureFixture
) -> None:
    api.server.replies["POST /exec"] = httpx.Response(500, text=TOKEN)
    with caplog.at_level(logging.DEBUG):
        first = api.request().text
        api.server.replies.clear()
        second = api.request().text
        rest = json.dumps(api.latest()) + api.client.get("/api/v1/execution/status").text
    assert TOKEN not in first + second + rest + caplog.text + api.dump()


# --- Results that are not a success -------------------------------------------


def test_non_zero_exit_keeps_both_streams(api: Api) -> None:
    api.server.events = [{"type": "exec", "exit_status": 3, "stdout": "a", "stderr": "b"}]
    api.request()
    view = api.latest()
    failed(view, "command_failed")
    assert (view["exit_code"], view["stdout"], view["stderr"]) == (3, "a", "b")
    assert view["sandbox_state"] == "deleted"


def test_timeout_keeps_partial_output(api: Api) -> None:
    api.server.events = [
        {"type": "stdout", "data": "part"},
        {"type": "error", "error": {"code": "exec_timeout", "message": "x"}},
    ]
    api.request()
    view = api.latest()
    failed(view, "command_timed_out")
    assert view["timed_out"] is True and view["exit_code"] is None
    assert view["stdout"] == "part"
    assert api.server.sprites == {}


@pytest.mark.parametrize(
    "stdout", ["", "FORG_SPRITES_EXECUTION_OK", EXPECTED_OUTPUT * 2, "x" * 500]
)
def test_exit_zero_with_other_output_is_not_a_success(api: Api, stdout: str) -> None:
    api.server.events = [{"type": "exec", "exit_status": 0, "stdout": stdout}]
    api.request()
    view = api.latest()
    failed(view, "unexpected_output")
    assert view["stdout"] == stdout[:150]
    assert view["output_truncated"] is (len(stdout) > 150)


def test_worst_case_output_still_fits_in_an_event(api: Api) -> None:
    api.server.events = [
        {"type": "exec", "exit_status": 1, "stdout": "\x01" * 150, "stderr": "\x01" * 150}
    ]
    api.request()
    failed(api.latest(), "command_failed")


def test_output_that_looks_like_a_credential_is_withheld(api: Api) -> None:
    api.server.events = [
        {"type": "exec", "exit_status": 1, "stdout": "token=abc123", "stderr": "plain"}
    ]
    api.request()
    view = api.latest()
    assert (view["stdout"], view["stderr"]) == ("(withheld)", "plain")
    assert "abc123" not in api.dump()


@pytest.mark.parametrize(
    ("operation", "status", "code", "cause"),
    [
        ("POST create", 401, "sandbox_not_ready", "sandbox_authentication_error"),
        ("POST create", 403, "sandbox_not_ready", "sandbox_permission_error"),
        ("POST create", 429, "sandbox_not_ready", "sandbox_rate_limit_error"),
        ("POST /policy/network", 500, "sandbox_not_ready", "policy_apply_failed"),
        ("GET /policy/network", 500, "sandbox_not_ready", "policy_read_failed"),
        ("POST /exec", 400, "command_not_run", "sandbox_invalid_request_error"),
        ("POST /exec", 503, "command_outcome_unknown", "sandbox_execution_error"),
    ],
)
def test_provider_failures_are_reported_and_cleaned_up(
    api: Api, operation: str, status: int, code: str, cause: str
) -> None:
    api.server.replies[operation] = httpx.Response(status, text="private detail")
    api.request()
    view = api.latest()
    failed(view, code)
    assert view["sandbox_code"] == cause
    assert view["stdout"] is view["exit_code"] is None
    assert api.server.sprites == {}
    assert api.server.operations.count(operation) == 1
    if "exec" not in operation:
        assert "POST /exec" not in api.server.operations
    assert "private detail" not in json.dumps(view) + api.dump()


def test_an_unconfirmed_deletion_is_shown(api: Api) -> None:
    api.server.replies["DELETE /"] = httpx.Response(500)
    api.request()
    view = api.latest()
    assert (view["state"], view["sandbox_state"]) == ("succeeded", "cleanup_pending")
    assert view["sandbox_code"] == "sandbox_provider_error"


# --- Disabled or not configured -----------------------------------------------


@pytest.mark.parametrize(
    ("changes", "setting"),
    [
        ({"SPRITES_ENABLED": False}, "SPRITES_ENABLED"),
        ({"FORG_SANDBOX_ENABLED": False}, "FORG_SANDBOX_ENABLED"),
        ({"SPRITES_TOKEN": None}, "SPRITES_TOKEN"),
        ({"SPRITES_TOKEN": " "}, "SPRITES_TOKEN"),
    ],
)
def test_nothing_is_recorded_or_sent_unless_configured(
    api: Api, changes: dict[str, Any], setting: str
) -> None:
    api.configure(**changes)
    status = api.client.get("/api/v1/execution/status").json()
    assert status["state"] == "not_configured" and setting in status["message"]
    reply = api.request()
    assert reply.status_code == 503 and setting in reply.json()["detail"]
    assert api.executions.latest_for_task(api.task_id) is None
    assert api.server.requests == []


def test_a_token_alone_enables_nothing(api: Api) -> None:
    settings = Settings(_env_file=None, SPRITES_TOKEN=TOKEN)
    assert ConnectivityCheckService(settings, api.database).status().state == (
        "not_configured"
    )


def test_status_is_ready_without_contacting_the_provider(api: Api) -> None:
    status = api.client.get("/api/v1/execution/status").json()
    assert (status["state"], status["provider"]) == ("ready", "sprites")
    assert api.server.requests == []


def test_a_temporary_sprite_is_told_apart_from_a_permanent_one_by_its_name(api: Api) -> None:
    api.request()
    (record,) = api.ledger.list_for_execution(api.latest()["id"])
    assert re.fullmatch(r"forg-task-[0-9a-f]{32}", record.name)


def test_health_names_the_configured_runtime_and_planner(api: Api, monkeypatch) -> None:
    def health(**changes: Any) -> tuple[str, str]:
        values = {
            "FORG_SANDBOX_ENABLED": True, "SPRITES_ENABLED": True, "SPRITES_TOKEN": TOKEN,
            "GEMINI_API_KEY": "synthetic", "AI_PROVIDER": "gemini",
        }
        settings = Settings(_env_file=None, **(values | changes))
        monkeypatch.setattr(health_route, "get_settings", lambda: settings)
        body = api.client.get("/api/v1/health").json()
        return body["agent_runtime"], body["planner"]

    assert health() == ("sprite", "configured")
    assert health(agent_runtime="backend") == ("backend", "configured")
    for name in ("FORG_SANDBOX_ENABLED", "SPRITES_ENABLED", "SPRITES_TOKEN"):
        assert health(**{name: False if name != "SPRITES_TOKEN" else None})[0] == "not_configured"
    assert health(GEMINI_API_KEY=None) == ("sprite", "not_configured")
    assert api.server.requests == []


# --- Only explicit, fixed requests --------------------------------------------


def test_submitting_and_reading_tasks_runs_nothing(api: Api) -> None:
    api.client.post("/api/v1/tasks", json={"description": "printf hello"})
    api.client.get("/api/v1/tasks")
    path = f"/api/v1/tasks/{api.task_id}/executions/latest"
    assert api.client.get(path).status_code == 404
    assert api.server.requests == []


@pytest.mark.parametrize(
    "body",
    [
        None,
        {},
        {"kind": "specification"},
        {**BODY, "command": "id"},
        {**BODY, "argv": ["id"]},
        {**BODY, "environment": {"A": "b"}},
    ],
)
def test_callers_cannot_choose_what_runs(api: Api, body: Any) -> None:
    assert api.request(body).status_code == 422
    assert api.server.requests == []


def test_a_web_page_cannot_start_a_check_without_a_cors_preflight(api: Api) -> None:
    # Browsers send text/plain across origins without asking the API first.
    reply = api.client.post(
        f"/api/v1/tasks/{api.task_id}/executions",
        content=json.dumps(BODY),
        headers={"Content-Type": "text/plain", "Idempotency-Key": uuid4().hex},
    )
    assert reply.status_code == 422
    assert api.server.requests == []


def test_unknown_and_finished_tasks_are_refused(api: Api) -> None:
    path, headers = "/api/v1/tasks/none/executions", {"Idempotency-Key": "unknown-task"}
    assert api.client.post(path, json=BODY, headers=headers).status_code == 404
    assert api.client.get("/api/v1/tasks/none/executions/latest").status_code == 404
    api.tasks.cancel(api.task_id)
    assert api.request().status_code == 409
    assert api.server.requests == []


# --- Leases, fencing, cancellation, recovery ----------------------------------


class Fake:
    """The service with the fake provider, for holding it at a chosen moment."""

    def __init__(self, api: Api) -> None:
        self.provider = FakeSandboxProvider(default_outcome=GOOD)
        api.configure(lambda _: self.provider)
        self.api = api

    def sent(self, operation: str) -> int:
        return [item.operation for item in self.provider.operations].count(operation)


@pytest.fixture
def fake(api: Api) -> Fake:
    return Fake(api)


def test_two_checks_never_run_side_by_side(api: Api, fake: Fake) -> None:
    other = api.tasks.submit(TaskCreate(description="Other")).id

    async def scenario() -> None:
        hold = fake.provider.hold_next("execute")
        api.service.request(api.task_id)
        first = asyncio.create_task(api.service.run_requested())
        await hold.reached.wait()
        again = api.service.request(api.task_id)
        assert again.state is ExecutionState.VERIFYING and not again.interrupted
        api.service.request(other)
        second = asyncio.create_task(api.service.run_requested())
        await asyncio.sleep(0.05)
        waiting = api.service.latest(other)
        assert waiting is not None and waiting.state is ExecutionState.ACCEPTED
        assert fake.sent("create") == 1
        hold.release.set()
        await asyncio.gather(first, second)

    asyncio.run(scenario())
    for task_id in (api.task_id, other):
        view = api.service.latest(task_id)
        assert view is not None and view.state is ExecutionState.SUCCEEDED
    assert (fake.sent("create"), fake.sent("execute"), fake.sent("delete")) == (2, 2, 2)


def test_a_worker_that_lost_its_lease_cannot_report_a_result(
    api: Api, fake: Fake
) -> None:
    api.service.request(api.task_id)
    original = fake.provider.execute

    async def execute(*args: Any) -> SandboxCommandResult:
        result = await original(*args)
        with connection_scope(api.database) as connection:
            connection.execute(
                "UPDATE task_execution_runs SET lease_token = 'someone-else'"
            )
        return result

    fake.provider.execute = execute  # type: ignore[method-assign]
    asyncio.run(api.service.run_requested())
    view = api.service.latest(api.task_id)
    assert view is not None and view.active
    assert view.stdout is None and view.exit_code is None


@pytest.mark.parametrize("moment", ["before", "during"])
def test_cancelling_the_task_stops_the_check(api: Api, fake: Fake, moment: str) -> None:
    async def scenario() -> None:
        api.service.request(api.task_id)
        if moment == "before":
            api.tasks.cancel(api.task_id)
            return await api.service.run_requested()
        hold = fake.provider.hold_next("set_network_policy")
        running = asyncio.create_task(api.service.run_requested())
        await hold.reached.wait()
        api.tasks.cancel(api.task_id)
        hold.release.set()
        await running

    asyncio.run(scenario())
    view = api.service.latest(api.task_id)
    assert view is not None and view.state is ExecutionState.CANCELLED
    assert fake.sent("execute") == 0
    assert fake.sent("create") == fake.sent("delete") == int(moment == "during")


def test_suspending_the_owner_stops_a_running_check(api: Api, fake: Fake) -> None:
    users = UserRepository(api.database)
    owner = users.link("user_1", "77", None)
    with connection_scope(api.database) as connection:
        connection.execute("UPDATE tasks SET owner_user_id = ?", (owner.id,))

    async def scenario() -> None:
        api.service.request(api.task_id)
        hold = fake.provider.hold_next("set_network_policy")
        running = asyncio.create_task(api.service.run_requested())
        await hold.reached.wait()
        # Only the status: the worker must notice without being told to cancel.
        users.set_status(owner.id, "suspended", actor_id="admin", reason="Abuse")
        hold.release.set()
        await running

    asyncio.run(scenario())
    view = api.service.latest(api.task_id)
    assert view is not None and view.state is ExecutionState.CANCELLED
    assert (fake.sent("create"), fake.sent("execute"), fake.sent("delete")) == (1, 0, 1)
    assert view.sandbox_state == "deleted"


@pytest.mark.parametrize(
    ("operation", "code"),
    [("set_network_policy", "sandbox_not_ready"), ("execute", "command_outcome_unknown")],
)
def test_an_interrupted_check_is_resumed_without_repeating_anything(
    api: Api, fake: Fake, operation: str, code: str
) -> None:
    async def crash() -> None:
        hold = fake.provider.hold_next(operation)
        api.service.request(api.task_id)
        running = asyncio.create_task(api.service.run_requested())
        await hold.reached.wait()
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)

    asyncio.run(crash())
    with connection_scope(api.database) as connection:
        connection.execute(
            "UPDATE task_execution_runs SET lease_expires_at = "
            "'2000-01-01T00:00:00+00:00'"
        )
    stopped = api.service.latest(api.task_id)
    assert stopped is not None and stopped.active and stopped.interrupted

    assert api.request().json()["id"] == stopped.id
    failed(api.latest(), code)
    assert fake.sent("create") == 1 and fake.sent("execute") <= 1
    assert api.latest()["sandbox_state"] == "deleted"


def test_a_lost_result_is_not_a_success(api: Api, fake: Fake) -> None:
    """The ledger recorded exit 0, but the worker died before storing the output."""
    api.service.request(api.task_id)
    worker = ConnectivityCheckWorker(api.database, fake.provider)
    worker._record_command_event = lambda *_: None  # type: ignore[method-assign]
    asyncio.run(worker.run_once())
    failed(api.latest(), "verification_incomplete")


def test_a_provider_that_never_answers_is_given_up_on(api: Api, fake: Fake) -> None:
    fake.provider.fail_next(
        "execute", SandboxTimeoutError("detail", outcome_unknown=True)
    )
    api.request()
    failed(api.latest(), "command_outcome_unknown")


def test_unclaimed_check_counts_as_interrupted_only_when_old(api: Api, fake: Fake) -> None:
    assert api.service.request(api.task_id).interrupted is False
    with connection_scope(api.database) as connection:
        connection.execute(
            "UPDATE task_execution_runs SET updated_at = '2026-01-01T00:00:00+00:00'"
        )
    view = api.service.latest(api.task_id)
    assert view is not None and view.interrupted


def test_each_worker_leaves_the_other_kind_alone(api: Api, fake: Fake) -> None:
    api.executions.create(
        ExecutionCreate(task_id=api.task_id, plan_digest="sha256:" + "0" * 64)
    )
    asyncio.run(api.service.run_requested())
    run = api.executions.latest_for_task(api.task_id)
    assert run is not None and run.state is ExecutionState.ACCEPTED
    assert api.request().status_code == 409
    assert fake.provider.operations == ()


def test_the_check_digest_never_passes_for_an_approval(api: Api, fake: Fake) -> None:
    api.executions.create(
        ExecutionCreate(task_id=api.task_id, plan_digest=CONNECTIVITY_CHECK_DIGEST)
    )
    asyncio.run(SandboxLifecycleWorker(api.database, fake.provider).run_once())
    run = api.executions.latest_for_task(api.task_id)
    # The worker for approved commands is never even given it.
    assert run is not None and run.state is ExecutionState.ACCEPTED
    assert run.attempt_count == 0
    assert fake.provider.operations == ()


# --- Effects on the task ------------------------------------------------------


def test_a_finished_check_does_not_block_its_task(api: Api) -> None:
    api.request()
    api.request()  # It can also be repeated.
    assert len(api.server.operations) == 12
    assert api.tasks.cancel(api.task_id).status is TaskStatus.CANCELLED
    api.tasks.delete(api.task_id)
    assert api.ledger.list_unresolved() == []


def test_the_command_is_fixed_and_unprivileged() -> None:
    assert CHECK_COMMAND.user is None and CHECK_COMMAND.environment == {}
    assert CHECK_COMMAND.argv[0] == "printf"
    assert service_module.UNCLAIMED_AFTER > timedelta(0)
