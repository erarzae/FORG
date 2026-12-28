from datetime import datetime, timezone
from uuid import uuid4

from forg_api.agent.models import RetrievalStatus, Task, TaskCreate, TaskPlan
from forg_api.agent.state import TERMINAL_STATES, TaskStatus, can_transition
from forg_api.repository_inspection.models import RepositoryInspection
from forg_api.storage.execution_repository import ExecutionRepository
from forg_api.storage.task_repository import TaskRepository


class TaskNotFoundError(LookupError):
    pass


class InvalidTaskTransitionError(ValueError):
    pass


class TaskPlanNotFoundError(LookupError):
    pass


class ActiveTaskDeletionError(ValueError):
    pass


class TaskManager:
    def __init__(
        self,
        repository: TaskRepository,
        execution_repository: ExecutionRepository | None = None,
    ) -> None:
        self.repository = repository
        self.execution_repository = execution_repository

    def submit(self, request: TaskCreate) -> Task:
        now = datetime.now(timezone.utc)
        task = Task(
            id=str(uuid4()),
            description=request.description,
            status=TaskStatus.QUEUED,
            created_at=now,
            updated_at=now,
        )
        return self.repository.create(task)

    def get(self, task_id: str) -> Task:
        task = self.repository.get(task_id)
        if task is None:
            raise TaskNotFoundError(task_id)
        return task

    def list(self, limit: int = 100, offset: int = 0) -> tuple[list[Task], int]:
        return self.repository.list(limit=limit, offset=offset)

    def delete(self, task_id: str) -> None:
        result = self.repository.delete_terminal_task(
            task_id, tuple(status.value for status in TERMINAL_STATES)
        )
        if result is None:
            raise TaskNotFoundError(task_id)
        if not result:
            raise ActiveTaskDeletionError(
                "Active tasks cannot be deleted. Cancel the task first."
            )

    def clear_history(self) -> int:
        return self.repository.delete_terminal_tasks(
            tuple(status.value for status in TERMINAL_STATES)
        )

    def transition(
        self,
        task_id: str,
        target_status: TaskStatus,
        error: str | None = None,
    ) -> Task:
        task = self.get(task_id)
        if target_status is TaskStatus.COMPLETED:
            raise InvalidTaskTransitionError(
                "Completion is disabled until a real execution verifier is configured."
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
            if run is not None and run.state.value in {
                "succeeded",
                "failed",
                "cancelled",
                "cleanup_failed",
            }:
                # Terminal execution wins if it committed before cancellation.
                return task
        return self.transition(task_id, TaskStatus.CANCELLED)

    def save_plan(
        self,
        task_id: str,
        plan: TaskPlan,
        retrieval_status: RetrievalStatus | None = None,
    ) -> TaskPlan:
        self.get(task_id)
        changed = self.repository.save_plan(
            task_id,
            plan,
            updated_at=datetime.now(timezone.utc),
            retrieval_status=retrieval_status,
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
