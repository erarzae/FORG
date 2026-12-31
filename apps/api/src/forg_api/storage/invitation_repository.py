import hashlib
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from pydantic import BaseModel

from forg_api.storage.audit_repository import AuditRepository
from forg_api.storage.database import Database, connection_scope
from forg_api.storage.user_repository import User, UserRepository


class Invitation(BaseModel):
    id: str
    github_user_id: str
    # As it was when invited. For display only: a username can change owner.
    github_login: str
    created_by: str
    created_at: datetime
    expires_at: datetime
    redeemed_at: datetime | None = None
    revoked_at: datetime | None = None


class InvalidInvitationError(ValueError):
    """``reason`` is for the audit history; callers are not told which one it was."""

    def __init__(self, reason: str) -> None:
        super().__init__("This invitation code is not valid for your GitHub account.")
        self.reason = reason


class InvitationNotPendingError(ValueError):
    pass


def _hash(code: str) -> str:
    # Codes are long and random, so a plain hash is enough.
    return hashlib.sha256(code.encode()).hexdigest()


class InvitationRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    @staticmethod
    def _invitation(row: sqlite3.Row) -> Invitation:
        return Invitation.model_validate(dict(row))

    def create(
        self, github_user_id: str, github_login: str, days: int, actor_id: str
    ) -> tuple[Invitation, str]:
        """Return the invitation and its code, which cannot be read again later."""
        code = "forg_" + secrets.token_urlsafe(24)
        now = datetime.now(timezone.utc)
        invitation = Invitation(
            id=uuid4().hex,
            github_user_id=github_user_id,
            github_login=github_login,
            created_by=actor_id,
            created_at=now,
            expires_at=now + timedelta(days=days),
        )
        with connection_scope(self.database) as connection:
            connection.execute(
                """
                INSERT INTO invitations (
                    id, code_hash, github_user_id, github_login, created_by,
                    created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    invitation.id,
                    _hash(code),
                    github_user_id,
                    github_login,
                    actor_id,
                    now.isoformat(),
                    invitation.expires_at.isoformat(),
                ),
            )
            AuditRepository.write(
                connection,
                "admin",
                "invitation.created",
                actor=actor_id,
                invitation_id=invitation.id,
                github_user_id=github_user_id,
                github_login=github_login,
            )
        return invitation, code

    def redeem(self, user: User, code: str) -> None:
        """Use a code once and give access, both in one transaction."""
        now = datetime.now(timezone.utc).isoformat()
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM invitations WHERE code_hash = ?", (_hash(code),)
            ).fetchone()
            if row is None:
                raise InvalidInvitationError("unknown")
            if row["github_user_id"] != user.github_user_id:
                raise InvalidInvitationError("another_account")
            if row["revoked_at"]:
                raise InvalidInvitationError("revoked")
            if row["redeemed_at"]:
                raise InvalidInvitationError("already_used")
            if row["expires_at"] <= now:
                raise InvalidInvitationError("expired")
            connection.execute(
                "UPDATE invitations SET redeemed_at = ?, redeemed_by = ? WHERE id = ?",
                (now, user.id, row["id"]),
            )
            UserRepository.grant(connection, user.id)
            AuditRepository.write(
                connection,
                "security",
                "invitation.redeemed",
                actor=user.id,
                target=user.id,
                invitation_id=row["id"],
            )

    def revoke(self, invitation_id: str, actor_id: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                "UPDATE invitations SET revoked_at = ?, revoked_by = ? "
                "WHERE id = ? AND redeemed_at IS NULL AND revoked_at IS NULL",
                (now, actor_id, invitation_id),
            ).rowcount
            if not changed:
                raise InvitationNotPendingError
            AuditRepository.write(
                connection,
                "admin",
                "invitation.revoked",
                actor=actor_id,
                invitation_id=invitation_id,
            )

    def list(self, limit: int, offset: int) -> tuple[list[Invitation], int]:
        with connection_scope(self.database) as connection:
            total = connection.execute("SELECT COUNT(*) FROM invitations").fetchone()[0]
            rows = connection.execute(
                "SELECT * FROM invitations ORDER BY created_at DESC, id LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return [self._invitation(row) for row in rows], total
