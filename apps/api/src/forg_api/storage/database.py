import os
import sqlite3
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Iterator


CURRENT_SCHEMA_VERSION = 16


class Database:
    """Small SQLite boundary that can be replaced without changing task services."""

    def __init__(self, path: str) -> None:
        self.path = path

    def connect(self) -> sqlite3.Connection:
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA recursive_triggers = ON")
        return connection

    def initialize(self) -> None:
        if self.path != ":memory:" and Path(self.path).is_file():
            # Not possible on every file system, and not if someone else owns the file.
            with suppress(OSError):
                os.chmod(self.path, 0o600)
        with connection_scope(self) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    description TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (
                        status IN (
                            'queued', 'analyzing', 'planning', 'executing',
                            'testing', 'completed', 'failed', 'cancelled'
                        )
                    ),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    error TEXT,
                    retrieval_status TEXT
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_created_at "
                "ON tasks (created_at DESC)"
            )
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(tasks)").fetchall()
            }
            if "plan_json" not in columns:
                connection.execute("ALTER TABLE tasks ADD COLUMN plan_json TEXT")
            if "repository_inspection_json" not in columns:
                connection.execute(
                    "ALTER TABLE tasks ADD COLUMN repository_inspection_json TEXT"
                )
            if "retrieval_status" not in columns:
                connection.execute("ALTER TABLE tasks ADD COLUMN retrieval_status TEXT")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS repository_index_runs (
                    task_id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    repository_id TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (
                        status IN ('queued', 'running', 'succeeded', 'failed')
                    ),
                    discovered_files INTEGER NOT NULL DEFAULT 0,
                    indexed_files INTEGER NOT NULL DEFAULT 0,
                    skipped_files INTEGER NOT NULL DEFAULT 0,
                    updated_files INTEGER NOT NULL DEFAULT 0,
                    deleted_files INTEGER NOT NULL DEFAULT 0,
                    failed_files INTEGER NOT NULL DEFAULT 0,
                    eligible_files INTEGER NOT NULL DEFAULT 0,
                    deferred_files INTEGER NOT NULL DEFAULT 0,
                    project_code_chunks INTEGER NOT NULL DEFAULT 0,
                    project_docs_chunks INTEGER NOT NULL DEFAULT 0,
                    scan_complete INTEGER NOT NULL DEFAULT 0,
                    scan_failed_files INTEGER NOT NULL DEFAULT 0,
                    scan_skipped_files INTEGER NOT NULL DEFAULT 0,
                    cleanup_complete INTEGER NOT NULL DEFAULT 0,
                    completion_state TEXT NOT NULL DEFAULT 'partial',
                    lease_token TEXT,
                    lease_expires_at TEXT,
                    error TEXT,
                    started_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
                )
                """
            )
            run_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(repository_index_runs)"
                ).fetchall()
            }
            run_additions = {
                "eligible_files": "INTEGER NOT NULL DEFAULT 0",
                "deferred_files": "INTEGER NOT NULL DEFAULT 0",
                "project_code_chunks": "INTEGER NOT NULL DEFAULT 0",
                "project_docs_chunks": "INTEGER NOT NULL DEFAULT 0",
                "scan_complete": "INTEGER NOT NULL DEFAULT 0",
                "scan_failed_files": "INTEGER NOT NULL DEFAULT 0",
                "scan_skipped_files": "INTEGER NOT NULL DEFAULT 0",
                "cleanup_complete": "INTEGER NOT NULL DEFAULT 0",
                "completion_state": "TEXT NOT NULL DEFAULT 'partial'",
                "lease_token": "TEXT",
                "lease_expires_at": "TEXT",
            }
            for name, definition in run_additions.items():
                if name not in run_columns:
                    connection.execute(
                        f"ALTER TABLE repository_index_runs ADD COLUMN {name} {definition}"
                    )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS repository_index_files (
                    project_id TEXT NOT NULL,
                    repository_id TEXT NOT NULL,
                    category TEXT NOT NULL CHECK (
                        category IN ('project-code', 'project-docs')
                    ),
                    source_path TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    language TEXT NOT NULL,
                    chunk_ids_json TEXT NOT NULL,
                    indexed_at TEXT NOT NULL,
                    PRIMARY KEY (project_id, repository_id, category, source_path)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS repository_index_queue (
                    task_id TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    category TEXT NOT NULL CHECK (
                        category IN ('project-code', 'project-docs')
                    ),
                    language TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    byte_size INTEGER NOT NULL,
                    state TEXT NOT NULL CHECK (
                        state IN ('pending', 'indexed', 'updated', 'skipped', 'failed')
                    ),
                    PRIMARY KEY (task_id, source_path, category),
                    FOREIGN KEY (task_id) REFERENCES repository_index_runs(task_id)
                        ON DELETE CASCADE
                )
                """
            )
            self._migrate_queue_states(connection)
            connection.execute(
                "INSERT OR IGNORE INTO schema_migrations(version) VALUES (3)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS task_execution_runs (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (state IN (
                        'accepted', 'provisioning', 'preparing', 'running',
                        'verifying', 'succeeded', 'failed', 'cancelling',
                        'cancelled', 'cleanup_failed'
                    )),
                    current_stage TEXT,
                    current_step INTEGER NOT NULL DEFAULT 0,
                    total_steps INTEGER NOT NULL DEFAULT 0,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    plan_digest TEXT NOT NULL,
                    repository_ref TEXT,
                    sandbox_provider TEXT,
                    sandbox_ref TEXT,
                    idempotency_key TEXT,
                    lease_token TEXT,
                    lease_expires_at TEXT,
                    started_at TEXT,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT,
                    cancellation_requested_at TEXT,
                    safe_error_code TEXT,
                    safe_error_message TEXT,
                    verification_state TEXT NOT NULL DEFAULT 'pending',
                    cleanup_state TEXT NOT NULL DEFAULT 'pending',
                    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
                )
                """
            )
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_execution_one_active_per_task
                ON task_execution_runs(task_id)
                WHERE state IN (
                    'accepted', 'provisioning', 'preparing', 'running',
                    'verifying', 'cancelling'
                )
                """
            )
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_execution_idempotency
                ON task_execution_runs(task_id, idempotency_key)
                WHERE idempotency_key IS NOT NULL
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_execution_claimable
                ON task_execution_runs(state, lease_expires_at, updated_at)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS task_execution_events (
                    execution_id TEXT NOT NULL,
                    sequence INTEGER NOT NULL,
                    event_type TEXT NOT NULL CHECK (event_type IN (
                        'accepted', 'sandbox_provisioning', 'repository_preparation',
                        'agent_activity', 'file_change', 'command_execution',
                        'test_result', 'error', 'cancellation', 'completion', 'cleanup'
                    )),
                    stage TEXT,
                    safe_message TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (execution_id, sequence),
                    FOREIGN KEY (execution_id) REFERENCES task_execution_runs(id)
                        ON DELETE CASCADE
                )
                """
            )
            connection.execute(
                "INSERT OR IGNORE INTO schema_migrations(version) VALUES (4)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS repositories (
                    id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    source_type TEXT NOT NULL CHECK (source_type IN ('github', 'zip')),
                    original_source_ref TEXT NOT NULL,
                    owner TEXT,
                    name TEXT,
                    selected_branch TEXT,
                    commit_sha TEXT,
                    snapshot_digest TEXT NOT NULL,
                    storage_ref TEXT NOT NULL,
                    validation_status TEXT NOT NULL CHECK (
                        validation_status IN ('validating', 'validated', 'failed')
                    ),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    safe_error_code TEXT,
                    safe_error_message TEXT
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_repositories_created
                ON repositories(created_at DESC, id)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_repositories_source
                ON repositories(source_type, owner, name, selected_branch)
                """
            )
            # Version 6 replaces the earlier snapshot trigger definition so
            # existing v5 databases receive the identity checks as well.
            connection.execute("DROP TRIGGER IF EXISTS trg_repository_snapshot_immutable")
            connection.execute(
                "DROP TRIGGER IF EXISTS trg_validated_repository_state_immutable"
            )
            connection.execute(
                "DROP TRIGGER IF EXISTS trg_validated_repository_delete_protected"
            )
            connection.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_repository_snapshot_immutable
                BEFORE UPDATE OF id, source_type, original_source_ref, owner, name,
                    selected_branch, commit_sha, snapshot_digest, storage_ref, created_at
                ON repositories
                WHEN OLD.validation_status = 'validated'
                AND (
                    NEW.id IS NOT OLD.id
                    OR NEW.source_type IS NOT OLD.source_type
                    OR NEW.original_source_ref IS NOT OLD.original_source_ref
                    OR NEW.owner IS NOT OLD.owner
                    OR NEW.name IS NOT OLD.name
                    OR NEW.selected_branch IS NOT OLD.selected_branch
                    OR NEW.commit_sha IS NOT OLD.commit_sha
                    OR NEW.snapshot_digest IS NOT OLD.snapshot_digest
                    OR NEW.storage_ref IS NOT OLD.storage_ref
                    OR NEW.created_at IS NOT OLD.created_at
                )
                BEGIN
                    SELECT RAISE(ABORT, 'validated repository snapshots are immutable');
                END
                """
            )
            connection.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_validated_repository_state_immutable
                BEFORE UPDATE OF validation_status ON repositories
                WHEN OLD.validation_status = 'validated'
                    AND NEW.validation_status <> 'validated'
                BEGIN
                    SELECT RAISE(ABORT, 'validated repository state is immutable');
                END
                """
            )
            connection.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_validated_repository_delete_protected
                BEFORE DELETE ON repositories
                WHEN OLD.validation_status = 'validated'
                BEGIN
                    SELECT RAISE(ABORT, 'validated repository snapshots cannot be deleted');
                END
                """
            )
            task_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(tasks)").fetchall()
            }
            if "repository_id" not in task_columns:
                connection.execute(
                    "ALTER TABLE tasks ADD COLUMN repository_id TEXT "
                    "REFERENCES repositories(id) ON DELETE RESTRICT"
                )
            if "repository_snapshot_digest" not in task_columns:
                connection.execute(
                    "ALTER TABLE tasks ADD COLUMN repository_snapshot_digest TEXT"
                )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_tasks_repository
                ON tasks(repository_id)
                """
            )
            run_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(task_execution_runs)"
                ).fetchall()
            }
            if "repository_id" not in run_columns:
                connection.execute(
                    "ALTER TABLE task_execution_runs ADD COLUMN repository_id TEXT "
                    "REFERENCES repositories(id) ON DELETE RESTRICT"
                )
            if "repository_snapshot_digest" not in run_columns:
                connection.execute(
                    "ALTER TABLE task_execution_runs "
                    "ADD COLUMN repository_snapshot_digest TEXT"
                )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_execution_repository
                ON task_execution_runs(repository_id)
                """
            )
            connection.execute(
                "INSERT OR IGNORE INTO schema_migrations(version) VALUES (5)"
            )
            connection.execute(
                "INSERT OR IGNORE INTO schema_migrations(version) VALUES (6)"
            )
            # Version 7 makes task/execution repository snapshot references
            # consistent and immutable at the database boundary.
            connection.execute("DROP TRIGGER IF EXISTS trg_task_repository_insert_valid")
            connection.execute("DROP TRIGGER IF EXISTS trg_task_repository_update_guard")
            connection.execute("DROP TRIGGER IF EXISTS trg_task_plan_null_guard")
            connection.execute("DROP TRIGGER IF EXISTS trg_execution_repository_insert_valid")
            connection.execute("DROP TRIGGER IF EXISTS trg_execution_repository_update_guard")
            connection.execute("DROP TRIGGER IF EXISTS trg_execution_task_id_immutable")
            connection.execute(
                """
                CREATE TRIGGER trg_task_repository_insert_valid
                BEFORE INSERT ON tasks
                WHEN (
                    (NEW.repository_id IS NULL)
                        <> (NEW.repository_snapshot_digest IS NULL)
                    OR (
                        NEW.repository_id IS NOT NULL
                        AND NOT EXISTS (
                            SELECT 1 FROM repositories r
                            WHERE r.id = NEW.repository_id
                                AND r.validation_status = 'validated'
                                AND r.snapshot_digest = NEW.repository_snapshot_digest
                        )
                    )
                    OR EXISTS (
                        SELECT 1 FROM tasks t
                        WHERE t.id = NEW.id
                            AND (
                                t.repository_id IS NOT NEW.repository_id
                                OR t.repository_snapshot_digest
                                    IS NOT NEW.repository_snapshot_digest
                                OR t.status <> 'queued'
                                OR NEW.status <> 'queued'
                                OR t.plan_json IS NOT NULL
                                OR NEW.plan_json IS NOT NULL
                                OR EXISTS (
                                    SELECT 1 FROM task_execution_runs e
                                    WHERE e.task_id = NEW.id
                                )
                            )
                    )
                )
                BEGIN
                    SELECT RAISE(ABORT, 'task repository association is invalid');
                END
                """
            )
            connection.execute(
                """
                CREATE TRIGGER trg_task_repository_update_guard
                BEFORE UPDATE OF repository_id, repository_snapshot_digest,
                    status, plan_json ON tasks
                WHEN (
                    NEW.repository_id IS NOT OLD.repository_id
                    OR NEW.repository_snapshot_digest
                        IS NOT OLD.repository_snapshot_digest
                ) AND (
                    (NEW.repository_id IS NULL)
                        <> (NEW.repository_snapshot_digest IS NULL)
                    OR (
                        NEW.repository_id IS NOT NULL
                        AND NOT EXISTS (
                            SELECT 1 FROM repositories r
                            WHERE r.id = NEW.repository_id
                                AND r.validation_status = 'validated'
                                AND r.snapshot_digest = NEW.repository_snapshot_digest
                        )
                    )
                    OR OLD.status <> 'queued'
                    OR NEW.status <> 'queued'
                    OR OLD.plan_json IS NOT NULL
                    OR NEW.plan_json IS NOT NULL
                    OR EXISTS (
                        SELECT 1 FROM task_execution_runs e
                        WHERE e.task_id = NEW.id
                    )
                )
                BEGIN
                    SELECT RAISE(ABORT, 'task repository association is immutable after planning');
                END
                """
            )
            connection.execute(
                """
                CREATE TRIGGER trg_task_plan_null_guard
                BEFORE UPDATE OF plan_json ON tasks
                WHEN OLD.plan_json IS NOT NULL AND NEW.plan_json IS NULL
                BEGIN
                    SELECT RAISE(ABORT, 'task plan cannot be cleared');
                END
                """
            )
            connection.execute(
                """
                CREATE TRIGGER trg_execution_repository_insert_valid
                BEFORE INSERT ON task_execution_runs
                WHEN (
                    (NEW.repository_id IS NULL)
                        <> (NEW.repository_snapshot_digest IS NULL)
                    OR (
                        NEW.repository_id IS NOT NULL
                        AND NOT EXISTS (
                            SELECT 1
                            FROM tasks t
                            JOIN repositories r ON r.id = t.repository_id
                            WHERE t.id = NEW.task_id
                                AND t.repository_id = NEW.repository_id
                                AND t.repository_snapshot_digest
                                    = NEW.repository_snapshot_digest
                                AND r.snapshot_digest
                                    = NEW.repository_snapshot_digest
                                AND r.validation_status = 'validated'
                        )
                    )
                    OR EXISTS (
                        SELECT 1 FROM task_execution_runs e
                        WHERE e.id = NEW.id
                            AND (
                                e.repository_id IS NOT NEW.repository_id
                                OR e.repository_snapshot_digest
                                    IS NOT NEW.repository_snapshot_digest
                                OR e.repository_ref IS NOT NEW.repository_ref
                                OR e.task_id IS NOT NEW.task_id
                            )
                    )
                )
                BEGIN
                    SELECT RAISE(ABORT, 'execution repository snapshot is invalid');
                END
                """
            )
            connection.execute(
                """
                CREATE TRIGGER trg_execution_repository_update_guard
                BEFORE UPDATE OF repository_id, repository_snapshot_digest,
                    repository_ref ON task_execution_runs
                WHEN NEW.repository_id IS NOT OLD.repository_id
                    OR NEW.repository_snapshot_digest
                        IS NOT OLD.repository_snapshot_digest
                    OR NEW.repository_ref IS NOT OLD.repository_ref
                BEGIN
                    SELECT RAISE(ABORT, 'execution repository snapshot is immutable');
                END
                """
            )
            connection.execute(
                """
                CREATE TRIGGER trg_execution_task_id_immutable
                BEFORE UPDATE OF task_id ON task_execution_runs
                WHEN NEW.task_id IS NOT OLD.task_id
                BEGIN
                    SELECT RAISE(ABORT, 'execution task cannot be reassigned');
                END
                """
            )
            connection.execute(
                "INSERT OR IGNORE INTO schema_migrations(version) VALUES (7)"
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_repository_index_files_repository
                ON repository_index_files (project_id, repository_id)
                """
            )
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_repository_index_one_active_run
                ON repository_index_runs (project_id, repository_id)
                WHERE status = 'running'
                """
            )
            self._create_sandbox_ledger(connection)
            self._create_execution_specifications(connection)
            self._create_specification_revocations(connection)

    @staticmethod
    def _create_sandbox_ledger(connection: sqlite3.Connection) -> None:
        """Version 8 adds the sandbox ledger.

        execution_id is deliberately not a foreign key: deleting a task cascades to
        its executions, but must never erase the record of a billable sandbox.
        """
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS sandbox_ledger (
                id TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                name TEXT NOT NULL,
                provider_ref TEXT,
                idempotency_key TEXT NOT NULL UNIQUE,
                execution_id TEXT,
                state TEXT NOT NULL CHECK (state IN (
                    'requested', 'creating', 'created', 'applying_policy', 'ready',
                    'cleanup_pending', 'deleting', 'deleted', 'create_failed',
                    'abandoned'
                )),
                create_outcome TEXT NOT NULL DEFAULT 'not_sent' CHECK (
                    create_outcome IN ('not_sent', 'unknown', 'confirmed', 'refused')
                ),
                last_code TEXT,
                deletion_attempts INTEGER NOT NULL DEFAULT 0,
                deletion_failures INTEGER NOT NULL DEFAULT 0,
                next_cleanup_at TEXT,
                lease_token TEXT,
                lease_expires_at TEXT,
                expires_at TEXT NOT NULL,
                create_started_at TEXT,
                delete_accepted_at TEXT,
                deleted_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (provider, name)
            )
            """
        )
        connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_sandbox_one_active_per_execution
            ON sandbox_ledger(execution_id)
            WHERE execution_id IS NOT NULL AND state IN (
                'requested', 'creating', 'created', 'applying_policy', 'ready'
            )
            """
        )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_sandbox_cleanup_due
            ON sandbox_ledger(provider, state, next_cleanup_at)
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS sandbox_runs (
                id TEXT PRIMARY KEY,
                sandbox_id TEXT NOT NULL REFERENCES sandbox_ledger(id),
                idempotency_key TEXT NOT NULL,
                state TEXT NOT NULL CHECK (state IN (
                    'running', 'succeeded', 'failed', 'timed_out', 'not_run', 'unknown'
                )),
                program TEXT NOT NULL,
                argument_count INTEGER NOT NULL,
                environment_names_json TEXT NOT NULL,
                timeout_seconds REAL,
                exit_code INTEGER,
                stdout_bytes INTEGER,
                stderr_bytes INTEGER,
                output_truncated INTEGER,
                code TEXT,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                UNIQUE (sandbox_id, idempotency_key)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS sandbox_deletion_attempts (
                sandbox_id TEXT NOT NULL REFERENCES sandbox_ledger(id),
                attempt INTEGER NOT NULL,
                outcome TEXT NOT NULL CHECK (outcome IN (
                    'started', 'accepted', 'not_found', 'failed', 'unknown'
                )),
                code TEXT,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                PRIMARY KEY (sandbox_id, attempt)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS sandbox_events (
                sandbox_id TEXT NOT NULL REFERENCES sandbox_ledger(id),
                sequence INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                from_state TEXT,
                to_state TEXT NOT NULL,
                run_id TEXT,
                code TEXT,
                created_at TEXT NOT NULL,
                PRIMARY KEY (sandbox_id, sequence)
            )
            """
        )
        for operation in ("UPDATE", "DELETE"):
            connection.execute(
                f"""
                CREATE TRIGGER IF NOT EXISTS trg_sandbox_events_no_{operation.lower()}
                BEFORE {operation} ON sandbox_events
                BEGIN
                    SELECT RAISE(ABORT, 'sandbox events are append-only');
                END
                """
            )
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version) VALUES (8)"
        )

    @staticmethod
    def _create_execution_specifications(connection: sqlite3.Connection) -> None:
        """Version 9 adds execution specifications and their approvals.

        It only adds tables; plans and existing rows are not read or changed.
        """
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS execution_specifications (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                revision INTEGER NOT NULL CHECK (revision >= 1),
                document_json TEXT NOT NULL,
                digest TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE (task_id, revision)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS execution_specification_approvals (
                specification_id TEXT PRIMARY KEY
                    REFERENCES execution_specifications(id) ON DELETE CASCADE,
                digest TEXT NOT NULL,
                approved_by TEXT NOT NULL,
                approved_at TEXT NOT NULL
            )
            """
        )
        for table in ("execution_specifications", "execution_specification_approvals"):
            connection.execute(
                f"""
                CREATE TRIGGER IF NOT EXISTS trg_{table}_immutable
                BEFORE UPDATE ON {table}
                BEGIN
                    SELECT RAISE(ABORT, 'specifications and approvals are immutable');
                END
                """
            )
        connection.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_execution_specification_approval_valid
            BEFORE INSERT ON execution_specification_approvals
            WHEN NOT EXISTS (
                SELECT 1 FROM execution_specifications s
                WHERE s.id = NEW.specification_id AND s.digest = NEW.digest
                    AND NOT EXISTS (
                        SELECT 1 FROM execution_specifications later
                        WHERE later.task_id = s.task_id
                            AND later.revision > s.revision
                    )
            )
            BEGIN
                SELECT RAISE(ABORT, 'approval does not match the latest specification');
            END
            """
        )
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version) VALUES (9)"
        )

    @staticmethod
    def _create_specification_revocations(connection: sqlite3.Connection) -> None:
        """Version 10 adds revocations and stops approval history being deleted.

        Deleting the newest revision would make an older approved one current again.
        Deleting the whole task still removes its history: SQLite removes the parent
        row first, so these triggers allow the cascade.
        """
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS execution_specification_revocations (
                specification_id TEXT PRIMARY KEY
                    REFERENCES execution_specification_approvals(specification_id)
                    ON DELETE CASCADE,
                digest TEXT NOT NULL,
                revoked_by TEXT NOT NULL,
                reason TEXT NOT NULL,
                revoked_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_execution_specification_revocations_immutable
            BEFORE UPDATE ON execution_specification_revocations
            BEGIN
                SELECT RAISE(ABORT, 'specifications and approvals are immutable');
            END
            """
        )
        connection.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_execution_specification_revocation_valid
            BEFORE INSERT ON execution_specification_revocations
            WHEN NOT EXISTS (
                SELECT 1 FROM execution_specification_approvals a
                WHERE a.specification_id = NEW.specification_id
                    AND a.digest = NEW.digest
            )
            BEGIN
                SELECT RAISE(ABORT, 'revocation does not match an approval');
            END
            """
        )
        for table, parent, parent_key, key in (
            ("execution_specifications", "tasks", "id", "task_id"),
            (
                "execution_specification_approvals",
                "execution_specifications",
                "id",
                "specification_id",
            ),
            (
                "execution_specification_revocations",
                "execution_specification_approvals",
                "specification_id",
                "specification_id",
            ),
        ):
            connection.execute(
                f"""
                CREATE TRIGGER IF NOT EXISTS trg_{table}_kept
                BEFORE DELETE ON {table}
                WHEN EXISTS (SELECT 1 FROM {parent} WHERE {parent_key} = OLD.{key})
                BEGIN
                    SELECT RAISE(ABORT, 'specification history cannot be deleted');
                END
                """
            )
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version) VALUES (10)"
        )
        # Version 11: which repository context the planner received. It holds references
        # to files, never their content.
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(tasks)").fetchall()
        }
        if "planning_context_json" not in columns:
            connection.execute("ALTER TABLE tasks ADD COLUMN planning_context_json TEXT")
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version) VALUES (11)"
        )
        # Version 12: people who have signed in, identified by their WorkOS user ID.
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                workos_user_id TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version) VALUES (12)"
        )
        Database._add_accounts(connection)
        Database._add_github_app(connection)
        Database._add_coding(connection)
        Database._add_developer_isolation(connection)

    @staticmethod
    def _add_accounts(connection: sqlite3.Connection) -> None:
        """Version 13: access, ownership, invitations, limits, and an audit history."""
        additions = {
            "users": {
                "github_user_id": "TEXT",
                "email": "TEXT",
                "access_granted_at": "TEXT",
                "status": "TEXT NOT NULL DEFAULT 'active' "
                "CHECK (status IN ('active', 'suspended'))",
                "status_changed_at": "TEXT",
                "status_changed_by": "TEXT",
                "status_reason": "TEXT",
                "last_seen_at": "TEXT",
            },
            # Empty for records made before accounts existed. No one can see those until
            # they are assigned with forg_api.auth.claim.
            "tasks": {"owner_user_id": "TEXT REFERENCES users(id) ON DELETE RESTRICT"},
            "repositories": {
                "owner_user_id": "TEXT REFERENCES users(id) ON DELETE RESTRICT"
            },
        }
        for table, columns in additions.items():
            present = {
                row["name"] for row in connection.execute(f"PRAGMA table_info({table})")
            }
            for name, definition in columns.items():
                if name not in present:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
        for statement in (
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_github ON users(github_user_id)",
            "CREATE INDEX IF NOT EXISTS idx_tasks_owner "
            "ON tasks(owner_user_id, created_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_repositories_owner "
            "ON repositories(owner_user_id, created_at DESC)",
            """
            CREATE TRIGGER IF NOT EXISTS trg_tasks_owner_fixed
            BEFORE UPDATE OF owner_user_id ON tasks
            WHEN OLD.owner_user_id IS NOT NULL
                AND NEW.owner_user_id IS NOT OLD.owner_user_id
            BEGIN SELECT RAISE(ABORT, 'a task cannot change owner'); END
            """,
            """
            CREATE TRIGGER IF NOT EXISTS trg_repositories_owner_fixed
            BEFORE UPDATE OF owner_user_id ON repositories
            WHEN OLD.owner_user_id IS NOT NULL
                AND NEW.owner_user_id IS NOT OLD.owner_user_id
            BEGIN SELECT RAISE(ABORT, 'a repository cannot change owner'); END
            """,
            """
            CREATE TRIGGER IF NOT EXISTS trg_task_repository_same_owner
            BEFORE UPDATE OF repository_id ON tasks
            WHEN NEW.repository_id IS NOT NULL AND NEW.owner_user_id IS NOT (
                SELECT owner_user_id FROM repositories WHERE id = NEW.repository_id
            )
            BEGIN SELECT RAISE(ABORT, 'a task and its repository need one owner'); END
            """,
            """
            CREATE TABLE IF NOT EXISTS invitations (
                id TEXT PRIMARY KEY,
                code_hash TEXT NOT NULL UNIQUE,
                github_user_id TEXT NOT NULL,
                github_login TEXT NOT NULL,
                created_by TEXT NOT NULL REFERENCES users(id),
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                redeemed_by TEXT REFERENCES users(id),
                redeemed_at TEXT,
                revoked_by TEXT REFERENCES users(id),
                revoked_at TEXT,
                CHECK (redeemed_at IS NULL OR revoked_at IS NULL)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                at TEXT NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('admin', 'security')),
                action TEXT NOT NULL,
                actor_user_id TEXT,
                target_user_id TEXT,
                detail_json TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_events(action, at)",
            """
            CREATE TRIGGER IF NOT EXISTS trg_audit_events_fixed
            BEFORE UPDATE ON audit_events
            BEGIN SELECT RAISE(ABORT, 'the audit history cannot be changed'); END
            """,
            """
            CREATE TRIGGER IF NOT EXISTS trg_audit_events_kept
            BEFORE DELETE ON audit_events
            BEGIN SELECT RAISE(ABORT, 'the audit history cannot be deleted'); END
            """,
            """
            CREATE TABLE IF NOT EXISTS rate_limit_hits (
                bucket TEXT NOT NULL,
                subject TEXT NOT NULL,
                at REAL NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_rate_limit_hits "
            "ON rate_limit_hits(bucket, subject, at)",
            "CREATE INDEX IF NOT EXISTS idx_rate_limit_age ON rate_limit_hits(at)",
            """
            CREATE TABLE IF NOT EXISTS operation_slots (
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                subject TEXT NOT NULL,
                expires_at REAL NOT NULL
            )
            """,
            "INSERT OR IGNORE INTO schema_migrations(version) VALUES (13)",
        ):
            connection.execute(statement)

    @staticmethod
    def _add_github_app(connection: sqlite3.Connection) -> None:
        """Version 14: GitHub App connections, and which GitHub repository a snapshot is of."""
        present = {
            row["name"] for row in connection.execute("PRAGMA table_info(repositories)")
        }
        # All three are null for ZIP files and for public repositories added by URL.
        for name, definition in {
            "github_installation_id": "INTEGER",
            "github_repository_id": "INTEGER",
            "visibility": "TEXT CHECK (visibility IN ('public', 'private', 'internal'))",
        }.items():
            if name not in present:
                connection.execute(f"ALTER TABLE repositories ADD COLUMN {name} {definition}")
        for statement in (
            """
            CREATE TRIGGER IF NOT EXISTS trg_repository_github_source_immutable
            BEFORE UPDATE OF github_installation_id, github_repository_id ON repositories
            WHEN NEW.github_installation_id IS NOT OLD.github_installation_id
                OR NEW.github_repository_id IS NOT OLD.github_repository_id
            BEGIN SELECT RAISE(ABORT, 'a snapshot cannot change its GitHub source'); END
            """,
            "CREATE INDEX IF NOT EXISTS idx_repositories_github "
            "ON repositories(owner_user_id, github_repository_id, selected_branch)",
            """
            CREATE TABLE IF NOT EXISTS github_connections (
                user_id TEXT PRIMARY KEY REFERENCES users(id),
                github_user_id TEXT NOT NULL,
                github_login TEXT NOT NULL,
                state TEXT NOT NULL CHECK (state IN ('connected', 'revoked')),
                -- Encrypted.
                access_token BLOB,
                access_expires_at REAL,
                refresh_token BLOB,
                refresh_expires_at REAL,
                refreshing_until REAL,
                connected_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                CHECK ((state = 'connected') = (access_token IS NOT NULL))
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS github_authorizations (
                state_hash TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id),
                verifier BLOB NOT NULL,
                expires_at REAL NOT NULL
            )
            """,
            "INSERT OR IGNORE INTO schema_migrations(version) VALUES (14)",
        ):
            connection.execute(statement)

    @staticmethod
    def _add_coding(connection: sqlite3.Connection) -> None:
        """Version 15: kinds of executions, authenticated approvals, and results."""

        def columns(table: str) -> set[str]:
            return {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}

        if "kind" not in columns("task_execution_runs"):
            connection.execute(
                "ALTER TABLE task_execution_runs ADD COLUMN kind TEXT NOT NULL "
                "DEFAULT 'task_commands' "
                "CHECK (kind IN ('connectivity_check', 'task_commands', 'coding'))"
            )
            connection.execute(
                "UPDATE task_execution_runs SET kind = 'connectivity_check' "
                "WHERE plan_digest = 'connectivity-check:v1'"
            )
            # Until now nothing recorded here that a sandbox had been deleted.
            connection.execute(
                """
                UPDATE task_execution_runs SET cleanup_state = CASE
                    WHEN EXISTS (
                        SELECT 1 FROM sandbox_ledger s
                        WHERE s.execution_id = task_execution_runs.id AND s.state = 'deleted'
                    ) THEN 'deleted' ELSE 'not_required' END
                WHERE state IN ('succeeded', 'failed', 'cancelled')
                    AND EXISTS (
                        SELECT 1 FROM sandbox_ledger s
                        WHERE s.execution_id = task_execution_runs.id
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM sandbox_ledger s
                        WHERE s.execution_id = task_execution_runs.id
                            AND s.state NOT IN ('deleted', 'create_failed', 'abandoned')
                    )
                """
            )
        if "approved_by_user_id" not in columns("execution_specification_approvals"):
            # Null for an approval made on the command line, which nobody authenticated.
            connection.execute(
                "ALTER TABLE execution_specification_approvals "
                "ADD COLUMN approved_by_user_id TEXT REFERENCES users(id)"
            )
        for statement in (
            """
            CREATE TRIGGER IF NOT EXISTS trg_execution_kind_fixed
            BEFORE UPDATE OF kind ON task_execution_runs
            WHEN NEW.kind IS NOT OLD.kind
            BEGIN SELECT RAISE(ABORT, 'an execution cannot change what it is for'); END
            """,
            # One approval allows one coding execution, whatever the application does.
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_coding_approval_used_once "
            "ON task_execution_runs(plan_digest) WHERE kind = 'coding'",
            """
            CREATE TABLE IF NOT EXISTS execution_results (
                execution_id TEXT PRIMARY KEY
                    REFERENCES task_execution_runs(id) ON DELETE CASCADE,
                document_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TRIGGER IF NOT EXISTS trg_execution_results_fixed
            BEFORE UPDATE ON execution_results
            BEGIN SELECT RAISE(ABORT, 'a result cannot be changed'); END
            """,
            "INSERT OR IGNORE INTO schema_migrations(version) VALUES (15)",
        ):
            connection.execute(statement)

    @staticmethod
    def _add_developer_isolation(connection: sqlite3.Connection) -> None:
        """Version 16: who asked for a run, consent, and deleting a repository."""

        def columns(table: str) -> set[str]:
            return {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}

        if "requested_by_user_id" not in columns("task_execution_runs"):
            # Null for runs from before, and for those that nobody signed in for.
            connection.execute(
                "ALTER TABLE task_execution_runs "
                "ADD COLUMN requested_by_user_id TEXT REFERENCES users(id)"
            )
        if "deletion_requested_at" not in columns("repositories"):
            connection.execute("ALTER TABLE repositories ADD COLUMN deletion_requested_at TEXT")
        # Replaces the older trigger, which allowed no deletion at all.
        connection.execute("DROP TRIGGER IF EXISTS trg_validated_repository_delete_protected")
        for statement in (
            """
            CREATE TRIGGER trg_validated_repository_delete_protected
            BEFORE DELETE ON repositories
            WHEN OLD.validation_status = 'validated' AND OLD.deletion_requested_at IS NULL
            BEGIN SELECT RAISE(ABORT, 'validated repository snapshots cannot be deleted'); END
            """,
            """
            CREATE TRIGGER IF NOT EXISTS trg_repository_deletion_is_final
            BEFORE UPDATE OF deletion_requested_at ON repositories
            WHEN OLD.deletion_requested_at IS NOT NULL
                AND NEW.deletion_requested_at IS NOT OLD.deletion_requested_at
            BEGIN SELECT RAISE(ABORT, 'a requested deletion cannot be undone'); END
            """,
            """
            CREATE TRIGGER IF NOT EXISTS trg_task_repository_not_deleting_insert
            BEFORE INSERT ON tasks
            WHEN EXISTS (
                SELECT 1 FROM repositories
                WHERE id = NEW.repository_id AND deletion_requested_at IS NOT NULL
            )
            BEGIN SELECT RAISE(ABORT, 'the repository is being deleted'); END
            """,
            """
            CREATE TRIGGER IF NOT EXISTS trg_task_repository_not_deleting_update
            BEFORE UPDATE OF repository_id ON tasks
            WHEN EXISTS (
                SELECT 1 FROM repositories
                WHERE id = NEW.repository_id AND deletion_requested_at IS NOT NULL
            )
            BEGIN SELECT RAISE(ABORT, 'the repository is being deleted'); END
            """,
            # Whatever the application does, only a task's owner can ask to run its code.
            """
            CREATE TRIGGER IF NOT EXISTS trg_coding_requested_by_owner
            BEFORE INSERT ON task_execution_runs
            WHEN NEW.kind = 'coding' AND (
                NEW.requested_by_user_id IS NULL
                OR NEW.requested_by_user_id IS NOT (
                    SELECT owner_user_id FROM tasks WHERE id = NEW.task_id
                )
            )
            BEGIN SELECT RAISE(ABORT, 'only the owner of a task can run its code'); END
            """,
            """
            CREATE TRIGGER IF NOT EXISTS trg_execution_requester_fixed
            BEFORE UPDATE OF requested_by_user_id ON task_execution_runs
            WHEN NEW.requested_by_user_id IS NOT OLD.requested_by_user_id
            BEGIN SELECT RAISE(ABORT, 'an execution cannot change who asked for it'); END
            """,
            """
            CREATE TABLE IF NOT EXISTS processing_consents (
                user_id TEXT NOT NULL REFERENCES users(id),
                version INTEGER NOT NULL,
                accepted_at TEXT NOT NULL,
                withdrawn_at TEXT,
                PRIMARY KEY (user_id, version)
            )
            """,
            "INSERT OR IGNORE INTO schema_migrations(version) VALUES (16)",
        ):
            connection.execute(statement)

    @staticmethod
    def _migrate_queue_states(connection: sqlite3.Connection) -> None:
        """Version 2 rebuilds legacy queue constraints without dropping rows."""
        version = connection.execute(
            "SELECT MAX(version) FROM schema_migrations"
        ).fetchone()[0]
        table_sql_row = connection.execute(
            """
            SELECT sql FROM sqlite_master
            WHERE type = 'table' AND name = 'repository_index_queue'
            """
        ).fetchone()
        table_sql = table_sql_row["sql"] if table_sql_row else ""
        has_updated_state = "'updated'" in (table_sql or "").lower()
        if version is not None and version >= 2 and has_updated_state:
            return

        # initialize() owns the transaction; this rename/copy/drop is atomic.
        connection.execute(
            "ALTER TABLE repository_index_queue RENAME TO repository_index_queue_v1"
        )
        connection.execute(
            """
            CREATE TABLE repository_index_queue (
                task_id TEXT NOT NULL,
                source_path TEXT NOT NULL,
                category TEXT NOT NULL CHECK (
                    category IN ('project-code', 'project-docs')
                ),
                language TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                byte_size INTEGER NOT NULL,
                state TEXT NOT NULL CHECK (
                    state IN ('pending', 'indexed', 'updated', 'skipped', 'failed')
                ),
                PRIMARY KEY (task_id, source_path, category),
                FOREIGN KEY (task_id) REFERENCES repository_index_runs(task_id)
                    ON DELETE CASCADE
            )
            """
        )
        connection.execute(
            """
            INSERT INTO repository_index_queue (
                task_id, source_path, category, language, content_hash, byte_size, state
            )
            SELECT task_id, source_path, category, language, content_hash, byte_size,
                CASE WHEN state = 'updated' THEN 'indexed' ELSE state END
            FROM repository_index_queue_v1
            """
        )
        connection.execute("DROP TABLE repository_index_queue_v1")
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version) VALUES (2)"
        )


@contextmanager
def connection_scope(database: Database) -> Iterator[sqlite3.Connection]:
    """Yield one connection and always close it after the operation."""
    connection = database.connect()
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
