import asyncio

from forg_api.agent.models import Task, TaskCreate, TaskPlanResponse
from forg_api.agent.planner import Planner, PlannerError, PlannerUnavailableError
from forg_api.agent.state import TaskStatus
from forg_api.agent.task_manager import (
    InvalidTaskTransitionError,
    TaskManager,
    TaskNotFoundError,
)
from forg_api.repository_inspection.models import RepositoryInspection
from forg_api.repository_retrieval.service import RepositoryRetrievalService


class AgentOrchestrator:
    """Coordinates task records; it intentionally does not execute queued work."""

    def __init__(
        self,
        task_manager: TaskManager,
        planner: Planner | None = None,
        retriever: RepositoryRetrievalService | None = None,
    ) -> None:
        self.task_manager = task_manager
        self.planner = planner
        self.retriever = retriever

    def submit(self, request: TaskCreate) -> Task:
        return self.task_manager.submit(request)

    def get(self, task_id: str) -> Task:
        return self.task_manager.get(task_id)

    def list(self, limit: int = 100, offset: int = 0) -> tuple[list[Task], int]:
        return self.task_manager.list(limit=limit, offset=offset)

    def cancel(self, task_id: str) -> Task:
        return self.task_manager.cancel(task_id)

    def delete(self, task_id: str) -> None:
        self.task_manager.delete(task_id)

    def clear_history(self) -> int:
        return self.task_manager.clear_history()

    def attach_repository_inspection(
        self, task_id: str, inspection: RepositoryInspection
    ) -> RepositoryInspection:
        return self.task_manager.save_repository_inspection(task_id, inspection)

    def get_repository_inspection(
        self, task_id: str
    ) -> RepositoryInspection | None:
        return self.task_manager.get_repository_inspection(task_id)

    async def plan_task(
        self,
        task_id: str,
        repository_context: str | None = None,
    ) -> TaskPlanResponse:
        task = self.task_manager.get(task_id)
        if self.planner is None:
            raise PlannerUnavailableError("No planning provider is configured.")

        # The compare-and-swap transition claims this task before any network call.
        self.task_manager.transition(task_id, TaskStatus.ANALYZING)
        self.task_manager.transition(task_id, TaskStatus.PLANNING)

        try:
            inspection = self.task_manager.get_repository_inspection(task_id)
            fallback_context = repository_context or (
                inspection.to_planner_context() if inspection is not None else None
            )
            retrieval_status = "disabled"
            verified_context: str | None = None
            if self.retriever is not None:
                try:
                    retrieval = await asyncio.to_thread(
                        self.retriever.retrieve, task.description
                    )
                    retrieval_status = retrieval.status
                    if retrieval.status == "successful":
                        verified_context = retrieval.context
                except Exception:
                    # Retrieval is optional; provider/configuration details stay private.
                    retrieval_status = "unavailable"
            self.task_manager.save_retrieval_status(task_id, retrieval_status)
            planner_context = fallback_context
            if verified_context:
                planner_context = verified_context
                if fallback_context:
                    available_bytes = max(
                        0, 50_000 - len(verified_context.encode("utf-8")) - 48
                    )
                    fallback_bytes = fallback_context.encode("utf-8")[:available_bytes]
                    fallback_safe = fallback_bytes.decode("utf-8", errors="ignore")
                    if fallback_safe:
                        planner_context += (
                            "\n\nAdditional caller/inspection context (untrusted):\n"
                            + fallback_safe
                        )
            plan = await self.planner.plan(task.description, planner_context)
            saved_plan = self.task_manager.save_plan(
                task_id, plan, retrieval_status=retrieval_status
            )
        except PlannerError as error:
            self._mark_planning_failure(task_id, str(error))
            raise

        return TaskPlanResponse(
            task_id=task.id,
            status=TaskStatus.PLANNING,
            plan=saved_plan,
            retrieval_status=retrieval_status,
        )

    def get_plan(self, task_id: str) -> TaskPlanResponse:
        task = self.task_manager.get(task_id)
        return TaskPlanResponse(
            task_id=task_id,
            status=task.status,
            plan=self.task_manager.get_plan(task_id),
            retrieval_status=task.retrieval_status,
        )

    def _mark_planning_failure(self, task_id: str, error: str) -> None:
        try:
            task = self.task_manager.get(task_id)
            if task.status in {TaskStatus.ANALYZING, TaskStatus.PLANNING}:
                self.task_manager.transition(task_id, TaskStatus.FAILED, error=error)
        except (TaskNotFoundError, InvalidTaskTransitionError):
            # A concurrent cancellation or state change wins over the planner result.
            return

    def transition(
        self,
        task_id: str,
        target: TaskStatus,
        error: str | None = None,
    ) -> Task:
        """Explicit internal lifecycle seam for a future real worker."""
        return self.task_manager.transition(task_id, target, error)
