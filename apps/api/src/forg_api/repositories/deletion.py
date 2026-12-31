"""Deletes a repository with everything FORG derived from it, when its owner asks.

The request is recorded first, and from then on the repository cannot be used. The search
index, the files, and the records follow, in that order, so that a failure on the way
never leaves content behind that no record mentions. Asking again continues.
"""

from collections.abc import Callable
from datetime import datetime, timezone
import logging
from pathlib import Path
import sqlite3
from typing import Protocol

from forg_api.knowledge.pinecone import (
    PineconeKnowledge,
    failure_log_detail,
    project_identity,
)
from forg_api.repositories.models import RepositoryRecord
from forg_api.repositories.storage import RepositoryStorageError
from forg_api.repositories.workspaces import snapshot_identity
from forg_api.storage.audit_repository import AuditRepository
from forg_api.storage.database import Database, connection_scope
from forg_api.storage.repository_repository import RepositoryNotFoundError
from forg_api.storage.task_repository import TaskDeletion, TaskRepository

logger = logging.getLogger(__name__)


class RepositoryInUseError(ValueError):
    """Work on the repository is under way, or tasks would be deleted with it."""


class RepositoryDeletionError(RuntimeError):
    """A step failed. The repository stays unusable until the deletion is repeated."""


class DeletableStorage(Protocol):
    root: Path

    def delete_snapshot(self, storage_ref: str, expected_digest: str) -> None: ...


class RepositoryDeletionService:
    def __init__(
        self,
        database: Database,
        storage: Callable[[], DeletableStorage],
        pinecone: PineconeKnowledge,
    ) -> None:
        self.database = database
        self.storage = storage
        self.pinecone = pinecone

    def delete(self, repository_id: str, owner_id: str, *, include_tasks: bool) -> int:
        """Delete one repository of this owner, and return how many tasks went with it."""
        record, indexed = self._begin(repository_id, owner_id, include_tasks)
        identity = snapshot_identity(record.id, record.snapshot_digest or "")
        # The project name that was used while everybody shared the namespaces.
        legacy_project = f"project-{identity}"
        projects = (project_identity(owner_id, identity), legacy_project)
        if self.pinecone.enabled and self.pinecone.configured:
            try:
                self.pinecone.delete_repository(
                    identity, owner_id=owner_id, legacy_project_id=legacy_project
                )
            except Exception as error:
                logger.warning(
                    "Deleting indexed content failed (%s).", failure_log_detail(error)
                )
                raise RepositoryDeletionError(
                    "The repository's search index could not be deleted. Nothing can use "
                    "the repository any more. Try the deletion again."
                ) from None
        elif indexed:
            raise RepositoryDeletionError(
                "This repository was indexed, but Pinecone is not configured now, so its "
                "search index cannot be deleted. Try again once it is."
            )
        try:
            storage = self.storage()
            # Gone already if an earlier attempt stopped after this step.
            if record.storage_ref and (storage.root / record.storage_ref).exists():
                storage.delete_snapshot(record.storage_ref, record.snapshot_digest or "")
        except (RepositoryStorageError, OSError) as error:
            logger.warning("Deleting a snapshot failed (%s).", type(error).__name__)
            raise RepositoryDeletionError(
                "The repository's files could not be deleted. Try the deletion again."
            ) from None
        return self._finish(record.id, owner_id, identity, projects)

    def _begin(
        self, repository_id: str, owner_id: str, include_tasks: bool
    ) -> tuple[RepositoryRecord, bool]:
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM repositories WHERE id = ? AND owner_user_id = ?",
                (repository_id, owner_id),
            ).fetchone()
            if row is None:
                raise RepositoryNotFoundError(repository_id)
            record = RepositoryRecord.model_validate(dict(row))
            tasks = self._tasks(connection, repository_id)
            if any(outcome is not TaskDeletion.DELETED for outcome in tasks.values()):
                raise RepositoryInUseError(
                    "A task is still planning, indexing, or running code in this "
                    "repository. Wait for it or stop it first."
                )
            if tasks and not include_tasks:
                raise RepositoryInUseError(
                    f"{len(tasks)} of your tasks use this repository. Their plans and "
                    "results would be deleted too, so confirm that first."
                )
            identity = snapshot_identity(record.id, record.snapshot_digest or "")
            indexed = connection.execute(
                "SELECT EXISTS (SELECT 1 FROM repository_index_files WHERE repository_id = ?) "
                "OR EXISTS (SELECT 1 FROM repository_index_runs WHERE repository_id = ?)",
                (identity, identity),
            ).fetchone()[0]
            if record.deletion_requested_at is None:
                connection.execute(
                    "UPDATE repositories SET deletion_requested_at = ? WHERE id = ?",
                    (datetime.now(timezone.utc).isoformat(), repository_id),
                )
                AuditRepository.write(
                    connection, "security", "repository.deletion_requested",
                    actor=owner_id, target=owner_id, repository=repository_id,
                )
        return record, bool(indexed)

    def _finish(
        self, repository_id: str, owner_id: str, identity: str, projects: tuple[str, ...]
    ) -> int:
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            tasks = self._tasks(connection, repository_id)
            for task_id in tasks:
                connection.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
            for project_id in projects:
                connection.execute(
                    "DELETE FROM repository_index_files "
                    "WHERE project_id = ? AND repository_id = ?",
                    (project_id, identity),
                )
            deleted = connection.execute(
                "DELETE FROM repositories WHERE id = ? AND owner_user_id = ? "
                "AND deletion_requested_at IS NOT NULL",
                (repository_id, owner_id),
            )
            if deleted.rowcount:  # Not if another request finished it just now.
                AuditRepository.write(
                    connection, "security", "repository.deleted", actor=owner_id,
                    target=owner_id, repository=repository_id, tasks=len(tasks),
                )
        return len(tasks)

    @staticmethod
    def _tasks(
        connection: sqlite3.Connection, repository_id: str
    ) -> dict[str, TaskDeletion]:
        ids = [
            row["id"]
            for row in connection.execute(
                "SELECT id FROM tasks WHERE repository_id = ?", (repository_id,)
            )
        ]
        return {task_id: TaskRepository.deletable(connection, task_id) for task_id in ids}
