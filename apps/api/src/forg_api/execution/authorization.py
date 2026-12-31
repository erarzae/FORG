"""Decides whose code may be changed by whom. The API and the worker both ask here.

Only the developer who owns the task and its repository may run it, whoever else may do
what in FORG: being an administrator gives no access to another developer's work.
"""

from dataclasses import dataclass
import sqlite3
from typing import Protocol

from forg_api.repositories.models import RepositoryRecord
from forg_api.storage.consent_repository import ConsentRepository

REFUSALS = {
    "not_permitted": "Only the developer who owns this task and its repository can do this.",
    "consent_required": "The owner has not agreed to how repository content is processed.",
    "repository_locked": "Coding executions on connected repositories are switched off.",
    "repository_not_connected": "FORG can change code only in a repository that you chose "
    "through the FORG GitHub App. Uploaded and public repositories can be planned.",
    "repository_access_lost": "GitHub no longer gives this account access to the repository.",
    "repository_access_unverified": "GitHub could not confirm access to the repository.",
    "repository_unavailable": "The repository snapshot is unavailable or has changed.",
}


class NotAuthorizedError(PermissionError):
    def __init__(self, code: str) -> None:
        super().__init__(REFUSALS[code])
        self.code = code


class RepositoryAccess(Protocol):
    """Asks GitHub whether an account can still read a repository through the App."""

    def require_access(self, user_id: str, record: RepositoryRecord) -> None: ...


@dataclass(frozen=True)
class Authorized:
    owner_id: str
    repository: RepositoryRecord
    # One of FORG's own test repositories, which no GitHub account has.
    synthetic: bool


def authorize(
    connection: sqlite3.Connection,
    task_id: str,
    user_id: str | None,
    *,
    synthetic_snapshots: frozenset[str] = frozenset(),
) -> Authorized:
    """Check everything that FORG itself knows, in the caller's transaction."""
    task = connection.execute(
        "SELECT t.owner_user_id, t.repository_id, t.repository_snapshot_digest, u.status, "
        "u.access_granted_at, u.github_user_id "
        "FROM tasks t LEFT JOIN users u ON u.id = t.owner_user_id WHERE t.id = ?",
        (task_id,),
    ).fetchone()
    if user_id is None or task is None or task["owner_user_id"] != user_id:
        raise NotAuthorizedError("not_permitted")
    row = connection.execute(
        "SELECT * FROM repositories WHERE id = ?", (task["repository_id"],)
    ).fetchone()
    if row is None:
        raise NotAuthorizedError("repository_unavailable")
    record = RepositoryRecord.model_validate(dict(row))
    if record.owner_user_id != user_id:
        raise NotAuthorizedError("not_permitted")
    if (
        record.snapshot_digest != task["repository_snapshot_digest"]
        or record.deletion_requested_at is not None
    ):
        raise NotAuthorizedError("repository_unavailable")
    if record.snapshot_digest in synthetic_snapshots:
        return Authorized(user_id, record, True)
    if (
        task["status"] != "active"
        or task["access_granted_at"] is None
        or not task["github_user_id"]
    ):
        raise NotAuthorizedError("not_permitted")
    if record.github_installation_id is None or record.github_repository_id is None:
        raise NotAuthorizedError("repository_not_connected")
    if not ConsentRepository.given(connection, user_id):
        raise NotAuthorizedError("consent_required")
    return Authorized(user_id, record, False)
