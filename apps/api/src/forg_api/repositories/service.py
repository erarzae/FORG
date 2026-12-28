from contextlib import contextmanager
from datetime import datetime, timezone
import logging
from pathlib import PurePath, PureWindowsPath
from threading import BoundedSemaphore
from typing import BinaryIO, Iterator
from uuid import uuid4

from forg_api.repositories.github import GitHubIntakeError, GitHubPublicClient
from forg_api.repositories.models import (
    RepositoryRecord,
    RepositorySourceType,
    RepositoryValidationStatus,
)
from forg_api.repositories.storage import (
    LocalRepositorySnapshotStorage,
    RepositoryStorageError,
    RepositoryStorageQuotaError,
)
from forg_api.storage.repository_repository import RepositoryRepository


logger = logging.getLogger(__name__)


class RepositoryIntakeError(ValueError):
    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class RepositoryIntakeService:
    def __init__(
        self,
        repository: RepositoryRepository,
        storage: LocalRepositorySnapshotStorage,
        github: GitHubPublicClient,
        max_concurrent: int = 2,
    ) -> None:
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be positive.")
        self.repository = repository
        self.storage = storage
        self.github = github
        self._capacity = BoundedSemaphore(max_concurrent)

    @contextmanager
    def admission(self) -> Iterator[None]:
        """Reserve one intake slot, including while an upload is being streamed."""
        if not self._capacity.acquire(blocking=False):
            raise RepositoryIntakeError(
                "repository_intake_busy", "Repository intake is temporarily busy.", 503
            )
        try:
            yield
        finally:
            self._capacity.release()

    def register_github(
        self,
        reference: str,
        branch: str | None = None,
        display_name: str | None = None,
    ) -> RepositoryRecord:
        with self.admission():
            return self._register_github(reference, branch, display_name)

    def _register_github(
        self,
        reference: str,
        branch: str | None = None,
        display_name: str | None = None,
    ) -> RepositoryRecord:
        try:
            owner, name = self.github.parse_reference(reference)
            selected_branch, commit_sha, archive = self.github.resolve_and_download(
                owner, name, branch, self.storage.max_upload_bytes
            )
        except GitHubIntakeError as error:
            raise RepositoryIntakeError(
                error.code, str(error), error.status_code
            ) from error
        repo_name = display_name or name
        self._validate_display_name(repo_name)
        return self._persist_snapshot(
            source_type=RepositorySourceType.GITHUB,
            original_source_ref=reference.strip(),
            display_name=repo_name,
            archive=archive,
            owner=owner,
            name=name,
            branch=selected_branch,
            commit_sha=commit_sha,
        )

    def register_zip(
        self, archive: bytes | BinaryIO, filename: str, display_name: str | None = None
    ) -> RepositoryRecord:
        with self.admission():
            return self._register_zip(archive, filename, display_name)

    def register_zip_admitted(
        self, archive: bytes | BinaryIO, filename: str, display_name: str | None = None
    ) -> RepositoryRecord:
        """Register a ZIP while the caller already holds an admission slot."""
        return self._register_zip(archive, filename, display_name)

    def _register_zip(
        self, archive: bytes | BinaryIO, filename: str, display_name: str | None = None
    ) -> RepositoryRecord:
        safe_filename = self._safe_filename(filename)
        if not safe_filename.lower().endswith(".zip"):
            raise RepositoryIntakeError(
                "invalid_upload_type", "Upload must be a ZIP file."
            )
        repo_name = display_name or PurePath(safe_filename).stem
        self._validate_display_name(repo_name)
        return self._persist_snapshot(
            source_type=RepositorySourceType.ZIP,
            original_source_ref=f"upload:{safe_filename}",
            display_name=repo_name,
            archive=archive,
        )

    def _persist_snapshot(
        self,
        *,
        source_type: RepositorySourceType,
        original_source_ref: str,
        display_name: str,
        archive: bytes | BinaryIO,
        owner: str | None = None,
        name: str | None = None,
        branch: str | None = None,
        commit_sha: str | None = None,
    ) -> RepositoryRecord:
        repository_id = uuid4().hex
        try:
            digest, storage_ref = self.storage.store_zip_snapshot(repository_id, archive)
        except RepositoryStorageQuotaError as error:
            raise RepositoryIntakeError(
                "repository_storage_quota_exceeded", str(error), 507
            ) from error
        except RepositoryStorageError as error:
            raise RepositoryIntakeError("invalid_repository_archive", str(error), 422) from error
        now = datetime.now(timezone.utc)
        record = RepositoryRecord(
            id=repository_id,
            display_name=display_name,
            source_type=source_type,
            original_source_ref=original_source_ref,
            owner=owner,
            name=name,
            selected_branch=branch,
            commit_sha=commit_sha,
            snapshot_digest=digest,
            storage_ref=storage_ref,
            validation_status=RepositoryValidationStatus.VALIDATED,
            created_at=now,
            updated_at=now,
        )
        try:
            return self.repository.create(record)
        except Exception as persistence_error:
            # Only delete the new snapshot when a successful lookup confirms
            # that no repository row exists. If the lookup itself fails, the
            # commit outcome is uncertain, so retain the snapshot and re-raise
            # the original persistence error.
            try:
                persisted = self.repository.get(repository_id)
            except Exception:
                logger.exception(
                    "Could not confirm persistence for repository %s; "
                    "retaining snapshot %s.",
                    repository_id,
                    storage_ref,
                )
                raise persistence_error
            if persisted is not None:
                if (
                    persisted.snapshot_digest == digest
                    and persisted.storage_ref == storage_ref
                ):
                    return persisted
                logger.error(
                    "Repository identity collision for %s during compensation.",
                    repository_id,
                )
                raise persistence_error
            try:
                self.storage.delete_snapshot(storage_ref, digest)
            except Exception:
                logger.exception(
                    "Failed to remove unregistered snapshot %s during compensation.",
                    storage_ref,
                )
            raise persistence_error

    @staticmethod
    def _validate_display_name(value: str) -> None:
        if (
            not value
            or value != value.strip()
            or len(value) > 128
            or any(ord(char) < 32 for char in value)
        ):
            raise RepositoryIntakeError(
                "invalid_display_name", "Repository display name is invalid."
            )

    @staticmethod
    def _safe_filename(filename: str) -> str:
        if not filename or any(ord(char) < 32 for char in filename):
            raise RepositoryIntakeError("invalid_filename", "Upload filename is invalid.")
        if "/" in filename or "\\" in filename or PureWindowsPath(filename).drive:
            raise RepositoryIntakeError("invalid_filename", "Upload filename is invalid.")
        if len(filename) > 255 or filename in {".", ".."}:
            raise RepositoryIntakeError("invalid_filename", "Upload filename is invalid.")
        return filename
