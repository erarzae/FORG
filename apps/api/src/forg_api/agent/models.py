from datetime import datetime
from pathlib import PurePosixPath, PureWindowsPath
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from forg_api.agent.state import TaskStatus

RetrievalStatus = Literal["disabled", "unavailable", "no_results", "successful"]


class TaskCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: Annotated[str, Field(min_length=1, max_length=10_000)]
    # One of the caller's saved repository snapshots.
    repository_id: Annotated[str, Field(min_length=1, max_length=64)] | None = None

    @field_validator("description", mode="before")
    @classmethod
    def strip_description(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip()
        return value


class Task(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    description: str
    status: TaskStatus
    created_at: datetime
    updated_at: datetime
    error: str | None = None
    retrieval_status: RetrievalStatus | None = None
    repository_id: str | None = None
    repository_snapshot_digest: str | None = None


class TaskList(BaseModel):
    items: list[Task]
    total: int


class BulkDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_ids: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=64)]],
        Field(min_length=1, max_length=100),
    ]


class KeptTask(BaseModel):
    task_id: str
    reason: str


class BulkDeleteResult(BaseModel):
    """Which of the requested tasks were deleted, and why the others were not."""

    deleted: list[str]
    kept: list[KeptTask]


class PlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repository_context: str | None = Field(default=None, max_length=50_000)

    @field_validator("repository_context", mode="before")
    @classmethod
    def strip_repository_context(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip() or None
        return value


class RepositoryFact(BaseModel):
    fact: str
    evidence: str


class PlannedFile(BaseModel):
    path: str
    reason: str
    basis: Literal[
        "task_description", "repository_context", "proposed_new_file"
    ]
    evidence: str

    @field_validator("path")
    @classmethod
    def validate_relative_workspace_path(cls, value: str) -> str:
        if not value or value != value.strip():
            raise ValueError("Planned file paths must be non-empty and normalized.")
        if "\\" in value or "\x00" in value or any(ord(char) < 32 for char in value):
            raise ValueError("Planned file paths must use safe relative POSIX syntax.")

        posix_path = PurePosixPath(value)
        windows_path = PureWindowsPath(value)
        if (
            posix_path.is_absolute()
            or windows_path.is_absolute()
            or windows_path.drive
            or value.startswith("~")
        ):
            raise ValueError("Planned file paths must be workspace-relative.")

        parts = value.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            raise ValueError("Planned file paths cannot traverse directories.")
        if any(":" in part or part.endswith((" ", ".")) for part in parts):
            raise ValueError("Planned file paths contain unsafe path components.")
        if any(
            re.fullmatch(
                r"(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?",
                part,
            )
            for part in parts
        ):
            raise ValueError("Planned file paths contain a reserved filename.")
        return value


class PlanStep(BaseModel):
    order: int
    action: str


class TaskPlan(BaseModel):
    summary: str
    requirements: list[str]
    repository_facts: list[RepositoryFact]
    assumptions: list[str]
    files_likely_affected: list[PlannedFile]
    implementation_steps: list[PlanStep]
    potential_risks: list[str]
    verification_strategy: list[str]
    clarifying_questions: list[str]

    @model_validator(mode="after")
    def validate_plan_bounds_and_order(self) -> "TaskPlan":
        collections = (
            self.requirements,
            self.repository_facts,
            self.assumptions,
            self.files_likely_affected,
            self.implementation_steps,
            self.potential_risks,
            self.verification_strategy,
            self.clarifying_questions,
        )
        if any(len(items) > 100 for items in collections):
            raise ValueError("Plan contains too many items.")
        if not self.summary.strip() or not self.implementation_steps:
            raise ValueError("Plan summary and implementation steps are required.")
        if not self.verification_strategy:
            raise ValueError("A verification strategy is required.")
        orders = [step.order for step in self.implementation_steps]
        if orders != list(range(1, len(orders) + 1)):
            raise ValueError("Plan steps must have consecutive order numbers.")
        if any(not step.action.strip() for step in self.implementation_steps):
            raise ValueError("Plan steps cannot be empty.")
        return self


class RetrievedSource(BaseModel):
    """Where one verified Pinecone excerpt came from; its text is not kept."""

    namespace: Literal["project-code", "project-docs"]
    source_path: str
    start_line: int
    end_line: int
    score: float | None = None


class PlanningContext(BaseModel):
    """The repository context that was actually given to the planner."""

    sources: list[RetrievedSource] = Field(default_factory=list)
    inspection_supplied: bool = False
    caller_context_supplied: bool = False
    # Why Pinecone contributed nothing. None if it did, or if this was not recorded.
    retrieval_message: str | None = None


class TaskPlanResponse(BaseModel):
    task_id: str
    status: TaskStatus
    plan: TaskPlan
    retrieval_status: RetrievalStatus | None = None
    # None for plans made before this was recorded.
    context: PlanningContext | None = None
