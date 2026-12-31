"""The exact commands an operator can approve for a task.

A specification is written explicitly and is separate from ``TaskPlan``. Nothing here
reads plan text, and nothing here runs a command.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import re
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from forg_api.execution.changes import MAX_PERMITTED_FILES, is_editable_path
from forg_api.repository_inspection.ecosystems import TYPESCRIPT_CHECK, check_kind

SPECIFICATION_VERSION = 1
CODING_SPECIFICATION_VERSION = 2
MAX_REPAIRS = 2
# Every round of changes may use this much, so that all rounds fit in one sandbox's life.
MAX_CODING_TIMEOUT_SECONDS = 600
MAX_SPECIFICATION_BYTES = 64 * 1024
MAX_COMMANDS = 20
# Both match what the sandbox adapters support.
MAX_TIMEOUT_SECONDS = 600
MAX_OUTPUT_BYTES = 1024 * 1024
# Leaves room for provisioning within the default one-hour sandbox lifetime.
MAX_TOTAL_TIMEOUT_SECONDS = 3000

_PATH_PART = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"
_PATH = re.compile(rf"{_PATH_PART}(?:/{_PATH_PART})*")
_TEST_NAME = re.compile(r"(?:::[A-Za-z_][A-Za-z0-9_]*)+")


class SpecificationError(ValueError):
    """Base class; messages never repeat rejected values."""


class SpecificationInvalidError(SpecificationError):
    """The content breaks a rule."""


class SpecificationIntegrityError(SpecificationError):
    """The stored content is not what was submitted or approved."""


class SpecificationConflictError(SpecificationError):
    """The step is not allowed in the current state."""


class SpecificationNotApprovedError(SpecificationError):
    """The latest specification has no approval."""


class SpecificationRevokedError(SpecificationNotApprovedError):
    """The latest specification's approval was revoked."""


class SpecificationExpiredError(SpecificationNotApprovedError):
    """The latest specification's approval is too old."""


class SpecificationNotFoundError(SpecificationError, LookupError):
    """The task or its specification does not exist."""


@dataclass(frozen=True)
class _Tool:
    """The options and path arguments that one command form accepts."""

    options: frozenset[str] = frozenset()
    option_patterns: tuple[re.Pattern[str], ...] = ()
    test_names: bool = False
    min_paths: int = 0
    max_paths: int | None = None

    def accepts(self, argument: str) -> bool:
        if argument.startswith("-"):
            return argument in self.options or any(
                pattern.fullmatch(argument) for pattern in self.option_patterns
            )
        if self.test_names and "::" in argument:
            path, separator, names = argument.partition("::")
            return is_workspace_path(path) and bool(
                _TEST_NAME.fullmatch(separator + names)
            )
        return is_workspace_path(argument)


_PYTEST = _Tool(
    options=frozenset({"-q", "-v", "-vv", "-x", "-ra", "--strict-markers"}),
    option_patterns=(
        re.compile(r"--maxfail=[1-9][0-9]{0,3}"),
        re.compile(r"--tb=(?:auto|long|short|line|native|no)"),
    ),
    test_names=True,
)

# Every permitted command form, matched on its first arguments. Shells, inline code
# (python -c), and tools that run commands found in repository files (npm, make) are
# absent on purpose. Adding a form is a code change, never data.
_TOOLS: Mapping[tuple[str, ...], _Tool] = {
    ("pytest",): _PYTEST,
    ("python", "-m", "pytest"): _PYTEST,
    ("python", "-m", "unittest"): _Tool(frozenset({"-q", "-v", "-f"})),
    ("python", "-m", "compileall"): _Tool(frozenset({"-q", "-f"})),
    ("ruff", "check"): _Tool(frozenset({"--no-cache", "--no-fix", "--quiet"})),
    ("ruff", "format", "--check"): _Tool(frozenset({"--no-cache", "--quiet"})),
    ("mypy",): _Tool(frozenset({"--strict", "--no-incremental"})),
}
SUPPORTED_EXECUTABLES = frozenset(form[0] for form in _TOOLS)


def is_workspace_path(value: str) -> bool:
    """Accept ``.`` or a plain relative path.

    Leading dots, dashes, and ``@`` are refused in every part, which rules out
    traversal, options in disguise, and files that supply extra arguments.
    """
    return value == "." or (len(value) <= 255 and bool(_PATH.fullmatch(value)))


class _SpecificationModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, hide_input_in_errors=True
    )


class ExecutionCommand(_SpecificationModel):
    """One program invocation. Every field is explicit; there are no defaults."""

    argv: tuple[Annotated[str, Field(min_length=1, max_length=512)], ...] = Field(
        min_length=1, max_length=64
    )
    # Relative to the workspace root in the sandbox.
    working_directory: str
    timeout_seconds: int = Field(ge=1, le=MAX_TIMEOUT_SECONDS)
    # Applies to stdout and stderr separately, as the sandbox API does.
    max_output_bytes: int = Field(ge=1, le=MAX_OUTPUT_BYTES)
    required_verification: bool

    @field_validator("argv")
    @classmethod
    def check_argv(cls, argv: tuple[str, ...]) -> tuple[str, ...]:
        if argv[0] not in SUPPORTED_EXECUTABLES:
            raise ValueError("The executable is not supported.")
        for form, tool in _TOOLS.items():
            if argv[: len(form)] == form:
                if all(tool.accepts(argument) for argument in argv[len(form) :]):
                    return argv
                raise ValueError("An argument is not allowed for this command.")
        raise ValueError("This use of the executable is not supported.")

    @field_validator("working_directory")
    @classmethod
    def check_working_directory(cls, value: str) -> str:
        if not is_workspace_path(value):
            raise ValueError("The working directory must be a safe relative path.")
        return value


class ExecutionSpecification(_SpecificationModel):
    specification_version: Literal[1]
    allowed_executables: tuple[str, ...]
    # Run in order; each must succeed before the next.
    commands: tuple[ExecutionCommand, ...] = Field(min_length=1, max_length=MAX_COMMANDS)

    @field_validator("allowed_executables")
    @classmethod
    def sort_executables(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        # Order has no meaning here, so it must not change the digest.
        return tuple(sorted(value))

    @model_validator(mode="after")
    def check_commands(self) -> "ExecutionSpecification":
        used = tuple(sorted({command.argv[0] for command in self.commands}))
        if self.allowed_executables != used:
            raise ValueError(
                "allowed_executables must list exactly the executables that are used."
            )
        if sum(c.timeout_seconds for c in self.commands) > MAX_TOTAL_TIMEOUT_SECONDS:
            raise ValueError("The combined command timeouts are too long.")
        # A command after the last check could change what was checked.
        if not self.commands[-1].required_verification:
            raise ValueError("The last command must be a required verification.")
        return self


# What a coding execution may run to check its own changes. Unlike the tools above, these
# can run commands that the repository defines, in a sandbox without network or privileges.
_CODING_TOOLS: Mapping[tuple[str, ...], _Tool] = {
    ("node", "--check"): _Tool(min_paths=1, max_paths=1),
    ("node", "--test"): _Tool(max_paths=0),
    TYPESCRIPT_CHECK: _Tool(min_paths=1),
    ("python3", "-P", "-m", "compileall", "-q"): _Tool(min_paths=1),
    ("python3", "-m", "unittest", "discover", "-s"): _Tool(min_paths=1, max_paths=1),
    ("python3", "-m", "pytest"): _Tool(max_paths=0),
}
# Files that decide what a command runs, so they must not change together with it.
_CONTROL_FILES = {
    "npm": {"package.json"},
    "python3": {"pyproject.toml", "setup.cfg", "tox.ini", "pytest.ini"},
}
# Python would load a file with one of these names instead of its own test runner.
_PYTHON_RUNNERS = {"unittest", "pytest", "compileall"}
_NPM_SCRIPT = re.compile(r"[A-Za-z0-9][A-Za-z0-9:._-]{0,63}")


class CheckCommand(ExecutionCommand):
    required_verification: Literal[True]

    @field_validator("argv")
    @classmethod
    def check_argv(cls, argv: tuple[str, ...]) -> tuple[str, ...]:
        if argv[:2] == ("npm", "run"):
            if len(argv) == 3 and _NPM_SCRIPT.fullmatch(argv[2]):
                return argv
            raise ValueError("npm can only run one script by its name.")
        for form, tool in _CODING_TOOLS.items():
            if argv[: len(form)] == form:
                paths = argv[len(form) :]
                if (
                    all(tool.accepts(path) for path in paths)
                    and len(paths) >= tool.min_paths
                    and (tool.max_paths is None or len(paths) <= tool.max_paths)
                ):
                    return argv
                raise ValueError("An argument is not allowed for this command.")
        raise ValueError("The command is not supported.")


class CodingSpecification(_SpecificationModel):
    """Which files FORG may change for a task, and how it must check the changes."""

    specification_version: Literal[2]
    permitted_files: tuple[str, ...] = Field(min_length=1, max_length=MAX_PERMITTED_FILES)
    allow_deletion: bool
    # How often FORG may correct its changes after a failed check.
    max_repairs: int = Field(ge=0, le=MAX_REPAIRS)
    commands: tuple[CheckCommand, ...] = Field(min_length=1, max_length=MAX_COMMANDS)

    @field_validator("permitted_files")
    @classmethod
    def check_files(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not all(is_editable_path(path) for path in value):
            raise ValueError("One of the files must not be edited by FORG.")
        if len({path.casefold() for path in value}) != len(value):
            raise ValueError("A file is listed more than once.")
        return tuple(sorted(value))

    @model_validator(mode="after")
    def check_commands(self) -> "CodingSpecification":
        if sum(c.timeout_seconds for c in self.commands) > MAX_CODING_TIMEOUT_SECONDS:
            raise ValueError("The combined command timeouts are too long.")
        # Otherwise the changes could decide what an approved command does.
        programs = {
            command.argv[0] for command in self.commands if check_kind(command.argv) != "syntax"
        }
        for path in self.permitted_files:
            parts = [part.lower() for part in path.split("/")]
            if any(parts[-1] in _CONTROL_FILES.get(program, ()) for program in programs):
                raise ValueError("A file that decides what a check runs cannot be changed.")
            if "python3" in programs and _PYTHON_RUNNERS & {
                part.removesuffix(".py") for part in parts
            }:
                raise ValueError("A file would replace Python's own test runner.")
        return self


AnySpecification = ExecutionSpecification | CodingSpecification

# Who the operator said they were. Only ``approved_by_user_id`` is authenticated.
OperatorIdentity = Annotated[
    str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._@+-]{0,127}$")
]
Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]


class SpecificationRevocation(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    digest: Digest
    revoked_by: OperatorIdentity
    reason: str = Field(min_length=1, max_length=500)
    revoked_at: AwareDatetime

    @field_validator("reason")
    @classmethod
    def check_reason(cls, value: str) -> str:
        if not value.strip() or not value.isprintable():
            raise ValueError("The reason must be one line of printable text.")
        return value


class SpecificationApproval(BaseModel):
    """A historical record: it stays when the approval is revoked or superseded."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    revision: int
    digest: Digest
    approved_by: OperatorIdentity
    # The signed-in account that approved, or None for the command line.
    approved_by_user_id: str | None = None
    approved_at: AwareDatetime
    revocation: SpecificationRevocation | None = None


class StoredSpecification(BaseModel):
    """One immutable revision, already checked against its digest."""

    model_config = ConfigDict(frozen=True)

    id: str
    task_id: str
    revision: int
    digest: str
    specification: AnySpecification
    created_at: datetime
    approval: SpecificationApproval | None = None


def parse_specification(content: str | bytes) -> AnySpecification:
    """Validate a complete specification from its JSON text."""
    if len(content) > MAX_SPECIFICATION_BYTES:
        raise SpecificationInvalidError("The specification is too large.")
    model: type[AnySpecification] = ExecutionSpecification
    try:
        version = json.loads(content).get("specification_version")
        if version == CODING_SPECIFICATION_VERSION and type(version) is int:
            model = CodingSpecification
    except (ValueError, AttributeError, RecursionError):
        pass  # Reported by the validation below.
    try:
        return model.model_validate_json(content)
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(map(str, item['loc'])) or 'specification'}: {item['msg']}"
            for item in error.errors(include_input=False, include_url=False)[:10]
        )
        raise SpecificationInvalidError(
            f"The specification is invalid. {problems}"
        ) from None


def canonical_document(
    specification: AnySpecification,
    *,
    task_id: str,
    revision: int,
    plan_digest: str,
    repository_snapshot_digest: str | None,
    subject: dict[str, object] | None = None,
) -> str:
    """Return the only text form that is stored and hashed.

    It names the task, revision, plan, and repository snapshot, so an approval cannot
    be reused for different work or for a later revision with the same commands.
    ``subject`` adds who asked for what, and in which repository and branch. Only coding
    specifications have one, so the form of the others stays the same.
    """
    return json.dumps(
        {
            **({} if subject is None else {"subject": subject}),
            "plan_digest": plan_digest,
            "repository_snapshot_digest": repository_snapshot_digest,
            "revision": revision,
            "specification": specification.model_dump(mode="json"),
            "task_id": task_id,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def content_digest(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()
