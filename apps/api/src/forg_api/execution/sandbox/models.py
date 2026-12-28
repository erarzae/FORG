from datetime import datetime
from enum import StrEnum
from pathlib import PurePosixPath
import re
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SandboxId = Annotated[str, Field(min_length=1, max_length=255)]
ProviderId = Annotated[str, Field(min_length=1, max_length=64)]
TimeoutSeconds = Annotated[float, Field(gt=0, allow_inf_nan=False)]

_ENVIRONMENT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class SandboxStatus(StrEnum):
    """Provider-neutral lifecycle; adapters map their own states onto these."""

    PROVISIONING = "provisioning"
    RUNNING = "running"
    STOPPED = "stopped"
    DELETING = "deleting"
    ERROR = "error"
    UNKNOWN = "unknown"


class _SandboxModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SandboxErrorInfo(_SandboxModel):
    """Sanitized failure details; never raw provider responses."""

    code: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    message: str = Field(min_length=1, max_length=500)


class SandboxCreateRequest(_SandboxModel):
    name: str = Field(pattern=r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
    region: str | None = Field(default=None, min_length=1, max_length=50)


class SandboxInfo(_SandboxModel):
    sandbox_id: SandboxId
    provider: ProviderId
    name: str = Field(min_length=1, max_length=255)
    status: SandboxStatus
    region: str | None = None
    created_at: datetime | None = None
    error: SandboxErrorInfo | None = None


class SandboxCommand(_SandboxModel):
    """One program invocation as argv, so callers never rely on shell parsing."""

    argv: tuple[str, ...] = Field(min_length=1, max_length=128)
    working_directory: str | None = Field(default=None, max_length=1024)
    # Values may be sensitive, so they are excluded from repr().
    environment: dict[str, str] = Field(
        default_factory=dict, max_length=64, repr=False
    )
    # None means the provider's configured command timeout.
    timeout_seconds: TimeoutSeconds | None = None

    @field_validator("argv")
    @classmethod
    def validate_argv(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value[0].strip():
            raise ValueError("A sandbox command requires a program name.")
        if any("\x00" in argument for argument in value):
            raise ValueError("Sandbox command arguments cannot contain NUL bytes.")
        return value

    @field_validator("working_directory")
    @classmethod
    def validate_working_directory(cls, value: str | None) -> str | None:
        if value is None:
            return None
        path = PurePosixPath(value)
        if not path.is_absolute() or ".." in path.parts or "\x00" in value:
            raise ValueError(
                "Sandbox working directory must be an absolute POSIX path without traversal."
            )
        return value

    @field_validator("environment")
    @classmethod
    def validate_environment(cls, value: dict[str, str]) -> dict[str, str]:
        if any(not _ENVIRONMENT_NAME.fullmatch(name) for name in value):
            raise ValueError("Sandbox environment variable names are invalid.")
        if any("\x00" in item for item in value.values()):
            raise ValueError("Sandbox environment values cannot contain NUL bytes.")
        return value


class SandboxCommandResult(_SandboxModel):
    sandbox_id: SandboxId
    provider: ProviderId
    exit_code: int | None = None
    # Command output is untrusted and may contain secrets; keep it out of repr().
    stdout: str = Field(default="", repr=False)
    stderr: str = Field(default="", repr=False)
    output_truncated: bool = False
    timed_out: bool = False
    timeout_seconds: TimeoutSeconds
    duration_ms: int | None = Field(default=None, ge=0)
    error: SandboxErrorInfo | None = None

    @model_validator(mode="after")
    def require_known_outcome(self) -> "SandboxCommandResult":
        if self.exit_code is None and not self.timed_out and self.error is None:
            raise ValueError(
                "A command result requires an exit code, a timeout, or an error."
            )
        return self

    @property
    def succeeded(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and self.error is None
