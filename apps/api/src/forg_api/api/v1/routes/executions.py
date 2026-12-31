from functools import lru_cache
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field

from forg_api.agent.providers.factory import create_code_generator
from forg_api.agent.state import RETRYABLE_STATES, TaskStatus
from forg_api.agent.task_manager import TaskNotFoundError
from forg_api.api.v1.routes.tasks import OrchestratorDependency
from forg_api.auth.dependencies import Accounts, Member, refusal, too_many
from forg_api.core.config import get_settings
from forg_api.execution.admission import AccountInactiveError
from forg_api.execution.authorization import NotAuthorizedError
from forg_api.execution.coding import (
    CodingApproval,
    CodingDetail,
    CodingProposal,
    CodingRequest,
    CodingService,
    RepositoryLockedError,
)
from forg_api.execution.connectivity import ConnectivityCheckService
from forg_api.execution.models import ExecutionKind
from forg_api.execution.sandbox.errors import SandboxError
from forg_api.execution.service import ExecutionService, ExecutionStatus, ExecutionView
from forg_api.execution.specification import (
    MAX_COMMANDS,
    MAX_REPAIRS,
    SpecificationConflictError,
    SpecificationError,
)
from forg_api.github_app.service import GitHubAppService
from forg_api.repositories.storage import open_snapshot_storage
from forg_api.repositories.workspaces import TaskWorkspaceResolver
from forg_api.storage.database import Database
from forg_api.storage.execution_repository import (
    ActiveExecutionExistsError,
    ApprovalUsedError,
    ExecutionNotFoundError,
    NotTaskOwnerError,
)
from forg_api.storage.limit_repository import LimitExceededError
from forg_api.storage.repository_repository import RepositoryRepository

router = APIRouter()


class ConnectivityCheckRequest(BaseModel):
    """No command, path, or environment is accepted."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["connectivity_check"]


class CodingStartRequest(BaseModel):
    """Sending this is the approval, of exactly the specification with this digest."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["coding"]
    approved_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class CheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    argv: tuple[Annotated[str, Field(min_length=1, max_length=255)], ...] = Field(
        min_length=2, max_length=10
    )
    working_directory: str = Field(default=".", max_length=255)


class SpecificationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    files: list[Annotated[str, Field(min_length=1, max_length=255)]] = Field(
        min_length=1, max_length=20
    )
    allow_deletion: bool = False
    max_repairs: int = Field(default=MAX_REPAIRS, ge=0, le=MAX_REPAIRS)
    # Parse the changed files, which works without any packages.
    check_syntax: bool = True
    checks: list[CheckRequest] = Field(default_factory=list, max_length=MAX_COMMANDS)


@lru_cache
def get_connectivity_service() -> ConnectivityCheckService:
    # One instance, because it is what keeps checks from running side by side.
    settings = get_settings()
    return ConnectivityCheckService(settings, Database(settings.database_path))


@lru_cache
def get_coding_service() -> CodingService:
    settings = get_settings()
    database = Database(settings.database_path)
    return CodingService(
        settings,
        database,
        generator_factory=create_code_generator,
        # Without a fallback: only the task's own attached snapshot is ever used.
        snapshots=TaskWorkspaceResolver(
            RepositoryRepository(database), lambda: open_snapshot_storage(settings)
        ),
        access=GitHubAppService(settings, database),
    )


ServiceDependency = Annotated[
    ConnectivityCheckService, Depends(get_connectivity_service)
]
CodingDependency = Annotated[CodingService, Depends(get_coding_service)]


def may_check(user: Member, accounts: Accounts) -> bool:
    """A connectivity check tests FORG's own setup, so only administrators may run it.

    It gives no right to code: that belongs to the owner of a task alone.
    """
    return accounts.is_admin(user)


MayCheck = Annotated[bool, Depends(may_check)]


def refused(accounts: Accounts, user: Member, error: PermissionError) -> HTTPException:
    """Answer a refusal, and keep it in the audit history."""
    code = getattr(error, "code", "not_permitted")
    accounts.audit.suspicious("coding.refused", f"user:{user.id}", reason=code)
    status_code = 503 if code == "repository_access_unverified" else 403
    return refusal(status_code, str(error), code)


@router.get("/execution/status", response_model=ExecutionStatus)
def execution_status(
    service: ServiceDependency, _user: Member, checking: MayCheck
) -> ExecutionStatus:
    """Report the configuration only; this never contacts the provider."""
    return service.status().model_copy(
        update={
            "allowed": True,
            "may_check": checking,
            "connected_repositories": get_settings().coding_on_connected_repositories,
        }
    )


@router.post(
    "/tasks/{task_id}/executions",
    response_model=ExecutionView,
    status_code=status.HTTP_202_ACCEPTED,
)
def request_execution(
    task_id: str,
    request: Annotated[
        ConnectivityCheckRequest | CodingStartRequest, Field(discriminator="kind")
    ],
    background_tasks: BackgroundTasks,
    user: Member,
    accounts: Accounts,
    checking: MayCheck,
    orchestrator: OrchestratorDependency,
    checks: ServiceDependency,
    coding: CodingDependency,
    idempotency_key: Annotated[
        str, Header(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    ],
) -> ExecutionView:
    """Run FORG's fixed connectivity check, or make the changes that this approves.

    Send a new Idempotency-Key for each intended run, and the same one when repeating a
    request whose answer was lost, so that it cannot start a second billable sandbox.
    """
    service: ExecutionService = checks
    try:
        task = orchestrator.get(task_id)
        if isinstance(request, CodingStartRequest):
            service = coding
            view = coding.start(task_id, user.id, request.approved_digest, idempotency_key)
        else:
            if not checking:
                raise refusal(
                    403,
                    "Only administrators can run a connectivity check.",
                    "administrator_required",
                )
            if task.status not in {
                TaskStatus.QUEUED, TaskStatus.PLANNING, *RETRYABLE_STATES
            }:
                raise HTTPException(
                    status_code=409,
                    detail="A connectivity check needs a task that is neither running nor cancelled.",
                )
            view = checks.request(task_id, idempotency_key, user.id)
    except (TaskNotFoundError, ExecutionNotFoundError) as error:
        raise HTTPException(status_code=404, detail="Task not found.") from error
    except RepositoryLockedError as error:
        raise refusal(403, str(error), "connected_repositories_disabled") from error
    except (NotAuthorizedError, NotTaskOwnerError) as error:
        raise refused(accounts, user, error) from error
    except SandboxError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except (ActiveExecutionExistsError, ApprovalUsedError, SpecificationError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except LimitExceededError as error:
        raise too_many(accounts, f"user:{user.id}", error) from error
    except AccountInactiveError as error:
        raise refusal(403, str(error), "suspended") from error
    background_tasks.add_task(service.run_requested)
    return view


@router.get("/tasks/{task_id}/coding", response_model=CodingDetail)
def latest_coding(task_id: str, coding: CodingDependency) -> CodingDetail:
    """The task's newest coding execution, whatever else has run since."""
    detail = coding.latest_detail(task_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="FORG has not changed any code yet.")
    return detail


@router.get("/tasks/{task_id}/coding/proposal", response_model=CodingProposal)
def suggest_coding(
    task_id: str, user: Member, accounts: Accounts, coding: CodingDependency
) -> CodingProposal:
    """Suggest files and checks from the plan and the repository. Nothing is stored."""
    try:
        return coding.suggest(task_id, user.id)
    except NotAuthorizedError as error:
        raise refused(accounts, user, error) from error
    except SpecificationError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post("/tasks/{task_id}/coding/specification", response_model=CodingApproval)
def submit_coding_specification(
    task_id: str,
    body: SpecificationRequest,
    user: Member,
    accounts: Accounts,
    coding: CodingDependency,
) -> CodingApproval:
    """Store what the owner would approve, and return it for review. Nothing runs."""
    try:
        return coding.submit(task_id, user.id, CodingRequest(**body.model_dump()))
    except NotAuthorizedError as error:
        raise refused(accounts, user, error) from error
    except RepositoryLockedError as error:
        raise refusal(403, str(error), "connected_repositories_disabled") from error
    except SpecificationConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except SpecificationError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.post(
    "/tasks/{task_id}/executions/{execution_id}/cancel", response_model=ExecutionView
)
def cancel_execution(
    task_id: str,
    execution_id: str,
    background_tasks: BackgroundTasks,
    coding: CodingDependency,
    checks: ServiceDependency,
) -> ExecutionView:
    """Stop an execution of the caller's task. Its sandbox is then deleted."""
    view = coding.cancel(task_id, execution_id)
    if view is None:
        raise HTTPException(status_code=404, detail="Execution not found.")
    # Ends one that no worker has claimed yet. A claimed one notices by itself.
    service = coding if view.kind is ExecutionKind.CODING else checks
    background_tasks.add_task(service.run_requested)
    return view


@router.get(
    "/tasks/{task_id}/executions/{execution_id}/coding", response_model=CodingDetail
)
def coding_detail(
    task_id: str, execution_id: str, coding: CodingDependency
) -> CodingDetail:
    """What was approved, by whom, and the changes and check results for review."""
    detail = coding.detail(task_id, execution_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Execution not found.")
    return detail


@router.get("/tasks/{task_id}/executions/latest", response_model=ExecutionView)
def latest_execution(
    task_id: str, orchestrator: OrchestratorDependency, service: ServiceDependency
) -> ExecutionView:
    try:
        orchestrator.get(task_id)
    except TaskNotFoundError as error:
        raise HTTPException(status_code=404, detail="Task not found.") from error
    view = service.latest(task_id)
    if view is None:
        raise HTTPException(
            status_code=404, detail="This task has no execution."
        )
    return view
