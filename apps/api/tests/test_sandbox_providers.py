import asyncio
from collections.abc import AsyncIterator, Callable
import gzip
import json
import logging
import socket
import traceback
from typing import Any

import httpx
import pytest

from forg_api.core.config import Settings
from forg_api.execution.sandbox import (
    DENY_ALL_NETWORK_POLICY,
    SandboxAddressRule,
    SandboxAuthenticationError,
    SandboxCommand,
    SandboxConfigurationError,
    SandboxConflictError,
    SandboxCreateRequest,
    SandboxDomainRule,
    SandboxError,
    SandboxErrorInfo,
    SandboxExecutionError,
    RootSandboxCommand,
    SandboxFile,
    SandboxInvalidRequestError,
    SandboxNetworkError,
    SandboxNetworkPolicy,
    SandboxNotFoundError,
    SandboxPermissionError,
    SandboxPresetRule,
    SandboxProvider,
    SandboxProviderError,
    SandboxRateLimitError,
    SandboxStatus,
    SandboxTimeoutError,
    SandboxUnavailableError,
    create_sandbox_provider,
)
from forg_api.execution.sandbox import sprites_provider
from forg_api.execution.sandbox.fake_provider import (
    FakeCommandOutcome,
    FakeOperation,
    FakeSandboxProvider,
)
from forg_api.execution.sandbox.models import STAGING_ROOT
from forg_api.execution.sandbox.sprites_provider import SpritesSandboxProvider

TOKEN = "fm2_TestOnlyToken"
SPRITE = {
    "name": "forg-run-1",
    "status": "running",
    "created_at": "2026-12-28T12:00:00Z",
}
DENY_ALL = {"rules": [{"domain": "*", "action": "deny"}]}
Handler = Callable[[httpx.Request], httpx.Response]
OPERATIONS: dict[str, Callable[[SandboxProvider], Any]] = {
    "create": lambda p: p.create(SandboxCreateRequest(name="forg-run-1")),
    "get": lambda p: p.get("forg-run-1"),
    "get_status": lambda p: p.get_status("forg-run-1"),
    "set_network_policy": lambda p: p.set_network_policy(
        "forg-run-1", DENY_ALL_NETWORK_POLICY
    ),
    "get_network_policy": lambda p: p.get_network_policy("forg-run-1"),
    "execute": lambda p: p.execute("forg-run-1", SandboxCommand(argv=["true"])),
    "write_file": lambda p: p.write_file(
        "forg-run-1", SandboxFile(path="/var/lib/forg-transfer/a b", content=b"\x00data")
    ),
    "stop": lambda p: p.stop("forg-run-1"),
    "delete": lambda p: p.delete("forg-run-1"),
}
MUTATING = ["create", "set_network_policy", "execute", "write_file", "stop", "delete"]


@pytest.fixture(autouse=True)
def refuse_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("Sandbox tests must not use the network.")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


def sprites(handler: Handler | httpx.AsyncBaseTransport, **overrides: Any):
    transport = (
        handler
        if isinstance(handler, httpx.AsyncBaseTransport)
        else httpx.MockTransport(handler)
    )
    return SpritesSandboxProvider(
        **{
            "api_token": TOKEN,
            "api_base_url": "https://api.sprites.dev/v1",
            "api_version": "2026-12-01",
            "region": "iad",
            "request_timeout_seconds": 5,
            "command_timeout_seconds": 30,
            "transport": transport,
            **overrides,
        }
    )


def ndjson(*events: dict[str, Any]) -> httpx.Response:
    body = "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events)
    return httpx.Response(
        200,
        content=body.encode("utf-8"),
        headers={"Content-Type": "application/x-ndjson"},
    )


def exec_event(exit_status: int = 0, **fields: Any) -> dict[str, Any]:
    return {"type": "exec", "exit_status": exit_status, **fields}


def run_command(provider: SandboxProvider, **command: Any):
    return asyncio.run(
        provider.execute("forg-run-1", SandboxCommand(**{"argv": ["true"], **command}))
    )


# --- Sprites requests -------------------------------------------------------


@pytest.mark.parametrize(
    ("operation", "response", "method", "path", "body"),
    [
        (
            "create",
            httpx.Response(201, json=SPRITE),
            "POST",
            "/v1/sprites",
            {"name": "forg-run-1", "start": False},
        ),
        ("get", httpx.Response(200, json=SPRITE), "GET", "/v1/sprites/forg-run-1", None),
        (
            "get_status",
            httpx.Response(200, json=SPRITE),
            "GET",
            "/v1/sprites/forg-run-1",
            None,
        ),
        (
            "set_network_policy",
            httpx.Response(200, json=DENY_ALL),
            "POST",
            "/v1/sprites/forg-run-1/policy/network",
            DENY_ALL,
        ),
        (
            "get_network_policy",
            httpx.Response(200, json=DENY_ALL),
            "GET",
            "/v1/sprites/forg-run-1/policy/network",
            None,
        ),
        (
            "execute",
            ndjson(exec_event()),
            "POST",
            "/v1/sprites/forg-run-1/exec",
            {"argv": ["true"], "timeout_ms": 30_000, "max_output_bytes": 1_048_576},
        ),
        (
            "stop",
            ndjson({"type": "sprite_stopped", "status": "stopped"}),
            "POST",
            "/v1/sprites/forg-run-1/stop",
            {"cold": True, "shutdown_timeout_ms": 90_000},
        ),
        ("delete", httpx.Response(204), "DELETE", "/v1/sprites/forg-run-1", None),
    ],
)
def test_sprites_sends_documented_request_once(
    operation: str,
    response: httpx.Response,
    method: str,
    path: str,
    body: dict[str, Any] | None,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return response

    asyncio.run(OPERATIONS[operation](sprites(handler)))

    assert len(requests) == 1
    request = requests[0]
    assert request.method == method
    assert str(request.url) == f"https://api.sprites.dev{path}"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert request.headers["Sprites-Api-Version"] == "2026-12-01"
    if body is None:
        assert request.content == b""
    else:
        assert request.headers["Content-Type"] == "application/json"
        assert json.loads(request.content) == body


def test_sprites_writes_a_file_with_the_documented_request() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"mode": "0600", "path": "/var/lib/forg-transfer/a b", "size": 5})

    asyncio.run(OPERATIONS["write_file"](sprites(handler)))
    [request] = requests
    assert (request.method, request.url.path) == (
        "PUT",
        "/v1/sprites/forg-run-1/fs/write",
    )
    assert dict(request.url.params) == {
        "path": "/var/lib/forg-transfer/a b",
        "mode": "0600",
        "mkdirParents": "true",
    }
    assert request.headers["Content-Type"] == "application/octet-stream"
    assert request.headers["Sprites-Api-Version"] == "2026-12-01"
    assert request.content == b"\x00data"


@pytest.mark.parametrize("answer", [{"size": 4}, {"size": True}, {"size": "5"}, {}, [5]])
def test_sprites_unconfirmed_write_is_an_unknown_outcome(answer: object) -> None:
    provider = sprites(lambda _: httpx.Response(200, json=answer))
    with pytest.raises(SandboxProviderError) as caught:
        asyncio.run(OPERATIONS["write_file"](provider))
    assert caught.value.outcome_unknown


@pytest.mark.parametrize(
    "path",
    [
        "",
        "a",
        "/",
        *(
            f"{STAGING_ROOT}/{name}"
            for name in ("", "../b", "a/../b", "a//b", "a/", "./a", "a\nb", "a\x00")
        ),
        # Valid paths, but root would write to them.
        "/etc/passwd",
        "/workspace/app.py",
        STAGING_ROOT,
        f"{STAGING_ROOT}-other/a",
    ],
)
def test_unsafe_file_paths_are_refused(path: str) -> None:
    with pytest.raises(ValueError) as caught:
        SandboxFile(path=path, content=b"private-content")
    assert "private-content" not in str(caught.value)


def test_file_size_is_limited_and_content_is_not_in_repr() -> None:
    with pytest.raises(ValueError):
        SandboxFile(path=f"{STAGING_ROOT}/a", content=bytes(16 * 1024 * 1024 + 1))
    assert "private" not in repr(SandboxFile(path=f"{STAGING_ROOT}/a", content=b"private"))


def test_ordinary_commands_cannot_ask_for_a_user() -> None:
    for user in ("root", "sprite", "0", ""):
        with pytest.raises(ValueError):
            SandboxCommand(argv=["true"], user=user)
    for user in ("sprite", None):
        with pytest.raises(ValueError):
            RootSandboxCommand(argv=["true"], user=user)
    # Nor can one be turned into a root command by reading it back.
    data = RootSandboxCommand(argv=["true"]).model_dump()
    with pytest.raises(ValueError):
        SandboxCommand.model_validate(data)


def test_sprites_sends_the_user_only_for_root_commands() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return ndjson(exec_event())

    provider = sprites(handler)
    run_command(provider)
    asyncio.run(provider.execute("forg-run-1", RootSandboxCommand(argv=["true"])))
    assert "user" not in bodies[0] and bodies[1]["user"] == "root"


def test_fake_records_the_user() -> None:
    async def scenario() -> list[str | None]:
        provider = FakeSandboxProvider()
        box = await provider.create(SandboxCreateRequest(name="one"))
        await provider.execute(box.sandbox_id, SandboxCommand(argv=["true"]))
        await provider.execute(box.sandbox_id, RootSandboxCommand(argv=["true"]))
        return [
            item.user for item in provider.operations if item.operation == "execute"
        ]

    assert asyncio.run(scenario()) == [None, "root"]


def test_sprites_uses_configured_url_and_version() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://sprites.example/v9/sprites/forg-run-1"
        assert request.headers["Sprites-Api-Version"] == "2027-01-01"
        return httpx.Response(200, json=SPRITE)

    provider = sprites(
        handler, api_base_url="https://sprites.example/v9/", api_version="2027-01-01"
    )
    asyncio.run(provider.get("forg-run-1"))


def test_sprites_bounds_connect_and_read_timeouts() -> None:
    seen: list[dict[str, float]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        if request.url.path.endswith("/exec"):
            return ndjson(exec_event())
        return httpx.Response(200, json=SPRITE)

    provider = sprites(handler, request_timeout_seconds=60)
    asyncio.run(provider.get("forg-run-1"))
    run_command(provider, timeout_seconds=120)

    assert seen[0]["connect"] == 10 and seen[0]["read"] == 60
    # A silent command may legitimately send nothing until its own timeout.
    assert seen[1]["connect"] == 10 and seen[1]["read"] == 180


# --- Sprites lifecycle ------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("running", SandboxStatus.RUNNING),
        ("warm", SandboxStatus.STOPPED),
        ("suspended", SandboxStatus.STOPPED),
        ("cold", SandboxStatus.STOPPED),
        ("deleting", SandboxStatus.DELETING),
        ("error", SandboxStatus.ERROR),
        ("something-new", SandboxStatus.UNKNOWN),
        (None, SandboxStatus.UNKNOWN),
    ],
)
def test_sprites_status_mapping(status: str | None, expected: SandboxStatus) -> None:
    provider = sprites(lambda _: httpx.Response(200, json={**SPRITE, "status": status}))

    assert asyncio.run(provider.get_status("forg-run-1")) is expected


def test_sprites_info_uses_name_and_does_not_claim_a_region() -> None:
    provider = sprites(
        lambda _: httpx.Response(
            201,
            json={
                **SPRITE,
                "id": "sprite-0123",
                "last_error": "system_init_failed",
                "last_error_message": "private console output",
            },
        )
    )

    info = asyncio.run(
        provider.create(SandboxCreateRequest(name="forg-run-1", region="iad"))
    )

    assert info.sandbox_id == info.name == "forg-run-1"
    assert info.provider == "sprites"
    assert info.region is None
    assert info.created_at is not None
    assert info.error is not None and info.error.code == "system_init_failed"
    assert "private console output" not in info.model_dump_json()


def test_sprites_stop_waits_for_confirmation() -> None:
    provider = sprites(
        lambda _: ndjson(
            {"type": "sprite_status", "accepted": "stop"},
            {"type": "sprite_status", "status": "stopping"},
            {"type": "sprite_stopped", "status": "stopped"},
        )
    )

    info = asyncio.run(provider.stop("forg-run-1"))

    assert info.status is SandboxStatus.STOPPED


@pytest.mark.parametrize(
    "events",
    [
        [{"type": "sprite_status", "accepted": "stop"}],
        [{"type": "error", "error": {"code": "stop_failed", "message": "x"}}],
    ],
)
def test_sprites_unconfirmed_stop_is_an_unknown_outcome(events: list[dict]) -> None:
    with pytest.raises(SandboxProviderError) as captured:
        asyncio.run(sprites(lambda _: ndjson(*events)).stop("forg-run-1"))
    assert captured.value.outcome_unknown


# --- Sprites network policy -------------------------------------------------


def read_policy(response: httpx.Response) -> SandboxNetworkPolicy:
    return asyncio.run(OPERATIONS["get_network_policy"](sprites(lambda _: response)))


def test_sprites_reads_every_documented_rule_kind() -> None:
    policy = read_policy(
        httpx.Response(
            200,
            json={
                "rules": [
                    {"include": "defaults"},
                    {"domain": "a.example", "action": "allow", "methods": ["GET"]},
                    {"address": "db.example", "protocol": "tcp", "port": 5432},
                ]
            },
        )
    )
    assert policy.rules == (
        SandboxPresetRule(include="defaults"),
        SandboxDomainRule(domain="a.example", action="allow", methods=("GET",)),
        SandboxAddressRule(address="db.example", protocol="tcp", port=5432),
    )
    assert read_policy(httpx.Response(200, json=DENY_ALL)) == DENY_ALL_NETWORK_POLICY
    # No rules is a valid answer, and means that nothing is restricted.
    assert read_policy(httpx.Response(200, json={"rules": []})).rules == ()


@pytest.mark.parametrize(
    "body",
    [
        "",
        "secret",
        "null",
        "[]",
        "{}",
        '{"rules": null}',
        '{"rules": {"domain": "*", "action": "deny"}}',
        '{"domain": "*", "action": "deny"}',
        '{"rules": [{"domain": "*"}]}',
        '{"rules": [{"domain": "*", "action": "DENY"}]}',
        '{"rules": [{"domain": "*", "action": "deny", "paths": null}]}',
        '{"rules": [{"domain": "*", "action": "deny", "include": "defaults"}]}',
        '{"rules": [{"domain": "*", "action": "deny", "secret": 1}]}',
        '{"rules": [{"domain": "*", "action": "deny"}], "secret": true}',
        '{"rules": [{"domain": "*", "action": "allow", "action": "deny"}]}',
        '{"rules": [{"domain": "*", "action": "deny"}], "rules": []}',
        pytest.param('{"rules": [' + " " * 1_048_576 + "]}", id="oversized"),
    ],
)
def test_sprites_refuses_missing_malformed_or_ambiguous_policies(body: str) -> None:
    with pytest.raises(SandboxProviderError, match="unusable network policy") as captured:
        read_policy(httpx.Response(200, text=body))
    assert not captured.value.outcome_unknown
    assert "secret" not in "".join(traceback.format_exception(captured.value))


def test_sprites_policy_update_needs_the_documented_status() -> None:
    with pytest.raises(SandboxProviderError) as captured:
        asyncio.run(
            OPERATIONS["set_network_policy"](sprites(lambda _: httpx.Response(202)))
        )
    assert captured.value.outcome_unknown


# --- Sprites commands -------------------------------------------------------


def test_sprites_command_sends_argv_without_a_shell() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return ndjson(exec_event())

    run_command(
        sprites(handler),
        argv=["echo", "a b; rm -rf /", "$HOME", "é"],
        working_directory="/workspace",
        environment={"NAME": "value"},
        timeout_seconds=1.0005,
    )

    assert bodies == [
        {
            "argv": ["echo", "a b; rm -rf /", "$HOME", "é"],
            "timeout_ms": 1001,
            "max_output_bytes": 1_048_576,
            "dir": "/workspace",
            "env": {"NAME": "value"},
        }
    ]


def test_sprites_results_report_a_measured_duration() -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.05)
        return ndjson(exec_event())

    duration = run_command(sprites(httpx.MockTransport(slow))).duration_ms
    assert duration is not None and 40 <= duration < 5_000


def test_sprites_non_zero_exit_is_a_result() -> None:
    result = run_command(
        sprites(
            lambda _: ndjson(
                {"type": "exec_status", "status": "running"},
                {"type": "stdout", "data": "out"},
                exec_event(3, stdout="out", stderr="err", truncated=True),
            )
        )
    )

    assert result.exit_code == 3
    assert (result.stdout, result.stderr) == ("out", "err")
    assert result.output_truncated
    assert not result.timed_out and not result.succeeded
    assert result.timeout_seconds == 30


def test_sprites_command_timeout_is_a_result_with_partial_output() -> None:
    result = run_command(
        sprites(
            lambda _: ndjson(
                {"type": "stdout", "data": "partial "},
                {"type": "stderr", "data": "warning"},
                {"type": "stdout", "data": "output"},
                {"type": "error", "error": {"code": "exec_timeout", "message": "x"}},
            )
        ),
        timeout_seconds=2,
    )

    assert result.timed_out and result.exit_code is None
    assert (result.stdout, result.stderr) == ("partial output", "warning")
    assert result.timeout_seconds == 2


def test_sprites_partial_output_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sprites_provider, "MAX_OUTPUT_BYTES", 5)
    result = run_command(
        sprites(
            lambda _: ndjson(
                {"type": "stdout", "data": "ééé"},
                {"type": "stdout", "data": "more"},
                {"type": "error", "error": {"code": "exec_timeout", "message": "x"}},
            )
        )
    )

    assert result.stdout == "éé"
    assert result.output_truncated


class Chunks(httpx.AsyncByteStream):
    def __init__(self, *chunks: bytes, error: Exception | None = None) -> None:
        self.chunks = chunks
        self.error = error

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            yield chunk
        if self.error is not None:
            raise self.error


def test_sprites_events_survive_chunking_and_unicode_line_separators() -> None:
    body = json.dumps(exec_event(stdout="a\u2028b\u0085é"), ensure_ascii=False).encode()
    pieces = [body[i : i + 1] for i in range(len(body))]

    # No trailing newline: the last event must still be read.
    result = run_command(
        sprites(lambda _: httpx.Response(200, stream=Chunks(b"\n", *pieces)))
    )

    assert result.stdout == "a\u2028b\u0085é"


def test_sprites_output_with_lone_surrogates_is_made_safe() -> None:
    line = b'{"type":"exec","exit_status":0,"stdout":"\\ud800"}\n'
    result = run_command(sprites(lambda _: httpx.Response(200, content=line)))
    assert result.stdout == "?"


@pytest.mark.parametrize("seconds", [600, 599.9999])
def test_sprites_accepts_maximum_command_timeout(seconds: float) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["timeout_ms"] == 600_000
        return ndjson(exec_event())

    assert run_command(sprites(handler), timeout_seconds=seconds).succeeded


def refuse_request(request: httpx.Request) -> httpx.Response:
    raise AssertionError("Invalid input must be rejected before sending.")


@pytest.mark.parametrize(
    "call",
    [
        lambda p: p.execute("a", SandboxCommand(argv=["ls"], timeout_seconds=600.001)),
        lambda p: p.execute("a", SandboxCommand(argv=["ls"], environment={"A": "\ud800"})),
        lambda p: p.execute("../tokens", SandboxCommand(argv=["ls"])),
        lambda p: p.get(""),
        lambda p: p.get("a/b"),
        lambda p: p.get("a?b=c"),
        lambda p: p.get("a%2Fb"),
        lambda p: p.get("a\n"),
        lambda p: p.stop("a--b"),
        lambda p: p.get_network_policy("a/../b"),
        lambda p: p.set_network_policy("a/b", DENY_ALL_NETWORK_POLICY),
        # The API accepts this, and it removes every restriction.
        lambda p: p.set_network_policy("a", SandboxNetworkPolicy(rules=())),
        lambda p: p.delete(".."),
        lambda p: p.create(SandboxCreateRequest(name="a--b")),
        lambda p: p.create(SandboxCreateRequest(name="a", region="lhr")),
    ],
)
def test_sprites_rejects_invalid_input_before_sending(call: Callable) -> None:
    # Pydantic already refuses invalid Unicode in models; either rejection is safe.
    with pytest.raises(ValueError) as captured:
        asyncio.run(call(sprites(refuse_request)))
    if isinstance(captured.value, SandboxError):
        assert isinstance(captured.value, SandboxInvalidRequestError)
        assert not captured.value.outcome_unknown


# --- Sprites failures -------------------------------------------------------


@pytest.mark.parametrize("operation", list(OPERATIONS))
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (400, SandboxInvalidRequestError),
        (401, SandboxAuthenticationError),
        (402, SandboxUnavailableError),
        (403, SandboxPermissionError),
        (404, SandboxNotFoundError),
        (409, SandboxConflictError),
        (413, SandboxInvalidRequestError),
        (422, SandboxInvalidRequestError),
        (429, SandboxRateLimitError),
        (302, SandboxProviderError),
        (408, SandboxProviderError),
        (500, SandboxProviderError),
        (503, SandboxProviderError),
    ],
)
def test_sprites_http_failures_are_typed_and_not_retried(
    operation: str, status: int, expected: type[SandboxError]
) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            status,
            json={"error": "private detail"},
            headers={"Location": "https://attacker.example/"},
        )

    with pytest.raises(SandboxError) as captured:
        asyncio.run(OPERATIONS[operation](sprites(handler)))

    unknown = operation in MUTATING and (status >= 500 or status == 408)
    assert type(captured.value) is (
        SandboxExecutionError if unknown and operation == "execute" else expected
    )
    assert calls == 1
    assert captured.value.outcome_unknown is unknown
    assert "private detail" not in str(captured.value)


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ({"error": {"code": "not_found", "message": "m"}}, "not_found"),
        ({"error": "Some message", "code": "already_exists"}, "already_exists"),
        ({"error": "sprite_creation_rate_limited"}, "sprite_creation_rate_limited"),
        ({"type": "error", "error": {"code": "forbidden"}}, "forbidden"),
        ({"errors": ["name is invalid"]}, None),
        ({"error": {"code": "Not A Code"}}, None),
        ([], None),
    ],
)
def test_sprites_reads_codes_from_documented_error_shapes(
    payload: object, code: str | None
) -> None:
    provider = sprites(lambda _: httpx.Response(409, json=payload))
    with pytest.raises(SandboxConflictError) as captured:
        asyncio.run(provider.get("forg-run-1"))
    assert captured.value.code == code


@pytest.mark.parametrize(
    "body",
    [b"", b"<html>", b"[" * 100_000, b"x" * 2_000_000],
    ids=["empty", "html", "deeply-nested", "oversized"],
)
def test_sprites_unreadable_error_body_keeps_status_classification(body: bytes) -> None:
    provider = sprites(lambda _: httpx.Response(401, content=body))
    with pytest.raises(SandboxAuthenticationError):
        asyncio.run(provider.get("forg-run-1"))


@pytest.mark.parametrize(
    ("header", "expected"),
    [("17", 17), ("", None), ("-1", None), ("Wed, 21 Oct 2026 07:28:00 GMT", None)],
)
def test_sprites_rate_limit_reports_retry_after(header: str, expected: int | None) -> None:
    provider = sprites(lambda _: httpx.Response(429, headers={"Retry-After": header}))
    with pytest.raises(SandboxRateLimitError) as captured:
        asyncio.run(OPERATIONS["create"](provider))
    assert captured.value.retry_after_seconds == expected


@pytest.mark.parametrize("operation", list(OPERATIONS))
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (httpx.ConnectTimeout, SandboxTimeoutError),
        (httpx.ConnectError, SandboxNetworkError),
    ],
)
def test_sprites_connection_failure_is_known_not_to_have_run(
    operation: str, error: type[Exception], expected: type[SandboxError]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error("private transport detail")

    with pytest.raises(expected) as captured:
        asyncio.run(OPERATIONS[operation](sprites(handler)))
    assert not captured.value.outcome_unknown
    assert "private transport detail" not in str(captured.value)


@pytest.mark.parametrize("operation", list(OPERATIONS))
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (httpx.ReadTimeout, SandboxTimeoutError),
        (httpx.WriteTimeout, SandboxTimeoutError),
        (httpx.ReadError, SandboxNetworkError),
        (httpx.RemoteProtocolError, SandboxNetworkError),
    ],
)
def test_sprites_failure_after_sending_has_unknown_outcome(
    operation: str, error: type[Exception], expected: type[SandboxError]
) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise error("private transport detail")

    with pytest.raises(SandboxError) as captured:
        asyncio.run(OPERATIONS[operation](sprites(handler)))

    assert type(captured.value) is (
        SandboxExecutionError if operation == "execute" else expected
    )
    assert captured.value.outcome_unknown is (operation in MUTATING)
    assert calls == 1


class HangingTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        raise AssertionError("The overall deadline was not enforced.")


def test_sprites_enforces_an_overall_deadline() -> None:
    provider = sprites(HangingTransport(), request_timeout_seconds=0.05)

    with pytest.raises(SandboxTimeoutError):
        asyncio.run(provider.get("forg-run-1"))
    with pytest.raises(SandboxExecutionError) as captured:
        run_command(provider, timeout_seconds=0.05)
    assert captured.value.outcome_unknown


def test_sprites_cancellation_is_not_swallowed() -> None:
    async def scenario() -> None:
        task = asyncio.create_task(OPERATIONS["execute"](sprites(HangingTransport())))
        await asyncio.sleep(0.05)
        task.cancel()
        await task

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(scenario())


@pytest.mark.parametrize(
    "response",
    [
        ndjson(),
        ndjson({"type": "exec_status"}, {"type": "stdout", "data": "x"}),
        ndjson({"type": "exec"}),
        ndjson({"type": "exec", "exit_status": True}),
        # Output that cannot be read must not be dropped and reported as success.
        ndjson({"type": "stdout", "data": 5}, exec_event()),
        ndjson({"type": "stdout"}, exec_event()),
        ndjson(exec_event(stdout=["x"])),
        ndjson(exec_event(stdout="aGk=", encoding="base64")),
        ndjson({"type": "stderr", "data": "aGk=", "encoding": "base64"}, exec_event()),
        ndjson({"type": "error", "error": {"code": "vm_lost", "message": "secret"}}),
        httpx.Response(200, content=b"not json\n"),
        httpx.Response(200, content=b"[]\n"),
        httpx.Response(200, stream=Chunks(b"{", error=httpx.ReadError("secret"))),
        httpx.Response(204),
    ],
)
def test_sprites_command_without_final_result_is_an_unknown_outcome(
    response: httpx.Response,
) -> None:
    with pytest.raises(SandboxExecutionError) as captured:
        run_command(sprites(lambda _: response))
    assert captured.value.outcome_unknown
    assert "secret" not in str(captured.value)


@pytest.mark.parametrize("newline", [b"", b"\n"])
def test_sprites_oversized_event_is_rejected(
    monkeypatch: pytest.MonkeyPatch, newline: bytes
) -> None:
    monkeypatch.setattr(sprites_provider, "MAX_EVENT_BYTES", 100)
    line = json.dumps(exec_event(stdout="x" * 200)).encode() + newline
    with pytest.raises(SandboxExecutionError, match="too large"):
        run_command(sprites(lambda _: httpx.Response(200, content=line)))


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(201, content=b"not json"),
        httpx.Response(201, json={}),
        httpx.Response(201, json={**SPRITE, "name": "someone-else"}),
        httpx.Response(201, json={**SPRITE, "created_at": "yesterday"}),
        httpx.Response(202, json=SPRITE),
    ],
)
def test_sprites_unusable_create_response_is_an_unknown_outcome(
    response: httpx.Response,
) -> None:
    with pytest.raises(SandboxProviderError) as captured:
        asyncio.run(OPERATIONS["create"](sprites(lambda _: response)))
    assert captured.value.outcome_unknown


def test_sprites_never_exposes_sensitive_values(caplog: pytest.LogCaptureFixture) -> None:
    secrets = [TOKEN, "env-secret", "argv-secret", "output-secret"]
    leaking = {"error": {"code": "bad_request", "message": " ".join(secrets)}}
    command = SandboxCommand(
        argv=["run", "argv-secret"], environment={"API_KEY": "env-secret"}
    )

    def disconnect(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError(" ".join(secrets), request=request)

    handlers: list[Handler] = [
        lambda _: httpx.Response(400, json=leaking),
        lambda _: httpx.Response(500, text=" ".join(secrets)),
        lambda _: ndjson({"type": "error", **leaking}),
        lambda _: httpx.Response(200, text=" ".join(secrets)),
        disconnect,
    ]
    seen = ""
    with caplog.at_level(logging.DEBUG):
        for handler in handlers:
            provider = sprites(handler)
            seen += repr(provider)
            with pytest.raises(SandboxError) as captured:
                asyncio.run(provider.execute("forg-run-1", command))
            seen += "".join(traceback.format_exception(captured.value))
        result = asyncio.run(
            sprites(lambda _: ndjson(exec_event(stdout="output-secret"))).execute(
                "forg-run-1", command
            )
        )
    seen += repr(result) + caplog.text

    assert not [secret for secret in secrets if secret in seen]
    # The command model shows argv, so secrets belong in its environment.
    assert "env-secret" not in repr(command)


@pytest.mark.parametrize(
    "overrides",
    [
        {"api_token": "bad\ntoken"},
        {"api_token": "bad token"},
        {"api_base_url": "http://api.sprites.dev/v1"},
        {"region": "lhr"},
    ],
)
def test_sprites_refuses_unsafe_configuration(overrides: dict[str, str]) -> None:
    with pytest.raises(SandboxConfigurationError) as captured:
        sprites(refuse_request, **overrides)
    assert "bad" not in str(captured.value)


# --- Unknown outcomes --------------------------------------------------------


class HangingStream(httpx.AsyncByteStream):
    """Send some bytes, then stay silent past any deadline."""

    def __init__(self, *chunks: bytes) -> None:
        self.chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            yield chunk
        await asyncio.sleep(30)


OUTPUT = b'{"type":"stdout","data":"part"}\n{"type":"stderr","data":"warn"}\n'


@pytest.mark.parametrize(
    ("stream", "expected"),
    [
        (Chunks(b'{"name":', error=httpx.ReadError("private")), SandboxNetworkError),
        (Chunks(b'{"name":', error=httpx.ReadTimeout("private")), SandboxTimeoutError),
        (HangingStream(b'{"name":'), SandboxTimeoutError),
        (Chunks(b'{"name":'), SandboxProviderError),
    ],
    ids=["disconnected", "read-timeout", "deadline", "cut-short"],
)
def test_sprites_create_interrupted_while_reading_is_unknown_and_sent_once(
    stream: httpx.AsyncByteStream, expected: type[SandboxError]
) -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.method)
        return httpx.Response(201, stream=stream)

    provider = sprites(handler, request_timeout_seconds=0.2)
    with pytest.raises(expected) as captured:
        asyncio.run(OPERATIONS["create"](provider))

    assert captured.value.outcome_unknown
    assert requests == ["POST"]


def test_sprites_create_deadline_before_headers_is_unknown() -> None:
    provider = sprites(HangingTransport(), request_timeout_seconds=0.05)
    with pytest.raises(SandboxTimeoutError) as captured:
        asyncio.run(OPERATIONS["create"](provider))
    assert captured.value.outcome_unknown


@pytest.mark.parametrize(
    "stream",
    [
        Chunks(OUTPUT, error=httpx.ReadError("private")),
        Chunks(OUTPUT, error=httpx.ReadTimeout("private")),
        Chunks(OUTPUT, error=httpx.RemoteProtocolError("private")),
        HangingStream(OUTPUT),
        Chunks(OUTPUT),
        Chunks(OUTPUT, b"not json\n"),
        Chunks(OUTPUT, b'{"type":"exec"}\n'),
        Chunks(OUTPUT, b'{"type":"error","error":{"code":"vm_lost"}}\n'),
    ],
    ids=[
        "disconnected",
        "read-timeout",
        "protocol-error",
        "deadline",
        "ended",
        "malformed",
        "no-exit-status",
        "provider-error",
    ],
)
def test_sprites_command_interrupted_mid_stream_keeps_partial_output(
    stream: httpx.AsyncByteStream,
) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, stream=stream)

    provider = sprites(handler, request_timeout_seconds=0.2)
    with pytest.raises(SandboxExecutionError) as captured:
        run_command(provider, timeout_seconds=0.1)

    error = captured.value
    assert error.outcome_unknown
    assert (error.partial_stdout, error.partial_stderr) == ("part", "warn")
    assert not error.output_truncated
    # Output may hold secrets, so it stays out of anything that is usually logged.
    assert "part" not in str(error) + repr(error)
    assert calls == 1


def test_sprites_partial_output_of_failed_command_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sprites_provider, "MAX_OUTPUT_BYTES", 3)
    with pytest.raises(SandboxExecutionError) as captured:
        run_command(sprites(lambda _: httpx.Response(200, stream=Chunks(OUTPUT))))
    assert captured.value.partial_stdout == "par"
    assert captured.value.output_truncated


def test_sprites_final_output_is_bounded_even_if_the_server_exceeds_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sprites_provider, "MAX_OUTPUT_BYTES", 5)
    result = run_command(
        sprites(lambda _: ndjson(exec_event(stdout="ééé", stderr="fine")))
    )
    assert (result.stdout, result.stderr) == ("éé", "fine")
    assert result.output_truncated


def test_sprites_uses_streamed_output_when_the_final_event_omits_it() -> None:
    result = run_command(
        sprites(
            lambda _: ndjson(
                {"type": "stdout", "data": "streamed"}, exec_event(stderr="final")
            )
        )
    )
    assert (result.stdout, result.stderr) == ("streamed", "final")
    assert not result.output_truncated


@pytest.mark.parametrize(
    "operation", ["create", "get", "get_network_policy", "execute", "stop"]
)
def test_sprites_refuses_compressed_responses(operation: str) -> None:
    status = 201 if operation == "create" else 200

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Accept-Encoding"] == "identity"
        return httpx.Response(
            status,
            headers={"Content-Encoding": "gzip"},
            stream=Chunks(gzip.compress(b"x" * 1000)),
        )

    with pytest.raises((SandboxProviderError, SandboxExecutionError)) as captured:
        asyncio.run(OPERATIONS[operation](sprites(handler)))
    assert captured.value.outcome_unknown is (operation in MUTATING)


@pytest.mark.parametrize(
    "environment", [{"BAD-NAME": "env-secret"}, {"KEY": "env-secret\x00"}]
)
def test_rejected_command_does_not_repeat_its_environment(
    environment: dict[str, str],
) -> None:
    with pytest.raises(ValueError) as captured:
        SandboxCommand(argv=["true"], environment=environment)
    assert "env-secret" not in str(captured.value) + repr(captured.value)


# --- Fake provider ----------------------------------------------------------


def test_fake_lifecycle_is_deterministic() -> None:
    async def scenario() -> list[object]:
        provider = FakeSandboxProvider()
        first = await provider.create(SandboxCreateRequest(name="one"))
        second = await provider.create(SandboxCreateRequest(name="two"))
        seen: list[object] = [first, second, await provider.get(first.sandbox_id)]
        seen.append((await provider.stop(first.sandbox_id)).status)
        seen.append(await provider.get_status(first.sandbox_id))
        await provider.execute(first.sandbox_id, SandboxCommand(argv=["true"]))
        seen.append(await provider.get_status(first.sandbox_id))
        await provider.delete(first.sandbox_id)
        # A deleted name can be reused, but its identifier never is.
        seen.append(await provider.create(SandboxCreateRequest(name="one")))
        return seen

    seen = asyncio.run(scenario())

    assert seen == asyncio.run(scenario())
    assert [seen[0].sandbox_id, seen[1].sandbox_id, seen[6].sandbox_id] == [
        "fake-sandbox-1",
        "fake-sandbox-2",
        "fake-sandbox-3",
    ]
    assert seen[2] == seen[0]
    assert seen[3:6] == [
        SandboxStatus.STOPPED,
        SandboxStatus.STOPPED,
        SandboxStatus.RUNNING,
    ]


@pytest.mark.parametrize("operation", [name for name in OPERATIONS if name != "create"])
def test_fake_missing_sandbox_is_not_found(operation: str) -> None:
    with pytest.raises(SandboxNotFoundError):
        asyncio.run(OPERATIONS[operation](FakeSandboxProvider()))


def test_fake_rejects_duplicate_names_and_deletes_once() -> None:
    async def scenario() -> None:
        provider = FakeSandboxProvider()
        info = await provider.create(SandboxCreateRequest(name="one"))
        with pytest.raises(SandboxConflictError):
            await provider.create(SandboxCreateRequest(name="one"))
        await provider.delete(info.sandbox_id)
        with pytest.raises(SandboxNotFoundError):
            await provider.delete(info.sandbox_id)

    asyncio.run(scenario())


def test_fake_command_outcomes_are_configurable() -> None:
    async def scenario() -> list[Any]:
        provider = FakeSandboxProvider(command_timeout_seconds=45)
        info = await provider.create(SandboxCreateRequest(name="one"))
        provider.set_outcome(("pytest",), FakeCommandOutcome(exit_code=1, stderr="bad"))
        provider.queue_outcome(FakeCommandOutcome(timed_out=True, stdout="partial"))
        provider.queue_outcome(
            FakeCommandOutcome(error=SandboxErrorInfo(code="oom", message="No memory."))
        )
        pytest_command = SandboxCommand(argv=["pytest"])
        return [
            await provider.execute(info.sandbox_id, command)
            for command in (
                pytest_command,
                pytest_command,
                pytest_command,
                SandboxCommand(argv=["true"], timeout_seconds=5),
            )
        ]

    timeout, error, failure, success = asyncio.run(scenario())

    assert timeout.timed_out and timeout.exit_code is None
    assert timeout.stdout == "partial"
    assert error.error.code == "oom" and not error.succeeded
    assert failure.exit_code == 1 and failure.stderr == "bad"
    assert failure.timeout_seconds == 45
    assert success.succeeded and success.timeout_seconds == 5


def test_fake_simulates_provider_failures_once() -> None:
    async def scenario() -> None:
        provider = FakeSandboxProvider()
        provider.fail_next("create", SandboxNetworkError("down", outcome_unknown=True))
        with pytest.raises(SandboxNetworkError):
            await provider.create(SandboxCreateRequest(name="one"))
        info = await provider.create(SandboxCreateRequest(name="one"))
        assert info.sandbox_id == "fake-sandbox-1"
        with pytest.raises(ValueError):
            provider.fail_next("reboot", SandboxNetworkError("down"))

    asyncio.run(scenario())


def test_fake_simulates_policies_and_lost_responses() -> None:
    lost = SandboxTimeoutError("lost", outcome_unknown=True)
    allow = SandboxNetworkPolicy(rules=(SandboxDomainRule(domain="*", action="allow"),))

    async def scenario() -> None:
        provider = FakeSandboxProvider()
        provider.lose_response("create", lost)
        with pytest.raises(SandboxTimeoutError):
            await provider.create(SandboxCreateRequest(name="one"))
        info = await provider.get("fake-sandbox-1")  # It exists all the same.
        assert info.status is SandboxStatus.STOPPED
        assert (await provider.get_network_policy(info.sandbox_id)).rules == ()

        provider.fail_next("set_network_policy", SandboxNetworkError("down"))
        with pytest.raises(SandboxNetworkError):
            await provider.set_network_policy(info.sandbox_id, DENY_ALL_NETWORK_POLICY)
        assert (await provider.get_network_policy(info.sandbox_id)).rules == ()

        provider.lose_response("set_network_policy", lost)
        with pytest.raises(SandboxTimeoutError):
            await provider.set_network_policy(info.sandbox_id, DENY_ALL_NETWORK_POLICY)
        provider.report_policy(allow)
        assert await provider.get_network_policy(info.sandbox_id) == allow
        assert (
            await provider.get_network_policy(info.sandbox_id) == DENY_ALL_NETWORK_POLICY
        )
        with pytest.raises(SandboxInvalidRequestError):
            await provider.set_network_policy(
                info.sandbox_id, SandboxNetworkPolicy(rules=())
            )
        with pytest.raises(ValueError):
            provider.lose_response("create", SandboxNetworkError("refused"))
        with pytest.raises(ValueError):
            provider.hold_next("reboot")

    asyncio.run(scenario())


def test_fake_records_operations_without_sensitive_values() -> None:
    provider = FakeSandboxProvider()

    async def scenario() -> None:
        info = await provider.create(SandboxCreateRequest(name="one"))
        provider.queue_outcome(FakeCommandOutcome(stdout="output-secret"))
        await provider.execute(
            info.sandbox_id,
            SandboxCommand(
                argv=["deploy", "argv-secret"], environment={"KEY": "env-secret"}
            ),
        )
        with pytest.raises(SandboxInvalidRequestError):
            await provider.execute(
                info.sandbox_id, SandboxCommand(argv=["ls"], timeout_seconds=601)
            )

    asyncio.run(scenario())

    assert provider.operations[:2] == (
        FakeOperation("create", "one"),
        FakeOperation(
            "execute",
            "fake-sandbox-1",
            program="deploy",
            argument_count=1,
            environment_names=("KEY",),
            timeout_seconds=300.0,
        ),
    )
    assert len(provider.operations) == 3
    assert "secret" not in repr(provider.operations)
    assert "secret" not in repr(FakeCommandOutcome(stdout="secret", stderr="secret"))


# --- Factory ----------------------------------------------------------------


def configured(monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> Settings:
    for name in ("SPRITES_TOKEN", "FORG_SANDBOX_PROVIDER", "FORG_SPRITES_REGION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FORG_ENVIRONMENT", overrides.pop("environment", "development"))
    return Settings(
        _env_file=None,
        **{"FORG_SANDBOX_ENABLED": True, "SPRITES_ENABLED": True, **overrides},
    )


@pytest.mark.parametrize("environment", ["development", "test"])
def test_factory_selects_fake_only_when_named(
    monkeypatch: pytest.MonkeyPatch, environment: str
) -> None:
    settings = configured(
        monkeypatch, environment=environment, FORG_SANDBOX_PROVIDER="fake"
    )
    provider = create_sandbox_provider(settings)

    assert isinstance(provider, FakeSandboxProvider)
    assert provider.provider_id == "fake"


@pytest.mark.parametrize("environment", ["production", "Production", "staging", ""])
def test_factory_refuses_fake_outside_development(
    monkeypatch: pytest.MonkeyPatch, environment: str
) -> None:
    settings = configured(
        monkeypatch, environment=environment, FORG_SANDBOX_PROVIDER="fake"
    )
    with pytest.raises(SandboxConfigurationError, match="FORG_ENVIRONMENT"):
        create_sandbox_provider(settings)


@pytest.mark.parametrize(
    ("overrides", "expected", "message"),
    [
        ({}, SandboxUnavailableError, "SPRITES_TOKEN"),
        (
            {"SPRITES_TOKEN": TOKEN, "FORG_SPRITES_REGION": "lhr"},
            SandboxConfigurationError,
            "FORG_SPRITES_REGION",
        ),
        ({"FORG_SANDBOX_PROVIDER": "fakes"}, SandboxConfigurationError, "Unsupported"),
        (
            {"FORG_SANDBOX_PROVIDER": "fake", "FORG_SANDBOX_ENABLED": False},
            SandboxUnavailableError,
            "disabled",
        ),
    ],
)
def test_factory_never_falls_back_to_fake(
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, Any],
    expected: type[SandboxError],
    message: str,
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("The fake provider must not be constructed.")

    monkeypatch.setattr(FakeSandboxProvider, "__init__", refuse)

    with pytest.raises(expected, match=message):
        create_sandbox_provider(configured(monkeypatch, **overrides))


# --- Only FORG's own temporary Sprites ------------------------------------------------


def as_configured(handler: Callable[[httpx.Request], httpx.Response]) -> SpritesSandboxProvider:
    provider = create_sandbox_provider(
        Settings(
            _env_file=None, FORG_SANDBOX_ENABLED=True, SPRITES_ENABLED=True, SPRITES_TOKEN="synthetic"
        )
    )
    assert isinstance(provider, SpritesSandboxProvider)
    provider._transport = httpx.MockTransport(handler)
    return provider


def never(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"sent {request.method} {request.url.path}")


@pytest.mark.parametrize("operation", OPERATIONS)
def test_the_configured_provider_refuses_other_sprites_before_sending(operation: str) -> None:
    with pytest.raises(SandboxInvalidRequestError, match="temporary Sprites"):
        asyncio.run(OPERATIONS[operation](as_configured(never)))


@pytest.mark.parametrize(
    "name",
    ["forg-agent", "forg-app-prod", "my-first-sprite", "forg-task-0", "forg-task-agent",
     "forg-" + "a" * 31, "forg-task-" + "a" * 33, "forg-task-" + "g" * 32],
)
def test_no_permanent_sprite_can_be_stopped_deleted_or_used(name: str) -> None:
    provider = as_configured(never)
    for call in (
        lambda: provider.delete(name),
        lambda: provider.stop(name),
        lambda: provider.execute(name, SandboxCommand(argv=["true"])),
        lambda: provider.get_status(name),
        lambda: provider.create(SandboxCreateRequest(name=name)),
    ):
        with pytest.raises(SandboxInvalidRequestError):
            asyncio.run(call())


@pytest.mark.parametrize("name", ["forg-task-" + "0a" * 16, "forg-" + "0a" * 16])
def test_generated_names_can_be_deleted(name: str) -> None:
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(f"{request.method} {request.url.path}")
        return httpx.Response(204)

    asyncio.run(as_configured(handler).delete(name))
    assert sent == [f"DELETE /v1/sprites/{name}"]
