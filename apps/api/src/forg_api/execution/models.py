from datetime import datetime
from enum import StrEnum

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from forg_api.repository_inspection.ecosystems import CheckKind


# Stored as the plan digest of FORG's built-in connectivity check. Digests of approved
# specifications start with "sha256:", so neither can be mistaken for the other.
CONNECTIVITY_CHECK_DIGEST = "connectivity-check:v1"


class ExecutionKind(StrEnum):
    """What a run is for. It never changes, and a worker claims only its own kind."""

    CONNECTIVITY_CHECK = "connectivity_check"
    TASK_COMMANDS = "task_commands"
    CODING = "coding"


class ExecutionState(StrEnum):
    ACCEPTED = "accepted"
    PROVISIONING = "provisioning"
    PREPARING = "preparing"
    RUNNING = "running"
    VERIFYING = "verifying"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    CLEANUP_FAILED = "cleanup_failed"


class ExecutionEventType(StrEnum):
    ACCEPTED = "accepted"
    SANDBOX_PROVISIONING = "sandbox_provisioning"
    REPOSITORY_PREPARATION = "repository_preparation"
    AGENT_ACTIVITY = "agent_activity"
    FILE_CHANGE = "file_change"
    COMMAND_EXECUTION = "command_execution"
    TEST_RESULT = "test_result"
    ERROR = "error"
    CANCELLATION = "cancellation"
    COMPLETION = "completion"
    CLEANUP = "cleanup"


class TaskExecutionRun(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    task_id: str
    kind: ExecutionKind
    state: ExecutionState
    current_stage: str | None = None
    current_step: int = Field(ge=0)
    total_steps: int = Field(ge=0)
    attempt_count: int = Field(ge=0)
    plan_digest: str
    repository_ref: str | None = None
    repository_id: str | None = None
    repository_snapshot_digest: str | None = None
    sandbox_provider: str | None = None
    sandbox_ref: str | None = None
    idempotency_key: str | None = None
    requested_by_user_id: str | None = None
    lease_token: str | None = None
    lease_expires_at: datetime | None = None
    started_at: datetime | None = None
    updated_at: datetime
    completed_at: datetime | None = None
    cancellation_requested_at: datetime | None = None
    safe_error_code: str | None = None
    safe_error_message: str | None = None
    verification_state: str
    cleanup_state: str


class TaskExecutionEvent(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    execution_id: str
    sequence: int = Field(ge=1)
    event_type: ExecutionEventType
    stage: str | None = None
    safe_message: str
    metadata: dict[str, str | int | float | bool | None] = Field(default_factory=dict)
    created_at: datetime


class ExecutionCreate(BaseModel):
    task_id: str
    # Decided by the digest if it is left out; the two can never disagree.
    kind: ExecutionKind | None = None
    plan_digest: str = Field(min_length=1, max_length=128)
    repository_ref: str | None = Field(default=None, max_length=512)
    repository_id: str | None = Field(default=None, max_length=64)
    repository_snapshot_digest: str | None = Field(default=None, max_length=128)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    # The signed-in account that asked. A coding run needs the owner of its task here.
    requested_by_user_id: str | None = None

    @model_validator(mode="after")
    def match_kind_and_digest(self) -> "ExecutionCreate":
        is_check = self.plan_digest == CONNECTIVITY_CHECK_DIGEST
        if self.kind is None:
            self.kind = (
                ExecutionKind.CONNECTIVITY_CHECK if is_check else ExecutionKind.TASK_COMMANDS
            )
        if (self.kind is ExecutionKind.CONNECTIVITY_CHECK) is not is_check:
            raise ValueError("The execution kind does not match its digest.")
        return self


class ChangedFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    action: Literal["created", "modified", "deleted"]
    added_lines: int = Field(ge=0)
    removed_lines: int = Field(ge=0)


class CheckResult(BaseModel):
    """One verification command. Its output came from repository code: never trust it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    argv: tuple[str, ...]
    working_directory: str = "."
    kind: CheckKind = "test"
    passed: bool
    exit_code: int | None
    timed_out: bool
    duration_ms: int | None
    # The end of each stream, with anything that looks like a credential removed.
    stdout: str
    stderr: str
    output_truncated: bool


class AgentConnector(BaseModel):
    """What the agent found when it asked for a connector. Never its address or account."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    service: Literal["model", "github"]
    state: str = Field(pattern=r"^[a-z_]{1,40}$")


class AgentStep(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    action: str = Field(pattern=r"^[a-z_]{1,40}$")
    path: str | None = Field(default=None, max_length=300)
    ok: bool


class AgentCase(BaseModel):
    """A behavior that the agent says is needed. FORG itself looked for the test it names."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Counted from 1 in the plan's requirements; 0 is a case that the agent added.
    requirement: int = Field(ge=0, le=1_000)
    kind: Literal["valid", "malformed", "boundary", "wrong_type", "other"]
    case: str = Field(max_length=300)
    # The test that the agent named is in a test file of the final changes. That shows
    # that it exists and ran with the others, not that it is a good one.
    tested: bool


class AgentActivity(BaseModel):
    """What the agent in the sandbox says it did. For information; nothing relies on it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    connectors: tuple[AgentConnector, ...] = Field(max_length=5)
    steps: tuple[AgentStep, ...] = Field(max_length=100)
    model_calls: int = Field(ge=0, le=1_000)
    github_calls: int = Field(ge=0, le=1_000)
    model_tokens: int = Field(default=0, ge=0)
    cases: tuple[AgentCase, ...] = Field(default=(), max_length=60)
    # A later version, perhaps with more tests, failed. This is the one before it.
    later_version_failed: bool = False
    # Expectations that were in the tests at some point and are not in this version.
    dropped_tests: tuple[Annotated[str, Field(max_length=300)], ...] = Field(
        default=(), max_length=20
    )


class ExecutionResult(BaseModel):
    """What a coding run produced, for a person to review. Nothing applies it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    outcome: Literal["ready_for_review", "checks_failed"]
    summary: str = Field(max_length=2_000)
    model: str = Field(max_length=100)
    # How many versions of the changes were checked; the last one is described here.
    rounds: int = Field(ge=1)
    files: tuple[ChangedFile, ...]
    diff: str
    checks: tuple[CheckResult, ...]
    # What the checks can show at most. "partial" means that others need packages that the
    # repository does not contain; "none" that no approved check applied to the changes.
    verification: Literal["none", "syntax_only", "partial", "checks"] = "checks"
    missing_dependencies: tuple[str, ...] = ()
    # Who wrote the tests that passed. Tests that came with the changes only show that the
    # code does what its author expected. None in results that are older than this field.
    test_author: Literal["agent", "repository"] | None = None
    # Requirements of the plan for which the agent showed no test in its own test files.
    untested_requirements: tuple[Annotated[str, Field(max_length=500)], ...] = ()
    # Files that the checks themselves changed or created. They are not in the diff.
    side_effects: tuple[Annotated[str, Field(max_length=300)], ...] = ()
    created_by_checks: int = Field(default=0, ge=0)
    # Set if the agent worked inside the sandbox instead of in the backend.
    agent: AgentActivity | None = None
