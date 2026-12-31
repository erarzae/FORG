"""Decides whether an account may start one more execution."""

from datetime import datetime, timedelta, timezone
import sqlite3

from forg_api.core.config import Settings
from forg_api.execution.models import ExecutionKind
from forg_api.execution.state import TERMINAL_EXECUTION_STATES
from forg_api.storage.limit_repository import DAY, Limit, LimitExceededError, LimitRepository

# An execution that nothing has worked on for this long was interrupted. It no longer
# takes a place, or one crash could block everybody until its owner came back.
_ABANDONED_AFTER = timedelta(minutes=10)


class AccountInactiveError(PermissionError):
    pass


class ExecutionAdmission:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def __call__(self, connection: sqlite3.Connection, execution_id: str) -> None:
        """Check a run that was just added, inside the transaction that added it.

        SQLite allows one writer at a time, so requests in other workers wait here and
        two of them can never take the same place. Raising removes the run again.
        """
        owner = connection.execute(
            "SELECT t.owner_user_id AS id, u.status, e.kind FROM task_execution_runs e "
            "JOIN tasks t ON t.id = e.task_id LEFT JOIN users u ON u.id = t.owner_user_id "
            "WHERE e.id = ?",
            (execution_id,),
        ).fetchone()
        # A suspension can arrive after the request was accepted.
        if owner["id"] is not None and owner["status"] != "active":
            raise AccountInactiveError("This account is suspended.")
        now = datetime.now(timezone.utc)
        final = tuple(state.value for state in TERMINAL_EXECUTION_STATES)
        mine, everyone = connection.execute(
            f"""
            SELECT COUNT(*) FILTER (WHERE t.owner_user_id IS ?), COUNT(*)
            FROM task_execution_runs e JOIN tasks t ON t.id = e.task_id
            WHERE e.state NOT IN ({", ".join("?" for _ in final)})
                AND (e.updated_at > ? OR e.lease_expires_at > ?)
            """,
            (owner["id"], *final, (now - _ABANDONED_AFTER).isoformat(), now.isoformat()),
        ).fetchone()
        if mine > self.settings.max_active_executions_per_user:
            raise LimitExceededError(
                "active_executions",
                30,
                "You already have an execution running. Wait for it to finish.",
            )
        if owner["kind"] == ExecutionKind.CODING:
            # It waits for its turn instead of being refused while others run. Both
            # counts stay if a task is deleted, and neither if the run is refused here.
            for name, maximum, subject, message in (
                (
                    "coding_execution",
                    self.settings.limit_coding_executions_per_user_per_day,
                    f"user:{owner['id']}",
                    "You have used your code changes for today. Try again later.",
                ),
                (
                    "coding_execution_platform",
                    self.settings.limit_coding_executions_per_day,
                    "platform",
                    "FORG has reached its number of code changes for today. Try again later.",
                ),
            ):
                try:
                    LimitRepository.count(connection, Limit(name, maximum, DAY), subject)
                except LimitExceededError as error:
                    raise LimitExceededError(name, error.retry_after, message) from None
            return
        if everyone > self.settings.max_active_executions:
            raise LimitExceededError(
                "active_executions", 30, "FORG is busy. Try again shortly."
            )
        # Kept apart from the runs, so deleting a task does not give the use back.
        LimitRepository.count(
            connection,
            Limit("execution", self.settings.limit_executions_per_day, DAY),
            f"user:{owner['id']}",
        )
