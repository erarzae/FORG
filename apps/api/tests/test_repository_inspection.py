from pathlib import Path

import pytest

from forg_api.repository_inspection import (
    LocalReadOnlyWorkspace,
    RepositoryInspectionService,
)


def write_file(root: Path, relative_path: str, content: str | bytes) -> Path:
    target = root / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        target.write_bytes(content)
    else:
        target.write_text(content, encoding="utf-8")
    return target


def test_inspection_detects_python_javascript_manifests_and_structure(
    tmp_path: Path,
) -> None:
    write_file(
        tmp_path,
        "pyproject.toml",
        '[project]\ndependencies = ["fastapi"]\n[project.optional-dependencies]\ntest = ["pytest"]\n',
    )
    write_file(
        tmp_path,
        "package.json",
        '{"scripts":{"test":"vitest run"},"dependencies":{"next":"*","react":"*"}}',
    )
    write_file(tmp_path, "src/main.py", "from fastapi import FastAPI\napp = FastAPI()\n")
    write_file(tmp_path, "apps/web/src/index.tsx", "export const view = 'ok';\n")
    write_file(tmp_path, "apps/web/src/legacy.js", "module.exports = {};\n")
    write_file(tmp_path, "tests/test_main.py", "def test_health():\n    assert True\n")

    result = RepositoryInspectionService(LocalReadOnlyWorkspace(tmp_path)).inspect()

    assert "Python" in result.detected_languages
    assert "JavaScript" in result.detected_languages
    assert "TypeScript" in result.detected_languages
    assert "FastAPI" in result.frameworks
    assert "React" in result.frameworks
    assert "Next.js" in result.frameworks
    assert "pyproject.toml" in result.dependency_manifests
    assert "package.json" in result.dependency_manifests
    assert "src/" in result.structure
    assert "src/main.py" in result.important_files
    assert "tests/test_main.py" in result.test_files
    assert "python3 -m pytest" in result.test_commands
    assert "npm test" in result.test_commands
    assert any(item.path == "src/main.py" for item in result.inspected_source_files)


def test_inspection_excludes_environment_credentials_and_redacts_source_secrets(
    tmp_path: Path,
) -> None:
    write_file(tmp_path, ".env", "API_KEY=do-not-return-this\n")
    write_file(tmp_path, ".env.local", "password=also-secret\n")
    write_file(tmp_path, "credentials.json", '{"token":"credential-secret"}')
    write_file(tmp_path, "keys/id_rsa", "private key contents")
    write_file(
        tmp_path,
        "src/settings.py",
        'API_KEY = "source-secret value"\naccess_token = "another-secret"\n',
    )

    result = RepositoryInspectionService(LocalReadOnlyWorkspace(tmp_path)).inspect()
    serialized = result.model_dump_json()

    assert not any(path.startswith(".env") for path in result.structure)
    assert not any("credential" in path for path in result.structure)
    assert not any("id_rsa" in path for path in result.structure)
    assert "do-not-return-this" not in serialized
    assert "also-secret" not in serialized
    assert "credential-secret" not in serialized
    assert "source-secret value" not in serialized
    assert "another-secret" not in serialized
    assert "[REDACTED]" in serialized


def test_inspection_skips_binary_and_oversized_source_files(tmp_path: Path) -> None:
    write_file(tmp_path, "src/binary.py", b"print('not text')\x00\xff")
    write_file(tmp_path, "src/large.py", "x" * 140_000)
    write_file(tmp_path, "src/normal.py", "VALUE = 1\n")

    result = RepositoryInspectionService(LocalReadOnlyWorkspace(tmp_path)).inspect()
    inspected_paths = {item.path for item in result.inspected_source_files}

    assert "src/normal.py" in inspected_paths
    assert "src/binary.py" not in inspected_paths
    assert "src/large.py" not in inspected_paths


def test_inspection_rejects_path_traversal(tmp_path: Path) -> None:
    workspace = LocalReadOnlyWorkspace(tmp_path)

    with pytest.raises(ValueError, match="inside the workspace"):
        workspace.read_text("../outside.txt", 1_000)
    with pytest.raises(ValueError, match="inside the workspace"):
        workspace.read_text("src/../../outside.txt", 1_000)


def test_inspection_does_not_follow_symlink_outside_workspace(
    tmp_path: Path,
) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("SECRET_OUTSIDE_CONTENT = True\n", encoding="utf-8")
    link = workspace_root / "escaped.py"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"Symlink creation is unavailable: {error}")

    workspace = LocalReadOnlyWorkspace(workspace_root)
    result = RepositoryInspectionService(workspace).inspect()

    assert "escaped.py" not in list(workspace.iter_files())
    assert not result.inspected_source_files
    assert workspace.read_text("escaped.py", 1_000) is None


def test_inspection_rejects_symlink_entries_without_platform_symlink_support(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    linked = write_file(tmp_path, "escaped.py", "OUTSIDE_CONTENT = True\n")
    original_is_symlink = Path.is_symlink

    def marked_as_symlink(path: Path) -> bool:
        return path == linked or original_is_symlink(path)

    monkeypatch.setattr(Path, "is_symlink", marked_as_symlink)
    workspace = LocalReadOnlyWorkspace(tmp_path)
    result = RepositoryInspectionService(workspace).inspect()

    assert "escaped.py" not in list(workspace.iter_files())
    assert workspace.read_text("escaped.py", 1_000) is None
    assert not result.inspected_source_files


def test_inspection_is_read_only(tmp_path: Path) -> None:
    original = write_file(tmp_path, "src/module.py", "VALUE = 1\n")
    before = {
        path.relative_to(tmp_path).as_posix(): path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file() and not path.is_symlink()
    }

    RepositoryInspectionService(LocalReadOnlyWorkspace(tmp_path)).inspect()

    after = {
        path.relative_to(tmp_path).as_posix(): path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file() and not path.is_symlink()
    }
    assert original.read_text(encoding="utf-8") == "VALUE = 1\n"
    assert after == before
