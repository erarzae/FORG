import json
from datetime import datetime, timedelta, timezone
from enum import Enum, auto
import sqlite3

from forg_api.agent.models import PlanningContext, RetrievalStatus, Task, TaskPlan
from forg_api.agent.state import TERMINAL_STATES, TaskStatus
from forg_api.execution.models import ExecutionState
from forg_api.execution.state import TERMINAL_EXECUTION_STATES
from forg_api.repository_inspection.models import RepositoryInspection
from forg_api.storage.database import Database, connection_scope
from forg_api.storage.repository_repository import (
    RepositoryNotFoundError,
    RepositoryNotValidatedError,
)

# The kind of an operation slot that names a task whose plan is being made right now.
PLANNING_LEASE = "planning_task"
PLANNING_INTERRUPTED = (
    "Planning was interrupted, for example by a restart. Create the task again to plan it."
)

_ACTIVE_EXECUTION_STATES = tuple(
    state.value for state in ExecutionState if state not in TERMINAL_EXECUTION_STATES
)
# An execution that a worker holds, or that one may still pick up and run. Once it or its
# task is cancelled, an execution that no worker holds never runs, so it must not block
# deletion forever; the sandbox ledger outlives the task and still removes its sandbox.
_ACTIVE_EXECUTION = f"""EXISTS (
    SELECT 1 FROM task_execution_runs
    WHERE task_id = tasks.id
        AND state IN ({", ".join("?" for _ in _ACTIVE_EXECUTION_STATES)})
        AND (
            lease_expires_at > ?
            OR (
                state != 'cancelling'
                AND tasks.status != 'cancelled'
            )
        )
)"""


class TaskDeletion(Enum):
    DELETED = auto()
    NOT_FOUND = auto()
    EXECUTING = auto()
    PLANNING = auto()
    INDEXING = auto()


def _deletion_outcome(row: sqlite3.Row | None) -> TaskDeletion:
    if row is None:
        return TaskDeletion.NOT_FOUND
    status = TaskStatus(row["status"])
    if row["executing"] or status in {TaskStatus.EXECUTING, TaskStatus.TESTING}:
        return TaskDeletion.EXECUTING
    if status in TERMINAL_STATES:
        return TaskDeletion.DELETED
    if status is TaskStatus.ANALYZING or (
        # A planned task keeps this status; without a plan, the planner is still working.
        status is TaskStatus.PLANNING and not row["planned"]
    ):
        return TaskDeletion.PLANNING
    return TaskDeletion.INDEXING if row["indexing"] else TaskDeletion.DELETED


class TaskRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    # Every owner_id below defaults to records without an owner, never to all of them.

    def create(self, task: Task, owner_id: str | None = None) -> Task:
        """Store a task, together with the repository snapshot it names."""
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            digest = None
            if task.repository_id is not None:
                snapshot = connection.execute(
                    "SELECT snapshot_digest, validation_status FROM repositories "
                    "WHERE id = ? AND owner_user_id IS ? AND deletion_requested_at IS NULL",
                    (task.repository_id, owner_id),
                ).fetchone()
                if snapshot is None:
                    raise RepositoryNotFoundError(task.repository_id)
                if snapshot["validation_status"] != "validated":
                    raise RepositoryNotValidatedError(
                        "Repository snapshot is not validated."
                    )
                digest = snapshot["snapshot_digest"]
            task = task.model_copy(update={"repository_snapshot_digest": digest})
            connection.execute(
                """
                INSERT INTO tasks (
                    id, description, status, created_at, updated_at, error, owner_user_id,
                    repository_id, repository_snapshot_digest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task.id,
                    task.description,
                    task.status.value,
                    task.created_at.isoformat(),
                    task.updated_at.isoformat(),
                    task.error,
                    owner_id,
                    task.repository_id,
                    digest,
                ),
            )
        return task

    def get(self, task_id: str) -> Task | None:
        with connection_scope(self.database) as connection:
            row = connection.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        return Task.model_validate(dict(row)) if row else None

    def list(
        self, limit: int = 100, offset: int = 0, owner_id: str | None = None
    ) -> tuple[list[Task], int]:
        with connection_scope(self.database) as connection:
            total = connection.execute(
                "SELECT COUNT(*) FROM tasks WHERE owner_user_id IS ?", (owner_id,)
            ).fetchone()[0]
            rows = connection.execute(
                "SELECT * FROM tasks WHERE owner_user_id IS ? "
                "ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                (owner_id, limit, offset),
            ).fetchall()
        return [Task.model_validate(dict(row)) for row in rows], total

    def delete(
        self, task_ids: list[str], owner_id: str | None = None
    ) -> dict[str, TaskDeletion]:
        """Delete each task that nothing is working on, and say what happened to each.

        One transaction covers checking and deleting, so planning, indexing, or an
        execution cannot start in between. Inspections, plans, index runs,
        specifications, and finished executions belong to the task and go with it.
        Repositories, index manifests, and the sandbox ledger do not.
        """
        outcomes: dict[str, TaskDeletion] = {}
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            for task_id in dict.fromkeys(task_ids):
                owned = connection.execute(
                    "SELECT 1 FROM tasks WHERE id = ? AND owner_user_id IS ?",
                    (task_id, owner_id),
                ).fetchone()
                outcome = (
                    self.deletable(connection, task_id) if owned else TaskDeletion.NOT_FOUND
                )
                if outcome is TaskDeletion.DELETED:
                    connection.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
                outcomes[task_id] = outcome
        return outcomes

    @staticmethod
    def deletable(connection: sqlite3.Connection, task_id: str) -> TaskDeletion:
        """What deleting a task would come to, inside the caller's transaction."""
        now = datetime.now(timezone.utc).isoformat()
        return _deletion_outcome(
            connection.execute(
                f"""
                SELECT status, plan_json IS NOT NULL AS planned,
                    {_ACTIVE_EXECUTION} AS executing,
                    EXISTS (
                        SELECT 1 FROM repository_index_runs
                        WHERE task_id = tasks.id AND status = 'running'
                            AND lease_expires_at > ?
                    ) AS indexing
                FROM tasks WHERE id = ?
                """,
                (*_ACTIVE_EXECUTION_STATES, now, now, task_id),
            ).fetchone()
        )

    def delete_terminal_tasks(self, owner_id: str | None = None) -> int:
        """Delete all finished tasks, except any whose execution is still stopping."""
        statuses = tuple(status.value for status in TERMINAL_STATES)
        placeholders = ", ".join("?" for _ in statuses)
        now = datetime.now(timezone.utc).isoformat()
        with connection_scope(self.database) as connection:
            cursor = connection.execute(
                f"""
                DELETE FROM tasks
                WHERE owner_user_id IS ? AND status IN ({placeholders})
                    AND NOT {_ACTIVE_EXECUTION}
                """,
                (owner_id, *statuses, *_ACTIVE_EXECUTION_STATES, now),
            )
            return cursor.rowcount

    def transition(
        self,
        task_id: str,
        expected_status: TaskStatus,
        target_status: TaskStatus,
        updated_at: datetime,
        error: str | None = None,
    ) -> bool:
        with connection_scope(self.database) as connection:
            cursor = connection.execute(
                """
                UPDATE tasks
                SET status = ?, updated_at = ?, error = ?
                WHERE id = ? AND status = ?
                """,
                (
                    target_status.value,
                    updated_at.isoformat(),
                    error,
                    task_id,
                    expected_status.value,
                ),
            )
        return cursor.rowcount == 1

    def fail_interrupted_planning(self, grace: timedelta) -> int:
        """End the planning of every task that no process works on any more.

        A planner that is only slow holds a lease, and one that comes back later cannot
        save its plan, because that needs the status that this takes away.
        """
        now = datetime.now(timezone.utc)
        with connection_scope(self.database) as connection:
            return connection.execute(
                """
                UPDATE tasks SET status = 'failed', error = ?, updated_at = ?
                WHERE status IN ('analyzing', 'planning') AND plan_json IS NULL
                    AND updated_at <= ?
                    AND NOT EXISTS (
                        SELECT 1 FROM operation_slots
                        WHERE kind = ? AND subject = tasks.id AND expires_at > ?
                    )
                """,
                (
                    PLANNING_INTERRUPTED,
                    now.isoformat(),
                    (now - grace).isoformat(),
                    PLANNING_LEASE,
                    now.timestamp(),
                ),
            ).rowcount

    def save_plan(
        self,
        task_id: str,
        plan: TaskPlan,
        updated_at: datetime,
        retrieval_status: RetrievalStatus | None = None,
        context: PlanningContext | None = None,
    ) -> bool:
        with connection_scope(self.database) as connection:
            cursor = connection.execute(
                """
                UPDATE tasks
                SET plan_json = ?, retrieval_status = ?,
                    planning_context_json = ?, updated_at = ?
                WHERE id = ? AND status = 'planning'
                """,
                (
                    plan.model_dump_json(),
                    retrieval_status,
                    context.model_dump_json() if context is not None else None,
                    updated_at.isoformat(),
                    task_id,
                ),
            )
        return cursor.rowcount == 1

    def save_retrieval_status(
        self, task_id: str, retrieval_status: RetrievalStatus
    ) -> bool:
        with connection_scope(self.database) as connection:
            cursor = connection.execute(
                "UPDATE tasks SET retrieval_status = ? WHERE id = ?",
                (retrieval_status, task_id),
            )
        return cursor.rowcount == 1

    def get_plan(self, task_id: str) -> TaskPlan | None:
        with connection_scope(self.database) as connection:
            row = connection.execute(
                "SELECT plan_json FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        if row is None or row["plan_json"] is None:
            return None
        return TaskPlan.model_validate(json.loads(row["plan_json"]))

    def get_planning_context(self, task_id: str) -> PlanningContext | None:
        with connection_scope(self.database) as connection:
            row = connection.execute(
                "SELECT planning_context_json FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        if row is None or row["planning_context_json"] is None:
            return None
        return PlanningContext.model_validate_json(row["planning_context_json"])

    def save_repository_inspection(
        self, task_id: str, inspection: RepositoryInspection
    ) -> bool:
        with connection_scope(self.database) as connection:
            cursor = connection.execute(
                """
                UPDATE tasks
                SET repository_inspection_json = ?
                WHERE id = ?
                """,
                (inspection.model_dump_json(), task_id),
            )
        return cursor.rowcount == 1

    def get_repository_inspection(
        self, task_id: str
    ) -> RepositoryInspection | None:
        with connection_scope(self.database) as connection:
            row = connection.execute(
                "SELECT repository_inspection_json FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
        if row is None or row["repository_inspection_json"] is None:
            return None
        return RepositoryInspection.model_validate(
            json.loads(row["repository_inspection_json"])
        )
