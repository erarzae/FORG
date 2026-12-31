from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import hmac
import json
import sqlite3
from typing import TypeVar
from uuid import uuid4

from pydantic import ValidationError

from forg_api.agent.state import RETRYABLE_STATES
from forg_api.execution.specification import (
    AnySpecification,
    CodingSpecification,
    SpecificationApproval,
    SpecificationConflictError,
    SpecificationExpiredError,
    SpecificationIntegrityError,
    SpecificationNotApprovedError,
    SpecificationNotFoundError,
    SpecificationRevocation,
    SpecificationRevokedError,
    StoredSpecification,
    canonical_document,
    content_digest,
    parse_specification,
)
from forg_api.storage.audit_repository import AuditRepository
from forg_api.storage.database import Database, connection_scope

_Record = TypeVar("_Record", SpecificationApproval, SpecificationRevocation)
# A specification cannot be changed or approved once work has started.
# After an execution ended, its owner may review and approve another one.
_EDITABLE = {"planning", *RETRYABLE_STATES}
_EXECUTABLE = {"planning", "executing", "testing"}


class SpecificationRepository:
    """Stores specifications as immutable revisions, and their approvals.

    An approval belongs to one revision, and only the latest revision counts, so any
    change needs a new approval. Approvals and revocations are only ever added. Every
    read validates the content again and recomputes its digest; a digest from a caller
    is never trusted.

    ``approved_by`` is what the operator claimed. Nothing here authenticates anyone.
    """

    def __init__(
        self,
        database: Database,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.database = database
        self._clock = clock

    def submit(self, task_id: str, content: str | bytes) -> StoredSpecification:
        """Store a new unapproved revision; unchanged content keeps the current one.

        After a revocation, or a coding execution, even unchanged content becomes a new
        revision, because such a revision can never be approved again.
        """
        specification = parse_specification(content)
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            task = self._task(connection, task_id, _EDITABLE)
            latest = self._latest(connection, task_id)
            revision = 1
            if latest is not None:
                current = self._document(task, latest["revision"], specification)
                if (latest["document_json"], latest["digest"]) == (
                    current,
                    content_digest(current),
                ):
                    stored = self._stored(connection, task, latest)
                    ended = stored.approval is not None and (
                        stored.approval.revocation is not None
                        or self._used(connection, stored.digest)
                    )
                    if not ended:
                        return stored
                revision = latest["revision"] + 1
            document = self._document(task, revision, specification)
            specification_id = str(uuid4())
            connection.execute(
                """
                INSERT INTO execution_specifications (
                    id, task_id, revision, document_json, digest, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    specification_id,
                    task_id,
                    revision,
                    document,
                    content_digest(document),
                    self._clock().isoformat(),
                ),
            )
            return self._stored(connection, task, self._latest(connection, task_id))

    def get_latest(self, task_id: str) -> StoredSpecification:
        with connection_scope(self.database) as connection:
            return self._load(connection, self._task(connection, task_id))

    def find(self, task_id: str, digest: str) -> StoredSpecification | None:
        """Return the revision that an execution was approved for."""
        with connection_scope(self.database) as connection:
            row = connection.execute(
                "SELECT * FROM execution_specifications WHERE task_id = ? AND digest = ?",
                (task_id, digest),
            ).fetchone()
            if row is None:
                return None
            return self._stored(connection, self._task(connection, task_id), row)

    def approve(
        self,
        task_id: str,
        *,
        approved_by: str,
        reviewed_digest: str,
        approved_by_user_id: str | None = None,
    ) -> StoredSpecification:
        """Record an approval of the latest revision.

        ``reviewed_digest`` only shows which content was displayed for review. It is
        compared with the digest computed here, so a specification that changed after
        it was displayed is not approved. ``approved_by`` is recorded as claimed;
        ``approved_by_user_id`` must come from an authenticated request.
        """
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            task = self._task(connection, task_id, _EDITABLE)
            stored = self._load(connection, task)
            if not hmac.compare_digest(
                stored.digest.encode(), reviewed_digest.encode()
            ):
                raise SpecificationConflictError(
                    "The specification is not the one that was reviewed."
                )
            if stored.approval is not None:
                if stored.approval.revocation is not None:
                    raise SpecificationConflictError(
                        "This approval was revoked. Submit the specification again to "
                        "create a new revision."
                    )
                raise SpecificationConflictError(
                    "The specification is already approved."
                )
            approval = self._checked(
                SpecificationApproval,
                revision=stored.revision,
                digest=stored.digest,
                approved_by=approved_by,
                approved_by_user_id=approved_by_user_id,
                approved_at=self._clock(),
            )
            connection.execute(
                """
                INSERT INTO execution_specification_approvals (
                    specification_id, digest, approved_by, approved_at, approved_by_user_id
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    stored.id,
                    approval.digest,
                    approval.approved_by,
                    approval.approved_at.isoformat(),
                    approval.approved_by_user_id,
                ),
            )
            if approval.approved_by_user_id is not None:
                AuditRepository.write(
                    connection, "security", "specification.approved",
                    actor=approval.approved_by_user_id, target=approval.approved_by_user_id,
                    task=task_id, digest=approval.digest,
                )
            return self._load(connection, task)

    def revoke(
        self, task_id: str, *, revoked_by: str, reason: str, reviewed_digest: str
    ) -> SpecificationApproval:
        """Withdraw the approval of the latest revision for good.

        The approval record is kept and the revocation is added to it. This works in
        any task state, and even if the specification no longer passes validation,
        because withdrawing permission must not depend on those.
        """
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._task(connection, task_id)
            latest = self._latest(connection, task_id)
            approval = self._approval(connection, latest) if latest is not None else None
            if latest is None or approval is None:
                raise SpecificationConflictError(
                    "The latest execution specification has no approval to revoke."
                )
            if not hmac.compare_digest(
                approval.digest.encode(), reviewed_digest.encode()
            ):
                raise SpecificationConflictError(
                    "The approval is not the one that was reviewed."
                )
            if approval.revocation is not None:
                raise SpecificationConflictError("The approval is already revoked.")
            revocation = self._checked(
                SpecificationRevocation,
                digest=approval.digest,
                revoked_by=revoked_by,
                reason=reason,
                revoked_at=self._clock(),
            )
            connection.execute(
                """
                INSERT INTO execution_specification_revocations (
                    specification_id, digest, revoked_by, reason, revoked_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    latest["id"],
                    revocation.digest,
                    revocation.revoked_by,
                    revocation.reason,
                    revocation.revoked_at.isoformat(),
                ),
            )
            return approval.model_copy(update={"revocation": revocation})

    def list_approvals(self, task_id: str) -> list[SpecificationApproval]:
        """Every approval ever given for the task, oldest first.

        This is history, not permission; only ``require_approved`` gives that.
        """
        with connection_scope(self.database) as connection:
            self._task(connection, task_id)
            rows = connection.execute(
                "SELECT * FROM execution_specifications WHERE task_id = ? "
                "ORDER BY revision",
                (task_id,),
            ).fetchall()
            approvals = [self._approval(connection, row) for row in rows]
        return [approval for approval in approvals if approval is not None]

    def require_approved(
        self, task_id: str, *, max_age: timedelta | None = None
    ) -> StoredSpecification:
        """The check to make immediately before execution; it does not run anything.

        The returned digest is computed here. A future worker must compare its run's
        ``plan_digest`` with it, because that field is supplied by a caller. It must
        also repeat this check before each command, since an approval can be revoked
        while work is in progress. With ``max_age``, an older approval is refused.
        """
        with connection_scope(self.database) as connection:
            return self.check_approved(connection, task_id, max_age=max_age)

    def check_approved(
        self,
        connection: sqlite3.Connection,
        task_id: str,
        *,
        max_age: timedelta | None = None,
    ) -> StoredSpecification:
        """``require_approved`` as part of a transaction the caller has open."""
        stored = self._load(connection, self._task(connection, task_id, _EXECUTABLE))
        if stored.approval is None:
            raise SpecificationNotApprovedError(
                "The latest execution specification is not approved."
            )
        if stored.approval.revocation is not None:
            raise SpecificationRevokedError(
                "The approval of the latest execution specification was revoked."
            )
        if max_age is not None:
            age = self._clock() - stored.approval.approved_at
            # An approval dated in the future cannot be trusted either.
            if not timedelta(0) <= age <= max_age:
                raise SpecificationExpiredError(
                    "The approval of the latest execution specification has expired."
                )
        return stored

    # --- Internals ----------------------------------------------------------

    @staticmethod
    def _task(
        connection: sqlite3.Connection, task_id: str, statuses: set[str] | None = None
    ) -> sqlite3.Row:
        task = connection.execute(
            "SELECT t.id, t.status, t.plan_json, t.repository_snapshot_digest, "
            "t.description, t.owner_user_id, t.repository_id, r.original_source_ref, "
            "r.selected_branch, r.commit_sha FROM tasks t "
            "LEFT JOIN repositories r ON r.id = t.repository_id WHERE t.id = ?",
            (task_id,),
        ).fetchone()
        if task is None:
            raise SpecificationNotFoundError("The task was not found.")
        if statuses is not None and task["status"] not in statuses:
            raise SpecificationConflictError(
                f"This is not possible while the task is '{task['status']}'."
            )
        if statuses is not None and task["status"] in RETRYABLE_STATES:
            # Only what an execution ended can be tried again, not a task that never ran.
            ran = connection.execute(
                "SELECT 1 FROM task_execution_runs WHERE task_id = ? AND kind = 'coding'",
                (task_id,),
            ).fetchone()
            if ran is None:
                raise SpecificationConflictError(
                    f"This is not possible while the task is '{task['status']}'."
                )
        if statuses is not None and task["plan_json"] is None:
            raise SpecificationConflictError("The task has no plan yet.")
        return task

    @staticmethod
    def _checked(model: type[_Record], **values: object) -> _Record:
        try:
            return model.model_validate(values)
        except ValidationError as error:
            fields = ", ".join(sorted({str(item["loc"][0]) for item in error.errors()}))
            raise SpecificationConflictError(f"Invalid value for: {fields}.") from None

    @staticmethod
    def _document(
        task: sqlite3.Row, revision: int, specification: AnySpecification
    ) -> str:
        subject: dict[str, object] | None = None
        if isinstance(specification, CodingSpecification):
            subject = {
                "user_id": task["owner_user_id"],
                "task_description_digest": content_digest(task["description"]),
                "repository_id": task["repository_id"],
                "repository_source": task["original_source_ref"],
                "branch": task["selected_branch"],
                "commit": task["commit_sha"],
            }
        return canonical_document(
            specification,
            task_id=task["id"],
            revision=revision,
            plan_digest=content_digest(task["plan_json"] or ""),
            repository_snapshot_digest=task["repository_snapshot_digest"],
            subject=subject,
        )

    @staticmethod
    def _used(connection: sqlite3.Connection, digest: str) -> bool:
        return (
            connection.execute(
                "SELECT 1 FROM task_execution_runs WHERE plan_digest = ? AND kind = 'coding'",
                (digest,),
            ).fetchone()
            is not None
        )

    @staticmethod
    def _latest(connection: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
        return connection.execute(
            "SELECT * FROM execution_specifications WHERE task_id = ? "
            "ORDER BY revision DESC LIMIT 1",
            (task_id,),
        ).fetchone()

    def _load(
        self, connection: sqlite3.Connection, task: sqlite3.Row
    ) -> StoredSpecification:
        row = self._latest(connection, task["id"])
        if row is None:
            raise SpecificationNotFoundError("The task has no execution specification.")
        return self._stored(connection, task, row)

    def _stored(
        self, connection: sqlite3.Connection, task: sqlite3.Row, row: sqlite3.Row
    ) -> StoredSpecification:
        if content_digest(row["document_json"]) != row["digest"]:
            raise SpecificationIntegrityError(
                "The stored specification does not match its digest."
            )
        try:
            content = json.dumps(json.loads(row["document_json"])["specification"])
        except (ValueError, TypeError, KeyError):
            raise SpecificationIntegrityError(
                "The stored specification cannot be read."
            ) from None
        # The rules may have become stricter since this was stored.
        specification = parse_specification(content)
        if self._document(task, row["revision"], specification) != row["document_json"]:
            raise SpecificationIntegrityError(
                "The specification no longer matches its task, revision, plan, or "
                "repository."
            )
        return StoredSpecification(
            id=row["id"],
            task_id=row["task_id"],
            revision=row["revision"],
            digest=row["digest"],
            specification=specification,
            created_at=row["created_at"],
            approval=self._approval(connection, row),
        )

    @staticmethod
    def _approval(
        connection: sqlite3.Connection, specification: sqlite3.Row
    ) -> SpecificationApproval | None:
        """Read the approval and its revocation; anything inconsistent is an error."""
        approval = connection.execute(
            "SELECT digest, approved_by, approved_at, approved_by_user_id "
            "FROM execution_specification_approvals WHERE specification_id = ?",
            (specification["id"],),
        ).fetchone()
        revocation = connection.execute(
            "SELECT digest, revoked_by, reason, revoked_at "
            "FROM execution_specification_revocations WHERE specification_id = ?",
            (specification["id"],),
        ).fetchone()
        if approval is None:
            if revocation is not None:
                raise SpecificationIntegrityError(
                    "The approval record is missing, but its revocation is not."
                )
            return None
        if any(
            record is not None and record["digest"] != specification["digest"]
            for record in (approval, revocation)
        ):
            raise SpecificationIntegrityError(
                "The approval belongs to different content."
            )
        try:
            return SpecificationApproval.model_validate(
                {
                    **dict(approval),
                    "revision": specification["revision"],
                    "revocation": dict(revocation) if revocation is not None else None,
                }
            )
        except ValidationError:
            raise SpecificationIntegrityError(
                "The approval record cannot be read."
            ) from None
