"""Durable sandbox lifecycle: states, allowed transitions, and records."""

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

# Failed deletions are retried indefinitely; from here a person should look too.
ATTENTION_FAILURES = 5


class SandboxLedgerState(StrEnum):
    REQUESTED = "requested"
    CREATING = "creating"
    CREATED = "created"
    APPLYING_POLICY = "applying_policy"
    READY = "ready"
    CLEANUP_PENDING = "cleanup_pending"
    DELETING = "deleting"
    DELETED = "deleted"
    CREATE_FAILED = "create_failed"
    ABANDONED = "abandoned"


class SandboxCreateOutcome(StrEnum):
    NOT_SENT = "not_sent"
    UNKNOWN = "unknown"
    CONFIRMED = "confirmed"
    REFUSED = "refused"


class SandboxRunState(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    NOT_RUN = "not_run"
    UNKNOWN = "unknown"


class DeletionOutcome(StrEnum):
    STARTED = "started"
    ACCEPTED = "accepted"
    NOT_FOUND = "not_found"
    FAILED = "failed"
    UNKNOWN = "unknown"


_S = SandboxLedgerState
FINAL_SANDBOX_STATES = {_S.DELETED, _S.CREATE_FAILED, _S.ABANDONED}
CLEANUP_SANDBOX_STATES = {_S.CLEANUP_PENDING, _S.DELETING}

VALID_SANDBOX_TRANSITIONS: dict[SandboxLedgerState, set[SandboxLedgerState]] = {
    _S.REQUESTED: {_S.CREATING, _S.ABANDONED},
    _S.CREATING: {_S.CREATED, _S.CREATE_FAILED, _S.CLEANUP_PENDING},
    _S.CREATED: {_S.APPLYING_POLICY, _S.CLEANUP_PENDING},
    _S.APPLYING_POLICY: {_S.READY, _S.CLEANUP_PENDING},
    _S.READY: {_S.CLEANUP_PENDING},
    _S.CLEANUP_PENDING: {_S.DELETING, _S.DELETED, _S.CREATE_FAILED},
    _S.DELETING: {_S.DELETED, _S.CLEANUP_PENDING},
    # Only when a create that was given up on turns out to have succeeded late.
    _S.DELETED: {_S.CLEANUP_PENDING},
    _S.CREATE_FAILED: set(),
    _S.ABANDONED: set(),
}


class InvalidSandboxTransitionError(ValueError):
    """Raised when the ledger does not allow the step; nothing was recorded."""


class SandboxRecordNotFoundError(LookupError):
    """Raised when the ledger has no such sandbox or run."""


class SandboxLedgerConflictError(ValueError):
    """Raised when an idempotency key or execution is already used differently."""


class SandboxLeaseLostError(ValueError):
    """Raised when another cleanup worker has taken over the sandbox."""


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SandboxRecord(_Record):
    id: str
    provider: str
    name: str
    provider_ref: str | None
    idempotency_key: str
    execution_id: str | None
    state: SandboxLedgerState
    create_outcome: SandboxCreateOutcome
    last_code: str | None
    deletion_attempts: int
    deletion_failures: int
    next_cleanup_at: datetime | None
    lease_token: str | None
    lease_expires_at: datetime | None
    expires_at: datetime
    create_started_at: datetime | None
    delete_accepted_at: datetime | None
    deleted_at: datetime | None
    created_at: datetime
    updated_at: datetime

    @property
    def sandbox_ref(self) -> str:
        """The provider reference; before it is known, sandboxes are found by name."""
        return self.provider_ref or self.name

    @property
    def needs_attention(self) -> bool:
        return (
            self.state not in FINAL_SANDBOX_STATES
            and self.deletion_failures >= ATTENTION_FAILURES
        )


class SandboxRunRecord(_Record):
    """One command, without argument values, environment values, or output."""

    id: str
    sandbox_id: str
    idempotency_key: str
    state: SandboxRunState
    program: str
    argument_count: int
    environment_names: tuple[str, ...]
    timeout_seconds: float | None
    exit_code: int | None
    stdout_bytes: int | None
    stderr_bytes: int | None
    output_truncated: bool | None
    code: str | None
    started_at: datetime
    finished_at: datetime | None


class SandboxDeletionAttempt(_Record):
    sandbox_id: str
    attempt: int
    outcome: DeletionOutcome
    code: str | None
    started_at: datetime
    finished_at: datetime | None


class SandboxEvent(_Record):
    sandbox_id: str
    sequence: int
    event_type: str
    from_state: SandboxLedgerState | None
    to_state: SandboxLedgerState
    run_id: str | None
    code: str | None
    created_at: datetime
