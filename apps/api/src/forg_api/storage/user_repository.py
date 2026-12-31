import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel

from forg_api.storage.audit_repository import AuditRepository
from forg_api.storage.database import Database, connection_scope

LAST_SEEN_INTERVAL = timedelta(minutes=5)


class User(BaseModel):
    id: str
    workos_user_id: str
    created_at: datetime
    # GitHub's permanent numeric ID, as verified by WorkOS. None until it was checked.
    github_user_id: str | None = None
    email: str | None = None
    # Set at registration. Stays None in invite-only mode until an invitation is used.
    access_granted_at: datetime | None = None
    status: Literal["active", "suspended"] = "active"
    status_changed_at: datetime | None = None
    status_changed_by: str | None = None
    status_reason: str | None = None
    last_seen_at: datetime | None = None


class Account(User):
    """A user with the activity that administrators see."""

    task_count: int
    repository_count: int
    execution_count: int
    last_task_at: datetime | None


class AccountNotFoundError(LookupError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class UserRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    @staticmethod
    def _user(row: sqlite3.Row | None) -> User | None:
        return User.model_validate(dict(row)) if row else None

    def _by(self, column: str, value: str) -> User | None:
        with connection_scope(self.database) as connection:
            return self._user(
                connection.execute(
                    f"SELECT * FROM users WHERE {column} = ?", (value,)
                ).fetchone()
            )

    def get(self, user_id: str) -> User | None:
        return self._by("id", user_id)

    def by_workos_id(self, workos_user_id: str) -> User | None:
        return self._by("workos_user_id", workos_user_id)

    def by_github_id(self, github_user_id: str) -> User | None:
        return self._by("github_user_id", github_user_id)

    def link(self, workos_user_id: str, github_user_id: str, email: str | None) -> User:
        """Return the account of a verified GitHub user, creating it if needed.

        The GitHub ID identifies the account. Someone who deletes their WorkOS user and
        signs up again gets the same account back, including a suspension.
        """
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT id, workos_user_id FROM users WHERE github_user_id = ?",
                (github_user_id,),
            ).fetchone()
            if existing is not None and existing["workos_user_id"] != workos_user_id:
                # Rows without a GitHub ID never had access, so they own nothing.
                connection.execute(
                    "DELETE FROM users WHERE workos_user_id = ? AND github_user_id IS NULL",
                    (workos_user_id,),
                )
                connection.execute(
                    "UPDATE users SET workos_user_id = ?, email = ? WHERE id = ?",
                    (workos_user_id, email, existing["id"]),
                )
                AuditRepository.write(
                    connection, "security", "account.relinked", actor=existing["id"],
                    target=existing["id"],
                )
            elif existing is None:
                connection.execute(
                    """
                    INSERT INTO users (id, workos_user_id, created_at, github_user_id, email)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT (workos_user_id) DO UPDATE SET
                        github_user_id = excluded.github_user_id, email = excluded.email
                    WHERE users.github_user_id IS NULL
                    """,
                    (uuid4().hex, workos_user_id, _now(), github_user_id, email),
                )
            row = connection.execute(
                "SELECT * FROM users WHERE workos_user_id = ?", (workos_user_id,)
            ).fetchone()
        return self._user(row)

    @staticmethod
    def grant(connection: sqlite3.Connection, user_id: str) -> bool:
        """Give access. Return False if the user already had it."""
        return (
            connection.execute(
                "UPDATE users SET access_granted_at = ? "
                "WHERE id = ? AND access_granted_at IS NULL",
                (_now(), user_id),
            ).rowcount
            == 1
        )

    def grant_directly(self, user: User, reason: str) -> User:
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if self.grant(connection, user.id):
                AuditRepository.write(
                    connection, "security", "account.access_granted", actor=user.id,
                    target=user.id, reason=reason,
                )
        return self.get(user.id) or user

    def seen(self, user: User) -> None:
        now = datetime.now(timezone.utc)
        if user.last_seen_at and now - user.last_seen_at < LAST_SEEN_INTERVAL:
            return
        with connection_scope(self.database) as connection:
            connection.execute(
                "UPDATE users SET last_seen_at = ? WHERE id = ?", (now.isoformat(), user.id)
            )

    def set_status(
        self,
        user_id: str,
        status: Literal["active", "suspended"],
        *,
        actor_id: str,
        reason: str,
    ) -> bool:
        """Change the status and record who did it. Return False if nothing changed."""
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT status FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            if row is None:
                raise AccountNotFoundError(user_id)
            if row["status"] == status:
                return False
            connection.execute(
                """
                UPDATE users SET status = ?, status_changed_at = ?, status_changed_by = ?,
                    status_reason = ? WHERE id = ?
                """,
                (status, _now(), actor_id, reason, user_id),
            )
            AuditRepository.write(
                connection,
                "admin",
                "account.suspended" if status == "suspended" else "account.reinstated",
                actor=actor_id,
                target=user_id,
                reason=reason,
            )
        return True

    def active_execution_ids(self, user_id: str) -> list[str]:
        with connection_scope(self.database) as connection:
            return [
                row["id"]
                for row in connection.execute(
                    """
                    SELECT e.id FROM task_execution_runs e JOIN tasks t ON t.id = e.task_id
                    WHERE t.owner_user_id = ? AND e.completed_at IS NULL
                    """,
                    (user_id,),
                )
            ]

    def owns(self, user_id: str, table: Literal["tasks", "repositories"], item: str) -> bool:
        with connection_scope(self.database) as connection:
            return (
                connection.execute(
                    f"SELECT 1 FROM {table} WHERE id = ? AND owner_user_id = ?",
                    (item, user_id),
                ).fetchone()
                is not None
            )

    def task_owner(self, task_id: str) -> User | None:
        with connection_scope(self.database) as connection:
            return self._user(
                connection.execute(
                    "SELECT u.* FROM users u JOIN tasks t ON t.owner_user_id = u.id "
                    "WHERE t.id = ?",
                    (task_id,),
                ).fetchone()
            )

    def accounts(self, limit: int, offset: int) -> tuple[list[Account], int]:
        with connection_scope(self.database) as connection:
            total = connection.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            rows = connection.execute(
                """
                SELECT u.*,
                    (SELECT COUNT(*) FROM tasks WHERE owner_user_id = u.id) AS task_count,
                    (SELECT MAX(created_at) FROM tasks WHERE owner_user_id = u.id)
                        AS last_task_at,
                    (SELECT COUNT(*) FROM repositories WHERE owner_user_id = u.id)
                        AS repository_count,
                    (SELECT COUNT(*) FROM task_execution_runs e
                        JOIN tasks t ON t.id = e.task_id WHERE t.owner_user_id = u.id)
                        AS execution_count
                FROM users u ORDER BY u.created_at DESC, u.id LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
        return [Account.model_validate(dict(row)) for row in rows], total
