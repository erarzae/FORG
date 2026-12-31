"""Decides who may use FORG, and lets administrators change that."""

from dataclasses import dataclass
import logging

from forg_api.auth.workos_api import (
    GitHubIdentityError,
    WorkOSManagement,
    WorkOSUnavailableError,
)
from forg_api.core.config import Settings
from forg_api.storage.audit_repository import AuditRepository
from forg_api.storage.consent_repository import ConsentRepository
from forg_api.storage.database import Database
from forg_api.storage.execution_repository import ExecutionRepository
from forg_api.storage.invitation_repository import (
    InvalidInvitationError,
    InvitationRepository,
)
from forg_api.storage.limit_repository import Limit, LimitRepository
from forg_api.storage.user_repository import (
    AccountNotFoundError,
    User,
    UserRepository,
)

logger = logging.getLogger(__name__)


class AccountSuspendedError(PermissionError):
    pass


class ProtectedAccountError(ValueError):
    """Administrators are set in the configuration, so they are not suspended here."""


@dataclass(frozen=True)
class Suspension:
    # None if WorkOS could not be reached. FORG refuses the account either way.
    sessions_revoked: int | None
    executions_cancelled: int


class AccountService:
    def __init__(
        self,
        settings: Settings,
        database: Database,
        workos: WorkOSManagement | None = None,
    ) -> None:
        self.settings = settings
        self.workos = workos or WorkOSManagement(settings.workos_api_key)
        self.users = UserRepository(database)
        self.invitations = InvitationRepository(database)
        self.audit = AuditRepository(database)
        self.consents = ConsentRepository(database)
        self.limits = LimitRepository(database)
        self.executions = ExecutionRepository(database)

    def is_admin(self, user: User) -> bool:
        """Only the backend's configuration makes someone an administrator."""
        return user.github_user_id in self.settings.administrators

    def authenticate(self, workos_user_id: str) -> User:
        """Return the account of a verified caller, which may not have access yet."""
        user = self.users.by_workos_id(workos_user_id)
        if user is None or user.github_user_id is None:
            subject = f"workos:{workos_user_id}"
            self.limits.hit(Limit("identity_check", 20, 600), subject)
            try:
                identity = self.workos.github_identity(workos_user_id)
            except GitHubIdentityError:
                self.audit.suspicious("identity.not_github", subject)
                raise
            user = self.users.link(workos_user_id, identity.user_id, identity.email)
        if user.status == "suspended":
            self.audit.suspicious("account.suspended_attempt", f"user:{user.id}")
            raise AccountSuspendedError
        if user.access_granted_at is None:
            if self.is_admin(user):
                user = self.users.grant_directly(user, "configured_administrator")
            elif self.settings.signup_mode == "public":
                user = self.users.grant_directly(user, "public_registration")
        self.users.seen(user)
        return user

    def redeem(self, user: User, code: str) -> None:
        if user.access_granted_at is not None:
            return
        try:
            self.invitations.redeem(user, code.strip())
        except InvalidInvitationError as error:
            self.audit.suspicious(
                "invitation.rejected", f"user:{user.id}", reason=error.reason
            )
            raise

    def suspend(self, actor: User, user_id: str, reason: str) -> Suspension:
        """Block an account at once, then stop its work and end its sessions.

        Repeating it for a suspended account tries the last two steps again.
        """
        user = self.users.get(user_id)
        if user is None:
            raise AccountNotFoundError(user_id)
        if self.is_admin(user):
            raise ProtectedAccountError
        self.users.set_status(user_id, "suspended", actor_id=actor.id, reason=reason)
        running = self.users.active_execution_ids(user_id)
        for execution_id in running:
            self.executions.request_cancellation(execution_id)
        try:
            revoked: int | None = self.workos.revoke_sessions(user.workos_user_id)
        except WorkOSUnavailableError as error:
            logger.warning("Sessions of a suspended account were not revoked: %s", error)
            revoked = None
        return Suspension(sessions_revoked=revoked, executions_cancelled=len(running))

    def reinstate(self, actor: User, user_id: str, reason: str) -> None:
        self.users.set_status(user_id, "active", actor_id=actor.id, reason=reason)
