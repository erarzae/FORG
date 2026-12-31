import asyncio
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from functools import lru_cache
import logging
import time
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status

from forg_api.agent.models import (
    BulkDeleteRequest,
    BulkDeleteResult,
    PlanRequest,
    Task,
    TaskCreate,
    TaskList,
    TaskPlanResponse,
)
from forg_api.agent.orchestrator import AgentOrchestrator
from forg_api.agent.planner import (
    PlannerAuthenticationError,
    PlannerInvalidRequestError,
    PlannerInvalidResponseError,
    PlannerProviderError,
    PlannerQuotaError,
    PlannerRateLimitError,
    PlannerTimeoutError,
    PlannerTransientError,
    PlannerUnavailableError,
)
from forg_api.agent.task_manager import (
    ActiveTaskDeletionError,
    InvalidTaskTransitionError,
    TaskManager,
    TaskNotFoundError,
    TaskPlanNotFoundError,
)
from forg_api.agent.planner import MAX_PLANNING_ATTEMPTS, GroundedPlanner
from forg_api.agent.providers.factory import create_planning_provider
from forg_api.auth.accounts import AccountService
from forg_api.auth.dependencies import (
    Accounts,
    Member,
    limited,
    require_consent,
    shared_budget,
    too_many,
)
from forg_api.core.config import Settings, get_settings
from forg_api.storage.database import Database
from forg_api.storage.task_repository import TaskRepository
from forg_api.repositories.workspaces import (
    SnapshotUnavailableError,
    TaskWorkspaceResolver,
)
from forg_api.repository_inspection import (
    LocalReadOnlyWorkspace,
    ReadOnlyWorkspace,
    RepositoryInspection,
    RepositoryInspectionService,
)
from forg_api.knowledge.pinecone import PineconeKnowledge, project_identity
from forg_api.repository_indexing.service import (
    RepositoryIndexStatus,
    RepositoryIndexingService,
)
from forg_api.storage.index_repository import RepositoryIndexRepository
from forg_api.storage.execution_repository import ExecutionRepository
from forg_api.storage.limit_repository import LimitExceededError
from forg_api.storage.task_repository import PLANNING_LEASE
from forg_api.repository_retrieval.service import RepositoryRetrievalService
from forg_api.storage.repository_repository import (
    RepositoryNotFoundError,
    RepositoryNotValidatedError,
)
from forg_api.api.v1.routes.repositories import (
    GitHub,
    RepositoryDependency,
    get_repository_intake_service,
    get_repository_repository,
    verify_repository,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# Longer than planning can take: retrieval and each provider call have their own timeouts.
PLANNING_SLOT_SECONDS = 600
# Hosts end a request that is not answered in time, a Sprite's address after 100 seconds.
PLAN_ANSWER_SECONDS = 80.0
_unfinished_plans: set[asyncio.Task[TaskPlanResponse]] = set()


async def answer_in_time(
    planning: Coroutine[None, None, TaskPlanResponse], seconds: float
) -> TaskPlanResponse:
    """Return the plan, or stop waiting for it while the work goes on.

    Its outcome is saved with the task either way, where the web app finds it.
    """
    job = asyncio.create_task(planning)
    # The event loop alone would not keep it.
    _unfinished_plans.add(job)
    job.add_done_callback(_unfinished_plans.discard)
    done, _ = await asyncio.wait({job}, timeout=seconds)
    if done:
        return job.result()
    job.add_done_callback(_note_late_failure)
    raise HTTPException(
        504,
        "Planning takes longer than usual. It goes on, and the plan appears here when it "
        "is ready.",
    )


def _note_late_failure(job: asyncio.Task[TaskPlanResponse]) -> None:
    if not job.cancelled() and (error := job.exception()) is not None:
        logger.warning("A plan failed after its request (%s).", type(error).__name__)


def planning_slot_seconds(settings: Settings) -> float:
    """Longer than planning can take with the configured limits, so no slot ends early."""
    calls = settings.gemini_max_retries + 1
    answer = calls * settings.gemini_timeout_seconds + settings.gemini_rate_limit_wait_seconds
    return max(PLANNING_SLOT_SECONDS, MAX_PLANNING_ATTEMPTS * answer + 60)


# A plan's places are held this long and renewed, so a crash frees them soon.
PLANNING_LEASE_SECONDS = 90.0
PLANNING_RENEW_SECONDS = 20.0


@asynccontextmanager
async def planning_place(
    accounts: AccountService, task_id: str, subject: str
) -> AsyncIterator[None]:
    """Hold a place to plan, and show that this task's plan is still being made.

    ``ExecutionRecovery`` ends the planning of a task that nobody shows this for.
    """
    settings, limits = accounts.settings, accounts.limits
    ends_at = time.monotonic() + planning_slot_seconds(settings)
    with (
        limits.slot(
            "planning",
            subject,
            per_subject=settings.max_concurrent_plans_per_user,
            total=settings.max_concurrent_plans,
            seconds=PLANNING_LEASE_SECONDS,
        ) as place,
        limits.slot(
            PLANNING_LEASE, task_id, per_subject=1, total=1_000_000,
            seconds=PLANNING_LEASE_SECONDS,
        ) as lease,
    ):

        async def keep() -> None:
            # Not forever: planning that hangs must end as well.
            while time.monotonic() < ends_at:
                await asyncio.sleep(PLANNING_RENEW_SECONDS)
                for slot in (place, lease):
                    try:
                        await asyncio.to_thread(limits.renew, slot, PLANNING_LEASE_SECONDS)
                    except Exception as error:
                        logger.warning("A planning lease was not renewed (%s).", type(error).__name__)

        keeper = asyncio.create_task(keep())
        try:
            yield
        finally:
            keeper.cancel()


@lru_cache
def get_workspace_resolver() -> TaskWorkspaceResolver:
    settings = get_settings()
    workspace_root = settings.repository_workspace_root
    accounts = AccountService(settings, Database(settings.database_path))

    def may_use_fallback(task_id: str) -> bool:
        """The workspace is a folder on the server, so only administrators read it."""
        owner = accounts.users.task_owner(task_id)
        return owner is None or accounts.is_admin(owner)

    fallback: LocalReadOnlyWorkspace | None = None
    if workspace_root:
        try:
            fallback = LocalReadOnlyWorkspace(workspace_root)
        except ValueError:
            logger.warning(
                "FORG_WORKSPACE_ROOT is not a directory this process can open. Tasks "
                "without an attached repository will have no repository context."
            )
    return TaskWorkspaceResolver(
        get_repository_repository(),
        lambda: get_repository_intake_service().storage,
        fallback,
        may_use_fallback=may_use_fallback,
    )


@lru_cache
def get_orchestrator() -> AgentOrchestrator:
    settings = get_settings()
    database = Database(settings.database_path)
    planner = GroundedPlanner(create_planning_provider(settings))
    workspaces = get_workspace_resolver()
    retriever = RepositoryRetrievalService(
        workspaces.fallback, PineconeKnowledge(settings)
    )
    return AgentOrchestrator(
        TaskManager(
            TaskRepository(database),
            execution_repository=ExecutionRepository(database),
        ),
        planner,
        retriever=retriever,
        workspaces=workspaces,
    )


def get_task_workspace(
    task_id: str,
    workspaces: Annotated[TaskWorkspaceResolver, Depends(get_workspace_resolver)],
) -> ReadOnlyWorkspace | None:
    try:
        return workspaces.resolve(task_id)
    except RepositoryNotFoundError as error:
        raise HTTPException(status_code=404, detail="Task not found.") from error
    except SnapshotUnavailableError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


Workspaces = Annotated[TaskWorkspaceResolver, Depends(get_workspace_resolver)]


def verify_task_repository(
    task_id: str,
    user: Member,
    accounts: Accounts,
    workspaces: Workspaces,
    repository: RepositoryDependency,
    github: GitHub,
) -> None:
    """Before FORG reads or sends a task's files: consent, ownership, and GitHub access."""
    try:
        if workspaces.identity(task_id) is None:
            return
        association = repository.get_task_association(task_id)
    except RepositoryNotFoundError as error:
        raise HTTPException(status_code=404, detail="Task not found.") from error
    except SnapshotUnavailableError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    require_consent(user, accounts)
    if association is not None:
        verify_repository(
            user, association.repository_id, repository, github, attached=True
        )


VerifiedRepository = Depends(verify_task_repository)

TaskWorkspaceDependency = Annotated[
    ReadOnlyWorkspace | None, Depends(get_task_workspace)
]


def get_repository_inspection_service(
    workspace: TaskWorkspaceDependency,
) -> RepositoryInspectionService | None:
    return RepositoryInspectionService(workspace) if workspace is not None else None


def get_repository_indexing_service(
    task_id: str,
    workspace: TaskWorkspaceDependency,
    workspaces: Workspaces,
) -> RepositoryIndexingService | None:
    if workspace is None:
        return None
    settings = get_settings()
    return RepositoryIndexingService(
        workspace,
        PineconeKnowledge(settings),
        RepositoryIndexRepository(Database(settings.database_path)),
        owner_id=workspaces.owner(task_id),
    )


def get_repository_index_repository() -> RepositoryIndexRepository:
    return RepositoryIndexRepository(Database(get_settings().database_path))


OrchestratorDependency = Annotated[AgentOrchestrator, Depends(get_orchestrator)]
InspectionServiceDependency = Annotated[
    RepositoryInspectionService | None, Depends(get_repository_inspection_service)
]
IndexingServiceDependency = Annotated[
    RepositoryIndexingService | None, Depends(get_repository_indexing_service)
]
IndexRepositoryDependency = Annotated[
    RepositoryIndexRepository, Depends(get_repository_index_repository)
]


@router.post(
    "",
    response_model=Task,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(limited("task", "limit_tasks_per_hour"))],
)
def submit_task(
    request: TaskCreate,
    user: Member,
    accounts: Accounts,
    orchestrator: OrchestratorDependency,
    repository: RepositoryDependency,
    github: GitHub,
) -> Task:
    if request.repository_id is not None:
        require_consent(user, accounts)
        verify_repository(user, request.repository_id, repository, github)
    try:
        return orchestrator.submit(request, user.id)
    except RepositoryNotFoundError as error:
        raise HTTPException(status_code=404, detail="Repository not found.") from error
    except RepositoryNotValidatedError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.get("", response_model=TaskList)
def list_tasks(
    user: Member,
    orchestrator: OrchestratorDependency,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> TaskList:
    items, total = orchestrator.list(limit=limit, offset=offset, owner_id=user.id)
    return TaskList(items=items, total=total)


@router.delete("/{task_id}")
def delete_task(
    task_id: str, user: Member, orchestrator: OrchestratorDependency
) -> dict[str, bool]:
    try:
        orchestrator.delete(task_id, user.id)
    except TaskNotFoundError as error:
        raise HTTPException(status_code=404, detail="Task not found.") from error
    except ActiveTaskDeletionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {"deleted": True}


@router.post("/bulk-delete", response_model=BulkDeleteResult)
def delete_tasks(
    request: BulkDeleteRequest, user: Member, orchestrator: OrchestratorDependency
) -> BulkDeleteResult:
    return orchestrator.delete_many(request.task_ids, user.id)


@router.delete("")
def clear_task_history(
    user: Member, orchestrator: OrchestratorDependency
) -> dict[str, int]:
    deleted_count = orchestrator.clear_history(user.id)
    return {"deleted_count": deleted_count}


@router.get("/{task_id}", response_model=Task)
def get_task(task_id: str, orchestrator: OrchestratorDependency) -> Task:
    try:
        return orchestrator.get(task_id)
    except TaskNotFoundError as error:
        raise HTTPException(status_code=404, detail="Task not found.") from error


@router.post("/{task_id}/cancel", response_model=Task)
def cancel_task(task_id: str, orchestrator: OrchestratorDependency) -> Task:
    try:
        return orchestrator.cancel(task_id)
    except TaskNotFoundError as error:
        raise HTTPException(status_code=404, detail="Task not found.") from error
    except InvalidTaskTransitionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post(
    "/{task_id}/repository/inspect",
    response_model=RepositoryInspection,
    dependencies=[
        Depends(limited("indexing", "limit_indexing_batches_per_hour")),
        VerifiedRepository,
    ],
)
def inspect_task_repository(
    task_id: str,
    orchestrator: OrchestratorDependency,
    inspector: InspectionServiceDependency,
) -> RepositoryInspection:
    try:
        orchestrator.get(task_id)
    except TaskNotFoundError as error:
        raise HTTPException(status_code=404, detail="Task not found.") from error
    if inspector is None:
        raise HTTPException(
            status_code=503,
            detail=(
                "Repository inspection is not configured. Attach a repository to this "
                "task, or set FORG_WORKSPACE_ROOT to a trusted workspace directory on "
                "the backend."
            ),
        )
    inspection = inspector.inspect()
    return orchestrator.attach_repository_inspection(task_id, inspection)


@router.get("/{task_id}/repository", response_model=RepositoryInspection)
def get_task_repository_inspection(
    task_id: str,
    orchestrator: OrchestratorDependency,
) -> RepositoryInspection:
    try:
        inspection = orchestrator.get_repository_inspection(task_id)
        current = inspection is not None and orchestrator.describes_attached_repository(
            task_id, inspection.repository_id
        )
    except TaskNotFoundError as error:
        raise HTTPException(status_code=404, detail="Task not found.") from error
    except SnapshotUnavailableError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    if inspection is None or not current:
        raise HTTPException(
            status_code=404, detail="No repository inspection is associated with this task."
        )
    return inspection


@router.post(
    "/{task_id}/repository/index",
    response_model=RepositoryIndexStatus,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[
        Depends(
            shared_budget(
                "indexing",
                "limit_indexing_batches_per_hour",
                "limit_indexing_batches_per_user_per_day",
                "limit_indexing_batches_per_day",
            )
        ),
        VerifiedRepository,
    ],
)
def start_task_repository_indexing(
    task_id: str,
    background_tasks: BackgroundTasks,
    orchestrator: OrchestratorDependency,
    indexer: IndexingServiceDependency,
) -> RepositoryIndexStatus:
    try:
        orchestrator.get(task_id)
        inspection = orchestrator.get_repository_inspection(task_id)
    except TaskNotFoundError as error:
        raise HTTPException(status_code=404, detail="Task not found.") from error
    if inspection is None:
        raise HTTPException(
            status_code=409,
            detail="Inspect this task's repository before indexing.",
        )
    if indexer is None:
        raise HTTPException(
            status_code=503,
            detail="Repository indexing is unavailable because the workspace is not configured.",
        )
    if not indexer.start(task_id):
        raise HTTPException(
            status_code=409,
            detail="An indexing operation is already running for this repository.",
        )
    background_tasks.add_task(indexer.run, task_id, inspection)
    result = indexer.get_status(task_id)
    if result is None:
        raise HTTPException(status_code=500, detail="Indexing status could not be stored.")
    return result


@router.get(
    "/{task_id}/repository/index",
    response_model=RepositoryIndexStatus,
)
def get_task_repository_index_status(
    task_id: str,
    orchestrator: OrchestratorDependency,
    index_repository: IndexRepositoryDependency,
    workspaces: Workspaces,
) -> RepositoryIndexStatus:
    try:
        orchestrator.get(task_id)
        run = index_repository.get_run(task_id)
        # One from before each developer had an index of their own no longer counts.
        current = (
            run is not None
            and run.project_id
            == project_identity(workspaces.owner(task_id), run.repository_id)
            and orchestrator.describes_attached_repository(task_id, run.repository_id)
        )
    except TaskNotFoundError as error:
        raise HTTPException(status_code=404, detail="Task not found.") from error
    except SnapshotUnavailableError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    if run is None or not current:
        raise HTTPException(
            status_code=404,
            detail="No repository indexing operation is associated with this task.",
        )
    return RepositoryIndexStatus.from_state(run)


@router.post(
    "/{task_id}/plan",
    response_model=TaskPlanResponse,
    dependencies=[
        Depends(
            shared_budget(
                "plan",
                "limit_plans_per_hour",
                "limit_plans_per_user_per_day",
                "limit_plans_per_day",
                "limit_plans_of_new_accounts_per_day",
            )
        ),
        VerifiedRepository,
    ],
)
async def start_task_planning(
    task_id: str,
    user: Member,
    accounts: Accounts,
    orchestrator: OrchestratorDependency,
    request: PlanRequest | None = None,
) -> TaskPlanResponse:
    subject = f"user:{user.id}"

    async def make_plan() -> TaskPlanResponse:
        async with planning_place(accounts, task_id, subject):
            return await orchestrator.plan_task(
                task_id,
                request.repository_context if request is not None else None,
            )

    try:
        return await answer_in_time(make_plan(), PLAN_ANSWER_SECONDS)
    except LimitExceededError as error:
        raise too_many(accounts, subject, error) from error
    except TaskNotFoundError as error:
        raise HTTPException(status_code=404, detail="Task not found.") from error
    except (InvalidTaskTransitionError, SnapshotUnavailableError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except PlannerUnavailableError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except PlannerAuthenticationError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    except PlannerRateLimitError as error:
        raise HTTPException(
            status_code=429,
            detail=str(error),
            headers={"Retry-After": str(error.retry_after)} if error.retry_after else None,
        ) from error
    except PlannerQuotaError as error:
        raise HTTPException(status_code=429, detail=str(error)) from error
    except PlannerTimeoutError as error:
        raise HTTPException(status_code=504, detail=str(error)) from error
    except PlannerTransientError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except PlannerInvalidRequestError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except (PlannerProviderError, PlannerInvalidResponseError) as error:
        raise HTTPException(status_code=502, detail=str(error)) from error


@router.get("/{task_id}/plan", response_model=TaskPlanResponse)
def retrieve_task_plan(
    task_id: str,
    orchestrator: OrchestratorDependency,
) -> TaskPlanResponse:
    try:
        return orchestrator.get_plan(task_id)
    except TaskNotFoundError as error:
        raise HTTPException(status_code=404, detail="Task not found.") from error
    except TaskPlanNotFoundError as error:
        raise HTTPException(
            status_code=404,
            detail="No plan is stored for this task.",
        ) from error
