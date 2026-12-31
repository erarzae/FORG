import asyncio
from collections.abc import Sequence
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from conftest import sign_in
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openai import APIConnectionError, AuthenticationError, RateLimitError
from pydantic import SecretStr, ValidationError

from forg_api.agent.models import PlannedFile, TaskCreate, TaskPlan
from forg_api.agent.orchestrator import AgentOrchestrator
from forg_api.agent.planner import (
    GroundedPlanner,
    PlannerAuthenticationError,
    PlannerInvalidResponseError,
    PlannerProviderError,
    PlannerQuotaError,
    PlannerRateLimitError,
    PlannerTimeoutError,
    PlannerTransientError,
    PlannerUnavailableError,
)
from forg_api.agent.providers.openai_provider import OpenAIPlanningProvider
from forg_api.agent.state import TaskStatus
from forg_api.agent.task_manager import TaskManager
from forg_api.api.v1.routes import tasks as task_routes
from forg_api.core.config import Settings
from forg_api.storage.database import Database
from forg_api.storage.task_repository import TaskRepository
from forg_api.repository_inspection.models import (
    InspectedSourceFile,
    RepositoryInspection,
)


def valid_plan(**overrides: object) -> TaskPlan:
    payload: dict[str, object] = {
        "summary": "Add a validated health endpoint response.",
        "requirements": ["Keep the route versioned."],
        "repository_facts": [],
        "assumptions": [],
        "files_likely_affected": [],
        "implementation_steps": [
            {"order": 1, "action": "Inspect the current API route."},
            {"order": 2, "action": "Add response validation and tests."},
        ],
        "potential_risks": [],
        "verification_strategy": ["Run the backend test suite."],
        "clarifying_questions": [],
    }
    payload.update(overrides)
    return TaskPlan.model_validate(payload)


def mock_client(output: object) -> SimpleNamespace:
    parse = AsyncMock(return_value=SimpleNamespace(output_parsed=output))
    return SimpleNamespace(responses=SimpleNamespace(parse=parse))


def test_openai_settings_use_backend_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key-not-real")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-test-model")

    settings = Settings(_env_file=None)

    assert settings.openai_api_key == SecretStr("test-key-not-real")
    assert settings.openai_model == "gpt-test-model"


def test_provider_rejects_missing_api_key() -> None:
    provider = OpenAIPlanningProvider(api_key=None, model="gpt-test-model")

    with pytest.raises(PlannerUnavailableError, match="OPENAI_API_KEY"):
        asyncio.run(provider.create_plan("Describe a change"))


def test_structured_plan_validation_rejects_invalid_order() -> None:
    with pytest.raises(ValidationError, match="consecutive order"):
        valid_plan(
            implementation_steps=[
                {"order": 2, "action": "First step"},
            ]
        )


def test_openai_responses_parse_returns_structured_plan() -> None:
    expected = valid_plan()
    client = mock_client(expected)
    provider = OpenAIPlanningProvider(
        api_key="test-key",
        model="gpt-test-model",
        client=client,
    )
    planner = GroundedPlanner(provider)

    result = asyncio.run(
        planner.plan(
            "Add a validated health endpoint response.",
            repository_context=None,
        )
    )

    assert result == expected
    call = client.responses.parse.await_args.kwargs
    assert call["model"] == "gpt-test-model"
    assert call["text_format"] is TaskPlan
    assert "untrusted data" in call["instructions"]
    assert "Add a validated health endpoint response." in call["input"]


def test_plan_rejects_unsubstantiated_repository_files() -> None:
    ungrounded = valid_plan(
        repository_facts=[
            {"fact": "There is an API module.", "evidence": "src/api.py"}
        ]
    )
    planner = GroundedPlanner(
        OpenAIPlanningProvider(
            api_key="test-key", model="gpt-test-model", client=mock_client(ungrounded)
        )
    )

    with pytest.raises(PlannerInvalidResponseError, match="repository fact"):
        asyncio.run(planner.plan("Improve API", repository_context="No files listed."))


def test_new_project_allows_safe_proposed_files_without_repository_context() -> None:
    proposed_file = {
        "path": "src/forg_api/validation.py",
        "reason": "Add the requested validation behavior.",
        "basis": "proposed_new_file",
        "evidence": "Proposed addition to implement the requested validation behavior.",
    }
    expected = valid_plan(files_likely_affected=[proposed_file])

    class StubProvider:
        async def create_plan(
            self, task_description: str, repository_context: str | None = None
        ) -> TaskPlan:
            assert repository_context is None
            return expected

    result = asyncio.run(
        GroundedPlanner(StubProvider()).plan("Add validation behavior.")
    )

    assert result.files_likely_affected[0].basis == "proposed_new_file"
    assert result.files_likely_affected[0].path == "src/forg_api/validation.py"


def test_existing_repository_requires_evidence_for_existing_files_but_allows_additions() -> None:
    context = "Existing module: apps/api/src/forg_api/planner.py"
    expected = valid_plan(
        files_likely_affected=[
            {
                "path": "apps/api/src/forg_api/planner.py",
                "reason": "Update the existing planner validation.",
                "basis": "repository_context",
                "evidence": "Existing module: apps/api/src/forg_api/planner.py",
            },
            {
                "path": "apps/api/src/forg_api/path_safety.py",
                "reason": "Add safe planned-path validation.",
                "basis": "proposed_new_file",
                "evidence": "Proposed addition to validate planned paths.",
            },
        ]
    )

    class StubProvider:
        async def create_plan(
            self, task_description: str, repository_context: str | None = None
        ) -> TaskPlan:
            return expected

    result = asyncio.run(
        GroundedPlanner(StubProvider()).plan("Add path safety.", context)
    )

    assert [item.basis for item in result.files_likely_affected] == [
        "repository_context",
        "proposed_new_file",
    ]


def test_existing_repository_rejects_unsubstantiated_existing_file() -> None:
    expected = valid_plan(
        files_likely_affected=[
            {
                "path": "apps/api/src/missing.py",
                "reason": "Modify a presumed existing module.",
                "basis": "task_description",
                "evidence": "Modify apps/api/src/missing.py",
            }
        ]
    )

    class StubProvider:
        async def create_plan(
            self,
            task_description: str,
            repository_context: str | None = None,
            problems: Sequence[str] = (),
        ) -> TaskPlan:
            return expected

    with pytest.raises(PlannerInvalidResponseError, match="Existing repository files"):
        asyncio.run(
            GroundedPlanner(StubProvider()).plan(
                "Modify apps/api/src/missing.py",
                "The repository context does not contain that path.",
            )
        )


@pytest.mark.parametrize(
    "path",
    [
        "../outside.py",
        "src/../../outside.py",
        "/etc/passwd",
        "C:/outside.py",
        r"src\\outside.py",
        "//server/share/file.py",
        "src/CON.txt",
    ],
)
def test_planned_files_reject_unsafe_paths(path: str) -> None:
    with pytest.raises(ValidationError):
        PlannedFile(
            path=path,
            reason="A proposed file.",
            basis="proposed_new_file",
            evidence="Proposed addition.",
        )


@pytest.mark.parametrize(
    ("provider_error", "expected_error"),
    [
        (
            lambda request, response: AuthenticationError(
                "bad key", response=response, body=None
            ),
            PlannerAuthenticationError,
        ),
        (
            lambda request, response: RateLimitError(
                "rate limited", response=response, body=None
            ),
            PlannerRateLimitError,
        ),
        (
            lambda request, response: APIConnectionError(
                message="network failure", request=request
            ),
            PlannerProviderError,
        ),
    ],
)
def test_openai_api_errors_are_translated(
    provider_error,
    expected_error: type[Exception],
) -> None:
    request = httpx.Request("POST", "https://api.openai.com/v1/responses")
    response = httpx.Response(429, request=request)
    client = mock_client(None)
    client.responses.parse.side_effect = provider_error(request, response)
    provider = OpenAIPlanningProvider(
        api_key="test-key", model="gpt-test-model", client=client
    )

    with pytest.raises(expected_error):
        asyncio.run(provider.create_plan("A task"))


def test_existing_task_database_is_migrated_without_data_loss(tmp_path) -> None:
    path = tmp_path / "existing.db"
    with sqlite3.connect(path) as connection:
        connection.execute(
            """
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY,
                description TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                error TEXT
            )
            """
        )
        connection.execute(
            "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?)",
            (
                "existing-id",
                "Previously saved task",
                "queued",
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00",
                None,
            ),
        )

    database = Database(str(path))
    database.initialize()
    repository = TaskRepository(database)

    assert repository.get("existing-id").description == "Previously saved task"
    assert repository.get_plan("existing-id") is None
    with sqlite3.connect(path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(tasks)")}
    assert "plan_json" in columns


def test_orchestrator_persists_real_planner_result_and_stops_at_planning(tmp_path) -> None:
    database = Database(str(tmp_path / "planning.db"))
    database.initialize()
    manager = TaskManager(TaskRepository(database))
    task = manager.submit(TaskCreate(description="Write a testable plan."))
    plan = valid_plan()

    class StubPlanner:
        async def plan(self, task_description: str, repository_context: str | None = None):
            assert task_description == task.description
            return plan

    orchestrator = AgentOrchestrator(manager, StubPlanner())
    response = asyncio.run(orchestrator.plan_task(task.id))

    assert response.plan == plan
    assert manager.get(task.id).status is TaskStatus.PLANNING
    assert orchestrator.get_plan(task.id).plan == plan


def test_saved_repository_inspection_is_supplied_to_planner(tmp_path) -> None:
    database = Database(str(tmp_path / "inspection-planner.db"))
    database.initialize()
    manager = TaskManager(TaskRepository(database))
    task = manager.submit(TaskCreate(description="Improve the existing health route."))
    inspection = RepositoryInspection(
        workspace_name="demo",
        detected_languages=["Python"],
        frameworks=["FastAPI"],
        dependency_manifests=["pyproject.toml"],
        structure=["src/", "src/api.py"],
        important_files=["src/api.py"],
        inspected_source_files=[
            InspectedSourceFile(
                path="src/api.py",
                content="Existing route: src/api.py\n",
            )
        ],
        file_count=1,
    )
    manager.save_repository_inspection(task.id, inspection)

    class StubPlanner:
        async def plan(
            self, task_description: str, repository_context: str | None = None
        ) -> TaskPlan:
            assert repository_context is not None
            assert "Languages: Python" in repository_context
            assert "Source file: src/api.py" in repository_context
            assert "Existing route: src/api.py" in repository_context
            return valid_plan()

    orchestrator = AgentOrchestrator(manager, StubPlanner())
    response = asyncio.run(orchestrator.plan_task(task.id))

    assert response.plan == valid_plan()
    assert manager.get_repository_inspection(task.id) == inspection


def test_failed_planning_is_persisted_as_failed_task(tmp_path) -> None:
    database = Database(str(tmp_path / "failure.db"))
    database.initialize()
    manager = TaskManager(TaskRepository(database))
    task = manager.submit(TaskCreate(description="Plan this safely."))

    class FailingPlanner:
        async def plan(self, task_description: str, repository_context: str | None = None):
            raise PlannerUnavailableError("OpenAI planning is not configured.")

    orchestrator = AgentOrchestrator(manager, FailingPlanner())

    with pytest.raises(PlannerUnavailableError):
        asyncio.run(orchestrator.plan_task(task.id))
    failed = manager.get(task.id)
    assert failed.status is TaskStatus.FAILED
    assert failed.error == "OpenAI planning is not configured."


def test_plan_api_generates_retrieves_and_rejects_duplicate_request(tmp_path) -> None:
    database = Database(str(tmp_path / "plan-api.db"))
    database.initialize()
    manager = TaskManager(TaskRepository(database))
    expected_plan = valid_plan()

    class StubPlanner:
        calls = 0

        async def plan(self, task_description: str, repository_context: str | None = None):
            self.calls += 1
            return expected_plan

    stub_planner = StubPlanner()
    orchestrator = AgentOrchestrator(manager, stub_planner)
    app = FastAPI()
    sign_in(app)
    app.include_router(task_routes.router, prefix="/api/v1/tasks")
    app.dependency_overrides[task_routes.get_orchestrator] = lambda: orchestrator
    app.dependency_overrides[task_routes.verify_task_repository] = lambda: None

    with TestClient(app) as client:
        created = client.post(
            "/api/v1/tasks", json={"description": "Build an implementation plan"}
        ).json()
        planned = client.post(f"/api/v1/tasks/{created['id']}/plan", json={})
        retrieved = client.get(f"/api/v1/tasks/{created['id']}/plan")
        duplicate = client.post(f"/api/v1/tasks/{created['id']}/plan", json={})

    assert planned.status_code == 200
    assert planned.json()["status"] == "planning"
    assert planned.json()["plan"]["summary"] == expected_plan.summary
    assert retrieved.status_code == 200
    assert retrieved.json()["plan"] == planned.json()["plan"]
    assert duplicate.status_code == 409
    assert stub_planner.calls == 1


def test_plan_api_returns_configuration_error_without_claiming_success(tmp_path) -> None:
    database = Database(str(tmp_path / "missing-provider.db"))
    database.initialize()
    manager = TaskManager(TaskRepository(database))

    class MissingProvider:
        async def plan(self, task_description: str, repository_context: str | None = None):
            raise PlannerUnavailableError(
                "OpenAI planning is not configured. Set OPENAI_API_KEY on the backend."
            )

    orchestrator = AgentOrchestrator(manager, MissingProvider())
    app = FastAPI()
    sign_in(app)
    app.include_router(task_routes.router, prefix="/api/v1/tasks")
    app.dependency_overrides[task_routes.get_orchestrator] = lambda: orchestrator
    app.dependency_overrides[task_routes.verify_task_repository] = lambda: None

    with TestClient(app) as client:
        created = client.post(
            "/api/v1/tasks", json={"description": "Plan a safe change"}
        ).json()
        response = client.post(f"/api/v1/tasks/{created['id']}/plan", json={})

    assert response.status_code == 503
    assert manager.get(created["id"]).status is TaskStatus.FAILED
    assert "OPENAI_API_KEY" in manager.get(created["id"]).error


@pytest.mark.parametrize(
    ("planner_error", "expected_status", "expected_detail"),
    [
        (
            PlannerTransientError(
                "Gemini is temporarily busy after several attempts. Please try again shortly."
            ),
            503,
            "Gemini is temporarily busy after several attempts.",
        ),
        (
            PlannerRateLimitError(
                "Gemini rate limit reached. Try planning again later."
            ),
            429,
            "Gemini rate limit reached.",
        ),
    ],
)
def test_plan_api_returns_provider_retry_failure_category(
    tmp_path,
    planner_error: Exception,
    expected_status: int,
    expected_detail: str,
) -> None:
    database = Database(str(tmp_path / f"provider-{expected_status}.db"))
    database.initialize()
    manager = TaskManager(TaskRepository(database))

    class FailingPlanner:
        async def plan(self, task_description: str, repository_context: str | None = None):
            raise planner_error

    orchestrator = AgentOrchestrator(manager, FailingPlanner())
    app = FastAPI()
    sign_in(app)
    app.include_router(task_routes.router, prefix="/api/v1/tasks")
    app.dependency_overrides[task_routes.get_orchestrator] = lambda: orchestrator
    app.dependency_overrides[task_routes.verify_task_repository] = lambda: None

    with TestClient(app) as client:
        created = client.post(
            "/api/v1/tasks", json={"description": "Plan a safe change"}
        ).json()
        response = client.post(f"/api/v1/tasks/{created['id']}/plan", json={})

    assert response.status_code == expected_status
    assert expected_detail in response.json()["detail"]
    assert manager.get(created["id"]).error == str(planner_error)


@pytest.mark.parametrize(
    ("path", "evidence", "grounded"),
    [
        ("src/store.js", "- src/store.js", True),
        ("src/store.js", "class TaskStore {", True),  # Quoted from inside the file.
        ("store.js", "class TaskStore {", False),
        ("src/store.jsx", "class TaskStore {", False),
        ("src/missing.js", "class TaskStore {", False),
        ("src/store.js", "class Invented {", False),
        ("src/store.js", " ", False),
    ],
)
def test_an_existing_file_needs_its_path_and_a_real_quote(
    path: str, evidence: str, grounded: bool
) -> None:
    context = "- src/store.js\nSource file: src/store.js\n```\nclass TaskStore {\n```"
    plan = TaskPlan.model_construct(
        repository_facts=[],
        files_likely_affected=[
            SimpleNamespace(path=path, evidence=evidence, basis="repository_context", reason="r")
        ],
    )
    if grounded:
        GroundedPlanner._validate_grounding(plan, "Task", context)
    else:
        with pytest.raises(PlannerInvalidResponseError):
            GroundedPlanner._validate_grounding(plan, "Task", context)


CONTEXT = "Source file: a.js\n```\nconst a = 1;\nconst b = 2;\n```"


def fact_plan(*evidence: str) -> TaskPlan:
    return valid_plan(
        repository_facts=[{"fact": f"Fact {n}", "evidence": e} for n, e in enumerate(evidence)]
    )


class Answers:
    """Gives one prepared answer after another and keeps what it was told."""

    def __init__(self, *answers: TaskPlan | Exception) -> None:
        self.answers = list(answers)
        self.problems: list[tuple[str, ...]] = []

    async def create_plan(
        self, task: str, context: str | None = None, problems: Sequence[str] = ()
    ) -> TaskPlan:
        assert (task, context) == ("Task", CONTEXT)
        self.problems.append(tuple(problems))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def test_a_misquoted_plan_is_corrected_and_checked_again() -> None:
    # A closing fence that is not there, which is what Gemini did in a real run.
    provider = Answers(fact_plan("const a = 1;\n```", "const b = 2;", "a = 3"), fact_plan("const a = 1;"))
    plan = asyncio.run(GroundedPlanner(provider).plan("Task", CONTEXT))
    assert plan.repository_facts[0].evidence == "const a = 1;"
    first, second = provider.problems
    assert first == () and len(second) == 2  # Every wrong excerpt, and only those.
    assert "Fact 0" in second[0] and "Fact 2" in second[1] and "exact excerpt" in second[0]


@pytest.mark.parametrize("evidence", ["const a = 1;\n```", "const a  = 1;", "...", "", " \n"])
def test_grounding_is_never_loosened(evidence: str) -> None:
    provider = Answers(*[fact_plan(evidence)] * 5)
    with pytest.raises(PlannerInvalidResponseError, match="without matching evidence"):
        asyncio.run(GroundedPlanner(provider).plan("Task", CONTEXT))
    assert len(provider.problems) == 3


def test_a_malformed_answer_is_asked_for_again_but_an_outage_is_not() -> None:
    malformed = PlannerInvalidResponseError("It did not match the required structure.")
    provider = Answers(malformed, fact_plan("const a = 1;"))
    asyncio.run(GroundedPlanner(provider).plan("Task", CONTEXT))
    assert provider.problems[1] == ("It did not match the required structure.",)
    for error in (PlannerRateLimitError("x"), PlannerTimeoutError("x"), PlannerQuotaError("x")):
        provider = Answers(error, fact_plan("const a = 1;"))
        with pytest.raises(type(error)):
            asyncio.run(GroundedPlanner(provider).plan("Task", CONTEXT))
        assert len(provider.problems) == 1


def test_what_the_model_is_told_is_bounded() -> None:
    provider = Answers(fact_plan(*["x" * 5_000] * 20), fact_plan("const a = 1;"))
    asyncio.run(GroundedPlanner(provider).plan("Task", CONTEXT))
    assert len(provider.problems[1]) == 10
    assert all(len(problem) < 700 for problem in provider.problems[1])


def test_openai_is_told_why_a_plan_was_refused() -> None:
    client = mock_client(valid_plan())
    provider = OpenAIPlanningProvider(api_key="test-key", model="gpt-test-model", client=client)
    asyncio.run(provider.create_plan("Task", CONTEXT, ["Fact 1 is wrong."]))
    sent = json.loads(client.responses.parse.await_args.kwargs["input"])
    assert sent["previous_plan_refused_because"] == ["Fact 1 is wrong."]
