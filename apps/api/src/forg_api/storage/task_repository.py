import json
from datetime import datetime

from forg_api.agent.models import RetrievalStatus, Task, TaskPlan
from forg_api.agent.state import TaskStatus
from forg_api.repository_inspection.models import RepositoryInspection
from forg_api.storage.database import Database, connection_scope


class TaskRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def create(self, task: Task) -> Task:
        with connection_scope(self.database) as connection:
            connection.execute(
                """
                INSERT INTO tasks (id, description, status, created_at, updated_at, error)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    task.id,
                    task.description,
                    task.status.value,
                    task.created_at.isoformat(),
                    task.updated_at.isoformat(),
                    task.error,
                ),
            )
        return task

    def get(self, task_id: str) -> Task | None:
        with connection_scope(self.database) as connection:
            row = connection.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        return Task.model_validate(dict(row)) if row else None

    def list(self, limit: int = 100, offset: int = 0) -> tuple[list[Task], int]:
        with connection_scope(self.database) as connection:
            total = connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
            rows = connection.execute(
                "SELECT * FROM tasks ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return [Task.model_validate(dict(row)) for row in rows], total

    def delete_terminal_task(
        self, task_id: str, terminal_statuses: tuple[str, ...]
    ) -> bool | None:
        """Delete one terminal task, atomically distinguishing active/missing rows."""
        placeholders = ", ".join("?" for _ in terminal_statuses)
        with connection_scope(self.database) as connection:
            cursor = connection.execute(
                f"DELETE FROM tasks WHERE id = ? AND status IN ({placeholders})",
                (task_id, *terminal_statuses),
            )
            if cursor.rowcount == 1:
                return True
            exists = connection.execute(
                "SELECT 1 FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        return False if exists else None

    def delete_terminal_tasks(self, terminal_statuses: tuple[str, ...]) -> int:
        """Delete all terminal tasks in one transaction; active rows are untouched."""
        placeholders = ", ".join("?" for _ in terminal_statuses)
        with connection_scope(self.database) as connection:
            cursor = connection.execute(
                f"DELETE FROM tasks WHERE status IN ({placeholders})",
                terminal_statuses,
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

    def save_plan(
        self,
        task_id: str,
        plan: TaskPlan,
        updated_at: datetime,
        retrieval_status: RetrievalStatus | None = None,
    ) -> bool:
        with connection_scope(self.database) as connection:
            cursor = connection.execute(
                """
                UPDATE tasks
                SET plan_json = ?, retrieval_status = ?, updated_at = ?
                WHERE id = ? AND status = 'planning'
                """,
                (
                    plan.model_dump_json(),
                    retrieval_status,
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
