from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3
from uuid import uuid4

from forg_api.execution.sandbox.errors import SandboxError, SandboxNotFoundError
from forg_api.execution.sandbox.ledger import (
    CLEANUP_SANDBOX_STATES,
    FINAL_SANDBOX_STATES,
    VALID_SANDBOX_TRANSITIONS,
    DeletionOutcome,
    InvalidSandboxTransitionError,
    SandboxCreateOutcome,
    SandboxDeletionAttempt,
    SandboxEvent,
    SandboxLeaseLostError,
    SandboxLedgerConflictError,
    SandboxLedgerState,
    SandboxRecord,
    SandboxRecordNotFoundError,
    SandboxRunRecord,
    SandboxRunState,
)
from forg_api.execution.sandbox.models import (
    TASK_NAME_PREFIX,
    SandboxCommand,
    SandboxCommandResult,
    SandboxInfo,
)
from forg_api.storage.database import Database, connection_scope

_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_PROGRAM = re.compile(r"[A-Za-z0-9._+-]{1,64}")
_CREDENTIAL = re.compile(
    r"(?i)(?<![a-z0-9])(?:fm2_|sk-|gh[pousr]_|github_pat_|AIza|pcsk_)"
)

FIRST_RETRY_SECONDS = 30
MAX_RETRY_SECONDS = 3600
CHECK_SECONDS = 5
# An accepted deletion that is still not visible after this long is sent again.
DELETION_STALLED_SECONDS = 600
UNKNOWN_CREATE_RETRY_SECONDS = 60


def error_code(error: BaseException) -> str:
    """Name a failure without its message, which could contain sensitive text."""
    code = getattr(error, "code", None)
    if isinstance(code, str) and _CODE.fullmatch(code) and not _CREDENTIAL.search(code):
        return code
    return re.sub(r"(?<!^)(?=[A-Z])", "_", type(error).__name__).lower()[:64]


def outcome_unknown(error: BaseException) -> bool:
    """Anything but a definite provider refusal may have taken effect."""
    return not isinstance(error, SandboxError) or error.outcome_unknown


def _checked(pattern: re.Pattern[str], value: str, label: str) -> str:
    if not pattern.fullmatch(value) or _CREDENTIAL.search(value):
        raise ValueError(f"The sandbox {label} is invalid.")
    return value


class SandboxLedger:
    """Durable record of every sandbox, its commands, and its deletion.

    Each method is one transaction that changes the state and appends an event, and
    never calls a provider. Record a step here *before* sending the request it
    describes, so a crash leaves evidence that the request may have been sent.
    """

    def __init__(
        self,
        database: Database,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        unknown_create_grace_seconds: float = 900,
    ) -> None:
        self.database = database
        self._clock = clock
        # A create with an unknown outcome may still appear within this time.
        self._create_grace = timedelta(seconds=unknown_create_grace_seconds)

    # --- Reading ------------------------------------------------------------

    def get(self, sandbox_id: str) -> SandboxRecord:
        with connection_scope(self.database) as connection:
            return self._load(connection, sandbox_id)

    def list_unresolved(self) -> list[SandboxRecord]:
        """Every sandbox that exists or may exist at the provider."""
        final = sorted(FINAL_SANDBOX_STATES)
        with connection_scope(self.database) as connection:
            rows = connection.execute(
                "SELECT * FROM sandbox_ledger "
                f"WHERE state NOT IN ({', '.join('?' for _ in final)}) "
                "ORDER BY created_at, id",
                final,
            ).fetchall()
        return [self._record(row) for row in rows]

    def list_events(self, sandbox_id: str) -> list[SandboxEvent]:
        return [
            SandboxEvent.model_validate(dict(row))
            for row in self._children("sandbox_events", sandbox_id, "sequence")
        ]

    def list_deletion_attempts(self, sandbox_id: str) -> list[SandboxDeletionAttempt]:
        return [
            SandboxDeletionAttempt.model_validate(dict(row))
            for row in self._children(
                "sandbox_deletion_attempts", sandbox_id, "attempt"
            )
        ]

    def list_runs(self, sandbox_id: str) -> list[SandboxRunRecord]:
        return [
            self._run(row)
            for row in self._children("sandbox_runs", sandbox_id, "started_at, id")
        ]

    def list_for_execution(self, execution_id: str) -> list[SandboxRecord]:
        with connection_scope(self.database) as connection:
            rows = connection.execute(
                "SELECT * FROM sandbox_ledger WHERE execution_id = ? "
                "ORDER BY created_at, id",
                (execution_id,),
            ).fetchall()
        return [self._record(row) for row in rows]

    # --- Provisioning -------------------------------------------------------

    def reserve(
        self,
        *,
        provider: str,
        idempotency_key: str,
        execution_id: str | None = None,
        ttl_seconds: float = 3600,
    ) -> SandboxRecord:
        """Record the intent to create one sandbox, or return the existing record.

        The name is generated here and is unguessable, so a sandbox with that name
        can be attributed to this record. After ``ttl_seconds`` the sandbox is due
        for cleanup whatever state it is in.
        """
        _checked(_CODE, provider, "provider")
        _checked(_KEY, idempotency_key, "idempotency key")
        if execution_id is not None:
            _checked(_KEY, execution_id, "execution reference")
        if not ttl_seconds > 0:
            raise ValueError("The sandbox lifetime must be positive.")
        with self._transaction() as (connection, now):
            existing = connection.execute(
                "SELECT * FROM sandbox_ledger WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                record = self._record(existing)
                if (record.provider, record.execution_id) != (provider, execution_id):
                    raise SandboxLedgerConflictError(
                        "The sandbox idempotency key was used with different inputs."
                    )
                return record
            sandbox_id = str(uuid4())
            try:
                connection.execute(
                    """
                    INSERT INTO sandbox_ledger (
                        id, provider, name, idempotency_key, execution_id, state,
                        expires_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'requested', ?, ?, ?)
                    """,
                    (
                        sandbox_id,
                        provider,
                        f"{TASK_NAME_PREFIX}{uuid4().hex}",
                        idempotency_key,
                        execution_id,
                        self._time(now + timedelta(seconds=ttl_seconds)),
                        self._time(now),
                        self._time(now),
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise SandboxLedgerConflictError(
                    "The execution already has an active sandbox."
                ) from error
            self._event(
                connection,
                sandbox_id,
                "requested",
                None,
                SandboxLedgerState.REQUESTED,
                now,
            )
            return self._load(connection, sandbox_id)

    def begin_create(self, sandbox_id: str) -> SandboxRecord:
        """Claim the single create request. Send it only if this call succeeds."""
        with self._transaction() as (connection, now):
            record = self._load(connection, sandbox_id)
            self._require_current(record, now)
            return self._move(
                connection,
                record,
                SandboxLedgerState.CREATING,
                now,
                "create_started",
                create_outcome=SandboxCreateOutcome.UNKNOWN.value,
                create_started_at=self._time(now),
            )

    def record_created(self, sandbox_id: str, info: SandboxInfo) -> SandboxRecord:
        """Record a confirmed create; continue only if the result is ``created``.

        If cleanup started meanwhile, the sandbox is queued for deletion instead,
        even when an earlier lookup had concluded that it did not exist.
        """
        with self._transaction() as (connection, now):
            record = self._load(connection, sandbox_id)
            if (info.provider, info.name) != (record.provider, record.name):
                raise ValueError("The created sandbox does not match its record.")
            confirmed = {
                "create_outcome": SandboxCreateOutcome.CONFIRMED.value,
                "provider_ref": info.sandbox_id,
            }
            if record.state is SandboxLedgerState.CREATING:
                return self._move(
                    connection,
                    record,
                    SandboxLedgerState.CREATED,
                    now,
                    "created",
                    **confirmed,
                )
            if record.create_outcome is not SandboxCreateOutcome.UNKNOWN:
                raise InvalidSandboxTransitionError(
                    "The sandbox is not waiting for a create result."
                )
            return self._move(
                connection,
                record,
                SandboxLedgerState.CLEANUP_PENDING,
                now,
                "created_during_cleanup",
                **confirmed,
                next_cleanup_at=self._time(now),
                delete_accepted_at=None,
                deleted_at=None,
            )

    def record_create_error(
        self, sandbox_id: str, error: BaseException
    ) -> SandboxRecord:
        """Close a refused create, or queue cleanup if the sandbox may exist.

        A name conflict is a refusal: the existing sandbox is not ours to delete.
        """
        code = error_code(error)
        with self._transaction() as (connection, now):
            record = self._load(connection, sandbox_id)
            if record.create_outcome is not SandboxCreateOutcome.UNKNOWN:
                raise InvalidSandboxTransitionError(
                    "The sandbox is not waiting for a create result."
                )
            if outcome_unknown(error):
                if record.state is not SandboxLedgerState.CREATING:
                    return record  # Cleanup already assumes the outcome is unknown.
                return self._move(
                    connection,
                    record,
                    SandboxLedgerState.CLEANUP_PENDING,
                    now,
                    "create_unknown",
                    code,
                    next_cleanup_at=self._time(now),
                )
            if record.state not in {
                SandboxLedgerState.CREATING,
                SandboxLedgerState.CLEANUP_PENDING,
            }:
                return record
            return self._move(
                connection,
                record,
                SandboxLedgerState.CREATE_FAILED,
                now,
                "create_refused",
                code,
                create_outcome=SandboxCreateOutcome.REFUSED.value,
                next_cleanup_at=None,
            )

    def begin_policy(self, sandbox_id: str) -> SandboxRecord:
        """Record that the egress policy is about to be applied."""
        return self._advance(
            sandbox_id, SandboxLedgerState.APPLYING_POLICY, "policy_started"
        )

    def record_policy_confirmed(self, sandbox_id: str) -> SandboxRecord:
        """Allow commands. Call only after reading the policy back and matching it.

        On any policy failure call ``request_cleanup`` instead.
        """
        return self._advance(sandbox_id, SandboxLedgerState.READY, "policy_confirmed")

    def require_ready(self, sandbox_id: str) -> SandboxRecord:
        """Refuse a sandbox that is not ``ready`` now or whose lifetime has ended."""
        with self._transaction() as (connection, now):
            record = self._load(connection, sandbox_id)
            if record.state is not SandboxLedgerState.READY:
                raise InvalidSandboxTransitionError(
                    f"The sandbox is '{record.state.value}'."
                )
            self._require_current(record, now)
            return record

    # --- Commands -----------------------------------------------------------

    def begin_run(
        self,
        sandbox_id: str,
        idempotency_key: str,
        command: SandboxCommand,
        *,
        authorize: Callable[[sqlite3.Connection], object] | None = None,
    ) -> tuple[SandboxRunRecord, bool]:
        """Record a command before sending it; send it only if the flag is True.

        False means the key was already used, so the command may already have run.
        Argument values are never stored, so a reused key is checked only against
        the program, argument count, environment names, and timeout.

        ``authorize`` runs first, inside the same write transaction, and refuses the
        command by raising. Nothing it checked in this database can change between
        the check and the command being recorded.
        """
        _checked(_KEY, idempotency_key, "idempotency key")
        program = command.argv[0].rsplit("/", 1)[-1]
        if not _PROGRAM.fullmatch(program) or _CREDENTIAL.search(program):
            program = "(withheld)"
        names = sorted(
            "(withheld)" if _CREDENTIAL.search(name) else name
            for name in command.environment
        )
        summary = (
            program,
            len(command.argv) - 1,
            json.dumps(names),
            command.timeout_seconds,
        )
        with self._transaction() as (connection, now):
            if authorize is not None:
                authorize(connection)
            record = self._load(connection, sandbox_id)
            existing = connection.execute(
                "SELECT * FROM sandbox_runs "
                "WHERE sandbox_id = ? AND idempotency_key = ?",
                (sandbox_id, idempotency_key),
            ).fetchone()
            if existing is not None:
                recorded = tuple(
                    existing[column]
                    for column in (
                        "program",
                        "argument_count",
                        "environment_names_json",
                        "timeout_seconds",
                    )
                )
                if recorded != summary:
                    raise SandboxLedgerConflictError(
                        "The run idempotency key was used with a different command."
                    )
                return self._run(existing), False
            if record.state is not SandboxLedgerState.READY:
                raise InvalidSandboxTransitionError(
                    f"Commands cannot run while the sandbox is '{record.state.value}'."
                )
            self._require_current(record, now)
            run_id = str(uuid4())
            connection.execute(
                """
                INSERT INTO sandbox_runs (
                    id, sandbox_id, idempotency_key, state, program, argument_count,
                    environment_names_json, timeout_seconds, started_at
                ) VALUES (?, ?, ?, 'running', ?, ?, ?, ?, ?)
                """,
                (run_id, sandbox_id, idempotency_key, *summary, self._time(now)),
            )
            self._event(
                connection,
                sandbox_id,
                "run_started",
                record.state,
                record.state,
                now,
                run_id=run_id,
            )
            return self._load_run(connection, run_id), True

    def finish_run(self, run_id: str, result: SandboxCommandResult) -> SandboxRunRecord:
        """Record a known result: sizes and exit code only, never the output."""
        if result.timed_out:
            state = SandboxRunState.TIMED_OUT
        elif result.succeeded:
            state = SandboxRunState.SUCCEEDED
        else:
            state = SandboxRunState.FAILED
        return self._close_run(
            run_id,
            state,
            result.error.code if result.error else None,
            exit_code=result.exit_code,
            stdout_bytes=len(result.stdout.encode("utf-8", errors="replace")),
            stderr_bytes=len(result.stderr.encode("utf-8", errors="replace")),
            output_truncated=int(result.output_truncated),
        )

    def record_run_error(self, run_id: str, error: BaseException) -> SandboxRunRecord:
        state = (
            SandboxRunState.UNKNOWN
            if outcome_unknown(error)
            else SandboxRunState.NOT_RUN
        )
        return self._close_run(run_id, state, error_code(error))

    # --- Cleanup ------------------------------------------------------------

    def request_cleanup(self, sandbox_id: str, reason: str) -> SandboxRecord:
        """Queue deletion from any state. Safe to repeat."""
        _checked(_CODE, reason, "cleanup reason")
        with self._transaction() as (connection, now):
            return self._queue_cleanup(
                connection, self._load(connection, sandbox_id), now, reason
            )

    def request_overdue_cleanup(self) -> int:
        """Queue every sandbox past its lifetime, such as after a worker crash."""
        with self._transaction() as (connection, now):
            rows = connection.execute(
                """
                SELECT * FROM sandbox_ledger
                WHERE state IN (
                    'requested', 'creating', 'created', 'applying_policy', 'ready'
                ) AND expires_at <= ?
                """,
                (self._time(now),),
            ).fetchall()
            for row in rows:
                self._queue_cleanup(connection, self._record(row), now, "expired")
        return len(rows)

    def request_finished_cleanup(self) -> int:
        """Queue every sandbox whose execution has ended or was deleted.

        This covers a worker that stopped before queueing its own cleanup. Sandboxes
        of unfinished executions, or of no execution, are left alone.
        """
        with self._transaction() as (connection, now):
            rows = connection.execute(
                """
                SELECT * FROM sandbox_ledger s
                WHERE s.execution_id IS NOT NULL
                    AND s.state IN (
                        'requested', 'creating', 'created', 'applying_policy', 'ready'
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM task_execution_runs e
                        WHERE e.id = s.execution_id AND e.state NOT IN (
                            'succeeded', 'failed', 'cancelled', 'cleanup_failed'
                        )
                    )
                """
            ).fetchall()
            for row in rows:
                self._queue_cleanup(
                    connection, self._record(row), now, "execution_finished"
                )
        return len(rows)

    def claim_cleanup(
        self, provider: str, lease_seconds: float = 120
    ) -> SandboxRecord | None:
        """Lease the next sandbox due for deletion or a deletion check."""
        with self._transaction() as (connection, now):
            row = connection.execute(
                """
                SELECT id FROM sandbox_ledger
                WHERE provider = ? AND state IN ('cleanup_pending', 'deleting')
                    AND next_cleanup_at <= ?
                    AND (lease_token IS NULL OR lease_expires_at <= ?)
                ORDER BY next_cleanup_at, id LIMIT 1
                """,
                (provider, self._time(now), self._time(now)),
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                "UPDATE sandbox_ledger SET lease_token = ?, lease_expires_at = ? "
                "WHERE id = ?",
                (
                    str(uuid4()),
                    self._time(now + timedelta(seconds=lease_seconds)),
                    row["id"],
                ),
            )
            return self._load(connection, row["id"])

    def begin_deletion(self, sandbox_id: str, lease_token: str) -> int:
        """Persist a deletion attempt before the request is sent."""
        with self._transaction() as (connection, now):
            record = self._leased(
                connection, sandbox_id, lease_token, SandboxLedgerState.CLEANUP_PENDING
            )
            # An attempt left open by a crash may have reached the provider.
            connection.execute(
                """
                UPDATE sandbox_deletion_attempts
                SET outcome = 'unknown', code = 'interrupted', finished_at = ?
                WHERE sandbox_id = ? AND outcome = 'started'
                """,
                (self._time(now), sandbox_id),
            )
            attempt = record.deletion_attempts + 1
            connection.execute(
                """
                INSERT INTO sandbox_deletion_attempts (
                    sandbox_id, attempt, outcome, started_at
                ) VALUES (?, ?, 'started', ?)
                """,
                (sandbox_id, attempt, self._time(now)),
            )
            self._update(connection, sandbox_id, now, deletion_attempts=attempt)
            self._event(
                connection,
                sandbox_id,
                "deletion_started",
                record.state,
                record.state,
                now,
            )
            return attempt

    def finish_deletion(
        self, sandbox_id: str, lease_token: str, error: BaseException | None
    ) -> SandboxRecord:
        """Persist the attempt's result and decide what cleanup does next."""
        if error is None:
            outcome, code = DeletionOutcome.ACCEPTED, None
        else:
            code = error_code(error)
            if isinstance(error, SandboxNotFoundError):
                outcome = DeletionOutcome.NOT_FOUND
            elif outcome_unknown(error):
                outcome = DeletionOutcome.UNKNOWN
            else:
                outcome = DeletionOutcome.FAILED

        with self._transaction() as (connection, now):
            record = self._leased(
                connection, sandbox_id, lease_token, SandboxLedgerState.CLEANUP_PENDING
            )
            cursor = connection.execute(
                """
                UPDATE sandbox_deletion_attempts
                SET outcome = ?, code = ?, finished_at = ?
                WHERE sandbox_id = ? AND outcome = 'started'
                """,
                (outcome.value, code, self._time(now), sandbox_id),
            )
            if cursor.rowcount != 1:
                raise InvalidSandboxTransitionError("No deletion attempt is open.")

            if outcome is DeletionOutcome.ACCEPTED:
                return self._move(
                    connection,
                    record,
                    SandboxLedgerState.DELETING,
                    now,
                    "deletion_accepted",
                    delete_accepted_at=self._time(now),
                    next_cleanup_at=self._time(now),
                )
            if outcome is DeletionOutcome.NOT_FOUND:
                if record.create_outcome is SandboxCreateOutcome.UNKNOWN:
                    assert record.create_started_at is not None
                    settled = record.create_started_at + self._create_grace
                    if now >= settled:
                        return self._deleted(connection, record, now, "never_appeared")
                    return self._reschedule(
                        connection,
                        record,
                        now,
                        "create_may_still_finish",
                        min(
                            timedelta(seconds=UNKNOWN_CREATE_RETRY_SECONDS),
                            settled - now,
                        ),
                        failed=False,
                    )
                if self._may_have_been_deleted(connection, sandbox_id):
                    return self._deleted(connection, record, now, "already_deleted")
                # The provider also reports "not found" when the credential cannot
                # see a sandbox, so this alone does not prove that it is gone.
                code = "missing_unverified"
            return self._reschedule(
                connection, record, now, code, self._backoff(record), failed=True
            )

    def record_deletion_check(
        self, sandbox_id: str, lease_token: str, *, gone: bool, code: str | None = None
    ) -> SandboxRecord:
        """Record a lookup made after the provider accepted the deletion."""
        with self._transaction() as (connection, now):
            record = self._leased(
                connection, sandbox_id, lease_token, SandboxLedgerState.DELETING
            )
            if gone:
                return self._deleted(connection, record, now, None)
            assert record.delete_accepted_at is not None
            waited = now - record.delete_accepted_at
            if waited >= timedelta(seconds=DELETION_STALLED_SECONDS):
                return self._move(
                    connection,
                    record,
                    SandboxLedgerState.CLEANUP_PENDING,
                    now,
                    "deletion_stalled",
                    code or "still_present",
                    deletion_failures=record.deletion_failures + 1,
                    next_cleanup_at=self._time(now),
                )
            return self._reschedule(
                connection,
                record,
                now,
                code,
                max(waited, timedelta(seconds=CHECK_SECONDS)),
                failed=False,
            )

    def resolve_manually(self, sandbox_id: str) -> SandboxRecord:
        """Close a record after a person confirmed the sandbox is gone."""
        with self._transaction() as (connection, now):
            record = self._load(connection, sandbox_id)
            if record.state not in CLEANUP_SANDBOX_STATES:
                raise InvalidSandboxTransitionError(
                    "Only a sandbox awaiting deletion can be resolved manually."
                )
            return self._deleted(connection, record, now, "resolved_manually")

    # --- Internals ----------------------------------------------------------

    @contextmanager
    def _transaction(self) -> Iterator[tuple[sqlite3.Connection, datetime]]:
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            yield connection, self._clock()

    @staticmethod
    def _time(value: datetime) -> str:
        # A fixed width keeps stored times comparable as text.
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds")

    @staticmethod
    def _record(row: sqlite3.Row) -> SandboxRecord:
        return SandboxRecord.model_validate(dict(row))

    def _load(self, connection: sqlite3.Connection, sandbox_id: str) -> SandboxRecord:
        row = connection.execute(
            "SELECT * FROM sandbox_ledger WHERE id = ?", (sandbox_id,)
        ).fetchone()
        if row is None:
            raise SandboxRecordNotFoundError("The sandbox record was not found.")
        return self._record(row)

    @staticmethod
    def _run(row: sqlite3.Row) -> SandboxRunRecord:
        values = dict(row)
        values["environment_names"] = json.loads(values.pop("environment_names_json"))
        return SandboxRunRecord.model_validate(values)

    def _load_run(self, connection: sqlite3.Connection, run_id: str) -> SandboxRunRecord:
        row = connection.execute(
            "SELECT * FROM sandbox_runs WHERE id = ?", (run_id,)
        ).fetchone()
        if row is None:
            raise SandboxRecordNotFoundError("The sandbox run was not found.")
        return self._run(row)

    def _children(self, table: str, sandbox_id: str, order: str) -> list[sqlite3.Row]:
        with connection_scope(self.database) as connection:
            return connection.execute(
                f"SELECT * FROM {table} WHERE sandbox_id = ? ORDER BY {order}",
                (sandbox_id,),
            ).fetchall()

    @staticmethod
    def _require_current(record: SandboxRecord, now: datetime) -> None:
        if now >= record.expires_at:
            raise InvalidSandboxTransitionError("The sandbox lifetime has ended.")

    def _advance(
        self, sandbox_id: str, target: SandboxLedgerState, event_type: str
    ) -> SandboxRecord:
        with self._transaction() as (connection, now):
            record = self._load(connection, sandbox_id)
            return self._move(connection, record, target, now, event_type)

    def _move(
        self,
        connection: sqlite3.Connection,
        record: SandboxRecord,
        target: SandboxLedgerState,
        now: datetime,
        event_type: str,
        code: str | None = None,
        **columns: object,
    ) -> SandboxRecord:
        # Staying in cleanup_pending is allowed so late results can be recorded.
        staying = record.state is target is SandboxLedgerState.CLEANUP_PENDING
        if not staying and target not in VALID_SANDBOX_TRANSITIONS[record.state]:
            raise InvalidSandboxTransitionError(
                f"Cannot move a sandbox from '{record.state.value}' "
                f"to '{target.value}'."
            )
        self._update(
            connection,
            record.id,
            now,
            state=target.value,
            last_code=code,
            lease_token=None,
            lease_expires_at=None,
            **columns,
        )
        self._event(
            connection, record.id, event_type, record.state, target, now, code=code
        )
        if record.execution_id is not None:
            # Together with the change itself, so an ended execution always tells the
            # truth. One that has not ended belongs to its worker, which writes this.
            connection.execute(
                "UPDATE task_execution_runs SET cleanup_state = ? "
                "WHERE id = ? AND completed_at IS NOT NULL",
                (self._cleanup_state(connection, record.execution_id), record.execution_id),
            )
        return self._load(connection, record.id)

    @staticmethod
    def _cleanup_state(connection: sqlite3.Connection, execution_id: str) -> str:
        states = {
            SandboxLedgerState(row["state"])
            for row in connection.execute(
                "SELECT state FROM sandbox_ledger WHERE execution_id = ?", (execution_id,)
            )
        }
        if states - FINAL_SANDBOX_STATES:
            return "pending"
        return "deleted" if SandboxLedgerState.DELETED in states else "not_required"

    def cleanup_state(self, execution_id: str) -> str:
        """Whether any sandbox of an execution may still exist."""
        with connection_scope(self.database) as connection:
            return self._cleanup_state(connection, execution_id)

    def _update(
        self,
        connection: sqlite3.Connection,
        sandbox_id: str,
        now: datetime,
        **columns: object,
    ) -> None:
        columns["updated_at"] = self._time(now)
        connection.execute(
            f"UPDATE sandbox_ledger SET {', '.join(f'{name} = ?' for name in columns)} "
            "WHERE id = ?",
            (*columns.values(), sandbox_id),
        )

    def _event(
        self,
        connection: sqlite3.Connection,
        sandbox_id: str,
        event_type: str,
        from_state: SandboxLedgerState | None,
        to_state: SandboxLedgerState,
        now: datetime,
        *,
        run_id: str | None = None,
        code: str | None = None,
    ) -> None:
        connection.execute(
            """
            INSERT INTO sandbox_events (
                sandbox_id, sequence, event_type, from_state, to_state, run_id,
                code, created_at
            )
            SELECT ?, COALESCE(MAX(sequence), 0) + 1, ?, ?, ?, ?, ?, ?
            FROM sandbox_events WHERE sandbox_id = ?
            """,
            (
                sandbox_id,
                event_type,
                from_state.value if from_state else None,
                to_state.value,
                run_id,
                code,
                self._time(now),
                sandbox_id,
            ),
        )

    def _close_run(
        self, run_id: str, state: SandboxRunState, code: str | None, **columns: object
    ) -> SandboxRunRecord:
        with self._transaction() as (connection, now):
            run = self._load_run(connection, run_id)
            if run.state is not SandboxRunState.RUNNING:
                raise InvalidSandboxTransitionError("The run already has an outcome.")
            columns.update(state=state.value, code=code, finished_at=self._time(now))
            connection.execute(
                f"UPDATE sandbox_runs SET {', '.join(f'{name} = ?' for name in columns)} "
                "WHERE id = ?",
                (*columns.values(), run_id),
            )
            sandbox = self._load(connection, run.sandbox_id)
            self._event(
                connection,
                sandbox.id,
                f"run_{state.value}",
                sandbox.state,
                sandbox.state,
                now,
                run_id=run_id,
                code=code,
            )
            return self._load_run(connection, run_id)

    def _queue_cleanup(
        self,
        connection: sqlite3.Connection,
        record: SandboxRecord,
        now: datetime,
        reason: str,
    ) -> SandboxRecord:
        if record.state in CLEANUP_SANDBOX_STATES | FINAL_SANDBOX_STATES:
            return record
        if record.state is SandboxLedgerState.REQUESTED:
            return self._move(
                connection,
                record,
                SandboxLedgerState.ABANDONED,
                now,
                "abandoned",
                reason,
            )
        return self._move(
            connection,
            record,
            SandboxLedgerState.CLEANUP_PENDING,
            now,
            "cleanup_requested",
            reason,
            next_cleanup_at=self._time(now),
        )

    def _leased(
        self,
        connection: sqlite3.Connection,
        sandbox_id: str,
        lease_token: str,
        state: SandboxLedgerState,
    ) -> SandboxRecord:
        record = self._load(connection, sandbox_id)
        # An expired lease still counts until someone else claims it: the result is
        # genuine, and repeating a deletion is harmless.
        if record.lease_token != lease_token:
            raise SandboxLeaseLostError("The sandbox cleanup lease was lost.")
        if record.state is not state:
            raise InvalidSandboxTransitionError(
                f"The sandbox is '{record.state.value}', not '{state.value}'."
            )
        return record

    @staticmethod
    def _may_have_been_deleted(connection: sqlite3.Connection, sandbox_id: str) -> bool:
        return (
            connection.execute(
                """
                SELECT 1 FROM sandbox_deletion_attempts
                WHERE sandbox_id = ? AND outcome IN ('accepted', 'unknown') LIMIT 1
                """,
                (sandbox_id,),
            ).fetchone()
            is not None
        )

    @staticmethod
    def _backoff(record: SandboxRecord) -> timedelta:
        exponent = min(record.deletion_failures, 16)
        return timedelta(seconds=min(FIRST_RETRY_SECONDS * 2**exponent, MAX_RETRY_SECONDS))

    def _reschedule(
        self,
        connection: sqlite3.Connection,
        record: SandboxRecord,
        now: datetime,
        code: str | None,
        delay: timedelta,
        *,
        failed: bool,
    ) -> SandboxRecord:
        self._update(
            connection,
            record.id,
            now,
            last_code=code,
            deletion_failures=record.deletion_failures + int(failed),
            next_cleanup_at=self._time(now + delay),
            lease_token=None,
            lease_expires_at=None,
        )
        self._event(
            connection,
            record.id,
            "deletion_failed" if failed else "deletion_waiting",
            record.state,
            record.state,
            now,
            code=code,
        )
        return self._load(connection, record.id)

    def _deleted(
        self,
        connection: sqlite3.Connection,
        record: SandboxRecord,
        now: datetime,
        code: str | None,
    ) -> SandboxRecord:
        connection.execute(
            """
            UPDATE sandbox_runs
            SET state = 'unknown', code = 'sandbox_deleted', finished_at = ?
            WHERE sandbox_id = ? AND state = 'running'
            """,
            (self._time(now), record.id),
        )
        return self._move(
            connection,
            record,
            SandboxLedgerState.DELETED,
            now,
            "deleted",
            code,
            deleted_at=self._time(now),
            next_cleanup_at=None,
        )
