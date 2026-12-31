from datetime import datetime
from functools import lru_cache
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from forg_api.auth.accounts import ProtectedAccountError
from forg_api.auth.dependencies import Accounts, Administrator
from forg_api.repositories.github import GitHubIntakeError, GitHubPublicClient
from forg_api.storage import diagnostics
from forg_api.storage.audit_repository import AuditEvent
from forg_api.storage.invitation_repository import Invitation, InvitationNotPendingError
from forg_api.storage.user_repository import AccountNotFoundError

# The API router requires an administrator for everything here.
router = APIRouter(prefix="/admin")

PageSize = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]


@lru_cache
def get_github_client() -> GitHubPublicClient:
    return GitHubPublicClient()


class AccountView(BaseModel):
    id: str
    github_user_id: str | None
    email: str | None
    created_at: datetime
    last_seen_at: datetime | None
    has_access: bool
    is_admin: bool
    status: Literal["active", "suspended"]
    status_changed_at: datetime | None
    status_reason: str | None
    task_count: int
    repository_count: int
    execution_count: int
    last_task_at: datetime | None


class AccountPage(BaseModel):
    items: list[AccountView]
    total: int


class AuditPage(BaseModel):
    items: list[AuditEvent]
    total: int


class InvitationPage(BaseModel):
    items: list[Invitation]
    total: int


class StatusChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
    ]


class SuspensionResult(BaseModel):
    executions_cancelled: int
    # None if WorkOS could not be reached. The account is blocked either way.
    sessions_revoked: int | None


class InvitationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    github_username: Annotated[
        str, Field(pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
    ]
    expires_in_days: Annotated[int, Field(ge=1, le=30)] = 7


class NewInvitation(BaseModel):
    invitation: Invitation
    # Shown once; FORG keeps only a hash.
    code: str


@router.get("/accounts", response_model=AccountPage)
def list_accounts(
    accounts: Accounts, limit: PageSize = 50, offset: Offset = 0
) -> AccountPage:
    items, total = accounts.users.accounts(limit, offset)
    return AccountPage(
        items=[
            AccountView(
                **item.model_dump(include=set(AccountView.model_fields)),
                has_access=item.access_granted_at is not None,
                is_admin=accounts.is_admin(item),
            )
            for item in items
        ],
        total=total,
    )


@router.post("/accounts/{account_id}/suspend", response_model=SuspensionResult)
def suspend_account(
    account_id: str, body: StatusChange, admin: Administrator, accounts: Accounts
) -> SuspensionResult:
    try:
        result = accounts.suspend(admin, account_id, body.reason)
    except AccountNotFoundError as error:
        raise HTTPException(404, "Account not found.") from error
    except ProtectedAccountError as error:
        raise HTTPException(
            409,
            "Administrators cannot be suspended here. Remove them from "
            "FORG_ADMIN_GITHUB_IDS first.",
        ) from error
    return SuspensionResult(
        executions_cancelled=result.executions_cancelled,
        sessions_revoked=result.sessions_revoked,
    )


@router.post("/accounts/{account_id}/reinstate", status_code=204)
def reinstate_account(
    account_id: str, body: StatusChange, admin: Administrator, accounts: Accounts
) -> None:
    try:
        accounts.reinstate(admin, account_id, body.reason)
    except AccountNotFoundError as error:
        raise HTTPException(404, "Account not found.") from error


@router.get("/invitations", response_model=InvitationPage)
def list_invitations(
    accounts: Accounts, limit: PageSize = 50, offset: Offset = 0
) -> InvitationPage:
    items, total = accounts.invitations.list(limit, offset)
    return InvitationPage(items=items, total=total)


@router.post("/invitations", response_model=NewInvitation, status_code=201)
def create_invitation(
    body: InvitationRequest,
    admin: Administrator,
    accounts: Accounts,
    github: Annotated[GitHubPublicClient, Depends(get_github_client)],
) -> NewInvitation:
    """Invite the GitHub account that has this username now, by its permanent ID."""
    try:
        github_user_id, login = github.find_user(body.github_username)
    except GitHubIntakeError as error:
        raise HTTPException(error.status_code, str(error)) from error
    existing = accounts.users.by_github_id(github_user_id)
    if existing is not None and existing.access_granted_at is not None:
        raise HTTPException(409, "This GitHub account already has access.")
    invitation, code = accounts.invitations.create(
        github_user_id, login, body.expires_in_days, admin.id
    )
    return NewInvitation(invitation=invitation, code=code)


@router.post("/invitations/{invitation_id}/revoke", status_code=204)
def revoke_invitation(invitation_id: str, admin: Administrator, accounts: Accounts) -> None:
    try:
        accounts.invitations.revoke(invitation_id, admin.id)
    except InvitationNotPendingError as error:
        raise HTTPException(409, "This invitation can no longer be revoked.") from error


@router.get("/diagnostics", response_model=diagnostics.Diagnostics)
def get_diagnostics(accounts: Accounts) -> diagnostics.Diagnostics:
    """Counts and switches only. It runs nothing and accepts no input."""
    return diagnostics.collect(accounts.settings, accounts.users.database)


@router.get("/audit", response_model=AuditPage)
def list_audit_events(
    accounts: Accounts,
    limit: PageSize = 50,
    offset: Offset = 0,
    account_id: Annotated[str | None, Query(max_length=64)] = None,
) -> AuditPage:
    items, total = accounts.audit.list(limit, offset, account_id)
    return AuditPage(items=items, total=total)
