import json
from collections.abc import Sequence
from typing import Any

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    AuthenticationError,
    OpenAIError,
    RateLimitError,
)
from pydantic import ValidationError

from forg_api.agent.models import TaskPlan
from forg_api.agent.planner import (
    PlannerAuthenticationError,
    PlannerInvalidResponseError,
    PlannerProviderError,
    PlannerRateLimitError,
    PlannerTimeoutError,
    PlannerUnavailableError,
)
from forg_api.agent.prompts import PLANNING_SYSTEM_INSTRUCTIONS


class OpenAIPlanningProvider:
    """OpenAI Responses API adapter; its key is backend-only and never logged."""

    def __init__(
        self,
        api_key: str | None,
        model: str,
        client: Any | None = None,
        timeout_seconds: float = 45.0,
    ) -> None:
        self.model = model
        self._api_key = api_key
        self._client = client
        self._timeout_seconds = timeout_seconds

    @property
    def configured(self) -> bool:
        return bool(self._api_key) or self._client is not None

    async def create_plan(
        self,
        task_description: str,
        repository_context: str | None = None,
        problems: Sequence[str] = (),
    ) -> TaskPlan:
        if not self.configured:
            raise PlannerUnavailableError(
                "OpenAI planning is not configured. Set OPENAI_API_KEY on the backend."
            )

        input_payload: dict[str, Any] = {
            "task_description": task_description,
            "repository_context": repository_context,
        }
        if problems:
            input_payload["previous_plan_refused_because"] = list(problems)
        if self._client is not None:
            return await self._parse_response(self._client, input_payload)

        async with AsyncOpenAI(
            api_key=self._api_key,
            timeout=self._timeout_seconds,
            max_retries=1,
        ) as client:
            return await self._parse_response(client, input_payload)

    async def _parse_response(self, client: Any, input_payload: dict[str, Any]) -> TaskPlan:
        try:
            response = await client.responses.parse(
                model=self.model,
                instructions=PLANNING_SYSTEM_INSTRUCTIONS,
                input=json.dumps(input_payload, ensure_ascii=False),
                text_format=TaskPlan,
                max_output_tokens=6_000,
            )
        except AuthenticationError:
            raise PlannerAuthenticationError(
                "OpenAI authentication failed. Check the backend API key."
            ) from None
        except RateLimitError:
            raise PlannerRateLimitError(
                "OpenAI rate limit reached. Try planning again later."
            ) from None
        except APITimeoutError:
            raise PlannerTimeoutError("The OpenAI planning request timed out.") from None
        except APIConnectionError:
            raise PlannerProviderError(
                "The FORG API could not connect to OpenAI."
            ) from None
        except APIStatusError as error:
            raise PlannerProviderError(
                f"OpenAI rejected the planning request (HTTP {error.status_code})."
            ) from None
        except ValidationError:
            raise PlannerInvalidResponseError(
                "OpenAI returned a plan that did not match the required structure."
            ) from None
        except OpenAIError:
            raise PlannerProviderError("The OpenAI planning request failed.") from None

        plan = getattr(response, "output_parsed", None)
        if not isinstance(plan, TaskPlan):
            raise PlannerInvalidResponseError(
                "OpenAI did not return a valid structured task plan."
            )
        return plan
