from collections.abc import Iterator

import pytest
from conftest import sign_in
from fastapi import FastAPI
from fastapi.testclient import TestClient

from forg_api.agent.models import TaskCreate
from forg_api.agent.orchestrator import AgentOrchestrator
from forg_api.agent.state import TaskStatus
from forg_api.agent.task_manager import (
    ActiveTaskDeletionError,
    InvalidTaskTransitionError,
    TaskManager,
    TaskNotFoundError,
)
from forg_api.api.v1.routes import tasks as task_routes
from forg_api.execution.models import ExecutionCreate
from forg_api.storage.database import Database, connection_scope
from forg_api.storage.execution_repository import ExecutionRepository
from forg_api.storage.task_repository import TaskRepository
from forg_api.repository_inspection.models import RepositoryInspection
from forg_api.storage.index_repository import (
    IndexCandidate,
    IndexedFileState,
    RepositoryIndexRepository,
)


@pytest.fixture
def manager(tmp_path) -> Iterator[TaskManager]:
    database = Database(str(tmp_path / "forg-test.db"))
    database.initialize()
    yield TaskManager(TaskRepository(database))


@pytest.fixture
def client(manager: TaskManager) -> Iterator[TestClient]:
    app = FastAPI()
    sign_in(app)
    app.include_router(task_routes.router, prefix="/api/v1/tasks")
    orchestrator = AgentOrchestrator(manager)
    app.dependency_overrides[task_routes.get_orchestrator] = lambda: orchestrator
    app.dependency_overrides[task_routes.verify_task_repository] = lambda: None
    with TestClient(app) as test_client:
        yield test_client


def test_submit_persists_queued_task_with_timestamps(manager: TaskManager) -> None:
    task = manager.submit(TaskCreate(description="  Fix validation  "))

    assert task.description == "Fix validation"
    assert task.status is TaskStatus.QUEUED
    assert task.id
    assert task.created_at == task.updated_at
    assert manager.get(task.id) == task


def test_list_returns_persisted_tasks(manager: TaskManager) -> None:
    first = manager.submit(TaskCreate(description="First task"))
    second = manager.submit(TaskCreate(description="Second task"))

    tasks, total = manager.list()

    assert total == 2
    assert {task.id for task in tasks} == {first.id, second.id}


def test_valid_lifecycle_transitions_update_timestamp(manager: TaskManager) -> None:
    task = manager.submit(TaskCreate(description="Implement a change"))
    analyzing = manager.transition(task.id, TaskStatus.ANALYZING)
    planning = manager.transition(task.id, TaskStatus.PLANNING)

    assert analyzing.status is TaskStatus.ANALYZING
    assert planning.status is TaskStatus.PLANNING
    assert planning.updated_at >= analyzing.updated_at


def test_invalid_transition_is_rejected(manager: TaskManager) -> None:
    task = manager.submit(TaskCreate(description="Implement a change"))

    with pytest.raises(InvalidTaskTransitionError):
        manager.transition(task.id, TaskStatus.COMPLETED)


def test_completion_requires_verification(manager: TaskManager) -> None:
    task = manager.submit(TaskCreate(description="Verified work only"))
    for status in (
        TaskStatus.ANALYZING,
        TaskStatus.PLANNING,
        TaskStatus.EXECUTING,
        TaskStatus.TESTING,
    ):
        task = manager.transition(task.id, status)

    with pytest.raises(InvalidTaskTransitionError, match="verifier"):
        manager.transition(task.id, TaskStatus.COMPLETED)


def test_cancel_queued_task_and_reject_terminal_transition(manager: TaskManager) -> None:
    task = manager.submit(TaskCreate(description="Cancel this task"))

    cancelled = manager.cancel(task.id)

    assert cancelled.status is TaskStatus.CANCELLED
    assert manager.cancel(task.id).status is TaskStatus.CANCELLED
    with pytest.raises(InvalidTaskTransitionError):
        manager.transition(task.id, TaskStatus.ANALYZING)


def test_missing_task_is_reported(manager: TaskManager) -> None:
    with pytest.raises(TaskNotFoundError):
        manager.get("missing-task")


def test_task_endpoints_create_list_retrieve_and_cancel(client: TestClient) -> None:
    created_response = client.post(
        "/api/v1/tasks", json={"description": "Add a safe endpoint"}
    )
    assert created_response.status_code == 201
    created = created_response.json()
    assert created["status"] == "queued"

    list_response = client.get("/api/v1/tasks")
    assert list_response.status_code == 200
    assert list_response.json()["total"] == 1

    detail_response = client.get(f"/api/v1/tasks/{created['id']}")
    assert detail_response.status_code == 200
    assert detail_response.json()["id"] == created["id"]

    cancel_response = client.post(f"/api/v1/tasks/{created['id']}/cancel")
    assert cancel_response.status_code == 200
    assert cancel_response.json()["status"] == "cancelled"


def test_task_endpoint_validates_input_and_unknown_ids(client: TestClient) -> None:
    assert client.post("/api/v1/tasks", json={"description": "  "}).status_code == 422
    assert client.get("/api/v1/tasks/unknown").status_code == 404
    assert client.post("/api/v1/tasks/unknown/cancel").status_code == 404


def test_individual_delete_removes_terminal_task_and_task_owned_records(
    manager: TaskManager,
) -> None:
    task = manager.submit(TaskCreate(description="Delete this history"))
    manager.save_repository_inspection(
        task.id,
        RepositoryInspection(
            workspace_name="workspace",
            detected_languages=["Python"],
            frameworks=[],
            dependency_manifests=[],
            structure=[],
            important_files=[],
            inspected_source_files=[],
            test_files=[],
            test_commands=[],
            file_count=0,
        ),
    )
    manager.transition(task.id, TaskStatus.ANALYZING)
    manager.transition(task.id, TaskStatus.PLANNING)
    assert manager.repository.save_retrieval_status(task.id, "successful")
    assert manager.repository.save_plan(
        task.id, _test_plan(), manager.get(task.id).updated_at
    )
    manager.cancel(task.id)
    indexing = RepositoryIndexRepository(manager.repository.database)
    candidate = IndexCandidate(
        source_path="src/main.py",
        category="project-code",
        language="Python",
        content_hash="a" * 64,
        byte_size=20,
    )
    assert indexing.start_run(
        task.id, "project-repo", "repo", [candidate], discovered_files=1
    )
    manifest = IndexedFileState(
        project_id="project-repo",
        repository_id="repo",
        category="project-code",
        source_path="src/main.py",
        content_hash="a" * 64,
        language="Python",
        chunk_ids=["forg-existing-document"],
        indexed_at="2026-01-01T00:00:00+00:00",
    )
    indexing.save_file(manifest)

    manager.delete(task.id)

    with pytest.raises(TaskNotFoundError):
        manager.get(task.id)
    assert manager.repository.get_plan(task.id) is None
    assert manager.repository.get_repository_inspection(task.id) is None
    assert indexing.get_run(task.id) is None
    assert indexing.list_files("project-repo", "repo") == [manifest]


def _test_plan():
    from forg_api.agent.models import TaskPlan

    return TaskPlan.model_validate(
        {
            "summary": "Keep history removable.",
            "requirements": [],
            "repository_facts": [],
            "assumptions": [],
            "files_likely_affected": [],
            "implementation_steps": [{"order": 1, "action": "Verify deletion."}],
            "potential_risks": [],
            "verification_strategy": ["Run task persistence tests."],
            "clarifying_questions": [],
        }
    )


@pytest.mark.parametrize(
    "status",
    [
        TaskStatus.ANALYZING,
        TaskStatus.PLANNING,
        TaskStatus.EXECUTING,
        TaskStatus.TESTING,
    ],
)
def test_active_tasks_cannot_be_deleted(manager: TaskManager, status: TaskStatus) -> None:
    task = manager.submit(TaskCreate(description=f"Keep {status.value} task"))
    for next_status in (
        TaskStatus.ANALYZING,
        TaskStatus.PLANNING,
        TaskStatus.EXECUTING,
        TaskStatus.TESTING,
    ):
        task = manager.transition(task.id, next_status)
        if task.status is status:
            break

    with pytest.raises(ValueError, match="Active tasks cannot be deleted"):
        manager.delete(task.id)
    assert manager.get(task.id).status is status


def test_clear_history_only_deletes_terminal_tasks_and_preserves_manifests(
    manager: TaskManager,
) -> None:
    active = manager.submit(TaskCreate(description="Keep queued task"))
    completed_history = manager.submit(TaskCreate(description="Clear cancelled task"))
    manager.cancel(completed_history.id)
    failed_history = manager.submit(TaskCreate(description="Clear failed task"))
    manager.transition(failed_history.id, TaskStatus.FAILED, error="Expected test failure")

    deleted_count = manager.clear_history()

    assert deleted_count == 2
    assert manager.get(active.id).status is TaskStatus.QUEUED
    with pytest.raises(TaskNotFoundError):
        manager.get(completed_history.id)
    with pytest.raises(TaskNotFoundError):
        manager.get(failed_history.id)


def _planned(manager: TaskManager, description: str = "Planned task") -> str:
    task = manager.submit(TaskCreate(description=description))
    manager.transition(task.id, TaskStatus.ANALYZING)
    manager.transition(task.id, TaskStatus.PLANNING)
    manager.save_plan(task.id, _test_plan())
    return task.id


def _execution(manager: TaskManager, task_id: str) -> tuple[ExecutionRepository, str]:
    executions = ExecutionRepository(manager.repository.database)
    run = executions.create(ExecutionCreate(task_id=task_id, plan_digest="sha256:plan"))
    return executions, run.id


def _index_lease(manager: TaskManager, task_id: str) -> RepositoryIndexRepository:
    indexing = RepositoryIndexRepository(manager.repository.database)
    candidate = IndexCandidate(
        source_path="src/main.py",
        category="project-code",
        language="Python",
        content_hash="a" * 64,
        byte_size=20,
    )
    assert indexing.start_run(
        task_id, "project-repo", "repo", [candidate], discovered_files=1
    )
    return indexing


def test_queued_and_planned_tasks_can_be_deleted_and_stay_deleted(
    manager: TaskManager, client: TestClient
) -> None:
    queued = manager.submit(TaskCreate(description="Queued")).id
    planned = _planned(manager)
    other = _planned(manager, "Keep")

    for task_id in (queued, planned):
        response = client.delete(f"/api/v1/tasks/{task_id}")
        assert (response.status_code, response.json()) == (200, {"deleted": True})
        assert client.delete(f"/api/v1/tasks/{task_id}").status_code == 404

    # A new connection to the same file, as after a restart.
    reopened = TaskRepository(Database(manager.repository.database.path))
    assert [task.id for task in reopened.list()[0]] == [other]
    assert reopened.get_plan(other) is not None


def test_task_with_an_active_execution_is_never_deleted(manager: TaskManager) -> None:
    task_id = _planned(manager)
    executions, run_id = _execution(manager, task_id)

    with pytest.raises(ActiveTaskDeletionError, match="execution to stop"):
        manager.delete(task_id)
    result = manager.delete_many([task_id])
    assert result.deleted == [] and "execution" in result.kept[0].reason

    # A finished task whose execution a worker still holds is protected as well.
    claimed = executions.claim()
    assert claimed is not None and claimed.id == run_id
    manager.transition(task_id, TaskStatus.CANCELLED)
    with pytest.raises(ActiveTaskDeletionError):
        manager.delete(task_id)
    assert manager.clear_history() == 0
    assert executions.get(run_id) is not None

    executions.request_cancellation(run_id)
    with pytest.raises(ActiveTaskDeletionError):
        manager.delete(task_id)

    # Its worker is gone, so nothing would ever finish stopping it.
    with connection_scope(manager.repository.database) as connection:
        connection.execute(
            "UPDATE task_execution_runs SET lease_expires_at = ?",
            ("2020-01-01T00:00:00+00:00",),
        )
    manager.delete(task_id)
    assert executions.get(run_id) is None


def test_deleting_a_task_leaves_other_tasks_executions(manager: TaskManager) -> None:
    kept = _planned(manager, "Has an execution")
    executions, run_id = _execution(manager, kept)
    events = executions.list_events(run_id)

    manager.delete(_planned(manager))

    assert executions.get(run_id) is not None
    assert executions.list_events(run_id) == events


def test_task_is_kept_only_while_its_repository_is_being_indexed(
    manager: TaskManager,
) -> None:
    task_id = manager.submit(TaskCreate(description="Indexing")).id
    indexing = _index_lease(manager, task_id)
    with pytest.raises(ActiveTaskDeletionError, match="indexing"):
        manager.delete(task_id)

    # An indexer that crashed must not block deletion once its lease has expired.
    with connection_scope(manager.repository.database) as connection:
        connection.execute(
            "UPDATE repository_index_runs SET lease_expires_at = ?",
            ("2020-01-01T00:00:00+00:00",),
        )
    manager.delete(task_id)
    assert indexing.get_run(task_id) is None


def test_bulk_delete_reports_every_task(
    manager: TaskManager, client: TestClient
) -> None:
    planned = _planned(manager)
    queued = manager.submit(TaskCreate(description="Queued")).id
    planning = manager.submit(TaskCreate(description="Being planned")).id
    manager.transition(planning, TaskStatus.ANALYZING)
    untouched = _planned(manager, "Not selected")

    response = client.post(
        "/api/v1/tasks/bulk-delete",
        json={"task_ids": [planned, planning, "missing", queued, planned]},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["deleted"] == [planned, queued]
    assert [(item["task_id"], item["reason"].split(".")[0]) for item in body["kept"]] == [
        (planning, "Active tasks cannot be deleted"),
        ("missing", "Task not found"),
    ]
    assert {task.id for task in manager.list()[0]} == {planning, untouched}


@pytest.mark.parametrize(
    "body",
    [{}, {"task_ids": []}, {"task_ids": [""]}, {"task_ids": ["x"] * 101}, {"task_ids": "x"}],
)
def test_bulk_delete_rejects_invalid_requests(client: TestClient, body: dict) -> None:
    task = client.post("/api/v1/tasks", json={"description": "Keep"}).json()
    assert client.post("/api/v1/tasks/bulk-delete", json=body).status_code == 422
    assert client.get(f"/api/v1/tasks/{task['id']}").status_code == 200


def test_delete_endpoints_report_missing_and_active_tasks(
    client: TestClient, manager: TaskManager
) -> None:
    missing = client.delete("/api/v1/tasks/missing")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Task not found."

    task = client.post(
        "/api/v1/tasks", json={"description": "Do not delete active work"}
    ).json()
    manager.transition(task["id"], TaskStatus.ANALYZING)
    active_response = client.delete(f"/api/v1/tasks/{task['id']}")
    assert active_response.status_code == 409
    assert "Active tasks cannot be deleted" in active_response.json()["detail"]
    assert client.get(f"/api/v1/tasks/{task['id']}").status_code == 200


def test_clear_history_endpoint_keeps_active_tasks(client: TestClient) -> None:
    active = client.post(
        "/api/v1/tasks", json={"description": "Active task"}
    ).json()
    terminal = client.post(
        "/api/v1/tasks", json={"description": "Historical task"}
    ).json()
    assert client.post(f"/api/v1/tasks/{terminal['id']}/cancel").status_code == 200

    response = client.delete("/api/v1/tasks")

    assert response.status_code == 200
    assert response.json() == {"deleted_count": 1}
    assert client.get(f"/api/v1/tasks/{active['id']}").status_code == 200
    assert client.get(f"/api/v1/tasks/{terminal['id']}").status_code == 404


def test_repository_inspection_can_be_associated_with_and_retrieved_for_task(
    manager: TaskManager,
) -> None:
    inspection = RepositoryInspection(
        workspace_name="workspace",
        detected_languages=["Python"],
        frameworks=["FastAPI"],
        dependency_manifests=["pyproject.toml"],
        structure=["src/", "src/main.py"],
        important_files=["src/main.py"],
        inspected_source_files=[],
        test_files=["tests/test_main.py"],
        test_commands=["pytest"],
        file_count=2,
    )

    class StubInspector:
        def inspect(self) -> RepositoryInspection:
            return inspection

    app = FastAPI()
    sign_in(app)
    app.include_router(task_routes.router, prefix="/api/v1/tasks")
    orchestrator = AgentOrchestrator(manager)
    app.dependency_overrides[task_routes.get_orchestrator] = lambda: orchestrator
    app.dependency_overrides[task_routes.verify_task_repository] = lambda: None
    app.dependency_overrides[task_routes.get_repository_inspection_service] = (
        lambda: StubInspector()
    )

    with TestClient(app) as test_client:
        created = test_client.post(
            "/api/v1/tasks", json={"description": "Inspect and plan a route"}
        ).json()
        inspected = test_client.post(
            f"/api/v1/tasks/{created['id']}/repository/inspect"
        )
        retrieved = test_client.get(f"/api/v1/tasks/{created['id']}/repository")

    assert inspected.status_code == 200
    assert inspected.json()["detected_languages"] == ["Python"]
    assert retrieved.status_code == 200
    assert retrieved.json() == inspected.json()
    assert manager.get(created["id"]).status is TaskStatus.QUEUED


def test_repository_inspection_api_has_no_caller_supplied_workspace_path(
    manager: TaskManager,
) -> None:
    app = FastAPI()
    sign_in(app)
    app.include_router(task_routes.router, prefix="/api/v1/tasks")
    orchestrator = AgentOrchestrator(manager)
    app.dependency_overrides[task_routes.get_orchestrator] = lambda: orchestrator
    app.dependency_overrides[task_routes.verify_task_repository] = lambda: None
    app.dependency_overrides[task_routes.get_repository_inspection_service] = (
        lambda: None
    )

    with TestClient(app) as test_client:
        created = test_client.post(
            "/api/v1/tasks", json={"description": "Inspect a repository"}
        ).json()
        response = test_client.post(
            f"/api/v1/tasks/{created['id']}/repository/inspect",
            json={"path": str(manager.repository.database.path)},
        )

    assert response.status_code == 503
    assert "FORG_WORKSPACE_ROOT" in response.json()["detail"]
