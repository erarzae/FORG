"""Each task reads, indexes, and retrieves only its own repository snapshot.

These tests use the application's real wiring, with only Pinecone and the planning
provider replaced.
"""

from io import BytesIO
import json
from pathlib import Path
import stat
from types import SimpleNamespace
from typing import Any
import zipfile

from conftest import sign_in
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pinecone.models.documents.responses import SearchDocumentsResponse
import pytest

from forg_api.agent.models import TaskPlan
from forg_api.api.v1.router import api_router
from forg_api.api.v1.routes import repositories as repository_routes
from forg_api.api.v1.routes import tasks as task_routes
from forg_api.core.config import Settings
from forg_api.knowledge.pinecone import UNOWNED, PineconeKnowledge, project_identity
from forg_api.repositories.workspaces import (
    SnapshotUnavailableError,
    TaskWorkspaceResolver,
    snapshot_identity,
)
from forg_api.repository_inspection.service import MAX_CONTEXT_FILES, MAX_FILE_BYTES
from forg_api.storage.database import Database, connection_scope
from test_repository_indexing import FakeDocuments, FakePineconeClient

CACHED = (
    task_routes.get_orchestrator,
    task_routes.get_workspace_resolver,
    repository_routes.get_repository_repository,
    repository_routes.get_repository_intake_service,
)


class SearchableDocuments(FakeDocuments):
    """Stores documents and answers searches as the SDK does."""

    ignore_filter = False

    def __init__(self) -> None:
        super().__init__()
        self.searches: list[dict[str, Any]] = []

    def search(self, *, namespace: str, top_k: int, filter: dict[str, Any], **_: Any):
        self.searches.append(filter)
        wanted = {
            name: condition["$eq"]
            for clause in filter["$and"]
            for name, condition in clause.items()
        }
        matches = [
            {**document, "_score": 0.9}
            for document in self.data.get(namespace, {}).values()
            if self.ignore_filter
            or all(document.get(name) == value for name, value in wanted.items())
        ]
        # Every number comes back as a float.
        body = json.loads(json.dumps(matches), parse_int=float)
        return SearchDocumentsResponse.from_dict(
            {
                "matches": body if self.ignore_filter else body[:top_k],
                "namespace": namespace,
            }
        )


class World:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.fallback = tmp_path / "workspace"
        self.fallback.mkdir()
        (self.fallback / "forg.py").write_text("FORG_OWN_SOURCE = 1\n", newline="")
        self.settings = Settings(
            _env_file=None,
            database_path=str(tmp_path / "forg.db"),
            FORG_REPOSITORY_STORAGE_ROOT=str(tmp_path / "snapshots"),
            FORG_WORKSPACE_ROOT=str(self.fallback),
            PINECONE_ENABLED=True,
            PINECONE_API_KEY="not-a-real-key",
        )
        self.database = Database(self.settings.database_path)
        self.database.initialize()
        self.documents = SearchableDocuments()
        self.contexts: list[str] = []
        world = self

        class Planner:
            def __init__(self, provider: object) -> None: ...

            async def plan(self, description: str, context: str | None) -> TaskPlan:
                world.contexts.append(context or "")
                return TaskPlan.model_validate(
                    {
                        "summary": "Plan",
                        "requirements": [],
                        "repository_facts": [],
                        "assumptions": [],
                        "files_likely_affected": [],
                        "implementation_steps": [{"order": 1, "action": "Look"}],
                        "potential_risks": [],
                        "verification_strategy": ["Check"],
                        "clarifying_questions": [],
                    }
                )

        for module in (task_routes, repository_routes):
            monkeypatch.setattr(module, "get_settings", lambda: self.settings)
        monkeypatch.setattr(task_routes, "create_planning_provider", lambda _: None)
        monkeypatch.setattr(task_routes, "GroundedPlanner", Planner)
        monkeypatch.setattr(
            task_routes,
            "PineconeKnowledge",
            lambda settings: PineconeKnowledge(
                settings, FakePineconeClient(self.documents)
            ),
        )
        app = FastAPI()
        app.include_router(api_router)
        sign_in(app)
        self.http = TestClient(app)

    def repository(self, name: str, files: dict[str, str]) -> dict[str, Any]:
        archive = BytesIO()
        with zipfile.ZipFile(archive, "w") as target:
            for path, content in files.items():
                target.writestr(path, content)
        response = self.http.post(
            "/repositories/zip",
            params={"filename": f"{name}.zip"},
            content=archive.getvalue(),
            headers={"Content-Type": "application/zip"},
        )
        assert response.status_code == 201, response.text
        return response.json()

    def task(self, repository: dict[str, Any] | None = None) -> str:
        task_id = self.http.post("/tasks", json={"description": "Explain"}).json()["id"]
        if repository is not None:
            self.attach(task_id, repository)
        return task_id

    def attach(self, task_id: str, repository: dict[str, Any]) -> None:
        response = self.http.put(
            f"/tasks/{task_id}/repository", json={"repository_id": repository["id"]}
        )
        assert response.status_code == 200, response.text

    def inspect(self, task_id: str):
        return self.http.post(f"/tasks/{task_id}/repository/inspect")

    def index(self, task_id: str) -> dict[str, Any]:
        """Run one batch and return its result."""
        response = self.http.post(f"/tasks/{task_id}/repository/index")
        assert response.status_code == 202, response.text
        return self.http.get(f"/tasks/{task_id}/repository/index").json()

    def prepare(self, task_id: str) -> int:
        """Inspect, then index to completion; returns the number of batches."""
        assert self.inspect(task_id).status_code == 200
        for batch in range(1, 20):
            result = self.index(task_id)
            if result["status"] != "partial":
                assert result["status"] == "complete", result
                return batch
        raise AssertionError("Indexing never finished.")

    def plan(self, task_id: str) -> str:
        """Plan the task and return the context its planner received."""
        response = self.http.post(f"/tasks/{task_id}/plan")
        assert response.status_code == 200, response.text
        assert response.json()["retrieval_status"] == "successful"
        return self.contexts[-1]

    def status(self, task_id: str) -> str:
        return self.http.get(f"/tasks/{task_id}").json()["status"]

    def stored(self) -> list[dict[str, Any]]:
        return [item for space in self.documents.data.values() for item in space.values()]

    def snapshot(self, repository: dict[str, Any]) -> Path:
        return Path(self.settings.repository_storage_root) / repository["id"]

    def tamper(self, statement: str, *values: object) -> None:
        """Edit rows past the triggers that normally keep them immutable."""
        with connection_scope(self.database) as connection:
            for (name,) in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger'"
            ).fetchall():
                connection.execute(f"DROP TRIGGER {name}")
            connection.execute(statement, values)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for cached in CACHED:
        cached.cache_clear()
    yield World(tmp_path, monkeypatch)
    for cached in CACHED:
        cached.cache_clear()


def overwrite(path: Path, content: str) -> None:
    """Change a snapshot file as someone with access to the disk could."""
    path.parent.chmod(stat.S_IRWXU)
    if path.exists():
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    path.write_text(content, newline="")


# --- The task's own repository ------------------------------------------------


def test_task_uses_its_attached_repository(world: World) -> None:
    repository = world.repository(
        "shop", {"src/cart.py": "CART_TOTAL = 1\n", "README.md": "Shop guide\n"}
    )
    task = world.task(repository)

    inspection = world.inspect(task).json()
    assert inspection["workspace_name"] == "shop"
    assert inspection["structure"] == ["README.md", "src/", "src/cart.py"]
    assert inspection["repository_id"] == snapshot_identity(
        repository["id"], repository["snapshot_digest"]
    )

    world.prepare(task)
    assert {(d["category"], d["source_path"]) for d in world.stored()} == {
        ("project-code", "src/cart.py"),
        ("project-docs", "README.md"),
    }
    assert {d["repository_id"] for d in world.stored()} == {inspection["repository_id"]}

    context = world.plan(task)
    assert "Verified repository evidence" in context
    assert "CART_TOTAL" in context and "Shop guide" in context
    assert "FORG_OWN_SOURCE" not in context


def test_fallback_workspace_serves_only_tasks_without_a_repository(world: World) -> None:
    attached = world.task(world.repository("shop", {"a.py": "SHOP = 1\n"}))
    plain = world.task()
    world.prepare(attached)
    world.prepare(plain)

    assert world.inspect(plain).json()["workspace_name"] == "workspace"
    context = world.plan(plain)
    assert "FORG_OWN_SOURCE" in context and "SHOP" not in context
    assert "FORG_OWN_SOURCE" not in world.plan(attached)


def test_no_repository_and_no_fallback_is_reported(world: World) -> None:
    world.settings.repository_workspace_root = None
    task = world.task()
    assert world.inspect(task).status_code == 503
    assert world.inspect("unknown").status_code == 404

    # An attached repository needs no configured workspace.
    attached = world.task(world.repository("shop", {"a.py": "SHOP = 1\n"}))
    world.prepare(attached)
    assert "SHOP" in world.plan(attached)


# --- Isolation ----------------------------------------------------------------


@pytest.mark.parametrize("ignore_filter", [False, True])
@pytest.mark.parametrize("same_content", [False, True])
def test_repositories_with_identical_paths_stay_separate(
    world: World, ignore_filter: bool, same_content: bool
) -> None:
    # Even if Pinecone ignored the filter, FORG's own checks must hold.
    world.documents.ignore_filter = ignore_filter
    contents = ["VALUE = 1\n"] * 2 if same_content else ["ALPHA = 1\n", "BETA = 1\n"]
    repositories = [
        world.repository(name, {"src/app.py": content})
        for name, content in zip(("alpha", "beta"), contents, strict=True)
    ]
    tasks = [world.task(repository) for repository in repositories]
    for task in tasks:
        world.prepare(task)

    identities = [world.inspect(task).json()["repository_id"] for task in tasks]
    assert len(set(identities)) == 2
    assert len(world.stored()) == 2  # One separate record each.
    assert {d["repository_id"] for d in world.stored()} == set(identities)

    for task, identity, content in zip(tasks, identities, contents, strict=True):
        world.documents.searches.clear()
        context = world.plan(task)
        assert context.count("File: src/app.py") == 1
        assert content.strip() in context
        assert all(
            other.strip() not in context for other in contents if other != content
        )
        assert world.documents.searches == [
            {
                "$and": [
                    {"owner_id": {"$eq": UNOWNED}},
                    {"project_id": {"$eq": project_identity(UNOWNED, identity)}},
                    {"repository_id": {"$eq": identity}},
                ]
            }
        ] * 2


def test_each_snapshot_has_its_own_identity() -> None:
    identities = {
        snapshot_identity(repository, digest)
        for repository in ("a" * 32, "b" * 32)
        for digest in ("1" * 64, "2" * 64)
    }
    assert len(identities) == 4
    assert all(len(identity) == 32 for identity in identities)


def test_planned_task_can_index_the_snapshot_for_every_task(world: World) -> None:
    """The dashboard indexes under any task that has the selected snapshot."""
    repository = world.repository("shop", {"src/cart.py": "CART_TOTAL = 1\n"})
    planned = world.task(repository)
    response = world.http.post(f"/tasks/{planned}/plan")
    assert response.json()["retrieval_status"] == "no_results"
    assert world.status(planned) == "planning"

    world.prepare(planned)
    assert world.status(planned) == "planning"

    # A later task finds the code, although it has no index run of its own.
    later = world.task(repository)
    assert world.http.get(f"/tasks/{later}/repository/index").status_code == 404
    assert "CART_TOTAL" in world.plan(later)

    # Indexing again under that task uploads nothing twice.
    before = world.stored()
    assert world.inspect(later).status_code == 200
    result = world.index(later)
    assert (result["status"], result["skipped_files"]) == ("complete", 1)
    assert world.stored() == before


def test_new_snapshot_never_returns_old_content(world: World) -> None:
    old = world.task(world.repository("shop", {"a.py": "OLD = 1\n"}))
    world.prepare(old)
    new = world.task(world.repository("shop", {"a.py": "NEW = 1\n"}))

    # Nothing of the new snapshot is indexed yet, so there is nothing to find.
    assert world.http.post(f"/tasks/{new}/plan").json()["retrieval_status"] == (
        "no_results"
    )
    assert "OLD" not in world.contexts[-1]


def test_inspection_from_before_the_attachment_is_not_used(world: World) -> None:
    task = world.task()
    assert "forg.py" in world.inspect(task).json()["structure"]
    world.attach(task, world.repository("shop", {"a.py": "SHOP = 1\n"}))

    assert world.index(task)["status"] == "failed"
    assert world.stored() == []

    world.http.post(f"/tasks/{task}/plan")
    assert "FORG_OWN_SOURCE" not in world.contexts[-1]


def test_progress_is_not_carried_over_to_another_repository(world: World) -> None:
    files = {f"src/{n:02}.py": f"VALUE = {n}\n" for n in range(MAX_CONTEXT_FILES + 6)}
    first, second = (world.repository(name, files) for name in ("one", "two"))
    task = world.task(first)
    world.inspect(task)
    assert world.index(task)["status"] == "partial"

    world.attach(task, second)
    world.prepare(task)

    identity = snapshot_identity(second["id"], second["snapshot_digest"])
    indexed = {d["source_path"] for d in world.stored() if d["repository_id"] == identity}
    assert indexed == set(files)


# --- Snapshots that cannot be trusted -----------------------------------------


def remove(path: Path) -> None:
    path.parent.chmod(stat.S_IRWXU)
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    path.unlink()


UNTRUSTED: dict[str, Any] = {
    "changed-file": lambda w, r: overwrite(w.snapshot(r) / "a.py", "EVIL = 1\n"),
    "added-file": lambda w, r: overwrite(w.snapshot(r) / "b.py", "EVIL = 1\n"),
    "removed-file": lambda w, r: remove(w.snapshot(r) / "a.py"),
    "missing-snapshot": lambda w, r: (
        w.snapshot(r).chmod(stat.S_IRWXU),
        w.snapshot(r).rename(w.snapshot(r).with_name("moved")),
    ),
    "stale-task-digest": lambda w, r: w.tamper(
        "UPDATE tasks SET repository_snapshot_digest = ?", "0" * 64
    ),
    "missing-task-digest": lambda w, r: w.tamper(
        "UPDATE tasks SET repository_snapshot_digest = NULL"
    ),
    "changed-record-digest": lambda w, r: w.tamper(
        "UPDATE repositories SET snapshot_digest = ?", "0" * 64
    ),
    "both-digests-changed": lambda w, r: (
        w.tamper("UPDATE repositories SET snapshot_digest = ?", "0" * 64),
        w.tamper("UPDATE tasks SET repository_snapshot_digest = ?", "0" * 64),
    ),
    "not-validated": lambda w, r: w.tamper(
        "UPDATE repositories SET validation_status = 'failed'"
    ),
    "unsafe-reference": lambda w, r: w.tamper(
        "UPDATE repositories SET storage_ref = '../workspace'"
    ),
}


@pytest.mark.parametrize("problem", UNTRUSTED)
def test_untrusted_snapshot_is_refused_without_a_fallback(
    world: World, problem: str
) -> None:
    repository = world.repository("shop", {"a.py": "SHOP = 1\n"})
    task = world.task(repository)
    world.prepare(task)
    uploads = len(world.documents.upsert_calls)
    UNTRUSTED[problem](world, repository)

    for path in ("repository/inspect", "repository/index", "plan"):
        response = world.http.post(f"/tasks/{task}/{path}")
        assert response.status_code == 409, path
        assert "unavailable or has changed" in response.json()["detail"]

    assert world.contexts == [] and world.documents.searches == []
    assert len(world.documents.upsert_calls) == uploads
    assert world.status(task) == "queued"  # Another repository can still be attached.


def test_snapshot_file_changed_after_verification_is_not_uploaded(world: World) -> None:
    repository = world.repository("shop", {"a.py": "SHOP = 1\n", "b.py": "SAFE = 1\n"})
    task = world.task(repository)
    inspection = task_routes.get_repository_inspection_service(
        task_routes.get_workspace_resolver().resolve(task)
    ).inspect()
    workspaces = task_routes.get_workspace_resolver()
    indexer = task_routes.get_repository_indexing_service(
        task, workspaces.resolve(task), workspaces
    )
    assert indexer is not None and indexer.start(task)

    overwrite(world.snapshot(repository) / "a.py", "EVIL = 1\n")
    indexer.run(task, inspection)

    status = indexer.get_status(task)
    assert status is not None and (status.status, status.failed_files) == ("failed", 1)
    assert [d["content"] for d in world.stored()] == ["SAFE = 1\n"]


def test_repository_changed_as_planning_starts_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = (
        world.repository(name, {"a.py": f"{name} = 1\n"}) for name in ("one", "two")
    )
    task = world.task(first)
    resolver = task_routes.get_workspace_resolver()
    resolve = resolver.resolve

    def resolve_then_change(task_id: str):
        workspace = resolve(task_id)
        world.attach(task, second)
        return workspace

    monkeypatch.setattr(resolver, "resolve", resolve_then_change)

    assert world.http.post(f"/tasks/{task}/plan").status_code == 409
    assert world.contexts == [] and world.documents.searches == []
    assert world.status(task) == "failed"


def test_storage_failure_is_not_a_fallback(world: World) -> None:
    task = world.task(world.repository("shop", {"a.py": "SHOP = 1\n"}))
    configured = task_routes.get_workspace_resolver()

    def broken():
        raise OSError("private path")

    resolver = TaskWorkspaceResolver(
        configured.repositories, broken, configured.fallback
    )
    with pytest.raises(SnapshotUnavailableError) as raised:
        resolver.resolve(task)
    assert "private path" not in str(raised.value)
    # Tasks without a repository do not open the storage at all.
    assert resolver.resolve(world.task()) is configured.fallback


# --- Large repositories and preserved protections -----------------------------


def test_large_repository_is_indexed_in_bounded_batches(world: World) -> None:
    files = {f"src/{n:02}.py": f"VALUE = {n}\n" for n in range(60)}
    task = world.task(world.repository("large", files))
    world.inspect(task)

    seen: set[str] = set()
    statuses = []
    while not statuses or statuses[-1] == "partial":
        # Every request builds its services anew, as after a restart.
        statuses.append(world.index(task)["status"])
        paths = {d["source_path"] for d in world.stored()}
        assert seen < paths and len(paths - seen) <= MAX_CONTEXT_FILES
        seen = paths

    assert statuses == ["partial", "partial", "complete"]
    assert seen == set(files)
    assert len(world.documents.upsert_calls) == 60  # Nothing was sent twice.


def test_file_over_the_batch_limit_gets_its_own_batch(world: World) -> None:
    line = "value = 1\n"
    files = {
        "a_small.py": line,
        "b_large.py": line * 5_000,  # 50 KB
        "c_small.py": line,
        "d_large.py": line * 12_000,  # 120 KB
        "too_large.py": line * (MAX_FILE_BYTES // len(line) + 1),
    }
    task = world.task(world.repository("large", files))
    world.inspect(task)

    batches: list[set[str]] = []
    result: dict[str, Any] = {"status": "partial"}
    while result["status"] == "partial":
        before = {d["source_path"] for d in world.stored()}
        result = world.index(task)
        batches.append({d["source_path"] for d in world.stored()} - before)

    assert batches == [{"a_small.py", "c_small.py"}, {"b_large.py"}, {"d_large.py"}]
    assert (result["status"], result["skipped_files"]) == ("complete", 1)


def test_full_size_snapshot_is_never_cut_short(world: World) -> None:
    repository = world.repository("full", {"a.py": "", "b.py": "", "src/c.py": ""})
    task = world.task(repository)
    configured = task_routes.get_workspace_resolver()
    snapshot = world.snapshot(repository)
    # Storage limits that this snapshot reaches exactly.
    storage = SimpleNamespace(
        max_files=3, max_directories=1, snapshot_path=lambda ref, digest: snapshot
    )
    workspace = TaskWorkspaceResolver(
        configured.repositories, lambda: storage
    ).resolve(task)
    assert workspace is not None
    assert sorted(workspace.iter_files()) == ["a.py", "b.py", "src/c.py"]
    assert workspace.enumeration_truncated is False  # type: ignore[attr-defined]


def test_secrets_in_a_snapshot_never_leave_the_backend(world: World) -> None:
    task = world.task(
        world.repository(
            "shop",
            {
                "config.py": 'API_KEY = "hidden-value"\nSAFE = 1\n',
                ".env": "TOKEN=hidden-value\n",
                "secrets/key.py": "hidden_value = 'hidden-value'\n",
            },
        )
    )
    world.prepare(task)
    context = world.plan(task)
    assert {d["source_path"] for d in world.stored()} == {"config.py"}
    assert "[REDACTED]" in context
    assert "hidden-value" not in context + json.dumps(world.stored())


# --- What the dashboard is told -----------------------------------------------


def plan_response(world: World, task: str) -> dict[str, Any]:
    """Plan the task; the stored answer must equal the immediate one."""
    created = world.http.post(f"/tasks/{task}/plan")
    assert created.status_code == 200, created.text
    assert world.http.get(f"/tasks/{task}/plan").json() == created.json()
    return created.json()


def test_plan_reports_exactly_the_evidence_the_planner_received(world: World) -> None:
    task = world.task(
        world.repository("shop", {"src/cart.py": "A = 1\nB = 2\n", "README.md": "Hi\n"})
    )
    world.prepare(task)
    response = plan_response(world, task)

    assert response["retrieval_status"] == "successful"
    assert response["context"] == {
        "sources": [
            {
                "namespace": namespace,
                "source_path": path,
                "start_line": 1,
                "end_line": end,
                "score": 0.9,
            }
            for namespace, path, end in (
                ("project-code", "src/cart.py", 2),
                ("project-docs", "README.md", 1),
            )
        ],
        "inspection_supplied": True,
        "caller_context_supplied": False,
        "retrieval_message": None,
    }
    for source in response["context"]["sources"]:
        assert f"File: {source['source_path']}" in world.contexts[-1]
    with connection_scope(world.database) as connection:
        [stored] = connection.execute(
            "SELECT planning_context_json FROM tasks"
        ).fetchone()
    assert "A = 1" not in stored and "Hi" not in stored


def test_evidence_belongs_to_its_own_task(world: World) -> None:
    tasks = {
        name: world.task(world.repository(name, {f"{name}.py": f"{name} = 1\n"}))
        for name in ("alpha", "beta")
    }
    for task in tasks.values():
        world.prepare(task)
    for task in tasks.values():
        plan_response(world, task)
    for name, task in tasks.items():
        response = world.http.get(f"/tasks/{task}/plan").json()
        assert response["task_id"] == task
        paths = [source["source_path"] for source in response["context"]["sources"]]
        assert paths == [f"{name}.py"]


def test_plan_without_evidence_says_so(world: World) -> None:
    repository = world.repository("shop", {"a.py": "SHOP = 1\n"})
    nothing = {
        "sources": [],
        "caller_context_supplied": False,
        "retrieval_message": (
            "Pinecone has no indexed content for this repository. Index it first."
        ),
    }

    # Searched, but nothing is indexed; only the inspection reached the planner.
    inspected = world.task(repository)
    world.inspect(inspected)
    response = plan_response(world, inspected)
    assert response["retrieval_status"] == "no_results"
    assert response["context"] == {**nothing, "inspection_supplied": True}

    # Planning inspects the task's own snapshot by itself.
    task = world.task(repository)
    response = plan_response(world, task)
    assert response["retrieval_status"] == "no_results"
    assert response["context"] == {**nothing, "inspection_supplied": True}
    assert "a.py" in world.contexts[-1] or "Repository inspection" in world.contexts[-1]


def test_retrieval_error_differs_from_no_results(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = world.task(world.repository("shop", {"a.py": "SHOP = 1\n"}))
    world.prepare(task)

    def fail(**_: Any):
        raise RuntimeError("private provider detail")

    monkeypatch.setattr(world.documents, "search", fail)
    response = plan_response(world, task)
    assert response["retrieval_status"] == "unavailable"
    assert response["context"]["sources"] == []
    assert response["context"]["retrieval_message"] == (
        "The Pinecone request failed unexpectedly."
    )
    assert "private" not in json.dumps(response)


def test_context_from_the_caller_is_reported(world: World) -> None:
    task = world.task(world.repository("shop", {"a.py": "SHOP = 1\n"}))
    world.inspect(task)
    response = world.http.post(
        f"/tasks/{task}/plan", json={"repository_context": "From the caller"}
    ).json()
    assert response["context"] == {
        "sources": [],
        "inspection_supplied": False,
        "caller_context_supplied": True,
        "retrieval_message": (
            "Pinecone has no indexed content for this repository. Index it first."
        ),
    }


def test_plan_from_before_evidence_was_recorded(world: World) -> None:
    task = world.task()
    plan_response(world, task)
    world.tamper("UPDATE tasks SET planning_context_json = NULL")
    response = world.http.get(f"/tasks/{task}/plan")
    assert response.status_code == 200 and response.json()["context"] is None


def test_records_of_a_replaced_repository_are_not_shown(world: World) -> None:
    def shown() -> list[int]:
        return [
            world.http.get(f"/tasks/{task}/{path}").status_code
            for path in ("repository", "repository/index")
        ]

    task = world.task()
    assert shown() == [404, 404]
    world.prepare(task)
    assert shown() == [200, 200]  # The configured workspace.

    for name in ("one", "two"):
        world.attach(task, world.repository(name, {"a.py": f"{name} = 1\n"}))
        assert shown() == [404, 404]
        assert world.http.get(f"/tasks/{task}").json()["repository_id"] is not None
        world.prepare(task)
        assert shown() == [200, 200]
        assert world.http.get(f"/tasks/{task}/repository").json()[
            "workspace_name"
        ] == name


def test_index_failure_is_reported_without_provider_details(world: World) -> None:
    task = world.task(world.repository("shop", {"a.py": "SHOP = 1\n"}))
    world.inspect(task)
    world.documents.fail_upsert_once = True
    result = world.index(task)
    assert (result["status"], result["failed_files"]) == ("failed", 1)
    assert "temporary provider failure" not in json.dumps(result)
    # Trying again succeeds.
    assert world.index(task)["status"] == "complete"


def test_database_upgrade_keeps_existing_plans(world: World) -> None:
    task = world.task()
    before = plan_response(world, task)
    world.tamper("ALTER TABLE tasks DROP COLUMN planning_context_json")
    world.tamper("DELETE FROM schema_migrations WHERE version = 11")
    for _ in range(2):  # Repeating it is safe.
        world.database.initialize()
    assert world.http.get(f"/tasks/{task}/plan").json() == {**before, "context": None}
