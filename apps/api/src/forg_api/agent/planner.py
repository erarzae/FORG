from typing import Protocol

from forg_api.agent.models import TaskPlan
from forg_api.agent.providers.base import PlanningProvider


class PlannerError(RuntimeError):
    """Base class for honest planning failures."""


class PlannerUnavailableError(PlannerError):
    """Raised when no provider credentials are configured."""


class PlannerAuthenticationError(PlannerError):
    pass


class PlannerRateLimitError(PlannerError):
    pass


class PlannerQuotaError(PlannerError):
    pass


class PlannerTransientError(PlannerError):
    """Raised when a temporary provider outage persists after retries."""


class PlannerInvalidRequestError(PlannerError):
    """Raised when the provider rejects the submitted request or configuration."""


class PlannerTimeoutError(PlannerError):
    pass


class PlannerProviderError(PlannerError):
    pass


class PlannerInvalidResponseError(PlannerError):
    pass


class Planner(Protocol):
    async def plan(
        self,
        task_description: str,
        repository_context: str | None = None,
    ) -> TaskPlan:
        """Return a validated plan grounded in the supplied untrusted inputs."""


class GroundedPlanner:
    def __init__(self, provider: "PlanningProvider") -> None:
        self.provider = provider

    async def plan(
        self,
        task_description: str,
        repository_context: str | None = None,
    ) -> TaskPlan:
        plan = await self.provider.create_plan(task_description, repository_context)
        self._validate_grounding(plan, task_description, repository_context)
        orders = [step.order for step in plan.implementation_steps]
        if orders != list(range(1, len(orders) + 1)):
            raise PlannerInvalidResponseError(
                "The generated plan steps were not in a valid ordered sequence."
            )
        return plan

    @staticmethod
    def _validate_grounding(
        plan: TaskPlan,
        task_description: str,
        repository_context: str | None,
    ) -> None:
        for fact in plan.repository_facts:
            if not repository_context or fact.evidence not in repository_context:
                raise PlannerInvalidResponseError(
                    "The plan included a repository fact without matching evidence."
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
                    and file.evidence in repository_context
                    and file.path in file.evidence
                )
                if not grounded_in_repository:
                    raise PlannerInvalidResponseError(
                        "Existing repository files must be grounded in supplied repository context; "
                        "mark additions as proposed_new_file."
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
