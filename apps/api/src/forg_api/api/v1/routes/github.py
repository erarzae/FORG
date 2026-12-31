from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, status
from pydantic import BaseModel, ConfigDict, Field

from forg_api.api.v1.routes.repositories import (
    GitHub,
    Consent,
    IntakeDependency,
    count_import,
    github_problem as problem,
)
from forg_api.auth.dependencies import Accounts, Member, limited
from forg_api.github_app.service import (
    Authorization,
    ConnectionResult,
    GitHubBranches,
    GitHubRepository,
    GitHubRepositoryList,
    GitHubStatus,
)
from forg_api.repositories.github import GitHubIntakeError
from forg_api.repositories.models import RepositoryResponse
from forg_api.repositories.service import RepositoryIntakeError

router = APIRouter()

GitHubId = Annotated[int, Path(ge=1, le=2**53)]


class CallbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=512)
    state: str = Field(min_length=1, max_length=128)


class SelectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    installation_id: int = Field(ge=1, le=2**53)
    github_repository_id: int = Field(ge=1, le=2**53)
    # The default branch if it is left out.
    branch: str | None = Field(default=None, min_length=1, max_length=255)


RequestLimit = Depends(limited("github_request", "limit_github_requests_per_hour"))


@router.get("/status", response_model=GitHubStatus)
def connection_status(user: Member, github: GitHub) -> GitHubStatus:
    return github.status(user.id)


@router.post(
    "/connect",
    response_model=Authorization,
    dependencies=[Depends(limited("github_connect", "limit_github_connections_per_hour"))],
)
def start_connection(user: Member, github: GitHub) -> Authorization:
    try:
        return github.authorize(user.id)
    except GitHubIntakeError as error:
        raise problem(error) from error


@router.post("/callback", response_model=ConnectionResult, dependencies=[RequestLimit])
def finish_connection(
    request: CallbackRequest, user: Member, github: GitHub
) -> ConnectionResult:
    """Called by the web app's server, as the user whom GitHub sent back."""
    try:
        return github.complete(user.id, request.code, request.state)
    except GitHubIntakeError as error:
        raise problem(error) from error


@router.delete("/connection", status_code=status.HTTP_204_NO_CONTENT)
def disconnect(user: Member, github: GitHub) -> None:
    github.disconnect(user.id)


@router.get(
    "/repositories", response_model=GitHubRepositoryList, dependencies=[RequestLimit]
)
def list_github_repositories(
    user: Member,
    github: GitHub,
    search: Annotated[str, Query(max_length=200)] = "",
) -> GitHubRepositoryList:
    try:
        return github.repositories(user.id, search)
    except GitHubIntakeError as error:
        raise problem(error) from error


@router.get(
    "/installations/{installation_id}/repositories/{github_repository_id}",
    response_model=GitHubRepository,
    dependencies=[RequestLimit],
)
def get_github_repository(
    installation_id: GitHubId, github_repository_id: GitHubId, user: Member, github: GitHub
) -> GitHubRepository:
    try:
        return github.repository(user.id, installation_id, github_repository_id)
    except GitHubIntakeError as error:
        raise problem(error) from error


@router.get(
    "/installations/{installation_id}/repositories/{github_repository_id}/branches",
    response_model=GitHubBranches,
    dependencies=[RequestLimit],
)
def list_github_branches(
    installation_id: GitHubId, github_repository_id: GitHubId, user: Member, github: GitHub
) -> GitHubBranches:
    try:
        return github.branches(user.id, installation_id, github_repository_id)
    except GitHubIntakeError as error:
        raise problem(error) from error


@router.post(
    "/repositories/select",
    response_model=RepositoryResponse,
    dependencies=[Consent, RequestLimit],
)
def select_github_repository(
    request: SelectionRequest,
    user: Member,
    accounts: Accounts,
    github: GitHub,
    intake: IntakeDependency,
) -> RepositoryResponse:
    try:
        record = github.select(
            user.id,
            request.installation_id,
            request.github_repository_id,
            request.branch,
            intake,
            before_download=lambda: count_import(user, accounts),
        )
    except (GitHubIntakeError, RepositoryIntakeError) as error:
        raise problem(error) from error
    return RepositoryResponse.from_record(record)
