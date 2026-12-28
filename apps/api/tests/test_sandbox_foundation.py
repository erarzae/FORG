from collections.abc import Iterator
import socket

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from forg_api.api.v1 import dependencies
from forg_api.api.v1.dependencies import SandboxProviderDependency
from forg_api.core.config import Settings
from forg_api.execution.sandbox import (
    SandboxCommand,
    SandboxCommandResult,
    SandboxConfigurationError,
    SandboxCreateRequest,
    SandboxErrorInfo,
    SandboxInfo,
    SandboxProvider,
    SandboxStatus,
    SandboxUnavailableError,
    create_sandbox_provider,
)
from forg_api.execution.sandbox.sprites_provider import SpritesSandboxProvider

SANDBOX_VARIABLES = (
    "FLY_API_TOKEN",
    "SPRITES_TOKEN",
    "FORG_SANDBOX_ENABLED",
    "FORG_SANDBOX_PROVIDER",
    "FORG_SPRITES_API_BASE_URL",
    "FORG_SPRITES_API_VERSION",
    "FORG_SPRITES_REGION",
    "FORG_SPRITES_REQUEST_TIMEOUT_SECONDS",
    "FORG_SPRITES_COMMAND_TIMEOUT_SECONDS",
)


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in SANDBOX_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    dependencies._configured_sandbox_provider.cache_clear()
    yield
    dependencies._configured_sandbox_provider.cache_clear()


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("Sandbox foundation must not use the network.")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)


def enabled(**overrides: object) -> Settings:
    return settings(
        **{"FORG_SANDBOX_ENABLED": True, "SPRITES_TOKEN": "test-token", **overrides}
    )


def test_sandbox_configuration_defaults_are_disabled() -> None:
    value = settings()

    assert value.sandbox_enabled is False
    assert value.sandbox_provider == "sprites"
    assert value.sprites_api_token is None
    assert value.sprites_api_base_url == "https://api.sprites.dev/v1"
    assert value.sprites_api_version == "2026-12-01"
    assert value.sprites_request_timeout_seconds == 30.0
    assert value.sprites_command_timeout_seconds == 300.0
    assert value.sprites_region == "iad"


def test_sandbox_configuration_reads_backend_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FORG_SANDBOX_ENABLED", "true")
    monkeypatch.setenv("FORG_SANDBOX_PROVIDER", " Sprites ")
    monkeypatch.setenv("SPRITES_TOKEN", " env-token ")
    monkeypatch.setenv("FORG_SPRITES_API_BASE_URL", "https://sprites.example/v1/")

    value = settings()

    assert value.sandbox_enabled is True
    assert value.sandbox_provider == "sprites"
    assert value.sprites_api_token is not None
    assert value.sprites_api_token.get_secret_value() == "env-token"
    assert value.sprites_api_base_url == "https://sprites.example/v1"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("FORG_SANDBOX_ENABLED", "sometimes"),
        ("FORG_SPRITES_API_BASE_URL", ""),
        ("FORG_SPRITES_API_BASE_URL", "http://api.sprites.dev/v1"),
        ("FORG_SPRITES_API_BASE_URL", "https://"),
        ("FORG_SPRITES_API_BASE_URL", "https://user:pass@api.sprites.dev/v1"),
        ("FORG_SPRITES_API_BASE_URL", "https://api.sprites.dev/v1?debug=1"),
        ("FORG_SPRITES_API_VERSION", "latest"),
        ("FORG_SPRITES_REGION", "us east"),
        ("FORG_SPRITES_REQUEST_TIMEOUT_SECONDS", 0),
        ("FORG_SPRITES_REQUEST_TIMEOUT_SECONDS", 601),
        ("FORG_SPRITES_COMMAND_TIMEOUT_SECONDS", -1),
        ("FORG_SPRITES_COMMAND_TIMEOUT_SECONDS", 601),
        ("FORG_SPRITES_COMMAND_TIMEOUT_SECONDS", "nan"),
    ],
)
def test_invalid_sandbox_configuration_is_rejected(name: str, value: object) -> None:
    with pytest.raises(ValidationError):
        settings(**{name: value})


def test_sandbox_token_is_redacted() -> None:
    value = enabled(SPRITES_TOKEN="private-value")

    assert "private-value" not in repr(value)
    assert "private-value" not in value.model_dump_json()
    assert "private-value" not in repr(create_sandbox_provider(value))


def test_disabled_sandbox_creates_no_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("A disabled sandbox must not construct a provider.")

    monkeypatch.setattr(SpritesSandboxProvider, "__init__", refuse)

    with pytest.raises(SandboxUnavailableError, match="disabled"):
        create_sandbox_provider(enabled(FORG_SANDBOX_ENABLED=False))


@pytest.mark.parametrize("provider", ["docker", ""])
def test_unsupported_provider_is_a_configuration_error(provider: str) -> None:
    with pytest.raises(SandboxConfigurationError, match="FORG_SANDBOX_PROVIDER"):
        create_sandbox_provider(enabled(FORG_SANDBOX_PROVIDER=provider))


@pytest.mark.parametrize("token", [None, "", "   "])
def test_missing_sprites_token_is_reported(token: str | None) -> None:
    with pytest.raises(SandboxUnavailableError, match="SPRITES_TOKEN"):
        create_sandbox_provider(enabled(SPRITES_TOKEN=token))


def test_fly_api_token_is_not_used_as_sprites_credential() -> None:
    with pytest.raises(SandboxUnavailableError, match="SPRITES_TOKEN") as captured:
        create_sandbox_provider(enabled(SPRITES_TOKEN=None, FLY_API_TOKEN="fly-value"))
    assert "fly-value" not in str(captured.value)


def test_factory_selects_configured_sprites_without_network(no_network: None) -> None:
    provider = create_sandbox_provider(
        enabled(
            FORG_SPRITES_REQUEST_TIMEOUT_SECONDS=12,
            FORG_SPRITES_COMMAND_TIMEOUT_SECONDS=45,
        )
    )

    assert isinstance(provider, SpritesSandboxProvider)
    assert provider.provider_id == "sprites"
    assert provider.api_base_url == "https://api.sprites.dev/v1"
    assert provider.api_version == "2026-12-01"
    assert provider.region == "iad"
    assert provider.request_timeout_seconds == 12
    assert provider.command_timeout_seconds == 45


@pytest.mark.parametrize(
    "operation", ["create", "get", "get_status", "execute", "stop", "delete"]
)
def test_sprites_operations_fail_explicitly_without_network(
    operation: str, no_network: None
) -> None:
    provider: SandboxProvider = create_sandbox_provider(enabled())
    calls = {
        "create": lambda: provider.create(SandboxCreateRequest(name="forg-test")),
        "get": lambda: provider.get("sandbox-1"),
        "get_status": lambda: provider.get_status("sandbox-1"),
        "execute": lambda: provider.execute(
            "sandbox-1", SandboxCommand(argv=("pytest",))
        ),
        "stop": lambda: provider.stop("sandbox-1"),
        "delete": lambda: provider.delete("sandbox-1"),
    }

    # Drive the coroutine directly: an event loop opens its own sockets on Windows.
    with pytest.raises(SandboxUnavailableError, match=f"'{operation}' is not implemented"):
        calls[operation]().send(None)


def test_create_request_and_info_models() -> None:
    request = SandboxCreateRequest(name="forg-run-1", region="iad")
    info = SandboxInfo(
        sandbox_id="sandbox-1",
        provider="sprites",
        name=request.name,
        status="running",
        region=request.region,
        created_at="2026-12-28T12:00:00Z",
    )

    assert info.status is SandboxStatus.RUNNING
    assert info.error is None
    assert SandboxInfo.model_validate_json(info.model_dump_json()) == info
    with pytest.raises(ValidationError):
        SandboxInfo(sandbox_id="x", provider="sprites", name="x", status="warm")


@pytest.mark.parametrize("name", ["", "-lead", "trail-", "Upper", "a/b", "a" * 64])
def test_create_request_rejects_unsafe_names(name: str) -> None:
    with pytest.raises(ValidationError):
        SandboxCreateRequest(name=name)


def test_command_model_accepts_argv_and_hides_environment_values() -> None:
    command = SandboxCommand(
        argv=["pytest", "-q"],
        working_directory="/workspace/repo",
        environment={"API_KEY": "private-value"},
        timeout_seconds=30,
    )

    assert command.argv == ("pytest", "-q")
    assert "private-value" not in repr(command)
    assert SandboxCommand(argv=["ls"]).timeout_seconds is None


@pytest.mark.parametrize(
    "values",
    [
        {"argv": []},
        {"argv": [" "]},
        {"argv": "ls -la"},
        {"argv": ["ls", "a\x00b"]},
        {"argv": ["ls"], "working_directory": "relative"},
        {"argv": ["ls"], "working_directory": "/work/../etc"},
        {"argv": ["ls"], "environment": {"BAD-NAME": "x"}},
        {"argv": ["ls"], "environment": {"NAME": "a\x00b"}},
        {"argv": ["ls"], "timeout_seconds": 0},
        {"argv": ["ls"], "timeout_seconds": float("inf")},
        {"argv": ["ls"], "shell": True},
    ],
)
def test_command_model_rejects_invalid_input(values: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SandboxCommand(**values)


def result(**overrides: object) -> SandboxCommandResult:
    return SandboxCommandResult(
        **{
            "sandbox_id": "sandbox-1",
            "provider": "sprites",
            "timeout_seconds": 30,
            **overrides,
        }
    )


def test_command_result_distinguishes_success_failure_timeout_and_error() -> None:
    success = result(exit_code=0, stdout="private output", stderr="warning")
    failure = result(exit_code=2, stderr="failed")
    timeout = result(timed_out=True, stdout="partial")
    error = result(error=SandboxErrorInfo(code="exec_failed", message="Exec failed."))

    assert success.succeeded
    assert success.stdout == "private output"
    assert "private output" not in repr(success)
    assert not failure.succeeded and failure.exit_code == 2
    assert not timeout.succeeded and timeout.exit_code is None
    assert not error.succeeded and error.error is not None
    assert not result(exit_code=0, timed_out=True).succeeded


def test_command_result_requires_a_known_outcome() -> None:
    with pytest.raises(ValidationError, match="requires an exit code"):
        result()


def test_error_info_bounds_messages_and_codes() -> None:
    with pytest.raises(ValidationError):
        SandboxErrorInfo(code="Bad Code", message="x")
    with pytest.raises(ValidationError):
        SandboxErrorInfo(code="ok", message="x" * 501)


@pytest.mark.parametrize(
    ("configuration", "status_code", "expected"),
    [
        (settings, 503, "disabled"),
        (lambda: enabled(SPRITES_TOKEN=None), 503, "SPRITES_TOKEN"),
        (lambda: enabled(FORG_SANDBOX_PROVIDER="docker"), 503, "FORG_SANDBOX_PROVIDER"),
        (enabled, 200, "sprites"),
    ],
)
def test_fastapi_dependency_resolves_provider_or_safe_error(
    monkeypatch: pytest.MonkeyPatch, configuration, status_code: int, expected: str
) -> None:
    monkeypatch.setattr(dependencies, "get_settings", configuration)
    app = FastAPI()

    @app.get("/probe")
    def probe(provider: SandboxProviderDependency) -> dict[str, str]:
        return {"provider": provider.provider_id}

    response = TestClient(app).get("/probe")

    assert response.status_code == status_code
    assert expected in response.text
    assert "test-token" not in response.text


def test_fastapi_dependency_reuses_one_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dependencies, "get_settings", enabled)

    assert dependencies.get_sandbox_provider() is dependencies.get_sandbox_provider()


def test_no_public_sandbox_route_is_exposed() -> None:
    from forg_api.main import app

    assert not [path for path in app.openapi()["paths"] if "sandbox" in path]
