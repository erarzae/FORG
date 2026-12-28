from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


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
    plan_digest: str = Field(min_length=1, max_length=128)
    repository_ref: str | None = Field(default=None, max_length=512)
    repository_id: str | None = Field(default=None, max_length=64)
    repository_snapshot_digest: str | None = Field(default=None, max_length=128)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
