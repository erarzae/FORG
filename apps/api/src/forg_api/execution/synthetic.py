"""FORG's own test repositories, the only ones that real test executions may use."""

import hashlib
from io import BytesIO
from pathlib import Path, PurePosixPath
import re
import zipfile

from forg_api.repositories.storage import snapshot_tree_digest

# Part of the source tree, not of an installed package.
ROOT = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "repositories"


def names() -> list[str]:
    return sorted(item.name for item in ROOT.iterdir() if item.is_dir())


def load(name: str) -> dict[str, bytes]:
    """Read one of them. A name is never a path, so nothing else can be read."""
    if not re.fullmatch(r"[a-z]+(?:-[a-z]+)*", name) or name not in names():
        raise ValueError("There is no synthetic repository with this name.")
    folder = ROOT / name
    files = {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file() and not path.is_symlink()
    }
    return {path: content for path, content in files.items() if "__pycache__" not in path}


def archive(files: dict[str, bytes]) -> bytes:
    output = BytesIO()
    with zipfile.ZipFile(output, "w") as target:
        for path, content in sorted(files.items()):
            target.writestr(zipfile.ZipInfo(path), content)
    return output.getvalue()


def snapshot_digest(files: dict[str, bytes]) -> str:
    """The digest that a stored snapshot of exactly these files has."""
    entries: dict[str, tuple[str, str, str | None]] = {}
    for path, content in files.items():
        entries[path] = ("F", path, hashlib.sha256(content).hexdigest())
        for parent in PurePosixPath(path).parents:
            if (name := parent.as_posix()) != ".":
                entries[name] = ("D", name, None)
    return snapshot_tree_digest(list(entries.values()))
