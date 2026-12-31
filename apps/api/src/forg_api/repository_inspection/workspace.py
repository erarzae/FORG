from collections.abc import Iterable, Iterator
import hashlib
from pathlib import Path, PurePosixPath, PureWindowsPath
import platform
import re
from typing import Protocol


IGNORED_DIRECTORIES = {
    ".git",
    ".hg",
    ".svn",
    ".idea",
    ".next",
    ".pytest_cache",
    ".mypy_cache",
    ".angular",
    ".parcel-cache",
    ".sass-cache",
    ".svelte-kit",
    ".ruff_cache",
    ".turbo",
    ".aws",
    ".azure",
    ".cache",
    ".kube",
    ".ssh",
    ".tox",
    ".vite",
    ".vercel",
    ".output",
    "credentials",
    "keys",
    "private",
    "secrets",
    "__pycache__",
    "__pypackages__",
    "build",
    "bin",
    "bower_components",
    "cache",
    "coverage",
    "data",
    "DerivedData",
    "dist",
    "generated",
    "htmlcov",
    "logs",
    "node_modules",
    "obj",
    "out",
    "parcel-cache",
    "pip-wheel-metadata",
    "playwright-report",
    "pods",
    "site-packages",
    "test-results",
    "target",
    "temp",
    "tmp",
    "venv",
    ".venv",
    "vendor",
    "runtime",
    "storybook-static",
    "wheelhouse",
    "wheels",
}

SENSITIVE_SUFFIXES = {
    ".asc",
    ".der",
    ".jks",
    ".key",
    ".p12",
    ".p7b",
    ".pfx",
    ".pem",
    ".tfstate",
    ".tfstate.backup",
}
SENSITIVE_NAME_PARTS = {
    "credential",
    "credentials",
    "secret",
    "secrets",
    "token",
    "tokens",
    "password",
    "private",
    "privatekey",
    "private_key",
}


class ReadOnlyWorkspace(Protocol):
    """Narrow capability interface; implementations expose no write or exec API."""

    @property
    def workspace_name(self) -> str: ...

    @property
    def repository_id(self) -> str: ...

    def iter_files(self) -> Iterable[str]: ...

    def read_text(self, relative_path: str, max_bytes: int) -> str | None: ...


def validate_workspace_relative_path(relative_path: str) -> PurePosixPath:
    if (
        not relative_path
        or relative_path != relative_path.strip()
        or "\\" in relative_path
        or "\x00" in relative_path
        or any(ord(char) < 32 for char in relative_path)
    ):
        raise ValueError("Inspection paths must be safe relative POSIX paths.")

    posix_path = PurePosixPath(relative_path)
    windows_path = PureWindowsPath(relative_path)
    if (
        posix_path.is_absolute()
        or windows_path.is_absolute()
        or windows_path.drive
        or relative_path.startswith("~")
        or any(part in {"", ".", ".."} for part in relative_path.split("/"))
    ):
        raise ValueError("Inspection paths must remain inside the workspace.")
    parts = relative_path.split("/")
    if any(":" in part or part.endswith((" ", ".")) for part in parts):
        raise ValueError("Inspection paths contain unsafe path components.")
    reserved_names = {"CON", "PRN", "AUX", "NUL"}
    reserved_names.update(f"COM{index}" for index in range(1, 10))
    reserved_names.update(f"LPT{index}" for index in range(1, 10))
    if any(part.split(".", 1)[0].rstrip(" .").upper() in reserved_names for part in parts):
        raise ValueError("Inspection paths contain reserved filenames.")
    return posix_path


def is_sensitive_path(relative_path: str) -> bool:
    path = PurePosixPath(relative_path)
    name = path.name.lower()
    if name == ".env" or name.startswith(".env."):
        return True
    if name in {
        "credentials",
        "credentials.json",
        ".netrc",
        ".npmrc",
        ".pypirc",
        "dockerconfig.json",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "id_rsa",
        "secrets",
        "secrets.json",
        "service-account.json",
        "token",
        "token.json",
    }:
        return True
    if path.suffix.lower() in SENSITIVE_SUFFIXES:
        return True
    name_parts = set(re.split(r"[._-]+", name))
    return bool(name_parts & SENSITIVE_NAME_PARTS)


def running_in_wsl() -> bool:
    """Whether this process runs in WSL, where Windows drives are under ``/mnt``."""
    return platform.system() == "Linux" and "microsoft" in platform.release().lower()


def local_path(configured: str | Path) -> Path:
    """Return a configured path as this process must open it.

    One ``.env`` serves an API started from Windows or from WSL, but WSL would read
    ``C:/project`` as a relative path. There it means ``/mnt/c/project``.
    """
    if running_in_wsl():
        windows = PureWindowsPath(configured)
        if re.fullmatch(r"[A-Za-z]:", windows.drive) and windows.root:
            return Path("/mnt", windows.drive[0].lower(), *windows.parts[1:])
    return Path(configured)


def _identity_path(resolved: Path) -> str:
    """Name a directory the same way from Windows and from WSL.

    The identity selects the repository's index records, so it must not depend on
    which of the two the API was started from.
    """
    if running_in_wsl():
        match = re.fullmatch(r"/mnt/([a-z])(/.*)?", resolved.as_posix())
        if match:
            return str(PureWindowsPath(f"{match[1]}:{match[2] or '/'}"))
    return str(resolved)


class LocalReadOnlyWorkspace:
    """Read-only adapter pinned to one trusted, server-configured workspace root."""

    def __init__(self, root: str | Path, max_entries: int = 5_000) -> None:
        try:
            resolved_root = local_path(root).expanduser().resolve(strict=True)
        except (OSError, RuntimeError) as error:
            raise ValueError("The configured workspace is unavailable.") from error
        if not resolved_root.is_dir():
            raise ValueError("The configured workspace is unavailable.")
        self._root = resolved_root
        self._name = resolved_root.name or "workspace"
        self._max_entries = max_entries
        self._enumeration_truncated = False
        self._repository_id = hashlib.sha256(
            _identity_path(resolved_root).casefold().encode("utf-8")
        ).hexdigest()[:32]

    @property
    def workspace_name(self) -> str:
        return self._name

    @property
    def repository_id(self) -> str:
        """Stable opaque identity for this configured local repository root."""
        return self._repository_id

    @property
    def enumeration_truncated(self) -> bool:
        return self._enumeration_truncated

    def iter_files(self) -> Iterator[str]:
        pending = [self._root]
        processed = 0
        truncated = False
        self._enumeration_truncated = False
        while pending and processed < self._max_entries:
            directory = pending.pop()
            try:
                children = sorted(directory.iterdir(), key=lambda item: item.name.lower())
            except OSError:
                continue
            for child in children:
                if processed >= self._max_entries:
                    truncated = True
                    break
                processed += 1
                try:
                    if child.is_symlink():
                        continue
                    relative = child.relative_to(self._root).as_posix()
                    try:
                        validate_workspace_relative_path(relative)
                    except ValueError:
                        continue
                    if is_sensitive_path(relative):
                        continue
                    if child.is_dir():
                        lowered_name = child.name.lower()
                        generated_metadata = lowered_name.endswith(
                            (".egg-info", ".dist-info")
                        )
                        if (
                            lowered_name
                            not in {name.lower() for name in IGNORED_DIRECTORIES}
                            and not generated_metadata
                        ):
                            pending.append(child)
                        continue
                    if child.is_file():
                        yield relative
                except (OSError, ValueError, RuntimeError):
                    continue
        self._enumeration_truncated = truncated or bool(pending)

    def contains(self, relative_path: str) -> bool:
        """Whether this is a file, also in folders that are not listed."""
        candidate = self._root
        try:
            for part in validate_workspace_relative_path(relative_path).parts:
                candidate = candidate / part
                if candidate.is_symlink():
                    return False
            return candidate.is_file()
        except (OSError, ValueError):
            return False

    def read_text(self, relative_path: str, max_bytes: int) -> str | None:
        posix_path = validate_workspace_relative_path(relative_path)
        if is_sensitive_path(posix_path.as_posix()):
            return None

        candidate = self._root
        try:
            for part in posix_path.parts:
                candidate = candidate / part
                if candidate.is_symlink():
                    return None
            resolved = candidate.resolve(strict=True)
            resolved.relative_to(self._root)
            if not resolved.is_file() or resolved.stat().st_size > max_bytes:
                return None
            data = resolved.read_bytes()
        except (OSError, ValueError, RuntimeError):
            return None

        if len(data) > max_bytes or b"\x00" in data:
            return None
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return None
