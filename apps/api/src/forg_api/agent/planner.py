import logging
import re
from typing import Any, Protocol

from forg_api.agent.models import TaskPlan
from forg_api.agent.providers.base import PlanningProvider

logger = logging.getLogger(__name__)

# The first request, and how often an unusable plan may be corrected.
MAX_PLANNING_ATTEMPTS = 3
MAX_SHOWN_PROBLEMS = 10
MAX_SHOWN_CHARACTERS = 400


class PlannerError(RuntimeError):
    """Base class for honest planning failures."""


class PlannerUnavailableError(PlannerError):
    """Raised when no provider credentials are configured."""


class PlannerAuthenticationError(PlannerError):
    pass


class PlannerRateLimitError(PlannerError):
    """A limit that passes by itself, after ``retry_after`` seconds if that is known."""

    def __init__(self, message: str, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class PlannerQuotaError(PlannerError):
    """The quota is used up. Only its owner, or the next day, changes that."""


class PlannerTransientError(PlannerError):
    """Raised when a temporary provider outage persists after retries."""


class PlannerInvalidRequestError(PlannerError):
    """Raised when the provider rejects the submitted request or configuration."""


class PlannerTimeoutError(PlannerError):
    pass


class PlannerProviderError(PlannerError):
    pass


class PlannerInvalidResponseError(PlannerError):
    """The plan cannot be used. ``problems`` tell the model what to correct."""

    def __init__(self, message: str, problems: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.problems = problems or (message,)


class Planner(Protocol):
    async def plan(
        self,
        task_description: str,
        repository_context: str | None = None,
    ) -> TaskPlan:
        """Return a validated plan grounded in the supplied untrusted inputs."""


def _names_file(context: str, path: str) -> bool:
    """Whether the context has exactly this path, not only as part of another one."""
    return bool(re.search(rf"(?<![\w./-]){re.escape(path)}(?![\w/-]|\.\w)", context))


def _shown(text: str) -> str:
    cut = text[:MAX_SHOWN_CHARACTERS]
    return repr(cut) + (" (cut off)" if len(text) > len(cut) else "")


class GroundedPlanner:
    """Accepts a plan only if it is grounded, and asks again if the model can correct it.

    A corrected plan must pass exactly the same checks. Nothing is repaired here.
    """

    def __init__(self, provider: "PlanningProvider") -> None:
        self.provider = provider

    async def plan(
        self,
        task_description: str,
        repository_context: str | None = None,
    ) -> TaskPlan:
        correction: dict[str, Any] = {}
        for attempt in range(1, MAX_PLANNING_ATTEMPTS + 1):
            try:
                plan = await self.provider.create_plan(
                    task_description, repository_context, **correction
                )
                self._validate_grounding(plan, task_description, repository_context)
                orders = [step.order for step in plan.implementation_steps]
                if orders != list(range(1, len(orders) + 1)):
                    raise PlannerInvalidResponseError(
                        "The generated plan steps were not in a valid ordered sequence."
                    )
                return plan
            except PlannerInvalidResponseError as error:
                # Every other failure, such as a timeout or a quota, ends planning at once.
                logger.warning(
                    "Plan %s of %s was refused: %s", attempt, MAX_PLANNING_ATTEMPTS, error
                )
                if attempt == MAX_PLANNING_ATTEMPTS:
                    raise
                correction = {"problems": error.problems[:MAX_SHOWN_PROBLEMS]}
        raise AssertionError("unreachable")

    @staticmethod
    def _validate_grounding(
        plan: TaskPlan,
        task_description: str,
        repository_context: str | None,
    ) -> None:
        unsupported = tuple(
            f"The evidence of the repository fact {_shown(fact.fact)} is not an exact excerpt "
            f"of repository_context: {_shown(fact.evidence)}"
            for fact in plan.repository_facts
            if not repository_context
            or not fact.evidence.strip()
            or fact.evidence not in repository_context
        )
        if unsupported:
            raise PlannerInvalidResponseError(
                "The plan included a repository fact without matching evidence.", unsupported
            )
        for file in plan.files_likely_affected:
            if file.basis == "proposed_new_file":
                if not file.reason.strip() or not file.evidence.strip():
                    raise PlannerInvalidResponseError(
                        "A proposed new file must include a reason and supporting rationale."
                    )
                continue

            if repository_context:
                grounded_in_repository = (
                    file.basis == "repository_context"
                    and bool(file.evidence.strip())
                    and file.evidence in repository_context
                    # The quote may come from inside the file, but the file must be named.
                    and _names_file(repository_context, file.path)
                )
                if not grounded_in_repository:
                    raise PlannerInvalidResponseError(
                        "Existing repository files must be grounded in supplied repository context; "
                        "mark additions as proposed_new_file.",
                        (
                            f"The file {_shown(file.path)} is not grounded in "
                            f"repository_context. Its basis is {file.basis} and its evidence "
                            f"is {_shown(file.evidence)}",
                        ),
                    )
                continue

            grounded_in_task = (
                file.basis == "task_description"
                and file.evidence in task_description
                and file.path in file.evidence
            )
            if not grounded_in_task:
                raise PlannerInvalidResponseError(
                    "Without repository context, files must be cited from the task or "
                    "identified as proposed_new_file."
                )
