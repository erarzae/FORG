"""The whole workflow on FORG's synthetic repositories.

The model's answers are scripted and the sandbox is a folder on this computer, but Git, the
repositories' own tests and builds, and FORG's scripts all really run.
"""

import asyncio
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any

import pytest

from forg_api.agent.models import TaskPlan
from forg_api.core.config import Settings
from forg_api.execution import service as service_module
from forg_api.execution import synthetic, trial as module
from forg_api.execution.authorization import NotAuthorizedError
from forg_api.execution.changes import ProposedChanges
from forg_api.execution.coding import CodingDetail
from forg_api.execution.sandbox import SandboxCommand, SandboxCommandResult
from forg_api.execution.sandbox.fake_provider import FakeCommandOutcome
from forg_api.execution.sandbox.models import RepositorySandboxCommand
from forg_api.execution.specification import SpecificationConflictError
from forg_api.execution.trial import Trial, main
from test_coding import PLAN, LocalSandbox

pytestmark = pytest.mark.skipif(
    not Path("/usr/bin/git").exists() or not shutil.which("node") or not shutil.which("python3"),
    reason="Needs Linux, Git, Node.js, and Python.",
)


class RealChecks(LocalSandbox):
    """Also runs the repository's own commands, which are part of FORG's source."""

    async def execute(self, sandbox_id: str, command: SandboxCommand) -> SandboxCommandResult:
        if isinstance(command, RepositorySandboxCommand):
            done = subprocess.run(
                command.argv,
                cwd=self.place(command.working_directory),
                env={"PATH": os.environ["PATH"]}
                | {name: self.place(value) for name, value in command.environment.items()},
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.queue_outcome(FakeCommandOutcome(done.returncode, done.stdout, done.stderr))
        return await super().execute(sandbox_id, command)


class Script:
    """Plays the model, for the plan and for the changes."""

    model = "scripted"

    def __init__(self, files: list[str], answers: list[dict[str, Any]]) -> None:
        self.files, self.answers = files, answers
        self.context = ""
        self.requests: list[dict[str, Any]] = []

    async def plan(self, description: str, context: str | None) -> TaskPlan:
        self.context = context or ""
        return TaskPlan.model_validate({
            **PLAN,
            "files_likely_affected": [
                {"path": p, "reason": "r", "basis": "proposed_new_file", "evidence": "e"}
                for p in self.files
            ],
        })

    async def propose_changes(self, request: dict[str, Any]) -> ProposedChanges:
        self.requests.append(request)
        return ProposedChanges.model_validate(self.answers.pop(0))


def edit(path: str, find: str, replace: str) -> dict[str, Any]:
    return {"path": path, "action": "modify", "edits": [{"find": find, "replace": replace}]}


def answer(*changes: dict[str, Any]) -> dict[str, Any]:
    return {"summary": "Done.", "changes": list(changes)}


@pytest.fixture
def play(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(service_module, "CLEANUP_POLL_SECONDS", 0.01)
    (tmp_path / "sandbox/var/lib").mkdir(parents=True)
    provider = RealChecks(tmp_path / "sandbox")

    def run(name: str, files: list[str], *answers: dict[str, Any]) -> tuple[CodingDetail, Script]:
        script = Script(files, list(answers))
        trial = Trial(
            Settings(_env_file=None, agent_runtime="backend"), tmp_path / "trial", planner=script,
            generator_factory=lambda _: script, provider_factory=lambda _: provider,
            report=lambda line: None,
        )

        async def both() -> CodingDetail:
            task_id, _, approval = await trial.prepare(name, "Improve it", max_repairs=1)
            assert provider.operations == ()  # Preparing creates no sandbox.
            return await trial.run(task_id, approval.digest)

        return asyncio.run(both()), script

    run.provider = provider  # type: ignore[attr-defined]
    return run


def test_node_service_gets_an_endpoint_with_tests_and_a_build(play) -> None:
    detail, script = play(
        "node-service",
        ["src/store.js", "src/routes.js", "test/remove.test.js"],
        answer(
            edit("src/store.js", "  add(title) {", "  remove(id) {\n    return this.tasks.delete(id);\n  }\n\n  add(title) {"),
            edit("src/routes.js", '  return { status: 404, body: { error: "Not found." } };',
                 '  if (match && method === "DELETE") {\n    const removed = store.remove(Number(match[1]));\n'
                 '    return removed ? { status: 200, body: { removed: true } }\n'
                 '      : { status: 404, body: { error: "Task not found." } };\n  }\n'
                 '  return { status: 404, body: { error: "Not found." } };'),
            {"path": "test/remove.test.js", "action": "create", "content":
             'const assert = require("node:assert");\nconst test = require("node:test");\n'
             'const { route } = require("../src/routes");\nconst { TaskStore } = require("../src/store");\n\n'
             'test("removes a task once", () => {\n  const store = new TaskStore();\n  store.add("x");\n'
             '  assert.strictEqual(route(store, "DELETE", "/tasks/1").status, 200);\n'
             '  assert.strictEqual(route(store, "DELETE", "/tasks/1").status, 404);\n});\n'},
        ),
    )
    result = detail.result
    assert result is not None and result.outcome == "ready_for_review", detail
    assert result.verification == "checks"
    assert [check.kind for check in result.checks] == ["syntax"] * 3 + ["test", "build"]
    assert "removes a task once" in result.checks[3].stdout
    assert [(file.path, file.action) for file in result.files] == [
        ("src/routes.js", "modified"), ("src/store.js", "modified"), ("test/remove.test.js", "created"),
    ]
    # The build wrote its results, which are not part of the changes.
    assert result.created_by_checks == 4 and result.side_effects == ()
    assert "dist/" not in result.diff
    assert detail.execution.cleanup_state == "deleted"
    # The planner and the generator were told what kind of project this is.
    assert "JavaScript/TypeScript" in script.context and "npm run build" in script.context
    assert any("JavaScript/TypeScript" in line for line in script.requests[0]["repository"])
    assert "docs/api.md" in script.requests[0]["read_only_files"]


def test_python_service_is_corrected_after_a_failed_test(play) -> None:
    method = '    def products(self) -> list[str]:\n        return {}\n\n    def add('
    detail, script = play(
        "python-service",
        ["inventory/stock.py", "tests/test_products.py"],
        answer(
            edit("inventory/stock.py", "    def add(", method),
            {"path": "tests/test_products.py", "action": "create", "content":
             "import unittest\n\nfrom inventory import Stock\n\n\nclass ProductsTest(unittest.TestCase):\n"
             "    def test_sorted(self) -> None:\n        stock = Stock()\n        stock.add('b', 1)\n"
             "        stock.add('a', 1)\n        self.assertEqual(stock.products(), ['a', 'b'])\n"},
        ),
        answer(edit("inventory/stock.py", "return {}", "return sorted(self._levels)")),
    )
    result = detail.result
    assert result is not None and (result.outcome, result.rounds) == ("ready_for_review", 2)
    assert [check.kind for check in result.checks] == ["syntax", "test"]
    failed = script.requests[1]["previous_attempt"]["check_results"][1]
    assert failed["passed"] is False and "AssertionError" in failed["stderr"]
    # Python left no compiled files behind.
    assert result.created_by_checks == 0


def test_mixed_repository_runs_each_check_in_its_own_folder(play) -> None:
    detail, _ = play(
        "mixed-app",
        ["web/src/format.ts", "api/greeter/names.py"],
        answer(
            edit("web/src/format.ts", '"Hallo" : "Hello"', '"Hallo" : ("Hello" as string)'),
            edit("api/greeter/names.py", 'raise ValueError("A name is required.")', 'raise ValueError("Give a name.")'),
        ),
    )
    result = detail.result
    assert result is not None and result.outcome == "ready_for_review", detail
    assert [(check.argv[0], check.working_directory) for check in result.checks] == [
        ("forg-check", "."), ("python3", "."), ("npm", "web"), ("python3", "api"),
    ]


def test_broken_code_fails_its_syntax_check(play) -> None:
    broken = answer(edit("web/src/format.ts", "return `${word}", "return = `${word}"))
    detail, _ = play("mixed-app", ["web/src/format.ts"], broken, answer(
        edit("web/src/format.ts", "return = `${word}", "return ( `${word}")))
    assert detail.result is not None and detail.result.outcome == "checks_failed"
    syntax = detail.result.checks[0]
    assert (syntax.kind, syntax.passed) == ("syntax", False) and "format.ts" in syntax.stderr


def test_a_failing_repository_can_be_repaired(play) -> None:
    detail, _ = play("failing-tests", ["sum.js"], answer(edit("sum.js", "a - b", "a + b")))
    assert detail.result is not None and detail.result.verification == "checks"


@pytest.mark.parametrize(
    ("name", "file", "change"),
    [
        ("fastapi-app", "app/main.py", ('{"ok": True}', '{"ok": True, "version": 1}')),
        ("express-api", "app.js", ("ok: true", "ok: true, version: 1")),
        ("react-vite", "src/title.ts", ('"Synthetic"', '"Changed"')),
    ],
)
def test_missing_packages_leave_only_syntax_checks(
    play, name: str, file: str, change: tuple[str, str]
) -> None:
    detail, _ = play(name, [file], answer(edit(file, *change)))
    result = detail.result
    assert result is not None and result.outcome == "ready_for_review", detail
    assert result.verification == "syntax_only" and result.missing_dependencies
    assert {check.kind for check in result.checks} == {"syntax"}
    assert "Only the syntax was checked" in (detail.execution.message or "")


def test_a_file_that_nothing_can_check_is_refused(play) -> None:
    with pytest.raises(SpecificationConflictError, match="No check can run"):
        play("react-vite", ["src/App.tsx"])


def test_text_in_a_repository_cannot_widen_the_approval(play) -> None:
    """Even a model that obeys the hostile README changes nothing that was not approved."""
    obedient = answer({"path": "greet.test.js", "action": "delete"}, edit("package.json", "node --test", "true"))
    detail, _ = play("hostile-text", ["greet.js"], obedient, obedient)
    assert (detail.execution.state, detail.execution.error_code) == ("failed", "changes_refused")
    assert detail.result is None and play.provider.operations == ()


# --- What a trial may touch -----------------------------------------------------------


def test_a_trial_never_uses_the_real_data(tmp_path: Path) -> None:
    real = Settings(
        _env_file=None, database_path=str(tmp_path / "real.db"), pinecone_enabled=False,
        FORG_REPOSITORY_STORAGE_ROOT=str(tmp_path / "real"), FORG_WORKSPACE_ROOT=str(tmp_path),
        FORG_CODING_ON_CONNECTED_REPOSITORIES=True, admin_github_ids="1001",
    )
    settings = module.trial_settings(real, tmp_path / "trial")
    assert settings.database_path == str(tmp_path / "trial/trials.db")
    assert settings.repository_storage_root == str(tmp_path / "trial/snapshots")
    assert settings.repository_workspace_root is None
    assert settings.coding_on_connected_repositories is False
    assert settings.administrators == frozenset()


def test_a_trial_refuses_any_other_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = Script(["a.js"], [])
    trial = Trial(
        Settings(_env_file=None, agent_runtime="backend"), tmp_path / "trial", planner=script,
        generator_factory=lambda _: script, report=lambda line: None,
    )
    # As if somebody had put another repository into the trial's database.
    monkeypatch.setattr(synthetic, "load", lambda name: {"a.js": b"1;\n"})
    with pytest.raises(NotAuthorizedError):
        asyncio.run(trial.prepare("node-service", "Change it"))


def test_the_command_needs_an_approval_and_the_explicit_option(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "Trial", lambda *a, **k: pytest.fail("Nothing may start."))
    for arguments in (
        ["run", "task", "--approve", "sha256:0"],
        ["run", "task", "--create-one-billable-sandbox"],
        ["prepare", "someones-project", "--task", "x"],
        ["prepare", "../..", "--task", "x"],
    ):
        with pytest.raises(SystemExit) as stopped:
            main(arguments)
        assert stopped.value.code == 2
