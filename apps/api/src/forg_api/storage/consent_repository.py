"""Whether someone agreed that FORG sends repository content to its providers."""

from datetime import datetime, timezone
import sqlite3

from forg_api.storage.audit_repository import AuditRepository
from forg_api.storage.database import Database, connection_scope

# Raise it whenever CONSENT_TEXT changes its meaning; everybody is then asked again.
CONSENT_VERSION = 1
CONSENT_TEXT = (
    "To plan and make changes, FORG sends content of the repositories you choose, "
    "including private ones, to these providers: Google Gemini writes plans and code, "
    "Pinecone stores and searches indexed excerpts, and Fly.io Sprites runs approved "
    "checks on a copy that is deleted afterwards. FORG leaves out files that look like "
    "credentials, but cannot recognize every secret. FORG keeps a snapshot until you "
    "delete the repository in FORG. Add only repositories that you may share this way."
)


class ConsentRequiredError(PermissionError):
    def __init__(self) -> None:
        super().__init__(
            "Agree to how FORG processes repository content before you continue."
        )


class ConsentRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    @staticmethod
    def given(connection: sqlite3.Connection, user_id: str | None) -> bool:
        """Whether the current version is accepted, in the caller's transaction."""
        return (
            connection.execute(
                "SELECT 1 FROM processing_consents "
                "WHERE user_id = ? AND version = ? AND withdrawn_at IS NULL",
                (user_id, CONSENT_VERSION),
            ).fetchone()
            is not None
        )

    def accepted_at(self, user_id: str) -> datetime | None:
        with connection_scope(self.database) as connection:
            row = connection.execute(
                "SELECT accepted_at FROM processing_consents "
                "WHERE user_id = ? AND version = ? AND withdrawn_at IS NULL",
                (user_id, CONSENT_VERSION),
            ).fetchone()
        return datetime.fromisoformat(row["accepted_at"]) if row else None

    def require(self, user_id: str) -> None:
        if self.accepted_at(user_id) is None:
            raise ConsentRequiredError

    def accept(self, user_id: str) -> None:
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if self.given(connection, user_id):
                return
            connection.execute(
                """
                INSERT INTO processing_consents (user_id, version, accepted_at)
                VALUES (?, ?, ?)
                ON CONFLICT (user_id, version) DO UPDATE SET
                    accepted_at = excluded.accepted_at, withdrawn_at = NULL
                """,
                (user_id, CONSENT_VERSION, datetime.now(timezone.utc).isoformat()),
            )
            AuditRepository.write(
                connection, "security", "consent.accepted", actor=user_id, target=user_id,
                version=CONSENT_VERSION,
            )

    def withdraw(self, user_id: str) -> None:
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                "UPDATE processing_consents SET withdrawn_at = ? "
                "WHERE user_id = ? AND withdrawn_at IS NULL",
                (datetime.now(timezone.utc).isoformat(), user_id),
            )
            if changed.rowcount:
                AuditRepository.write(
                    connection, "security", "consent.withdrawn", actor=user_id,
                    target=user_id,
                )
