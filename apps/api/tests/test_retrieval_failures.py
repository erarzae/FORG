"""Why retrieval gave the planner nothing, and the WSL path problem that caused it."""

import asyncio
from hashlib import sha256
import logging
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any

import pytest
from pinecone import errors

from forg_api.agent.models import TaskCreate, TaskPlan
from forg_api.agent.orchestrator import AgentOrchestrator
from forg_api.agent.task_manager import TaskManager
from forg_api.repositories import storage as snapshots
from forg_api.repository_inspection import LocalReadOnlyWorkspace, workspace as paths
from forg_api.repository_retrieval.service import RepositoryRetrievalService
from forg_api.storage.database import Database
from forg_api.storage.task_repository import TaskRepository
from test_repository_retrieval import FakeSearchKnowledge, MemoryWorkspace, make_match

SOURCE = "ROUTE = '/orders'\n"
SECRET = "pcsk_private-key-in-provider-text"


class RecordingPlanner:
    def __init__(self) -> None:
        self.contexts: list[str | None] = []

    async def plan(self, description: str, repository_context: str | None) -> TaskPlan:
        self.contexts.append(repository_context)
        return TaskPlan.model_validate(
            {
                "summary": "Change the route.",
                "requirements": [],
                "repository_facts": [],
                "assumptions": [],
                "files_likely_affected": [],
                "implementation_steps": [{"order": 1, "action": "Change it."}],
                "potential_risks": [],
                "verification_strategy": ["Run the tests."],
                "clarifying_questions": [],
            }
        )


def plan(tmp_path: Path, workspace: Any, knowledge: Any):
    """Plan one task; return its saved plan and what the planner received."""
    database = Database(str(tmp_path / "forg.db"))
    database.initialize()
    planner = RecordingPlanner()
    orchestrator = AgentOrchestrator(
        TaskManager(TaskRepository(database)),
        planner,
        RepositoryRetrievalService(workspace, knowledge, "ada"),
    )
    task = orchestrator.submit(TaskCreate(description="Change the orders route"))
    asyncio.run(orchestrator.plan_task(task.id))
    return orchestrator.get_plan(task.id), planner.contexts[0]


def test_found_context_reaches_the_planner(tmp_path: Path) -> None:
    knowledge = FakeSearchKnowledge({"project-code": [make_match("src/api.py", SOURCE)]})
    saved, received = plan(tmp_path, MemoryWorkspace({"src/api.py": SOURCE}), knowledge)

    assert saved.retrieval_status == "successful"
    assert [source.source_path for source in saved.context.sources] == ["src/api.py"]
    assert saved.context.retrieval_message is None
    assert "File: src/api.py" in received and SOURCE in received


def test_no_index_and_outdated_index_are_empty_results_not_failures(tmp_path: Path) -> None:
    workspace = MemoryWorkspace({"src/api.py": "ROUTE = '/changed'\n"})
    outdated = FakeSearchKnowledge({"project-code": [make_match("src/api.py", SOURCE)]})
    for name, knowledge, expected in (
        ("none", FakeSearchKnowledge(), "no indexed content"),
        ("old", outdated, "Index the repository again"),
    ):
        (tmp_path / name).mkdir()
        saved, received = plan(tmp_path / name, workspace, knowledge)
        assert saved.retrieval_status == "no_results"
        assert expected in saved.context.retrieval_message
        assert received is None


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (errors.UnauthorizedError(message=SECRET), "rejected the API key"),
        (errors.ForbiddenError(message=SECRET), "permission"),
        (errors.NotFoundError(message=SECRET), "index was not found"),
        (errors.RateLimitError(message=SECRET), "limit was reached"),
        (errors.ServiceError(message=SECRET), "internal error"),
        (errors.ApiError(message=SECRET, status_code=400), "rejected the request"),
        (errors.PineconeTimeoutError(SECRET), "in time"),
        (errors.PineconeConnectionError(SECRET), "could not be reached"),
        (ValueError(SECRET), "failed unexpectedly"),
    ],
)
def test_failures_are_explained_without_provider_text(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, error: Exception, expected: str
) -> None:
    knowledge = FakeSearchKnowledge()
    knowledge.error = error
    with caplog.at_level(logging.WARNING):
        saved, received = plan(tmp_path, MemoryWorkspace({}), knowledge)

    assert saved.retrieval_status == "unavailable"
    assert expected in saved.context.retrieval_message
    assert type(error).__name__ in caplog.text
    assert SECRET not in caplog.text + saved.model_dump_json()
    assert received is None


def test_missing_workspace_is_named_as_the_reason(tmp_path: Path) -> None:
    knowledge = FakeSearchKnowledge()
    saved, _ = plan(tmp_path, None, knowledge)
    assert saved.retrieval_status == "unavailable"
    assert "FORG_WORKSPACE_ROOT" in saved.context.retrieval_message
    assert knowledge.calls == []


# --- One .env for Windows and WSL ----------------------------------------------


def on(monkeypatch: pytest.MonkeyPatch, system: str, release: str) -> None:
    monkeypatch.setattr(
        paths,
        "platform",
        SimpleNamespace(system=lambda: system, release=lambda: release),
    )


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        ("C:/Users/Dev/Forg", "/mnt/c/Users/Dev/Forg"),
        (r"D:\work\Forg", "/mnt/d/work/Forg"),
        ("/home/dev/forg", "/home/dev/forg"),
        ("C:relative", "C:relative"),
        ("relative/c:/x", "relative/c:/x"),
    ],
)
def test_windows_paths_are_translated_in_wsl_only(
    monkeypatch: pytest.MonkeyPatch, configured: str, expected: str
) -> None:
    on(monkeypatch, "Linux", "6.18.58.1-microsoft-standard-WSL2")
    assert paths.local_path(configured) == Path(expected)
    for system, release in (("Windows", "11"), ("Linux", "6.8.0-generic")):
        on(monkeypatch, system, release)
        assert paths.local_path(configured) == Path(configured)


def test_a_directory_has_the_same_identity_in_windows_and_wsl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pathlib import PurePosixPath

    on(monkeypatch, "Linux", "6.18.58.1-microsoft-standard-WSL2")
    for posix, windows in (
        ("/mnt/c/Users/Dev/Forg", r"C:\Users\Dev\Forg"),
        ("/mnt/c", "C:\\"),
        ("/home/dev/forg", "/home/dev/forg"),
        ("/mnt/wsl/forg", "/mnt/wsl/forg"),
    ):
        found = paths._identity_path(PurePosixPath(posix))
        assert found.casefold() == windows.casefold()


def test_workspace_and_snapshot_storage_use_the_translated_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for module in (paths, snapshots):
        monkeypatch.setattr(module, "local_path", lambda _: tmp_path)
    monkeypatch.setattr(paths, "_identity_path", lambda _: r"C:\Project")

    workspace = LocalReadOnlyWorkspace("C:/project")
    assert workspace.workspace_name == tmp_path.name
    assert workspace.repository_id == sha256(rb"c:\project").hexdigest()[:32]

    # Snapshots must still be refused a place inside the workspace.
    with pytest.raises(snapshots.RepositoryStorageError, match="isolated"):
        snapshots.LocalRepositorySnapshotStorage(
            tmp_path / "snapshots",
            application_source_root=Path(__file__).parent,
            workspace_root="C:/project",
        )


@pytest.mark.skipif(sys.platform != "linux", reason="needs a WSL mount")
def test_windows_root_opens_in_real_wsl() -> None:
    here = Path(__file__).resolve().parent
    if not paths.running_in_wsl() or here.parts[:2] != ("/", "mnt"):
        pytest.skip("not on a Windows drive in WSL")
    windows = f"{here.parts[2].upper()}:/" + "/".join(here.parts[3:])
    opened = LocalReadOnlyWorkspace(windows)
    assert opened.repository_id == LocalReadOnlyWorkspace(here).repository_id
    assert opened.read_text(Path(__file__).name, 128_000)
