import json
import re
import sqlite3
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from forg_api.agent.state import TaskStatus
from forg_api.execution.models import (
    CONNECTIVITY_CHECK_DIGEST,
    ExecutionCreate,
    ExecutionEventType,
    ExecutionKind,
    ExecutionResult,
    ExecutionState,
    TaskExecutionEvent,
    TaskExecutionRun,
)
from forg_api.execution.state import (
    TERMINAL_EXECUTION_STATES,
    InvalidExecutionTransitionError,
    require_execution_transition,
    task_status_of,
)
from forg_api.storage.audit_repository import AuditRepository
from forg_api.storage.database import Database, connection_scope


class ActiveExecutionExistsError(ValueError):
    pass


class ApprovalUsedError(ValueError):
    """Raised when an approval already led to a coding execution."""


class ExecutionNotFoundError(LookupError):
    pass


class NotTaskOwnerError(PermissionError):
    def __init__(self) -> None:
        super().__init__("Only the owner of a task can run its code.")


class ExecutionLeaseLostError(ValueError):
    pass


class ExecutionCancelledError(ValueError):
    """Raised to a worker when its execution or task has been cancelled."""


class UnsafeExecutionEventError(ValueError):
    pass


EVENT_METADATA_FIELDS: dict[ExecutionEventType, set[str]] = {
    ExecutionEventType.ACCEPTED: set(),
    ExecutionEventType.SANDBOX_PROVISIONING: {"provider", "outcome"},
    ExecutionEventType.REPOSITORY_PREPARATION: {"commit_sha", "outcome"},
    ExecutionEventType.AGENT_ACTIVITY: {"step", "activity"},
    ExecutionEventType.FILE_CHANGE: {"path", "change_kind", "diff_digest"},
    ExecutionEventType.COMMAND_EXECUTION: {"command_label", "exit_code", "duration_ms"},
    ExecutionEventType.TEST_RESULT: {"test_label", "outcome", "duration_ms"},
    ExecutionEventType.ERROR: {"code"},
    ExecutionEventType.CANCELLATION: {"outcome"},
    ExecutionEventType.COMPLETION: {"outcome"},
    ExecutionEventType.CLEANUP: {"outcome"},
}
# Output is accepted only for FORG's own fixed connectivity check. That of any other
# command is untrusted and is never stored.
CHECK_OUTPUT_FIELDS = {"stdout", "stderr", "output_truncated", "timed_out"}
_SECRET_LIKE = re.compile(
    r"(?i)(bearer\s+\S+|(?:api[_-]?key|token|secret|password)\s*[:=]\s*\S+|"
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]{12,})\b)"
)
_MAX_EVENT_BYTES = 2048


def looks_secret(text: str) -> bool:
    return _SECRET_LIKE.search(text) is not None


def _validate_event(
    event_type: ExecutionEventType,
    safe_message: str,
    metadata: dict[str, str | int | float | bool | None],
    *,
    check_output: bool = False,
) -> None:
    allowed = EVENT_METADATA_FIELDS[event_type]
    if check_output and event_type is ExecutionEventType.COMMAND_EXECUTION:
        allowed = allowed | CHECK_OUTPUT_FIELDS
    if len(safe_message) > 500 or _SECRET_LIKE.search(safe_message):
        raise UnsafeExecutionEventError("Execution event message is not safe.")
    if set(metadata) - allowed:
        raise UnsafeExecutionEventError("Execution event contains unsupported metadata.")
    if any(
        isinstance(value, str) and (len(value) > 200 or _SECRET_LIKE.search(value))
        for value in metadata.values()
    ):
        raise UnsafeExecutionEventError("Execution event metadata is not safe.")
    if len(json.dumps(metadata, separators=(",", ":")).encode("utf-8")) > _MAX_EVENT_BYTES:
        raise UnsafeExecutionEventError("Execution event metadata is too large.")


class ExecutionRepository:
    """Durable execution state and event log; no provider or process execution."""

    def __init__(self, database: Database, max_recovery_attempts: int = 3) -> None:
        if max_recovery_attempts < 0:
            raise ValueError("max_recovery_attempts cannot be negative.")
        self.database = database
        self.max_recovery_attempts = max_recovery_attempts

    @staticmethod
    def _run(row: sqlite3.Row) -> TaskExecutionRun:
        return TaskExecutionRun.model_validate(dict(row))

    def create(
        self,
        request: ExecutionCreate,
        admit: Callable[[sqlite3.Connection, str], None] | None = None,
    ) -> TaskExecutionRun:
        """Record a new run. ``admit`` can refuse it by raising, before it is committed."""
        now = datetime.now(timezone.utc).isoformat()
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            task = connection.execute(
                """
                SELECT t.repository_id, t.repository_snapshot_digest,
                    r.commit_sha, r.source_type, t.owner_user_id
                FROM tasks t LEFT JOIN repositories r ON r.id = t.repository_id
                WHERE t.id = ?
                """,
                (request.task_id,),
            ).fetchone()
            if task is None:
                raise ExecutionNotFoundError(request.task_id)
            if request.kind is ExecutionKind.CODING and (
                request.requested_by_user_id is None
                or request.requested_by_user_id != task["owner_user_id"]
            ):
                raise NotTaskOwnerError
            if (
                request.repository_id is not None
                and (
                    task["repository_id"] != request.repository_id
                    or task["repository_snapshot_digest"]
                    != request.repository_snapshot_digest
                )
            ):
                raise ValueError(
                    "Execution repository must match the task's immutable snapshot association."
                )
            repository_id = task["repository_id"]
            snapshot_digest = task["repository_snapshot_digest"]
            if request.repository_snapshot_digest is not None and (
                request.repository_snapshot_digest != snapshot_digest
            ):
                raise ValueError("Execution snapshot digest does not match the task association.")
            if repository_id:
                repository_ref = (
                    task["commit_sha"]
                    if task["source_type"] == "github"
                    else f"snapshot:{snapshot_digest}"
                )
                if (
                    request.repository_ref is not None
                    and request.repository_ref != repository_ref
                ):
                    raise ValueError(
                        "Execution repository reference does not match the task snapshot."
                    )
            else:
                repository_ref = request.repository_ref
            if request.idempotency_key:
                existing = connection.execute(
                    "SELECT * FROM task_execution_runs "
                    "WHERE task_id = ? AND idempotency_key = ?",
                    (request.task_id, request.idempotency_key),
                ).fetchone()
                if existing:
                    if (
                        existing["plan_digest"] != request.plan_digest
                        or existing["repository_ref"] != repository_ref
                        or existing["repository_id"] != repository_id
                        or existing["repository_snapshot_digest"] != snapshot_digest
                    ):
                        raise ValueError(
                            "Idempotency key was already used with different execution inputs."
                        )
                    return self._run(existing)
            execution_id = str(uuid4())
            try:
                connection.execute(
                    """
                    INSERT INTO task_execution_runs (
                        id, task_id, state, plan_digest, repository_ref,
                        idempotency_key, updated_at, repository_id,
                        repository_snapshot_digest, kind, requested_by_user_id
                    ) VALUES (?, ?, 'accepted', ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        execution_id,
                        request.task_id,
                        request.plan_digest,
                        repository_ref,
                        request.idempotency_key,
                        now,
                        repository_id,
                        snapshot_digest,
                        request.kind,
                        request.requested_by_user_id,
                    ),
                )
            except sqlite3.IntegrityError as error:
                if "plan_digest" in str(error):
                    raise ApprovalUsedError(
                        "This approval was already used. Review and approve again."
                    ) from error
                raise ActiveExecutionExistsError(
                    "Task already has an active execution."
                ) from error
            if admit is not None:
                admit(connection, execution_id)
            if request.kind is ExecutionKind.CODING:
                AuditRepository.write(
                    connection, "security", "coding.requested",
                    actor=request.requested_by_user_id, target=task["owner_user_id"],
                    task=request.task_id, execution=execution_id,
                    digest=request.plan_digest,
                )
            self._insert_event(
                connection,
                execution_id,
                1,
                ExecutionEventType.ACCEPTED,
                "Execution accepted.",
                None,
                {},
                now,
            )
            self._update_task(connection, execution_id, now)
            row = connection.execute(
                "SELECT * FROM task_execution_runs WHERE id = ?", (execution_id,)
            ).fetchone()
        return self._run(row)

    @staticmethod
    def _update_task(connection: sqlite3.Connection, execution_id: str, now: str) -> None:
        """Let the task follow its coding execution, in the transaction that changed it.

        Whoever may not change the execution any more, such as a worker that lost its
        lease, therefore cannot change the task either. A connectivity check decides
        nothing about its task, and a cancelled task stays cancelled.
        """
        run = connection.execute(
            "SELECT * FROM task_execution_runs WHERE id = ?", (execution_id,)
        ).fetchone()
        if run["kind"] != ExecutionKind.CODING:
            return
        status = task_status_of(
            ExecutionState(run["state"]),
            verified=run["verification_state"] == "passed",
            cancellation_requested=run["cancellation_requested_at"] is not None,
        )
        if status is None:
            return
        connection.execute(
            "UPDATE tasks SET status = ?, error = ?, updated_at = ? "
            "WHERE id = ? AND status NOT IN ('cancelled', ?)",
            (
                status,
                run["safe_error_message"] if status is TaskStatus.FAILED else None,
                now,
                run["task_id"],
                status,
            ),
        )

    def get(self, execution_id: str) -> TaskExecutionRun | None:
        with connection_scope(self.database) as connection:
            row = connection.execute(
                "SELECT * FROM task_execution_runs WHERE id = ?", (execution_id,)
            ).fetchone()
        return self._run(row) if row else None

    def latest_for_task(
        self, task_id: str, kind: ExecutionKind | None = None
    ) -> TaskExecutionRun | None:
        """The newest run. Only the newest can be active, so ``updated_at`` decides."""
        with connection_scope(self.database) as connection:
            row = connection.execute(
                "SELECT * FROM task_execution_runs WHERE task_id = ? "
                "AND (? IS NULL OR kind = ?) "
                "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
                (task_id, kind, kind),
            ).fetchone()
        return self._run(row) if row else None

    def list_events(
        self, execution_id: str, after_sequence: int = 0, limit: int = 100
    ) -> list[TaskExecutionEvent]:
        with connection_scope(self.database) as connection:
            rows = connection.execute(
                """
                SELECT * FROM task_execution_events
                WHERE execution_id = ? AND sequence > ?
                ORDER BY sequence LIMIT ?
                """,
                (execution_id, after_sequence, limit),
            ).fetchall()
        return [
            TaskExecutionEvent(
                execution_id=row["execution_id"],
                sequence=row["sequence"],
                event_type=row["event_type"],
                stage=row["stage"],
                safe_message=row["safe_message"],
                metadata=json.loads(row["metadata_json"]),
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def append_event(
        self,
        execution_id: str,
        event_type: ExecutionEventType,
        safe_message: str,
        *,
        stage: str | None = None,
        metadata: dict[str, str | int | float | bool | None] | None = None,
        lease_token: str,
    ) -> TaskExecutionEvent:
        now = datetime.now(timezone.utc).isoformat()
        safe_metadata = metadata or {}
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            run = connection.execute(
                "SELECT plan_digest FROM task_execution_runs WHERE id = ?",
                (execution_id,),
            ).fetchone()
            _validate_event(
                event_type,
                safe_message,
                safe_metadata,
                check_output=run is not None
                and run["plan_digest"] == CONNECTIVITY_CHECK_DIGEST,
            )
            if not self._owns(connection, execution_id, lease_token, now):
                raise ExecutionLeaseLostError("Execution is missing or lease was lost.")
            sequence = connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 FROM task_execution_events "
                "WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()[0]
            self._insert_event(
                connection,
                execution_id,
                sequence,
                event_type,
                safe_message,
                stage,
                safe_metadata,
                now,
            )
        return TaskExecutionEvent(
            execution_id=execution_id,
            sequence=sequence,
            event_type=event_type,
            stage=stage,
            safe_message=safe_message,
            metadata=safe_metadata,
            created_at=now,
        )

    def transition(
        self,
        execution_id: str,
        target: ExecutionState,
        *,
        lease_token: str,
        event_type: ExecutionEventType,
        safe_message: str,
        current_stage: str | None = None,
        metadata: dict[str, str | int | float | bool | None] | None = None,
        safe_error_code: str | None = None,
        safe_error_message: str | None = None,
        verification_state: str | None = None,
        cleanup_state: str | None = None,
        result: ExecutionResult | None = None,
    ) -> TaskExecutionRun:
        """Move a run that this worker owns, and store its result in the same step."""
        now = datetime.now(timezone.utc).isoformat()
        safe_metadata = metadata or {}
        _validate_event(event_type, safe_message, safe_metadata)
        if safe_error_message is not None:
            _validate_event(
                ExecutionEventType.ERROR,
                safe_error_message,
                {"code": safe_error_code} if safe_error_code else {},
            )
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM task_execution_runs WHERE id = ?", (execution_id,)
            ).fetchone()
            if row is None:
                raise ExecutionNotFoundError(execution_id)
            require_execution_transition(ExecutionState(row["state"]), target)
            if not self._owns(connection, execution_id, lease_token, now):
                raise ExecutionLeaseLostError("Execution lease was lost.")
            assignments = [
                "state = ?",
                "current_stage = ?",
                "updated_at = ?",
                "safe_error_code = ?",
                "safe_error_message = ?",
            ]
            values: list[object] = [
                target.value,
                current_stage,
                now,
                safe_error_code,
                safe_error_message[:500] if safe_error_message else None,
            ]
            if target is ExecutionState.PROVISIONING and row["started_at"] is None:
                assignments.append("started_at = ?")
                values.append(now)
            if target in TERMINAL_EXECUTION_STATES:
                assignments.append("completed_at = ?")
                values.append(now)
                assignments.append("lease_token = NULL")
                assignments.append("lease_expires_at = NULL")
            if verification_state is not None:
                assignments.append("verification_state = ?")
                values.append(verification_state)
            if cleanup_state is not None:
                assignments.append("cleanup_state = ?")
                values.append(cleanup_state)
            if result is not None:
                connection.execute(
                    "INSERT INTO execution_results (execution_id, document_json, created_at) "
                    "VALUES (?, ?, ?)",
                    (execution_id, result.model_dump_json(), now),
                )
            values.append(execution_id)
            connection.execute(
                f"UPDATE task_execution_runs SET {', '.join(assignments)} WHERE id = ?",
                values,
            )
            sequence = connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 "
                "FROM task_execution_events WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()[0]
            self._insert_event(
                connection,
                execution_id,
                sequence,
                event_type,
                safe_message,
                current_stage,
                safe_metadata,
                now,
            )
            self._update_task(connection, execution_id, now)
            updated = connection.execute(
                "SELECT * FROM task_execution_runs WHERE id = ?", (execution_id,)
            ).fetchone()
        return self._run(updated)

    def check_active(
        self, connection: sqlite3.Connection, execution_id: str, lease_token: str
    ) -> TaskExecutionRun:
        """Return the run only if this worker owns it and nobody cancelled it.

        Takes a connection so that the check can be part of a larger transaction.
        """
        row = connection.execute(
            "SELECT e.*, t.status AS task_status, u.status AS owner_status "
            "FROM task_execution_runs e JOIN tasks t ON t.id = e.task_id "
            "LEFT JOIN users u ON u.id = t.owner_user_id WHERE e.id = ?",
            (execution_id,),
        ).fetchone()
        if row is None:
            raise ExecutionNotFoundError(execution_id)
        now = datetime.now(timezone.utc).isoformat()
        if not self._owns(connection, execution_id, lease_token, now):
            raise ExecutionLeaseLostError("Execution lease was lost.")
        values = dict(row)
        owner_suspended = values.pop("owner_status") == "suspended"
        if (
            values.pop("task_status") == "cancelled"
            or owner_suspended
            or row["state"] == ExecutionState.CANCELLING.value
        ):
            raise ExecutionCancelledError("Execution was cancelled.")
        return TaskExecutionRun.model_validate(values)

    def require_active(self, execution_id: str, lease_token: str) -> TaskExecutionRun:
        with connection_scope(self.database) as connection:
            return self.check_active(connection, execution_id, lease_token)

    def record_progress(
        self, execution_id: str, lease_token: str, *, current_step: int, total_steps: int
    ) -> None:
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            now = datetime.now(timezone.utc).isoformat()
            if not self._owns(connection, execution_id, lease_token, now):
                raise ExecutionLeaseLostError("Execution lease was lost.")
            connection.execute(
                "UPDATE task_execution_runs SET current_step = ?, total_steps = ?, "
                "updated_at = ? WHERE id = ?",
                (current_step, total_steps, now, execution_id),
            )

    def attach_sandbox(
        self, execution_id: str, lease_token: str, *, provider: str, sandbox_ref: str
    ) -> None:
        """Record the run's only sandbox; it can never be replaced by another."""
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            now = datetime.now(timezone.utc).isoformat()
            if not self._owns(connection, execution_id, lease_token, now):
                raise ExecutionLeaseLostError("Execution lease was lost.")
            cursor = connection.execute(
                """
                UPDATE task_execution_runs
                SET sandbox_provider = ?, sandbox_ref = ?, updated_at = ?
                WHERE id = ? AND (
                    sandbox_ref IS NULL
                    OR (sandbox_provider = ? AND sandbox_ref = ?)
                )
                """,
                (provider, sandbox_ref, now, execution_id, provider, sandbox_ref),
            )
            if cursor.rowcount != 1:
                raise ValueError("The execution already has a different sandbox.")

    @staticmethod
    def _owns(
        connection: sqlite3.Connection, execution_id: str, token: str, now: str
    ) -> bool:
        return connection.execute(
            """
            SELECT 1 FROM task_execution_runs
            WHERE id = ? AND lease_token = ? AND lease_expires_at > ?
            """,
            (execution_id, token, now),
        ).fetchone() is not None

    @staticmethod
    def _insert_event(
        connection: sqlite3.Connection,
        execution_id: str,
        sequence: int,
        event_type: ExecutionEventType,
        safe_message: str,
        stage: str | None,
        metadata: dict[str, str | int | float | bool | None],
        created_at: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO task_execution_events (
                execution_id, sequence, event_type, stage, safe_message,
                metadata_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                execution_id,
                sequence,
                event_type.value,
                stage,
                safe_message,
                json.dumps(metadata, separators=(",", ":")),
                created_at,
            ),
        )

    def claim(
        self,
        lease_seconds: int = 60,
        *,
        kind: ExecutionKind = ExecutionKind.TASK_COMMANDS,
        max_running: int | None = None,
    ) -> TaskExecutionRun | None:
        """Lease the next run of one kind.

        Coding runs take turns between developers: first whoever has the fewest running,
        then whoever started the fewest in the last day, then the oldest request. With
        ``max_running``, a new one waits while that many runs are leased in any process.
        """
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        expires = (now_dt + timedelta(seconds=lease_seconds)).isoformat()
        token = str(uuid4())
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            full = max_running is not None and max_running <= connection.execute(
                "SELECT COUNT(*) FROM task_execution_runs WHERE lease_expires_at > ?",
                (now,),
            ).fetchone()[0]
            order = "updated_at, id"
            if kind is ExecutionKind.CODING:
                # The counted requests stay when a task is deleted, so that doing so
                # does not move anybody forward.
                order = """
                    state != 'cancelling', state = 'accepted',
                    (
                        SELECT COUNT(*) FROM task_execution_runs other
                        JOIN tasks t ON t.id = other.task_id
                        WHERE t.owner_user_id = task_execution_runs.requested_by_user_id
                            AND other.lease_expires_at > :now
                    ),
                    (
                        SELECT COUNT(*) FROM rate_limit_hits
                        WHERE bucket = 'coding_execution' AND at > :day
                            AND subject = 'user:' || requested_by_user_id
                    ),
                    rowid
                """
            while True:
                row = connection.execute(
                    f"""
                    SELECT * FROM task_execution_runs
                    WHERE state IN (
                        'accepted', 'provisioning', 'preparing', 'running',
                        'verifying', 'cancelling'
                    )
                    AND (lease_token IS NULL OR lease_expires_at <= :now)
                    AND kind = :kind
                    -- Ending an interrupted or cancelled run needs no free place.
                    AND (state != 'accepted' OR NOT :full)
                    ORDER BY {order} LIMIT 1
                    """,
                    {
                        "now": now,
                        "kind": kind,
                        "full": full,
                        "day": (now_dt - timedelta(days=1)).timestamp(),
                    },
                ).fetchone()
                if row is None:
                    return None
                if row["attempt_count"] > self.max_recovery_attempts:
                    # attempt_count includes the original claim. Once that claim
                    # plus the configured recoveries have occurred, fail safely.
                    cancelled = row["state"] == ExecutionState.CANCELLING
                    message = (
                        "Execution cancelled."
                        if cancelled
                        else "Execution stopped after repeated worker interruptions."
                    )
                    sequence = connection.execute(
                        "SELECT COALESCE(MAX(sequence), 0) + 1 "
                        "FROM task_execution_events WHERE execution_id = ?",
                        (row["id"],),
                    ).fetchone()[0]
                    connection.execute(
                        """
                        UPDATE task_execution_runs
                        SET state = ?, completed_at = ?, updated_at = ?,
                            lease_token = NULL, lease_expires_at = NULL,
                            safe_error_code = ?,
                            safe_error_message = ?,
                            verification_state = 'not_run',
                            cleanup_state = 'unknown'
                        WHERE id = ?
                        """,
                        (
                            "cancelled" if cancelled else "failed",
                            now,
                            now,
                            None if cancelled else "worker_interrupted",
                            None if cancelled else message,
                            row["id"],
                        ),
                    )
                    self._insert_event(
                        connection,
                        row["id"],
                        sequence,
                        ExecutionEventType.CANCELLATION
                        if cancelled
                        else ExecutionEventType.ERROR,
                        message,
                        "recovery",
                        {"outcome": "cancelled"}
                        if cancelled
                        else {"code": "worker_interrupted"},
                        now,
                    )
                    self._update_task(connection, row["id"], now)
                    continue
                break
            connection.execute(
                """
                UPDATE task_execution_runs
                SET lease_token = ?, lease_expires_at = ?, attempt_count = attempt_count + 1,
                    updated_at = ?
                WHERE id = ? AND (lease_token IS NULL OR lease_expires_at <= ?)
                """,
                (token, expires, now, row["id"], now),
            )
            claimed = connection.execute(
                "SELECT * FROM task_execution_runs WHERE id = ?", (row["id"],)
            ).fetchone()
        return self._run(claimed)

    def keep_waiting(self, kind: ExecutionKind, every: timedelta) -> int:
        """Note that a live process is going to start the runs that wait for a place.

        Without it, waiting runs are taken for lost and ended. Returns how many wait.
        """
        now = datetime.now(timezone.utc)
        with connection_scope(self.database) as connection:
            waiting = connection.execute(
                "SELECT COUNT(*) FROM task_execution_runs "
                "WHERE kind = ? AND state = 'accepted' AND lease_token IS NULL",
                (kind,),
            ).fetchone()[0]
            if waiting:
                connection.execute(
                    "UPDATE task_execution_runs SET updated_at = ? WHERE kind = ? "
                    "AND state = 'accepted' AND lease_token IS NULL AND updated_at <= ?",
                    (now.isoformat(), kind, (now - every).isoformat()),
                )
        return waiting

    def renew_lease(
        self, execution_id: str, lease_token: str, lease_seconds: int = 60
    ) -> bool:
        now_dt = datetime.now(timezone.utc)
        with connection_scope(self.database) as connection:
            cursor = connection.execute(
                """
                UPDATE task_execution_runs SET lease_expires_at = ?, updated_at = ?
                WHERE id = ? AND lease_token = ? AND lease_expires_at > ?
                """,
                (
                    (now_dt + timedelta(seconds=lease_seconds)).isoformat(),
                    now_dt.isoformat(),
                    execution_id,
                    lease_token,
                    now_dt.isoformat(),
                ),
            )
        return cursor.rowcount == 1

    def get_result(self, execution_id: str) -> ExecutionResult | None:
        with connection_scope(self.database) as connection:
            row = connection.execute(
                "SELECT document_json FROM execution_results WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
        return ExecutionResult.model_validate_json(row["document_json"]) if row else None

    def end_interrupted(self, *, lease_grace: timedelta, unclaimed_after: timedelta) -> int:
        """End every run that lost its worker, so that its sandbox can be deleted.

        Runs are never resumed by themselves: that could start paid work long after
        anyone asked for it.
        """
        now = datetime.now(timezone.utc)
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT id, state FROM task_execution_runs
                WHERE state IN (
                    'accepted', 'provisioning', 'preparing', 'running', 'verifying',
                    'cancelling'
                ) AND CASE WHEN lease_token IS NULL
                    THEN updated_at <= ? ELSE lease_expires_at <= ? END
                """,
                (
                    (now - unclaimed_after).isoformat(),
                    (now - lease_grace).isoformat(),
                ),
            ).fetchall()
            for row in rows:
                cancelled = row["state"] == ExecutionState.CANCELLING
                message = (
                    "Execution cancelled."
                    if cancelled
                    else "The execution was interrupted, for example by a restart."
                )
                connection.execute(
                    """
                    UPDATE task_execution_runs
                    SET state = ?, completed_at = ?, updated_at = ?, lease_token = NULL,
                        lease_expires_at = NULL, safe_error_code = ?,
                        safe_error_message = ?, verification_state = 'not_run',
                        cleanup_state = CASE WHEN EXISTS (
                            SELECT 1 FROM sandbox_ledger WHERE execution_id = ?
                        ) THEN 'pending' ELSE 'not_required' END
                    WHERE id = ?
                    """,
                    (
                        "cancelled" if cancelled else "failed",
                        now.isoformat(),
                        now.isoformat(),
                        None if cancelled else "worker_interrupted",
                        None if cancelled else message,
                        row["id"],
                        row["id"],
                    ),
                )
                sequence = connection.execute(
                    "SELECT COALESCE(MAX(sequence), 0) + 1 FROM task_execution_events "
                    "WHERE execution_id = ?",
                    (row["id"],),
                ).fetchone()[0]
                self._insert_event(
                    connection,
                    row["id"],
                    sequence,
                    ExecutionEventType.CANCELLATION if cancelled else ExecutionEventType.ERROR,
                    message,
                    "recovery",
                    {"outcome": "cancelled"} if cancelled else {"code": "worker_interrupted"},
                    now.isoformat(),
                )
                self._update_task(connection, row["id"], now.isoformat())
        return len(rows)

    def request_cancellation(self, execution_id: str) -> TaskExecutionRun:
        now = datetime.now(timezone.utc).isoformat()
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT state FROM task_execution_runs WHERE id = ?", (execution_id,)
            ).fetchone()
            if row is None:
                raise ExecutionNotFoundError(execution_id)
            current = ExecutionState(row["state"])
            if current not in TERMINAL_EXECUTION_STATES and current is not ExecutionState.CANCELLING:
                require_execution_transition(current, ExecutionState.CANCELLING)
                connection.execute(
                    """
                    UPDATE task_execution_runs SET cancellation_requested_at = ?,
                        state = 'cancelling', updated_at = ? WHERE id = ?
                    """,
                    (now, now, execution_id),
                )
                sequence = connection.execute(
                    "SELECT COALESCE(MAX(sequence), 0) + 1 "
                    "FROM task_execution_events WHERE execution_id = ?",
                    (execution_id,),
                ).fetchone()[0]
                self._insert_event(
                    connection,
                    execution_id,
                    sequence,
                    ExecutionEventType.CANCELLATION,
                    "Cancellation requested.",
                    "cancelling",
                    {},
                    now,
                )
            updated = connection.execute(
                "SELECT * FROM task_execution_runs WHERE id = ?", (execution_id,)
            ).fetchone()
        return self._run(updated)

    def request_task_cancellation(self, task_id: str) -> TaskExecutionRun | None:
        with connection_scope(self.database) as connection:
            row = connection.execute(
                """
                SELECT id FROM task_execution_runs
                WHERE task_id = ?
                ORDER BY updated_at DESC LIMIT 1
                """,
                (task_id,),
            ).fetchone()
        return self.request_cancellation(row["id"]) if row else None
