from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timezone
import logging
from pathlib import PurePath, PureWindowsPath
from threading import BoundedSemaphore, Lock
from typing import Any, BinaryIO, Iterator
from uuid import uuid4

from forg_api.repositories.github import GitHubIntakeError, GitHubPublicClient
from forg_api.repositories.models import (
    GitHubOrigin,
    RepositoryRecord,
    RepositorySourceType,
    RepositoryValidationStatus,
)
from forg_api.repositories.storage import (
    LocalRepositorySnapshotStorage,
    OwnerStorageQuotaError,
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
        max_bytes_per_owner: int | None = None,
        max_snapshots_per_owner: int | None = None,
    ) -> None:
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be positive.")
        self.max_bytes_per_owner = max_bytes_per_owner
        self.max_snapshots_per_owner = max_snapshots_per_owner
        # One account leaves a place for others, if there is more than one.
        self._per_owner = max(1, max_concurrent - 1)
        self._active: dict[str, int] = {}
        self._active_lock = Lock()
        # From measuring what an account keeps until the new snapshot is recorded.
        self._persist_lock = Lock()
        self.repository = repository
        self.storage = storage
        self.github = github
        self._capacity = BoundedSemaphore(max_concurrent)

    @contextmanager
    def admission(self, owner_id: str | None = None) -> Iterator[None]:
        """Reserve one intake slot, including while an upload is being streamed."""
        busy = RepositoryIntakeError(
            "repository_intake_busy", "Repository intake is temporarily busy.", 503
        )
        with self._active_lock:
            mine = self._active.get(owner_id, 0) if owner_id is not None else 0
            if mine >= self._per_owner or not self._capacity.acquire(blocking=False):
                raise busy
            if owner_id is not None:
                self._active[owner_id] = mine + 1
        try:
            yield
        finally:
            with self._active_lock:
                if owner_id is not None:
                    self._active[owner_id] -= 1
                    if not self._active[owner_id]:
                        del self._active[owner_id]
                self._capacity.release()

    def require_room(self, owner_id: str | None) -> None:
        """Refuse early, before anything is downloaded or uploaded."""
        try:
            self._require_room(owner_id, 0)
        except OwnerStorageQuotaError as error:
            raise self._owner_quota(error) from error

    @staticmethod
    def _owner_quota(error: OwnerStorageQuotaError) -> RepositoryIntakeError:
        return RepositoryIntakeError("repository_user_quota_exceeded", str(error), 507)

    def _require_room(self, owner_id: str | None, size: int) -> None:
        """Refuse a snapshot that would take an account over its own share of the storage."""
        if owner_id is None or (
            self.max_bytes_per_owner is None and self.max_snapshots_per_owner is None
        ):
            return
        kept = self.repository.stored_by(owner_id)
        if (
            self.max_snapshots_per_owner is not None
            and len(kept) >= self.max_snapshots_per_owner
        ) or (
            self.max_bytes_per_owner is not None
            and self.storage.snapshots_size(kept) + size > self.max_bytes_per_owner
        ):
            raise OwnerStorageQuotaError(
                "Your repositories use all of your storage in FORG. Delete one that you no "
                "longer need, then try again."
            )

    def register_github(
        self,
        reference: str,
        branch: str | None = None,
        display_name: str | None = None,
        owner_id: str | None = None,
    ) -> RepositoryRecord:
        with self.admission(owner_id):
            return self._register_github(reference, branch, display_name, owner_id)

    def _register_github(
        self,
        reference: str,
        branch: str | None = None,
        display_name: str | None = None,
        owner_id: str | None = None,
    ) -> RepositoryRecord:
        self.require_room(owner_id)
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
            owner_id=owner_id,
        )

    def register_github_app(
        self,
        client: GitHubPublicClient,
        owner: str,
        name: str,
        branch: str | None,
        *,
        origin: GitHubOrigin,
        owner_id: str,
        before_download: Callable[[], None],
    ) -> RepositoryRecord:
        """Save a snapshot of a repository whose access the caller has just verified.

        An unchanged commit returns the existing snapshot, which keeps its index.
        ``before_download`` may refuse a new one.
        """
        with self.admission(owner_id):
            try:
                selected_branch, commit_sha = client.resolve(owner, name, branch)
            except GitHubIntakeError as error:
                if error.code == "github_not_found":
                    raise RepositoryIntakeError(
                        "github_branch_not_found",
                        "This branch was not found on GitHub. The repository may be empty.",
                        404,
                    ) from error
                raise self._github_error(error) from error
            existing = self.repository.find_github_snapshot(
                owner_id, origin, selected_branch, commit_sha
            )
            if existing is not None and self._usable(existing):
                return existing
            self.require_room(owner_id)
            before_download()
            try:
                archive = client.download(
                    owner, name, commit_sha, self.storage.max_upload_bytes
                )
            except GitHubIntakeError as error:
                raise self._github_error(error) from error
            return self._persist_snapshot(
                source_type=RepositorySourceType.GITHUB,
                original_source_ref=f"https://github.com/{owner}/{name}",
                display_name=name,
                archive=archive,
                owner=owner,
                name=name,
                branch=selected_branch,
                commit_sha=commit_sha,
                owner_id=owner_id,
                origin=origin,
            )

    @staticmethod
    def _github_error(error: GitHubIntakeError) -> RepositoryIntakeError:
        return RepositoryIntakeError(error.code, str(error), error.status_code)

    def _usable(self, record: RepositoryRecord) -> bool:
        try:
            self.storage.snapshot_path(record.storage_ref, record.snapshot_digest)
        except (RepositoryStorageError, OSError, ValueError):
            return False
        return True

    def register_zip(
        self, archive: bytes | BinaryIO, filename: str, display_name: str | None = None
    ) -> RepositoryRecord:
        with self.admission():
            return self._register_zip(archive, filename, display_name)

    def register_zip_admitted(
        self,
        archive: bytes | BinaryIO,
        filename: str,
        display_name: str | None = None,
        owner_id: str | None = None,
    ) -> RepositoryRecord:
        """Register a ZIP while the caller already holds an admission slot."""
        return self._register_zip(archive, filename, display_name, owner_id)

    def _register_zip(
        self,
        archive: bytes | BinaryIO,
        filename: str,
        display_name: str | None = None,
        owner_id: str | None = None,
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
            owner_id=owner_id,
        )

    def _persist_snapshot(self, **snapshot: Any) -> RepositoryRecord:
        with self._persist_lock:
            return self._persist(**snapshot)

    def _persist(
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
        owner_id: str | None = None,
        origin: GitHubOrigin | None = None,
    ) -> RepositoryRecord:
        repository_id = uuid4().hex
        # Without an owner there is no share to check.
        limits = {} if owner_id is None else {
            "admit": lambda size: self._require_room(owner_id, size)
        }
        try:
            digest, storage_ref = self.storage.store_zip_snapshot(
                repository_id, archive, **limits
            )
        except OwnerStorageQuotaError as error:
            raise self._owner_quota(error) from error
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
            owner_user_id=owner_id,
            github_installation_id=origin.installation_id if origin else None,
            github_repository_id=origin.repository_id if origin else None,
            visibility=origin.visibility if origin else None,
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
