import hashlib
from io import BytesIO
import logging
import os
from pathlib import Path
import shutil
import stat
import struct
from threading import Lock
import time
from collections.abc import Callable, Iterable
from typing import BinaryIO, Protocol
from uuid import uuid4
import zipfile

from forg_api.core.config import Settings
from forg_api.repository_inspection.workspace import (
    local_path,
    validate_workspace_relative_path,
)


if os.name == "nt":
    import msvcrt
else:
    import fcntl


logger = logging.getLogger(__name__)

SNAPSHOT_DIGEST_DOMAIN = b"forg-repository-snapshot-tree-v1\x00"
ZIP_EOCD_SIGNATURE = b"PK\x05\x06"
ZIP_CENTRAL_SIGNATURE = b"PK\x01\x02"
ZIP64_LOCATOR_SIGNATURE = b"PK\x06\x07"
ZIP64_EOCD_SIGNATURE = b"PK\x06\x06"
ZIP_EOCD_SIZE = 22
ZIP_MAX_COMMENT = 65_535
ZIP64_LOCATOR_SIZE = 20
ZIP64_EOCD_SIZE = 56
ZIP_CENTRAL_HEADER_SIZE = 46
DIRECTORY_METADATA_BYTES = 4096


def _try_lock_fd(descriptor: int) -> bool:
    try:
        if os.name == "nt":
            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock_fd(descriptor: int) -> None:
    if os.name == "nt":
        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(descriptor, fcntl.LOCK_UN)


def _release_lock_fd(descriptor: int) -> None:
    try:
        _unlock_fd(descriptor)
    except OSError:
        pass
    try:
        os.close(descriptor)
    except OSError:
        pass


class RepositoryStorageError(ValueError):
    pass


class RepositoryStorageQuotaError(RepositoryStorageError):
    pass


class OwnerStorageQuotaError(RepositoryStorageQuotaError):
    """One account's share is used up, not the storage as a whole."""


def snapshot_tree_digest(entries: list[tuple[str, str, str | None]]) -> str:
    """Hash ``("D", path, None)`` and ``("F", path, sha256)`` entries, in any order."""
    digest = hashlib.sha256()
    digest.update(SNAPSHOT_DIGEST_DOMAIN)
    for kind, relative, content_digest in sorted(entries, key=lambda entry: entry[1]):
        path_bytes = relative.encode("utf-8")
        digest.update(kind.encode("ascii"))
        digest.update(len(path_bytes).to_bytes(4, "big"))
        digest.update(path_bytes)
        if content_digest is not None:
            digest.update(bytes.fromhex(content_digest))
    return digest.hexdigest()


def open_snapshot_storage(settings: Settings) -> "LocalRepositorySnapshotStorage":
    """Open the configured snapshot storage."""
    return LocalRepositorySnapshotStorage(
        settings.repository_storage_root,
        application_source_root=Path(__file__).resolve().parents[2],
        workspace_root=settings.repository_workspace_root,
        max_upload_bytes=settings.repository_upload_max_bytes,
        max_extracted_bytes=settings.repository_extracted_max_bytes,
        max_files=settings.repository_max_files,
        max_compression_ratio=settings.repository_max_compression_ratio,
        max_storage_bytes=settings.repository_storage_max_bytes,
        max_snapshots=settings.repository_storage_max_snapshots,
        max_staging_bytes=settings.repository_staging_max_bytes,
        max_central_directory_bytes=settings.repository_max_central_directory_bytes,
        stale_artifact_seconds=settings.repository_stale_artifact_seconds,
    )


class RepositorySnapshotStorage(Protocol):
    def store_zip_snapshot(
        self, repository_id: str, archive: bytes | BinaryIO
    ) -> tuple[str, str]: ...

    def snapshot_path(self, storage_ref: str, expected_digest: str) -> Path: ...

    def delete_snapshot(self, storage_ref: str, expected_digest: str) -> None: ...


class LocalRepositorySnapshotStorage:
    """Server-rooted immutable snapshot storage with atomic directory promotion.

    The snapshot digest covers every regular file (relative POSIX path and
    SHA-256 of file content) and every directory path, including empty
    directories. Entries are sorted by relative path and length-prefixed, so
    the digest is independent of archive/walk order. Filesystem modes are
    intentionally excluded: read-only modes are defense in depth, not
    snapshot identity, and mode bits differ across platforms and filesystems.
    """

    def __init__(
        self,
        root: str | Path,
        *,
        application_source_root: str | Path,
        workspace_root: str | Path | None = None,
        max_upload_bytes: int = 50 * 1024 * 1024,
        max_extracted_bytes: int = 250 * 1024 * 1024,
        max_files: int = 10_000,
        max_directories: int = 1_000,
        max_compression_ratio: int = 100,
        max_storage_bytes: int = 2 * 1024 * 1024 * 1024,
        max_snapshots: int = 1_000,
        max_staging_bytes: int = 512 * 1024 * 1024,
        max_central_directory_bytes: int = 8 * 1024 * 1024,
        stale_artifact_seconds: float = 3_600.0,
    ) -> None:
        configured_root = Path(root).expanduser()
        if configured_root.is_symlink():
            raise RepositoryStorageError("Repository storage root cannot be a symlink.")
        self.root = configured_root.resolve()
        source = Path(application_source_root).expanduser().resolve()
        workspace = (
            local_path(workspace_root).expanduser().resolve()
            if workspace_root
            else None
        )
        if self._overlaps(self.root, source) or (
            workspace is not None and self._overlaps(self.root, workspace)
        ):
            raise RepositoryStorageError(
                "Repository storage must be isolated from application and workspace files."
            )
        if (
            min(
                max_upload_bytes,
                max_extracted_bytes,
                max_files,
                max_directories,
                max_compression_ratio,
                max_storage_bytes,
                max_snapshots,
                max_staging_bytes,
                max_central_directory_bytes,
            )
            <= 0
            or stale_artifact_seconds < 0
        ):
            raise ValueError("Repository storage limits must be positive.")
        self.max_upload_bytes = max_upload_bytes
        self.max_extracted_bytes = max_extracted_bytes
        self.max_files = max_files
        self.max_directories = max_directories
        self.max_compression_ratio = max_compression_ratio
        self.max_storage_bytes = max_storage_bytes
        self.max_snapshots = max_snapshots
        self.max_staging_bytes = max_staging_bytes
        self.max_central_directory_bytes = max_central_directory_bytes
        self.stale_artifact_seconds = stale_artifact_seconds
        self._quota_lock = Lock()
        self.root.mkdir(parents=True, exist_ok=True)
        self.root.chmod(0o700)
        self.recover_stale_artifacts(stale_after_seconds=stale_artifact_seconds)

    @staticmethod
    def _overlaps(left: Path, right: Path) -> bool:
        return left == right or left.is_relative_to(right) or right.is_relative_to(left)

    def _repository_id(self, repository_id: str) -> str:
        if (
            not repository_id
            or len(repository_id) > 64
            or any(character not in "0123456789abcdef-" for character in repository_id)
        ):
            raise RepositoryStorageError("Invalid repository storage identity.")
        return repository_id

    def snapshots_size(self, storage_refs: Iterable[str]) -> int:
        """What these snapshots take up. One that is already gone takes up nothing."""
        paths = (self.root / self._repository_id(item) for item in storage_refs)
        return sum(self._tree_size(path) for path in paths if path.is_dir())

    def store_zip_snapshot(
        self,
        repository_id: str,
        archive: bytes | BinaryIO,
        admit: Callable[[int], None] | None = None,
    ) -> tuple[str, str]:
        """Unpack and keep an archive. ``admit`` gets its size and can refuse it by raising."""
        repository_id = self._repository_id(repository_id)
        archive_stream, should_close = self._archive_stream(archive)
        archive_stream.seek(0, os.SEEK_END)
        archive_size = archive_stream.tell()
        archive_stream.seek(0)
        if archive_size > self.max_upload_bytes:
            if should_close:
                archive_stream.close()
            raise RepositoryStorageError("Repository upload exceeds the configured size limit.")
        stage = self.root / f".staging-{repository_id}-{uuid4().hex}"
        destination = self.root / repository_id
        lock_path = self.root / f".{repository_id}.lock"
        lock_descriptor: int | None = None
        lock_owned = False
        try:
            try:
                lock_descriptor = os.open(
                    lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600
                )
                lock_owned = True
            except FileExistsError as error:
                raise RepositoryStorageError(
                    "Repository snapshot identity is already being stored."
                ) from error
            os.write(lock_descriptor, b"\x00")
            if not _try_lock_fd(lock_descriptor):
                raise RepositoryStorageError(
                    "Repository snapshot lock could not be acquired."
                )
            if destination.exists() or destination.is_symlink():
                raise RepositoryStorageError("Repository snapshot identity already exists.")
            with self._quota_lock:
                staging_usage = self._staging_usage(exclude=stage)
                if staging_usage >= self.max_staging_bytes:
                    raise RepositoryStorageQuotaError(
                        "Repository staging quota would be exceeded."
                    )
                stage.mkdir(mode=0o700)
                digest = self._extract(
                    archive_stream,
                    stage,
                    max_stage_bytes=self.max_staging_bytes - staging_usage,
                )
                self._make_read_only(stage)
                stage_size = self._tree_size(stage)
                if admit is not None:
                    admit(stage_size)
                usage, snapshot_count = self._snapshot_usage()
                if snapshot_count >= self.max_snapshots:
                    raise RepositoryStorageQuotaError(
                        "Repository snapshot count quota would be exceeded."
                    )
                if usage + stage_size > self.max_storage_bytes:
                    raise RepositoryStorageQuotaError(
                        "Repository storage quota would be exceeded."
                    )
                os.rename(stage, destination)
            return digest, repository_id
        except Exception as error:
            cleanup_error: OSError | None = None
            if stage.exists() or stage.is_symlink():
                try:
                    self._remove_tree(stage)
                except OSError as cleanup_failure:
                    cleanup_error = cleanup_failure
                    logger.warning(
                        "Failed to remove repository staging area %s.",
                        stage,
                        exc_info=True,
                    )
            if cleanup_error is not None:
                raise RepositoryStorageError(
                    "Repository extraction failed and staging cleanup failed."
                ) from error
            if isinstance(error, RepositoryStorageError):
                raise
            raise RepositoryStorageError(
                "Repository snapshot could not be stored safely."
            ) from error
        finally:
            if lock_descriptor is not None:
                _release_lock_fd(lock_descriptor)
            if lock_owned:
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Failed to remove repository lock %s.", lock_path)
            if should_close:
                archive_stream.close()

    @staticmethod
    def _archive_stream(archive: bytes | BinaryIO):
        if isinstance(archive, bytes):
            return BytesIO(archive), True
        if not hasattr(archive, "seek") or not hasattr(archive, "read"):
            raise RepositoryStorageError("ZIP archive input is not seekable.")
        return archive, False

    @staticmethod
    def _raise_walk_error(error: OSError) -> None:
        raise RepositoryStorageError("Repository snapshot could not be read safely.") from error

    @classmethod
    def _tree_size(cls, root: Path) -> int:
        total = 0
        for current, directories, names in os.walk(
            root, followlinks=False, onerror=cls._raise_walk_error
        ):
            current_path = Path(current)
            for name in directories:
                path = current_path / name
                if path.is_symlink() or not path.is_dir():
                    raise RepositoryStorageError(
                        "Repository snapshot contains an unsafe entry."
                    )
                total += DIRECTORY_METADATA_BYTES
            for name in names:
                path = current_path / name
                if path.is_symlink() or not path.is_file():
                    raise RepositoryStorageError(
                        "Repository snapshot contains an unsafe entry."
                    )
                total += path.stat().st_size
        return total

    def _snapshot_usage(self) -> tuple[int, int]:
        total = 0
        count = 0
        for entry in self.root.iterdir():
            if entry.name.startswith("."):
                continue
            if entry.is_symlink() or not entry.is_dir():
                raise RepositoryStorageError(
                    "Repository storage contains an unsafe entry."
                )
            self._repository_id(entry.name)
            count += 1
            total += self._tree_size(entry)
        return total, count

    def _staging_usage(self, *, exclude: Path | None = None) -> int:
        total = 0
        for entry in self.root.iterdir():
            if entry == exclude or not entry.name.startswith(".staging-"):
                continue
            if entry.is_symlink() or not entry.is_dir():
                raise RepositoryStorageError(
                    "Repository staging contains an unsafe entry."
                )
            total += self._tree_size(entry)
        return total

    def _extract(self, archive, destination: Path, *, max_stage_bytes: int) -> str:
        archive.seek(0)
        self._preflight_central_directory(archive)
        archive.seek(0)
        seen: set[str] = set()
        declared_total = 0
        compressed_total = 0
        file_count = 0
        try:
            with zipfile.ZipFile(archive) as zipped:
                entries = zipped.infolist()
                if not entries:
                    raise RepositoryStorageError("ZIP archive is empty.")
                if len(entries) > self.max_files + 1000:
                    raise RepositoryStorageError("ZIP archive contains too many entries.")
                root_prefix = self._common_archive_prefix(entries)
                validated: list[tuple[zipfile.ZipInfo, str]] = []
                casefold_paths: dict[str, str] = {}
                for info in entries:
                    raw_name = info.filename
                    if "\\" in raw_name or "\x00" in raw_name:
                        raise RepositoryStorageError("ZIP archive contains an unsafe path.")
                    raw_without_slash = (
                        raw_name[:-1] if raw_name.endswith("/") else raw_name
                    )
                    if not raw_without_slash:
                        raise RepositoryStorageError("ZIP archive contains an unsafe path.")
                    try:
                        validate_workspace_relative_path(raw_without_slash)
                    except ValueError as error:
                        raise RepositoryStorageError(
                            "ZIP archive contains an unsafe path."
                        ) from error
                    normalized = raw_without_slash if info.is_dir() else raw_name
                    if len(normalized.encode("utf-8")) > 1024 or len(normalized.split("/")) > 64:
                        raise RepositoryStorageError("ZIP archive contains an excessively long path.")
                    unix_mode = info.create_system in {3, 19}
                    mode = ((info.external_attr >> 16) & 0xFFFF) if unix_mode else 0
                    file_type = stat.S_IFMT(mode) if unix_mode else 0
                    if file_type == stat.S_IFLNK or (
                        file_type not in {0, stat.S_IFREG, stat.S_IFDIR}
                    ):
                        raise RepositoryStorageError(
                            "ZIP archive contains a symlink or special file."
                        )
                    if file_type == stat.S_IFDIR and not info.is_dir():
                        raise RepositoryStorageError(
                            "ZIP directory mode does not match its filename."
                        )
                    if file_type == stat.S_IFREG and info.is_dir():
                        raise RepositoryStorageError(
                            "ZIP file mode does not match its filename."
                        )
                    if info.is_dir() and (info.file_size != 0 or info.compress_size != 0):
                        raise RepositoryStorageError(
                            "ZIP directory entries cannot contain file data."
                        )
                    if info.flag_bits & 0x1:
                        raise RepositoryStorageError("Encrypted ZIP entries are not supported.")
                    self._validate_local_header(zipped, info)
                    if root_prefix and normalized == root_prefix and info.is_dir():
                        continue
                    if root_prefix and normalized.startswith(root_prefix + "/"):
                        normalized = normalized[len(root_prefix) + 1 :]
                    if not normalized:
                        continue
                    try:
                        relative = validate_workspace_relative_path(normalized).as_posix()
                    except ValueError as error:
                        raise RepositoryStorageError(
                            "ZIP archive contains an unsafe path."
                        ) from error
                    folded = relative.casefold()
                    if folded in seen:
                        raise RepositoryStorageError("ZIP archive contains duplicate paths.")
                    seen.add(folded)
                    parts = relative.split("/")
                    for index in range(1, len(parts) + 1):
                        current = "/".join(parts[:index])
                        previous = casefold_paths.get(current.casefold())
                        if previous is not None and previous != current:
                            raise RepositoryStorageError(
                                "ZIP archive contains conflicting case-insensitive paths."
                            )
                        casefold_paths[current.casefold()] = current
                    if not info.is_dir():
                        file_count += 1
                        declared_total += info.file_size
                        compressed_total += info.compress_size
                        if file_count > self.max_files:
                            raise RepositoryStorageError(
                                "ZIP archive contains too many files."
                            )
                        if declared_total > self.max_extracted_bytes:
                            raise RepositoryStorageError(
                                "ZIP archive exceeds the extracted-size limit."
                            )
                        if declared_total > max_stage_bytes:
                            raise RepositoryStorageQuotaError(
                                "Repository staging quota would be exceeded."
                            )
                        if info.file_size and (
                            info.compress_size == 0
                            or info.file_size
                            > max(1, info.compress_size) * self.max_compression_ratio
                        ):
                            raise RepositoryStorageError(
                                "ZIP archive exceeds the compression-ratio limit."
                            )
                    validated.append((info, relative))
                if file_count == 0:
                    raise RepositoryStorageError("ZIP archive contains no files.")
                if declared_total > max(1, compressed_total) * self.max_compression_ratio:
                    raise RepositoryStorageError(
                        "ZIP archive exceeds the compression-ratio limit."
                    )

                # Validate the complete path shape before creating any
                # directory or file. Implicit parent directories count as
                # entries so deeply nested or many-file archives cannot
                # create an excessive number of filesystem objects.
                structure_files: set[str] = set()
                structure_dirs: set[str] = set()
                for info, relative in validated:
                    if info.is_dir():
                        structure_dirs.add(relative)
                    else:
                        structure_files.add(relative)
                        parts = relative.split("/")
                        for index in range(1, len(parts)):
                            structure_dirs.add("/".join(parts[:index]))
                max_entries = self.max_files + 1000
                if (
                    len(structure_files) > self.max_files
                    or len(structure_files) + len(structure_dirs) > max_entries
                ):
                    raise RepositoryStorageError(
                        "ZIP archive exceeds the entry-count limit."
                    )
                file_folded = {path.casefold() for path in structure_files}
                for path in structure_dirs:
                    if path.casefold() in file_folded:
                        raise RepositoryStorageError(
                            "ZIP archive contains conflicting case-insensitive paths."
                        )

                actual_total = 0
                for info, relative in validated:
                    target = destination.joinpath(*relative.split("/"))
                    if info.is_dir():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.parent.resolve().relative_to(destination.resolve())
                        target.mkdir(exist_ok=True)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.parent.resolve().relative_to(destination.resolve())
                    hasher = hashlib.sha256()
                    written = 0
                    with zipped.open(info, "r") as source, target.open("xb") as output:
                        while chunk := source.read(64 * 1024):
                            written += len(chunk)
                            actual_total += len(chunk)
                            if actual_total > self.max_extracted_bytes:
                                raise RepositoryStorageError(
                                    "ZIP archive exceeds the extracted-size limit."
                                )
                            if actual_total > max_stage_bytes:
                                raise RepositoryStorageQuotaError(
                                    "Repository staging quota would be exceeded."
                                )
                            hasher.update(chunk)
                            output.write(chunk)
                    if written != info.file_size:
                        raise RepositoryStorageError("ZIP entry size did not match its metadata.")
                return self._tree_digest(destination)
        except RepositoryStorageError:
            raise
        except Exception as error:
            raise RepositoryStorageError("ZIP archive could not be safely read.") from error

    def _preflight_central_directory(self, archive) -> None:
        """Bound central-directory size and entry count before ZipFile parses it."""
        archive.seek(0, os.SEEK_END)
        archive_size = archive.tell()
        if archive_size < ZIP_EOCD_SIZE:
            raise RepositoryStorageError("Upload must be a valid ZIP archive.")
        # Match zipfile._EndRecData's selection of the last EOCD signature in
        # the final 64 KiB window. Do not skip a candidate that ZipFile itself
        # would use, or a malformed trailing EOCD could bypass this preflight.
        max_comment_start = max(archive_size - ZIP_MAX_COMMENT - ZIP_EOCD_SIZE, 0)
        archive.seek(max_comment_start)
        tail = archive.read(archive_size - max_comment_start)
        index = tail.rfind(ZIP_EOCD_SIGNATURE)
        if index < 0 or index + ZIP_EOCD_SIZE > len(tail):
            raise RepositoryStorageError("Upload must be a valid ZIP archive.")
        eocd_offset = max_comment_start + index
        fields = struct.unpack_from("<IHHHHIIH", tail, index)
        (
            _signature,
            disk_number,
            central_disk,
            entries_disk,
            entries_total,
            central_size,
            central_offset,
            comment_length,
        ) = fields
        if comment_length > archive_size - eocd_offset - ZIP_EOCD_SIZE:
            raise RepositoryStorageError("Upload must be a valid ZIP archive.")

        sentinel_fields = (
            entries_total == 0xFFFF
            or entries_disk == 0xFFFF
            or central_size == 0xFFFFFFFF
            or central_offset == 0xFFFFFFFF
        )
        locator_offset = eocd_offset - ZIP64_LOCATOR_SIZE
        locator_found = False
        if locator_offset >= 0:
            archive.seek(locator_offset)
            locator = archive.read(ZIP64_LOCATOR_SIZE)
            locator_found = (
                len(locator) == ZIP64_LOCATOR_SIZE
                and locator[:4] == ZIP64_LOCATOR_SIGNATURE
            )
        if locator_found:
            # zipfile always consults a Zip64 locator when present, even if
            # the classic EOCD fields were not sentinels. Mirror that choice
            # so the preflight bounds the same record ZipFile will use.
            zip64_disk, zip64_offset, total_disks = struct.unpack_from(
                "<IQI", locator, 4
            )
            if zip64_disk != 0 or total_disks != 1:
                raise RepositoryStorageError("Multi-disk ZIP archives are not supported.")
            absolute_zip64_offset = locator_offset - ZIP64_EOCD_SIZE
            if (
                absolute_zip64_offset < 0
                or absolute_zip64_offset + ZIP64_EOCD_SIZE > archive_size
                or zip64_offset > absolute_zip64_offset
            ):
                raise RepositoryStorageError("ZIP64 end record is invalid.")
            archive.seek(absolute_zip64_offset)
            end_record = archive.read(ZIP64_EOCD_SIZE)
            if (
                len(end_record) != ZIP64_EOCD_SIZE
                or end_record[:4] != ZIP64_EOCD_SIGNATURE
            ):
                raise RepositoryStorageError("ZIP64 end record is invalid.")
            (
                _zip64_signature,
                record_size,
                _made_by,
                _needed,
                zip64_disk_number,
                zip64_central_disk,
                zip64_entries_disk,
                entries_total,
                central_size,
                central_offset,
            ) = struct.unpack("<IQHHIIQQQQ", end_record)
            if (
                record_size < 44
                or absolute_zip64_offset + 12 + record_size != locator_offset
            ):
                raise RepositoryStorageError("ZIP64 end record is invalid.")
            if zip64_disk_number != 0 or zip64_central_disk != 0:
                raise RepositoryStorageError("Multi-disk ZIP archives are not supported.")
            if zip64_entries_disk != entries_total:
                raise RepositoryStorageError("ZIP central directory entry count is invalid.")
            central_end = absolute_zip64_offset
        else:
            if sentinel_fields:
                raise RepositoryStorageError("ZIP64 locator is missing.")
            if disk_number != 0 or central_disk != 0 or entries_disk != entries_total:
                raise RepositoryStorageError("Multi-disk ZIP archives are not supported.")
            central_end = eocd_offset

        if entries_total > self.max_files + 1000:
            raise RepositoryStorageError("ZIP archive contains too many entries.")
        if central_size > self.max_central_directory_bytes:
            raise RepositoryStorageError(
                "ZIP archive central directory exceeds the configured size limit."
            )
        if central_offset + central_size > central_end:
            raise RepositoryStorageError("ZIP archive central directory layout is invalid.")
        # ZipFile computes the actual central-directory start as
        # EOCD/Zip64-record offset minus central_size, allowing prepended data.
        # Read from that same computed location.
        central_start = central_end - central_size
        archive.seek(central_start)
        central = archive.read(central_size)
        if len(central) != central_size:
            raise RepositoryStorageError("ZIP archive central directory is truncated.")
        cursor = 0
        actual_entries = 0
        while cursor < len(central):
            if (
                cursor + ZIP_CENTRAL_HEADER_SIZE > len(central)
                or central[cursor : cursor + 4] != ZIP_CENTRAL_SIGNATURE
            ):
                raise RepositoryStorageError("ZIP archive central directory is malformed.")
            filename_length, extra_length, comment_length = struct.unpack_from(
                "<HHH", central, cursor + 28
            )
            record_size = (
                ZIP_CENTRAL_HEADER_SIZE
                + filename_length
                + extra_length
                + comment_length
            )
            if cursor + record_size > len(central):
                raise RepositoryStorageError("ZIP archive central directory is truncated.")
            actual_entries += 1
            if actual_entries > self.max_files + 1000:
                raise RepositoryStorageError("ZIP archive contains too many entries.")
            cursor += record_size
        if actual_entries != entries_total:
            raise RepositoryStorageError("ZIP archive central directory entry count is invalid.")

    @staticmethod
    def _common_archive_prefix(entries: list[zipfile.ZipInfo]) -> str | None:
        explicit_roots = {
            entry.filename.rstrip("/")
            for entry in entries
            if entry.is_dir() and "/" not in entry.filename.rstrip("/")
        }
        names = [entry.filename.rstrip("/") for entry in entries if entry.filename.rstrip("/")]
        for root in explicit_roots:
            if all(name == root or name.startswith(root + "/") for name in names):
                return root
        return None

    def _tree_digest(self, root: Path) -> str:
        entries: list[tuple[str, str, str | None]] = []
        seen: set[str] = set()
        entry_count = 0
        file_count = 0
        total_bytes = 0
        max_entries = self.max_files + 1000
        for current, directories, names in os.walk(
            root, topdown=True, followlinks=False, onerror=self._raise_walk_error
        ):
            current_path = Path(current)
            directories.sort()
            names.sort()
            for name in directories:
                path = current_path / name
                if path.is_symlink() or not path.is_dir():
                    raise RepositoryStorageError(
                        "Repository snapshot contains a symlink or unsafe entry."
                    )
                relative = path.relative_to(root).as_posix()
                try:
                    validate_workspace_relative_path(relative)
                except ValueError as error:
                    raise RepositoryStorageError(
                        "Repository snapshot contains an unsafe path."
                    ) from error
                folded = relative.casefold()
                if folded in seen:
                    raise RepositoryStorageError(
                        "Repository snapshot contains conflicting paths."
                    )
                seen.add(folded)
                entry_count += 1
                if entry_count > max_entries:
                    raise RepositoryStorageError(
                        "Repository snapshot exceeds the entry-count limit."
                    )
                entries.append(("D", relative, None))
            for name in names:
                path = current_path / name
                if path.is_symlink() or not path.is_file():
                    raise RepositoryStorageError(
                        "Repository snapshot contains a symlink or unsafe entry."
                    )
                relative = path.relative_to(root).as_posix()
                try:
                    validate_workspace_relative_path(relative)
                except ValueError as error:
                    raise RepositoryStorageError(
                        "Repository snapshot contains an unsafe path."
                    ) from error
                folded = relative.casefold()
                if folded in seen:
                    raise RepositoryStorageError(
                        "Repository snapshot contains conflicting paths."
                    )
                seen.add(folded)
                entry_count += 1
                if entry_count > max_entries:
                    raise RepositoryStorageError(
                        "Repository snapshot exceeds the entry-count limit."
                    )
                file_count += 1
                if file_count > self.max_files:
                    raise RepositoryStorageError(
                        "Repository snapshot exceeds the file-count limit."
                    )
                file_hash = hashlib.sha256()
                with path.open("rb") as source:
                    while chunk := source.read(64 * 1024):
                        total_bytes += len(chunk)
                        if total_bytes > self.max_extracted_bytes:
                            raise RepositoryStorageError(
                                "Repository snapshot exceeds the extracted-size limit."
                            )
                        file_hash.update(chunk)
                entries.append(("F", relative, file_hash.hexdigest()))
        return snapshot_tree_digest(entries)

    @staticmethod
    def _validate_local_header(
        zipped: zipfile.ZipFile, info: zipfile.ZipInfo
    ) -> None:
        stream = zipped.fp
        if stream is None:
            raise RepositoryStorageError("ZIP archive is not available.")
        stream.seek(info.header_offset)
        header = stream.read(30)
        if len(header) != 30:
            raise RepositoryStorageError("ZIP local header is truncated.")
        (
            signature,
            _version,
            flags,
            compression,
            _mtime,
            _mdate,
            local_crc,
            local_compressed,
            local_uncompressed,
            filename_length,
            extra_length,
        ) = struct.unpack("<IHHHHHIIIHH", header)
        if signature != 0x04034B50:
            raise RepositoryStorageError("ZIP local header signature is invalid.")
        if flags != info.flag_bits or compression != info.compress_type:
            raise RepositoryStorageError("ZIP local and central headers do not match.")
        filename_bytes = stream.read(filename_length)
        extra_bytes = stream.read(extra_length)
        if len(filename_bytes) != filename_length or len(extra_bytes) != extra_length:
            raise RepositoryStorageError("ZIP local header is truncated.")
        encoding = "utf-8" if flags & 0x800 else "cp437"
        try:
            local_name = filename_bytes.decode(encoding)
        except UnicodeDecodeError as error:
            raise RepositoryStorageError("ZIP local filename is invalid.") from error
        if local_name != info.filename:
            raise RepositoryStorageError("ZIP local and central filenames do not match.")

        descriptor_used = bool(flags & 0x8)
        original_local_sizes = (local_compressed, local_uncompressed)
        if 0xFFFFFFFF in original_local_sizes:
            zip64_sizes = LocalRepositorySnapshotStorage._zip64_local_sizes(
                extra_bytes,
                need_uncompressed=local_uncompressed == 0xFFFFFFFF,
                need_compressed=local_compressed == 0xFFFFFFFF,
            )
            if zip64_sizes is None:
                raise RepositoryStorageError("ZIP64 local header sizes are missing.")
            if local_uncompressed == 0xFFFFFFFF:
                local_uncompressed = zip64_sizes[0]
            if local_compressed == 0xFFFFFFFF:
                local_compressed = zip64_sizes[1]
        local_sizes = (local_compressed, local_uncompressed)
        central_sizes = (info.compress_size, info.file_size)
        if not descriptor_used:
            if local_crc != info.CRC:
                raise RepositoryStorageError("ZIP local and central CRC values do not match.")
            for local, central in zip(local_sizes, central_sizes):
                if local != 0xFFFFFFFF and local != central:
                    raise RepositoryStorageError("ZIP local and central sizes do not match.")
        else:
            for local, central in zip(local_sizes, central_sizes):
                if local not in {0, 0xFFFFFFFF, central}:
                    raise RepositoryStorageError("ZIP local and central sizes do not match.")
            if local_crc not in {0, info.CRC}:
                raise RepositoryStorageError("ZIP local and central CRC values do not match.")
            descriptor_offset = info.header_offset + 30 + filename_length + extra_length + info.compress_size
            stream.seek(descriptor_offset)
            descriptor = stream.read(24)
            if len(descriptor) < 12:
                raise RepositoryStorageError("ZIP data descriptor is truncated.")
            if descriptor[:4] == b"PK\x07\x08":
                descriptor = descriptor[4:]
            zip64 = 0xFFFFFFFF in original_local_sizes
            descriptor_size = 20 if zip64 else 12
            if len(descriptor) < descriptor_size:
                raise RepositoryStorageError("ZIP data descriptor is truncated.")
            descriptor_crc = struct.unpack_from("<I", descriptor, 0)[0]
            if zip64:
                descriptor_compressed, descriptor_uncompressed = struct.unpack_from(
                    "<QQ", descriptor, 4
                )
            else:
                descriptor_compressed, descriptor_uncompressed = struct.unpack_from(
                    "<II", descriptor, 4
                )
            if (
                descriptor_crc != info.CRC
                or descriptor_compressed != info.compress_size
                or descriptor_uncompressed != info.file_size
            ):
                raise RepositoryStorageError(
                    "ZIP data descriptor does not match the central directory."
                )

    @staticmethod
    def _zip64_local_sizes(
        extra: bytes, *, need_uncompressed: bool, need_compressed: bool
    ) -> tuple[int, int] | None:
        offset = 0
        while offset + 4 <= len(extra):
            field_id, field_size = struct.unpack_from("<HH", extra, offset)
            offset += 4
            end = offset + field_size
            if end > len(extra):
                return None
            if field_id == 0x0001:
                field = extra[offset:end]
                cursor = 0
                uncompressed = 0
                compressed = 0
                if need_uncompressed:
                    if cursor + 8 > len(field):
                        return None
                    uncompressed = struct.unpack_from("<Q", field, cursor)[0]
                    cursor += 8
                if need_compressed:
                    if cursor + 8 > len(field):
                        return None
                    compressed = struct.unpack_from("<Q", field, cursor)[0]
                return uncompressed, compressed
            offset = end
        return None

    @staticmethod
    def _make_read_only(root: Path) -> None:
        for current, directories, files in os.walk(root, topdown=False, followlinks=False):
            current_path = Path(current)
            for name in files:
                path = current_path / name
                if not path.is_symlink():
                    path.chmod(0o444)
            for name in directories:
                path = current_path / name
                if not path.is_symlink():
                    path.chmod(0o555)
            current_path.chmod(0o555)

    @staticmethod
    def _remove_tree(root: Path) -> None:
        for current, directories, files in os.walk(root, topdown=False, followlinks=False):
            current_path = Path(current)
            for name in files:
                path = current_path / name
                if not path.is_symlink():
                    path.chmod(0o600)
            for name in directories:
                path = current_path / name
                if not path.is_symlink():
                    path.chmod(0o700)
            current_path.chmod(0o700)
        shutil.rmtree(root)

    def snapshot_path(self, storage_ref: str, expected_digest: str) -> Path:
        if not isinstance(expected_digest, str) or not expected_digest:
            raise RepositoryStorageError("An expected snapshot digest is required.")
        repository_id = self._repository_id(storage_ref)
        candidate = self.root / repository_id
        if candidate.is_symlink():
            raise RepositoryStorageError("Repository snapshot is unavailable.")
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as error:
            raise RepositoryStorageError("Repository snapshot is unavailable.") from error
        try:
            resolved.relative_to(self.root)
        except ValueError as error:
            raise RepositoryStorageError("Repository snapshot is unavailable.") from error
        if not resolved.is_dir() or resolved.is_symlink():
            raise RepositoryStorageError("Repository snapshot is unavailable.")
        if self._tree_digest(resolved) != expected_digest:
            raise RepositoryStorageError("Repository snapshot digest verification failed.")
        return resolved

    def delete_snapshot(self, storage_ref: str, expected_digest: str) -> None:
        candidate = self.snapshot_path(storage_ref, expected_digest)
        self._remove_tree(candidate)

    def _staging_repository_id(self, name: str) -> str | None:
        prefix = ".staging-"
        if not name.startswith(prefix):
            return None
        suffix = name[len(prefix) :]
        if len(suffix) < 34 or suffix[-33] != "-":
            return None
        repository_id = suffix[:-33]
        suffix_uuid = suffix[-32:]
        if any(character not in "0123456789abcdef" for character in suffix_uuid):
            return None
        try:
            return self._repository_id(repository_id)
        except RepositoryStorageError:
            return None

    @staticmethod
    def _is_stale(path: Path, now: float, stale_after_seconds: float) -> bool:
        try:
            return now - path.lstat().st_mtime >= stale_after_seconds
        except OSError:
            return False

    @staticmethod
    def _open_and_lock_existing(path: Path) -> int | None:
        if path.is_symlink() or not path.is_file():
            return None
        try:
            descriptor = os.open(path, os.O_RDWR)
        except OSError:
            return None
        try:
            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b"\x00")
            if not _try_lock_fd(descriptor):
                _release_lock_fd(descriptor)
                return None
            return descriptor
        except OSError:
            _release_lock_fd(descriptor)
            return None

    def recover_stale_artifacts(self, *, stale_after_seconds: float = 3_600.0) -> int:
        """Remove old staging/lock artifacts only when no process holds the lock.

        Active intakes hold an OS advisory lock on their repository lock file.
        Recovery acquires that same non-blocking lock before deleting anything,
        and never removes artifacts newer than the stale threshold. This is
        reliable for local filesystems with working advisory locks; shared
        filesystems that do not provide working locks must not run multiple
        writers without an external coordinator.
        """
        if stale_after_seconds < 0:
            raise ValueError("stale_after_seconds cannot be negative.")
        now = time.time()
        removed = 0
        try:
            entries = sorted(self.root.iterdir(), key=lambda entry: entry.name)
        except OSError:
            logger.warning("Failed to scan repository storage for stale artifacts.", exc_info=True)
            return 0
        for entry in entries:
            name = entry.name
            try:
                if name.startswith(".staging-"):
                    if not self._is_stale(entry, now, stale_after_seconds):
                        continue
                    repository_id = self._staging_repository_id(name)
                    if repository_id is None or entry.is_symlink() or not entry.is_dir():
                        continue
                    lock_path = self.root / f".{repository_id}.lock"
                    if lock_path.exists() or lock_path.is_symlink():
                        descriptor = self._open_and_lock_existing(lock_path)
                        if descriptor is None:
                            continue
                        try:
                            self._remove_tree(entry)
                        finally:
                            _release_lock_fd(descriptor)
                        try:
                            lock_path.unlink(missing_ok=True)
                        except OSError:
                            logger.warning(
                                "Failed to remove stale repository lock %s.", lock_path
                            )
                        removed += 1
                    else:
                        self._remove_tree(entry)
                        removed += 1
                elif name.startswith(".") and name.endswith(".lock"):
                    repository_id = name[1:-5]
                    try:
                        self._repository_id(repository_id)
                    except RepositoryStorageError:
                        continue
                    if (
                        not self._is_stale(entry, now, stale_after_seconds)
                        or entry.is_symlink()
                        or not entry.is_file()
                    ):
                        continue
                    descriptor = self._open_and_lock_existing(entry)
                    if descriptor is None:
                        continue
                    _release_lock_fd(descriptor)
                    entry.unlink(missing_ok=True)
                    removed += 1
            except Exception:
                logger.warning(
                    "Failed to recover repository storage artifact %s.",
                    entry,
                    exc_info=True,
                )
        if removed:
            logger.info("Recovered %d stale repository storage artifacts.", removed)
        return removed
