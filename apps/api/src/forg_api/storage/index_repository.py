import json
import sqlite3
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from pydantic import BaseModel

from forg_api.storage.database import Database, connection_scope


class IndexCandidate(BaseModel):
    source_path: str
    category: str
    language: str
    content_hash: str
    byte_size: int


class IndexedFileState(BaseModel):
    project_id: str
    repository_id: str
    category: str
    source_path: str
    content_hash: str
    language: str
    chunk_ids: list[str]
    indexed_at: str


class IndexQueueState(IndexCandidate):
    state: str


class IndexRunState(BaseModel):
    task_id: str
    project_id: str
    repository_id: str
    status: str
    completion_state: str
    discovered_files: int = 0
    eligible_files: int = 0
    indexed_files: int = 0
    skipped_files: int = 0
    deferred_files: int = 0
    updated_files: int = 0
    deleted_files: int = 0
    failed_files: int = 0
    project_code_chunks: int = 0
    project_docs_chunks: int = 0
    scan_complete: bool = False
    cleanup_complete: bool = False
    error: str | None = None
    started_at: datetime
    updated_at: datetime


class RepositoryIndexRepository:
    """Durable local manifest and resumable batch queue."""

    LEASE_TTL = timedelta(minutes=2)

    def __init__(self, database: Database) -> None:
        self.database = database

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def start_run(
        self,
        task_id: str,
        project_id: str,
        repository_id: str,
        candidates: list[IndexCandidate] | None = None,
        *,
        scan_complete: bool = True,
        scan_failed_files: int = 0,
        scan_skipped_files: int = 0,
        discovered_files: int | None = None,
    ) -> bool:
        now = self._now()
        now_dt = datetime.now(timezone.utc)
        expires_at = (now_dt + self.LEASE_TTL).isoformat()
        lease_token = uuid4().hex
        candidates = candidates or []
        try:
            with connection_scope(self.database) as connection:
                connection.execute("BEGIN IMMEDIATE")
                if connection.execute(
                    "SELECT 1 FROM tasks t JOIN repositories r ON r.id = t.repository_id "
                    "WHERE t.id = ? AND r.deletion_requested_at IS NOT NULL",
                    (task_id,),
                ).fetchone():
                    return False
                current = connection.execute(
                    "SELECT * FROM repository_index_runs WHERE task_id = ?", (task_id,)
                ).fetchone()
                if current is not None and current["status"] == "running":
                    try:
                        expiry = datetime.fromisoformat(current["lease_expires_at"])
                        lease_expired = expiry <= now_dt
                    except (TypeError, ValueError):
                        lease_expired = True
                    if not lease_expired:
                        return False
                    connection.execute(
                        """
                        UPDATE repository_index_runs
                        SET status = 'failed', completion_state = 'partial',
                            lease_token = NULL, lease_expires_at = NULL,
                            error = 'Previous indexing worker was interrupted.',
                            updated_at = ?
                        WHERE task_id = ?
                        """,
                        (now, task_id),
                    )
                    current = connection.execute(
                        "SELECT * FROM repository_index_runs WHERE task_id = ?",
                        (task_id,),
                    ).fetchone()

                preserve_progress = bool(
                    current is not None
                    and current["completion_state"] != "complete"
                    # Progress on another repository says nothing about this one.
                    and current["project_id"] == project_id
                    and current["repository_id"] == repository_id
                )
                old_queue: dict[tuple[str, str], sqlite3.Row] = {}
                if preserve_progress:
                    old_queue = {
                        (row["source_path"], row["category"]): row
                        for row in connection.execute(
                            """
                            SELECT source_path, category, content_hash, state
                            FROM repository_index_queue WHERE task_id = ?
                            """,
                            (task_id,),
                        ).fetchall()
                    }

                connection.execute(
                    "DELETE FROM repository_index_queue WHERE task_id = ?", (task_id,)
                )
                discovered = len(candidates) if discovered_files is None else discovered_files
                connection.execute(
                    """
                    INSERT INTO repository_index_runs (
                        task_id, project_id, repository_id, status, completion_state,
                        discovered_files, eligible_files, indexed_files, skipped_files,
                        deferred_files, updated_files, deleted_files, failed_files,
                        project_code_chunks, project_docs_chunks, scan_complete,
                        scan_failed_files, scan_skipped_files, cleanup_complete,
                        lease_token, lease_expires_at, error, started_at, updated_at
                    ) VALUES (?, ?, ?, 'running', 'partial', ?, ?, 0, 0, ?, 0, 0,
                        ?, 0, 0, ?, ?, ?, 0, ?, ?, NULL, ?, ?)
                    ON CONFLICT(task_id) DO UPDATE SET
                        project_id = excluded.project_id,
                        repository_id = excluded.repository_id,
                        status = 'running',
                        completion_state = 'partial',
                        discovered_files = excluded.discovered_files,
                        eligible_files = excluded.eligible_files,
                        indexed_files = 0,
                        skipped_files = 0,
                        deferred_files = excluded.deferred_files,
                        updated_files = 0,
                        deleted_files = 0,
                        failed_files = excluded.failed_files,
                        project_code_chunks = 0,
                        project_docs_chunks = 0,
                        scan_complete = excluded.scan_complete,
                        scan_failed_files = excluded.scan_failed_files,
                        scan_skipped_files = excluded.scan_skipped_files,
                        cleanup_complete = 0,
                        lease_token = excluded.lease_token,
                        lease_expires_at = excluded.lease_expires_at,
                        error = NULL,
                        started_at = excluded.started_at,
                        updated_at = excluded.updated_at
                    """,
                    (
                        task_id,
                        project_id,
                        repository_id,
                        discovered,
                        len(candidates),
                        len(candidates),
                        scan_failed_files,
                        int(scan_complete),
                        scan_failed_files,
                        scan_skipped_files,
                        lease_token,
                        expires_at,
                        now,
                        now,
                    ),
                )
                for candidate in candidates:
                    previous = old_queue.get(
                        (candidate.source_path, candidate.category)
                    )
                    queue_state = (
                        previous["state"]
                        if previous is not None
                        and previous["content_hash"] == candidate.content_hash
                        and previous["state"] in {"indexed", "updated", "skipped"}
                        else "pending"
                    )
                    connection.execute(
                        """
                        INSERT INTO repository_index_queue (
                            task_id, source_path, category, language, content_hash,
                            byte_size, state
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            task_id,
                            candidate.source_path,
                            candidate.category,
                            candidate.language,
                            candidate.content_hash,
                            candidate.byte_size,
                            queue_state,
                        ),
                    )
        except sqlite3.IntegrityError as error:
            if "idx_repository_index_one_active_run" in str(error) or (
                "UNIQUE constraint failed: repository_index_runs.project_id"
                in str(error)
            ):
                return False
            raise
        return True

    def get_lease_token(self, task_id: str) -> str | None:
        with connection_scope(self.database) as connection:
            row = connection.execute(
                "SELECT lease_token FROM repository_index_runs WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        return row["lease_token"] if row else None

    def renew_lease(self, task_id: str, lease_token: str) -> bool:
        now = datetime.now(timezone.utc)
        expires_at = (now + self.LEASE_TTL).isoformat()
        with connection_scope(self.database) as connection:
            cursor = connection.execute(
                """
                UPDATE repository_index_runs
                SET lease_expires_at = ?, updated_at = ?
                WHERE task_id = ? AND status = 'running' AND lease_token = ?
                    AND lease_expires_at > ?
                """,
                (
                    expires_at,
                    now.isoformat(),
                    task_id,
                    lease_token,
                    now.isoformat(),
                ),
            )
        return cursor.rowcount == 1

    def owns_lease(self, task_id: str, lease_token: str) -> bool:
        """Whether this worker may go on, which it may not for a suspended account."""
        now = datetime.now(timezone.utc).isoformat()
        with connection_scope(self.database) as connection:
            row = connection.execute(
                """
                SELECT 1 FROM repository_index_runs
                WHERE task_id = ? AND status = 'running' AND lease_token = ?
                    AND lease_expires_at > ?
                    AND NOT EXISTS (
                        SELECT 1 FROM tasks t JOIN users u ON u.id = t.owner_user_id
                        WHERE t.id = repository_index_runs.task_id
                            AND u.status = 'suspended'
                    )
                """,
                (task_id, lease_token, now),
            ).fetchone()
        return row is not None

    def list_queue(self, task_id: str, state: str | None = None) -> list[IndexQueueState]:
        with connection_scope(self.database) as connection:
            if state is None:
                rows = connection.execute(
                    """
                    SELECT source_path, category, language, content_hash, byte_size, state
                    FROM repository_index_queue WHERE task_id = ?
                    ORDER BY source_path COLLATE NOCASE, category
                    """,
                    (task_id,),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT source_path, category, language, content_hash, byte_size, state
                    FROM repository_index_queue
                    WHERE task_id = ? AND state = ?
                    ORDER BY source_path COLLATE NOCASE, category
                    """,
                    (task_id, state),
                ).fetchall()
        return [IndexQueueState.model_validate(dict(row)) for row in rows]

    def update_candidate(self, task_id: str, candidate: IndexCandidate) -> None:
        with connection_scope(self.database) as connection:
            connection.execute(
                """
                UPDATE repository_index_queue
                SET language = ?, content_hash = ?, byte_size = ?, state = 'pending'
                WHERE task_id = ? AND source_path = ? AND category = ?
                """,
                (
                    candidate.language,
                    candidate.content_hash,
                    candidate.byte_size,
                    task_id,
                    candidate.source_path,
                    candidate.category,
                ),
            )
            connection.execute(
                "UPDATE repository_index_runs SET updated_at = ? WHERE task_id = ?",
                (self._now(), task_id),
            )

    def update_candidate_owned(
        self, task_id: str, lease_token: str, candidate: IndexCandidate
    ) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with connection_scope(self.database) as connection:
            cursor = connection.execute(
                """
                UPDATE repository_index_queue
                SET language = ?, content_hash = ?, byte_size = ?, state = 'pending'
                WHERE task_id = ? AND source_path = ? AND category = ?
                    AND EXISTS (
                        SELECT 1 FROM repository_index_runs
                        WHERE task_id = ? AND status = 'running'
                            AND lease_token = ? AND lease_expires_at > ?
                    )
                """,
                (
                    candidate.language,
                    candidate.content_hash,
                    candidate.byte_size,
                    task_id,
                    candidate.source_path,
                    candidate.category,
                    task_id,
                    lease_token,
                    now,
                ),
            )
            if cursor.rowcount:
                connection.execute(
                    "UPDATE repository_index_runs SET updated_at = ? WHERE task_id = ?",
                    (now, task_id),
                )
        return cursor.rowcount == 1

    def set_queue_state(
        self, task_id: str, source_path: str, category: str, state: str
    ) -> None:
        with connection_scope(self.database) as connection:
            connection.execute(
                """
                UPDATE repository_index_queue SET state = ?
                WHERE task_id = ? AND source_path = ? AND category = ?
                """,
                (state, task_id, source_path, category),
            )
            connection.execute(
                "UPDATE repository_index_runs SET updated_at = ? WHERE task_id = ?",
                (self._now(), task_id),
            )

    def set_queue_state_owned(
        self,
        task_id: str,
        lease_token: str,
        source_path: str,
        category: str,
        state: str,
    ) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with connection_scope(self.database) as connection:
            cursor = connection.execute(
                """
                UPDATE repository_index_queue SET state = ?
                WHERE task_id = ? AND source_path = ? AND category = ?
                    AND EXISTS (
                        SELECT 1 FROM repository_index_runs
                        WHERE task_id = ? AND status = 'running'
                            AND lease_token = ? AND lease_expires_at > ?
                    )
                """,
                (state, task_id, source_path, category, task_id, lease_token, now),
            )
            if cursor.rowcount:
                connection.execute(
                    "UPDATE repository_index_runs SET updated_at = ? WHERE task_id = ?",
                    (now, task_id),
                )
        return cursor.rowcount == 1

    def finish_batch(
        self,
        task_id: str,
        *,
        lease_token: str,
        completion_state: str,
        error: str | None,
        deleted_files: int = 0,
        cleanup_complete: bool = False,
    ) -> None:
        now = self._now()
        with connection_scope(self.database) as connection:
            row = connection.execute(
                "SELECT scan_failed_files, scan_skipped_files, project_id, repository_id "
                "FROM repository_index_runs WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                return
            counts = {
                item["state"]: item["count"]
                for item in connection.execute(
                    """
                    SELECT state, COUNT(*) AS count
                    FROM repository_index_queue WHERE task_id = ? GROUP BY state
                    """,
                    (task_id,),
                ).fetchall()
            }
            chunk_counts = {
                item["category"]: item["count"]
                for item in connection.execute(
                    """
                    SELECT category, SUM(json_array_length(chunk_ids_json)) AS count
                    FROM repository_index_files
                    WHERE project_id = ? AND repository_id = ?
                    GROUP BY category
                    """,
                    (row["project_id"], row["repository_id"]),
                ).fetchall()
            }
            final_state = (
                "failed" if completion_state == "failed" else "succeeded"
            )
            failed = counts.get("failed", 0) + row["scan_failed_files"]
            connection.execute(
                """
                UPDATE repository_index_runs
                SET status = ?, completion_state = ?, eligible_files = ?,
                    indexed_files = ?, skipped_files = ?, deferred_files = ?,
                    updated_files = ?, failed_files = ?,
                    deleted_files = deleted_files + ?,
                    project_code_chunks = ?, project_docs_chunks = ?,
                    cleanup_complete = ?, lease_token = NULL,
                    lease_expires_at = NULL, error = ?, updated_at = ?
                WHERE task_id = ? AND status = 'running' AND lease_token = ?
                """,
                (
                    final_state,
                    completion_state,
                    sum(counts.values()),
                    counts.get("indexed", 0),
                    counts.get("skipped", 0) + row["scan_skipped_files"],
                    counts.get("pending", 0),
                    counts.get("updated", 0),
                    failed,
                    deleted_files,
                    chunk_counts.get("project-code", 0),
                    chunk_counts.get("project-docs", 0),
                    int(cleanup_complete),
                    error,
                    now,
                    task_id,
                    lease_token,
                ),
            )

    def get_run(self, task_id: str) -> IndexRunState | None:
        with connection_scope(self.database) as connection:
            row = connection.execute(
                "SELECT * FROM repository_index_runs WHERE task_id = ?", (task_id,)
            ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["scan_complete"] = bool(data["scan_complete"])
        data["cleanup_complete"] = bool(data["cleanup_complete"])
        return IndexRunState.model_validate(data)

    def list_files(self, project_id: str, repository_id: str) -> list[IndexedFileState]:
        with connection_scope(self.database) as connection:
            rows = connection.execute(
                """
                SELECT * FROM repository_index_files
                WHERE project_id = ? AND repository_id = ?
                """,
                (project_id, repository_id),
            ).fetchall()
        results = []
        for row in rows:
            data = dict(row)
            data["chunk_ids"] = json.loads(data.pop("chunk_ids_json"))
            results.append(IndexedFileState.model_validate(data))
        return results

    def save_file(self, state: IndexedFileState) -> None:
        with connection_scope(self.database) as connection:
            connection.execute(
                """
                INSERT INTO repository_index_files (
                    project_id, repository_id, category, source_path, content_hash,
                    language, chunk_ids_json, indexed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, repository_id, category, source_path)
                DO UPDATE SET content_hash = excluded.content_hash,
                    language = excluded.language,
                    chunk_ids_json = excluded.chunk_ids_json,
                    indexed_at = excluded.indexed_at
                """,
                (
                    state.project_id,
                    state.repository_id,
                    state.category,
                    state.source_path,
                    state.content_hash,
                    state.language,
                    json.dumps(state.chunk_ids),
                    state.indexed_at,
                ),
            )

    def save_file_owned(
        self, task_id: str, lease_token: str, state: IndexedFileState
    ) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with connection_scope(self.database) as connection:
            owner = connection.execute(
                """
                SELECT 1 FROM repository_index_runs
                WHERE task_id = ? AND status = 'running' AND lease_token = ?
                    AND lease_expires_at > ?
                """,
                (task_id, lease_token, now),
            ).fetchone()
            if owner is None:
                return False
            connection.execute(
                """
                INSERT INTO repository_index_files (
                    project_id, repository_id, category, source_path, content_hash,
                    language, chunk_ids_json, indexed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, repository_id, category, source_path)
                DO UPDATE SET content_hash = excluded.content_hash,
                    language = excluded.language,
                    chunk_ids_json = excluded.chunk_ids_json,
                    indexed_at = excluded.indexed_at
                """,
                (
                    state.project_id,
                    state.repository_id,
                    state.category,
                    state.source_path,
                    state.content_hash,
                    state.language,
                    json.dumps(state.chunk_ids),
                    state.indexed_at,
                ),
            )
        return True

    def delete_file(self, state: IndexedFileState) -> None:
        with connection_scope(self.database) as connection:
            connection.execute(
                """
                DELETE FROM repository_index_files
                WHERE project_id = ? AND repository_id = ?
                    AND category = ? AND source_path = ?
                """,
                (
                    state.project_id,
                    state.repository_id,
                    state.category,
                    state.source_path,
                ),
            )
