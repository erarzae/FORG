from datetime import datetime, timezone
from uuid import uuid4

from forg_api.agent.models import (
    BulkDeleteResult,
    KeptTask,
    PlanningContext,
    RetrievalStatus,
    Task,
    TaskCreate,
    TaskPlan,
)
from forg_api.agent.state import TaskStatus, can_transition
from forg_api.execution.models import ExecutionKind
from forg_api.repository_inspection.models import RepositoryInspection
from forg_api.storage.execution_repository import ExecutionRepository
from forg_api.storage.task_repository import TaskDeletion, TaskRepository


class TaskNotFoundError(LookupError):
    pass


class InvalidTaskTransitionError(ValueError):
    pass


class TaskPlanNotFoundError(LookupError):
    pass


class ActiveTaskDeletionError(ValueError):
    pass


_KEPT_REASONS = {
    TaskDeletion.NOT_FOUND: "Task not found.",
    TaskDeletion.EXECUTING: (
        "Active tasks cannot be deleted. Cancel this task and wait for its execution to stop."
    ),
    TaskDeletion.PLANNING: (
        "Active tasks cannot be deleted. Wait for planning to finish, or cancel the task first."
    ),
    TaskDeletion.INDEXING: (
        "Active tasks cannot be deleted. Wait for repository indexing to finish."
    ),
}


class TaskManager:
    def __init__(
        self,
        repository: TaskRepository,
        execution_repository: ExecutionRepository | None = None,
    ) -> None:
        self.repository = repository
        self.execution_repository = execution_repository

    def submit(self, request: TaskCreate, owner_id: str | None = None) -> Task:
        now = datetime.now(timezone.utc)
        task = Task(
            id=str(uuid4()),
            description=request.description,
            status=TaskStatus.QUEUED,
            created_at=now,
            updated_at=now,
            repository_id=request.repository_id,
        )
        return self.repository.create(task, owner_id)

    def get(self, task_id: str) -> Task:
        task = self.repository.get(task_id)
        if task is None:
            raise TaskNotFoundError(task_id)
        return task

    def list(
        self, limit: int = 100, offset: int = 0, owner_id: str | None = None
    ) -> tuple[list[Task], int]:
        return self.repository.list(limit=limit, offset=offset, owner_id=owner_id)

    def delete(self, task_id: str, owner_id: str | None = None) -> None:
        outcome = self.repository.delete([task_id], owner_id)[task_id]
        if outcome is TaskDeletion.NOT_FOUND:
            raise TaskNotFoundError(task_id)
        if outcome is not TaskDeletion.DELETED:
            raise ActiveTaskDeletionError(_KEPT_REASONS[outcome])

    def delete_many(
        self, task_ids: list[str], owner_id: str | None = None
    ) -> BulkDeleteResult:
        """Delete the tasks that can be deleted; one that cannot does not stop the rest."""
        outcomes = self.repository.delete(task_ids, owner_id)
        return BulkDeleteResult(
            deleted=[
                task_id
                for task_id, outcome in outcomes.items()
                if outcome is TaskDeletion.DELETED
            ],
            kept=[
                KeptTask(task_id=task_id, reason=_KEPT_REASONS[outcome])
                for task_id, outcome in outcomes.items()
                if outcome is not TaskDeletion.DELETED
            ],
        )

    def clear_history(self, owner_id: str | None = None) -> int:
        return self.repository.delete_terminal_tasks(owner_id)

    def transition(
        self,
        task_id: str,
        target_status: TaskStatus,
        error: str | None = None,
    ) -> Task:
        task = self.get(task_id)
        if target_status is TaskStatus.COMPLETED:
            raise InvalidTaskTransitionError(
                "Completion is disabled here: only FORG's verifier completes a task, when an "
                "execution of it succeeds."
            )
        if not can_transition(task.status, target_status):
            raise InvalidTaskTransitionError(
                f"Cannot transition task from '{task.status.value}' "
                f"to '{target_status.value}'."
            )

        changed = self.repository.transition(
            task_id=task_id,
            expected_status=task.status,
            target_status=target_status,
            updated_at=datetime.now(timezone.utc),
            error=error,
        )
        if not changed:
            raise InvalidTaskTransitionError(
                "Task state changed concurrently; retrieve it and retry."
            )
        return self.get(task_id)

    def cancel(self, task_id: str) -> Task:
        task = self.get(task_id)
        if task.status is TaskStatus.CANCELLED:
            return task
        if self.execution_repository is not None:
            run = self.execution_repository.request_task_cancellation(task_id)
            # A check, or changes that wait for a review, decide nothing about the task.
            if (
                run is not None
                and run.kind is ExecutionKind.TASK_COMMANDS
                and run.state.value
                in {
                    "succeeded",
                    "failed",
                    "cancelled",
                    "cleanup_failed",
                }
            ):
                # Terminal execution wins if it committed before cancellation.
                return task
        while True:
            try:
                return self.transition(task_id, TaskStatus.CANCELLED)
            except InvalidTaskTransitionError:
                # A worker may have moved the task on in between. It cannot do so for long.
                before, task = task, self.get(task_id)
                if task.status is TaskStatus.CANCELLED:
                    return task
                if task.status is before.status:
                    raise

    def save_plan(
        self,
        task_id: str,
        plan: TaskPlan,
        retrieval_status: RetrievalStatus | None = None,
        context: PlanningContext | None = None,
    ) -> TaskPlan:
        self.get(task_id)
        changed = self.repository.save_plan(
            task_id,
            plan,
            updated_at=datetime.now(timezone.utc),
            retrieval_status=retrieval_status,
            context=context,
        )
        if not changed:
            raise InvalidTaskTransitionError(
                "Task is no longer planning; the plan was not saved."
            )
        return plan

    def save_retrieval_status(
        self, task_id: str, retrieval_status: RetrievalStatus
    ) -> None:
        self.get(task_id)
        if not self.repository.save_retrieval_status(task_id, retrieval_status):
            raise TaskNotFoundError(task_id)

    def get_plan(self, task_id: str) -> TaskPlan:
        self.get(task_id)
        plan = self.repository.get_plan(task_id)
        if plan is None:
            raise TaskPlanNotFoundError(task_id)
        return plan

    def get_planning_context(self, task_id: str) -> PlanningContext | None:
        return self.repository.get_planning_context(task_id)

    def save_repository_inspection(
        self, task_id: str, inspection: RepositoryInspection
    ) -> RepositoryInspection:
        self.get(task_id)
        if not self.repository.save_repository_inspection(task_id, inspection):
            raise TaskNotFoundError(task_id)
        return inspection

    def get_repository_inspection(
        self, task_id: str
    ) -> RepositoryInspection | None:
        self.get(task_id)
        return self.repository.get_repository_inspection(task_id)
