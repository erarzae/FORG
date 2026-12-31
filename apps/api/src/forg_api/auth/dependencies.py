"""Identifies the caller of an API route and what they may do."""

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import ipaddress
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from forg_api.auth.accounts import AccountService, AccountSuspendedError
from forg_api.auth.tokens import (
    InvalidTokenError,
    VerificationUnavailableError,
    WorkOSTokenVerifier,
)
from forg_api.auth.workos_api import GitHubIdentityError, WorkOSUnavailableError
from forg_api.core.config import Settings, get_settings
from forg_api.storage.consent_repository import ConsentRequiredError
from forg_api.storage.database import Database
from forg_api.storage.limit_repository import (
    DAY,
    HOUR,
    Limit,
    LimitExceededError,
    RequestRate,
)
from forg_api.storage.user_repository import User

# Tells the web app which screen to show. It is not a security boundary.
REASON_HEADER = "X-FORG-Reason"
_requests = RequestRate()
_bearer = HTTPBearer(auto_error=False, description="A WorkOS AuthKit access token.")


@lru_cache
def get_token_verifier() -> WorkOSTokenVerifier | None:
    client_id = get_settings().workos_client_id
    return WorkOSTokenVerifier(client_id) if client_id else None


@lru_cache
def get_account_service() -> AccountService:
    settings = get_settings()
    return AccountService(settings, Database(settings.database_path))


Accounts = Annotated[AccountService, Depends(get_account_service)]


def refusal(status: int, detail: str, reason: str) -> HTTPException:
    return HTTPException(status, detail, headers={REASON_HEADER: reason})


def client_ip(request: Request, settings: Settings) -> str:
    """The caller's address, or the web app's report of it if the web app is trusted.

    Only the last forwarded address counts: a caller can invent the ones before it.
    """
    peer = request.client.host if request.client else "unknown"
    if peer not in settings.trusted_proxy_addresses:
        return peer
    reported = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
    try:
        return str(ipaddress.ip_address(reported))
    except ValueError:
        return peer


def too_many(accounts: AccountService, subject: str, error: LimitExceededError) -> HTTPException:
    accounts.audit.suspicious("limit.exceeded", subject, limit=error.name)
    return HTTPException(
        429, str(error), headers={"Retry-After": str(error.retry_after)}
    )


def require_identity(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    verifier: Annotated[WorkOSTokenVerifier | None, Depends(get_token_verifier)],
    accounts: Accounts,
) -> User:
    """Return the signed-in person, who may not have access to FORG yet.

    The account is read from the database on every request, so a suspension takes effect
    at once in every worker, however long the access token stays valid.
    """
    if verifier is None:
        raise HTTPException(
            503, "Sign-in is not configured. Set WORKOS_CLIENT_ID on the backend."
        )
    if credentials is None:
        raise _unauthorized("Sign in to use FORG.")
    try:
        workos_user_id = verifier.verify(credentials.credentials)
    except InvalidTokenError as error:
        subject = f"ip:{client_ip(request, accounts.settings)}"
        try:
            accounts.limits.hit(
                Limit("auth_failure", accounts.settings.limit_auth_failures_per_ip, 600),
                subject,
            )
        except LimitExceededError as exceeded:
            raise too_many(accounts, subject, exceeded) from error
        raise _unauthorized("FORG could not verify your sign-in. Sign in again.") from error
    except VerificationUnavailableError as error:
        raise HTTPException(
            503, "Sign-in cannot be verified because WorkOS is unavailable. Try again."
        ) from error
    try:
        _requests.hit(workos_user_id, accounts.settings.limit_requests_per_minute)
        return accounts.authenticate(workos_user_id)
    except AccountSuspendedError as error:
        raise refusal(403, "This account is suspended.", "suspended") from error
    except GitHubIdentityError as error:
        raise refusal(
            403, "FORG accepts only accounts that sign in with GitHub alone.", "github_required"
        ) from error
    except WorkOSUnavailableError as error:
        raise HTTPException(
            503, f"Your GitHub account could not be verified. {error}"
        ) from error
    except LimitExceededError as error:
        raise too_many(accounts, f"workos:{workos_user_id}", error) from error


CurrentUser = Annotated[User, Depends(require_identity)]


def require_member(request: Request, user: CurrentUser, accounts: Accounts) -> User:
    """Require access to FORG, and ownership of any task or repository in the path."""
    if user.access_granted_at is None:
        raise refusal(403, "You need an invitation to use FORG.", "invitation_required")
    for name, table, label in (
        ("task_id", "tasks", "Task"),
        ("repository_id", "repositories", "Repository"),
    ):
        item = request.path_params.get(name)
        # Someone else's is reported exactly like one that does not exist.
        if item is not None and not accounts.users.owns(user.id, table, item):
            raise HTTPException(404, f"{label} not found.")
    return user


Member = Annotated[User, Depends(require_member)]


def require_consent(user: Member, accounts: Accounts) -> User:
    """Before repository content is stored or sent to one of FORG's providers."""
    try:
        accounts.consents.require(user.id)
    except ConsentRequiredError as error:
        raise refusal(403, str(error), "consent_required") from error
    return user


def require_admin(user: CurrentUser, accounts: Accounts) -> User:
    if not accounts.is_admin(user):
        accounts.audit.suspicious("admin.refused", f"user:{user.id}")
        # The same answer as for a route that does not exist.
        raise HTTPException(404, "Not Found")
    return user


Administrator = Annotated[User, Depends(require_admin)]


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(401, detail, headers={"WWW-Authenticate": "Bearer"})


def limited(name: str, setting: str, window_seconds: int = HOUR) -> Callable[..., None]:
    """Make a dependency that counts one use of a route against the member's limit."""

    def count(user: Member, accounts: Accounts) -> None:
        subject = f"user:{user.id}"
        maximum = getattr(accounts.settings, setting)
        try:
            accounts.limits.hit(Limit(name, maximum, window_seconds), subject)
        except LimitExceededError as error:
            raise too_many(accounts, subject, error) from error

    return count


def shared_budget(name: str, hourly: str, daily: str, platform: str, new: str | None = None):
    """Like ``limited``, for work that everybody pays for from one provider account.

    It counts against the member's hour and day, and against the day of everybody together.
    A refused request counts against none of them.
    """

    def count(user: Member, accounts: Accounts) -> None:
        settings, subject = accounts.settings, f"user:{user.id}"
        limits = [
            (Limit(name, getattr(settings, hourly), HOUR), subject),
            (Limit(f"{name}_day", getattr(settings, daily), DAY), subject),
        ]
        recent = datetime.now(timezone.utc) - timedelta(days=1)
        if new is not None and user.created_at > recent and not accounts.is_admin(user):
            # Many accounts made for this cannot take what the others need.
            limits.append((Limit(f"{name}_new_accounts", getattr(settings, new), DAY), "platform"))
        limits.append((Limit(f"{name}_platform", getattr(settings, platform), DAY), "platform"))
        try:
            accounts.limits.hit_all(limits)
        except LimitExceededError as error:
            if error.name in (f"{name}_new_accounts", f"{name}_platform"):
                error = LimitExceededError(
                    error.name,
                    error.retry_after,
                    "FORG has reached its limit for this for today. Try again later.",
                )
            raise too_many(accounts, subject, error) from error

    return count
