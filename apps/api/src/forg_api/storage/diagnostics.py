"""Counts for administrators: whether FORG is healthy and close to a limit.

It only reads, takes no input, and holds nothing that a developer wrote or connected.
"""

from datetime import datetime, timezone
from pathlib import Path
import shutil
import time

from pydantic import BaseModel

from forg_api.agent.state import TaskStatus
from forg_api.core.config import Settings
from forg_api.storage import backup
from forg_api.storage.database import Database, connection_scope
from forg_api.storage.limit_repository import DAY
from forg_api.storage.sandbox_repository import SandboxLedger
from forg_api.storage.task_repository import PLANNING_LEASE


class Budget(BaseModel):
    used: int
    limit: int


class Diagnostics(BaseModel):
    at: datetime
    schema_version: int
    database_bytes: int
    disk_free_bytes: int
    last_backup_at: datetime | None
    accounts: int
    new_accounts_today: int
    suspended_accounts: int
    snapshots: Budget
    plans_today: Budget
    indexing_batches_today: Budget
    coding_executions_today: Budget
    plans_running: int
    # Without a process that works on them. Recovery ends these within a minute.
    planning_interrupted: int
    active_executions: int
    unresolved_sandboxes: int
    sandboxes_needing_attention: int
    security_events_today: int
    remote_execution_enabled: bool
    connected_repositories_enabled: bool


def collect(settings: Settings, database: Database) -> Diagnostics:
    now = datetime.now(timezone.utc)
    day = datetime.fromtimestamp(time.time() - DAY, timezone.utc).isoformat()
    path = Path(database.path)
    with connection_scope(database) as connection:

        def count(query: str, *values: object) -> int:
            return connection.execute(query, values).fetchone()[0]

        def used(bucket: str) -> int:
            return count(
                "SELECT COUNT(*) FROM rate_limit_hits WHERE bucket = ? AND at > ?",
                bucket, time.time() - DAY,
            )

        numbers = {
            "schema_version": count("SELECT MAX(version) FROM schema_migrations"),
            "accounts": count("SELECT COUNT(*) FROM users"),
            "new_accounts_today": count("SELECT COUNT(*) FROM users WHERE created_at > ?", day),
            "suspended_accounts": count("SELECT COUNT(*) FROM users WHERE status = 'suspended'"),
            "plans_running": count(
                "SELECT COUNT(*) FROM operation_slots WHERE kind = ? AND expires_at > ?",
                PLANNING_LEASE, now.timestamp(),
            ),
            "planning_interrupted": count(
                "SELECT COUNT(*) FROM tasks WHERE status IN (?, ?) AND plan_json IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM operation_slots WHERE kind = ? "
                "AND subject = tasks.id AND expires_at > ?)",
                TaskStatus.ANALYZING, TaskStatus.PLANNING, PLANNING_LEASE, now.timestamp(),
            ),
            "active_executions": count(
                "SELECT COUNT(*) FROM task_execution_runs WHERE completed_at IS NULL"
            ),
            "security_events_today": count(
                "SELECT COUNT(*) FROM audit_events WHERE kind = 'security' AND at > ?", day
            ),
        }
        budgets = {
            "snapshots": Budget(
                used=count("SELECT COUNT(*) FROM repositories"),
                limit=settings.repository_storage_max_snapshots,
            ),
            "plans_today": Budget(used=used("plan_platform"), limit=settings.limit_plans_per_day),
            "indexing_batches_today": Budget(
                used=used("indexing_platform"), limit=settings.limit_indexing_batches_per_day
            ),
            "coding_executions_today": Budget(
                used=used("coding_execution_platform"),
                limit=settings.limit_coding_executions_per_day,
            ),
        }
    sandboxes = SandboxLedger(database).list_unresolved()
    copies = backup.backups(backup.folder(settings))
    return Diagnostics(
        at=now,
        database_bytes=path.stat().st_size,
        disk_free_bytes=shutil.disk_usage(path.absolute().parent).free,
        last_backup_at=backup.taken_at(copies[-1]) if copies else None,
        unresolved_sandboxes=len(sandboxes),
        sandboxes_needing_attention=sum(item.needs_attention for item in sandboxes),
        remote_execution_enabled=settings.sandbox_enabled and settings.sprites_enabled,
        connected_repositories_enabled=settings.coding_on_connected_repositories,
        **numbers,
        **budgets,
    )
