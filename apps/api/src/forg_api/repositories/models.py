from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class RepositorySourceType(StrEnum):
    GITHUB = "github"
    ZIP = "zip"


class RepositoryValidationStatus(StrEnum):
    VALIDATING = "validating"
    VALIDATED = "validated"
    FAILED = "failed"


class RepositoryRecord(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    display_name: str
    source_type: RepositorySourceType
    original_source_ref: str
    owner: str | None = None
    name: str | None = None
    selected_branch: str | None = None
    commit_sha: str | None = None
    snapshot_digest: str | None = None
    storage_ref: str | None = None
    validation_status: RepositoryValidationStatus
    created_at: datetime
    updated_at: datetime
    safe_error_code: str | None = None
    safe_error_message: str | None = None


class RepositoryResponse(BaseModel):
    id: str
    display_name: str
    source_type: RepositorySourceType
    original_source_ref: str
    owner: str | None = None
    name: str | None = None
    selected_branch: str | None = None
    commit_sha: str | None = None
    snapshot_digest: str | None = None
    validation_status: RepositoryValidationStatus
    created_at: datetime
    updated_at: datetime
    safe_error_code: str | None = None
    safe_error_message: str | None = None

    @classmethod
    def from_record(cls, record: RepositoryRecord) -> "RepositoryResponse":
        return cls(**record.model_dump(exclude={"storage_ref"}))


class RepositoryList(BaseModel):
    items: list[RepositoryResponse]
    total: int


class GitHubRepositoryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repository: str = Field(min_length=1, max_length=512)
    branch: str | None = Field(default=None, min_length=1, max_length=255)


class TaskRepositoryAssociation(BaseModel):
    task_id: str
    repository_id: str
    snapshot_digest: str
    commit_sha: str | None = None


class TaskRepositoryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repository_id: str = Field(min_length=1, max_length=64)


class RepositorySourceRef(BaseModel):
    source_type: Literal["github", "zip"]
    original_source_ref: str
