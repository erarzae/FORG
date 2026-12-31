from collections.abc import Sequence
from typing import Protocol

from forg_api.agent.models import TaskPlan


class PlanningProvider(Protocol):
    async def create_plan(
        self,
        task_description: str,
        repository_context: str | None = None,
        problems: Sequence[str] = (),
    ) -> TaskPlan:
        """Create a structured plan without performing implementation work.

        ``problems`` say why the previous plan for the same request was refused.
        """
