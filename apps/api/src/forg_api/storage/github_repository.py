"""Connections between FORG accounts and GitHub, and authorizations under way.

Tokens and verifiers arrive here already encrypted.
"""

import sqlite3
import time
from dataclasses import dataclass, field

from forg_api.storage.audit_repository import AuditRepository
from forg_api.storage.database import Database, connection_scope


@dataclass(frozen=True)
class GitHubConnection:
    user_id: str
    github_user_id: str
    github_login: str
    # "revoked" keeps the name for the interface, but holds no usable tokens.
    state: str
    access_token: bytes | None = field(repr=False)
    access_expires_at: float | None
    refresh_token: bytes | None = field(repr=False)
    refresh_expires_at: float | None
    refreshing_until: float | None


class GitHubConnectionRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def begin(
        self, state_hash: str, user_id: str, verifier: bytes, expires_at: float
    ) -> None:
        with connection_scope(self.database) as connection:
            connection.execute(
                "DELETE FROM github_authorizations WHERE expires_at <= ?", (time.time(),)
            )
            connection.execute(
                "INSERT INTO github_authorizations "
                "(state_hash, user_id, verifier, expires_at) VALUES (?, ?, ?, ?)",
                (state_hash, user_id, verifier, expires_at),
            )

    def finish(self, state_hash: str, user_id: str) -> bytes | None:
        """Use up an authorization that this user started, and return its verifier."""
        with connection_scope(self.database) as connection:
            row = connection.execute(
                "DELETE FROM github_authorizations "
                "WHERE state_hash = ? AND user_id = ? AND expires_at > ? "
                "RETURNING verifier",
                (state_hash, user_id, time.time()),
            ).fetchone()
        return row["verifier"] if row else None

    def get(self, user_id: str) -> GitHubConnection | None:
        with connection_scope(self.database) as connection:
            row = connection.execute(
                "SELECT user_id, github_user_id, github_login, state, access_token, "
                "access_expires_at, refresh_token, refresh_expires_at, refreshing_until "
                "FROM github_connections WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        return GitHubConnection(**dict(row)) if row else None

    def connect(
        self,
        user_id: str,
        github_user_id: str,
        github_login: str,
        access: bytes,
        access_expires_at: float | None,
        refresh: bytes | None,
        refresh_expires_at: float | None,
    ) -> None:
        now = time.time()
        with connection_scope(self.database) as connection:
            connection.execute(
                """
                INSERT INTO github_connections (
                    user_id, github_user_id, github_login, state, access_token,
                    access_expires_at, refresh_token, refresh_expires_at, connected_at,
                    updated_at
                ) VALUES (?, ?, ?, 'connected', ?, ?, ?, ?, ?, ?)
                ON CONFLICT (user_id) DO UPDATE SET
                    github_user_id = excluded.github_user_id,
                    github_login = excluded.github_login,
                    state = 'connected',
                    access_token = excluded.access_token,
                    access_expires_at = excluded.access_expires_at,
                    refresh_token = excluded.refresh_token,
                    refresh_expires_at = excluded.refresh_expires_at,
                    refreshing_until = NULL,
                    connected_at = excluded.connected_at,
                    updated_at = excluded.updated_at
                """,
                (
                    user_id, github_user_id, github_login, access, access_expires_at,
                    refresh, refresh_expires_at, now, now,
                ),  # fmt: skip
            )
            self._audit(connection, "github.connected", user_id, github_user_id)

    # A refresh token works once. The changes below name the tokens they are about, so
    # that they cannot undo a disconnection or replace a newer connection.

    def claim_refresh(self, held: GitHubConnection, seconds: float) -> bool:
        now = time.time()
        with connection_scope(self.database) as connection:
            return (
                connection.execute(
                    "UPDATE github_connections SET refreshing_until = ? "
                    "WHERE user_id = ? AND access_token IS ? "
                    "AND (refreshing_until IS NULL OR refreshing_until <= ?)",
                    (now + seconds, held.user_id, held.access_token, now),
                ).rowcount
                == 1
            )

    def release_refresh(self, held: GitHubConnection) -> None:
        with connection_scope(self.database) as connection:
            connection.execute(
                "UPDATE github_connections SET refreshing_until = NULL "
                "WHERE user_id = ? AND access_token IS ?",
                (held.user_id, held.access_token),
            )

    def replace_tokens(
        self,
        held: GitHubConnection,
        access: bytes,
        access_expires_at: float | None,
        refresh: bytes | None,
        refresh_expires_at: float | None,
    ) -> bool:
        with connection_scope(self.database) as connection:
            return (
                connection.execute(
                    "UPDATE github_connections SET access_token = ?, access_expires_at = ?, "
                    "refresh_token = ?, refresh_expires_at = ?, refreshing_until = NULL, "
                    "updated_at = ? WHERE user_id = ? AND access_token IS ?",
                    (
                        access, access_expires_at, refresh, refresh_expires_at,
                        time.time(), held.user_id, held.access_token,
                    ),  # fmt: skip
                ).rowcount
                == 1
            )

    def mark_revoked(self, held: GitHubConnection) -> None:
        with connection_scope(self.database) as connection:
            changed = connection.execute(
                "UPDATE github_connections SET state = 'revoked', access_token = NULL, "
                "refresh_token = NULL, refreshing_until = NULL, updated_at = ? "
                "WHERE user_id = ? AND state = 'connected' AND access_token IS ?",
                (time.time(), held.user_id, held.access_token),
            )
            if changed.rowcount:
                self._audit(
                    connection, "github.access_ended", held.user_id, held.github_user_id
                )

    def disconnect(self, user_id: str) -> GitHubConnection | None:
        """Delete the tokens, and return what was there."""
        held = self.get(user_id)
        with connection_scope(self.database) as connection:
            connection.execute(
                "DELETE FROM github_authorizations WHERE user_id = ?", (user_id,)
            )
            deleted = connection.execute(
                "DELETE FROM github_connections WHERE user_id = ?", (user_id,)
            )
            if held and deleted.rowcount:
                self._audit(
                    connection, "github.disconnected", user_id, held.github_user_id
                )
        return held

    @staticmethod
    def _audit(
        connection: sqlite3.Connection, action: str, user_id: str, github_user_id: str
    ) -> None:
        AuditRepository.write(
            connection, "security", action, actor=user_id, github_user_id=github_user_id
        )
