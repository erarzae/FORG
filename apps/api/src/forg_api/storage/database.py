import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


CURRENT_SCHEMA_VERSION = 7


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
