from functools import lru_cache
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status

from forg_api.agent.models import PlanRequest, Task, TaskCreate, TaskList, TaskPlanResponse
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
from forg_api.agent.planner import GroundedPlanner
from forg_api.agent.providers.factory import create_planning_provider
from forg_api.core.config import get_settings
from forg_api.storage.database import Database
from forg_api.storage.task_repository import TaskRepository
from forg_api.repository_inspection import (
    LocalReadOnlyWorkspace,
    RepositoryInspection,
    RepositoryInspectionService,
)
from forg_api.knowledge.pinecone import PineconeKnowledge
from forg_api.repository_indexing.service import (
    RepositoryIndexStatus,
    RepositoryIndexingService,
)
from forg_api.storage.index_repository import RepositoryIndexRepository
from forg_api.storage.execution_repository import ExecutionRepository
from forg_api.repository_retrieval.service import RepositoryRetrievalService

router = APIRouter()


@lru_cache
def get_orchestrator() -> AgentOrchestrator:
    settings = get_settings()
    database = Database(settings.database_path)
    planner = GroundedPlanner(create_planning_provider(settings))
    inspector = get_repository_inspection_service()
    retriever = RepositoryRetrievalService(
        inspector.workspace if inspector is not None else None,
        PineconeKnowledge(settings),
    )
    return AgentOrchestrator(
        TaskManager(
            TaskRepository(database),
            execution_repository=ExecutionRepository(database),
        ),
        planner,
        retriever=retriever,
    )


@lru_cache
def get_repository_inspection_service() -> RepositoryInspectionService | None:
    workspace_root = get_settings().repository_workspace_root
    if not workspace_root:
        return None
    try:
        return RepositoryInspectionService(LocalReadOnlyWorkspace(workspace_root))
    except ValueError:
        return None


def get_repository_indexing_service() -> RepositoryIndexingService | None:
    inspector = get_repository_inspection_service()
    if inspector is None:
        return None
    settings = get_settings()
    return RepositoryIndexingService(
        inspector.workspace,
        PineconeKnowledge(settings),
        RepositoryIndexRepository(Database(settings.database_path)),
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


@router.post("", response_model=Task, status_code=status.HTTP_201_CREATED)
def submit_task(request: TaskCreate, orchestrator: OrchestratorDependency) -> Task:
    return orchestrator.submit(request)


@router.get("", response_model=TaskList)
def list_tasks(
    orchestrator: OrchestratorDependency,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> TaskList:
    items, total = orchestrator.list(limit=limit, offset=offset)
    return TaskList(items=items, total=total)


@router.delete("/{task_id}")
def delete_task(task_id: str, orchestrator: OrchestratorDependency) -> dict[str, bool]:
    try:
        orchestrator.delete(task_id)
    except TaskNotFoundError as error:
        raise HTTPException(status_code=404, detail="Task not found.") from error
    except ActiveTaskDeletionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {"deleted": True}


@router.delete("")
def clear_task_history(orchestrator: OrchestratorDependency) -> dict[str, int]:
    deleted_count = orchestrator.clear_history()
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


@router.post("/{task_id}/repository/inspect", response_model=RepositoryInspection)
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
                "Repository inspection is not configured. Set FORG_WORKSPACE_ROOT "
                "to a trusted workspace directory on the backend."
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
    except TaskNotFoundError as error:
        raise HTTPException(status_code=404, detail="Task not found.") from error
    if inspection is None:
        raise HTTPException(
            status_code=404, detail="No repository inspection is associated with this task."
        )
    return inspection


@router.post(
    "/{task_id}/repository/index",
    response_model=RepositoryIndexStatus,
    status_code=status.HTTP_202_ACCEPTED,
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
            detail="Inspect the configured repository for this task before indexing.",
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
) -> RepositoryIndexStatus:
    try:
        orchestrator.get(task_id)
    except TaskNotFoundError as error:
        raise HTTPException(status_code=404, detail="Task not found.") from error
    run = index_repository.get_run(task_id)
    if run is None:
        raise HTTPException(
            status_code=404,
            detail="No repository indexing operation is associated with this task.",
        )
    return RepositoryIndexStatus.from_state(run)


@router.post("/{task_id}/plan", response_model=TaskPlanResponse)
async def start_task_planning(
    task_id: str,
    orchestrator: OrchestratorDependency,
    request: PlanRequest | None = None,
) -> TaskPlanResponse:
    try:
        return await orchestrator.plan_task(
            task_id,
            request.repository_context if request is not None else None,
        )
    except TaskNotFoundError as error:
        raise HTTPException(status_code=404, detail="Task not found.") from error
    except InvalidTaskTransitionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except PlannerUnavailableError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except PlannerAuthenticationError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    except PlannerRateLimitError as error:
        raise HTTPException(status_code=429, detail=str(error)) from error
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
