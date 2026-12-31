from pathlib import Path
from datetime import datetime, timedelta, timezone
import time
from threading import Event, Thread
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import sign_in
from fastapi import FastAPI
from fastapi.testclient import TestClient

from forg_api.agent.models import TaskCreate
from forg_api.agent.orchestrator import AgentOrchestrator
from forg_api.agent.task_manager import TaskManager
from forg_api.api.v1.routes import tasks as task_routes
from forg_api.core.config import Settings
from forg_api.knowledge.pinecone import PineconeKnowledge, _schema, project_identity
from forg_api.repository_indexing.chunking import classify_path, chunk_text
from forg_api.repository_indexing.service import RepositoryIndexingService
from forg_api.repository_inspection import (
    LocalReadOnlyWorkspace,
    RepositoryInspection,
    RepositoryInspectionService,
)
from forg_api.storage.database import Database
from forg_api.storage.database import connection_scope
from forg_api.storage.index_repository import (
    IndexCandidate,
    IndexedFileState,
    RepositoryIndexRepository,
)
from forg_api.storage.task_repository import TaskRepository


class FakeDocuments:
    def __init__(self) -> None:
        self.data: dict[str, dict[str, dict[str, Any]]] = {}
        self.fail_upsert_once = False
        self.fail_delete_once = False
        self.crash_before_upsert_once = False
        self.crash_after_upsert_once = False
        self.crash_after_delete_once = False
        self.upsert_calls: list[tuple[str, list[dict[str, Any]]]] = []
        self.delete_calls: list[tuple[str, list[str]]] = []

    def upsert(self, *, namespace: str, documents: list[dict[str, Any]]) -> object:
        self.upsert_calls.append((namespace, documents))
        if self.crash_before_upsert_once:
            self.crash_before_upsert_once = False
            raise SystemExit("simulated process interruption before upsert")
        if self.fail_upsert_once:
            self.fail_upsert_once = False
            raise RuntimeError("temporary provider failure")
        bucket = self.data.setdefault(namespace, {})
        for document in documents:
            bucket[document["_id"]] = document
        if self.crash_after_upsert_once:
            self.crash_after_upsert_once = False
            raise SystemExit("simulated process interruption after upsert")
        return object()

    def delete(self, *, namespace: str, ids: list[str]) -> object:
        self.delete_calls.append((namespace, ids))
        if self.fail_delete_once:
            self.fail_delete_once = False
            raise RuntimeError("temporary provider failure")
        bucket = self.data.setdefault(namespace, {})
        for document_id in ids:
            bucket.pop(document_id, None)
        if self.crash_after_delete_once:
            self.crash_after_delete_once = False
            raise SystemExit("simulated process interruption after delete")
        return object()


class FakeIndex:
    def __init__(self, documents: FakeDocuments) -> None:
        self.documents = documents


class FakeIndexes:
    def exists(self, name: str) -> bool:
        return True

    def describe(self, name: str) -> dict[str, Any]:
        return {"schema": _schema()}


class FakePineconeClient:
    def __init__(self, documents: FakeDocuments) -> None:
        self.indexes = FakeIndexes()
        self.documents = documents

    def index(self, name: str) -> FakeIndex:
        return FakeIndex(self.documents)


class MemoryWorkspace:
    workspace_name = "sample"
    repository_id = "a" * 32
    enumeration_truncated = False

    def __init__(self, files: dict[str, str]) -> None:
        self.files = files

    def iter_files(self) -> list[str]:
        return list(self.files)

    def read_text(self, relative_path: str, max_bytes: int) -> str | None:
        value = self.files.get(relative_path)
        if value is None or len(value.encode("utf-8")) > max_bytes:
            return None
        return value


@pytest.fixture
def runtime(tmp_path: Path):
    database = Database(str(tmp_path / "index-state.sqlite"))
    database.initialize()
    manager = TaskManager(TaskRepository(database))
    documents = FakeDocuments()
    settings = Settings(
        _env_file=None,
        pinecone_enabled=True,
        pinecone_api_key="fake-key",
        pinecone_index_name="forg-knowledge",
    )
    pinecone = PineconeKnowledge(settings, FakePineconeClient(documents))
    state = RepositoryIndexRepository(database)
    return manager, documents, state, pinecone


def inspection(name: str, repository_id: str) -> RepositoryInspection:
    return RepositoryInspection(
        workspace_name=name,
        repository_id=repository_id,
        detected_languages=[],
        frameworks=[],
        dependency_manifests=[],
        structure=[],
        important_files=[],
        inspected_source_files=[],
        test_files=[],
        test_commands=[],
        file_count=0,
    )


def run_indexer(manager, workspace, pinecone, state, task_id=None):
    task = manager.submit(TaskCreate(description="Index repository"))
    indexer = RepositoryIndexingService(workspace, pinecone, state, owner_id="ada")
    assert indexer.start(task_id or task.id)
    target_task = task_id or task.id
    indexer.run(target_task, inspection(workspace.workspace_name, workspace.repository_id))
    return target_task, indexer.get_status(target_task)


def resume_indexer(task_id, workspace, pinecone, state):
    indexer = RepositoryIndexingService(workspace, pinecone, state, owner_id="ada")
    assert indexer.start(task_id)
    indexer.run(task_id, inspection(workspace.workspace_name, workspace.repository_id))
    return indexer.get_status(task_id)


def expire_lease(state, task_id: str) -> None:
    old_time = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    with connection_scope(state.database) as connection:
        connection.execute(
            "UPDATE repository_index_runs SET lease_expires_at = ? WHERE task_id = ?",
            (old_time, task_id),
        )


def test_chunking_preserves_source_and_line_ranges() -> None:
    source = "def a():\n    return 1\n\n" + ("# long line " * 30) + "\n"
    chunks = chunk_text(source, max_chars=40)
    assert "".join(chunk.content for chunk in chunks) == source
    assert chunks[0].start_line == 1
    assert chunks[0].end_line >= chunks[0].start_line
    assert chunks[-1].end_line == 4
    assert all(chunk.content for chunk in chunks)


def test_classifies_code_and_documentation_only() -> None:
    assert classify_path("src/main.py") == ("project-code", "Python")
    assert classify_path("docs/guide.md") == ("project-docs", "Documentation")
    assert classify_path("apps/api/data/forg.db") is None
    assert classify_path("image.png") is None


def test_egg_info_dist_info_and_python_build_artifacts_are_excluded(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    paths = (
        "forg_api.egg-info/dependency_links.txt",
        "forg_api.egg-info/requires.txt",
        "forg_api.egg-info/SOURCES.txt",
        "forg_api.egg-info/top_level.txt",
        "package.dist-info/METADATA",
        "package.dist-info/RECORD",
        "build/generated_module.py",
        "__pycache__/generated_module.py",
    )
    for relative in paths:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("generated metadata or build output\n", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "real.py").write_text("VALUE = 1\n", encoding="utf-8")

    workspace = LocalReadOnlyWorkspace(root)
    discovered = set(workspace.iter_files())

    assert discovered == {"src/real.py"}


@pytest.mark.parametrize("directory", ["secrets", "Credentials", "private", "KEYS"])
def test_sensitive_directories_are_excluded_at_every_depth(
    tmp_path: Path, directory: str
) -> None:
    root = tmp_path / "repo"
    for relative in (
        f"nested/{directory}/leak.py",
        f"src/{directory}/nested/leak.py",
        "src/keysight/legitimate.py",
    ):
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("VALUE = 1\n", encoding="utf-8")

    discovered = set(LocalReadOnlyWorkspace(root).iter_files())

    assert discovered == {"src/keysight/legitimate.py"}


def test_legacy_queue_schema_migrates_and_preserves_queue_and_manifest(
    tmp_path: Path,
) -> None:
    database = Database(str(tmp_path / "legacy-index.sqlite"))
    database.initialize()
    manager = TaskManager(TaskRepository(database))
    task = manager.submit(TaskCreate(description="Legacy queue"))
    state = RepositoryIndexRepository(database)
    candidate = IndexCandidate(
        source_path="src/legacy.py",
        category="project-code",
        language="Python",
        content_hash="a" * 64,
        byte_size=12,
    )
    assert state.start_run(task.id, "project-" + "a" * 32, "a" * 32, [candidate])
    manifest = IndexedFileState(
        project_id="project-" + "a" * 32,
        repository_id="a" * 32,
        category="project-code",
        source_path="src/legacy.py",
        content_hash="a" * 64,
        language="Python",
        chunk_ids=["forg-existing"],
        indexed_at=datetime.now(timezone.utc).isoformat(),
    )
    state.save_file(manifest)

    with connection_scope(database) as connection:
        queued = connection.execute(
            "SELECT * FROM repository_index_queue WHERE task_id = ?", (task.id,)
        ).fetchone()
        connection.execute("DROP TABLE repository_index_queue")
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
                    state IN ('pending', 'indexed', 'skipped', 'failed')
                ),
                PRIMARY KEY (task_id, source_path, category),
                FOREIGN KEY (task_id) REFERENCES repository_index_runs(task_id)
                    ON DELETE CASCADE
            )
            """
        )
        connection.execute(
            """
            INSERT INTO repository_index_queue
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            tuple(queued),
        )
        connection.execute("DELETE FROM schema_migrations WHERE version = 2")

    database.initialize()
    migrated = state.list_queue(task.id)
    retained_manifest = state.list_files(manifest.project_id, manifest.repository_id)
    assert len(migrated) == 1
    assert migrated[0].source_path == "src/legacy.py"
    assert migrated[0].state == "pending"
    assert retained_manifest[0].chunk_ids == ["forg-existing"]

    # Re-running initialization is a no-op and the rebuilt constraint accepts updated.
    database.initialize()
    with connection_scope(database) as connection:
        connection.execute(
            """
            UPDATE repository_index_queue SET state = 'updated'
            WHERE task_id = ? AND source_path = ?
            """,
            (task.id, "src/legacy.py"),
        )
    assert state.list_queue(task.id)[0].state == "updated"


@pytest.mark.parametrize("identity", ["missing", "malformed", "mismatched"])
def test_indexing_rejects_invalid_saved_repository_identity(runtime, identity: str) -> None:
    manager, documents, state, pinecone = runtime
    workspace = MemoryWorkspace({"src/a.py": "VALUE = 1\n"})
    task = manager.submit(TaskCreate(description="Invalid identity"))
    indexer = RepositoryIndexingService(workspace, pinecone, state, owner_id="ada")
    assert indexer.start(task.id)
    repository_id = {
        "missing": None,
        "malformed": "repo-test",
        "mismatched": "b" * 32,
    }[identity]
    saved = inspection(workspace.workspace_name, repository_id or "")
    if repository_id is None:
        saved = saved.model_copy(update={"repository_id": None})
    indexer.run(task.id, saved)

    result = indexer.get_status(task.id)
    assert result is not None and result.status == "failed"
    assert documents.data == {}


def test_valid_repository_identity_is_accepted(runtime) -> None:
    manager, documents, state, pinecone = runtime
    workspace = MemoryWorkspace({"src/a.py": "VALUE = 1\n"})
    _, result = run_indexer(manager, workspace, pinecone, state)
    assert result is not None and result.status == "complete"
    assert len(documents.data["project-code--ada"]) == 1


def test_indexing_excludes_secrets_binaries_database_and_symlinks(
    tmp_path: Path, runtime
) -> None:
    manager, documents, state, pinecone = runtime
    root = tmp_path / "repo"
    root.mkdir()
    (root / "src").mkdir()
    (root / "docs").mkdir()
    (root / "node_modules").mkdir()
    (root / ".env").write_text("PINECONE_API_KEY=never-index-this\n", encoding="utf-8")
    (root / "src" / "main.py").write_text(
        'API_KEY = "source-secret"\nprint("safe")\n', encoding="utf-8"
    )
    (root / "docs" / "guide.md").write_text("# Guide\nSafe docs.\n", encoding="utf-8")
    (root / "image.py").write_bytes(b"\x00\xff")
    (root / "apps").mkdir()
    (root / "apps" / "api").mkdir()
    (root / "apps" / "api" / "data").mkdir()
    (root / "apps" / "api" / "data" / "forg.db").write_bytes(b"sqlite")
    (root / "node_modules" / "deps.py").write_text("PRIVATE = True", encoding="utf-8")
    outside = tmp_path / "outside.py"
    outside.write_text("OUTSIDE_SECRET = True", encoding="utf-8")
    try:
        (root / "escape.py").symlink_to(outside)
    except (OSError, NotImplementedError):
        pass

    workspace = LocalReadOnlyWorkspace(root)
    task_id, status = run_indexer(manager, workspace, pinecone, state)
    assert status is not None and status.status == "complete", (
        status.model_dump() if status else None
    )
    assert status.indexed_files == 2
    assert set(documents.data) == {"project-code--ada", "project-docs--ada"}
    serialized_docs = repr(documents.data)
    assert "never-index-this" not in serialized_docs
    assert "source-secret" not in serialized_docs
    assert "OUTSIDE_SECRET" not in serialized_docs
    assert "forg.db" not in serialized_docs
    code_document = next(iter(documents.data["project-code--ada"].values()))
    assert code_document["project_id"] == project_identity("ada", workspace.repository_id)
    assert code_document["repository_id"] == workspace.repository_id
    assert code_document["category"] == "project-code"
    assert isinstance(code_document["start_line"], int)
    assert code_document["language"] == "Python"
    assert task_id


def test_deterministic_ids_and_unchanged_files_are_skipped(runtime) -> None:
    manager, documents, state, pinecone = runtime
    workspace = MemoryWorkspace({"src/a.py": "VALUE = 1\n"})
    task_id, first = run_indexer(manager, workspace, pinecone, state)
    first_ids = set(documents.data["project-code--ada"])
    assert first is not None and first.indexed_files == 1

    second = resume_indexer(task_id, workspace, pinecone, state)
    assert second is not None and second.skipped_files == 1
    assert set(documents.data["project-code--ada"]) == first_ids
    assert len(documents.upsert_calls) == 1


def test_changed_file_replaces_chunks_and_removes_stale_ids(runtime) -> None:
    manager, documents, state, pinecone = runtime
    workspace = MemoryWorkspace({"src/a.py": "x = 1\n" * 2_000})
    task_id, _ = run_indexer(manager, workspace, pinecone, state)
    old_ids = set(documents.data["project-code--ada"])
    assert len(old_ids) > 1

    workspace.files["src/a.py"] = "x = 2\n"
    updated = resume_indexer(task_id, workspace, pinecone, state)

    assert updated is not None and updated.updated_files == 1
    assert len(documents.data["project-code--ada"]) == 1
    assert set(documents.data["project-code--ada"]).issubset(old_ids)
    assert any(ids for namespace, ids in documents.delete_calls if namespace == "project-code--ada")


def test_deleted_file_cleanup(runtime) -> None:
    manager, documents, state, pinecone = runtime
    workspace = MemoryWorkspace({"docs/a.md": "# A\n"})
    task_id, _ = run_indexer(manager, workspace, pinecone, state)
    assert documents.data["project-docs--ada"]

    workspace.files.clear()
    result = resume_indexer(task_id, workspace, pinecone, state)
    assert result is not None and result.deleted_files == 1
    assert documents.data["project-docs--ada"] == {}


def test_incomplete_workspace_scan_does_not_delete_existing_records(runtime) -> None:
    manager, documents, state, pinecone = runtime
    workspace = MemoryWorkspace({"src/a.py": "VALUE = 1\n"})
    task_id, _ = run_indexer(manager, workspace, pinecone, state)
    before = dict(documents.data["project-code--ada"])

    workspace.files.clear()
    workspace.enumeration_truncated = True
    result = resume_indexer(task_id, workspace, pinecone, state)

    assert result is not None and result.status == "failed"
    assert documents.data["project-code--ada"] == before


def test_file_count_limit_continues_in_resumable_batches(runtime) -> None:
    manager, documents, state, pinecone = runtime
    workspace = MemoryWorkspace(
        {"src/00.py": "VALUE = 1\n", "src/01.py": "VALUE = 2\n"}
    )
    task_id, _ = run_indexer(manager, workspace, pinecone, state)
    workspace.files.update(
        {f"src/{number:02}.py": "VALUE = 3\n" for number in range(2, 26)}
    )
    workspace.files.pop("src/00.py")

    first = resume_indexer(task_id, workspace, pinecone, state)
    assert first is not None and first.status == "partial"
    assert first.deferred_files == 1
    result = resume_indexer(task_id, workspace, pinecone, state)

    assert result is not None and result.status == "complete"
    assert result.eligible_files == 25
    assert result.indexed_files == 24
    assert result.skipped_files == 1
    assert result.deleted_files == 1
    assert len(documents.data["project-code--ada"]) == 25


def test_byte_limit_continues_in_resumable_batches(runtime) -> None:
    manager, documents, state, pinecone = runtime
    content = "x = 1\n" * 4_200
    workspace = MemoryWorkspace(
        {f"src/{number}.py": content for number in range(3)}
    )
    task_id, first = run_indexer(manager, workspace, pinecone, state)
    assert first is not None and first.status == "partial"
    assert first.indexed_files == 1
    assert first.deferred_files == 2

    second = resume_indexer(task_id, workspace, pinecone, state)
    assert second is not None and second.status == "partial"
    assert second.indexed_files == 2
    assert second.deferred_files == 1
    final = resume_indexer(task_id, workspace, pinecone, state)
    assert final is not None and final.status == "complete"
    assert final.indexed_files == 3
    assert final.deferred_files == 0
    assert final.chunk_counts["project-code"] == len(
        documents.data["project-code--ada"]
    )


def test_interrupted_batch_resumes_from_sqlite_queue(runtime) -> None:
    manager, documents, state, pinecone = runtime
    workspace = MemoryWorkspace(
        {f"src/{number:02}.py": f"VALUE = {number}\n" for number in range(26)}
    )
    task = manager.submit(TaskCreate(description="Interrupted index"))
    first_indexer = RepositoryIndexingService(workspace, pinecone, state, owner_id="ada")
    assert first_indexer.start(task.id)
    first_indexer.run(
        task.id, inspection(workspace.workspace_name, workspace.repository_id)
    )
    first = first_indexer.get_status(task.id)
    assert first is not None and first.status == "partial"
    assert first.deferred_files == 2

    restarted_state = RepositoryIndexRepository(Database(state.database.path))
    restarted_indexer = RepositoryIndexingService(
        workspace, pinecone, restarted_state, owner_id="ada"
    )
    assert restarted_indexer.start(task.id)
    restarted_indexer.run(
        task.id, inspection(workspace.workspace_name, workspace.repository_id)
    )
    result = restarted_indexer.get_status(task.id)
    assert result is not None and result.status == "complete"
    assert result.indexed_files == 26
    assert result.deferred_files == 0
    assert len(documents.data["project-code--ada"]) == 26


@pytest.mark.parametrize(
    "crash_point", ["before_upsert", "after_upsert", "before_manifest", "after_manifest"]
)
def test_provider_and_manifest_crashes_recover_idempotently(
    runtime, crash_point: str
) -> None:
    manager, documents, state, pinecone = runtime
    workspace = MemoryWorkspace({"src/a.py": "VALUE = 1\n"})
    task = manager.submit(TaskCreate(description="Crash recovery"))
    indexer = RepositoryIndexingService(workspace, pinecone, state, owner_id="ada")
    assert indexer.start(task.id)

    original_save = state.save_file_owned
    original_set = state.set_queue_state_owned
    if crash_point == "before_upsert":
        documents.crash_before_upsert_once = True
    elif crash_point == "after_upsert":
        documents.crash_after_upsert_once = True
    elif crash_point == "before_manifest":
        def crash_save(*_args) -> bool:
            raise SystemExit("simulated interruption before manifest commit")

        state.save_file_owned = crash_save  # type: ignore[method-assign]
    else:
        def crash_queue(
            task_id_arg, lease_token, source_path, category, queue_state
        ) -> bool:
            if queue_state in {"indexed", "updated"}:
                raise SystemExit("simulated interruption before queue completion")
            return original_set(
                task_id_arg, lease_token, source_path, category, queue_state
            )

        state.set_queue_state_owned = crash_queue  # type: ignore[method-assign]

    with pytest.raises(SystemExit):
        indexer.run(
            task.id, inspection(workspace.workspace_name, workspace.repository_id)
        )
    state.save_file_owned = original_save  # type: ignore[method-assign]
    state.set_queue_state_owned = original_set  # type: ignore[method-assign]
    interrupted = state.get_run(task.id)
    assert interrupted is not None and interrupted.status == "running"
    assert interrupted.completion_state != "complete"

    # Simulate process death: stop the lease heartbeat and expire the durable lease.
    stop = indexer._lease_stops.get(task.id)
    if stop is not None:
        stop.set()
    expire_lease(state, task.id)
    retry_indexer = RepositoryIndexingService(workspace, pinecone, state, owner_id="ada")
    assert retry_indexer.start(task.id)
    retry_indexer.run(
        task.id, inspection(workspace.workspace_name, workspace.repository_id)
    )
    result = retry_indexer.get_status(task.id)
    assert result is not None and result.status == "complete"
    assert len(documents.data["project-code--ada"]) == 1
    assert len(state.list_files(result.project_id, result.repository_id)) == 1
    if crash_point == "after_manifest":
        assert len(documents.upsert_calls) == 1
    # Keep references alive for clarity; the monkeypatches are per-test objects.
    assert original_save is not None


def test_crash_after_stale_chunk_deletion_is_recoverable(runtime) -> None:
    manager, documents, state, pinecone = runtime
    workspace = MemoryWorkspace({"src/a.py": "x = 1\n" * 2_000})
    task_id, _ = run_indexer(manager, workspace, pinecone, state)
    workspace.files["src/a.py"] = "x = 2\n"
    documents.crash_after_delete_once = True
    indexer = RepositoryIndexingService(workspace, pinecone, state, owner_id="ada")
    assert indexer.start(task_id)

    with pytest.raises(SystemExit):
        indexer.run(
            task_id, inspection(workspace.workspace_name, workspace.repository_id)
        )
    assert state.get_run(task_id).status == "running"
    stop = indexer._lease_stops.get(task_id)
    if stop is not None:
        stop.set()
    expire_lease(state, task_id)

    result = resume_indexer(task_id, workspace, pinecone, state)
    assert result is not None and result.status == "complete"
    assert len(documents.data["project-code--ada"]) == 1


def test_crash_during_removed_file_cleanup_retries_idempotently(runtime) -> None:
    manager, documents, state, pinecone = runtime
    workspace = MemoryWorkspace({"src/a.py": "VALUE = 1\n"})
    task_id, _ = run_indexer(manager, workspace, pinecone, state)
    workspace.files.clear()
    documents.crash_after_delete_once = True
    indexer = RepositoryIndexingService(workspace, pinecone, state, owner_id="ada")
    assert indexer.start(task_id)

    with pytest.raises(SystemExit):
        indexer.run(
            task_id, inspection(workspace.workspace_name, workspace.repository_id)
        )
    stop = indexer._lease_stops.get(task_id)
    if stop is not None:
        stop.set()
    expire_lease(state, task_id)

    result = resume_indexer(task_id, workspace, pinecone, state)
    assert result is not None and result.status == "complete"
    assert result.deleted_files == 1
    assert documents.data["project-code--ada"] == {}


def test_stale_running_batch_can_be_retried_after_worker_interruption(runtime) -> None:
    manager, documents, state, pinecone = runtime
    workspace = MemoryWorkspace({"src/a.py": "VALUE = 1\n"})
    task = manager.submit(TaskCreate(description="Interrupted worker"))
    indexer = RepositoryIndexingService(workspace, pinecone, state, owner_id="ada")
    assert indexer.start(task.id)
    with connection_scope(state.database) as connection:
        old_time = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        connection.execute(
            "UPDATE repository_index_runs SET lease_expires_at = ? WHERE task_id = ?",
            (old_time, task.id),
        )

    assert indexer.start(task.id)
    indexer.run(task.id, inspection(workspace.workspace_name, workspace.repository_id))
    result = indexer.get_status(task.id)
    assert result is not None and result.status == "complete"
    assert len(documents.data["project-code--ada"]) == 1


def test_live_worker_heartbeat_prevents_expired_lease_takeover(runtime) -> None:
    manager, _, state, pinecone = runtime
    state.LEASE_TTL = timedelta(milliseconds=120)
    first_indexer = RepositoryIndexingService(
        MemoryWorkspace({}), pinecone, state, owner_id="ada"
    )
    first_indexer.LEASE_HEARTBEAT_INTERVAL = 0.02
    first = manager.submit(TaskCreate(description="Lease owner"))
    second = manager.submit(TaskCreate(description="Lease contender"))
    assert first_indexer.start(first.id)
    entered = Event()
    release = Event()
    original_status = pinecone.status

    def blocked_status():
        entered.set()
        release.wait(timeout=2)
        return original_status()

    pinecone.status = blocked_status  # type: ignore[method-assign]
    worker = Thread(
        target=first_indexer.run,
        args=(
            first.id,
            inspection(first_indexer.workspace.workspace_name, first_indexer.repository_id),
        ),
    )
    worker.start()
    assert entered.wait(timeout=1)
    time.sleep(0.3)
    second_indexer = RepositoryIndexingService(
        MemoryWorkspace({}), pinecone, state, owner_id="ada"
    )
    assert second_indexer.start(second.id) is False
    release.set()
    worker.join(timeout=2)
    assert not worker.is_alive()


def test_expired_lease_fences_out_previous_worker(runtime) -> None:
    manager, documents, state, pinecone = runtime
    workspace = MemoryWorkspace({"src/a.py": "VALUE = 1\n"})
    task = manager.submit(TaskCreate(description="Lease fencing"))
    old_worker = RepositoryIndexingService(workspace, pinecone, state, owner_id="ada")
    assert old_worker.start(task.id)
    old_stop = old_worker._lease_stops.get(task.id)
    if old_stop is not None:
        old_stop.set()
    expire_lease(state, task.id)

    new_worker = RepositoryIndexingService(workspace, pinecone, state, owner_id="ada")
    assert new_worker.start(task.id)
    old_worker.run(task.id, inspection(workspace.workspace_name, workspace.repository_id))
    assert documents.data == {}
    new_worker.run(task.id, inspection(workspace.workspace_name, workspace.repository_id))
    assert new_worker.get_status(task.id).status == "complete"


def test_partial_failure_is_retryable_without_losing_manifest(runtime) -> None:
    manager, documents, state, pinecone = runtime
    workspace = MemoryWorkspace({"src/a.py": "VALUE = 1\n", "docs/b.md": "# B\n"})
    documents.fail_upsert_once = True
    task_id, first = run_indexer(manager, workspace, pinecone, state)
    assert first is not None and first.status == "failed"
    assert first.failed_files == 1

    retry = resume_indexer(task_id, workspace, pinecone, state)
    assert retry is not None and retry.status == "complete"
    assert len(documents.data["project-code--ada"]) == 1
    assert len(documents.data["project-docs--ada"]) == 1


def test_delete_failure_keeps_state_for_retry(runtime) -> None:
    manager, documents, state, pinecone = runtime
    workspace = MemoryWorkspace({"src/a.py": "x = 1\n" * 2_000})
    task_id, _ = run_indexer(manager, workspace, pinecone, state)
    workspace.files["src/a.py"] = "x = 2\n"
    documents.fail_delete_once = True

    failed = resume_indexer(task_id, workspace, pinecone, state)
    assert failed is not None and failed.status == "failed"

    retried = resume_indexer(task_id, workspace, pinecone, state)
    assert retried is not None and retried.status == "complete"
    assert len(documents.data["project-code--ada"]) == 1


def test_projects_and_namespaces_are_isolated(runtime) -> None:
    manager, documents, state, pinecone = runtime
    first = MemoryWorkspace({"src/a.py": "PROJECT = 'one'\n"})
    _, first_status = run_indexer(manager, first, pinecone, state)
    second = MemoryWorkspace({"docs/b.md": "Project two\n"})
    second.repository_id = "b" * 32
    _, second_status = run_indexer(manager, second, pinecone, state)
    assert first_status is not None and second_status is not None
    assert first_status.project_id != second_status.project_id
    code = next(iter(documents.data["project-code--ada"].values()))
    docs = next(iter(documents.data["project-docs--ada"].values()))
    assert code["project_id"] != docs["project_id"]
    assert documents.data.get("global-memory", {}) == {}


def test_disabled_pinecone_fails_safely(runtime) -> None:
    manager, documents, state, _ = runtime
    workspace = MemoryWorkspace({"src/a.py": "VALUE = 1\n"})
    disabled = PineconeKnowledge(
        Settings(_env_file=None, pinecone_enabled=False, pinecone_api_key="fake-key"),
        FakePineconeClient(documents),
    )
    _, result = run_indexer(manager, workspace, disabled, state)
    assert result is not None and result.status == "failed"
    assert result.failed_files >= 1
    assert documents.data == {}


def test_only_one_active_run_per_repository(runtime) -> None:
    manager, _, state, pinecone = runtime
    workspace = MemoryWorkspace({})
    first = manager.submit(TaskCreate(description="First indexing task"))
    second = manager.submit(TaskCreate(description="Second indexing task"))
    indexer = RepositoryIndexingService(workspace, pinecone, state, owner_id="ada")
    assert indexer.start(first.id) is True
    assert indexer.start(second.id) is False


def test_task_scoped_index_api_start_and_status(runtime) -> None:
    manager, documents, state, pinecone = runtime
    workspace = MemoryWorkspace({"src/a.py": "VALUE = 1\n"})
    inspector = RepositoryInspectionService(workspace)  # type: ignore[arg-type]
    indexer = RepositoryIndexingService(workspace, pinecone, state, owner_id="ada")
    app = FastAPI()
    sign_in(app)
    app.include_router(task_routes.router, prefix="/api/v1/tasks")
    orchestrator = AgentOrchestrator(manager)
    app.dependency_overrides[task_routes.get_orchestrator] = lambda: orchestrator
    app.dependency_overrides[task_routes.get_repository_inspection_service] = lambda: inspector
    app.dependency_overrides[task_routes.get_repository_indexing_service] = lambda: indexer
    app.dependency_overrides[task_routes.get_repository_index_repository] = lambda: state
    app.dependency_overrides[task_routes.verify_task_repository] = lambda: None
    app.dependency_overrides[task_routes.get_workspace_resolver] = lambda: SimpleNamespace(
        owner=lambda task_id: "ada"
    )

    with TestClient(app) as client:
        task = client.post("/api/v1/tasks", json={"description": "Index"}).json()
        manager.save_repository_inspection(
            task["id"], inspection(workspace.workspace_name, workspace.repository_id)
        )
        started = client.post(f"/api/v1/tasks/{task['id']}/repository/index")
        result = client.get(f"/api/v1/tasks/{task['id']}/repository/index")

    assert started.status_code == 202
    assert result.status_code == 200
    assert result.json()["status"] == "complete"
    assert result.json()["indexed_files"] == 1
