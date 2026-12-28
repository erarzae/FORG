import sqlite3
from datetime import datetime, timezone

from forg_api.agent.models import Task
from forg_api.repositories.models import (
    RepositoryRecord,
    RepositoryValidationStatus,
    TaskRepositoryAssociation,
)
from forg_api.storage.database import Database, connection_scope


class RepositoryNotFoundError(LookupError):
    pass


class RepositoryNotValidatedError(ValueError):
    pass


class TaskRepositoryConflictError(ValueError):
    pass


class RepositoryRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    @staticmethod
    def _record(row: sqlite3.Row) -> RepositoryRecord:
        return RepositoryRecord.model_validate(dict(row))

    def create(self, repository: RepositoryRecord) -> RepositoryRecord:
        with connection_scope(self.database) as connection:
            connection.execute(
                """
                INSERT INTO repositories (
                    id, display_name, source_type, original_source_ref, owner, name,
                    selected_branch, commit_sha, snapshot_digest, storage_ref,
                    validation_status, created_at, updated_at, safe_error_code,
                    safe_error_message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    repository.id,
                    repository.display_name,
                    repository.source_type.value,
                    repository.original_source_ref,
                    repository.owner,
                    repository.name,
                    repository.selected_branch,
                    repository.commit_sha,
                    repository.snapshot_digest,
                    repository.storage_ref,
                    repository.validation_status.value,
                    repository.created_at.isoformat(),
                    repository.updated_at.isoformat(),
                    repository.safe_error_code,
                    repository.safe_error_message,
                ),
            )
        return repository

    def get(self, repository_id: str) -> RepositoryRecord | None:
        with connection_scope(self.database) as connection:
            row = connection.execute(
                "SELECT * FROM repositories WHERE id = ?", (repository_id,)
            ).fetchone()
        return self._record(row) if row else None

    def list(self, limit: int = 100, offset: int = 0) -> tuple[list[RepositoryRecord], int]:
        with connection_scope(self.database) as connection:
            total = connection.execute(
                "SELECT COUNT(*) FROM repositories WHERE validation_status = 'validated'"
            ).fetchone()[0]
            rows = connection.execute(
                """
                SELECT * FROM repositories
                WHERE validation_status = 'validated'
                ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
        return [self._record(row) for row in rows], total

    def associate_task(
        self, task_id: str, repository_id: str
    ) -> TaskRepositoryAssociation:
        now = datetime.now(timezone.utc).isoformat()
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            repository = connection.execute(
                """
                SELECT id, snapshot_digest, commit_sha, validation_status
                FROM repositories WHERE id = ?
                """,
                (repository_id,),
            ).fetchone()
            if repository is None:
                raise RepositoryNotFoundError(repository_id)
            if repository["validation_status"] != RepositoryValidationStatus.VALIDATED.value:
                raise RepositoryNotValidatedError("Repository snapshot is not validated.")
            task = connection.execute(
                """
                SELECT repository_id, repository_snapshot_digest, status, plan_json
                FROM tasks WHERE id = ?
                """,
                (task_id,),
            ).fetchone()
            if task is None:
                raise RepositoryNotFoundError(task_id)
            execution_exists = connection.execute(
                "SELECT 1 FROM task_execution_runs WHERE task_id = ? LIMIT 1",
                (task_id,),
            ).fetchone()
            if execution_exists and (
                task["repository_id"] != repository_id
                or task["repository_snapshot_digest"] != repository["snapshot_digest"]
            ):
                raise TaskRepositoryConflictError(
                    "Repository cannot be changed after an execution run has been created."
                )
            association_changes = (
                task["repository_id"] != repository_id
                or task["repository_snapshot_digest"] != repository["snapshot_digest"]
            )
            if association_changes and (
                task["status"] != "queued" or task["plan_json"] is not None
            ):
                raise TaskRepositoryConflictError(
                    "Repository must be associated before planning begins; "
                    "replan the task after changing its repository."
                )
            connection.execute(
                """
                UPDATE tasks SET repository_id = ?, repository_snapshot_digest = ?,
                    updated_at = ? WHERE id = ?
                """,
                (repository_id, repository["snapshot_digest"], now, task_id),
            )
        return TaskRepositoryAssociation(
            task_id=task_id,
            repository_id=repository_id,
            snapshot_digest=repository["snapshot_digest"],
            commit_sha=repository["commit_sha"],
        )

    def get_task_association(self, task_id: str) -> TaskRepositoryAssociation | None:
        with connection_scope(self.database) as connection:
            row = connection.execute(
                """
                SELECT t.id AS task_id, t.repository_id,
                    t.repository_snapshot_digest AS snapshot_digest, r.commit_sha
                FROM tasks t LEFT JOIN repositories r ON r.id = t.repository_id
                WHERE t.id = ?
                """,
                (task_id,),
            ).fetchone()
        if row is None:
            raise RepositoryNotFoundError(task_id)
        if row["repository_id"] is None:
            return None
        return TaskRepositoryAssociation.model_validate(dict(row))
