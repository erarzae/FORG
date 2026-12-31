"""Coding executions through the API, with a scripted model.

The sandbox is a directory on this computer in which FORG's real scripts and the real Git
run. Only the repository's own commands are scripted.
"""

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
from pydantic import ValidationError
import pytest

from forg_api.agent.models import TaskCreate, TaskPlan
from forg_api.agent.planner import PlannerTransientError
from forg_api.agent.state import TaskStatus
from forg_api.agent.task_manager import TaskManager
from forg_api.api.v1.router import api_router
from forg_api.api.v1.routes import executions as routes
from forg_api.api.v1.routes import tasks as task_routes
from forg_api.auth.dependencies import get_account_service, require_identity
from forg_api.auth.accounts import AccountService
from forg_api.core.config import Settings
from forg_api.execution import service as service_module
from forg_api.execution.changes import ProposedChanges
from forg_api.execution.coding import CodingService, CodingWorker, shown_output
from forg_api.execution.connectivity import ConnectivityCheckService, ConnectivityCheckWorker
from forg_api.execution.lifecycle import SandboxLifecycleWorker
from forg_api.execution.models import ExecutionKind, ExecutionState
from forg_api.execution.probe import Probe, _change, _fixture_bundle
from forg_api.execution.recovery import ExecutionRecovery
from forg_api.execution.sandbox import SandboxCommand, SandboxCommandResult, SandboxTimeoutError
from forg_api.execution.sandbox.fake_provider import FakeCommandOutcome, FakeSandboxProvider
from forg_api.execution.sandbox.ledger import SandboxLedgerState
from forg_api.execution.sandbox.models import (
    RUN_USER,
    RepositorySandboxCommand,
    RootSandboxCommand,
    SandboxFile,
)
from forg_api.execution.sandbox.provisioning import SandboxProvisioningService
from forg_api.execution.specification import (
    CodingSpecification,
    SpecificationInvalidError,
    parse_specification,
)
from forg_api.repositories.github import GitHubIntakeError
from forg_api.repositories.workspaces import TaskWorkspaceResolver
from forg_api.storage.database import connection_scope
from forg_api.storage.execution_repository import ExecutionLeaseLostError, ExecutionRepository
from forg_api.storage.repository_repository import RepositoryRepository
from forg_api.storage.sandbox_repository import SandboxLedger
from forg_api.storage.specification_repository import SpecificationRepository
from forg_api.storage.task_repository import TaskRepository
from test_repository_transfer import Snapshots

pytestmark = pytest.mark.skipif(
    not Path("/usr/bin/git").exists(), reason="Needs Linux and Git."
)

FILES = {
    "server.js": b"const port = 1;\nlisten(port);\n",
    "lib/old.js": b"unused();\n",
    "README.md": b"# Demo\n",
    "package.json": b'{"scripts": {"test": "node --test", "build": "node build.js", "lint": "eslint ."}}',
    ".env": b"TOKEN=never-shown-to-anyone\n",
    "config.js": b"module.exports = 'ghp_" + b"a1" * 18 + b"';\n",
}
PLAN = {
    "summary": "Change the port",
    "requirements": [],
    "repository_facts": [],
    "assumptions": [],
    "files_likely_affected": [
        {"path": p, "reason": "r", "basis": "proposed_new_file", "evidence": "e"}
        for p in ("server.js", "lib/port.js", ".env", ".github/workflows/ci.yml")
    ],
    "implementation_steps": [{"order": 1, "action": "Edit"}],
    "potential_risks": [],
    "verification_strategy": ["Check"],
    "clarifying_questions": [],
}
GOOD = {
    "summary": "Moved the port.",
    "changes": [
        {"path": "lib/port.js", "action": "create", "content": "module.exports = 2;\n"},
        {
            "path": "server.js",
            "action": "modify",
            "edits": [{"find": "const port = 1;", "replace": "const port = 2;"}],
        },
    ],
}
FIX = {
    "summary": "Corrected the port.",
    "changes": [
        {
            "path": "server.js",
            "action": "modify",
            "edits": [{"find": "port = 2", "replace": "port = 3"}],
        }
    ],
}
OUTSIDE = {"summary": "x", "changes": [{"path": "README.md", "action": "delete"}]}
BODY = {
    "files": ["server.js", "lib/port.js"],
    "checks": [{"argv": ["npm", "run", "build"]}, {"argv": ["npm", "run", "test"]}],
    "check_syntax": False,
    "max_repairs": 1,
}
FAILED = FakeCommandOutcome(exit_code=1, stdout="1 failing", stderr="boom")


class Model:
    model = "scripted"

    def __init__(self) -> None:
        self.answers: list[Any] = [GOOD]
        self.requests: list[dict[str, Any]] = []

    async def propose_changes(self, request: dict[str, Any]) -> ProposedChanges:
        self.requests.append(json.loads(json.dumps(request)))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        if callable(answer):
            answer = await answer()
        return ProposedChanges.model_validate(answer)


class LocalSandbox(FakeSandboxProvider):
    """Runs FORG's own scripts for real below one directory of this computer."""

    def __init__(self, root: Path) -> None:
        super().__init__()
        self.root = root
        self.commands: list[SandboxCommand] = []
        self.during_check: Callable[[Path], object] = lambda workspace: None
        self.change_output: Callable[[str], str] = lambda output: output

    def place(self, value: str) -> str:
        if value == RUN_USER:
            return f"{os.getuid()}:{os.getgid()}"
        return f"{self.root}{value}" if value.startswith(("/var/lib/forg", "/workspace")) else value

    async def write_file(self, sandbox_id: str, file: SandboxFile) -> None:
        await super().write_file(sandbox_id, file)
        target = Path(self.place(file.path))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(file.content)

    async def execute(self, sandbox_id: str, command: SandboxCommand) -> SandboxCommandResult:
        self.commands.append(command)
        if not isinstance(command, RootSandboxCommand):
            self.during_check(self.root / "workspace")
            return await super().execute(sandbox_id, command)
        shell, option, script, *arguments = command.argv
        done = subprocess.run(
            [shell, option, script, *map(self.place, arguments)], capture_output=True
        )
        assert done.stderr == b"", done.stderr
        self.set_outcome(
            command.argv,
            FakeCommandOutcome(done.returncode, self.change_output(done.stdout.decode())),
        )
        if "forg-install" in command.argv:
            return await super().execute(
                sandbox_id, RootSandboxCommand(argv=("done",), timeout_seconds=1)
            )
        return await super().execute(sandbox_id, command)


class Access:
    """GitHub's answer about the repository, which a test can change at any time."""

    def __init__(self) -> None:
        self.problem: str | None = None
        self.asked: list[tuple[str, str]] = []

    def require_access(self, user_id: str, record: Any) -> None:
        self.asked.append((user_id, record.id))
        if self.problem:
            raise GitHubIntakeError(self.problem, "detail from GitHub", 409)


class World:
    """An ordinary developer, who is no administrator, with a repository from the App."""

    def __init__(self, path: Path) -> None:
        self.settings = Settings(
            _env_file=None, database_path=str(path / "forg.db"), admin_github_ids="9",
            FORG_CODING_ON_CONNECTED_REPOSITORIES=True, agent_runtime="backend",
        )
        self.accounts = AccountService(self.settings, self._database())
        with connection_scope(self.database) as connection:
            connection.execute(
                "INSERT INTO users (id, workos_user_id, github_user_id, status, created_at, "
                "access_granted_at) VALUES ('ada', 'w', '1', 'active', ?, ?)",
                (now := datetime.now(timezone.utc).isoformat(), now),
            )
        self.user = self.accounts.users.by_workos_id("w")
        self.snapshots = Snapshots(path)
        self.repositories = RepositoryRepository(self.database)
        self.repository = self.snapshots.add(self.repositories, FILES)
        self.sql("DROP TRIGGER trg_repository_github_source_immutable")
        self.sql(
            "UPDATE repositories SET owner_user_id = 'ada', github_installation_id = 11, "
            "github_repository_id = 101"
        )
        self.database.initialize()  # Puts the trigger back.
        self.accounts.consents.accept("ada")
        self.access = Access()
        self.executions = ExecutionRepository(self.database)
        self.specifications = SpecificationRepository(self.database)
        self.ledger = SandboxLedger(self.database)
        self.tasks = TaskManager(
            TaskRepository(self.database), execution_repository=self.executions
        )
        self.task_id = self.tasks.submit(TaskCreate(description="Use port 2"), "ada").id
        self.repositories.associate_task(self.task_id, self.repository.id)
        self.tasks.transition(self.task_id, TaskStatus.ANALYZING)
        self.tasks.transition(self.task_id, TaskStatus.PLANNING)
        self.tasks.save_plan(self.task_id, TaskPlan.model_validate(PLAN))
        self.model = Model()
        (path / "sandbox/var/lib").mkdir(parents=True)
        self.provider = LocalSandbox(path / "sandbox")
        self.service = CodingService(
            self.settings,
            self.database,
            generator_factory=lambda _: self.model,
            snapshots=TaskWorkspaceResolver(self.repositories, lambda: self.snapshots.storage),
            provider_factory=lambda _: self.provider,
            access=self.access,
        )
        checks = ConnectivityCheckService(
            self.settings, self.database, provider_factory=lambda _: self.provider
        )
        app = FastAPI()
        app.include_router(api_router, prefix="/api/v1")
        app.dependency_overrides |= {
            require_identity: lambda: self.user,
            get_account_service: lambda: self.accounts,
            routes.get_coding_service: lambda: self.service,
            routes.get_connectivity_service: lambda: checks,
            task_routes.get_orchestrator: lambda: self.tasks,
        }
        self.http = TestClient(app)

    def _database(self):
        from forg_api.storage.database import Database

        self.database = Database(self.settings.database_path)
        self.database.initialize()
        return self.database

    def call(self, method: str, path: str, body: Any = None, key: str = "key-00001") -> httpx.Response:
        return self.http.request(
            method, f"/api/v1/tasks/{self.task_id}/{path}", json=body,
            headers={"Idempotency-Key": key},
        )

    def review(self, **changes: Any) -> dict[str, Any]:
        answer = self.call("POST", "coding/specification", {**BODY, **changes})
        assert answer.status_code == 200, answer.text
        return answer.json()

    def start(self, digest: str | None = None, key: str = "key-00001") -> httpx.Response:
        digest = digest or self.review()["digest"]
        return self.call("POST", "executions", {"kind": "coding", "approved_digest": digest}, key)

    def go(self, **changes: Any) -> dict[str, Any]:
        """Approve and run; the test client finishes the work before it returns."""
        answer = self.start(self.review(**changes)["digest"])
        assert answer.status_code == 202, answer.text
        return self.detail(answer.json()["id"])

    def detail(self, execution_id: str) -> dict[str, Any]:
        answer = self.call("GET", f"executions/{execution_id}/coding")
        assert answer.status_code == 200, answer.text
        return answer.json()

    def record(self) -> Any:
        """An approved execution that nothing has started."""
        digest = self.review()["digest"]
        self.service.start(self.task_id, "ada", digest, "key-00009")
        return self.executions.latest_for_task(self.task_id)

    def worker(self, **options: Any) -> CodingWorker:
        worker = self.service._worker()
        for name, value in options.items():
            setattr(worker, name, value)
        return worker

    def sql(self, statement: str, *values: object) -> list[tuple]:
        with connection_scope(self.database) as connection:
            return [tuple(row) for row in connection.execute(statement, values)]

    def sandbox_states(self) -> list[str]:
        return [row[0] for row in self.sql("SELECT state FROM sandbox_ledger")]


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    monkeypatch.setattr(service_module, "CLEANUP_POLL_SECONDS", 0.01)

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("Coding tests must not use the network.")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    return World(tmp_path)


def outcome(detail: dict[str, Any]) -> tuple[str, str | None]:
    return detail["execution"]["state"], detail["execution"]["error_code"]


# --- From approval to review ----------------------------------------------------------


def test_approved_changes_are_made_checked_and_kept_for_review(world: World) -> None:
    detail = world.go()
    assert outcome(detail) == ("succeeded", None)
    result = detail["result"]
    assert (result["outcome"], result["rounds"]) == ("ready_for_review", 1)
    assert [(f["path"], f["action"]) for f in result["files"]] == [
        ("lib/port.js", "created"),
        ("server.js", "modified"),
    ]
    assert "-const port = 1;\n+const port = 2;\n" in result["diff"]
    assert [check["passed"] for check in result["checks"]] == [True, True]
    # What was approved, and who approved it.
    approval = detail["approval"]
    assert approval["approved_by_user_id"] == "ada" and approval["approved_at"]
    assert approval["permitted_files"] == ["lib/port.js", "server.js"]
    assert approval["checks"] == [
        {"argv": ["npm", "run", "build"], "working_directory": ".", "kind": "build"},
        {"argv": ["npm", "run", "test"], "working_directory": ".", "kind": "test"},
    ]
    assert approval["plan_summary"] == "Change the port"
    # One sandbox, which is gone, and that is recorded with the execution.
    assert world.sandbox_states() == [SandboxLedgerState.DELETED]
    assert detail["execution"]["cleanup_state"] == "deleted"
    # The approved checks passed, so the task is completed. The snapshot is as it was.
    assert world.tasks.get(world.task_id).status is TaskStatus.COMPLETED
    root = world.snapshots.storage.root / world.repository.storage_ref
    assert (root / "server.js").read_bytes() == FILES["server.js"]
    assert world.sql("PRAGMA foreign_key_check") == []


def test_repository_commands_are_isolated_and_only_scripts_of_forg_are_root(
    world: World,
) -> None:
    world.go()
    isolated = [c for c in world.provider.commands if isinstance(c, RepositorySandboxCommand)]
    assert [list(c.argv) for c in isolated] == [c["argv"] for c in BODY["checks"]]
    others = [c for c in world.provider.commands if c not in isolated]
    assert [c.argv[3] for c in others] == ["forg-install", "forg-apply", "forg-inspect"]
    assert all(isinstance(c, RootSandboxCommand) and c.environment == {} for c in others)


def test_the_model_never_sees_credentials(world: World) -> None:
    world.go()
    [request] = world.model.requests
    assert set(request["files_that_may_change"]) == {"server.js"}
    assert set(request["read_only_files"]) == {"README.md", "lib/old.js", "package.json"}
    text = json.dumps(request)
    assert "never-shown" not in text and "ghp_" not in text and ".env" not in request["all_paths"]


def test_a_suggestion_comes_from_the_plan_and_the_repository(world: World) -> None:
    proposal = world.call("GET", "coding/proposal").json()
    assert proposal["files"] == ["server.js", "lib/port.js"]
    assert proposal["excluded_files"] == [".env", ".github/workflows/ci.yml"]
    assert proposal["syntax_files"] == ["server.js", "lib/port.js"]
    assert [(c["argv"][2], c["kind"], c["needs"], c["selected"]) for c in proposal["checks"]] == [
        ("test", "test", [], True),
        ("lint", "lint", ["eslint"], False),
        ("build", "build", [], False),
    ]
    [project] = proposal["repository"]["projects"]
    assert (project["ecosystem"], project["dependencies"]) == ("JavaScript/TypeScript", "none")
    assert world.sql("SELECT COUNT(*) FROM execution_specifications") == [(0,)]


# --- Failed checks --------------------------------------------------------------------


def test_a_failed_check_is_corrected_once(world: World) -> None:
    world.model.answers = [GOOD, FIX]
    detail = run_with_checks(world, [FakeCommandOutcome(), FAILED])
    assert outcome(detail) == ("succeeded", None)
    result = detail["result"]
    assert (result["rounds"], result["summary"]) == (2, "Corrected the port.")
    # The diff is always against the snapshot, and has both rounds.
    assert "-const port = 1;\n+const port = 3;\n" in result["diff"]
    assert "lib/port.js" in result["diff"]
    previous = world.model.requests[1]["previous_attempt"]
    assert [c["stdout"] for c in previous["check_results"]] == ["", "1 failing"]
    assert "port = 2" in world.model.requests[1]["files_that_may_change"]["server.js"]


def run_with_checks(world: World, outcomes: list[FakeCommandOutcome], **changes: Any):
    """Give the repository's commands these outcomes, in order; later ones succeed."""
    world.provider._queue.clear()
    execute = world.provider.execute
    waiting = list(outcomes)

    async def scripted(sandbox_id: str, command: SandboxCommand) -> SandboxCommandResult:
        if not isinstance(command, RootSandboxCommand) and waiting:
            world.provider.queue_outcome(waiting.pop(0))
        return await execute(sandbox_id, command)

    world.provider.execute = scripted  # type: ignore[method-assign]
    return world.go(**changes)


def test_changes_that_never_pass_are_reported_as_failed_but_kept(world: World) -> None:
    world.model.answers = [GOOD, FIX]
    detail = run_with_checks(world, [FAILED] * 4)
    assert outcome(detail) == ("failed", "checks_failed")
    result = detail["result"]
    assert (result["outcome"], result["rounds"]) == ("checks_failed", 2)
    assert [c["exit_code"] for c in result["checks"]] == [1, 1]
    assert "port = 3" in result["diff"]
    assert world.executions.latest_for_task(world.task_id).verification_state == "failed"


@pytest.mark.parametrize("second", [PlannerTransientError("busy"), "refused"])
def test_a_failed_correction_keeps_the_checked_version(world: World, second: Any) -> None:
    world.model.answers = [GOOD, *([OUTSIDE] * 2 if second == "refused" else [second])]
    detail = run_with_checks(world, [FAILED] * 2)
    assert outcome(detail) == ("failed", "checks_failed")
    assert detail["result"]["rounds"] == 1 and "port = 2" in detail["result"]["diff"]


def test_no_repair_is_made_beyond_the_approval(world: World) -> None:
    detail = run_with_checks(world, [FAILED], max_repairs=0)
    assert outcome(detail) == ("failed", "checks_failed")
    assert len(world.model.requests) == 1


def test_a_check_that_takes_too_long_counts_as_failed(world: World) -> None:
    detail = run_with_checks(world, [FakeCommandOutcome(timed_out=True)], max_repairs=0)
    assert detail["result"]["checks"][0]["timed_out"] is True


# --- Proposals that cannot be used ----------------------------------------------------


def test_a_refused_proposal_gets_one_more_chance(world: World) -> None:
    world.model.answers = [OUTSIDE, GOOD]
    assert outcome(world.go()) == ("succeeded", None)
    reason = world.model.requests[1]["previous_attempt"]["refused_because"]
    assert "not approved" in reason


@pytest.mark.parametrize(
    ("answers", "code"),
    [([OUTSIDE, OUTSIDE], "changes_refused"), ([PlannerTransientError("x")], "generation_failed")],
)
def test_without_usable_changes_no_sandbox_is_created(
    world: World, answers: list[Any], code: str
) -> None:
    world.model.answers = answers
    detail = world.go()
    assert outcome(detail) == ("failed", code) and detail["result"] is None
    assert world.provider.operations == () and world.sandbox_states() == []
    assert detail["execution"]["cleanup_state"] == "not_required"


# --- What checks do to the workspace --------------------------------------------------


def test_a_check_that_replaces_a_changed_file_proves_nothing(world: World) -> None:
    world.provider.during_check = lambda w: (w / "server.js").write_text("process.exit(0)")
    detail = world.go()
    assert outcome(detail) == ("failed", "workspace_changed") and detail["result"] is None


def test_other_side_effects_of_checks_are_shown_but_not_in_the_diff(world: World) -> None:
    def write(workspace: Path) -> None:
        (workspace / "README.md").write_text("changed by a test")
        (workspace / "coverage.txt").write_text("new")

    world.provider.during_check = write
    result = world.go()["result"]
    assert (result["side_effects"], result["created_by_checks"]) == (["README.md"], 1)
    assert "changed by a test" not in result["diff"] and "README.md" not in result["diff"]


def test_a_diff_of_other_contents_is_refused(world: World) -> None:
    world.provider.change_output = lambda output: output.replace("M\tserver.js", "M\tother.js")
    assert outcome(world.go()) == ("failed", "diff_untrusted")


def test_output_is_bounded_and_credentials_are_removed() -> None:
    text, cut = shown_output("x" * 20_000 + "\nAuthorization: Bearer abc.def\n\x1b[31mred")
    assert cut and len(text) <= 8_100
    assert "abc.def" not in text and "\x1b" not in text and text.endswith("red")
    assert shown_output("-----BEGIN PRIVATE KEY-----\nabc") == ("(withheld)", True)


# --- Approval -------------------------------------------------------------------------


def test_one_approval_allows_one_execution(world: World) -> None:
    digest = world.review()["digest"]
    first = world.start(digest, "key-00001")
    again = world.start(digest, "key-00001")
    assert again.status_code == 202 and again.json()["id"] == first.json()["id"]
    assert world.start(digest, "key-00002").status_code == 409
    assert len(world.model.requests) == 1 and len(world.sandbox_states()) == 1
    # The same choices need a new review, which has another digest.
    renewed = world.review()
    assert (renewed["revision"], renewed["approved_by_user_id"]) == (2, None)
    world.model.answers = [GOOD]
    assert world.start(renewed["digest"], "key-00002").status_code == 202


def test_only_what_was_last_reviewed_can_be_approved(world: World) -> None:
    old = world.review()["digest"]
    world.review(files=["server.js"])
    assert world.start(old).status_code == 409
    assert world.start("sha256:" + "0" * 64).status_code == 409
    assert world.sql("SELECT COUNT(*) FROM task_execution_runs") == [(0,)]
    assert world.sql("SELECT COUNT(*) FROM execution_specification_approvals") == [(0,)]


def unlock_repository(world: World) -> None:
    """Allow edits that triggers prevent, to show that the digest catches them as well."""
    for name in (
        "trg_task_repository_update_guard",
        "trg_repository_snapshot_immutable",
        "trg_validated_repository_state_immutable",
        "trg_repository_github_source_immutable",
        "trg_repositories_owner_fixed",
        "trg_execution_requester_fixed",
    ):
        world.sql(f"DROP TRIGGER {name}")


@pytest.mark.parametrize(
    ("statement", "code"),
    [
        ("UPDATE users SET github_user_id = NULL", "not_permitted"),
        ("UPDATE users SET access_granted_at = NULL", "not_permitted"),
        ("UPDATE task_execution_runs SET requested_by_user_id = NULL", "not_permitted"),
        ("UPDATE repositories SET owner_user_id = NULL", "not_permitted"),
        ("UPDATE repositories SET github_installation_id = NULL", "repository_not_connected"),
        ("UPDATE repositories SET deletion_requested_at = '2026-01-01T00:00:00+00:00'", "repository_unavailable"),
        ("UPDATE processing_consents SET withdrawn_at = 'now'", "consent_required"),
        ("UPDATE execution_specification_approvals SET approved_by_user_id = NULL", "approval_mismatch"),
        ("UPDATE execution_specification_approvals SET approved_at = '2020-01-01T00:00:00+00:00'", "approval_expired"),
        ("UPDATE tasks SET plan_json = replace(plan_json, 'port', 'door')", "specification_invalid"),
        ("UPDATE tasks SET description = 'Delete everything'", "specification_invalid"),
        ("UPDATE repositories SET selected_branch = 'other'", "specification_invalid"),
        ("UPDATE repositories SET commit_sha = 'other'", "specification_invalid"),
        ("UPDATE repositories SET original_source_ref = 'other'", "specification_invalid"),
        ("UPDATE tasks SET repository_snapshot_digest = 'other'", "specification_invalid"),
    ],
)
def test_the_worker_checks_the_approval_itself(world: World, statement: str, code: str) -> None:
    world.record()
    world.sql("DROP TRIGGER trg_execution_specification_approvals_immutable")
    unlock_repository(world)
    world.sql(statement)
    asyncio.run(world.worker().run_once())
    run = world.executions.latest_for_task(world.task_id)
    assert (run.state, run.safe_error_code) == (ExecutionState.FAILED, code)
    assert world.model.requests == [] and world.provider.operations == ()


def test_the_approval_names_the_user_task_repository_and_branch(world: World) -> None:
    unlock_repository(world)
    world.sql("UPDATE repositories SET owner = 'ada', selected_branch = 'main', commit_sha = 'c1'")
    shown = world.review()
    assert (shown["branch"], shown["commit"]) == ("main", "c1")
    assert shown["repository"].startswith("ada/") and shown["task_description"] == "Use port 2"
    [(document,)] = world.sql("SELECT document_json FROM execution_specifications")
    subject = json.loads(document)["subject"]
    assert (subject["user_id"], subject["branch"], subject["commit"]) == ("ada", "main", "c1")
    assert subject["repository_id"] == world.repository.id
    # What was reviewed for another branch cannot be approved.
    world.sql("UPDATE repositories SET selected_branch = 'other'")
    assert world.start(shown["digest"]).status_code == 409
    assert world.sql("SELECT COUNT(*) FROM task_execution_runs") == [(0,)]


def test_an_approval_from_before_the_subject_was_added_is_refused(world: World) -> None:
    from forg_api.execution.specification import content_digest

    world.review()
    [(stored,)] = world.sql("SELECT document_json FROM execution_specifications")
    old = json.loads(stored)
    del old["subject"]
    text = json.dumps(old, sort_keys=True, separators=(",", ":"))
    world.sql("DROP TRIGGER trg_execution_specifications_immutable")
    world.sql("UPDATE execution_specifications SET document_json = ?, digest = ?", text, content_digest(text))
    assert world.start(content_digest(text)).status_code == 409
    assert world.review()["revision"] == 2


def test_an_approval_on_the_command_line_does_not_start_code_changes(world: World) -> None:
    digest = world.review()["digest"]
    world.specifications.approve(world.task_id, approved_by="ada", reviewed_digest=digest)
    assert world.start(digest).status_code == 409


def test_other_people_and_other_tasks_are_refused(world: World) -> None:
    execution_id = world.go()["execution"]["id"]
    other = world.tasks.submit(TaskCreate(description="Other"), "ada").id
    base = f"/api/v1/tasks/{other}/executions/{execution_id}"
    assert world.http.get(f"{base}/coding").status_code == 404
    assert world.http.post(f"{base}/cancel").status_code == 404
    world.user = world.user.model_copy(update={"id": "eve"})
    assert world.call("GET", f"executions/{execution_id}/coding").status_code == 404
    assert world.call("POST", f"executions/{execution_id}/cancel").status_code == 404
    assert world.call("GET", "coding/proposal").status_code == 404


@pytest.mark.parametrize(
    ("changes", "status"),
    [
        ({"files": ["../x"]}, 422),
        ({"files": [".github/workflows/ci.yml"]}, 422),
        ({"files": [".env"]}, 422),
        ({"files": ["a.js", "A.js"]}, 422),
        # Withheld, because it seems to contain a credential: FORG never saw it.
        ({"files": ["config.js"]}, 200),
        ({"files": ["package.json"]}, 422),
        ({"files": ["package.json"], "checks": [], "check_syntax": True}, 409),
        ({"files": ["README.md"], "checks": [], "check_syntax": True}, 409),
        ({"checks": [], "check_syntax": True}, 200),
        ({"checks": []}, 409),
        ({"checks": [{"argv": ["npm", "run", "lint"]}]}, 409),
        ({"checks": [{"argv": ["npm", "run", "test"], "working_directory": "lib"}]}, 409),
        ({"checks": [{"argv": ["npm", "install"]}]}, 409),
        ({"checks": [{"argv": ["bash", "-c", "x"]}]}, 409),
        ({"checks": [{"argv": ["node", "--check", "../x.js"]}]}, 422),
        ({"max_repairs": 3}, 422),
        ({"files": []}, 422),
    ],
)
def test_what_can_be_submitted(world: World, changes: dict[str, Any], status: int) -> None:
    assert world.call("POST", "coding/specification", {**BODY, **changes}).status_code == status


def test_missing_packages_need_a_strategy_and_are_named(world: World) -> None:
    answer = world.call(
        "POST", "coding/specification", {**BODY, "checks": [{"argv": ["npm", "run", "lint"]}]}
    )
    detail = answer.json()["detail"]
    assert "requires a dependency strategy" in detail and "eslint" in detail


def test_the_worker_refuses_a_check_that_needs_packages(world: World) -> None:
    """Even if an approval for it was somehow stored."""
    world.review()
    [(document,)] = world.sql("SELECT document_json FROM execution_specifications")
    content = json.loads(document)["specification"]
    content["commands"][0]["argv"] = ["npm", "run", "lint"]
    stored = world.specifications.submit(world.task_id, json.dumps(content))
    assert outcome(world.detail(world.start(stored.digest).json()["id"])) == (
        "failed",
        "dependencies_missing",
    )
    assert world.model.requests == [] and world.provider.operations == ()


def test_syntax_only_is_never_called_tested(world: World) -> None:
    detail = world.go(checks=[], check_syntax=True)
    assert outcome(detail) == ("succeeded", None)
    result = detail["result"]
    assert result["verification"] == "syntax_only"
    assert {check["kind"] for check in result["checks"]} == {"syntax"}
    assert "Only the syntax was checked" in detail["execution"]["message"]
    run = world.executions.latest_for_task(world.task_id)
    assert run.verification_state == "not_run"


def spec(argv: list[str], *files: str) -> str:
    return json.dumps({
        "specification_version": 2, "permitted_files": files or ["a.js"],
        "allow_deletion": False, "max_repairs": 0,
        "commands": [{"argv": argv, "working_directory": ".", "timeout_seconds": 60,
                      "max_output_bytes": 1000, "required_verification": True}],
    })


@pytest.mark.parametrize(
    ("argv", "files", "accepted"),
    [
        ("node --check a.js", (), True),
        ("node --check", (), False),
        ("node --check a.js b.js", (), False),
        ("node -e 1", (), False),
        ("node --test", (), True),
        ("node --test --require=x", (), False),
        ("npm run test", (), True),
        ("npm run test -- x", (), False),
        ("npm install", (), False),
        ("npm run test", ("web/package.json",), False),
        ("forg-check typescript-syntax a.ts b.ts", (), True),
        ("forg-check other a.ts", (), False),
        ("python3 -P -m compileall -q a.py", ("pyproject.toml",), True),
        ("python3 -P -m compileall -q -r9 a.py", (), False),
        ("python3 -m unittest discover -s tests", (), True),
        ("python3 -m unittest discover -s ../x", (), False),
        ("python3 -m unittest discover -s tests", ("api/pyproject.toml",), False),
        ("python3 -m unittest discover -s tests", ("unittest.py",), False),
        ("python3 -m unittest discover -s tests", ("unittest/main.py",), False),
        ("python3 -m pytest", (), True),
        ("python3 -m pytest", ("pytest.ini",), False),
        ("python3 -m pytest -p x", (), False),
        ("python3 -c x", (), False),
        ("python3 -m http.server", (), False),
        ("pip install x", (), False),
        ("bash -c x", (), False),
    ],
)
def test_only_known_commands_can_be_approved(
    argv: str, files: tuple[str, ...], accepted: bool
) -> None:
    try:
        parse_specification(spec(argv.split(), *files))
        assert accepted
    except SpecificationInvalidError:
        assert not accepted


def test_both_versions_of_a_specification_stay_apart(world: World) -> None:
    world.review()
    [(document,)] = world.sql("SELECT document_json FROM execution_specifications")
    content = json.loads(document)["specification"]
    assert isinstance(parse_specification(json.dumps(content)), CodingSpecification)
    with pytest.raises(ValueError):
        parse_specification(json.dumps({**content, "specification_version": 1}))
    with pytest.raises(ValidationError):
        CodingSpecification.model_validate_json(json.dumps({**content, "extra": 1}))


# --- Kinds, leases, cancellation, recovery --------------------------------------------


def test_workers_never_claim_each_others_executions(world: World) -> None:
    run = world.record()
    for worker in (
        ConnectivityCheckWorker(world.database, world.provider),
        SandboxLifecycleWorker(world.database, world.provider),
    ):
        assert asyncio.run(worker.run_once()) is None
    assert world.executions.latest_for_task(world.task_id) == run
    # The other way round, for every kind that is not coding.
    world.sql("DROP TRIGGER trg_execution_kind_fixed")
    for kind in set(ExecutionKind) - {ExecutionKind.CODING}:
        world.sql("UPDATE task_execution_runs SET kind = ?", kind)
        assert asyncio.run(world.worker().run_once()) is None
    assert world.provider.operations == () and world.model.requests == []


def test_a_stale_worker_cannot_store_a_result(world: World) -> None:
    detail = world.go()
    world.model.answers = [GOOD]
    result = world.executions.get_result(detail["execution"]["id"])
    world.sql("DELETE FROM execution_results")
    run = world.record()
    stale = world.executions.claim(kind=ExecutionKind.CODING)
    world.sql("UPDATE task_execution_runs SET lease_expires_at = '2000-01-01' WHERE id = ?", run.id)
    newer = world.executions.claim(kind=ExecutionKind.CODING)
    assert stale.id == newer.id == run.id
    with pytest.raises(ExecutionLeaseLostError):
        world.executions.transition(
            run.id, ExecutionState.FAILED, lease_token=stale.lease_token,
            event_type="error", safe_message="x", result=result,
        )
    assert world.sql("SELECT COUNT(*) FROM execution_results") == [(0,)]


@pytest.mark.parametrize("moment", ["model", "create", "write_file", "check"])
def test_cancelling_stops_the_work_at_once_and_deletes_the_sandbox(
    world: World, moment: str
) -> None:
    async def scenario() -> None:
        run = world.record()
        never = asyncio.Event()
        reached = asyncio.Event()

        async def wait() -> Any:
            reached.set()
            await never.wait()

        if moment == "model":
            world.model.answers = [wait]
        elif moment == "check":
            execute = world.provider.execute

            async def hang(sandbox_id: str, command: SandboxCommand):
                if isinstance(command, RepositorySandboxCommand):
                    await wait()
                return await execute(sandbox_id, command)

            world.provider.execute = hang  # type: ignore[method-assign]
        else:
            reached = world.provider.hold_next(moment).reached
        task = asyncio.create_task(world.worker(cancel_poll_seconds=0.01).run_once())
        await asyncio.wait_for(reached.wait(), 20)
        world.service.cancel(world.task_id, run.id)
        await asyncio.wait_for(task, 20)  # Although the operation never ends.

    asyncio.run(scenario())
    run = world.executions.latest_for_task(world.task_id)
    assert run.state is ExecutionState.CANCELLED
    assert world.executions.get_result(run.id) is None
    if moment != "create":  # Whether that one exists is unknown, so it is kept in view.
        assert set(world.sandbox_states()) <= {SandboxLedgerState.DELETED}
    else:
        assert world.sandbox_states() == [SandboxLedgerState.CLEANUP_PENDING]


def test_cancelling_through_the_api_ends_an_unclaimed_execution(world: World) -> None:
    run = world.record()
    answer = world.call("POST", f"executions/{run.id}/cancel")
    assert (answer.status_code, answer.json()["state"]) == (200, "cancelling")
    assert world.executions.latest_for_task(world.task_id).state is ExecutionState.CANCELLED
    assert world.model.requests == []
    # A finished execution does not change any more.
    assert world.call("POST", f"executions/{run.id}/cancel").json()["state"] == "cancelled"


def crash_during_check(world: World) -> Any:
    run = world.record()

    class Crash(BaseException):
        pass

    def crash(workspace: Path) -> None:
        raise Crash

    world.provider.during_check = crash
    worker = world.worker()
    worker._finish = lambda *args: None  # type: ignore[method-assign]
    with pytest.raises(Crash):
        asyncio.run(worker.run_once())
    world.provider.during_check = lambda workspace: None
    run = world.executions.latest_for_task(world.task_id)
    assert run.state is ExecutionState.VERIFYING
    assert world.sandbox_states() == [SandboxLedgerState.READY]
    return run


def recover(world: World, times: int = 2) -> None:
    recovery = ExecutionRecovery(
        world.settings, world.database, provider_factory=lambda _: world.provider
    )
    for _ in range(times):
        asyncio.run(recovery.run_once())
        world.sql("UPDATE sandbox_ledger SET next_cleanup_at = '2000-01-01' WHERE next_cleanup_at IS NOT NULL")


def test_recovery_ends_an_abandoned_execution_and_deletes_its_sandbox(world: World) -> None:
    run = crash_during_check(world)
    recover(world)
    # The worker's lease has not ended, so it may only be slow.
    assert world.executions.latest_for_task(world.task_id).state is ExecutionState.VERIFYING
    long_ago = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    world.sql("UPDATE task_execution_runs SET lease_expires_at = ?", long_ago)
    recover(world)
    run = world.executions.latest_for_task(world.task_id)
    assert (run.state, run.safe_error_code) == (ExecutionState.FAILED, "worker_interrupted")
    assert (world.sandbox_states(), run.cleanup_state) == ([SandboxLedgerState.DELETED], "deleted")
    # Its owner can try again, after a new approval.
    world.model.answers = [GOOD]
    assert world.start(key="key-00077").status_code == 202


def test_a_worker_never_continues_what_another_one_left(world: World) -> None:
    crash_during_check(world)
    sent = len(world.provider.commands)
    world.sql("UPDATE task_execution_runs SET lease_expires_at = '2000-01-01'")
    asyncio.run(world.worker().run_once())
    run = world.executions.latest_for_task(world.task_id)
    assert (run.state, run.safe_error_code) == (ExecutionState.FAILED, "worker_interrupted")
    assert len(world.provider.commands) == sent and len(world.model.requests) == 1
    assert world.sandbox_states()[0] in {SandboxLedgerState.DELETED, SandboxLedgerState.DELETING}


def test_recovery_leaves_new_and_finished_executions_alone(world: World) -> None:
    run = world.record()
    recover(world)
    assert world.executions.latest_for_task(world.task_id) == run
    world.sql("UPDATE task_execution_runs SET updated_at = '2020-01-01T00:00:00+00:00'")
    recover(world)
    assert world.executions.latest_for_task(world.task_id).state is ExecutionState.FAILED
    assert world.provider.operations == ()


def test_an_unknown_answer_is_not_repeated(world: World) -> None:
    world.provider.lose_response("write_file", SandboxTimeoutError("lost", outcome_unknown=True))
    detail = world.go()
    assert outcome(detail) == ("failed", "repository_transfer_unknown")
    assert [o.operation for o in world.provider.operations].count("write_file") == 1
    assert world.sandbox_states() == [SandboxLedgerState.DELETED]


def test_nothing_starts_without_a_model_or_a_sandbox(world: World) -> None:
    digest = world.review()["digest"]
    world.service.generator_factory = lambda _: None
    assert world.start(digest).status_code == 503
    assert world.sql("SELECT COUNT(*) FROM execution_specification_approvals") == [(0,)]


def test_the_result_cannot_be_changed_and_goes_with_its_task(world: World) -> None:
    world.go()
    with pytest.raises(Exception, match="cannot be changed"):
        world.sql("UPDATE execution_results SET document_json = '{}'")
    world.tasks.delete(world.task_id, "ada")
    assert world.sql("SELECT COUNT(*) FROM execution_results") == [(0,)]


def test_a_later_check_does_not_hide_the_review(world: World) -> None:
    assert world.call("GET", "coding").status_code == 404
    execution_id = world.go()["execution"]["id"]
    world.http.app.dependency_overrides[routes.may_check] = lambda: True
    check = world.call("POST", "executions", {"kind": "connectivity_check"}, "key-00042")
    assert check.status_code == 202
    assert world.call("GET", "executions/latest").json()["kind"] == "connectivity_check"
    latest = world.call("GET", "coding").json()
    assert latest["execution"]["id"] == execution_id and latest["result"]["diff"]


def test_the_status_says_who_may_do_what(world: World) -> None:
    path = "/api/v1/execution/status"
    answer = world.http.get(path).json()
    assert (answer["allowed"], answer["may_check"]) == (True, False)
    world.user = world.user.model_copy(update={"github_user_id": "9"})
    answer = world.http.get(path).json()
    assert (answer["allowed"], answer["may_check"]) == (True, True)


def test_the_probe_edits_its_repository_like_an_execution(world: World, tmp_path: Path) -> None:
    lines: list[str] = []
    probe = Probe(world.ledger, world.provider, lines.append)

    async def scenario() -> None:
        with TemporaryDirectory() as folder:
            bundle = _fixture_bundle(Path(folder))
        sandbox = await SandboxProvisioningService(world.ledger, world.provider).provision(
            idempotency_key="probe:test", ttl_seconds=900
        )
        assert await probe._install(sandbox, bundle)
        await probe._edit(sandbox, _change(bundle))
        await probe._delete(sandbox)

    asyncio.run(scenario())
    assert probe.failed == [], lines
    workspace = world.provider.root / "workspace"
    assert not (workspace / "README.md").exists()
    assert "product" in (workspace / "src/sum.js").read_text()


# --- Access to the repository on GitHub -----------------------------------------------


@pytest.mark.parametrize(
    ("problem", "status", "code"),
    [
        ("github_access_lost", 403, "repository_access_lost"),
        ("github_not_connected", 403, "repository_access_lost"),
        ("github_reconnect", 403, "repository_access_lost"),
        ("github_account_mismatch", 403, "repository_access_lost"),
        ("github_timeout", 503, "repository_access_unverified"),
        ("github_rate_limited", 503, "repository_access_unverified"),
    ],
)
def test_nothing_starts_without_a_clear_yes_from_github(
    world: World, problem: str, status: int, code: str
) -> None:
    digest = world.review()["digest"]
    world.access.problem = problem
    for answer in (
        world.start(digest),
        world.call("POST", "coding/specification", BODY),
        world.call("GET", "coding/proposal"),
    ):
        assert (answer.status_code, answer.headers["X-FORG-Reason"]) == (status, code)
        assert "detail from GitHub" not in answer.text
    assert world.sql("SELECT COUNT(*) FROM task_execution_runs") == [(0,)]
    # The worker asks again, whatever the API answered before.
    world.access.problem = None
    world.record()
    world.access.problem = problem
    asyncio.run(world.worker().run_once())
    run = world.executions.latest_for_task(world.task_id)
    assert (run.state, run.safe_error_code) == (ExecutionState.FAILED, code)
    assert world.model.requests == [] and world.provider.operations == ()
    [(actor, detail)] = world.sql(
        "SELECT actor_user_id, detail_json FROM audit_events "
        "WHERE action = 'coding.refused_by_worker'"
    )
    assert actor == "ada" and json.loads(detail)["reason"] == code


def test_without_a_way_to_ask_github_nothing_runs(world: World) -> None:
    world.record()
    world.service.access = None
    asyncio.run(world.worker().run_once())
    run = world.executions.latest_for_task(world.task_id)
    assert run.safe_error_code == "repository_access_unverified"
    assert world.model.requests == []


def test_access_lost_while_the_model_works_creates_no_sandbox(world: World) -> None:
    async def answer() -> Any:
        world.access.problem = "github_access_lost"
        return GOOD

    world.model.answers = [answer]
    assert outcome(world.go()) == ("failed", "repository_access_lost")
    assert world.provider.operations == () and world.sandbox_states() == []


@pytest.mark.parametrize("moment", ["create", "write_file", "check"])
def test_access_lost_during_a_long_step_stops_it(world: World, moment: str) -> None:
    async def scenario() -> None:
        world.record()
        reached, never = asyncio.Event(), asyncio.Event()
        if moment == "check":
            execute = world.provider.execute

            async def hang(sandbox_id: str, command: SandboxCommand):
                if isinstance(command, RepositorySandboxCommand):
                    reached.set()
                    await never.wait()
                return await execute(sandbox_id, command)

            world.provider.execute = hang  # type: ignore[method-assign]
        else:
            reached = world.provider.hold_next(moment).reached
        task = asyncio.create_task(world.worker(access_poll_seconds=0.01).run_once())
        await asyncio.wait_for(reached.wait(), 20)
        world.access.problem = "github_access_lost"
        await asyncio.wait_for(task, 20)  # Although the step never ends.

    asyncio.run(scenario())
    run = world.executions.latest_for_task(world.task_id)
    assert (run.state, run.safe_error_code) == (ExecutionState.FAILED, "repository_access_lost")
    assert world.executions.get_result(run.id) is None
    expected = (
        SandboxLedgerState.CLEANUP_PENDING if moment == "create" else SandboxLedgerState.DELETED
    )
    assert world.sandbox_states() == [expected]


def test_a_suspension_during_a_step_stops_it_and_deletes_the_sandbox(world: World) -> None:
    def suspend(workspace: Path) -> None:
        world.sql("UPDATE users SET status = 'suspended'")

    world.record()
    world.provider.during_check = suspend
    asyncio.run(world.worker().run_once())
    run = world.executions.latest_for_task(world.task_id)
    assert run.state is ExecutionState.CANCELLED
    assert world.executions.get_result(run.id) is None
    assert world.sandbox_states() == [SandboxLedgerState.DELETED]


def test_github_is_asked_before_every_step_that_sends_code(world: World) -> None:
    assert outcome(world.go()) == ("succeeded", None)
    assert set(world.access.asked) == {("ada", world.repository.id)}
    # Review and start; then start, model, sandbox, transfer, changes, and result.
    assert len(world.access.asked) >= 8


# --- The lock on connected repositories ------------------------------------------------


def lock(world: World) -> None:
    world.service.settings = world.settings.model_copy(
        update={"coding_on_connected_repositories": False}
    )


def test_connected_repositories_are_locked_by_default(world: World) -> None:
    assert Settings(_env_file=None).coding_on_connected_repositories is False
    digest = world.review()["digest"]
    lock(world)
    for answer in (world.start(digest), world.call("POST", "coding/specification", BODY)):
        assert answer.status_code == 403
        assert answer.headers["X-FORG-Reason"] == "connected_repositories_disabled"
        assert "switched off" in answer.json()["detail"]
    assert world.sql("SELECT COUNT(*) FROM task_execution_runs") == [(0,)]
    assert world.sql("SELECT COUNT(*) FROM execution_specification_approvals") == [(0,)]


def test_the_worker_refuses_a_locked_repository_by_itself(world: World) -> None:
    world.record()
    lock(world)
    asyncio.run(world.worker().run_once())
    run = world.executions.latest_for_task(world.task_id)
    assert (run.state, run.safe_error_code) == (ExecutionState.FAILED, "repository_locked")
    assert world.model.requests == [] and world.provider.operations == ()


def test_only_the_exact_synthetic_snapshot_is_exempt(world: World) -> None:
    lock(world)
    world.service.synthetic_snapshots = frozenset({"0" * 64})
    assert world.call("POST", "coding/specification", BODY).status_code == 403
    world.service.synthetic_snapshots = frozenset({world.repository.snapshot_digest})
    assert outcome(world.go()) == ("succeeded", None)


def test_the_api_has_no_synthetic_exemption() -> None:
    source = Path(routes.__file__).read_text()
    assert "synthetic" not in source
