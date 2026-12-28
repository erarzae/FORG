import json
import re
from collections import Counter

from forg_api.repository_inspection.models import InspectedSourceFile, RepositoryInspection
from forg_api.repository_inspection.workspace import ReadOnlyWorkspace

MAX_FILE_BYTES = 128_000
MAX_TOTAL_SOURCE_BYTES = 36_000
MAX_CONTEXT_FILES = 24
MAX_STRUCTURE_ENTRIES = 240

MANIFESTS = {
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "pyproject.toml",
    "requirements.txt",
    "poetry.lock",
    "uv.lock",
    "pipfile",
    "pipfile.lock",
    "cargo.toml",
    "cargo.lock",
    "go.mod",
    "go.sum",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "composer.json",
    "gemfile",
    "gemfile.lock",
    "mix.exs",
    "pubspec.yaml",
    "composer.lock",
}

ENTRYPOINT_NAMES = {
    "__main__.py",
    "app.py",
    "index.js",
    "index.ts",
    "main.go",
    "main.py",
    "manage.py",
    "server.js",
    "server.ts",
}

CONFIG_NAMES = {
    "dockerfile",
    "makefile",
    "next.config.js",
    "next.config.mjs",
    "next.config.ts",
    "vite.config.js",
    "vite.config.ts",
    "tsconfig.json",
    "webpack.config.js",
}

LANGUAGE_EXTENSIONS = {
    ".c": "C",
    ".cc": "C++",
    ".cpp": "C++",
    ".cs": "C#",
    ".go": "Go",
    ".java": "Java",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".kt": "Kotlin",
    ".php": "PHP",
    ".py": "Python",
    ".rb": "Ruby",
    ".rs": "Rust",
    ".swift": "Swift",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
}

SECRET_ASSIGNMENT = re.compile(
    r"(?i)(\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|"
    r"password|private[_-]?key|secret|token)\b\s*[:=]\s*)"
    r"(\"[^\"\r\n]*\"|'[^'\r\n]*'|[^,\s;}]+)"
)
BEARER_VALUE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
HIGH_CONFIDENCE_SECRET = re.compile(
    r"(?i)(AIza[0-9A-Za-z_-]{30,}|"
    r"github_pat_[0-9A-Za-z_]{30,}|gh[pousr]_[0-9A-Za-z]{30,}|"
    r"AKIA[0-9A-Z]{16}|xox[baprs]-[0-9A-Za-z-]{20,}|"
    r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9._-]{10,}\.[A-Za-z0-9._-]{10,})"
)


def redact_source(text: str) -> str | None:
    if "-----BEGIN " in text and "PRIVATE KEY-----" in text:
        return None
    text = SECRET_ASSIGNMENT.sub(r'\1"[REDACTED]"', text)
    text = BEARER_VALUE.sub("Bearer [REDACTED]", text)
    text = HIGH_CONFIDENCE_SECRET.sub("[REDACTED]", text)
    return text


class RepositoryInspectionService:
    """Builds bounded repository context through a read-only workspace capability."""

    def __init__(self, workspace: ReadOnlyWorkspace) -> None:
        self.workspace = workspace

    def inspect(self) -> RepositoryInspection:
        paths = sorted(set(self.workspace.iter_files()), key=str.lower)
        manifests = [
            path
            for path in paths
            if self._is_manifest(path)
        ]
        tests = [
            path
            for path in paths
            if self._is_test_path(path)
        ]
        languages = self._detect_languages(paths)
        important = self._important_files(paths, manifests)

        selected = self._source_candidates(paths, manifests, important, tests)
        inspected_sources: list[InspectedSourceFile] = []
        source_bytes = 0
        manifest_text: dict[str, str] = {}
        for path in selected:
            if len(inspected_sources) >= MAX_CONTEXT_FILES:
                break
            remaining = MAX_TOTAL_SOURCE_BYTES - source_bytes
            if remaining <= 0:
                break
            text = self.workspace.read_text(path, min(MAX_FILE_BYTES, remaining))
            if text is None:
                continue
            sanitized = redact_source(text)
            if sanitized is None:
                continue
            encoded_size = len(sanitized.encode("utf-8"))
            if encoded_size > remaining:
                continue
            inspected_sources.append(
                InspectedSourceFile(path=path, content=sanitized)
            )
            source_bytes += encoded_size
            if path in manifests:
                manifest_text[path] = sanitized

        structure = self._structure(paths)
        return RepositoryInspection(
            workspace_name=self.workspace.workspace_name,
            repository_id=self.workspace.repository_id,
            detected_languages=languages,
            frameworks=self._detect_frameworks(
                languages, manifests, list(manifest_text.values()), paths
            ),
            dependency_manifests=manifests[:100],
            structure=structure,
            important_files=important[:60],
            inspected_source_files=inspected_sources,
            test_files=tests[:100],
            test_commands=self._detect_test_commands(
                manifests, manifest_text, languages, tests
            ),
            file_count=len(paths),
        )

    @staticmethod
    def _is_manifest(path: str) -> bool:
        name = path.rsplit("/", 1)[-1].lower()
        return name in MANIFESTS or (
            name.startswith("requirements") and name.endswith(".txt")
        )

    @staticmethod
    def _is_test_path(path: str) -> bool:
        parts = path.lower().split("/")
        name = parts[-1]
        return (
            any(part in {"test", "tests", "spec", "specs"} for part in parts[:-1])
            or name.startswith(("test_", "spec_"))
            or name.endswith((".test.js", ".test.jsx", ".test.ts", ".test.tsx", ".spec.js", ".spec.ts"))
        )

    @staticmethod
    def _detect_languages(paths: list[str]) -> list[str]:
        counts: Counter[str] = Counter()
        for path in paths:
            language = LANGUAGE_EXTENSIONS.get("." + path.rsplit(".", 1)[-1].lower()) if "." in path else None
            if language:
                counts[language] += 1
        return [language for language, _ in counts.most_common(10)]

    @staticmethod
    def _important_files(paths: list[str], manifests: list[str]) -> list[str]:
        important = set(manifests)
        for path in paths:
            name = path.rsplit("/", 1)[-1].lower()
            if name in ENTRYPOINT_NAMES or name in CONFIG_NAMES or name == "readme.md":
                important.add(path)
            if path.lower().startswith(("src/main.", "src/index.", "tests/", "test/")):
                if name in ENTRYPOINT_NAMES or RepositoryInspectionService._is_test_path(path):
                    important.add(path)
        return sorted(important, key=str.lower)

    @staticmethod
    def _source_candidates(
        paths: list[str],
        manifests: list[str],
        important: list[str],
        tests: list[str],
    ) -> list[str]:
        code_extensions = set(LANGUAGE_EXTENSIONS)
        candidates = set(manifests)
        candidates.update(
            path
            for path in important
            if path.rsplit(".", 1)[-1].lower() in code_extensions
            or path.rsplit("/", 1)[-1].lower() in CONFIG_NAMES
        )
        candidates.update(path for path in tests[:12])
        for path in paths:
            suffix = "." + path.rsplit(".", 1)[-1].lower() if "." in path else ""
            if suffix in code_extensions and len(candidates) < MAX_CONTEXT_FILES * 2:
                candidates.add(path)
        return sorted(candidates, key=lambda path: (path not in manifests, path.lower()))

    @staticmethod
    def _structure(paths: list[str]) -> list[str]:
        entries: set[str] = set()
        for path in paths:
            parts = path.split("/")
            entries.add(path)
            entries.update("/".join(parts[:index]) + "/" for index in range(1, len(parts)))
        return sorted(entries, key=str.lower)[:MAX_STRUCTURE_ENTRIES]

    @staticmethod
    def _detect_frameworks(
        languages: list[str],
        manifests: list[str],
        manifest_text: list[str],
        paths: list[str],
    ) -> list[str]:
        haystack = "\n".join([*manifests, *manifest_text, *paths]).lower()
        checks = [
            ("FastAPI", "fastapi" in haystack),
            ("Django", "django" in haystack),
            ("Flask", "flask" in haystack),
            ("React", "react" in haystack),
            ("Next.js", "next" in haystack and ("package.json" in haystack or "next.config" in haystack)),
            ("Vue", "vue" in haystack),
            ("Angular", "@angular" in haystack or "angular.json" in haystack),
            ("Svelte", "svelte" in haystack),
            ("Express", "express" in haystack),
            ("Spring", "spring" in haystack),
            ("Rails", "rails" in haystack),
            ("Laravel", "laravel" in haystack),
        ]
        detected = [name for name, found in checks if found]
        if "TypeScript" in languages:
            detected.append("TypeScript")
        return detected[:20]

    @staticmethod
    def _detect_test_commands(
        manifests: list[str],
        manifest_text: dict[str, str],
        languages: list[str],
        tests: list[str],
    ) -> list[str]:
        commands: list[str] = []
        for path, text in manifest_text.items():
            if path.rsplit("/", 1)[-1].lower() != "package.json":
                continue
            try:
                scripts = json.loads(text).get("scripts", {})
            except (json.JSONDecodeError, AttributeError, TypeError):
                scripts = {}
            if isinstance(scripts, dict) and "test" in scripts:
                commands.append("npm test")
            if isinstance(scripts, dict) and "test:ci" in scripts:
                commands.append("npm run test:ci")
        all_manifest_text = "\n".join(manifest_text.values()).lower()
        if "pytest" in all_manifest_text or any(path.endswith(".py") for path in tests):
            commands.append("pytest")
        if "go.mod" in manifests or "Go" in languages:
            commands.append("go test ./...")
        if any(path.lower().endswith("cargo.toml") for path in manifests):
            commands.append("cargo test")
        if any(path.lower().endswith("pom.xml") for path in manifests):
            commands.append("mvn test")
        if any(path.lower().endswith(("build.gradle", "build.gradle.kts")) for path in manifests):
            commands.append("gradle test")
        return list(dict.fromkeys(commands))[:12]
