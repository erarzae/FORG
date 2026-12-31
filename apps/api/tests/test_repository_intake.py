import asyncio
from contextlib import contextmanager
from io import BytesIO
import os
from pathlib import Path
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import HTTPError
from urllib.request import HTTPSHandler, Request, build_opener
import zipfile
import warnings

import httpx
import pytest
from conftest import sign_in
from fastapi import FastAPI
from fastapi.testclient import TestClient

from forg_api.agent.models import (
    PlanStep,
    TaskCreate,
    TaskPlan,
)
from forg_api.agent.state import TaskStatus
from forg_api.agent.task_manager import TaskManager
from forg_api.api.v1.routes import repositories as repository_routes
from forg_api.execution.models import ExecutionCreate
from forg_api.repositories.github import (
    GitHubIntakeError,
    GitHubPublicClient,
    GitHubRedirectHandler,
    GitHubRateLimitError,
)
from forg_api.repositories.models import (
    RepositorySourceType,
)
from forg_api.repositories.service import RepositoryIntakeError, RepositoryIntakeService
from forg_api.repositories.storage import (
    LocalRepositorySnapshotStorage,
    RepositoryStorageError,
    RepositoryStorageQuotaError,
)
from forg_api.storage.database import Database, connection_scope
from forg_api.storage.execution_repository import ExecutionRepository
from forg_api.storage.repository_repository import (
    RepositoryRepository,
    TaskRepositoryConflictError,
)
from forg_api.storage.task_repository import TaskRepository


def make_zip(files: dict[str, bytes | str], symlink: str | None = None) -> bytes:
    output = BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
        if symlink is not None:
            info = zipfile.ZipInfo(symlink)
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, "target")
    return output.getvalue()


def make_zip64(files: dict[str, bytes | str]) -> bytes:
    output = BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            with archive.open(name, "w", force_zip64=True) as entry:
                entry.write(content if isinstance(content, bytes) else content.encode("utf-8"))
    return output.getvalue()


@contextmanager
def local_http_server(handler):
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    errors: list[BaseException] = []

    def run():
        try:
            connection, _ = server.accept()
            with connection:
                connection.settimeout(2)
                request = b""
                while b"\r\n\r\n" not in request and len(request) < 65536:
                    chunk = connection.recv(4096)
                    if not chunk:
                        break
                    request += chunk
                handler(connection)
        except BaseException as error:
            errors.append(error)
        finally:
            server.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        try:
            connection = socket.create_connection(("127.0.0.1", port), timeout=0.5)
            connection.close()
        except OSError:
            pass
        thread.join(timeout=2)
        if errors:
            raise errors[0]


def make_plan() -> TaskPlan:
    return TaskPlan(
        summary="Plan",
        requirements=["Requirement"],
        repository_facts=[],
        assumptions=[],
        files_likely_affected=[],
        implementation_steps=[PlanStep(order=1, action="Implement")],
        potential_risks=[],
        verification_strategy=["Run tests"],
        clarifying_questions=[],
    )


def create_v4_database(path: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            """
            CREATE TABLE schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY,
                description TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN (
                    'queued', 'analyzing', 'planning', 'executing',
                    'testing', 'completed', 'failed', 'cancelled'
                )),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                error TEXT,
                retrieval_status TEXT,
                plan_json TEXT,
                repository_inspection_json TEXT
            );
            CREATE INDEX idx_tasks_created_at ON tasks (created_at DESC);
            CREATE TABLE repository_index_runs (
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
            );
            CREATE TABLE repository_index_files (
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
            );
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
            );
            CREATE TABLE task_execution_runs (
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
            );
            CREATE UNIQUE INDEX idx_execution_one_active_per_task
            ON task_execution_runs(task_id)
            WHERE state IN (
                'accepted', 'provisioning', 'preparing', 'running',
                'verifying', 'cancelling'
            );
            CREATE UNIQUE INDEX idx_execution_idempotency
            ON task_execution_runs(task_id, idempotency_key)
            WHERE idempotency_key IS NOT NULL;
            CREATE INDEX idx_execution_claimable
            ON task_execution_runs(state, lease_expires_at, updated_at);
            CREATE TABLE task_execution_events (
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
            );
            INSERT INTO schema_migrations(version) VALUES (1), (2), (3), (4);
            INSERT INTO tasks (
                id, description, status, created_at, updated_at, error,
                retrieval_status, plan_json, repository_inspection_json
            ) VALUES (
                'task-v4', 'Existing v4 task', 'planning',
                '2026-01-01T00:00:00+00:00', '2026-01-02T00:00:00+00:00',
                NULL, 'disabled', '{"legacy": true}', NULL
            );
            INSERT INTO repository_index_runs (
                task_id, project_id, repository_id, status, indexed_files,
                started_at, updated_at
            ) VALUES (
                'task-v4', 'project-v4', 'repository-v4', 'succeeded', 3,
                '2026-01-01T00:01:00+00:00', '2026-01-01T00:02:00+00:00'
            );
            INSERT INTO repository_index_files (
                project_id, repository_id, category, source_path,
                content_hash, language, chunk_ids_json, indexed_at
            ) VALUES (
                'project-v4', 'repository-v4', 'project-code', 'src/app.py',
                'hash-v4', 'python', '["chunk-v4"]',
                '2026-01-01T00:02:00+00:00'
            );
            INSERT INTO repository_index_queue (
                task_id, source_path, category, language, content_hash,
                byte_size, state
            ) VALUES (
                'task-v4', 'src/app.py', 'project-code', 'python',
                'hash-v4', 42, 'indexed'
            );
            INSERT INTO task_execution_runs (
                id, task_id, state, plan_digest, repository_ref,
                lease_token, updated_at
            ) VALUES (
                'run-v4', 'task-v4', 'succeeded', 'legacy-plan',
                'legacy-ref', 'legacy-lease',
                '2026-01-01T00:03:00+00:00'
            );
            INSERT INTO task_execution_events (
                execution_id, sequence, event_type, safe_message, created_at
            ) VALUES (
                'run-v4', 1, 'accepted', 'Accepted', '2026-01-01T00:03:00+00:00'
            );
            """
        )
        connection.commit()
    finally:
        connection.close()


def create_v5_database(path: Path) -> None:
    create_v4_database(path)
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            """
            CREATE TABLE repositories (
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
            );
            CREATE INDEX idx_repositories_created ON repositories(created_at DESC, id);
            CREATE INDEX idx_repositories_source
                ON repositories(source_type, owner, name, selected_branch);
            ALTER TABLE tasks ADD COLUMN repository_id TEXT
                REFERENCES repositories(id) ON DELETE RESTRICT;
            ALTER TABLE tasks ADD COLUMN repository_snapshot_digest TEXT;
            CREATE INDEX idx_tasks_repository ON tasks(repository_id);
            ALTER TABLE task_execution_runs ADD COLUMN repository_id TEXT
                REFERENCES repositories(id) ON DELETE RESTRICT;
            ALTER TABLE task_execution_runs ADD COLUMN repository_snapshot_digest TEXT;
            CREATE INDEX idx_execution_repository ON task_execution_runs(repository_id);
            INSERT INTO schema_migrations(version) VALUES (5);
            INSERT INTO repositories (
                id, display_name, source_type, original_source_ref,
                snapshot_digest, storage_ref, validation_status,
                created_at, updated_at
            ) VALUES (
                'repo-v5', 'Existing v5 repository', 'zip', 'upload:v5.zip',
                'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
                'repo-v5', 'validated',
                '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00'
            );
            UPDATE tasks
            SET repository_id = 'repo-v5',
                repository_snapshot_digest = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
            WHERE id = 'task-v4';
            UPDATE task_execution_runs
            SET repository_id = 'repo-v5',
                repository_snapshot_digest = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
            WHERE id = 'run-v4';
            CREATE TRIGGER trg_repository_snapshot_immutable
            BEFORE UPDATE OF source_type, original_source_ref, owner, name,
                selected_branch, commit_sha, snapshot_digest, storage_ref
            ON repositories
            WHEN OLD.validation_status = 'validated'
            AND (
                NEW.source_type IS NOT OLD.source_type
                OR NEW.snapshot_digest IS NOT OLD.snapshot_digest
                OR NEW.storage_ref IS NOT OLD.storage_ref
            )
            BEGIN
                SELECT RAISE(ABORT, 'validated repository snapshots are immutable');
            END;
            CREATE TRIGGER trg_validated_repository_state_immutable
            BEFORE UPDATE OF validation_status ON repositories
            WHEN OLD.validation_status = 'validated'
                AND NEW.validation_status <> 'validated'
            BEGIN
                SELECT RAISE(ABORT, 'validated repository state is immutable');
            END;
            CREATE TRIGGER trg_validated_repository_delete_protected
            BEFORE DELETE ON repositories
            WHEN OLD.validation_status = 'validated'
            BEGIN
                SELECT RAISE(ABORT, 'validated repository snapshots cannot be deleted');
            END;
            """
        )
        connection.commit()
    finally:
        connection.close()


def make_storage(tmp_path: Path, **overrides) -> LocalRepositorySnapshotStorage:
    options = {
        "application_source_root": tmp_path / "app-source",
        "workspace_root": tmp_path / "configured-workspace",
        "max_upload_bytes": 1024 * 1024,
        "max_extracted_bytes": 1024 * 1024,
        "max_files": 100,
        "max_compression_ratio": 100,
    }
    options.update(overrides)
    return LocalRepositorySnapshotStorage(tmp_path / "isolated-storage", **options)


@pytest.fixture
def runtime(tmp_path):
    database = Database(str(tmp_path / "forg.db"))
    database.initialize()
    tasks = TaskManager(TaskRepository(database))
    task = tasks.submit(TaskCreate(description="Use repository snapshot"))
    repository = RepositoryRepository(database)
    storage = make_storage(tmp_path)
    github = GitHubPublicClient()
    intake = RepositoryIntakeService(repository, storage, github)
    return database, task, repository, storage, intake


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ("octo/example", ("octo", "example")),
        ("https://github.com/octo/example", ("octo", "example")),
        ("https://github.com/octo/example.git", ("octo", "example")),
    ],
)
def test_github_reference_parsing(reference, expected):
    assert GitHubPublicClient.parse_reference(reference) == expected


@pytest.mark.parametrize(
    "reference",
    [
        "git@github.com:octo/example.git",
        "https://gitlab.com/octo/example",
        "http://github.com/octo/example",
        "https://user@github.com/octo/example",
        "https://github.com/octo/example/tree/main",
        "octo/example?token=unsafe",
        "../example",
    ],
)
def test_github_rejects_malformed_and_unsupported_references(reference):
    with pytest.raises(GitHubIntakeError):
        GitHubPublicClient.parse_reference(reference)


@pytest.mark.parametrize(
    "location",
    [
        "https://codeload.github.com/o/r/zip/sha",
        "https://codeload.github.com:443/o/r/zip/sha",
        "https://api.github.com/repos/o/r/zipball/sha",
    ],
)
def test_github_redirect_accepts_approved_https_hosts(location):
    request = GitHubRedirectHandler().redirect_request(
        Request("https://api.github.com/start"), None, 302, "Found", {}, location
    )
    assert request.full_url == location


@pytest.mark.parametrize(
    "location",
    [
        "http://codeload.github.com/o/r/zip/sha",
        "https://evil.example/archive.zip",
        "https://codeload.github.com.evil.example/archive.zip",
        "https://codeload.github.com:444/archive.zip",
        "https://user@codeload.github.com/archive.zip",
        "https://user:password@codeload.github.com/archive.zip",
    ],
)
def test_github_redirect_rejects_downgrade_and_unapproved_targets(location):
    with pytest.raises(GitHubIntakeError) as caught:
        GitHubRedirectHandler().redirect_request(
            Request("https://api.github.com/start"), None, 302, "Found", {}, location
        )
    assert caught.value.code == "github_unsafe_redirect"


@pytest.mark.parametrize(
    ("status", "headers", "body"),
    [
        (403, {"X-RateLimit-Remaining": "0"}, b""),
        (429, {}, b""),
        (403, {"Retry-After": "60"}, b""),
        (
            403,
            {},
            b'{"message": "You have exceeded a secondary rate limit. Please wait."}',
        ),
    ],
)
def test_github_http_rate_limits_map_to_rate_limit_error(status, headers, body):
    class FailingOpener:
        def open(self, request, timeout):
            message = Message()
            for key, value in headers.items():
                message[key] = value
            raise HTTPError(request.full_url, status, "rate limit", message, BytesIO(body))

    client = GitHubPublicClient()
    client._opener = FailingOpener()
    with pytest.raises(GitHubRateLimitError):
        client._bytes("https://api.github.com/rate-limited", 1024)


@pytest.mark.parametrize(
    "location",
    [
        "http://127.0.0.1/downgrade",
        "https://evil.example/archive.zip",
    ],
)
def test_github_redirect_validation_runs_through_actual_opener(location):
    def redirect(connection):
        connection.sendall(
            b"HTTP/1.1 302 Found\r\n"
            + f"Location: {location}\r\n".encode("ascii")
            + b"Content-Length: 0\r\nConnection: close\r\n\r\n"
        )

    with local_http_server(redirect) as port:
        client = GitHubPublicClient(timeout_seconds=2.0)
        with pytest.raises(GitHubIntakeError) as caught:
            client._bytes(f"http://127.0.0.1:{port}/start", 1024)
    assert caught.value.code == "github_unsafe_redirect"


def test_github_approved_redirect_is_followed_through_actual_opener():
    def redirect(connection):
        connection.sendall(
            b"HTTP/1.1 302 Found\r\n"
            b"Location: https://codeload.github.com/octo/example/zip/abc\r\n"
            b"Content-Length: 0\r\nConnection: close\r\n\r\n"
        )

    requested: list[str] = []

    class FakeHTTPSHandler(HTTPSHandler):
        def https_open(self, request):
            requested.append(request.full_url)

            class Response:
                code = 200
                msg = "OK"
                headers = {"Content-Length": "4"}
                fp = None

                def info(self):
                    return Message()

                def __enter__(self):
                    return self

                def __exit__(self, *_):
                    return False

                def read1(self, size):
                    if not getattr(self, "_sent", False):
                        self._sent = True
                        return b"data"
                    return b""

            return Response()

    with local_http_server(redirect) as port:
        client = GitHubPublicClient(timeout_seconds=2.0)
        client._opener = build_opener(GitHubRedirectHandler(), FakeHTTPSHandler())
        assert client._bytes(f"http://127.0.0.1:{port}/start", 1024) == b"data"
    assert requested == ["https://codeload.github.com/octo/example/zip/abc"]


def test_github_archive_download_size_is_bounded_without_content_length():
    class Response:
        headers = {}
        fp = None

        def __init__(self):
            self.done = False

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self, size):
            if self.done:
                return b""
            self.done = True
            return b"x" * size

    class Opener:
        def open(self, request, timeout):
            return Response()

    client = GitHubPublicClient()
    client._opener = Opener()
    with pytest.raises(GitHubIntakeError) as caught:
        client._bytes("https://api.github.com/archive", 100)
    assert caught.value.code == "github_archive_too_large"


def test_github_total_deadline_rejects_slow_response(monkeypatch):
    class Response:
        headers = {}
        fp = None

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self, size):
            return b"x"

    class Opener:
        def open(self, request, timeout):
            return Response()

    clock = iter([0.0, 1.0, 2.0, 20.0])
    monkeypatch.setattr("forg_api.repositories.github.time.monotonic", lambda: next(clock))
    client = GitHubPublicClient(timeout_seconds=10.0)
    client._opener = Opener()
    with pytest.raises(GitHubIntakeError) as caught:
        client._bytes("https://api.github.com/archive", 100)
    assert caught.value.code == "github_timeout"
    assert caught.value.status_code == 504


def test_github_total_deadline_interrupts_slow_drip_http_response():
    stop = threading.Event()

    def slow_drip(connection):
        connection.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n"
            b"Connection: close\r\n\r\n"
        )
        while not stop.wait(0.01):
            try:
                connection.sendall(b"x")
            except OSError:
                break

    with local_http_server(slow_drip) as port:
        client = GitHubPublicClient(timeout_seconds=0.25)
        started = time.monotonic()
        try:
            with pytest.raises(GitHubIntakeError) as caught:
                client._bytes(f"http://127.0.0.1:{port}/archive", 100_000)
        finally:
            stop.set()
        elapsed = time.monotonic() - started
    assert caught.value.code == "github_timeout"
    assert caught.value.status_code == 504
    assert elapsed < 2.0


def test_github_total_deadline_interrupts_slow_drip_response_headers():
    def slow_headers(connection):
        connection.sendall(b"HTTP/1.1 200 OK\r\n")
        time.sleep(0.5)

    with local_http_server(slow_headers) as port:
        client = GitHubPublicClient(timeout_seconds=0.2)
        started = time.monotonic()
        try:
            with pytest.raises(GitHubIntakeError) as caught:
                client._bytes(f"http://127.0.0.1:{port}/archive", 1024)
        finally:
            pass
        elapsed = time.monotonic() - started
    assert caught.value.code == "github_timeout"
    assert caught.value.status_code == 504
    assert elapsed < 1.0


def test_github_total_deadline_interrupts_slow_drip_403_body():
    def slow_403_body(connection):
        connection.sendall(
            b"HTTP/1.1 403 Forbidden\r\n"
            b"Content-Length: 20\r\n"
            b"Connection: close\r\n\r\n"
        )
        time.sleep(0.5)

    with local_http_server(slow_403_body) as port:
        client = GitHubPublicClient(timeout_seconds=0.2)
        started = time.monotonic()
        try:
            with pytest.raises(GitHubIntakeError) as caught:
                client._bytes(f"http://127.0.0.1:{port}/archive", 1024)
        finally:
            pass
        elapsed = time.monotonic() - started
    assert caught.value.code == "github_timeout"
    assert caught.value.status_code == 504
    assert elapsed < 1.0


def test_github_non_rate_limit_403_is_request_failure():
    class FailingOpener:
        def open(self, request, timeout):
            raise HTTPError(
                request.full_url,
                403,
                "forbidden",
                Message(),
                BytesIO(),
            )

    client = GitHubPublicClient()
    client._opener = FailingOpener()
    with pytest.raises(GitHubIntakeError) as caught:
        client._bytes("https://api.github.com/forbidden", 1024)
    assert caught.value.code == "github_request_failed"


@pytest.mark.parametrize("size", [0, 33, 200_000])
def test_responses_with_a_length_are_read_over_a_real_connection(size):
    """The connection is closed once the stated length has arrived."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(size))
            self.end_headers()
            self.wfile.write(b"x" * size)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/"
        assert GitHubPublicClient()._bytes(url, 1_000_000) == b"x" * size
        if size:
            with pytest.raises(GitHubIntakeError) as caught:
                GitHubPublicClient()._bytes(url, size - 1)
            assert caught.value.code == "github_archive_too_large"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


class FakeGitHub(GitHubPublicClient):
    def __init__(self, archive: bytes, *, fail: Exception | None = None):
        self.archive = archive
        self.fail = fail
        self.timeout_seconds = 1.0
        self.calls: list[str] = []

    def _json(self, url):
        self.calls.append(url)
        if self.fail:
            raise self.fail
        if url.endswith("/repos/octo/example"):
            return {"private": False, "default_branch": "trunk"}
        return {"commit": {"sha": "a" * 40}}

    def _bytes(self, url, maximum, accept="application/vnd.github+json"):
        self.calls.append(url)
        if self.fail:
            raise self.fail
        assert url.endswith("/zipball/" + "a" * 40)
        return self.archive


def test_github_resolves_branch_to_exact_commit_and_stores_snapshot(runtime):
    _, _, repository, storage, _ = runtime
    github = FakeGitHub(make_zip({"repo-root/README.md": "hello"}))
    intake = RepositoryIntakeService(repository, storage, github)
    record = intake.register_github("https://github.com/octo/example", "trunk")
    assert record.source_type is RepositorySourceType.GITHUB
    assert record.owner == "octo"
    assert record.name == "example"
    assert record.selected_branch == "trunk"
    assert record.commit_sha == "a" * 40
    assert (
        storage.snapshot_path(record.storage_ref, record.snapshot_digest)
        .joinpath("repo-root", "README.md")
        .read_text()
        == "hello"
    )
    assert github.calls[-1].endswith("/zipball/" + "a" * 40)


def test_github_default_branch_is_resolved(runtime):
    _, _, repository, storage, _ = runtime
    intake = RepositoryIntakeService(
        repository, storage, FakeGitHub(make_zip({"README.md": "hi"}))
    )
    record = intake.register_github("octo/example")
    assert record.selected_branch == "trunk"


def test_github_invalid_branch_is_reported_safely(runtime):
    _, _, repository, storage, _ = runtime

    class InvalidBranchGitHub(FakeGitHub):
        def _json(self, url):
            if "/branches/" in url:
                raise GitHubIntakeError(
                    "github_not_found", "GitHub repository or branch was not found.", 404
                )
            return super()._json(url)

    intake = RepositoryIntakeService(
        repository,
        storage,
        InvalidBranchGitHub(make_zip({"README.md": "hi"})),
    )
    with pytest.raises(RepositoryIntakeError) as caught:
        intake.register_github("octo/example", "missing")
    assert caught.value.status_code == 404


@pytest.mark.parametrize(
    "error",
    [
        GitHubRateLimitError(),
        GitHubIntakeError("github_not_found", "GitHub repository or branch was not found.", 404),
        GitHubIntakeError("github_network_error", "GitHub could not be reached.", 503),
    ],
)
def test_github_failures_are_mapped_safely(runtime, error):
    _, _, repository, storage, _ = runtime
    intake = RepositoryIntakeService(
        repository, storage, FakeGitHub(make_zip({"README.md": "hi"}), fail=error)
    )
    with pytest.raises(RepositoryIntakeError) as caught:
        intake.register_github("octo/example")
    assert caught.value.code == error.code
    assert "token" not in str(caught.value).lower()


def test_valid_zip_intake_persists_record_and_digest(runtime):
    _, _, repository, storage, intake = runtime
    record = intake.register_zip(
        make_zip({"sample/README.md": "hello"}), "sample.zip", "Sample"
    )
    loaded = repository.get(record.id)
    assert loaded == record
    assert loaded.validation_status.value == "validated"
    assert loaded.storage_ref == record.id
    assert (
        storage.snapshot_path(record.storage_ref, record.snapshot_digest)
        .joinpath("sample", "README.md")
        .read_text()
        == "hello"
    )


def test_snapshot_digest_is_deterministic_independent_of_zip_entry_order(tmp_path):
    storage = make_storage(tmp_path)
    first_digest, _ = storage.store_zip_snapshot(
        "1" * 32, make_zip({"repo/a.txt": "a", "repo/b.txt": "b"})
    )
    second_digest, _ = storage.store_zip_snapshot(
        "2" * 32, make_zip({"repo/b.txt": "b", "repo/a.txt": "a"})
    )
    assert first_digest == second_digest


@pytest.mark.parametrize(
    "path",
    ["../outside.txt", "/absolute.txt", "C:/drive.txt", "repo/../../outside.txt"],
)
def test_zip_rejects_traversal_and_absolute_paths(tmp_path, path):
    with pytest.raises(RepositoryStorageError):
        make_storage(tmp_path).store_zip_snapshot("3" * 32, make_zip({path: "bad"}))
    assert not (tmp_path / "outside.txt").exists()


@pytest.mark.parametrize(
    "path", [r"\\server\share.txt", r"..\outside.txt", "//server/share.txt"]
)
def test_zip_rejects_unc_and_windows_separator_paths(tmp_path, path):
    with pytest.raises(RepositoryStorageError):
        make_storage(tmp_path).store_zip_snapshot("9" * 32, make_zip({path: "bad"}))


def test_zip_percent_encoded_traversal_remains_a_safe_literal_filename(tmp_path):
    storage = make_storage(tmp_path)
    digest, storage_ref = storage.store_zip_snapshot(
        "a" * 32, make_zip({"%2e%2e/inside.txt": "safe"})
    )
    assert (
        storage.snapshot_path(storage_ref, digest)
        .joinpath("%2e%2e", "inside.txt")
        .exists()
    )
    assert not (tmp_path / "inside.txt").exists()


@pytest.mark.parametrize(
    "name",
    ["CON", "repo/trailing. ", "repo/colon:name", "repo/line\nbreak"],
)
def test_zip_rejects_unusual_unsafe_names(tmp_path, name):
    with pytest.raises(RepositoryStorageError, match="unsafe path"):
        make_storage(tmp_path).store_zip_snapshot(
            "a1" * 16, make_zip({"repo/safe.txt": "safe", name: "bad"})
        )


def test_zip_does_not_strip_unsafe_common_root_prefix(tmp_path):
    output = BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        root = zipfile.ZipInfo("../")
        root.external_attr = (stat.S_IFDIR | 0o755) << 16
        archive.writestr(root, b"")
        archive.writestr("../outside.txt", "bad")
    with pytest.raises(RepositoryStorageError, match="unsafe path"):
        make_storage(tmp_path).store_zip_snapshot("a2" * 16, output.getvalue())
    assert not (tmp_path / "outside.txt").exists()


def test_zip_rejects_symlinks(tmp_path):
    with pytest.raises(RepositoryStorageError, match="symlink"):
        make_storage(tmp_path).store_zip_snapshot(
            "4" * 32, make_zip({"repo/README.md": "ok"}, "repo/link")
        )
    assert not list((tmp_path / "isolated-storage").glob(".staging-*"))


def test_zip_rejects_directory_mode_without_directory_name(tmp_path):
    output = BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        info = zipfile.ZipInfo("repo/not-a-dir")
        info.create_system = 3
        info.external_attr = (stat.S_IFDIR | 0o755) << 16
        archive.writestr(info, b"")
    with pytest.raises(RepositoryStorageError, match="directory mode"):
        make_storage(tmp_path).store_zip_snapshot("b" * 32, output.getvalue())


def test_zip_rejects_local_central_metadata_mismatch(tmp_path):
    data = bytearray(make_zip({"a.txt": "content"}))
    central = data.index(b"PK\x01\x02")
    struct.pack_into("<I", data, central + 24, 1000)
    with pytest.raises(RepositoryStorageError, match="local and central"):
        make_storage(tmp_path).store_zip_snapshot("c" * 32, bytes(data))


def test_zip_rejects_local_central_filename_mismatch(tmp_path):
    data = bytearray(make_zip({"a.txt": "content"}))
    data[30] = ord("b")
    with pytest.raises(RepositoryStorageError, match="filenames do not match"):
        make_storage(tmp_path).store_zip_snapshot("c1" * 16, bytes(data))


def test_zip_rejects_local_central_compression_mismatch(tmp_path):
    data = bytearray(make_zip({"a.txt": "content"}))
    struct.pack_into("<H", data, 8, zipfile.ZIP_STORED)
    with pytest.raises(RepositoryStorageError, match="headers do not match"):
        make_storage(tmp_path).store_zip_snapshot("c2" * 16, bytes(data))


def test_zip_rejects_directory_entry_with_file_data(tmp_path):
    output = BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        info = zipfile.ZipInfo("repo/")
        info.external_attr = (stat.S_IFDIR | 0o755) << 16
        archive.writestr(info, b"unexpected")
    with pytest.raises(RepositoryStorageError, match="cannot contain file data"):
        make_storage(tmp_path).store_zip_snapshot("c3" * 16, output.getvalue())


def test_zip_rejects_file_mode_on_directory_name(tmp_path):
    output = BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        info = zipfile.ZipInfo("repo/")
        info.create_system = 3
        info.external_attr = (stat.S_IFREG | 0o644) << 16
        archive.writestr(info, b"")
    with pytest.raises(RepositoryStorageError, match="file mode"):
        make_storage(tmp_path).store_zip_snapshot("c4" * 16, output.getvalue())


def test_zip_rejects_malformed_local_headers_and_non_zip_input(tmp_path):
    storage = make_storage(tmp_path)
    original = make_zip({"a.txt": "content"})

    bad_signature = bytearray(original)
    bad_signature[:4] = b"XXXX"
    with pytest.raises(RepositoryStorageError, match="signature"):
        storage.store_zip_snapshot("d1" * 16, bytes(bad_signature))

    bad_crc = bytearray(original)
    struct.pack_into("<I", bad_crc, 14, 0xDEADBEEF)
    with pytest.raises(RepositoryStorageError, match="CRC"):
        storage.store_zip_snapshot("d2" * 16, bytes(bad_crc))

    bad_size = bytearray(original)
    struct.pack_into("<I", bad_size, 22, 999)
    with pytest.raises(RepositoryStorageError, match="sizes do not match"):
        storage.store_zip_snapshot("d3" * 16, bytes(bad_size))

    truncated = bytearray(original)
    struct.pack_into("<H", truncated, 26, 0xFFFF)
    with pytest.raises(RepositoryStorageError, match="truncated"):
        storage.store_zip_snapshot("d4" * 16, bytes(truncated))

    with pytest.raises(RepositoryStorageError, match="valid ZIP"):
        storage.store_zip_snapshot("d5" * 16, b"not a zip archive")


def test_zip_rejects_encrypted_entries(tmp_path):
    data = bytearray(make_zip({"repo/secret.txt": "content"}))
    data[6] |= 0x1
    central = data.index(b"PK\x01\x02")
    data[central + 8] |= 0x1
    with pytest.raises(RepositoryStorageError, match="Encrypted"):
        make_storage(tmp_path).store_zip_snapshot("d6" * 16, bytes(data))


def test_zip_rejects_duplicate_and_case_conflicting_paths(tmp_path):
    duplicate = BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with zipfile.ZipFile(duplicate, "w") as archive:
            archive.writestr("repo/a.txt", "first")
            archive.writestr("repo/a.txt", "second")
    with pytest.raises(RepositoryStorageError, match="duplicate paths"):
        make_storage(tmp_path / "duplicate").store_zip_snapshot(
            "d7" * 16, duplicate.getvalue()
        )

    case_conflict = make_zip({"repo/A.txt": "first", "repo/a.txt": "second"})
    with pytest.raises(RepositoryStorageError, match="duplicate paths"):
        make_storage(tmp_path / "case").store_zip_snapshot(
            "d8" * 16, case_conflict
        )


def test_zip_rejects_file_directory_case_conflict(tmp_path):
    output = BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("a", "file")
        archive.writestr("a/b", "nested")
    with pytest.raises(RepositoryStorageError, match="conflicting case-insensitive paths"):
        make_storage(tmp_path).store_zip_snapshot("d9" * 16, output.getvalue())


def test_zip64_archive_is_accepted_and_verified(tmp_path):
    storage = make_storage(tmp_path)
    digest, storage_ref = storage.store_zip_snapshot(
        "d9" * 16, make_zip64({"repo/README.md": "zip64 content"})
    )
    assert (
        storage.snapshot_path(storage_ref, digest) / "repo" / "README.md"
    ).read_text() == "zip64 content"


def test_zip64_missing_local_extra_is_rejected(tmp_path):
    data = bytearray(make_zip64({"repo/README.md": "zip64 content"}))
    assert 0xFFFFFFFF in struct.unpack_from("<II", data, 18)
    filename_length, _extra_length = struct.unpack_from("<HH", data, 26)
    extra_start = 30 + filename_length
    assert struct.unpack_from("<HH", data, extra_start)[0] == 0x0001
    struct.pack_into("<H", data, extra_start, 0x9999)
    with pytest.raises(RepositoryStorageError, match="ZIP64 local header sizes"):
        make_storage(tmp_path).store_zip_snapshot("da" * 16, bytes(data))


def test_zip_with_prepended_data_and_zip64_eocd_is_accepted(tmp_path):
    output = BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("a.txt", "x")
    original = output.getvalue()
    eocd = original.rindex(b"PK\x05\x06")
    prefix = original[:eocd]
    classic = original[eocd:]
    _disk, _cdisk, _edisk, entries, central_size, central_offset, _comment = (
        struct.unpack_from("<HHHHIIH", original, eocd + 4)
    )
    record = struct.pack(
        "<4sQ2H2I4Q",
        b"PK\x06\x06",
        44,
        45,
        45,
        0,
        0,
        entries,
        entries,
        central_size,
        central_offset,
    )
    locator = struct.pack("<4sIQI", b"PK\x06\x07", 0, len(prefix), 1)
    data = b"PREFIX" + prefix + record + locator + classic

    storage = make_storage(tmp_path)
    digest, storage_ref = storage.store_zip_snapshot("dd" * 16, data)
    assert (
        storage.snapshot_path(storage_ref, digest) / "a.txt"
    ).read_text() == "x"


def test_zip_rejects_implicit_directory_exhaustion_before_extraction(
    tmp_path, monkeypatch
):
    output = BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for index in range(100):
            path = f"f{index:03d}/" + "/".join(["d"] * 19) + "/file.txt"
            archive.writestr(path, "x")
    data = output.getvalue()

    storage = make_storage(tmp_path, max_files=100, max_extracted_bytes=1024 * 1024)
    original_mkdir = Path.mkdir

    def fail_parent_mkdir(self, *args, **kwargs):
        if kwargs.get("parents"):
            raise AssertionError(
                "parent mkdir called before entry-count validation"
            )
        return original_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", fail_parent_mkdir)
    with pytest.raises(RepositoryStorageError, match="entry-count limit"):
        storage.store_zip_snapshot("de" * 16, data)


@pytest.mark.parametrize("mutation", ["entries", "central_size"])
def test_zip_resource_limits_reject_central_directory_before_parsing(
    tmp_path, monkeypatch, mutation
):
    data = bytearray(make_zip({"repo/a.txt": "a", "repo/b.txt": "b"}))
    eocd = data.rindex(b"PK\x05\x06")
    if mutation == "entries":
        struct.pack_into("<HH", data, eocd + 8, 50_000, 50_000)
        message = "too many entries"
    else:
        struct.pack_into("<I", data, eocd + 12, 9_000_000)
        message = "central directory exceeds"

    def fail_if_parsed(*args, **kwargs):
        raise AssertionError("ZipFile parsed central directory after preflight rejection")

    monkeypatch.setattr(
        "forg_api.repositories.storage.zipfile.ZipFile", fail_if_parsed
    )
    with pytest.raises(RepositoryStorageError, match=message):
        make_storage(tmp_path).store_zip_snapshot("db" * 16, bytes(data))


def test_zip_central_directory_size_limit_rejects_before_parsing(tmp_path, monkeypatch):
    data = make_zip(
        {
            "repo/first-long-name.txt": "a",
            "repo/second-long-name.txt": "b",
        }
    )

    def fail_if_parsed(*args, **kwargs):
        raise AssertionError("ZipFile parsed central directory after preflight rejection")

    monkeypatch.setattr(
        "forg_api.repositories.storage.zipfile.ZipFile", fail_if_parsed
    )
    with pytest.raises(RepositoryStorageError, match="central directory exceeds"):
        make_storage(tmp_path, max_central_directory_bytes=60).store_zip_snapshot(
            "dc" * 16, data
        )


def test_zip64_locator_override_is_bounded_even_with_non_sentinel_eocd(
    tmp_path, monkeypatch
):
    output = BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("a.txt", "x" * 100)
    original = output.getvalue()
    eocd = original.rindex(b"PK\x05\x06")
    prefix = original[:eocd]
    classic_eocd = original[eocd:]
    record_offset = len(prefix)
    zipped64_record = struct.pack(
        "<4sQ2H2I4Q",
        b"PK\x06\x06",
        44,
        45,
        45,
        0,
        0,
        1,
        1,
        100,
        record_offset - 100,
    )
    locator = struct.pack("<4sIQI", b"PK\x06\x07", 0, record_offset, 1)
    data = prefix + zipped64_record + locator + classic_eocd

    def fail_if_parsed(*args, **kwargs):
        raise AssertionError("ZipFile parsed central directory after preflight rejection")

    monkeypatch.setattr(
        "forg_api.repositories.storage.zipfile.ZipFile", fail_if_parsed
    )
    with pytest.raises(RepositoryStorageError, match="central directory exceeds"):
        make_storage(tmp_path, max_central_directory_bytes=60).store_zip_snapshot(
            "dd" * 16, data
        )


def test_zip_with_prepended_data_is_accepted(tmp_path):
    storage = make_storage(tmp_path)
    digest, storage_ref = storage.store_zip_snapshot(
        "de" * 16, b"self-extracting-prefix" + make_zip({"repo/README.md": "safe"})
    )
    assert (
        storage.snapshot_path(storage_ref, digest) / "repo" / "README.md"
    ).read_text() == "safe"


def test_zip_accepts_data_descriptor_streaming_archive(tmp_path):
    class UnseekableOutput:
        def __init__(self):
            self.data = bytearray()

        def write(self, value):
            self.data.extend(value)
            return len(value)

        def flush(self):
            return None

        def tell(self):
            raise OSError("unseekable")

        def seek(self, *_):
            raise OSError("unseekable")

    output = UnseekableOutput()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("repo/README.md", "streamed content")
    storage = make_storage(tmp_path)
    digest, storage_ref = storage.store_zip_snapshot(
        "c5" * 16, bytes(output.data)
    )
    assert (
        storage.snapshot_path(storage_ref, digest) / "repo" / "README.md"
    ).read_text() == "streamed content"


def test_zip_rejects_mismatched_data_descriptor(tmp_path):
    class UnseekableOutput:
        def __init__(self):
            self.data = bytearray()

        def write(self, value):
            self.data.extend(value)
            return len(value)

        def flush(self):
            return None

        def tell(self):
            raise OSError("unseekable")

        def seek(self, *_):
            raise OSError("unseekable")

    output = UnseekableOutput()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("README.md", "streamed content")
    data = bytearray(output.data)
    central = data.rindex(b"PK\x01\x02")
    data[central - 12] ^= 0xFF
    with pytest.raises(RepositoryStorageError, match="data descriptor"):
        make_storage(tmp_path).store_zip_snapshot("c6" * 16, bytes(data))


def test_failed_extraction_does_not_register_or_leave_staging_files(runtime):
    _, _, repository, storage, intake = runtime
    with pytest.raises(RepositoryIntakeError):
        intake.register_zip(make_zip({"../bad.txt": "x"}), "bad.zip")
    assert repository.list()[1] == 0
    assert not list(storage.root.glob(".staging-*"))
    assert not list(storage.root.glob(".*.lock"))


def test_failed_persistence_compensates_unregistered_snapshot(runtime, monkeypatch):
    _, _, repository, storage, intake = runtime

    def fail_create(record):
        raise RuntimeError("simulated persistence failure")

    monkeypatch.setattr(repository, "create", fail_create)
    with pytest.raises(RuntimeError, match="persistence failure"):
        intake.register_zip(make_zip({"README.md": "safe"}), "safe.zip")
    assert repository.list()[1] == 0
    assert not [entry for entry in storage.root.iterdir() if not entry.name.startswith(".")]


def test_commit_then_raise_keeps_persisted_repository_snapshot(runtime, monkeypatch):
    _, _, repository, storage, intake = runtime
    original_create = repository.create

    def create_then_raise(record):
        original_create(record)
        raise RuntimeError("simulated post-commit failure")

    monkeypatch.setattr(repository, "create", create_then_raise)
    record = intake.register_zip(make_zip({"README.md": "safe"}), "safe.zip")
    assert repository.get(record.id) == record
    assert (
        storage.snapshot_path(record.storage_ref, record.snapshot_digest)
        .joinpath("README.md")
        .read_text()
        == "safe"
    )


def test_commit_then_raise_with_lookup_failure_does_not_delete_snapshot(
    runtime, monkeypatch
):
    _, _, repository, storage, intake = runtime
    original_create = repository.create
    original_get = repository.get
    created = []

    def create_then_raise(record):
        original_create(record)
        created.append(record)
        raise RuntimeError("simulated post-commit failure")

    def fail_lookup(repository_id):
        raise RuntimeError("simulated lookup failure")

    monkeypatch.setattr(repository, "create", create_then_raise)
    monkeypatch.setattr(repository, "get", fail_lookup)
    with pytest.raises(RuntimeError, match="post-commit failure"):
        intake.register_zip(make_zip({"README.md": "safe"}), "safe.zip")
    assert len(created) == 1
    persisted = original_get(created[0].id)
    assert persisted == created[0]
    assert (
        storage.snapshot_path(persisted.storage_ref, persisted.snapshot_digest)
        .joinpath("README.md")
        .read_text()
        == "safe"
    )


def test_failed_create_with_failed_lookup_retains_snapshot(runtime, monkeypatch):
    _, _, repository, storage, intake = runtime

    def fail_create(record):
        raise RuntimeError("simulated persistence failure")

    def fail_lookup(repository_id):
        raise RuntimeError("simulated lookup failure")

    monkeypatch.setattr(repository, "create", fail_create)
    monkeypatch.setattr(repository, "get", fail_lookup)
    with pytest.raises(RuntimeError, match="persistence failure"):
        intake.register_zip(make_zip({"README.md": "safe"}), "safe.zip")
    snapshots = [
        entry for entry in storage.root.iterdir() if not entry.name.startswith(".")
    ]
    assert len(snapshots) == 1


def test_cleanup_failure_is_reported_without_repository_registration(
    runtime, monkeypatch
):
    _, _, repository, storage, _ = runtime

    def fail_cleanup(path):
        raise OSError("simulated cleanup failure")

    monkeypatch.setattr(storage, "_remove_tree", fail_cleanup)
    with pytest.raises(RepositoryStorageError, match="staging cleanup failed"):
        storage.store_zip_snapshot("d" * 32, make_zip({"../bad": "x"}))
    assert repository.list()[1] == 0
    assert not list(storage.root.glob(".*.lock"))


def test_zip_enforces_upload_expansion_file_and_compression_limits(tmp_path):
    upload_limited = make_storage(tmp_path / "upload", max_upload_bytes=20)
    with pytest.raises(RepositoryStorageError, match="upload"):
        upload_limited.store_zip_snapshot("5" * 32, make_zip({"a.txt": "x"}))

    expanded_limited = make_storage(
        tmp_path / "expanded", max_extracted_bytes=20, max_compression_ratio=1000
    )
    with pytest.raises(RepositoryStorageError, match="extracted-size"):
        expanded_limited.store_zip_snapshot("6" * 32, make_zip({"a.txt": "x" * 40}))

    file_limited = make_storage(tmp_path / "files", max_files=1)
    with pytest.raises(RepositoryStorageError, match="too many files"):
        file_limited.store_zip_snapshot(
            "7" * 32, make_zip({"repo/a": "a", "repo/b": "b"})
        )

    ratio_limited = make_storage(
        tmp_path / "ratio", max_extracted_bytes=1024 * 1024, max_compression_ratio=2
    )
    with pytest.raises(RepositoryStorageError, match="compression-ratio"):
        ratio_limited.store_zip_snapshot("8" * 32, make_zip({"a.txt": "z" * 10000}))


def test_storage_root_cannot_overlap_app_or_workspace(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    with pytest.raises(RepositoryStorageError, match="isolated"):
        LocalRepositorySnapshotStorage(
            source / "snapshots",
            application_source_root=source,
        )


def test_snapshot_modification_is_detected_before_use(runtime):
    _, _, _, storage, intake = runtime
    record = intake.register_zip(
        make_zip({"src/main.py": "value = 1"}), "source.zip"
    )
    path = (
        storage.snapshot_path(record.storage_ref, record.snapshot_digest)
        / "src"
        / "main.py"
    )
    path.chmod(0o644)
    path.write_text("value = 2")
    with pytest.raises(RepositoryStorageError, match="digest verification"):
        storage.snapshot_path(record.storage_ref, record.snapshot_digest)


def test_snapshot_digest_detects_empty_directory_changes(tmp_path):
    storage = make_storage(tmp_path)
    digest, storage_ref = storage.store_zip_snapshot(
        "a3" * 16, make_zip({"README.md": "safe"})
    )
    root = storage.snapshot_path(storage_ref, digest)
    root.chmod(0o700)
    (root / "empty").mkdir()
    with pytest.raises(RepositoryStorageError, match="digest verification"):
        storage.snapshot_path(storage_ref, digest)
    (root / "empty").rmdir()
    assert storage.snapshot_path(storage_ref, digest) == root

    output = BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        directory = zipfile.ZipInfo("empty/")
        directory.create_system = 3
        directory.external_attr = (stat.S_IFDIR | 0o755) << 16
        archive.writestr(directory, b"")
        archive.writestr("README.md", "safe")
    digest_with_empty, ref_with_empty = storage.store_zip_snapshot(
        "a4" * 16, output.getvalue()
    )
    root_with_empty = storage.snapshot_path(ref_with_empty, digest_with_empty)
    root_with_empty.chmod(0o700)
    (root_with_empty / "empty").chmod(0o700)
    (root_with_empty / "empty").rmdir()
    with pytest.raises(RepositoryStorageError, match="digest verification"):
        storage.snapshot_path(ref_with_empty, digest_with_empty)


def test_snapshot_digest_excludes_filesystem_modes(tmp_path):
    storage = make_storage(tmp_path)
    digest, storage_ref = storage.store_zip_snapshot(
        "a5" * 16, make_zip({"README.md": "safe"})
    )
    root = storage.snapshot_path(storage_ref, digest)
    (root / "README.md").chmod(0o644)
    assert storage.snapshot_path(storage_ref, digest) == root


def test_snapshot_deletion_requires_expected_digest(tmp_path):
    storage = make_storage(tmp_path)
    digest, storage_ref = storage.store_zip_snapshot(
        "a6" * 16, make_zip({"README.md": "safe"})
    )
    with pytest.raises(TypeError):
        storage.delete_snapshot(storage_ref)
    with pytest.raises(RepositoryStorageError, match="expected snapshot digest"):
        storage.delete_snapshot(storage_ref, None)
    with pytest.raises(RepositoryStorageError, match="digest verification failed"):
        storage.delete_snapshot(storage_ref, "not-the-digest")
    assert (storage.snapshot_path(storage_ref, digest) / "README.md").exists()


def test_snapshot_overwrite_attempt_cannot_replace_existing_content(tmp_path):
    storage = make_storage(tmp_path)
    digest, storage_ref = storage.store_zip_snapshot(
        "e" * 32, make_zip({"src.txt": "original"})
    )
    with pytest.raises(RepositoryStorageError, match="already exists"):
        storage.store_zip_snapshot("e" * 32, make_zip({"src.txt": "replacement"}))
    assert (storage.snapshot_path(storage_ref, digest) / "src.txt").read_text() == "original"


def test_concurrent_same_id_registration_has_one_winner(tmp_path):
    storage = make_storage(tmp_path)
    archive = make_zip({"src.txt": "one"})

    def save():
        try:
            return storage.store_zip_snapshot("f" * 32, archive)
        except RepositoryStorageError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: save(), range(2)))
    assert sum(outcome is not None for outcome in outcomes) == 1
    digest, storage_ref = next(outcome for outcome in outcomes if outcome is not None)
    assert (storage.snapshot_path(storage_ref, digest) / "src.txt").read_text() == "one"


def test_concurrent_distinct_registrations_all_promote(tmp_path):
    storage = make_storage(tmp_path)
    identifiers = [f"{index:032x}" for index in range(4)]

    def save(identifier):
        return storage.store_zip_snapshot(
            identifier, make_zip({"src.txt": identifier})
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(save, identifiers))
    for identifier, (digest, storage_ref) in zip(identifiers, outcomes, strict=True):
        assert storage_ref == identifier
        assert (
            storage.snapshot_path(storage_ref, digest) / "src.txt"
        ).read_text() == identifier
    assert not list(storage.root.glob(".staging-*"))
    assert not list(storage.root.glob(".*.lock"))


def test_stale_staging_and_lock_artifacts_are_recovered(tmp_path):
    storage = make_storage(tmp_path)
    repository_id = "ac" * 16
    staging = storage.root / f".staging-{repository_id}-{'a' * 32}"
    staging.mkdir()
    (staging / "partial.bin").write_bytes(b"partial")
    lock = storage.root / f".{repository_id}.lock"
    lock.write_bytes(b"\x00")
    old = time.time() - 7200
    os.utime(staging, (old, old))
    os.utime(lock, (old, old))
    assert storage.recover_stale_artifacts(stale_after_seconds=60) == 2
    assert not staging.exists()
    assert not lock.exists()


def test_recovery_respects_lock_held_by_another_process(tmp_path):
    storage = make_storage(tmp_path)
    repository_id = "ac" * 16
    staging = storage.root / f".staging-{repository_id}-{'a' * 32}"
    staging.mkdir()
    (staging / "partial.bin").write_bytes(b"partial")
    lock = storage.root / f".{repository_id}.lock"
    lock.write_bytes(b"\x00")
    old = time.time() - 7200
    os.utime(staging, (old, old))
    os.utime(lock, (old, old))
    ready = tmp_path / "lock-ready"
    holder_code = (
        "import os,sys,time\n"
        "path,ready=sys.argv[1],sys.argv[2]\n"
        "fd=os.open(path,os.O_RDWR)\n"
        "if os.name=='nt':\n"
        " import msvcrt\n"
        " os.lseek(fd,0,0); msvcrt.locking(fd,msvcrt.LK_NBLCK,1)\n"
        "else:\n"
        " import fcntl\n"
        " fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)\n"
        "open(ready,'w').close()\n"
        "time.sleep(1.0)\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", holder_code, str(lock), str(ready)]
    )
    try:
        for _ in range(100):
            if ready.exists():
                break
            time.sleep(0.05)
        else:
            raise AssertionError("lock holder never became ready")
        assert storage.recover_stale_artifacts(stale_after_seconds=60) == 0
        assert staging.exists()
        assert lock.exists()
    finally:
        process.wait(timeout=5)
    assert storage.recover_stale_artifacts(stale_after_seconds=60) == 2
    assert not staging.exists()
    assert not lock.exists()



def test_recovery_does_not_remove_active_intake_staging_or_lock(runtime, monkeypatch):
    _, _, _, storage, _ = runtime
    entered = threading.Event()
    release = threading.Event()
    original_extract = storage._extract

    def blocking_extract(archive, destination, *, max_stage_bytes):
        entered.set()
        release.wait(timeout=5)
        return original_extract(archive, destination, max_stage_bytes=max_stage_bytes)

    monkeypatch.setattr(storage, "_extract", blocking_extract)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            storage.store_zip_snapshot,
            "ad" * 16,
            make_zip({"README.md": "active"}),
        )
        try:
            assert entered.wait(timeout=5)
            staging = list(storage.root.glob(".staging-*"))
            locks = list(storage.root.glob(".*.lock"))
            assert len(staging) == 1
            assert len(locks) == 1
            old = time.time() - 7200
            os.utime(staging[0], (old, old))
            assert storage.recover_stale_artifacts(stale_after_seconds=60) == 0
            assert staging[0].exists()
            assert locks[0].exists()
        finally:
            release.set()
        digest, storage_ref = future.result(timeout=5)
    assert (storage.snapshot_path(storage_ref, digest) / "README.md").read_text() == "active"
    assert not list(storage.root.glob(".staging-*"))
    assert not list(storage.root.glob(".*.lock"))


def test_storage_quota_rejects_additional_snapshot_without_removing_existing(tmp_path):
    storage = make_storage(tmp_path, max_storage_bytes=20)
    digest, storage_ref = storage.store_zip_snapshot(
        "ab" * 16, make_zip({"first.txt": "a" * 12})
    )
    with pytest.raises(RepositoryStorageQuotaError, match="quota"):
        storage.store_zip_snapshot("cd" * 16, make_zip({"second.txt": "b" * 12}))
    assert (storage.snapshot_path(storage_ref, digest) / "first.txt").read_text() == "a" * 12
    assert not list(storage.root.glob(".staging-*"))
    assert not list(storage.root.glob(".*.lock"))


def test_snapshot_count_quota_rejects_zero_byte_snapshot_flood(tmp_path):
    storage = make_storage(tmp_path, max_snapshots=2, max_storage_bytes=1000)
    archive = make_zip({"empty.txt": b""})
    storage.store_zip_snapshot("ad" * 16, archive)
    storage.store_zip_snapshot("ae" * 16, archive)
    with pytest.raises(RepositoryStorageQuotaError, match="snapshot count quota"):
        storage.store_zip_snapshot("af" * 16, archive)
    committed = [
        entry for entry in storage.root.iterdir() if not entry.name.startswith(".")
    ]
    assert len(committed) == 2
    assert not list(storage.root.glob(".staging-*"))


def test_concurrent_snapshot_count_quota_is_enforced(tmp_path):
    storage = make_storage(tmp_path, max_snapshots=1, max_storage_bytes=1000)
    archive = make_zip({"empty.txt": b""})

    def attempt(index):
        try:
            return storage.store_zip_snapshot(f"{index:02d}" * 16, archive)
        except RepositoryStorageQuotaError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(attempt, range(2)))
    assert sum(outcome is not None for outcome in outcomes) == 1


def test_staging_quota_counts_existing_and_in_progress_staging(tmp_path):
    storage = make_storage(
        tmp_path / "in-progress",
        max_staging_bytes=20,
        max_extracted_bytes=1000,
        max_compression_ratio=1000,
    )
    with pytest.raises(RepositoryStorageQuotaError, match="staging quota"):
        storage.store_zip_snapshot("b1" * 16, make_zip({"a.txt": "x" * 40}))
    assert not list(storage.root.glob(".staging-*"))
    assert not [entry for entry in storage.root.iterdir() if not entry.name.startswith(".")]

    existing = make_storage(tmp_path / "existing", max_staging_bytes=10)
    stale = existing.root / ".staging-existing"
    stale.mkdir()
    (stale / "blob.bin").write_bytes(b"x" * 11)
    with pytest.raises(RepositoryStorageQuotaError, match="staging quota"):
        existing.store_zip_snapshot("b2" * 16, make_zip({"a.txt": "x"}))
    assert list(existing.root.glob(".staging-*")) == [stale]


def test_snapshot_path_rejects_references_outside_root(runtime):
    _, _, repository, storage, intake = runtime
    record = intake.register_zip(make_zip({"README.md": "safe"}), "safe.zip")
    for reference in ("../outside", "nested/id", "AB" * 16):
        with pytest.raises(RepositoryStorageError):
            storage.snapshot_path(reference, record.snapshot_digest)


def test_intake_concurrency_limit_returns_busy(runtime):
    from threading import Event

    _, _, repository, storage, _ = runtime
    entered = Event()
    release = Event()

    class BlockingGitHub(GitHubPublicClient):
        def parse_reference(self, reference):
            return "octo", "example"

        def resolve_and_download(self, owner, name, branch, max_archive_bytes):
            entered.set()
            release.wait(timeout=5)
            return "main", "a" * 40, make_zip({"README.md": "safe"})

    limited = RepositoryIntakeService(
        repository, storage, BlockingGitHub(), max_concurrent=1
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(limited.register_github, "octo/example")
        assert entered.wait(timeout=5)
        try:
            with pytest.raises(RepositoryIntakeError) as caught:
                limited.register_github("octo/example")
            assert caught.value.code == "repository_intake_busy"
            assert caught.value.status_code == 503
        finally:
            release.set()
        assert future.result(timeout=5).validation_status.value == "validated"


def test_http_upload_admission_rejects_before_spooling_or_reading_body(
    runtime, monkeypatch
):
    _, _, repository, storage, _ = runtime
    limited = RepositoryIntakeService(
        repository, storage, GitHubPublicClient(), max_concurrent=1
    )
    app = FastAPI()
    sign_in(app)
    app.include_router(repository_routes.router)
    app.dependency_overrides[repository_routes.get_repository_intake_service] = (
        lambda: limited
    )
    app.dependency_overrides[repository_routes.get_repository_repository] = (
        lambda: repository
    )
    created_spools = []
    original_spool = repository_routes.SpooledTemporaryFile

    def tracking_spool(*args, **kwargs):
        created_spools.append(1)
        return original_spool(*args, **kwargs)

    monkeypatch.setattr(repository_routes, "SpooledTemporaryFile", tracking_spool)
    archive = make_zip({"README.md": "safe"})

    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()
        second_chunks_consumed = 0

        async def first_body():
            started.set()
            yield archive[:10]
            await release.wait()
            yield archive[10:]

        async def second_body():
            nonlocal second_chunks_consumed
            second_chunks_consumed += 1
            yield archive

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            first_task = asyncio.create_task(
                client.post(
                    "/repositories/zip?filename=first.zip",
                    content=first_body(),
                    headers={"content-type": "application/zip"},
                )
            )
            await asyncio.wait_for(started.wait(), timeout=5)
            second = await asyncio.wait_for(
                client.post(
                    "/repositories/zip?filename=second.zip",
                    content=second_body(),
                    headers={"content-type": "application/zip"},
                ),
                timeout=5,
            )
            assert second.status_code == 503
            assert second_chunks_consumed == 0
            assert len(created_spools) == 1
            release.set()
            first = await asyncio.wait_for(first_task, timeout=5)
            assert first.status_code == 201

    asyncio.run(scenario())
    assert repository.list()[1] == 1


def test_task_association_can_change_before_planning_and_locks_after_run(runtime):
    database, task, repository, _, intake = runtime
    first = intake.register_zip(make_zip({"a.py": "print(1)"}), "first.zip")
    second = intake.register_zip(make_zip({"b.py": "print(2)"}), "second.zip")
    association = repository.associate_task(task.id, first.id)
    assert association.snapshot_digest == first.snapshot_digest
    assert TaskRepository(database).get(task.id).repository_id == first.id
    assert repository.associate_task(task.id, second.id).snapshot_digest == second.snapshot_digest

    task_manager = TaskManager(TaskRepository(database))
    task_manager.transition(task.id, TaskStatus.ANALYZING)
    task_manager.transition(task.id, TaskStatus.PLANNING)
    task_manager.save_plan(task.id, make_plan(), retrieval_status="disabled")
    run = ExecutionRepository(database).create(
        ExecutionCreate(task_id=task.id, plan_digest="digest")
    )
    assert run.repository_id == second.id
    assert run.repository_snapshot_digest == second.snapshot_digest
    with pytest.raises(TaskRepositoryConflictError, match="execution run"):
        repository.associate_task(task.id, first.id)
    assert repository.associate_task(task.id, second.id).repository_id == second.id


def test_repository_can_change_before_planning_but_not_after(runtime):
    database, task, repository, _, intake = runtime
    first = intake.register_zip(make_zip({"a.py": "a"}), "first.zip")
    second = intake.register_zip(make_zip({"b.py": "b"}), "second.zip")
    repository.associate_task(task.id, first.id)
    assert repository.associate_task(task.id, second.id).repository_id == second.id

    task_manager = TaskManager(TaskRepository(database))
    task_manager.transition(task.id, TaskStatus.ANALYZING)
    task_manager.transition(task.id, TaskStatus.PLANNING)
    task_manager.save_plan(task.id, make_plan(), retrieval_status="disabled")
    with pytest.raises(TaskRepositoryConflictError, match="replan"):
        repository.associate_task(task.id, first.id)
    assert repository.get_task_association(task.id).repository_id == second.id


def test_plan_without_repository_blocks_later_attachment(runtime):
    database, _, repository, _, intake = runtime
    record = intake.register_zip(make_zip({"README.md": "source"}), "source.zip")
    task_manager = TaskManager(TaskRepository(database))
    task = task_manager.submit(TaskCreate(description="Plan without repository"))
    task_manager.transition(task.id, TaskStatus.ANALYZING)
    task_manager.transition(task.id, TaskStatus.PLANNING)
    task_manager.save_plan(task.id, make_plan(), retrieval_status="disabled")
    with pytest.raises(TaskRepositoryConflictError, match="replan"):
        repository.associate_task(task.id, record.id)
    assert repository.get_task_association(task.id) is None
    assert TaskRepository(database).get_plan(task.id) == make_plan()


def test_execution_records_exact_task_snapshot(runtime):
    database, task, repository, _, intake = runtime
    record = intake.register_zip(make_zip({"README.md": "source"}), "source.zip")
    repository.associate_task(task.id, record.id)
    run = ExecutionRepository(database).create(
        ExecutionCreate(task_id=task.id, plan_digest="plan")
    )
    assert run.repository_id == record.id
    assert run.repository_snapshot_digest == record.snapshot_digest


def test_task_plan_json_cannot_be_cleared(runtime):
    database, task, repository, _, intake = runtime
    record = intake.register_zip(make_zip({"README.md": "source"}), "source.zip")
    repository.associate_task(task.id, record.id)
    task_manager = TaskManager(TaskRepository(database))
    task_manager.transition(task.id, TaskStatus.ANALYZING)
    task_manager.transition(task.id, TaskStatus.PLANNING)
    task_manager.save_plan(task.id, make_plan(), retrieval_status="disabled")
    with pytest.raises(sqlite3.IntegrityError):
        with connection_scope(database) as connection:
            connection.execute(
                "UPDATE tasks SET status='queued', plan_json=NULL WHERE id=?",
                (task.id,),
            )
    assert TaskRepository(database).get_plan(task.id) is not None


def test_execution_task_id_is_immutable(runtime):
    database, task, repository, _, intake = runtime
    record = intake.register_zip(make_zip({"README.md": "source"}), "source.zip")
    repository.associate_task(task.id, record.id)
    run = ExecutionRepository(database).create(
        ExecutionCreate(task_id=task.id, plan_digest="plan")
    )
    other_task = TaskManager(TaskRepository(database)).submit(
        TaskCreate(description="Other task")
    )
    with pytest.raises(sqlite3.IntegrityError):
        with connection_scope(database) as connection:
            connection.execute(
                "UPDATE task_execution_runs SET task_id=? WHERE id=?",
                (other_task.id, run.id),
            )


def test_fresh_invalid_execution_insert_is_rejected(runtime):
    database, task, repository, _, intake = runtime
    record = intake.register_zip(make_zip({"README.md": "source"}), "source.zip")
    other_task = TaskManager(TaskRepository(database)).submit(
        TaskCreate(description="Other task")
    )
    with pytest.raises(sqlite3.IntegrityError):
        with connection_scope(database) as connection:
            connection.execute(
                """
                INSERT INTO task_execution_runs (
                    id, task_id, state, plan_digest, repository_ref, updated_at,
                    repository_id, repository_snapshot_digest
                )
                VALUES ('bad-run', ?, 'accepted', 'plan', 'ref',
                        '2026-01-01T00:00:00+00:00', ?, ?)
                """,
                (
                    other_task.id,
                    record.id,
                    record.snapshot_digest,
                ),
            )


def test_v4_to_v7_migration_preserves_existing_records_and_adds_repository_schema(tmp_path):
    path = tmp_path / "upgrade.db"
    create_v4_database(path)
    database = Database(str(path))
    database.initialize()

    task = TaskRepository(database).get("task-v4")
    assert task.description == "Existing v4 task"
    assert task.status is TaskStatus.PLANNING
    assert task.repository_id is None
    assert task.repository_snapshot_digest is None
    run = ExecutionRepository(database).get("run-v4")
    assert run.plan_digest == "legacy-plan"
    assert run.repository_ref == "legacy-ref"
    assert run.lease_token == "legacy-lease"
    assert run.repository_id is None
    assert run.repository_snapshot_digest is None

    with connection_scope(database) as connection:
        versions = {
            row["version"]
            for row in connection.execute("SELECT version FROM schema_migrations")
        }
        assert {1, 2, 3, 4, 5, 6, 7} <= versions
        task_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(tasks)")
        }
        run_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(task_execution_runs)")
        }
        assert {"repository_id", "repository_snapshot_digest"} <= task_columns
        assert {"repository_id", "repository_snapshot_digest"} <= run_columns
        triggers = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger'"
            )
        }
        assert {
            "trg_repository_snapshot_immutable",
            "trg_validated_repository_state_immutable",
            "trg_validated_repository_delete_protected",
            "trg_task_repository_insert_valid",
            "trg_task_repository_update_guard",
            "trg_execution_repository_insert_valid",
            "trg_execution_repository_update_guard",
        } <= triggers
        index_run = connection.execute(
            "SELECT * FROM repository_index_runs WHERE task_id = 'task-v4'"
        ).fetchone()
        assert index_run["indexed_files"] == 3
        assert connection.execute(
            "SELECT content_hash FROM repository_index_files "
            "WHERE repository_id = 'repository-v4'"
        ).fetchone()["content_hash"] == "hash-v4"
        queue_row = connection.execute(
            "SELECT * FROM repository_index_queue WHERE task_id = 'task-v4'"
        ).fetchone()
        assert queue_row["source_path"] == "src/app.py"
        assert queue_row["state"] == "indexed"
        assert queue_row["byte_size"] == 42
        assert connection.execute(
            "SELECT safe_message FROM task_execution_events "
            "WHERE execution_id = 'run-v4'"
        ).fetchone()["safe_message"] == "Accepted"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_genuine_v5_to_v7_migration_preserves_repository_records_and_enforces_triggers(
    tmp_path,
):
    path = tmp_path / "v5.db"
    create_v5_database(path)
    database = Database(str(path))
    database.initialize()

    repository = RepositoryRepository(database)
    record = repository.get("repo-v5")
    assert record is not None
    assert record.display_name == "Existing v5 repository"
    assert record.storage_ref == "repo-v5"
    task = TaskRepository(database).get("task-v4")
    assert task.repository_id == "repo-v5"
    assert task.repository_snapshot_digest == record.snapshot_digest
    preserved_run = ExecutionRepository(database).get("run-v4")
    assert preserved_run.repository_id == "repo-v5"
    assert preserved_run.repository_snapshot_digest == record.snapshot_digest
    assert preserved_run.repository_ref == "legacy-ref"

    with connection_scope(database) as connection:
        versions = {
            row["version"]
            for row in connection.execute("SELECT version FROM schema_migrations")
        }
        assert {1, 2, 3, 4, 5, 6, 7} <= versions
        queue_row = connection.execute(
            "SELECT state, byte_size FROM repository_index_queue "
            "WHERE task_id = 'task-v4'"
        ).fetchone()
        assert queue_row["state"] == "indexed"
        assert queue_row["byte_size"] == 42
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []

    for statement, parameters in [
        (
            "UPDATE repositories SET validation_status = 'failed' WHERE id = ?",
            ("repo-v5",),
        ),
        ("UPDATE repositories SET id = 'replacement' WHERE id = ?", ("repo-v5",)),
        ("DELETE FROM repositories WHERE id = ?", ("repo-v5",)),
        (
            "UPDATE tasks SET repository_snapshot_digest = ? WHERE id = ?",
            ("b" * 64, "task-v4"),
        ),
        (
            "UPDATE task_execution_runs SET repository_ref = 'replacement' "
            "WHERE id = ?",
            ("run-v4",),
        ),
    ]:
        with pytest.raises(sqlite3.IntegrityError):
            with connection_scope(database) as connection:
                connection.execute(statement, parameters)


def test_validated_repository_snapshot_cannot_be_changed_deleted_or_replaced(runtime):
    database, task, repository, _, intake = runtime
    record = intake.register_zip(make_zip({"README.md": "source"}), "source.zip")
    repository.associate_task(task.id, record.id)
    run = ExecutionRepository(database).create(
        ExecutionCreate(task_id=task.id, plan_digest="plan")
    )
    statements = [
        (
            "UPDATE repositories SET validation_status = 'failed' WHERE id = ?",
            (record.id,),
        ),
        (
            "UPDATE repositories SET snapshot_digest = ? WHERE id = ?",
            ("b" * 64, record.id),
        ),
        (
            "UPDATE repositories SET storage_ref = 'replacement' WHERE id = ?",
            (record.id,),
        ),
        (
            "UPDATE repositories SET commit_sha = ? WHERE id = ?",
            ("b" * 40, record.id),
        ),
        (
            "UPDATE repositories SET id = 'replacement-id' WHERE id = ?",
            (record.id,),
        ),
        ("DELETE FROM repositories WHERE id = ?", (record.id,)),
        (
            """
            INSERT OR REPLACE INTO repositories
            SELECT id, display_name, source_type, original_source_ref, owner,
                name, selected_branch, commit_sha, ?, storage_ref,
                validation_status, created_at, updated_at, safe_error_code,
                safe_error_message, owner_user_id, github_installation_id,
                github_repository_id, visibility, deletion_requested_at
            FROM repositories WHERE id = ?
            """,
            ("b" * 64, record.id),
        ),
    ]
    for statement, parameters in statements:
        with pytest.raises(sqlite3.IntegrityError):
            with connection_scope(database) as connection:
                connection.execute(statement, parameters)

    assert repository.get(record.id) == record
    assert TaskRepository(database).get(task.id).repository_id == record.id
    preserved_run = ExecutionRepository(database).get(run.id)
    assert preserved_run.repository_id == record.id
    assert preserved_run.repository_snapshot_digest == record.snapshot_digest


def test_task_and_execution_repository_fields_are_database_protected(runtime):
    database, task, repository, _, intake = runtime
    first = intake.register_zip(make_zip({"first.py": "a"}), "first.zip")
    second = intake.register_zip(make_zip({"second.py": "b"}), "second.zip")
    repository.associate_task(task.id, first.id)

    with pytest.raises(sqlite3.IntegrityError):
        with connection_scope(database) as connection:
            connection.execute(
                "UPDATE tasks SET repository_snapshot_digest = ? WHERE id = ?",
                (second.snapshot_digest, task.id),
            )

    task_manager = TaskManager(TaskRepository(database))
    task_manager.transition(task.id, TaskStatus.ANALYZING)
    task_manager.transition(task.id, TaskStatus.PLANNING)
    task_manager.save_plan(task.id, make_plan(), retrieval_status="disabled")
    run = ExecutionRepository(database).create(
        ExecutionCreate(task_id=task.id, plan_digest="plan")
    )
    statements = [
        (
            "UPDATE tasks SET repository_id = ?, repository_snapshot_digest = ? WHERE id = ?",
            (second.id, second.snapshot_digest, task.id),
        ),
        (
            """
            INSERT OR REPLACE INTO tasks (
                id, description, status, created_at, updated_at, error,
                retrieval_status, plan_json, repository_inspection_json,
                repository_id, repository_snapshot_digest
            )
            SELECT id, description, status, created_at, updated_at, error,
                retrieval_status, plan_json, repository_inspection_json, ?, ?
            FROM tasks WHERE id = ?
            """,
            (second.id, second.snapshot_digest, task.id),
        ),
        (
            "UPDATE task_execution_runs SET repository_id = ?, "
            "repository_snapshot_digest = ? WHERE id = ?",
            (second.id, second.snapshot_digest, run.id),
        ),
        (
            "UPDATE task_execution_runs SET repository_ref = 'tampered' WHERE id = ?",
            (run.id,),
        ),
        (
            """
            INSERT OR REPLACE INTO task_execution_runs (
                id, task_id, state, current_stage, current_step, total_steps,
                attempt_count, plan_digest, repository_ref, sandbox_provider,
                sandbox_ref, idempotency_key, lease_token, lease_expires_at,
                started_at, updated_at, completed_at, cancellation_requested_at,
                safe_error_code, safe_error_message, verification_state,
                cleanup_state, repository_id, repository_snapshot_digest
            )
            SELECT id, task_id, state, current_stage, current_step, total_steps,
                attempt_count, plan_digest, 'tampered', sandbox_provider,
                sandbox_ref, idempotency_key, lease_token, lease_expires_at,
                started_at, updated_at, completed_at, cancellation_requested_at,
                safe_error_code, safe_error_message, verification_state,
                cleanup_state, repository_id, repository_snapshot_digest
            FROM task_execution_runs WHERE id = ?
            """,
            (run.id,),
        ),
        (
            """
            INSERT INTO tasks (
                id, description, status, created_at, updated_at, plan_json,
                repository_id, repository_snapshot_digest
            )
            VALUES (?, ?, 'planning', '2026-01-01T00:00:00+00:00',
                    '2026-01-01T00:00:00+00:00', '{}', ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                repository_id=excluded.repository_id,
                repository_snapshot_digest=excluded.repository_snapshot_digest
            """,
            (task.id, "tampered", second.id, second.snapshot_digest),
        ),
        (
            """
            INSERT INTO task_execution_runs (
                id, task_id, state, plan_digest, repository_ref, updated_at,
                repository_id, repository_snapshot_digest
            )
            VALUES (?, ?, 'accepted', 'plan', 'ref',
                    '2026-01-01T00:00:00+00:00', ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                repository_id=excluded.repository_id,
                repository_snapshot_digest=excluded.repository_snapshot_digest,
                repository_ref=excluded.repository_ref
            """,
            (run.id, task.id, second.id, second.snapshot_digest),
        ),
    ]
    for statement, parameters in statements:
        with pytest.raises(sqlite3.IntegrityError):
            with connection_scope(database) as connection:
                connection.execute(statement, parameters)
    assert repository.get_task_association(task.id).repository_id == first.id
    preserved = ExecutionRepository(database).get(run.id)
    assert preserved.repository_id == first.id
    assert preserved.repository_snapshot_digest == first.snapshot_digest
    assert preserved.repository_ref == f"snapshot:{first.snapshot_digest}"


def test_repository_delete_is_restricted_while_associated(runtime):
    database, task, repository, _, intake = runtime
    record = intake.register_zip(make_zip({"README.md": "source"}), "source.zip")
    repository.associate_task(task.id, record.id)
    with pytest.raises(sqlite3.IntegrityError):
        with connection_scope(database) as connection:
            connection.execute("DELETE FROM repositories WHERE id = ?", (record.id,))


def test_repository_api_supports_upload_list_detail_and_task_association(runtime):
    database, task, repository, storage, intake = runtime
    app = FastAPI()
    sign_in(app)
    app.include_router(repository_routes.router)
    app.dependency_overrides[repository_routes.get_repository_intake_service] = (
        lambda: intake
    )
    app.dependency_overrides[repository_routes.get_repository_repository] = (
        lambda: repository
    )
    with TestClient(app) as client:
        upload = client.post(
            "/repositories/zip?filename=sample.zip&display_name=Sample",
            content=make_zip({"sample/README.md": "hello"}),
            headers={"content-type": "application/zip"},
        )
        assert upload.status_code == 201
        result = upload.json()
        assert "storage_ref" not in result
        assert result["validation_status"] == "validated"
        assert client.get("/repositories").json()["total"] == 1
        assert client.get(f"/repositories/{result['id']}").status_code == 200
        attached = client.put(
            f"/tasks/{task.id}/repository",
            json={"repository_id": result["id"]},
        )
        assert attached.status_code == 200
        assert attached.json()["snapshot_digest"] == result["snapshot_digest"]
        assert TaskRepository(database).get(task.id).repository_id == result["id"]
