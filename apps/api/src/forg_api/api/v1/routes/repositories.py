import asyncio
from functools import lru_cache
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from forg_api.core.config import get_settings
from forg_api.repositories.github import GitHubPublicClient
from forg_api.repositories.models import (
    GitHubRepositoryRequest,
    RepositoryList,
    RepositoryResponse,
    TaskRepositoryAssociation,
    TaskRepositoryRequest,
)
from forg_api.repositories.service import RepositoryIntakeError, RepositoryIntakeService
from forg_api.repositories.storage import LocalRepositorySnapshotStorage
from forg_api.storage.database import Database
from forg_api.storage.repository_repository import (
    RepositoryNotFoundError,
    RepositoryNotValidatedError,
    RepositoryRepository,
    TaskRepositoryConflictError,
)

router = APIRouter()


@lru_cache
def get_repository_repository() -> RepositoryRepository:
    return RepositoryRepository(Database(get_settings().database_path))


@lru_cache
def get_repository_intake_service() -> RepositoryIntakeService:
    settings = get_settings()
    storage = LocalRepositorySnapshotStorage(
        settings.repository_storage_root,
        application_source_root=Path(__file__).resolve().parents[4],
        workspace_root=settings.repository_workspace_root,
        max_upload_bytes=settings.repository_upload_max_bytes,
        max_extracted_bytes=settings.repository_extracted_max_bytes,
        max_files=settings.repository_max_files,
        max_compression_ratio=settings.repository_max_compression_ratio,
        max_storage_bytes=settings.repository_storage_max_bytes,
        max_snapshots=settings.repository_storage_max_snapshots,
        max_staging_bytes=settings.repository_staging_max_bytes,
        max_central_directory_bytes=settings.repository_max_central_directory_bytes,
        stale_artifact_seconds=settings.repository_stale_artifact_seconds,
    )
    return RepositoryIntakeService(
        get_repository_repository(),
        storage,
        GitHubPublicClient(),
        max_concurrent=settings.repository_intake_max_concurrent,
    )


RepositoryDependency = Annotated[
    RepositoryRepository, Depends(get_repository_repository)
]
IntakeDependency = Annotated[
    RepositoryIntakeService, Depends(get_repository_intake_service)
]


def _intake_error(error: RepositoryIntakeError) -> HTTPException:
    return HTTPException(status_code=error.status_code, detail=str(error))


def _response(record) -> RepositoryResponse:
    return RepositoryResponse.from_record(record)


@router.post(
    "/repositories/github",
    response_model=RepositoryResponse,
    status_code=status.HTTP_201_CREATED,
)
def register_github_repository(
    request: GitHubRepositoryRequest, intake: IntakeDependency
) -> RepositoryResponse:
    try:
        record = intake.register_github(request.repository, request.branch)
    except RepositoryIntakeError as error:
        raise _intake_error(error) from error
    return _response(record)


@router.post(
    "/repositories/zip",
    response_model=RepositoryResponse,
    status_code=status.HTTP_201_CREATED,
)
async def upload_zip_repository(
    request: Request,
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
        with intake.admission():
            with SpooledTemporaryFile(max_size=1024 * 1024, mode="w+b") as upload:
                total = 0
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > limit:
                        raise HTTPException(
                            status_code=413, detail="Repository upload is too large."
                        )
                    upload.write(chunk)
                upload.seek(0)
                record = await asyncio.to_thread(
                    intake.register_zip_admitted, upload, filename, display_name
                )
    except RepositoryIntakeError as error:
        raise _intake_error(error) from error
    return _response(record)


@router.get("/repositories", response_model=RepositoryList)
def list_repositories(
    repository: RepositoryDependency,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> RepositoryList:
    items, total = repository.list(limit, offset)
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


@router.put(
    "/tasks/{task_id}/repository",
    response_model=TaskRepositoryAssociation,
)
def associate_task_repository(
    task_id: str,
    request: TaskRepositoryRequest,
    repository: RepositoryDependency,
) -> TaskRepositoryAssociation:
    try:
        return repository.associate_task(task_id, request.repository_id)
    except RepositoryNotFoundError as error:
        raise HTTPException(status_code=404, detail="Task or repository not found.") from error
    except RepositoryNotValidatedError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except TaskRepositoryConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
