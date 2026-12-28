import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from forg_api.execution.models import (
    ExecutionCreate,
    ExecutionEventType,
    ExecutionState,
    TaskExecutionEvent,
    TaskExecutionRun,
)
from forg_api.execution.state import (
    TERMINAL_EXECUTION_STATES,
    InvalidExecutionTransitionError,
    require_execution_transition,
)
from forg_api.storage.database import Database, connection_scope


class ActiveExecutionExistsError(ValueError):
    pass


class ExecutionNotFoundError(LookupError):
    pass


class ExecutionLeaseLostError(ValueError):
    pass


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
_SECRET_LIKE = re.compile(
    r"(?i)(bearer\s+\S+|(?:api[_-]?key|token|secret|password)\s*[:=]\s*\S+|"
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]{12,})\b)"
)
_MAX_EVENT_BYTES = 2048


def _validate_event(
    event_type: ExecutionEventType,
    safe_message: str,
    metadata: dict[str, str | int | float | bool | None],
) -> None:
    if len(safe_message) > 500 or _SECRET_LIKE.search(safe_message):
        raise UnsafeExecutionEventError("Execution event message is not safe.")
    if set(metadata) - EVENT_METADATA_FIELDS[event_type]:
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

    def create(self, request: ExecutionCreate) -> TaskExecutionRun:
        now = datetime.now(timezone.utc).isoformat()
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            task = connection.execute(
                """
                SELECT t.repository_id, t.repository_snapshot_digest,
                    r.commit_sha, r.source_type
                FROM tasks t LEFT JOIN repositories r ON r.id = t.repository_id
                WHERE t.id = ?
                """,
                (request.task_id,),
            ).fetchone()
            if task is None:
                raise ExecutionNotFoundError(request.task_id)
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
                        repository_snapshot_digest
                    ) VALUES (?, ?, 'accepted', ?, ?, ?, ?, ?, ?)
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
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise ActiveExecutionExistsError(
                    "Task already has an active execution."
                ) from error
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
            row = connection.execute(
                "SELECT * FROM task_execution_runs WHERE id = ?", (execution_id,)
            ).fetchone()
        return self._run(row)

    def get(self, execution_id: str) -> TaskExecutionRun | None:
        with connection_scope(self.database) as connection:
            row = connection.execute(
                "SELECT * FROM task_execution_runs WHERE id = ?", (execution_id,)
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
        _validate_event(event_type, safe_message, safe_metadata)
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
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
    ) -> TaskExecutionRun:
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
            updated = connection.execute(
                "SELECT * FROM task_execution_runs WHERE id = ?", (execution_id,)
            ).fetchone()
        return self._run(updated)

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

    def claim(self, lease_seconds: int = 60) -> TaskExecutionRun | None:
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        expires = (now_dt + timedelta(seconds=lease_seconds)).isoformat()
        token = str(uuid4())
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            while True:
                row = connection.execute(
                    """
                    SELECT * FROM task_execution_runs
                    WHERE state IN (
                        'accepted', 'provisioning', 'preparing', 'running',
                        'verifying', 'cancelling'
                    )
                    AND (lease_token IS NULL OR lease_expires_at <= ?)
                    ORDER BY updated_at, id LIMIT 1
                    """,
                    (now,),
                ).fetchone()
                if row is None:
                    return None
                if row["attempt_count"] > self.max_recovery_attempts:
                    # attempt_count includes the original claim. Once that claim
                    # plus the configured recoveries have occurred, fail safely.
                    sequence = connection.execute(
                        "SELECT COALESCE(MAX(sequence), 0) + 1 "
                        "FROM task_execution_events WHERE execution_id = ?",
                        (row["id"],),
                    ).fetchone()[0]
                    connection.execute(
                        """
                        UPDATE task_execution_runs
                        SET state = 'failed', completed_at = ?, updated_at = ?,
                            lease_token = NULL, lease_expires_at = NULL,
                            safe_error_code = 'worker_interrupted',
                            safe_error_message = ?,
                            verification_state = 'not_run',
                            cleanup_state = 'unknown'
                        WHERE id = ?
                        """,
                        (
                            now,
                            now,
                            "Execution stopped after repeated worker interruptions.",
                            row["id"],
                        ),
                    )
                    self._insert_event(
                        connection,
                        row["id"],
                        sequence,
                        ExecutionEventType.ERROR,
                        "Execution stopped after repeated worker interruptions.",
                        "recovery",
                        {"code": "worker_interrupted"},
                        now,
                    )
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
