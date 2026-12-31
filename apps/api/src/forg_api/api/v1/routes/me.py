from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from forg_api.auth.dependencies import (
    Accounts,
    CurrentUser,
    Member,
    client_ip,
    refusal,
    too_many,
)
from forg_api.storage.consent_repository import CONSENT_TEXT, CONSENT_VERSION
from forg_api.storage.invitation_repository import InvalidInvitationError
from forg_api.storage.limit_repository import HOUR, Limit, LimitExceededError

# Open to people who signed in but have no access yet.
router = APIRouter()


class CurrentUserResponse(BaseModel):
    id: str
    created_at: datetime
    github_user_id: str | None
    has_access: bool
    is_admin: bool
    signup_mode: Literal["public", "invite_only"]


class ConsentResponse(BaseModel):
    """What the person is asked to agree to, and whether they have."""

    version: int
    text: str
    accepted_at: datetime | None


class ConsentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The version that was shown, so that nobody accepts a text they have not seen.
    version: int


class RedeemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: Annotated[str, Field(min_length=1, max_length=200)]


@router.get("/me", response_model=CurrentUserResponse)
def get_current_user(user: CurrentUser, accounts: Accounts) -> CurrentUserResponse:
    return CurrentUserResponse(
        id=user.id,
        created_at=user.created_at,
        github_user_id=user.github_user_id,
        has_access=user.access_granted_at is not None,
        is_admin=accounts.is_admin(user),
        signup_mode=accounts.settings.signup_mode,
    )


@router.get("/me/consent", response_model=ConsentResponse)
def get_consent(user: Member, accounts: Accounts) -> ConsentResponse:
    return ConsentResponse(
        version=CONSENT_VERSION,
        text=CONSENT_TEXT,
        accepted_at=accounts.consents.accepted_at(user.id),
    )


@router.put("/me/consent", response_model=ConsentResponse)
def give_consent(body: ConsentRequest, user: Member, accounts: Accounts) -> ConsentResponse:
    if body.version != CONSENT_VERSION:
        raise refusal(409, "This text has changed. Read the current one.", "consent_changed")
    accounts.consents.accept(user.id)
    return get_consent(user, accounts)


@router.delete("/me/consent", status_code=204)
def withdraw_consent(user: Member, accounts: Accounts) -> None:
    """Stop further processing, also of running executions. Deletes nothing."""
    accounts.consents.withdraw(user.id)


@router.post("/invitations/redeem", status_code=204)
def redeem_invitation(
    body: RedeemRequest, request: Request, user: CurrentUser, accounts: Accounts
) -> None:
    settings = accounts.settings
    for subject, maximum in (
        (f"user:{user.id}", settings.limit_invitation_attempts_per_user),
        (f"ip:{client_ip(request, settings)}", settings.limit_invitation_attempts_per_ip),
    ):
        try:
            accounts.limits.hit(Limit("invitation_attempt", maximum, HOUR), subject)
        except LimitExceededError as error:
            raise too_many(accounts, subject, error) from error
    try:
        accounts.redeem(user, body.code)
    except InvalidInvitationError as error:
        raise HTTPException(400, str(error)) from error
