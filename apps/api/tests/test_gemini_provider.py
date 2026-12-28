import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from google.genai import errors
from pydantic import SecretStr

from forg_api.agent.models import TaskPlan
from forg_api.agent.planner import (
    PlannerAuthenticationError,
    PlannerInvalidRequestError,
    PlannerInvalidResponseError,
    PlannerQuotaError,
    PlannerRateLimitError,
    PlannerTimeoutError,
    PlannerTransientError,
    PlannerUnavailableError,
)
from forg_api.agent.providers.factory import create_planning_provider
from forg_api.agent.providers.gemini_provider import GeminiPlanningProvider
from forg_api.agent.providers.openai_provider import OpenAIPlanningProvider
from forg_api.core.config import Settings


def valid_plan() -> TaskPlan:
    return TaskPlan.model_validate(
        {
            "summary": "Implement the requested change.",
            "requirements": ["Preserve current behavior."],
            "repository_facts": [],
            "assumptions": [],
            "files_likely_affected": [],
            "implementation_steps": [
                {"order": 1, "action": "Inspect relevant code."},
                {"order": 2, "action": "Implement and verify the change."},
            ],
            "potential_risks": [],
            "verification_strategy": ["Run targeted tests."],
            "clarifying_questions": [],
        }
    )


def make_client(*, parsed: object = None, text: str | None = None) -> SimpleNamespace:
    response = SimpleNamespace(parsed=parsed, text=text)
    generate = AsyncMock(return_value=response)
    aio = SimpleNamespace(
        models=SimpleNamespace(generate_content=generate),
        aclose=AsyncMock(),
    )
    return SimpleNamespace(aio=aio)


def api_error(code: int, status: str, message: str) -> errors.APIError:
    return errors.APIError(
        code=code,
        response_json={"error": {"message": message, "status": status}},
    )


def test_gemini_provider_initialization_uses_official_sdk_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = make_client(parsed=valid_plan())
    sdk_constructor = Mock(return_value=client)
    monkeypatch.setattr(
        "forg_api.agent.providers.gemini_provider.genai.Client", sdk_constructor
    )
    provider = GeminiPlanningProvider(
        api_key="fake-test-key",
        model="gemini-test-model",
    )

    assert provider.configured
    assert provider.model == "gemini-test-model"
    assert asyncio.run(provider.create_plan("Test SDK client")).summary
    sdk_constructor.assert_called_once_with(api_key="fake-test-key")
    client.aio.aclose.assert_awaited_once()


def test_gemini_provider_rejects_missing_api_key() -> None:
    provider = GeminiPlanningProvider(api_key=None, model="gemini-test-model")

    with pytest.raises(PlannerUnavailableError, match="GEMINI_API_KEY"):
        asyncio.run(provider.create_plan("Plan a change"))


def test_gemini_generate_content_returns_structured_plan() -> None:
    plan = valid_plan()
    client = make_client(parsed=plan)
    provider = GeminiPlanningProvider(
        api_key="fake-test-key",
        model="gemini-test-model",
        client=client,
    )

    result = asyncio.run(
        provider.create_plan("Improve a route", "Existing context snippet")
    )

    assert result == plan
    call = client.aio.models.generate_content.await_args.kwargs
    assert call["model"] == "gemini-test-model"
    assert call["config"].response_mime_type == "application/json"
    assert call["config"].response_schema is TaskPlan
    assert call["config"].system_instruction
    assert "Existing context snippet" in call["contents"]


@pytest.mark.parametrize(
    "response",
    [
        SimpleNamespace(parsed=None, text="not valid JSON"),
        SimpleNamespace(parsed={"summary": "incomplete"}, text=None),
    ],
)
def test_gemini_rejects_invalid_structured_response(response: SimpleNamespace) -> None:
    generate = AsyncMock(return_value=response)
    client = SimpleNamespace(
        aio=SimpleNamespace(
            models=SimpleNamespace(generate_content=generate),
            aclose=AsyncMock(),
        )
    )
    provider = GeminiPlanningProvider(
        api_key="fake-test-key", model="gemini-test-model", client=client
    )

    with pytest.raises(PlannerInvalidResponseError):
        asyncio.run(provider.create_plan("Plan a change"))


@pytest.mark.parametrize(
    ("code", "status_text", "message", "expected_error"),
    [
        (
            401,
            "UNAUTHENTICATED",
            "invalid API key fake-test-key",
            PlannerAuthenticationError,
        ),
        (429, "TOO_MANY_REQUESTS", "rate limit reached", PlannerRateLimitError),
        (429, "RESOURCE_EXHAUSTED", "project quota exceeded", PlannerQuotaError),
    ],
)
def test_gemini_provider_errors_are_safely_translated(
    code: int,
    status_text: str,
    message: str,
    expected_error: type[Exception],
) -> None:
    sdk_error = errors.APIError(
        code=code,
        response_json={"error": {"message": message, "status": status_text}},
    )
    generate = AsyncMock(side_effect=sdk_error)
    client = SimpleNamespace(
        aio=SimpleNamespace(
            models=SimpleNamespace(generate_content=generate),
            aclose=AsyncMock(),
        )
    )
    provider = GeminiPlanningProvider(
        api_key="fake-test-key", model="gemini-test-model", client=client
    )

    with pytest.raises(expected_error) as raised:
        asyncio.run(provider.create_plan("Plan a change"))
    assert "fake-test-key" not in str(raised.value)


def test_gemini_retries_temporary_503_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = make_client(parsed=valid_plan())
    client.aio.models.generate_content.side_effect = [
        api_error(503, "UNAVAILABLE", "high demand"),
        SimpleNamespace(parsed=valid_plan(), text=None),
    ]
    sleep = AsyncMock()
    monkeypatch.setattr("forg_api.agent.providers.gemini_provider.asyncio.sleep", sleep)
    monkeypatch.setattr(
        "forg_api.agent.providers.gemini_provider.random.uniform",
        lambda low, high: high,
    )
    provider = GeminiPlanningProvider(
        api_key="fake-test-key",
        model="gemini-test-model",
        client=client,
        retry_base_seconds=0.1,
    )

    result = asyncio.run(provider.create_plan("Plan a change"))

    assert result == valid_plan()
    assert client.aio.models.generate_content.await_count == 2
    sleep.assert_awaited_once_with(0.1)


def test_gemini_exhausted_503_has_safe_temporary_outage_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = make_client()
    client.aio.models.generate_content.side_effect = api_error(
        503, "UNAVAILABLE", "This model is experiencing high demand."
    )
    sleep = AsyncMock()
    monkeypatch.setattr("forg_api.agent.providers.gemini_provider.asyncio.sleep", sleep)
    monkeypatch.setattr(
        "forg_api.agent.providers.gemini_provider.random.uniform",
        lambda low, high: 0.0,
    )
    provider = GeminiPlanningProvider(
        api_key="fake-test-key",
        model="gemini-test-model",
        client=client,
    )

    with pytest.raises(PlannerTransientError, match="temporarily busy") as raised:
        asyncio.run(provider.create_plan("Plan a change"))

    assert client.aio.models.generate_content.await_count == 3
    assert sleep.await_count == 2
    assert "fake-test-key" not in str(raised.value)


def test_gemini_retries_429_and_preserves_rate_limit_category(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = make_client()
    client.aio.models.generate_content.side_effect = [
        api_error(429, "TOO_MANY_REQUESTS", "rate limit"),
        api_error(429, "TOO_MANY_REQUESTS", "rate limit"),
        api_error(429, "TOO_MANY_REQUESTS", "rate limit"),
    ]
    monkeypatch.setattr(
        "forg_api.agent.providers.gemini_provider.asyncio.sleep", AsyncMock()
    )
    monkeypatch.setattr(
        "forg_api.agent.providers.gemini_provider.random.uniform",
        lambda low, high: 0.0,
    )
    provider = GeminiPlanningProvider(
        api_key="fake-test-key", model="gemini-test-model", client=client
    )

    with pytest.raises(PlannerRateLimitError, match="rate limit") as raised:
        asyncio.run(provider.create_plan("Plan a change"))

    assert client.aio.models.generate_content.await_count == 3
    assert "fake-test-key" not in str(raised.value)


@pytest.mark.parametrize(
    ("code", "status", "message", "error_type"),
    [
        (401, "UNAUTHENTICATED", "bad key", PlannerAuthenticationError),
        (400, "INVALID_ARGUMENT", "malformed request", PlannerInvalidRequestError),
        (404, "NOT_FOUND", "model missing", PlannerInvalidRequestError),
    ],
)
def test_gemini_does_not_retry_non_retryable_api_errors(
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    status: str,
    message: str,
    error_type: type[Exception],
) -> None:
    client = make_client()
    client.aio.models.generate_content.side_effect = api_error(code, status, message)
    sleep = AsyncMock()
    monkeypatch.setattr("forg_api.agent.providers.gemini_provider.asyncio.sleep", sleep)
    provider = GeminiPlanningProvider(
        api_key="fake-test-key", model="gemini-test-model", client=client
    )

    with pytest.raises(error_type):
        asyncio.run(provider.create_plan("Plan a change"))

    assert client.aio.models.generate_content.await_count == 1
    sleep.assert_not_awaited()


def test_gemini_diagnostics_log_sanitized_provider_details(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sdk_error = errors.APIError(
        code=401,
        response_json={
            "error": {
                "message": "invalid API key fake-test-key",
                "status": "UNAUTHENTICATED",
            }
        },
    )
    client = make_client()
    client.aio.models.generate_content.side_effect = sdk_error
    provider = GeminiPlanningProvider(
        api_key="fake-test-key", model="gemini-test-model", client=client
    )

    with pytest.raises(PlannerAuthenticationError):
        asyncio.run(provider.create_plan("Plan a change"))

    assert "APIError" in caplog.text
    assert "401" in caplog.text
    assert "invalid API key [REDACTED]" in caplog.text
    assert "fake-test-key" not in caplog.text


def test_removed_model_diagnostic_is_logged_without_changing_provider_selection(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sdk_error = errors.APIError(
        code=404,
        response_json={
            "error": {
                "message": "models/gemini-test-model is no longer available.",
                "status": "NOT_FOUND",
            }
        },
    )
    client = make_client()
    client.aio.models.generate_content.side_effect = sdk_error
    provider = GeminiPlanningProvider(
        api_key="fake-test-key", model="gemini-test-model", client=client
    )

    with pytest.raises(PlannerInvalidRequestError):
        asyncio.run(provider.create_plan("Plan a change"))

    assert "code=404" in caplog.text
    assert "no longer available" in caplog.text
    assert "fake-test-key" not in caplog.text


def test_gemini_provider_timeout_is_translated() -> None:
    async def block_forever(**kwargs: object) -> None:
        await asyncio.sleep(0.05)

    generate = AsyncMock(side_effect=block_forever)
    client = SimpleNamespace(
        aio=SimpleNamespace(
            models=SimpleNamespace(generate_content=generate),
            aclose=AsyncMock(),
        )
    )
    provider = GeminiPlanningProvider(
        api_key="fake-test-key",
        model="gemini-test-model",
        client=client,
        timeout_seconds=0.001,
    )

    with pytest.raises(PlannerTimeoutError):
        asyncio.run(provider.create_plan("Plan a change"))


def test_provider_selection_defaults_to_gemini_and_has_no_fallback() -> None:
    default_settings = Settings(_env_file=None)
    selected = create_planning_provider(default_settings)
    assert isinstance(selected, GeminiPlanningProvider)
    assert selected.model == "gemini-3.5-flash-lite"
    assert not selected.configured
    with pytest.raises(PlannerUnavailableError, match="GEMINI_API_KEY"):
        asyncio.run(selected.create_plan("Plan without provider credentials"))

    openai_settings = Settings(
        _env_file=None,
        AI_PROVIDER="openai",
        OPENAI_API_KEY=SecretStr("openai-test-key"),
        OPENAI_MODEL="openai-test-model",
    )
    alternative = create_planning_provider(openai_settings)
    assert isinstance(alternative, OpenAIPlanningProvider)
    assert alternative.model == "openai-test-model"


def test_gemini_configuration_reads_backend_model_and_key() -> None:
    settings = Settings(
        _env_file=None,
        AI_PROVIDER="gemini",
        GEMINI_API_KEY="gemini-test-key",
        GEMINI_MODEL="gemini-config-test",
    )

    provider = create_planning_provider(settings)

    assert isinstance(provider, GeminiPlanningProvider)
    assert provider.configured
    assert provider.model == "gemini-config-test"
    assert settings.gemini_api_key == SecretStr("gemini-test-key")
