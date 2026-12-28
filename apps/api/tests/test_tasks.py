from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from forg_api.agent.models import TaskCreate
from forg_api.agent.orchestrator import AgentOrchestrator
from forg_api.agent.state import TaskStatus
from forg_api.agent.task_manager import (
    InvalidTaskTransitionError,
    TaskManager,
    TaskNotFoundError,
)
from forg_api.api.v1.routes import tasks as task_routes
from forg_api.storage.database import Database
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
    app.include_router(task_routes.router, prefix="/api/v1/tasks")
    orchestrator = AgentOrchestrator(manager)
    app.dependency_overrides[task_routes.get_orchestrator] = lambda: orchestrator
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
        TaskStatus.QUEUED,
        TaskStatus.ANALYZING,
        TaskStatus.PLANNING,
        TaskStatus.EXECUTING,
        TaskStatus.TESTING,
    ],
)
def test_active_tasks_cannot_be_deleted(manager: TaskManager, status: TaskStatus) -> None:
    task = manager.submit(TaskCreate(description=f"Keep {status.value} task"))
    if status is not TaskStatus.QUEUED:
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


def test_delete_endpoints_report_missing_and_active_tasks(client: TestClient) -> None:
    missing = client.delete("/api/v1/tasks/missing")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Task not found."

    task = client.post(
        "/api/v1/tasks", json={"description": "Do not delete active work"}
    ).json()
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
    app.include_router(task_routes.router, prefix="/api/v1/tasks")
    orchestrator = AgentOrchestrator(manager)
    app.dependency_overrides[task_routes.get_orchestrator] = lambda: orchestrator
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
    app.include_router(task_routes.router, prefix="/api/v1/tasks")
    orchestrator = AgentOrchestrator(manager)
    app.dependency_overrides[task_routes.get_orchestrator] = lambda: orchestrator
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
