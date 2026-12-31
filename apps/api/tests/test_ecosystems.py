"""What FORG finds out about each synthetic repository."""

import json
from pathlib import Path

import pytest

from forg_api.repository_inspection import LocalReadOnlyWorkspace, RepositoryInspectionService
from forg_api.repository_inspection.ecosystems import (
    ECOSYSTEMS,
    DetectedProject,
    JavaScript,
    RepositoryFiles,
    RepositoryProfile,
    check_kind,
    detect,
    syntax_checks,
)
from forg_api.execution.synthetic import ROOT, load, names


def profile(files: dict[str, bytes]) -> RepositoryProfile:
    return detect(RepositoryFiles.of(files))


def only(name: str) -> DetectedProject:
    [project] = profile(load(name)).projects
    return project


def checks(project: DetectedProject) -> dict[str, tuple[str, ...]]:
    return {" ".join(check.argv): check.needs for check in project.checks}


def package(**content: object) -> dict[str, bytes]:
    return {"package.json": json.dumps(content).encode()}


# --- Whole repositories ---------------------------------------------------------------


def test_node_service() -> None:
    project = only("node-service")
    assert project.languages == ("JavaScript",) and project.dependencies == "none"
    assert project.entry_points == ("src/server.js",)
    assert checks(project) == {"npm run test": (), "npm run build": ()}


def test_python_service() -> None:
    project = only("python-service")
    assert project.ecosystem == "Python" and project.dependencies == "none"
    assert project.manifests == ("pyproject.toml",)
    assert checks(project) == {"python3 -m unittest discover -s tests": ()}


def test_two_projects_in_one_repository() -> None:
    web, api = profile(load("mixed-app")).projects
    assert (web.root, web.languages, checks(web)) == ("web", ("TypeScript",), {"npm run test": ()})
    assert (api.root, api.languages) == ("api", ("Python",))
    [check] = api.checks
    assert check.argv[-1] == "tests" and check.working_directory == "api"


@pytest.mark.parametrize(
    ("name", "frameworks", "manager", "lockfile", "missing", "blocked"),
    [
        ("react-vite", {"React"}, "pnpm", "pnpm-lock.yaml", "vite", "npm run build"),
        ("next-app", {"Next.js", "React"}, "Yarn", "yarn.lock", "next", "npm run typecheck"),
        ("express-api", {"Express"}, "npm", "package-lock.json", "express", "npm run test"),
        ("fastapi-app", {"FastAPI"}, "uv", "uv.lock", "fastapi", "python3 -m pytest"),
        ("django-site", {"Django"}, "pip", None, "django", None),
        ("flask-app", {"Flask"}, "Pipenv", "Pipfile.lock", "flask", None),
    ],
)
def test_frameworks_with_missing_packages(
    name: str, frameworks: set[str], manager: str, lockfile: str | None, missing: str,
    blocked: str | None,
) -> None:
    project = only(name)
    assert set(project.frameworks) == frameworks and project.package_manager == manager
    assert project.lockfiles == ((lockfile,) if lockfile else ())
    assert project.dependencies == "missing" and missing in project.missing_dependencies
    # Nothing that needs packages is offered as something that can run.
    assert all(check.needs for check in project.checks)
    assert blocked is None or blocked in checks(project)


def test_requirement_files_are_parsed() -> None:
    assert only("django-site").missing_dependencies == ("django", "psycopg", "pytest-django")
    assert only("fastapi-app").missing_dependencies == (
        "fastapi", "pydantic", "pytest", "ruff", "uvicorn",
    )
    assert only("fastapi-app").build_systems == ("hatchling",)


def test_a_repository_without_manifests() -> None:
    found = profile(load("no-manifest"))
    assert {project.ecosystem for project in found.projects} == {e.name for e in ECOSYSTEMS}
    for project in found.projects:
        # A file called next-steps.js does not make it a Next.js project.
        assert project.frameworks == project.manifests == project.checks == ()


def test_a_broken_manifest_is_reported_and_blocks_checks() -> None:
    projects = profile(load("broken-manifest")).projects
    assert {(project.root, project.dependencies) for project in projects} == {
        (".", "unknown"), ("service", "unknown"),
    }
    assert all(project.problems and not project.checks for project in projects)


def test_several_lockfiles_are_a_problem() -> None:
    project = only("several-lockfiles")
    assert project.lockfiles == ("package-lock.json", "yarn.lock")
    assert any("npm, Yarn" in problem for problem in project.problems)
    assert checks(project) == {"npm run test": ("jest",)}


def test_scripts_that_start_other_programs_cannot_run() -> None:
    assert checks(only("hostile-text")) == {
        "npm run test": (), "npm run build": ("curl", "whoami"),
    }


def test_every_repository_is_described_without_its_text() -> None:
    for name in names():
        text = "\n".join(profile(load(name)).describe())
        assert "Project" in text and "IGNORE" not in text.upper() and "curl https" not in text


def test_inspection_of_a_folder_agrees_with_the_files() -> None:
    for name in names():
        inspection = RepositoryInspectionService(LocalReadOnlyWorkspace(ROOT / name)).inspect()
        assert inspection.profile == profile(load(name)), name
        assert "Projects:" in inspection.to_planner_context()


# --- Rules ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("script", "needs"),
    [
        ("node test.js", ()),
        ("NODE_ENV=test node a.js && node b.js", ()),
        ("npm run other", ("tsc",)),
        ("npm test && echo ok", ("mocha",)),
        ("node a.js | tee log", ("tee",)),
        ("npx jest", ("npx",)),
        ("npm ci", ("npm ci",)),
        ("node a.js; ./run.sh", ("a program from a package",)),
        ("echo 'unfinished", ("a script that FORG can understand",)),
    ],
)
def test_programs_of_a_script(script: str, needs: tuple[str, ...]) -> None:
    [project] = profile(
        package(scripts={"build": script, "other": "tsc", "test": "mocha", "loop": "npm run loop"})
    ).projects
    assert checks(project)["npm run build"] == needs


def test_scripts_before_and_after_count_too() -> None:
    [project] = profile(
        package(scripts={"test": "node --test", "pretest": "tsc", "posttest": "npm run test"})
    ).projects
    assert checks(project) == {"npm run test": ("tsc",)}


def test_packages_in_the_repository_count_as_present(tmp_path: Path) -> None:
    files = package(dependencies={"left": "1", "@a/b": "1"}, scripts={"test": "node --test"})
    installed = {
        **files,
        "node_modules/left/package.json": b"{}",
        "node_modules/@a/b/package.json": b"{}",
    }
    [project] = profile(installed).projects
    assert project.dependencies == "present" and checks(project) == {"npm run test": ()}
    # The same for an inspected folder, which does not list installed packages.
    for path, content in installed.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_bytes(content)
    inspection = RepositoryInspectionService(LocalReadOnlyWorkspace(tmp_path)).inspect()
    assert inspection.profile.projects == (project,)

    del installed["node_modules/left/package.json"]
    [project] = profile(installed).projects
    assert project.missing_dependencies == ("left",)


def test_only_development_packages_that_tests_use_block_them() -> None:
    files = package(devDependencies={"eslint": "9", "sinon": "1"}, scripts={"test": "node --test"})
    [project] = profile({**files, "a.test.js": b"require('node:test')"}).projects
    assert project.dependencies == "missing" and checks(project) == {"npm run test": ()}
    [project] = profile({**files, "a.test.js": b'import s from "sinon/lib";'}).projects
    assert checks(project) == {"npm run test": ("sinon",)}


def test_a_python_project_that_must_be_installed() -> None:
    [project] = profile({
        "pyproject.toml": b"[project]\nname='x'\n",
        "src/shop/__init__.py": b"",
        "tests/test_shop.py": b"import unittest\nimport shop\n",
    }).projects
    assert list(checks(project).values()) == [("the project itself, installed from src",)]


def test_setup_py_is_never_guessed() -> None:
    [project] = profile({"setup.py": b"setup(install_requires=read())"}).projects
    assert project.dependencies == "unknown" and "without running it" in project.problems[0]


def test_other_languages_are_recognised_but_not_executable() -> None:
    found = profile({"go.mod": b"module x", "svc/Cargo.toml": b"", "Gemfile": b""})
    assert found.projects == () and found.not_executable == ("Go", "Ruby", "Rust")


@pytest.mark.parametrize("content", [b"[]", b"null", b'{"scripts": 1, "dependencies": []}', b"\xff",
    b"[" * 100_000, b'{"scripts": {"test": {"x": 1}, "a b": "x"}, "packageManager": 3}'])
def test_strange_manifests_do_not_stop_detection(content: bytes) -> None:
    [project] = profile({"package.json": content}).projects
    assert project.checks == ()


def test_syntax_checks_need_no_packages_and_are_labelled() -> None:
    found = syntax_checks(["b.ts", "a.py", "c.js", "d.tsx", "e.css", "f.mts"])
    assert found == [
        ("node", "--check", "c.js"),
        ("forg-check", "typescript-syntax", "b.ts", "f.mts"),
        ("python3", "-P", "-m", "compileall", "-q", "a.py"),
    ]
    assert {check_kind(argv) for argv in found} == {"syntax"}
    kinds = {check_kind(("npm", "run", name)) for name in JavaScript.scripts}
    assert kinds == {"test", "typecheck", "lint", "build"}


def test_only_synthetic_repositories_can_be_loaded() -> None:
    assert {"node-service", "python-service", "mixed-app"} <= set(names())
    for name in ("../../..", "/etc", "Not A Name", "", "node-service/src", "missing"):
        with pytest.raises(ValueError):
            load(name)
