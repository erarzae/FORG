"""Turns a verified repository snapshot into an upload that a sandbox can check.

Nothing here contacts a provider. The files travel as one archive in several parts.
A fixed command then checks every hash inside the sandbox and only at the end moves
the files to the workspace, so a partial upload never becomes a usable workspace.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
import gzip
import hashlib
from io import BytesIO
import os
from pathlib import Path
import stat
import tarfile

from forg_api.execution.sandbox.models import (
    RUN_USER,
    STAGING_ROOT,
    RootSandboxCommand,
    SandboxFile,
)
from forg_api.repositories.storage import snapshot_tree_digest
from forg_api.repository_inspection.service import HIGH_CONFIDENCE_SECRET
from forg_api.repository_inspection.workspace import (
    is_sensitive_path,
    validate_workspace_relative_path,
)

WORKSPACE_ROOT = "/workspace"
# Only root can enter this directory. It keeps FORG's own copy of the snapshot, which
# code from the repository can therefore never change.
TRUSTED_ROOT = "/var/lib/forg"
SOURCE_ROOT = f"{TRUSTED_ROOT}/source"
# The home directory of the user that runs code from the repository.
RUN_HOME = "/var/lib/forg-run"
RUN_ENVIRONMENT = {
    "HOME": RUN_HOME,
    "CI": "1",
    # The image picks tool versions with mise; a repository must not configure it.
    "MISE_IGNORED_CONFIG_PATHS": WORKSPACE_ROOT,
    "MISE_OFFLINE": "1",
    "NO_COLOR": "1",
    # Python then leaves no compiled files in the workspace.
    "PYTHONPYCACHEPREFIX": f"{RUN_HOME}/pycache",
    "NPM_CONFIG_AUDIT": "false",
    "NPM_CONFIG_FUND": "false",
    "NPM_CONFIG_OFFLINE": "true",
    "NPM_CONFIG_UPDATE_NOTIFIER": "false",
}
INSTALL_TIMEOUT_SECONDS = 120

# Directories that hold credentials or version-control internals.
WITHHELD_DIRECTORIES = {
    ".aws",
    ".azure",
    ".git",
    ".hg",
    ".kube",
    ".ssh",
    ".svn",
    "credentials",
    "keys",
    "private",
    "secrets",
}
# Any fixed time works; some packaging tools reject dates before 1980.
_MODIFIED = 946_684_800

# Exit codes: 21 parts, 22 archive hash, 23 unpacking, 24 unexpected entries,
# 25 file hashes, 26 workspace already in use, 27 files and hash list differ.
#
# Every program is named by its full path, and find's own exit status is checked,
# because in a pipe or a bare $(...) test a failed search would look like no results.
INSTALL_SCRIPT = """\
set -eu
PATH=/usr/bin:/bin
LC_ALL=C
export PATH LC_ALL
unset TAR_OPTIONS
umask 022
staging=$1 workspace=$2 digest=$3 parts=$4 files=$5
trusted=$6 home=$7 owner=$8
cd "$staging"
/usr/bin/find parts -mindepth 1 > uploaded || exit 21
[ "$(/usr/bin/wc -l < uploaded)" -eq "$parts" ] || exit 21
/usr/bin/cat parts/part-* > archive
printf '%s  archive\\n' "$digest" | /usr/bin/sha256sum -c --status - || exit 22
/usr/bin/mkdir unpacked
/usr/bin/tar -x -I /usr/bin/gzip -f archive -C unpacked \\
  --no-same-owner --no-same-permissions || exit 23
/usr/bin/find unpacked ! -type f ! -type d > special || exit 24
[ ! -s special ] || exit 24
(cd unpacked/files && /usr/bin/find . -type f) > present || exit 24
[ "$(/usr/bin/wc -l < present)" -eq "$files" ] || exit 24
/usr/bin/cut -c67- unpacked/SHA256SUMS > listed || exit 27
/usr/bin/sort -o present present || exit 27
/usr/bin/sort -o listed listed || exit 27
/usr/bin/cmp -s present listed || exit 27
(cd unpacked/files && /usr/bin/sha256sum -c --status --strict ../SHA256SUMS) || exit 25
/usr/bin/rmdir "$workspace" 2>/dev/null || true
for target in "$workspace" "$trusted" "$home"; do
  if [ -e "$target" ] || [ -L "$target" ]; then exit 26; fi
done
/usr/bin/mkdir -m 0700 "$trusted" "$home"
/usr/bin/cp -a -T unpacked/files copy
/usr/bin/mv -T unpacked/files "$trusted/source"
/usr/bin/chown -R "$owner" copy "$home"
/usr/bin/mv -T copy "$workspace"
cd /
/usr/bin/rm -rf "$staging"
"""


class RepositoryTransferError(ValueError):
    """The snapshot must not be transferred. ``code`` is safe to store."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class TransferLimits:
    max_files: int = 5_000
    max_directories: int = 1_000
    max_file_bytes: int = 8 * 1024 * 1024
    max_total_bytes: int = 64 * 1024 * 1024
    # Small parts keep each request short, so cancellation is noticed between them.
    part_bytes: int = 4 * 1024 * 1024


@dataclass(frozen=True)
class RepositoryBundle:
    """One snapshot, ready to upload."""

    snapshot_digest: str
    archive_digest: str
    file_count: int
    total_bytes: int
    # Files left out because they are, or contain, credentials.
    withheld_count: int
    # What was packed, by path.
    files: Mapping[str, bytes] = field(repr=False)
    parts: tuple[bytes, ...] = field(repr=False)

    def uploads(self) -> list[SandboxFile]:
        return [
            SandboxFile(path=f"{STAGING_ROOT}/parts/part-{index:04}", content=part)
            for index, part in enumerate(self.parts)
        ]

    def install_command(self) -> RootSandboxCommand:
        """Runs as root, and runs nothing from the repository.

        It needs root because the uploaded files, and the parent of the workspace,
        belong to root.
        """
        return RootSandboxCommand(
            argv=(
                "/bin/sh",
                "-c",
                INSTALL_SCRIPT,
                "forg-install",
                STAGING_ROOT,
                WORKSPACE_ROOT,
                self.archive_digest,
                str(len(self.parts)),
                str(self.file_count),
                TRUSTED_ROOT,
                RUN_HOME,
                RUN_USER,
            ),
            timeout_seconds=INSTALL_TIMEOUT_SECONDS,
            max_output_bytes=4096,
        )


def build_bundle(
    root: Path, snapshot_digest: str, limits: TransferLimits = TransferLimits()
) -> RepositoryBundle:
    """Read a snapshot once and pack exactly the bytes that were checked.

    The digest is computed again from what was read, so a file that changed after any
    earlier check is refused, never sent.
    """
    entries: list[tuple[str, str, str | None]] = []
    directories: list[str] = []
    files: dict[str, bytes] = {}
    withheld = 0
    total = 0
    pending = [(root, "", False)]
    try:
        while pending:
            directory, prefix, withhold = pending.pop()
            for item in sorted(os.scandir(directory), key=lambda entry: entry.name):
                relative = prefix + item.name
                path = Path(item.path)
                _check_entry(relative, path)
                hidden = withhold or is_sensitive_path(relative)
                if item.is_dir(follow_symlinks=False):
                    hidden = hidden or item.name.lower() in WITHHELD_DIRECTORIES
                    entries.append(("D", relative, None))
                    if not hidden:
                        directories.append(relative)
                    if len(entries) > limits.max_files + limits.max_directories:
                        raise RepositoryTransferError("repository_too_large")
                    pending.append((path, f"{relative}/", hidden))
                    continue
                content = _read(path, limits.max_file_bytes)
                entries.append(("F", relative, hashlib.sha256(content).hexdigest()))
                if len(entries) > limits.max_files + limits.max_directories:
                    raise RepositoryTransferError("repository_too_large")
                if hidden or contains_credential(content):
                    withheld += 1
                    continue
                files[relative] = content
                total += len(content)
                if len(files) > limits.max_files or total > limits.max_total_bytes:
                    raise RepositoryTransferError("repository_too_large")
    except OSError:
        raise RepositoryTransferError("repository_unavailable") from None
    if snapshot_tree_digest(entries) != snapshot_digest:
        raise RepositoryTransferError("repository_unavailable")
    if not files:
        raise RepositoryTransferError("repository_empty")

    archive = pack(directories, files)
    return RepositoryBundle(
        snapshot_digest=snapshot_digest,
        archive_digest=hashlib.sha256(archive).hexdigest(),
        file_count=len(files),
        total_bytes=total,
        withheld_count=withheld,
        files=files,
        parts=tuple(
            archive[start : start + limits.part_bytes]
            for start in range(0, len(archive), limits.part_bytes)
        ),
    )


def _check_entry(relative: str, path: Path) -> None:
    try:
        validate_workspace_relative_path(relative)
    except ValueError:
        raise RepositoryTransferError("repository_unsafe") from None
    if path.is_symlink() or path.is_junction():
        raise RepositoryTransferError("repository_unsafe")


def _read(path: Path, limit: int) -> bytes:
    """Read one regular file without following a link that replaced it."""
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    # Without these, opening a link or a pipe that replaced the file could follow or hang.
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if not stat.S_ISREG(path.lstat().st_mode):
        raise RepositoryTransferError("repository_unsafe")
    with os.fdopen(os.open(path, flags), "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise RepositoryTransferError("repository_unsafe")
        content = source.read(limit + 1)
    if len(content) > limit:
        raise RepositoryTransferError("repository_too_large")
    return content


def contains_credential(content: bytes) -> bool:
    text = content.decode("latin-1")
    if "-----BEGIN " in text and "PRIVATE KEY-----" in text:
        return True
    return HIGH_CONFIDENCE_SECRET.search(text) is not None


def pack(
    directories: list[str], files: Mapping[str, bytes], lists: Mapping[str, bytes] = {}
) -> bytes:
    """Build the same archive for the same files: only plain files and directories."""
    sums = "".join(
        f"{hashlib.sha256(content).hexdigest()}  ./{path}\n"
        for path, content in sorted(files.items())
    ).encode("utf-8")
    output = BytesIO()
    with (
        gzip.GzipFile(fileobj=output, mode="wb", compresslevel=6, mtime=0) as compressed,
        tarfile.open(
            fileobj=compressed, mode="w", format=tarfile.GNU_FORMAT, encoding="utf-8"
        ) as archive,
    ):

        def add(name: str, content: bytes | None) -> None:
            info = tarfile.TarInfo(name)
            info.mtime = _MODIFIED
            if content is None:
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                archive.addfile(info)
            else:
                info.size, info.mode = len(content), 0o644
                archive.addfile(info, BytesIO(content))

        add("files", None)
        for path in sorted(directories):
            add(f"files/{path}", None)
        for path, content in sorted(files.items()):
            add(f"files/{path}", content)
        add("SHA256SUMS", sums)
        for name, content in lists.items():
            add(name, content)
    return output.getvalue()
