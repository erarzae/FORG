"""Starts FORG's agent inside a sandbox, and reads what it returns.

``agent_runtime.py`` is the program that runs there. This module gives it a job without any
key, and treats its report as untrusted: whoever reads it must verify the changes again.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from forg_api.agent.prompts import AGENT_SYSTEM_INSTRUCTIONS
from forg_api.core.config import Settings
from forg_api.execution.models import (
    AgentActivity,
    AgentCase,
    AgentConnector,
    AgentStep,
    CheckResult,
)
from forg_api.execution.sandbox.models import (
    MAX_COMMAND_OUTPUT_BYTES,
    RUN_USER,
    STAGING_ROOT,
    RootSandboxCommand,
    SandboxCommand,
    SandboxCommandResult,
    SandboxFile,
)
from forg_api.execution.sandbox.transfer import (
    RUN_HOME,
    SOURCE_ROOT,
    TRUSTED_ROOT,
    WORKSPACE_ROOT,
)
from forg_api.execution.specification import CodingSpecification, ExecutionCommand
from forg_api.repository_inspection.ecosystems import (
    TEST_FILE,
    check_kind,
    is_code,
    is_test_file,
)
from forg_api.storage.execution_repository import looks_secret

RUNTIME = Path(__file__).with_name("agent_runtime.py")
# The longest command that the provider allows, and what the agent may use of it.
COMMAND_SECONDS = 600
AGENT_SECONDS = 540
# How ``sprite-env connectors find`` recognizes the Custom API connector of the model.
MODEL_HOST = "generativelanguage.googleapis.com"
MODEL_PROVIDER = "custom_api"
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")

# Exit codes: 22 hashes, 26 an agent ran here already, 32 no Python. Root owns every file
# that it touches, and Python loads nothing from the current directory or the environment.
START_SCRIPT = """\
set -eu
umask 022
staging=$1 folder=$2 runtime=$3 job=$4
cd "$staging"
printf '%s  agent.py\\n%s  job.json\\n' "$runtime" "$job" \\
  | /usr/bin/sha256sum -c --status --strict - || exit 22
/usr/bin/mkdir -m 0700 "$folder" || exit 26
/usr/bin/mv agent.py job.json "$folder/"
cd "$folder"
/usr/bin/rm -rf "$staging"
python=/usr/bin/python3
[ -x "$python" ] || python=$(command -v python3) || exit 32
exec "$python" -I -S -B agent.py job.json
"""


@dataclass(frozen=True)
class AgentOptions:
    model: str
    github_repositories: tuple[str, ...] = ()
    thinking: str = ""


def options_from(settings: Settings) -> AgentOptions | None:
    """The agent's model, or None if its name could not be part of an address."""
    if not _MODEL.fullmatch(settings.gemini_model):
        return None
    names = (name.strip() for name in settings.agent_github_repositories.split(","))
    return AgentOptions(
        settings.gemini_model,
        tuple(name for name in names if name),
        settings.gemini_thinking_level,
    )


@dataclass(frozen=True)
class AgentCorrection:
    """What the backend's own verification refused, for one more session of the agent."""

    # Every version that it refused, so that none is proposed again. The last one is corrected.
    failed: tuple[Mapping[str, str | None], ...]
    checks: tuple[CheckResult, ...]
    cases: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class AgentStart:
    uploads: tuple[SandboxFile, ...]
    command: RootSandboxCommand


def prepare_agent(
    options: AgentOptions,
    *,
    task: str,
    plan: Any,
    repository: list[str],
    specification: CodingSpecification,
    commands: Iterable[tuple[ExecutionCommand, SandboxCommand]],
    session: int = 1,
    rounds: int | None = None,
    correction: AgentCorrection | None = None,
) -> AgentStart:
    """Pack the runtime and its job, which holds no credentials.

    It holds no file contents either, except the agent's own changes if they are corrected.
    ``rounds`` is how many check runs the approval still allows.
    """
    rounds = specification.max_repairs + 1 if rounds is None else rounds
    checks = [_check(approved, command) for approved, command in commands]
    job = {
        "seconds": AGENT_SECONDS,
        "rounds": rounds,
        "paths": {
            "source": SOURCE_ROOT,
            "workspace": WORKSPACE_ROOT,
            "home": RUN_HOME,
            "owner": RUN_USER,
        },
        "permitted_files": list(specification.permitted_files),
        "allow_deletion": specification.allow_deletion,
        "failed": [dict(changes) for changes in correction.failed] if correction else [],
        "cases": list(correction.cases) if correction else [],
        "test_file": TEST_FILE,
        "may_write_tests": any(map(is_test_file, specification.permitted_files)),
        "checks": checks,
        "github": list(options.github_repositories),
        "model": {
            "query": MODEL_HOST,
            "provider": MODEL_PROVIDER,
            "name": options.model,
            "thinking": options.thinking,
        },
        "instructions": AGENT_SYSTEM_INSTRUCTIONS,
        # The only part that the model sees.
        "request": {
            "task": task,
            "approved_plan": plan,
            "requirements": requirements_of(plan),
            "repository": repository,
            "permitted_files": list(specification.permitted_files),
            "allow_deletion": specification.allow_deletion,
            "checks": [check["name"] for check in checks],
            "check_runs": rounds,
            **({"previous_attempt": _previous(correction)} if correction else {}),
        },
    }
    runtime = RUNTIME.read_bytes()
    content = json.dumps(job, ensure_ascii=False).encode("utf-8", "replace")
    return AgentStart(
        uploads=(
            SandboxFile(path=f"{STAGING_ROOT}/agent.py", content=runtime),
            SandboxFile(path=f"{STAGING_ROOT}/job.json", content=content),
        ),
        command=RootSandboxCommand(
            argv=(
                *("/bin/sh", "-c", START_SCRIPT, "forg-agent", STAGING_ROOT),
                f"{TRUSTED_ROOT}/agent-{session}",
                hashlib.sha256(runtime).hexdigest(),
                hashlib.sha256(content).hexdigest(),
            ),
            timeout_seconds=COMMAND_SECONDS,
            max_output_bytes=MAX_COMMAND_OUTPUT_BYTES,
        ),
    )


def requirements_of(plan: Any) -> list[str]:
    """The plan's requirements, in the order that gives them their numbers."""
    found = plan.get("requirements") if isinstance(plan, dict) else None
    return [str(item) for item in found] if isinstance(found, list) else []


def _previous(correction: AgentCorrection) -> dict[str, Any]:
    """The failed checks, with the same shortened output that a person is shown."""
    return {
        "changed_files": sorted(correction.failed[-1]),
        "failed_checks": [
            {
                "check": f"{' '.join(check.argv)} (in {check.working_directory})",
                "exit_code": check.exit_code,
                "timed_out": check.timed_out,
                "stdout": check.stdout,
                "stderr": check.stderr,
            }
            for check in correction.checks
            if not check.passed
        ],
    }


def _check(approved: ExecutionCommand, command: SandboxCommand) -> dict[str, Any]:
    """An approved check with the same isolation as when the backend runs it."""
    prefix = command.wire_argv[: len(command.wire_argv) - len(command.argv)]
    assert prefix and (*prefix, *command.argv) == command.wire_argv
    is_syntax = check_kind(approved.argv) == "syntax"
    return {
        "name": f"{' '.join(approved.argv)} (in {approved.working_directory})",
        "isolation": list(prefix),
        "argv": list(command.argv),
        "working_directory": command.working_directory,
        "timeout_seconds": command.timeout_seconds,
        "code_paths": [item for item in approved.argv if is_syntax and is_code(item)],
    }


# --- The report -----------------------------------------------------------------------


class AgentReportError(ValueError):
    """The agent has no usable proposal. ``code`` is one of FORG's own failure codes."""

    def __init__(
        self, code: str, reason: str, connectors: Iterable[AgentConnector] = ()
    ) -> None:
        super().__init__(reason)
        self.code = code
        self.connectors = tuple(connectors)


_CODES = {
    "model_connector_missing": "connector_missing",
    "connector_denied": "connector_denied",
    "connector_unreachable": "connector_unreachable",
    "connector_rate_limited": "model_rate_limited",
    "connector_unavailable": "model_busy",
    "model_quota_exhausted": "model_quota_exhausted",
    "out_of_time": "agent_out_of_time",
}


class _Case(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    requirement: int = Field(ge=0, le=1_000)
    kind: Literal["valid", "malformed", "boundary", "wrong_type", "other"]
    case: str = Field(max_length=300)
    path: str = Field(max_length=300)
    test: str = Field(max_length=500)


class _Report(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    stop: str = Field(pattern=r"^[a-z_]{1,40}$")
    summary: str = Field(max_length=4_000)
    changes: dict[str, str | None] = Field(max_length=100)
    rounds: int = Field(ge=0)
    checks_passed: bool
    later_version_failed: bool
    cases: list[_Case] = Field(max_length=60)
    dropped_tests: list[Annotated[str, Field(max_length=300)]] = Field(max_length=20)
    model_calls: int = Field(ge=0, le=1_000)
    model_tokens: int = Field(ge=0, le=1_000_000_000)
    github_calls: int = Field(ge=0, le=1_000)
    connectors: list[AgentConnector] = Field(max_length=5)
    steps: list[AgentStep] = Field(max_length=100)


@dataclass(frozen=True)
class AgentReport:
    summary: str
    changes: Mapping[str, str | None]
    rounds: int
    activity: AgentActivity
    # As the agent gave them. ``confirm_cases`` says which of the tests exist.
    cases: tuple[dict[str, Any], ...] = ()


def read_report(answer: SandboxCommandResult, rounds: int) -> AgentReport:
    """Check the form of the report. The changes in it are still only a proposal."""
    if answer.output_truncated:
        raise AgentReportError("agent_failed", "the report was cut off")
    try:
        content = json.loads(answer.stdout)
        if isinstance(content, dict) and content.get("stop") == "crashed":
            raise AgentReportError("agent_failed", "it crashed")
        report = _Report.model_validate(content)
    except (ValidationError, ValueError, RecursionError) as error:
        if isinstance(error, AgentReportError):
            raise
        raise AgentReportError("agent_failed", "the report could not be read") from None
    if not report.changes:
        raise AgentReportError(
            _CODES.get(report.stop, "agent_failed"), report.stop, report.connectors
        )
    # Without a checked version there are no changes, and it cannot have had more rounds.
    if not 1 <= report.rounds <= rounds:
        raise AgentReportError("agent_failed", "the report contradicts the approval")
    return AgentReport(
        summary=report.summary.strip(),
        changes=report.changes,
        rounds=report.rounds,
        activity=AgentActivity(
            connectors=tuple(report.connectors),
            steps=tuple(report.steps),
            model_calls=report.model_calls,
            github_calls=report.github_calls,
            model_tokens=report.model_tokens,
            later_version_failed=report.later_version_failed,
            dropped_tests=tuple(
                "(withheld)" if looks_secret(line) else line for line in report.dropped_tests
            ),
        ),
        cases=tuple(case.model_dump() for case in report.cases),
    )


def confirm_cases(
    cases: Iterable[Mapping[str, Any]], files: Mapping[str, bytes]
) -> tuple[AgentCase, ...]:
    """Look for each named test in the verified files instead of believing the agent."""

    def exists(case: Mapping[str, Any]) -> bool:
        content = files.get(case["path"], b"").decode("utf-8", "replace")
        return bool(case["test"]) and is_test_file(case["path"]) and case["test"] in content

    return tuple(
        AgentCase(
            requirement=case["requirement"],
            kind=case["kind"],
            case="(withheld)" if looks_secret(case["case"]) else case["case"],
            tested=exists(case),
        )
        for case in cases
    )


def untested(requirements: list[str], cases: Iterable[AgentCase]) -> tuple[str, ...]:
    """The requirements for which no test exists, in the plan's own words."""
    covered = {case.requirement for case in cases if case.tested}
    return tuple(
        text[:500] for number, text in enumerate(requirements, start=1) if number not in covered
    )


def combine(earlier: AgentActivity | None, later: AgentActivity) -> AgentActivity:
    """One account of every session, within the limits of a single one."""
    if earlier is None:
        return later
    return AgentActivity(
        connectors=later.connectors,
        steps=(*earlier.steps, *later.steps)[:100],
        model_calls=min(1_000, earlier.model_calls + later.model_calls),
        github_calls=min(1_000, earlier.github_calls + later.github_calls),
        model_tokens=earlier.model_tokens + later.model_tokens,
        cases=later.cases,
        later_version_failed=later.later_version_failed,
        dropped_tests=later.dropped_tests,
    )


_SERVICES = {"model": "The model connector", "github": "The GitHub connector"}


def describe(connector: AgentConnector) -> str:
    if connector.state == "ready":
        return f"{_SERVICES[connector.service]} was found and used from inside the sandbox."
    return f"{_SERVICES[connector.service]} could not be used by the sandbox: {connector.state}."
