import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from pydantic import BaseModel

from forg_api.storage.database import Database, connection_scope


class AuditEvent(BaseModel):
    id: int
    at: datetime
    kind: Literal["admin", "security"]
    action: str
    # None for a local command, or for a caller who could not be identified.
    actor_user_id: str | None
    target_user_id: str | None
    detail: dict[str, Any]


class AuditRepository:
    """An append-only history. Callers must never put codes, tokens, or keys in it."""

    def __init__(self, database: Database) -> None:
        self.database = database

    @staticmethod
    def write(
        connection: sqlite3.Connection,
        kind: Literal["admin", "security"],
        action: str,
        *,
        actor: str | None = None,
        target: str | None = None,
        **detail: Any,
    ) -> None:
        """Add an event to the caller's transaction, so both are stored or neither."""
        connection.execute(
            """
            INSERT INTO audit_events (
                at, kind, action, actor_user_id, target_user_id, detail_json
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                datetime.now(timezone.utc).isoformat(),
                kind,
                action,
                actor,
                target,
                json.dumps(detail),
            ),
        )

    def suspicious(self, action: str, subject: str, **detail: Any) -> None:
        """Record suspicious activity, but an identical event only once an hour."""
        detail = {"subject": subject, **detail}
        since = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            known = connection.execute(
                "SELECT 1 FROM audit_events WHERE action = ? AND at > ? "
                "AND detail_json = ? LIMIT 1",
                (action, since, json.dumps(detail)),
            ).fetchone()
            if known is None:
                kind, _, identifier = subject.partition(":")
                self.write(
                    connection,
                    "security",
                    action,
                    actor=identifier if kind == "user" else None,
                    **detail,
                )

    def list(
        self, limit: int, offset: int, account_id: str | None = None
    ) -> tuple[list[AuditEvent], int]:
        where = "WHERE ? IS NULL OR actor_user_id = ? OR target_user_id = ?"
        values = (account_id,) * 3
        with connection_scope(self.database) as connection:
            total = connection.execute(
                f"SELECT COUNT(*) FROM audit_events {where}", values
            ).fetchone()[0]
            rows = connection.execute(
                f"SELECT * FROM audit_events {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                (*values, limit, offset),
            ).fetchall()
        return [
            AuditEvent(**dict(row), detail=json.loads(row["detail_json"])) for row in rows
        ], total
