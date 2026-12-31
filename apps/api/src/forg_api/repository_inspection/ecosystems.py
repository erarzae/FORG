"""Finds out how a repository is built and tested, from its files alone.

One class for each ecosystem recognises its projects and says how to check them. Adding a
language means adding a class to ``ECOSYSTEMS``. Nothing here runs a command, uses the
network, or trusts the repository: whatever it says is only parsed.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from functools import cached_property
import json
from pathlib import PurePosixPath
import re
import shlex
import tomllib
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict

from forg_api.repository_inspection.workspace import IGNORED_DIRECTORIES

CheckKind = Literal["syntax", "test", "lint", "typecheck", "build"]

# Packages that the sandbox image provides. None have been confirmed on a real one.
PROVIDED_PACKAGES: frozenset[str] = frozenset()

MAX_PROJECTS = 40
MAX_NAMES = 200
MAX_SCANNED_FILES = 200
_IGNORED = {name.lower() for name in IGNORED_DIRECTORIES}
_NAME = re.compile(r"(?:@[A-Za-z0-9._~-]{1,100}/)?[A-Za-z0-9._~-]{1,100}")
_SCRIPT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9:._-]{0,63}")


class _Facts(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DetectedCheck(_Facts):
    """A command that the repository itself defines or implies."""

    argv: tuple[str, ...]
    working_directory: str
    kind: CheckKind
    # The file that shows it.
    source: str
    # What it needs and the repository does not contain. Empty means it can run.
    needs: tuple[str, ...] = ()


class DetectedProject(_Facts):
    root: str
    ecosystem: str
    languages: tuple[str, ...]
    frameworks: tuple[str, ...] = ()
    build_systems: tuple[str, ...] = ()
    package_manager: str | None = None
    manifests: tuple[str, ...] = ()
    lockfiles: tuple[str, ...] = ()
    entry_points: tuple[str, ...] = ()
    dependencies: Literal["none", "present", "missing", "unknown"] = "none"
    missing_dependencies: tuple[str, ...] = ()
    checks: tuple[DetectedCheck, ...] = ()
    problems: tuple[str, ...] = ()


class RepositoryProfile(_Facts):
    projects: tuple[DetectedProject, ...] = ()
    # Recognised, but FORG cannot run anything for these yet.
    not_executable: tuple[str, ...] = ()

    @property
    def missing_dependencies(self) -> tuple[str, ...]:
        names = {name for project in self.projects for name in project.missing_dependencies}
        return tuple(sorted(names))

    @property
    def unreadable_dependencies(self) -> bool:
        return any(project.dependencies == "unknown" for project in self.projects)

    def describe(self) -> list[str]:
        """Plain lines for a planner or a code generator."""
        lines = []
        for project in self.projects:
            lines.append(
                f"Project {project.root}: {project.ecosystem}; languages "
                f"{', '.join(project.languages) or 'unknown'}; frameworks "
                f"{', '.join(project.frameworks) or 'none detected'}; build "
                f"{', '.join(project.build_systems) or 'none detected'}; package manager "
                f"{project.package_manager or 'none'}; dependencies {project.dependencies}"
            )
            if project.entry_points:
                lines.append(f"  Entry points: {', '.join(project.entry_points)}")
            for check in project.checks:
                state = "cannot run, packages are missing" if check.needs else "can run"
                lines.append(
                    f"  {check.kind}: {' '.join(check.argv)} in {check.working_directory} "
                    f"({state})"
                )
            lines.extend(f"  Problem: {problem}" for problem in project.problems)
        lines.extend(f"{name}: recognised, but cannot be executed yet" for name in self.not_executable)
        return lines


# --- Reading a repository -------------------------------------------------------------


@dataclass(frozen=True)
class RepositoryFiles:
    """The files to look at. ``has`` also answers for directories that are not listed."""

    paths: tuple[str, ...]
    read: Callable[[str], str | None] = field(repr=False)
    has: Callable[[str], bool] = field(repr=False)

    @classmethod
    def of(cls, files: Mapping[str, bytes]) -> "RepositoryFiles":
        def read(path: str) -> str | None:
            try:
                return files[path].decode("utf-8")
            except (KeyError, UnicodeDecodeError):
                return None

        return cls(visible(files), read, files.__contains__)

    @cached_property
    def names(self) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        for path in self.paths:
            found.setdefault(PurePosixPath(path).name.lower(), []).append(path)
        return found


def visible(paths: Iterable[str]) -> tuple[str, ...]:
    """Leave out installed packages, build results, and the like."""
    return tuple(
        sorted(
            path
            for path in paths
            if not any(part.lower() in _IGNORED for part in path.split("/")[:-1])
        )
    )


def folder(path: str) -> str:
    return path.rpartition("/")[0] or "."


def join(root: str, name: str) -> str:
    return name if root == "." else f"{root}/{name}"


def _inside(path: str, root: str) -> bool:
    return root == "." or path.startswith(f"{root}/")


def _parents(root: str) -> list[str]:
    """The folder itself and every folder above it, innermost first."""
    parts = [] if root == "." else root.split("/")
    return ["/".join(parts[:count]) or "." for count in range(len(parts), -1, -1)]


def _known(names: Iterable[object]) -> list[str]:
    return sorted({n for n in names if isinstance(n, str) and _NAME.fullmatch(n)})


def _names(table: Mapping[str, str], present: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(table[name] for name in present if name in table))


class Ecosystem(Protocol):
    name: str
    languages: Mapping[str, str]

    def is_manifest(self, path: str) -> bool:
        """Whether this file marks the folder of a project."""
        ...

    def project(
        self, files: RepositoryFiles, root: str, own: tuple[str, ...]
    ) -> DetectedProject:
        """Describe the project in one folder, whose own files are ``own``."""
        ...

    def syntax_checks(self, paths: list[str]) -> list[tuple[str, ...]]:
        """Commands that only parse these files and need no packages."""
        ...


# --- JavaScript and TypeScript --------------------------------------------------------

# Parses TypeScript with what Node.js has built in. Some valid syntax, such as enums,
# cannot be turned into JavaScript that way, which is not an error in the file.
TYPESCRIPT_SCRIPT = (
    "const{stripTypeScriptTypes:strip}=require('node:module'),"
    "{readFileSync:read}=require('node:fs');process.removeAllListeners('warning');"
    "for(const file of process.argv.slice(1)){try{strip(read(file,'utf8'))}catch(error){"
    "if(error.code==='ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX')continue;process.exitCode=1;"
    "console.error(file+': '+error.message)}}"
)
# What is approved and shown instead of the script above.
TYPESCRIPT_CHECK = ("forg-check", "typescript-syntax")

_SHELL_WORDS = frozenset(
    "node npm echo true false test [ cd mkdir rm cp mv cat ls exit export set sleep".split()
)


class JavaScript:
    name = "JavaScript/TypeScript"
    languages = {
        ".js": "JavaScript", ".jsx": "JavaScript", ".mjs": "JavaScript",
        ".cjs": "JavaScript", ".ts": "TypeScript", ".tsx": "TypeScript",
        ".mts": "TypeScript", ".cts": "TypeScript",
    }
    lockfiles = {
        "package-lock.json": "npm", "npm-shrinkwrap.json": "npm", "yarn.lock": "Yarn",
        "pnpm-lock.yaml": "pnpm", "bun.lock": "Bun", "bun.lockb": "Bun",
    }
    managers = {"npm": "npm", "yarn": "Yarn", "pnpm": "pnpm", "bun": "Bun"}
    frameworks = {
        "next": "Next.js", "react": "React", "vue": "Vue", "nuxt": "Nuxt",
        "@angular/core": "Angular", "svelte": "Svelte", "@sveltejs/kit": "SvelteKit",
        "astro": "Astro", "solid-js": "Solid", "express": "Express", "fastify": "Fastify",
        "koa": "Koa", "hono": "Hono", "@nestjs/core": "NestJS", "electron": "Electron",
    }
    builders = {
        "vite": "Vite", "webpack": "webpack", "rollup": "Rollup", "esbuild": "esbuild",
        "parcel": "Parcel", "typescript": "TypeScript compiler", "turbo": "Turborepo",
        "@babel/core": "Babel",
    }
    scripts: dict[str, CheckKind] = {
        "test": "test", "test:ci": "test", "test:unit": "test", "typecheck": "typecheck",
        "type-check": "typecheck", "lint": "lint", "build": "build",
    }
    entries = ("server", "index", "main", "app", "src/index", "src/main", "src/server", "src/app")

    def is_manifest(self, path):
        return PurePosixPath(path).name == "package.json"

    def project(self, files, root, own):
        manifest = join(root, "package.json")
        problems: list[str] = []
        package: dict[str, Any] = {}
        readable = True
        if files.has(manifest):
            try:
                loaded = json.loads(files.read(manifest) or "")
                if not isinstance(loaded, dict):
                    raise ValueError
                package = loaded
            except (ValueError, RecursionError):
                readable = False
                problems.append("package.json cannot be read.")

        def table(key: str) -> dict[str, Any]:
            value = package.get(key)
            return value if isinstance(value, dict) else {}

        runtime = _known([*table("dependencies"), *table("optionalDependencies")])
        development = _known(table("devDependencies"))
        folders = _parents(root)
        locks = [
            join(place, name)
            for place in folders
            for name in self.lockfiles
            if files.has(join(place, name))
        ]
        managers = list(dict.fromkeys(self.lockfiles[PurePosixPath(p).name] for p in locks))
        stated = str(package.get("packageManager", "")).partition("@")[0]
        manager = self.managers.get(stated) or (managers[0] if managers else None)
        if len(managers) > 1:
            problems.append(f"Lockfiles of several package managers: {', '.join(managers)}.")
        if (runtime or development) and not locks:
            problems.append("Packages are declared, but there is no lockfile.")

        def installed(name: str) -> bool:
            return name in PROVIDED_PACKAGES or any(
                files.has(join(place, f"node_modules/{name}/package.json")) for place in folders
            )

        missing_runtime = [name for name in runtime if not installed(name)]
        missing_development = [name for name in development if not installed(name)]
        # Tests may use packages that the program itself does not.
        code = [p for p in own if PurePosixPath(p).suffix.lower() in self.languages]
        text = "\n".join(files.read(path) or "" for path in code[:MAX_SCANNED_FILES])
        imported = [
            name
            for name in missing_development
            if re.search(rf"""["']{re.escape(name)}(?:/[^"']*)?["']""", text)
        ]
        scripts = {
            name: body
            for name, body in table("scripts").items()
            if _SCRIPT_NAME.fullmatch(name) and isinstance(body, str)
        }
        checks = []
        for name, kind in self.scripts.items():
            if name in scripts:
                needs = {*missing_runtime, *imported, *self._programs(name, scripts, set())}
                checks.append(
                    DetectedCheck(
                        argv=("npm", "run", name),
                        working_directory=root,
                        kind=kind,
                        source=manifest,
                        needs=tuple(sorted(needs))[:MAX_NAMES],
                    )
                )
        tests = [p for p in own if re.search(r"\.test\.(?:[cm]?js|[cm]?ts)$", p)]
        if "test" not in scripts and readable and re.search(r"""["']node:test["']""", text) and tests:
            needs = tuple(sorted({*missing_runtime, *imported}))[:MAX_NAMES]
            checks.append(
                DetectedCheck(
                    argv=("node", "--test"), working_directory=root, kind="test",
                    source=tests[0], needs=needs,
                )
            )
        missing = tuple(sorted({*missing_runtime, *missing_development}))[:MAX_NAMES]
        declared = [*runtime, *development]
        main = package.get("main")
        entries = [join(root, main.removeprefix("./"))] if isinstance(main, str) else []
        entries += [
            join(root, f"{name}{suffix}")
            for name in self.entries
            for suffix in (".js", ".mjs", ".ts", ".tsx", ".jsx")
        ]
        return DetectedProject(
            root=root,
            ecosystem=self.name,
            languages=_languages(self, own),
            frameworks=_names(self.frameworks, declared),
            build_systems=_names(self.builders, declared),
            package_manager=manager,
            manifests=(manifest,) if files.has(manifest) else (),
            lockfiles=tuple(locks),
            entry_points=tuple(dict.fromkeys(p for p in entries if p in own))[:6],
            dependencies=_state(readable, declared, missing),
            missing_dependencies=missing,
            checks=tuple(checks),
            problems=tuple(problems),
        )

    def _programs(self, name: str, scripts: Mapping[str, str], seen: set[str]) -> set[str]:
        """Programs that a script starts and that come from packages."""
        if name in seen:
            return set()
        seen.add(name)
        needs: set[str] = set()
        for step in (f"pre{name}", name, f"post{name}"):
            if step not in scripts:
                continue
            try:
                lexer = shlex.shlex(scripts[step], posix=True, punctuation_chars=True)
                lexer.whitespace_split = True
                words = list(lexer)
            except ValueError:
                return {"a script that FORG can understand"}
            command: list[str] = []
            for word in [*words, ";"]:
                if set(word) <= set("();<>|&"):
                    if command:
                        needs |= self._program(command, scripts, seen)
                    command = []
                elif command or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", word):
                    command.append(word)
        return needs

    def _program(
        self, command: list[str], scripts: Mapping[str, str], seen: set[str]
    ) -> set[str]:
        program = command[0]
        if program == "npm":
            rest = [word for word in command[1:] if not word.startswith("-")]
            if rest[:1] == ["run"] and len(rest) > 1 and rest[1] in scripts:
                return self._programs(rest[1], scripts, seen)
            if rest[:1] == ["test"] and "test" in scripts:
                return self._programs("test", scripts, seen)
            return {"npm " + (rest[0] if rest else "")}
        if program in _SHELL_WORDS:
            return set()
        return {program if _NAME.fullmatch(program) else "a program from a package"}

    def syntax_checks(self, paths):
        plain = [p for p in paths if p.endswith((".js", ".mjs", ".cjs"))]
        typed = [p for p in paths if p.endswith((".ts", ".mts", ".cts"))]
        return [("node", "--check", path) for path in plain] + (
            [(*TYPESCRIPT_CHECK, *typed)] if typed else []
        )


# --- Python ---------------------------------------------------------------------------


class Python:
    name = "Python"
    languages = {".py": "Python"}
    lockfiles = {
        "poetry.lock": "Poetry", "uv.lock": "uv", "pdm.lock": "PDM", "Pipfile.lock": "Pipenv",
    }
    frameworks = {
        "fastapi": "FastAPI", "django": "Django", "flask": "Flask", "starlette": "Starlette",
        "aiohttp": "aiohttp", "tornado": "Tornado", "litestar": "Litestar",
        "streamlit": "Streamlit",
    }
    entries = ("manage.py", "main.py", "app.py", "wsgi.py", "asgi.py", "__main__.py",
               "app/main.py", "src/main.py")
    _requirement = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)")

    @staticmethod
    def _is_requirements(path: str) -> bool:
        name = PurePosixPath(path).name.lower()
        return name.startswith("requirements") and name.endswith((".txt", ".in"))

    def is_manifest(self, path):
        names = {"pyproject.toml", "setup.py", "setup.cfg", "Pipfile"}
        return PurePosixPath(path).name in names or self._is_requirements(path)

    def _requirements(self, values: Iterable[object]) -> list[str]:
        found = []
        for value in values:
            text = value.strip() if isinstance(value, str) else ""
            if text and not text.startswith(("#", "-")) and (m := self._requirement.match(text)):
                found.append(re.sub(r"[-_.]+", "-", m[1]).lower())
        return found

    def project(self, files, root, own):
        problems: list[str] = []
        manifests: list[str] = []
        runtime: list[str] = []
        development: list[str] = []
        builders: list[str] = []
        manager = None
        readable = True
        pyproject = join(root, "pyproject.toml")
        settings: dict[str, Any] = {}
        if files.has(pyproject):
            manifests.append(pyproject)
            try:
                settings = tomllib.loads(files.read(pyproject) or "")
            except (tomllib.TOMLDecodeError, RecursionError):
                readable = False
                problems.append("pyproject.toml cannot be read.")

        def table(*keys: str) -> dict[str, Any]:
            value: Any = settings
            for key in keys:
                value = value.get(key) if isinstance(value, dict) else None
            return value if isinstance(value, dict) else {}

        def items(value: object) -> list[object]:
            return value if isinstance(value, list) else []

        runtime += self._requirements(items(table("project").get("dependencies")))
        for group in (table("project", "optional-dependencies"), table("dependency-groups")):
            for value in group.values():
                development += self._requirements(items(value))
        poetry = table("tool", "poetry")
        if poetry:
            manager = "Poetry"
            runtime += [
                n for n in self._requirements(table("tool", "poetry", "dependencies")) if n != "python"
            ]
            development += self._requirements(table("tool", "poetry", "dev-dependencies"))
            for group in table("tool", "poetry", "group").values():
                if isinstance(group, dict):
                    development += self._requirements(group.get("dependencies") or ())
        backend = table("build-system").get("build-backend")
        if isinstance(backend, str) and _NAME.fullmatch(name := backend.partition(".")[0]):
            builders.append(name)
        for path in own:
            name = PurePosixPath(path).name.lower()
            if folder(path) in {root, join(root, "requirements")} and self._is_requirements(path):
                manifests.append(path)
                target = development if re.search(r"dev|test|lint|doc", name) else runtime
                target += self._requirements((files.read(path) or "").splitlines())
                manager = manager or "pip"
        for name in ("setup.py", "setup.cfg", "Pipfile"):
            if files.has(join(root, name)):
                manifests.append(join(root, name))
                if name != "Pipfile" and pyproject not in manifests:
                    builders.append("setuptools")
                if name == "Pipfile":
                    manager = "Pipenv"
                    try:
                        pipfile = tomllib.loads(files.read(join(root, name)) or "")
                        runtime += self._requirements(pipfile.get("packages") or ())
                        development += self._requirements(pipfile.get("dev-packages") or ())
                    except (tomllib.TOMLDecodeError, TypeError):
                        readable = False
                        problems.append("Pipfile cannot be read.")
                elif re.search(r"install_requires", files.read(join(root, name)) or ""):
                    # Running setup.py is the only reliable way to read it.
                    readable = False
                    problems.append(f"The packages in {name} cannot be read without running it.")
        locks = [
            join(place, name)
            for place in _parents(root)
            for name in self.lockfiles
            if files.has(join(place, name))
        ]
        managers = list(dict.fromkeys(self.lockfiles[PurePosixPath(p).name] for p in locks))
        manager = managers[0] if managers else manager
        if len(managers) > 1:
            problems.append(f"Lockfiles of several package managers: {', '.join(managers)}.")

        def installed(name: str) -> bool:
            module = join(root, name.replace("-", "_"))
            return (
                name in PROVIDED_PACKAGES
                or files.has(f"{module}/__init__.py")
                or files.has(f"{module}.py")
            )

        runtime, development = _known(runtime), _known(development)
        missing_runtime = [name for name in runtime if not installed(name)]
        missing_development = [name for name in development if not installed(name)]
        code = [path for path in own if path.endswith(".py")]
        tests = [p for p in code if re.fullmatch(r"test.*\.py", PurePosixPath(p).name)]
        text = {path: files.read(path) or "" for path in tests[:MAX_SCANNED_FILES]}

        def imports(name: str, body: str) -> bool:
            module = re.escape(name.replace("-", "_"))
            return bool(re.search(rf"(?m)^\s*(?:import|from)\s+{module}\b", body))

        everything = "\n".join(text.values())
        needs = {*missing_runtime, *(n for n in missing_development if imports(n, everything))}
        if not readable:
            needs.add("a readable list of packages")
        checks = []
        uses_pytest = (
            "pytest" in {*runtime, *development}
            or imports("pytest", everything)
            or bool(table("tool", "pytest"))
            or files.has(join(root, "pytest.ini"))
        )
        if tests and not uses_pytest:
            sources = join(root, "src")
            packages = {
                p.removeprefix(f"{sources}/").split("/")[0].removesuffix(".py")
                for p in code
                if _inside(p, sources)
            }
            if any(imports(name, everything) for name in packages):
                needs.add("the project itself, installed from src")
            for place in sorted({folder(path) for path in tests}):
                inner = [p for p in text if folder(p) == place and imports("unittest", text[p])]
                # Discovery descends into packages, so those below another are covered.
                if not inner or files.has(join(place, "__init__.py")) and any(
                    folder(p) in _parents(folder(place)) for p in tests
                ):
                    continue
                relative = "." if place == root else (
                    place if root == "." else place.removeprefix(f"{root}/")
                )
                checks.append(
                    DetectedCheck(
                        argv=("python3", "-m", "unittest", "discover", "-s", relative),
                        working_directory=root, kind="test", source=inner[0],
                        needs=tuple(sorted(needs))[:MAX_NAMES],
                    )
                )
        if tests and uses_pytest:
            checks.append(
                DetectedCheck(
                    argv=("python3", "-m", "pytest"), working_directory=root, kind="test",
                    source=tests[0],
                    needs=tuple(sorted({*needs} | ({"pytest"} - PROVIDED_PACKAGES)))[:MAX_NAMES],
                )
            )
        declared = [*runtime, *development]
        missing = tuple(sorted({*missing_runtime, *missing_development}))[:MAX_NAMES]
        return DetectedProject(
            root=root,
            ecosystem=self.name,
            languages=_languages(self, own),
            frameworks=_names(self.frameworks, declared),
            build_systems=tuple(dict.fromkeys(builders)),
            package_manager=manager,
            manifests=tuple(dict.fromkeys(manifests)),
            lockfiles=tuple(locks),
            entry_points=tuple(join(root, e) for e in self.entries if join(root, e) in own)[:6],
            dependencies=_state(readable, declared, missing),
            missing_dependencies=missing,
            checks=tuple(checks[:6]),
            problems=tuple(problems),
        )

    def syntax_checks(self, paths):
        code = [path for path in paths if path.endswith(".py")]
        return [("python3", "-P", "-m", "compileall", "-q", *code)] if code else []


ECOSYSTEMS: tuple[Ecosystem, ...] = (JavaScript(), Python())

# Recognised so that FORG can say so, by a file that belongs to them.
_OTHERS = {
    "go.mod": "Go", "cargo.toml": "Rust", "pom.xml": "Java (Maven)",
    "build.gradle": "Java/Kotlin (Gradle)", "build.gradle.kts": "Java/Kotlin (Gradle)",
    "composer.json": "PHP", "gemfile": "Ruby", "mix.exs": "Elixir", "pubspec.yaml": "Dart",
    "package.swift": "Swift", "deno.json": "Deno",
}


def _languages(ecosystem: Ecosystem, own: tuple[str, ...]) -> tuple[str, ...]:
    suffixes = {PurePosixPath(path).suffix.lower() for path in own}
    return _names(ecosystem.languages, sorted(suffixes))


def _state(readable: bool, declared: list[str], missing: tuple[str, ...]) -> Any:
    if not readable:
        return "unknown"
    return "missing" if missing else "present" if declared else "none"


def detect(files: RepositoryFiles) -> RepositoryProfile:
    projects: list[DetectedProject] = []
    for ecosystem in ECOSYSTEMS:
        roots = {
            folder(path)
            for path in files.paths
            if ecosystem.is_manifest(path)
        }
        # requirements/dev.txt belongs to the folder above.
        roots = {folder(r) if PurePosixPath(r).name == "requirements" else r for r in roots}
        own: dict[str, list[str]] = {root: [] for root in roots}
        for path in files.paths:
            code = PurePosixPath(path).suffix.lower() in ecosystem.languages
            root = next((place for place in _parents(folder(path)) if place in roots), None)
            if root is None and code:
                root = "."  # Code without any manifest is still a project.
            if root is not None:
                own.setdefault(root, []).append(path)
        for root in sorted(own):
            projects.append(ecosystem.project(files, root, tuple(own[root])))
    others = {language for name, language in _OTHERS.items() if name in files.names}
    return RepositoryProfile(
        projects=tuple(projects[:MAX_PROJECTS]), not_executable=tuple(sorted(others))
    )


def syntax_checks(paths: Iterable[str]) -> list[tuple[str, ...]]:
    """Checks of these files that work in any repository, without packages."""
    ordered = sorted(paths)
    return [argv for ecosystem in ECOSYSTEMS for argv in ecosystem.syntax_checks(ordered)]


def is_code(argument: str) -> bool:
    """Whether an argument of a command names a file of a language that FORG knows."""
    suffix = PurePosixPath(argument).suffix.lower()
    return any(suffix in ecosystem.languages for ecosystem in ECOSYSTEMS)


# Folders and names that hold tests by the conventions of the known languages.
TEST_FILE = (
    r"(^|/)(tests?|__tests__|specs?)/"
    r"|(^|[/._-])(tests?|spec)([._-][^/]*)?\.[A-Za-z0-9]+$"
    r"|[a-z0-9](Tests?|Spec)\.[A-Za-z0-9]+$"
)


def is_test_file(path: str) -> bool:
    return re.search(TEST_FILE, path) is not None


def check_kind(argv: tuple[str, ...]) -> CheckKind:
    """What a passed command shows, decided by the command and never by its output."""
    if (
        argv[:2] in {("node", "--check"), TYPESCRIPT_CHECK}
        or argv[:4] == ("python3", "-P", "-m", "compileall")
    ):
        return "syntax"
    if argv[:2] == ("npm", "run"):
        return JavaScript.scripts.get(argv[2], "test")
    return "test"
