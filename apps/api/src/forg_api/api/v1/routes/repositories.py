import asyncio
from functools import lru_cache
from tempfile import SpooledTemporaryFile
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from forg_api.auth.dependencies import Member, limited, refusal, require_consent
from forg_api.core.config import get_settings
from forg_api.github_app.service import GitHubAppService
from forg_api.knowledge.pinecone import PineconeKnowledge
from forg_api.repositories.deletion import (
    RepositoryDeletionError,
    RepositoryDeletionService,
    RepositoryInUseError,
)
from forg_api.repositories.github import GitHubIntakeError, GitHubPublicClient
from forg_api.repositories.models import (
    GitHubRepositoryRequest,
    RepositoryList,
    RepositoryResponse,
    TaskRepositoryAssociation,
    TaskRepositoryRequest,
)
from forg_api.repositories.service import RepositoryIntakeError, RepositoryIntakeService
from forg_api.repositories.storage import open_snapshot_storage
from forg_api.storage.database import Database
from forg_api.storage.repository_repository import (
    RepositoryNotFoundError,
    RepositoryNotValidatedError,
    RepositoryRepository,
    TaskRepositoryConflictError,
)

router = APIRouter()

count_import = limited("repository_import", "limit_repository_imports_per_hour")
ImportLimit = Depends(count_import)
# An upload occupies one of few places, so a slow one must end.
UPLOAD_SECONDS = 300.0
Consent = Depends(require_consent)


@lru_cache
def get_repository_repository() -> RepositoryRepository:
    return RepositoryRepository(Database(get_settings().database_path))


@lru_cache
def get_repository_intake_service() -> RepositoryIntakeService:
    settings = get_settings()
    return RepositoryIntakeService(
        get_repository_repository(),
        open_snapshot_storage(settings),
        GitHubPublicClient(),
        max_concurrent=settings.repository_intake_max_concurrent,
        max_bytes_per_owner=settings.repository_storage_max_bytes_per_user,
        max_snapshots_per_owner=settings.repository_storage_max_snapshots_per_user,
    )


@lru_cache
def get_github_service() -> GitHubAppService:
    settings = get_settings()
    return GitHubAppService(settings, Database(settings.database_path))


def get_deletion_service() -> RepositoryDeletionService:
    settings = get_settings()
    return RepositoryDeletionService(
        Database(settings.database_path),
        lambda: open_snapshot_storage(settings),
        PineconeKnowledge(settings),
    )


GitHub = Annotated[GitHubAppService, Depends(get_github_service)]
RepositoryDependency = Annotated[
    RepositoryRepository, Depends(get_repository_repository)
]
IntakeDependency = Annotated[
    RepositoryIntakeService, Depends(get_repository_intake_service)
]


def _intake_error(error: RepositoryIntakeError) -> HTTPException:
    return HTTPException(status_code=error.status_code, detail=str(error))


def github_problem(error: GitHubIntakeError | RepositoryIntakeError) -> HTTPException:
    return refusal(error.status_code, str(error), error.code)


def verify_repository(
    user: Member,
    repository_id: str,
    repository: RepositoryRepository,
    github: GitHubAppService,
    *,
    attached: bool = False,
) -> None:
    """Before a snapshot is used: it is the user's, and GitHub still allows it.

    Once it is ``attached`` to a task, its branch may be gone from GitHub.
    """
    record = repository.get(repository_id)
    if record is None or record.owner_user_id != user.id:
        raise HTTPException(status_code=404, detail="Repository not found.")
    try:
        if not attached:
            github.verify_current_access(user.id, record)
        elif record.github_repository_id is not None:
            github.require_access(user.id, record)
    except GitHubIntakeError as error:
        raise github_problem(error) from error


def _response(record) -> RepositoryResponse:
    return RepositoryResponse.from_record(record)


@router.post(
    "/repositories/github",
    response_model=RepositoryResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Consent, ImportLimit],
)
def register_github_repository(
    request: GitHubRepositoryRequest, user: Member, intake: IntakeDependency
) -> RepositoryResponse:
    try:
        record = intake.register_github(
            request.repository, request.branch, owner_id=user.id
        )
    except RepositoryIntakeError as error:
        raise _intake_error(error) from error
    return _response(record)


@router.post(
    "/repositories/zip",
    response_model=RepositoryResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Consent, ImportLimit],
)
async def upload_zip_repository(
    request: Request,
    user: Member,
    intake: IntakeDependency,
    filename: Annotated[str, Query(min_length=1, max_length=255)],
    display_name: Annotated[str | None, Query(max_length=128)] = None,
) -> RepositoryResponse:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
    if content_type not in {"application/zip", "application/x-zip-compressed"}:
        raise HTTPException(status_code=415, detail="Content-Type must be application/zip.")
    limit = intake.storage.max_upload_bytes
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > limit:
                raise HTTPException(status_code=413, detail="Repository upload is too large.")
        except ValueError as error:
            raise HTTPException(status_code=400, detail="Invalid Content-Length.") from error
    try:
        with intake.admission(user.id):
            await asyncio.to_thread(intake.require_room, user.id)
            with SpooledTemporaryFile(max_size=1024 * 1024, mode="w+b") as upload:
                total = 0
                try:
                    async with asyncio.timeout(UPLOAD_SECONDS):
                        async for chunk in request.stream():
                            total += len(chunk)
                            if total > limit:
                                raise HTTPException(
                                    status_code=413, detail="Repository upload is too large."
                                )
                            upload.write(chunk)
                except TimeoutError as error:
                    raise HTTPException(
                        status_code=408, detail="The upload took too long. Try again."
                    ) from error
                upload.seek(0)
                record = await asyncio.to_thread(
                    intake.register_zip_admitted, upload, filename, display_name, user.id
                )
    except RepositoryIntakeError as error:
        raise _intake_error(error) from error
    return _response(record)


@router.get("/repositories", response_model=RepositoryList)
def list_repositories(
    user: Member,
    repository: RepositoryDependency,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> RepositoryList:
    items, total = repository.list(limit, offset, user.id)
    return RepositoryList(
        items=[_response(item) for item in items],
        total=total,
    )


@router.get("/repositories/{repository_id}", response_model=RepositoryResponse)
def get_repository(
    repository_id: str, repository: RepositoryDependency
) -> RepositoryResponse:
    record = repository.get(repository_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Repository not found.")
    return _response(record)


@router.delete("/repositories/{repository_id}")
def delete_repository(
    repository_id: str,
    user: Member,
    deletion: Annotated[RepositoryDeletionService, Depends(get_deletion_service)],
    include_tasks: bool = False,
) -> dict[str, int]:
    """Delete one of the caller's repositories: its files, search index, and records.

    Tasks that used it hold plans and changes made from its content, so they go with it,
    but only if ``include_tasks`` says so. After a failure, the same request continues.
    """
    try:
        deleted = deletion.delete(repository_id, user.id, include_tasks=include_tasks)
    except RepositoryNotFoundError as error:
        raise HTTPException(status_code=404, detail="Repository not found.") from error
    except RepositoryInUseError as error:
        raise refusal(409, str(error), "repository_in_use") from error
    except RepositoryDeletionError as error:
        raise refusal(503, str(error), "repository_deletion_incomplete") from error
    return {"deleted_tasks": deleted}


@router.put(
    "/tasks/{task_id}/repository",
    response_model=TaskRepositoryAssociation,
    dependencies=[Consent],
)
def associate_task_repository(
    task_id: str,
    request: TaskRepositoryRequest,
    user: Member,
    repository: RepositoryDependency,
    github: GitHub,
) -> TaskRepositoryAssociation:
    verify_repository(user, request.repository_id, repository, github)
    try:
        return repository.associate_task(task_id, request.repository_id)
    except RepositoryNotFoundError as error:
        raise HTTPException(status_code=404, detail="Task or repository not found.") from error
    except RepositoryNotValidatedError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except TaskRepositoryConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
