"""Chooses which repository files a task may read."""

from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from typing import Protocol

from pydantic import ValidationError

from forg_api.knowledge.pinecone import UNOWNED
from forg_api.repositories.models import (
    RepositoryRecord,
    RepositoryValidationStatus,
)
from forg_api.repositories.storage import RepositoryStorageError
from forg_api.repository_inspection.workspace import (
    LocalReadOnlyWorkspace,
    ReadOnlyWorkspace,
)
from forg_api.storage.repository_repository import RepositoryRepository

_IDENTITY_DOMAIN = b"forg-snapshot-workspace-v1\0"


class SnapshotUnavailableError(RuntimeError):
    """The task's repository snapshot is missing, changed, or not usable."""

    def __init__(self) -> None:
        super().__init__(
            "The repository attached to this task is unavailable or has changed. "
            "Register it again and attach it to a new task."
        )


class SnapshotStorage(Protocol):
    max_files: int
    max_directories: int

    def snapshot_path(self, storage_ref: str, expected_digest: str) -> Path: ...


def snapshot_identity(repository_id: str, snapshot_digest: str) -> str:
    """Identify one snapshot of one repository in the index.

    Including both means that neither another repository with the same files nor
    another snapshot of the same repository can share index records.
    """
    value = f"{repository_id}\0{snapshot_digest}".encode("utf-8")
    return sha256(_IDENTITY_DOMAIN + value).hexdigest()[:32]


class SnapshotWorkspace(LocalReadOnlyWorkspace):
    """Read-only access to one verified snapshot, whose files must never change."""

    immutable = True

    def __init__(
        self, root: Path, *, name: str, repository_id: str, max_entries: int
    ) -> None:
        super().__init__(root, max_entries=max_entries)
        self._name = name
        self._repository_id = repository_id


class TaskWorkspaceResolver:
    """Resolves a task's own snapshot, or the configured workspace if it has none.

    A task with an attached repository never falls back: if its snapshot cannot be
    verified, resolving fails instead of exposing another repository's files.
    """

    def __init__(
        self,
        repositories: RepositoryRepository,
        storage: Callable[[], SnapshotStorage],
        fallback: ReadOnlyWorkspace | None = None,
        may_use_fallback: Callable[[str], bool] = lambda task_id: True,
    ) -> None:
        self.repositories = repositories
        # Opened only when needed, so tasks without a repository do not depend on it.
        self._storage = storage
        self.fallback = fallback
        self._may_use_fallback = may_use_fallback

    def resolve(self, task_id: str) -> ReadOnlyWorkspace | None:
        """Verify the snapshot's digest and return its files.

        Raises ``RepositoryNotFoundError`` for an unknown task and
        ``SnapshotUnavailableError`` for a snapshot that cannot be trusted.
        """
        record = self._attached(task_id)
        if record is None:
            return self._fallback_for(task_id)
        storage, root = self._open(record)
        try:
            return SnapshotWorkspace(
                root,
                name=record.display_name,
                repository_id=snapshot_identity(record.id, record.snapshot_digest),
                # One more than intake allows, so a full snapshot is never cut short.
                max_entries=storage.max_files + storage.max_directories + 1,
            )
        except (OSError, ValueError) as error:
            raise SnapshotUnavailableError from error

    def attached_snapshot(self, task_id: str) -> tuple[Path, str] | None:
        """Return the verified directory and digest of the task's own snapshot.

        None means that no repository is attached; the configured workspace is never
        returned instead.
        """
        record = self._attached(task_id)
        if record is None:
            return None
        return self._open(record)[1], record.snapshot_digest

    def owner(self, task_id: str) -> str:
        """The account whose task this is, which decides where its content is indexed."""
        return self.repositories.task_owner(task_id) or UNOWNED

    def _open(self, record: RepositoryRecord) -> tuple[SnapshotStorage, Path]:
        try:
            storage = self._storage()
            return storage, storage.snapshot_path(
                record.storage_ref, record.snapshot_digest
            )
        except (RepositoryStorageError, OSError, ValueError) as error:
            raise SnapshotUnavailableError from error

    def identity(self, task_id: str) -> str | None:
        """Return the identity ``resolve`` would give, without reading any files."""
        attached = self.attached_identity(task_id)
        if attached is None:
            fallback = self._fallback_for(task_id)
            return fallback.repository_id if fallback else None
        return attached

    def _fallback_for(self, task_id: str) -> ReadOnlyWorkspace | None:
        if self.fallback is None or not self._may_use_fallback(task_id):
            return None
        return self.fallback

    def attached_identity(self, task_id: str) -> str | None:
        """Return the identity of the task's own snapshot, if it has one."""
        record = self._attached(task_id)
        if record is None:
            return None
        return snapshot_identity(record.id, record.snapshot_digest)

    def _attached(self, task_id: str) -> RepositoryRecord | None:
        try:
            association = self.repositories.get_task_association(task_id)
        except ValidationError as error:
            raise SnapshotUnavailableError from error
        if association is None:
            return None
        record = self.repositories.get(association.repository_id)
        if (
            record is None
            or record.deletion_requested_at is not None
            or record.validation_status is not RepositoryValidationStatus.VALIDATED
            or not record.storage_ref
            or not record.snapshot_digest
            or record.snapshot_digest != association.snapshot_digest
        ):
            raise SnapshotUnavailableError
        return record
