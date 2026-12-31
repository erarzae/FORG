import asyncio
import logging

from forg_api.agent.models import (
    BulkDeleteResult,
    PlanningContext,
    RetrievedSource,
    Task,
    TaskCreate,
    TaskPlanResponse,
)
from forg_api.agent.planner import Planner, PlannerError, PlannerUnavailableError
from forg_api.agent.state import TaskStatus
from forg_api.agent.task_manager import (
    InvalidTaskTransitionError,
    TaskManager,
    TaskNotFoundError,
)
from forg_api.repositories.workspaces import (
    SnapshotUnavailableError,
    SnapshotWorkspace,
    TaskWorkspaceResolver,
)
from forg_api.repository_inspection.models import RepositoryInspection
from forg_api.repository_inspection.service import RepositoryInspectionService
from forg_api.repository_retrieval.service import RepositoryRetrievalService

logger = logging.getLogger(__name__)

PLANNING_STOPPED = "Planning stopped unexpectedly. Create the task again to plan it."


class AgentOrchestrator:
    """Coordinates task records; it intentionally does not execute queued work."""

    def __init__(
        self,
        task_manager: TaskManager,
        planner: Planner | None = None,
        retriever: RepositoryRetrievalService | None = None,
        workspaces: TaskWorkspaceResolver | None = None,
    ) -> None:
        self.task_manager = task_manager
        self.planner = planner
        self.retriever = retriever
        self.workspaces = workspaces

    def submit(self, request: TaskCreate, owner_id: str | None = None) -> Task:
        return self.task_manager.submit(request, owner_id)

    def get(self, task_id: str) -> Task:
        return self.task_manager.get(task_id)

    def list(
        self, limit: int = 100, offset: int = 0, owner_id: str | None = None
    ) -> tuple[list[Task], int]:
        return self.task_manager.list(limit=limit, offset=offset, owner_id=owner_id)

    def cancel(self, task_id: str) -> Task:
        return self.task_manager.cancel(task_id)

    def delete(self, task_id: str, owner_id: str | None = None) -> None:
        self.task_manager.delete(task_id, owner_id)

    def delete_many(
        self, task_ids: list[str], owner_id: str | None = None
    ) -> BulkDeleteResult:
        return self.task_manager.delete_many(task_ids, owner_id)

    def clear_history(self, owner_id: str | None = None) -> int:
        return self.task_manager.clear_history(owner_id)

    def attach_repository_inspection(
        self, task_id: str, inspection: RepositoryInspection
    ) -> RepositoryInspection:
        return self.task_manager.save_repository_inspection(task_id, inspection)

    def get_repository_inspection(
        self, task_id: str
    ) -> RepositoryInspection | None:
        return self.task_manager.get_repository_inspection(task_id)

    def describes_attached_repository(
        self, task_id: str, repository_id: str | None
    ) -> bool:
        """Whether a saved record is about the task's current repository.

        Records made before a repository was attached, or about a replaced one, are not.
        Tasks without an attached repository have nothing to compare with.
        """
        if self.workspaces is None:
            return True
        attached = self.workspaces.attached_identity(task_id)
        return attached is None or attached == repository_id

    async def plan_task(
        self,
        task_id: str,
        repository_context: str | None = None,
    ) -> TaskPlanResponse:
        task = self.task_manager.get(task_id)
        if self.planner is None:
            raise PlannerUnavailableError("No planning provider is configured.")

        retriever = self.retriever
        workspace = None
        if self.workspaces is not None:
            # Verify first: a task whose repository is unusable stays queued.
            workspace = await asyncio.to_thread(self.workspaces.resolve, task_id)
            if retriever is not None:
                retriever = retriever.for_workspace(
                    workspace, self.workspaces.owner(task_id)
                )

        # The compare-and-swap transition claims this task before any network call.
        self.task_manager.transition(task_id, TaskStatus.ANALYZING)
        self.task_manager.transition(task_id, TaskStatus.PLANNING)

        try:
            if self.workspaces is not None and self.workspaces.identity(task_id) != (
                workspace.repository_id if workspace is not None else None
            ):
                # It changed after being verified; from here on it no longer can.
                raise SnapshotUnavailableError
            inspection = self.task_manager.get_repository_inspection(task_id)
            if (
                inspection is not None
                and isinstance(workspace, SnapshotWorkspace)
                and inspection.repository_id != workspace.repository_id
            ):
                # It describes whatever was configured before the repository was attached.
                inspection = None
            if isinstance(workspace, SnapshotWorkspace) and (
                inspection is None or inspection.profile is None
            ):
                inspection = await asyncio.to_thread(
                    RepositoryInspectionService(workspace).inspect
                )
                self.task_manager.save_repository_inspection(task_id, inspection)
            fallback_context = repository_context or (
                inspection.to_planner_context() if inspection is not None else None
            )
            retrieval_status = "disabled"
            verified_context: str | None = None
            context = PlanningContext()
            if retriever is not None:
                try:
                    retrieval = await asyncio.to_thread(
                        retriever.retrieve, task.description
                    )
                    retrieval_status = retrieval.status
                    if retrieval.status == "successful":
                        verified_context = retrieval.context
                        context.sources = [
                            RetrievedSource.model_validate(
                                item.model_dump(exclude={"document_id", "content"})
                            )
                            for item in retrieval.evidence
                        ]
                    elif retrieval.status != "disabled":
                        context.retrieval_message = retrieval.message
                except Exception as error:
                    # Retrieval is optional; provider/configuration details stay private.
                    logger.error("Retrieval stopped unexpectedly (%s).", type(error).__name__)
                    retrieval_status = "unavailable"
                    context.retrieval_message = "Retrieval stopped unexpectedly."
            self.task_manager.save_retrieval_status(task_id, retrieval_status)
            planner_context = fallback_context
            fallback_supplied = bool(fallback_context)
            if verified_context:
                planner_context = verified_context
                if fallback_context:
                    available_bytes = max(
                        0, 50_000 - len(verified_context.encode("utf-8")) - 48
                    )
                    fallback_bytes = fallback_context.encode("utf-8")[:available_bytes]
                    fallback_safe = fallback_bytes.decode("utf-8", errors="ignore")
                    fallback_supplied = bool(fallback_safe)
                    if fallback_safe:
                        planner_context += (
                            "\n\nAdditional caller/inspection context (untrusted):\n"
                            + fallback_safe
                        )
            context.caller_context_supplied = fallback_supplied and bool(
                repository_context
            )
            context.inspection_supplied = (
                fallback_supplied and not context.caller_context_supplied
            )
            plan = await self.planner.plan(task.description, planner_context)
            saved_plan = self.task_manager.save_plan(
                task_id, plan, retrieval_status=retrieval_status, context=context
            )
        except (PlannerError, SnapshotUnavailableError) as error:
            self._mark_planning_failure(task_id, str(error))
            raise
        except BaseException as error:
            # Also when the process is stopping. Without this, the task would say that it is
            # being planned forever.
            if not isinstance(error, InvalidTaskTransitionError):
                logger.error("Planning stopped unexpectedly (%s).", type(error).__name__)
            self._mark_planning_failure(task_id, PLANNING_STOPPED)
            raise

        return TaskPlanResponse(
            task_id=task.id,
            status=TaskStatus.PLANNING,
            plan=saved_plan,
            retrieval_status=retrieval_status,
            context=context,
        )

    def get_plan(self, task_id: str) -> TaskPlanResponse:
        task = self.task_manager.get(task_id)
        return TaskPlanResponse(
            task_id=task_id,
            status=task.status,
            plan=self.task_manager.get_plan(task_id),
            retrieval_status=task.retrieval_status,
            context=self.task_manager.get_planning_context(task_id),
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
