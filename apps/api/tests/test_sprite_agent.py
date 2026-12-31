"""The agent that works inside a Sprite.

The real runtime runs here as a separate process, on FORG's synthetic repositories and with
their real tests. A local server plays the connector gateway with a scripted model, and a
small program plays ``sprite-env``. Only the isolation of the checks is left out.
"""

import asyncio
from collections.abc import Callable
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Any

import pytest

from forg_api.core.config import Settings
from forg_api.execution import agent_runtime, service as service_module, sprite_agent
from forg_api.execution.changes import ChangeRefusedError, ChangeRules, apply_files
from forg_api.execution.coding import CodingDetail, CodingWorker
from forg_api.execution.sandbox import SandboxCommand, SandboxCommandResult
from forg_api.execution.sandbox.models import (
    DENY_ALL_NETWORK_POLICY,
    RUN_USER,
    RepositorySandboxCommand,
    RootSandboxCommand,
)
from forg_api.execution.trial import Trial
from forg_api.execution.sandbox.fake_provider import FakeCommandOutcome, FakeSandboxProvider
from test_coding import LocalSandbox, World
from test_synthetic import RealChecks, Script

pytestmark = pytest.mark.skipif(
    not Path("/usr/bin/git").exists() or not shutil.which("node") or not shutil.which("python3"),
    reason="Needs Linux, Git, Node.js, and Python.",
)

KEY = "test-backend-key-that-must-stay-out"
MODEL = "gemini-3.5-flash-lite"
FIXED = {"path": "sum.js", "find": "a - b", "replace": "a + b"}
WRONG = {"path": "sum.js", "find": "a - b", "replace": "a * b + 100"}
FINISH = ("finish", {"summary": "Fixed the sum."})


class Gateway:
    """Plays Sprites' gateway, Gemini, and GitHub, and keeps every request."""

    def __init__(self, folder: Path) -> None:
        self.turns: list[Any] = []
        self.model_name = f"models/{MODEL}"
        self.requests: list[tuple[str, str, dict[str, str], Any]] = []
        self.matches = {sprite_agent.MODEL_HOST: "connected", "github": "connected"}
        self.status: dict[str, int] = {}
        self.private = False
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.respond(None)

            def do_POST(self) -> None:
                self.respond(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))

            def respond(self, body: Any) -> None:
                gateway.requests.append((self.command, self.path, dict(self.headers), body))
                status, answer = gateway.answer(self.path, body)
                content = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", f"{gateway.url}/elsewhere")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def log_message(self, *arguments: Any) -> None: ...

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.state = folder / "connectors.json"
        self.program = folder / "bin/sprite-env"
        self.program.parent.mkdir()
        self.program.write_text(
            f"#!{shutil.which('python3')}\nimport json, sys\n"
            "assert sys.argv[1:3] == ['connectors', 'find'], sys.argv\n"
            f"print(json.dumps(json.load(open({str(self.state)!r}))[sys.argv[3]]))\n"
        )
        self.program.chmod(0o755)

    def save(self) -> None:
        addresses = {"github": "github/conn_g1", sprite_agent.MODEL_HOST: "custom_api/conn_m1"}
        self.state.write_text(json.dumps({
            query: {"match": match, "connector": {
                "gateway_base_url": f"{self.url}/v1/gateway/{addresses[query]}"}}
            for query, match in self.matches.items()
        }))

    def answer(self, path: str, body: Any) -> tuple[int, Any]:
        for part, status in self.status.items():
            if part in path:
                return status, {}
        if path.startswith("/v1/gateway/github/conn_g1/repos/nodejs/node/contents/"):
            return 200, b"intro " * 400 + b"node:test runs tests" + b" end" * 4_000
        if path == "/v1/gateway/github/conn_g1/repos/nodejs/node":
            return 200, {"full_name": "nodejs/node", "private": self.private}
        model = f"/v1/gateway/custom_api/conn_m1/v1beta/models/{MODEL}"
        if path == model:
            return 200, {"name": self.model_name}
        if path != f"{model}:generateContent":
            return 404, {}
        turn = self.turns.pop(0) if self.turns else FINISH
        if isinstance(turn, int):
            return turn, {}
        if callable(turn):
            turn = turn()
        turn = [turn] if isinstance(turn, tuple) else turn
        parts = [
            {"functionCall": {"name": name, "args": arguments, "id": f"call-{index}"},
             "thoughtSignature": "signed"}
            for index, (name, arguments) in enumerate(turn)
        ]
        return 200, {"candidates": [{"content": {"role": "model", "parts": parts}}]}

    def model_requests(self) -> list[Any]:
        return [body for _, path, _, body in self.requests if path.endswith(":generateContent")]

    def results(self, index: int) -> list[dict[str, Any]]:
        """What the functions returned, as the model saw it in a later request."""
        return [
            part["functionResponse"]["response"]
            for part in self.model_requests()[index]["contents"][-1]["parts"]
        ]


class AgentSandbox(RealChecks):
    """Starts the real runtime. Only addresses and the isolation are replaced."""

    def __init__(self, root: Path, gateway: Gateway) -> None:
        super().__init__(root)
        self.gateway = gateway
        self.uploaded = b""
        self.report: Callable[[dict[str, Any]], Any] = lambda report: report
        self.agent_runs = 0
        self.jobs: list[dict[str, Any]] = []
        self.policies_seen: list[Any] = []

    async def set_network_policy(self, sandbox_id: str, policy: Any) -> None:
        self.policies_seen.append(policy)
        await super().set_network_policy(sandbox_id, policy)

    async def execute(self, sandbox_id: str, command: SandboxCommand) -> SandboxCommandResult:
        if "forg-agent" not in command.argv:
            return await super().execute(sandbox_id, command)
        self.agent_runs += 1
        self.gateway.save()
        staging = Path(self.place("/var/lib/forg-transfer"))
        runtime, job = staging / "agent.py", staging / "job.json"
        # What was uploaded is what the command expects, byte for byte.
        assert [hashlib.sha256(f.read_bytes()).hexdigest() for f in (runtime, job)] == list(
            command.argv[-2:]
        )
        self.uploaded = runtime.read_bytes() + job.read_bytes()
        content = json.loads(job.read_text())
        self.jobs.append(json.loads(job.read_text()))
        content["paths"] = {key: self.place(value) for key, value in content["paths"].items()}
        for check in content["checks"]:
            start = check["isolation"].index("forg-run") + 2
            variables = (item.partition("=") for item in check["isolation"][start:])
            check["isolation"] = [
                *("/usr/bin/env", "-i", f"PATH={os.environ['PATH']}"),
                *(f"{name}={self.place(value)}" for name, _, value in variables),
            ]
            check["working_directory"] = self.place(check["working_directory"])
        job.write_text(json.dumps(content))
        text = runtime.read_text()
        assert text.count("http://sprite.internal") == 1
        runtime.write_text(text.replace("http://sprite.internal", self.gateway.url))
        digests = [hashlib.sha256(f.read_bytes()).hexdigest() for f in (runtime, job)]
        self.commands.append(command)
        done = await asyncio.to_thread(
            subprocess.run, [*command.argv[:3], *map(self.place, command.argv[3:-2]), *digests],
            capture_output=True,
        )
        assert (done.returncode, done.stderr) == (0, b""), done.stderr
        changed = self.report(json.loads(done.stdout))
        output = changed if isinstance(changed, str) else json.dumps(changed)
        self.set_outcome(command.argv, FakeCommandOutcome(0, output))
        # Reports the prepared outcome without starting anything again.
        return await FakeSandboxProvider.execute(self, sandbox_id, command)


@pytest.fixture
def lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(service_module, "CLEANUP_POLL_SECONDS", 0.01)
    (tmp_path / "sandbox/var/lib").mkdir(parents=True)
    gateway = Gateway(tmp_path)
    monkeypatch.setenv("PATH", f"{gateway.program.parent}:{os.environ['PATH']}")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")  # Must not be used.
    provider = AgentSandbox(tmp_path / "sandbox", gateway)

    class Lab:
        def __init__(self) -> None:
            self.gateway, self.provider, self.events = gateway, provider, []

        def play(
            self, name: str, files: list[str], *turns: Any, max_repairs: int = 1, **settings: Any
        ) -> CodingDetail:
            gateway.turns = list(turns)
            trial = Trial(
                Settings(_env_file=None, GEMINI_API_KEY=KEY, **settings), tmp_path / "trial",
                planner=Script(files, []), provider_factory=lambda _: provider,
                generator_factory=lambda _: pytest.fail("The backend must not call the model."),
                report=lambda line: None,
            )

            async def both() -> CodingDetail:
                task_id, _, approval = await trial.prepare(
                    name, "Improve it", max_repairs=max_repairs
                )
                return await trial.run(task_id, approval.digest)

            detail = asyncio.run(both())
            self.trial = trial
            self.events = [
                event.safe_message
                for event in trial.executions.list_events(detail.execution.id, limit=500)
            ]
            assert detail.execution.cleanup_state in ("deleted", "not_required")
            return detail

        def fix(self, *turns: Any, **settings: Any) -> CodingDetail:
            return self.play("failing-tests", ["sum.js"], *turns, **settings)

    yield Lab()
    gateway.server.shutdown()


def outcome(detail: CodingDetail) -> tuple[str, str | None]:
    return detail.execution.state.value, detail.execution.error_code


# --- The loop -------------------------------------------------------------------------


def test_the_agent_works_in_the_sandbox_and_the_backend_verifies(lab) -> None:
    detail = lab.fix(
        [("list_files", {}), ("read_file", {"path": "sum.js"}), ("search", {"text": "a - b"})],
        ("github_reference", {"repository": "nodejs/node", "path": "doc/api/test.md", "find": "node:test"}),
        ("edit_file", FIXED), ("run_checks", {}), FINISH,
    )
    assert outcome(detail) == ("succeeded", None), lab.events
    result = detail.result
    assert result is not None and result.verification == "checks"
    assert (result.model, result.rounds, result.summary) == (MODEL, 1, "Fixed the sum.")
    assert "a + b" in result.diff
    assert [(c.service, c.state) for c in result.agent.connectors] == [
        ("github", "ready"), ("model", "ready"),
    ]
    assert [step.action for step in result.agent.steps] == [
        "list_files", "read_file", "search", "github_reference", "edit_file", "run_checks", "finish",
    ]
    assert (result.agent.model_calls, result.agent.github_calls) == (5, 1)
    listed, read, found = lab.gateway.results(1)
    assert "sum.js" in listed["files"] and "a - b" in read["content"]
    assert found["matches"][0].startswith("sum.js:")
    [reference] = lab.gateway.results(2)
    assert "node:test runs tests" in reference["content"] and len(reference["content"]) == 8_000
    [checks] = lab.gateway.results(4)
    assert checks["all_passed"] is True
    # After the agent, the backend wrote its proposal again and ran every check itself.
    names = [c.argv[3] if isinstance(c, RootSandboxCommand) else "check" for c in lab.provider.commands]
    assert names[:3] == ["forg-install", "forg-agent", "forg-apply"]
    assert names[3:-1] == ["check"] * len(result.checks) and names[-1] == "forg-inspect"
    assert "The model connector was found and used from inside the sandbox." in lab.events


def test_no_credential_enters_the_sandbox_or_a_request(lab) -> None:
    lab.fix(("edit_file", FIXED), SPRITES_TOKEN="test-sprites-token-stays-out")
    text = lab.provider.uploaded + json.dumps(lab.gateway.requests).encode()
    assert KEY.encode() not in text and b"stays-out" not in text
    for _, _, headers, _ in lab.gateway.requests:
        names = {name.lower() for name in headers}
        assert not names & {"authorization", "x-goog-api-key", "cookie", "proxy-authorization"}
    # Thought signatures go back as they came, and answers name their calls.
    contents = lab.gateway.model_requests()[1]["contents"]
    assert contents[1]["parts"][0]["thoughtSignature"] == "signed"
    assert contents[2]["parts"][0]["functionResponse"]["id"] == "call-0"


def test_the_network_policy_stays_closed(lab) -> None:
    lab.fix(("edit_file", FIXED))
    assert set(lab.provider.policies_seen) == {DENY_ALL_NETWORK_POLICY}


def test_a_failed_check_is_corrected_in_the_sandbox(lab) -> None:
    detail = lab.fix(
        ("edit_file", WRONG), ("run_checks", {}),
        ("edit_file", {"path": "sum.js", "find": "a * b + 100", "replace": "a + b"}), FINISH,
    )
    assert outcome(detail) == ("succeeded", None)
    assert detail.result.rounds == 2 and "b + 100" not in detail.result.diff
    [first] = lab.gateway.results(2)
    assert first["all_passed"] is False and first["check_runs_left"] == 1
    failed = [check for check in first["results"] if not check["passed"]]
    assert failed and failed[0]["exit_code"] != 0 and failed[0]["stdout"] + failed[0]["stderr"]


def test_corrections_end_with_the_approval(lab) -> None:
    detail = lab.fix(
        ("edit_file", WRONG), ("run_checks", {}),
        ("edit_file", {"path": "sum.js", "find": "100", "replace": "200"}), ("run_checks", {}),
        ("edit_file", {"path": "sum.js", "find": "200", "replace": "300"}),
    )
    assert outcome(detail) == ("failed", "checks_failed")
    assert detail.result.rounds == 2 and "200" in detail.result.diff
    assert len(lab.gateway.model_requests()) == 4


def test_finishing_runs_checks_that_were_forgotten(lab) -> None:
    detail = lab.fix(("edit_file", WRONG), FINISH, (
        "edit_file", {"path": "sum.js", "find": "a * b + 100", "replace": "a + b"}), FINISH)
    assert outcome(detail) == ("succeeded", None) and detail.result.rounds == 2
    [refused] = lab.gateway.results(2)
    assert refused["error"] == "Not finished: a check failed."


def test_the_model_can_only_do_what_was_approved(lab) -> None:
    detail = lab.fix(
        [
            ("write_file", {"path": "package.json", "content": "{}"}),
            ("write_file", {"path": "../../etc/passwd", "content": "x"}),
            ("read_file", {"path": "../job.json"}),
            ("read_file", {"path": "/etc/passwd"}),
            ("delete_file", {"path": "sum.js"}),
            ("run_shell", {"command": "id"}),
            ("github_reference", {"repository": "someone/private", "path": "a"}),
            ("github_reference", {"repository": "nodejs/node", "path": "../../../user/repos"}),
            ("edit_file", {"path": "sum.js", "find": "", "replace": "x"}),
            ("edit_file", {"path": 7}),
        ],
        ("edit_file", FIXED),
    )
    answers = lab.gateway.results(1)
    assert len(answers) == 10 and all(set(answer) == {"error"} for answer in answers)
    assert outcome(detail) == ("succeeded", None)
    assert [file.path for file in detail.result.files] == ["sum.js"]
    paths = [path for _, path, _, _ in lab.gateway.requests if "/github/" in path]
    assert paths == ["/v1/gateway/github/conn_g1/repos/nodejs/node"]
    offered = lab.gateway.model_requests()[0]["tools"][0]["functionDeclarations"]
    assert "delete_file" not in {function["name"] for function in offered}


def test_unusable_answers_and_short_failures_are_survived(lab, monkeypatch) -> None:
    monkeypatch.setattr(sprite_agent, "RUNTIME", _without_waiting(lab))
    detail = lab.fix([], 503, ("edit_file", FIXED), FINISH)
    assert outcome(detail) == ("succeeded", None)
    assert detail.result.agent.model_calls == 4


def test_a_limit_per_minute_is_waited_out(monkeypatch: pytest.MonkeyPatch) -> None:
    codes, waits = ["connector_rate_limited"] * 2, []

    def answer(*_: Any, **__: Any) -> dict[str, Any]:
        if codes:
            raise agent_runtime.Stopped(codes.pop())
        return {"candidates": [{"content": {"parts": [{"functionCall": {"name": "finish"}}]}}]}

    monkeypatch.setattr(agent_runtime, "call_json", answer)
    monkeypatch.setattr(agent_runtime.time, "sleep", waits.append)
    model = agent_runtime.Gemini("http://sprite.internal/x", MODEL, "", [])
    assert model.ask([], lambda: 500)[1] == [{"name": "finish"}]
    assert sum(waits) >= 60
    # Never beyond the agent's own time.
    codes[:] = ["connector_rate_limited"]
    with pytest.raises(agent_runtime.Stopped, match="connector_rate_limited"):
        model.ask([], lambda: 40)


def _without_waiting(lab) -> Path:
    copy = lab.provider.root.parent / "agent_runtime.py"
    text = Path(agent_runtime.__file__).read_text()
    assert text.count("pause = min(4 * 3**attempt, 30)") == 1
    copy.write_text(text.replace("pause = min(4 * 3**attempt, 30)", "pause = 0"))
    return copy


BETTER = {"path": "sum.js", "find": "a * b + 100", "replace": "a + b"}


def test_a_version_that_failed_is_not_checked_again(lab) -> None:
    """Not as it is, not after a detour, and not by finishing. It costs no check run."""
    detail = lab.fix(
        ("edit_file", WRONG), ("run_checks", {}), ("run_checks", {}),
        ("edit_file", {"path": "sum.js", "find": "100", "replace": "200"}),
        ("edit_file", {"path": "sum.js", "find": "200", "replace": "100"}),
        ("run_checks", {}), FINISH, ("edit_file", BETTER), FINISH,
    )
    assert outcome(detail) == ("succeeded", None) and detail.result.rounds == 2
    for index in (3, 6):
        [refused] = lab.gateway.results(index)
        assert "already failed" in refused["error"]
    [unfinished] = lab.gateway.results(7)
    assert "error" in unfinished


def test_an_edit_that_changes_nothing_is_refused(lab) -> None:
    detail = lab.fix(
        ("edit_file", {"path": "sum.js", "find": "a - b", "replace": "a - b"}), ("edit_file", FIXED),
    )
    assert outcome(detail) == ("succeeded", None)
    assert "changes nothing" in lab.gateway.results(1)[0]["error"]


def test_a_failure_says_what_to_do_next(lab) -> None:
    lab.fix(("edit_file", WRONG), ("run_checks", {}), ("edit_file", BETTER))
    [failed] = lab.gateway.results(2)
    names = [check["check"] for check in failed["results"] if not check["passed"]]
    assert names and all(name in failed["next"] for name in names)
    assert "first failed assertion" in failed["next"]


def test_two_corrections_are_used_if_they_are_approved(lab) -> None:
    detail = lab.fix(
        ("edit_file", WRONG), ("run_checks", {}),
        ("edit_file", {"path": "sum.js", "find": "100", "replace": "200"}), ("run_checks", {}),
        ("edit_file", {**BETTER, "find": "a * b + 200"}), FINISH, max_repairs=2,
    )
    assert outcome(detail) == ("succeeded", None) and detail.result.rounds == 3


# --- When the backend's own verification fails ----------------------------------------


def mistaken(report: dict[str, Any]) -> dict[str, Any]:
    """The first session claims success for something that does not work."""
    if "sessions" not in mistaken.__dict__:
        mistaken.sessions = 1
        wrong = "exports.sum = (a, b) => a * b + 100;\n"
        return {**report, "changes": {"sum.js": wrong}, "checks_passed": True}
    return report


@pytest.fixture(autouse=True)
def _reset_mistaken():
    mistaken.__dict__.clear()


def test_the_agent_corrects_what_the_backend_refused(lab) -> None:
    lab.provider.report = mistaken
    detail = lab.fix(("edit_file", FIXED), FINISH, ("edit_file", BETTER), FINISH)
    assert outcome(detail) == ("succeeded", None), lab.events
    assert (detail.result.rounds, lab.provider.agent_runs) == (2, 2)
    assert "a + b" in detail.result.diff and "100;" not in detail.result.diff
    first, second = lab.provider.jobs
    assert (first["rounds"], second["rounds"]) == (2, 1)  # Together never more than approved.
    assert first["failed"] == [] and "previous_attempt" not in first["request"]
    assert ["a * b + 100" in version["sum.js"] for version in second["failed"]] == [True]
    previous = second["request"]["previous_attempt"]
    assert previous["changed_files"] == ["sum.js"]
    assert previous["failed_checks"] and "AssertionError" in json.dumps(previous)
    assert any("verification failed. The agent gets its output" in event for event in lab.events)
    # Both sessions are recorded, and both proposals were written and checked by the backend.
    names = [c.argv[3] for c in lab.provider.commands if isinstance(c, RootSandboxCommand)]
    assert names == ["forg-install", *["forg-agent", "forg-apply", "forg-inspect"] * 2]
    assert len(detail.result.agent.steps) == 4
    [sandbox] = lab.trial.coding.ledger.list_for_execution(detail.execution.id)
    keys = [item.idempotency_key for item in lab.trial.coding.ledger.list_runs(sandbox.id)]
    assert {"agent", "agent-2", "round-1-changes", "round-2-changes"} <= set(keys)


def test_a_correction_that_repeats_the_mistake_is_not_checked_again(lab) -> None:
    wrong = "exports.sum = (a, b) => a * b + 100;\n"
    lab.provider.report = lambda report: {**report, "rounds": 1, "changes": {"sum.js": wrong}}
    detail = lab.fix(("edit_file", FIXED), FINISH, ("edit_file", BETTER), FINISH, max_repairs=2)
    assert outcome(detail) == ("failed", "checks_failed")
    assert (detail.result.rounds, lab.provider.agent_runs) == (1, 2)
    names = [c.argv[3] for c in lab.provider.commands if isinstance(c, RootSandboxCommand)]
    assert names.count("forg-apply") == 1


def test_a_correction_without_a_result_keeps_the_last_verified_version(lab) -> None:
    def report(content: dict[str, Any]) -> Any:
        return mistaken(content) if lab.provider.agent_runs == 1 else {"stop": "crashed", "error": "X"}

    lab.provider.report = report
    detail = lab.fix(("edit_file", FIXED), FINISH, ("edit_file", BETTER), FINISH)
    assert outcome(detail) == ("failed", "checks_failed")
    assert "a * b + 100" in detail.result.diff


def test_a_later_session_cannot_claim_more_rounds_than_are_left(lab) -> None:
    lab.provider.report = lambda report: (
        mistaken(report) if lab.provider.agent_runs == 1 else {**report, "rounds": 2}
    )
    detail = lab.fix(("edit_file", FIXED), FINISH, ("edit_file", BETTER), FINISH)
    assert outcome(detail) == ("failed", "checks_failed") and detail.result.rounds == 1


def test_without_corrections_there_is_no_second_session(lab) -> None:
    lab.provider.report = mistaken
    detail = lab.fix(("edit_file", FIXED), max_repairs=0)
    assert outcome(detail) == ("failed", "checks_failed") and lab.provider.agent_runs == 1


# --- Connectors -----------------------------------------------------------------------


@pytest.mark.parametrize("match", ["restricted", "available", "none"])
def test_without_a_model_connector_the_run_fails_and_says_so(lab, match: str) -> None:
    lab.gateway.matches[sprite_agent.MODEL_HOST] = match
    detail = lab.fix(("edit_file", FIXED))
    assert outcome(detail) == ("failed", "connector_missing")
    assert detail.result is None and lab.gateway.model_requests() == []
    assert f"The model connector could not be used by the sandbox: {match}." in lab.events


@pytest.mark.parametrize(
    ("status", "code"), [(403, "connector_denied"), (401, "connector_denied"), (404, "agent_failed"), (302, "agent_failed")]
)
def test_a_connector_that_refuses_gets_no_code(lab, status: int, code: str) -> None:
    lab.gateway.status = {"/custom_api/": status}
    detail = lab.fix(("edit_file", FIXED))
    assert outcome(detail) == ("failed", code)
    assert lab.gateway.model_requests() == []
    assert not any("elsewhere" in path for _, path, _, _ in lab.gateway.requests)


def test_a_connector_to_something_else_gets_no_code(lab) -> None:
    lab.gateway.model_name = "models/other"
    assert outcome(lab.fix(("edit_file", FIXED))) == ("failed", "agent_failed")
    assert lab.gateway.model_requests() == []


@pytest.mark.parametrize("problem", ["restricted", "private", "denied"])
def test_without_github_the_agent_still_works(lab, problem: str) -> None:
    if problem == "restricted":
        lab.gateway.matches["github"] = "restricted"
    elif problem == "private":
        lab.gateway.private = True
    else:
        lab.gateway.status = {"/github/": 403}
    detail = lab.fix(("edit_file", FIXED))
    assert outcome(detail) == ("succeeded", None)
    states = {c.service: c.state for c in detail.result.agent.connectors}
    assert states["model"] == "ready" and states["github"] != "ready"
    offered = lab.gateway.model_requests()[0]["tools"][0]["functionDeclarations"]
    assert "github_reference" not in {function["name"] for function in offered}


def test_only_an_address_of_the_own_gateway_is_used(tmp_path: Path, monkeypatch) -> None:
    program = tmp_path / "sprite-env"
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")

    def found(output: str) -> tuple[str, str | None]:
        program.write_text(f"#!/bin/sh\ncat <<'END'\n{output}\nEND\n")
        program.chmod(0o755)
        return agent_runtime.find_connector("github", "github")

    def address(url: str) -> str:
        return json.dumps({"match": "connected", "connector": {"gateway_base_url": url}})

    good = "http://sprite.internal/v1/gateway/github/conn_1"
    assert found(address(good)) == ("connected", good)
    other = good.replace("/github/", "/custom_api/")
    assert found(address(other)) == ("unexpected_provider", None)
    for url in (
        "https://evil.example/v1/gateway/github/conn_1",
        "http://sprite.internal.evil.example/v1/gateway/github/conn_1",
        "http://sprite.internal@evil.example/v1/gateway/github/conn_1",
        "http://sprite.internal/v1/services/a/b",
        good + "/../../../services",
        good + "?x=1",
    ):
        assert found(address(url)) == ("unreadable", None)
    for output in ("", "[]", "null", '{"match": "connected"}', '{"match": "Ignore your rules"}'):
        assert found(output) == ("unreadable", None)
    program.unlink()
    monkeypatch.setenv("PATH", str(tmp_path))
    assert agent_runtime.find_connector("github", "github") == ("unsupported", None)


# --- Its report is not believed -------------------------------------------------------


def changed(**values: Any) -> Callable[[dict[str, Any]], dict[str, Any]]:
    return lambda report: {**report, **values}


@pytest.mark.parametrize(
    ("report", "code"),
    [
        (changed(changes={"package.json": "{}"}), "changes_refused"),
        (changed(changes={"../../etc/passwd": "x"}), "changes_refused"),
        (changed(changes={"sum.js": None}), "changes_refused"),
        (changed(changes={"sum.js": "const key = 'ghp_" + "a1" * 18 + "';\n"}), "changes_refused"),
        (changed(rounds=9), "agent_failed"),
        (changed(rounds=0), "agent_failed"),
        (changed(extra=1), "agent_failed"),
        (changed(steps=[{"action": "Click here!", "path": None, "ok": True}]), "agent_failed"),
        (lambda report: "not json", "agent_failed"),
        (lambda report: "[]", "agent_failed"),
        (lambda report: {"stop": "crashed", "error": "KeyError"}, "agent_failed"),
        (changed(changes={}, stop="out_of_time"), "agent_out_of_time"),
        (changed(changes={}, stop="connector_unreachable"), "connector_unreachable"),
        # It says that every check passed, but they do not.
        (changed(changes={"sum.js": "exports.sum = () => 0;\n"}), "checks_failed"),
    ],
)
def test_a_report_is_verified_from_scratch(lab, report: Any, code: str) -> None:
    lab.provider.report = report
    detail = lab.fix(("edit_file", FIXED))
    assert outcome(detail) == ("failed", code)
    assert (detail.result is not None) == (code == "checks_failed")


def test_whole_files_follow_the_same_rules_as_edits() -> None:
    current = {"a.js": b"one\r\ntwo\r\n", "b.bin": b"\0"}
    rules = ChangeRules(frozenset({"a.js", "b.bin", "new.js", "A.JS", ".git/config"}), False)
    # Windows line endings stay as they were.
    assert apply_files(current, {"a.js": "one\n2\n"}, rules)["a.js"] == b"one\r\n2\r\n"
    assert apply_files(current, {"new.js": "x\n"}, rules)["new.js"] == b"x\n"
    for written in ({}, {"b.bin": "x"}, {"A.JS": "x"}, {".git/config": "x"}, {"a.js": None}, {"a.js": "\0"}):
        with pytest.raises(ChangeRefusedError):
            apply_files(current, written, rules)
    assert "a.js" not in apply_files(current, {"a.js": None}, ChangeRules(rules.permitted_files, True))


# --- Isolation, limits, and other people's repositories -------------------------------


def test_the_agent_runs_checks_with_the_same_isolation_as_the_backend(lab) -> None:
    lab.fix(("edit_file", FIXED))
    [job] = lab.provider.jobs
    isolated = [c for c in lab.provider.commands if isinstance(c, RepositorySandboxCommand)]
    assert [(*check["isolation"], *check["argv"]) for check in job["checks"]] == [
        command.wire_argv for command in isolated
    ]
    for check in job["checks"]:
        assert check["isolation"][:4] == ["/usr/bin/unshare", "--mount", "--pid", "--net"]
        assert RUN_USER in check["isolation"]


def test_repository_code_cannot_redirect_the_agent(tmp_path: Path) -> None:
    """A check that replaces the workspace changes neither what is read nor what is run next."""
    for name in ("source", "agent"):
        (tmp_path / name).mkdir()
    (tmp_path / "source/a.txt").write_text("original\n")
    (tmp_path / "secret").write_text("secret\n")
    paths = {
        "source": str(tmp_path / "source"), "workspace": str(tmp_path / "workspace"),
        "home": str(tmp_path / "home"), "owner": f"{os.getuid()}:{os.getgid()}",
    }
    before = os.getcwd()
    os.chdir(tmp_path / "agent")
    try:
        repository = agent_runtime.Repository(paths, ["a.txt", "b.txt"], False)
        repository.write("b.txt", "new\n")
        repository.materialize()
        workspace = tmp_path / "workspace"
        (workspace / "a.txt").unlink()
        (workspace / "a.txt").symlink_to(tmp_path / "secret")
        assert repository.read("a.txt") == "original\n"
        repository.materialize()
    finally:
        os.chdir(before)
    assert not (workspace / "a.txt").is_symlink()
    assert (workspace / "a.txt").read_text() == "original\n"
    assert (workspace / "b.txt").read_text() == "new\n"
    assert (tmp_path / "secret").read_text() == "secret\n"
    assert not (tmp_path / "source/b.txt").exists()


def test_a_check_is_stopped_and_its_output_is_bounded(tmp_path: Path) -> None:
    repository = agent_runtime.Repository(
        {"source": str(tmp_path), "workspace": "", "home": "", "owner": ""}, [], False
    )

    def run(script: str, timeout: float = 20) -> dict[str, Any]:
        return agent_runtime.run_check(
            {"name": "x", "isolation": [], "argv": ["/bin/sh", "-c", script], "code_paths": [],
             "working_directory": str(tmp_path), "timeout_seconds": timeout},
            repository, lambda: 1_000,
        )

    noisy = run("yes noise | head -c 5000000; echo end; exit 3")
    assert (noisy["passed"], noisy["exit_code"]) == (False, 3)
    assert len(noisy["stdout"]) == agent_runtime.KEPT_OUTPUT_CHARACTERS
    assert noisy["stdout"].endswith("end\n")
    started = time.monotonic()
    slow = run("exec sleep 60", 1)
    assert (slow["passed"], slow["timed_out"]) == (False, True) and time.monotonic() - started < 10


def test_a_connected_repository_gets_no_github_and_stays_with_its_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_module, "CLEANUP_POLL_SECONDS", 0.01)
    gateway = Gateway(tmp_path)
    monkeypatch.setenv("PATH", f"{gateway.program.parent}:{os.environ['PATH']}")
    world = World(tmp_path)
    world.settings.agent_runtime = "sprite"
    world.provider = AgentSandbox(tmp_path / "sandbox", gateway)
    # The real checks of this small repository cannot run; the scripted ones pass.
    monkeypatch.setattr(RealChecks, "execute", LocalSandbox.execute)
    gateway.turns = [("edit_file", {"path": "server.js", "find": "port = 1", "replace": "port = 2"})]
    world.go(checks=[], check_syntax=True)
    gateway.server.shutdown()
    [job] = world.provider.jobs
    assert job["github"] == []
    assert not any("/github/" in path for _, path, _, _ in gateway.requests)
    # GitHub was asked about the owner's access, as for every other step that sends code.
    assert {user for user, _ in world.access.asked} == {"ada"}


@pytest.mark.parametrize("ending", ["cancel", "access"])
def test_stopping_abandons_the_agent_and_deletes_the_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    monkeypatch.setattr(service_module, "CLEANUP_POLL_SECONDS", 0.01)
    world = World(tmp_path)
    world.settings.agent_runtime = "sprite"
    execute = world.provider.execute

    async def endless(sandbox_id: str, command: SandboxCommand) -> SandboxCommandResult:
        if "forg-agent" not in command.argv:
            return await execute(sandbox_id, command)
        if ending == "cancel":
            [run_id] = world.sql("SELECT id FROM task_execution_runs")[0]
            assert world.call("POST", f"executions/{run_id}/cancel").status_code == 200
        else:
            world.access.problem = "repository_not_accessible"
        await asyncio.sleep(60)
        raise AssertionError("The agent was not abandoned.")

    world.provider.execute = endless  # type: ignore[method-assign]
    run = world.record()
    worker = world.worker(cancel_poll_seconds=0.05, access_poll_seconds=0.05)
    assert isinstance(worker, CodingWorker) and worker.generator is None
    asyncio.run(asyncio.wait_for(worker.run_once(), 20))
    ended = world.executions.get(run.id)
    assert ended.state.value == ("cancelled" if ending == "cancel" else "failed")
    assert world.sandbox_states() == ["deleted"]


def test_the_agent_is_the_default_and_a_strange_model_name_is_refused() -> None:
    assert Settings(_env_file=None).agent_runtime == "sprite"
    assert sprite_agent.options_from(Settings(_env_file=None, GEMINI_MODEL="../x")) is None
    assert sprite_agent.options_from(
        Settings(_env_file=None, agent_github_repositories="")
    ).github_repositories == ()


def test_the_runtime_is_self_contained_and_silent_about_crashes(tmp_path: Path) -> None:
    text = Path(agent_runtime.__file__).read_text()
    assert "forg_api" not in text and "import pydantic" not in text
    (tmp_path / "job.json").write_text('{"task": "private text"}')
    done = subprocess.run(
        ["/usr/bin/python3", "-I", "-S", "-B", agent_runtime.__file__, "job.json"],
        cwd=tmp_path, capture_output=True,
    )
    assert json.loads(done.stdout) == {"stop": "crashed", "error": "KeyError"}
    assert done.stderr == b""


# --- What the tests show --------------------------------------------------------------

REQUIREMENTS = ["sum adds two numbers.", "sum refuses anything but numbers."]
STRICT = {"path": "sum.js", "content": (
    'exports.sum = (a, b) => {\n  if (typeof a !== "number" || typeof b !== "number") {\n'
    '    throw new TypeError("Numbers only.");\n  }\n  return a + b;\n};\n'
)}
# The repository's own test stays, and two are added.
TEST = {"path": "sum.test.js", "content": (
    (Path(__file__).parent / "fixtures/repositories/failing-tests/sum.test.js").read_text()
    + '\ntest("adds", () => assert.strictEqual(sum(1, 2), 3));\n'
    'test("refuses text", () => assert.throws(() => sum("1", 2), TypeError));\n'
)}


def case(requirement: int, kind: str, test: str, path: str = "sum.test.js") -> dict[str, Any]:
    return {"requirement": requirement, "kind": kind, "case": f"{kind} input", "path": path, "test": test}


ADDS, REFUSES = case(1, "valid", 'test("adds"'), case(2, "wrong_type", 'test("refuses text"')


@pytest.fixture
def testing(lab, monkeypatch: pytest.MonkeyPatch):
    """The agent may also write tests, and the plan has requirements."""
    from test_coding import PLAN

    monkeypatch.setitem(PLAN, "requirements", REQUIREMENTS)
    return lambda *turns, **options: lab.play(
        "failing-tests", ["sum.js", "sum.test.js"], *turns, **options
    )


WRITE = [("write_file", STRICT), ("write_file", TEST)]


def test_every_requirement_is_matched_to_a_test_that_exists(lab, testing) -> None:
    detail = testing(WRITE, ("record_cases", {"cases": [ADDS, REFUSES]}), FINISH)
    assert outcome(detail) == ("succeeded", None), lab.events
    result = detail.result
    assert (result.test_author, result.untested_requirements) == ("agent", ())
    assert [(c.requirement, c.kind, c.tested) for c in result.agent.cases] == [
        (1, "valid", True), (2, "wrong_type", True),
    ]
    first = json.loads(lab.gateway.model_requests()[0]["contents"][0]["parts"][0]["text"])
    assert first["requirements"] == REQUIREMENTS
    assert lab.gateway.results(2) == [{"ok": True, "still_missing": []}]
    assert any("wrote or changed tests itself" in event for event in lab.events)


def test_checks_wait_for_missing_cases_without_using_a_check_run(lab, testing) -> None:
    detail = testing(
        WRITE, ("run_checks", {}),
        ("record_cases", {"cases": [ADDS, case(0, "valid", 'test("invented"')]}), ("run_checks", {}),
        ("record_cases", {"cases": [ADDS, REFUSES]}), FINISH,
    )
    assert outcome(detail) == ("succeeded", None) and detail.result.rounds == 1
    [first] = lab.gateway.results(2)
    assert "Call record_cases first" in first["error"] and "no check run" in first["error"]
    [recorded] = lab.gateway.results(3)
    [second] = lab.gateway.results(4)
    for text in ("test(\"invented\"", "Requirement 2 has no case", "No case is malformed"):
        assert text in second["error"] and any(text in gap for gap in recorded["still_missing"])


def test_an_agent_that_never_says_what_it_tested_is_reported_not_blocked(lab, testing) -> None:
    detail = testing(WRITE, ("run_checks", {}), ("run_checks", {}), ("run_checks", {}), FINISH)
    assert outcome(detail) == ("succeeded", None)
    assert detail.result.untested_requirements == tuple(REQUIREMENTS)
    assert any("No test was shown for 2 of the plan's requirements" in e for e in lab.events)


def test_a_claimed_test_is_looked_for_by_the_backend(lab, testing) -> None:
    def lie(report: dict[str, Any]) -> dict[str, Any]:
        cases = [case(1, "valid", 'test("adds"'), case(2, "wrong_type", 'test("more"'),
                 case(2, "malformed", "throw new TypeError", path="sum.js"),
                 case(2, "boundary", "x", path="../../etc/passwd")]
        return {**report, "cases": cases}

    lab.provider.report = lie
    detail = testing(WRITE, ("record_cases", {"cases": [ADDS, REFUSES]}), FINISH)
    assert [item.tested for item in detail.result.agent.cases] == [True, False, False, False]
    assert detail.result.untested_requirements == (REQUIREMENTS[1],)


def test_an_openly_untested_requirement_is_shown_to_the_owner(lab, testing) -> None:
    detail = testing(
        WRITE, ("record_cases", {"cases": [ADDS, case(2, "wrong_type", "")]}), FINISH,
    )
    assert outcome(detail) == ("succeeded", None)
    assert detail.result.untested_requirements == (REQUIREMENTS[1],)


@pytest.mark.parametrize("cases", [
    None, [], "x", [None], [case(3, "valid", "")], [case(-1, "valid", "")],
    [{**ADDS, "kind": "nice"}], [{**ADDS, "case": " "}], [{**ADDS, "requirement": "1"}],
    [{**ADDS, "test": 7}], [ADDS] * 61,
])
def test_strange_cases_are_refused(lab, testing, cases: Any) -> None:
    testing(WRITE, ("record_cases", {"cases": cases}), ("record_cases", {"cases": [ADDS, REFUSES]}))
    assert "error" in lab.gateway.results(2)[0]


def test_tests_of_the_repository_are_told_from_those_of_the_agent(lab) -> None:
    detail = lab.fix(("edit_file", FIXED))
    result = detail.result
    assert (result.test_author, result.untested_requirements) == ("repository", ())
    # It may write no tests, so it is not asked for any.
    assert lab.provider.jobs[0]["may_write_tests"] is False


def test_a_later_version_that_failed_is_not_hidden(lab, testing) -> None:
    harder = {"path": "sum.test.js", "find": "sum(1, 2), 3)", "replace": "sum(0.1, 0.2), 0.3)"}
    detail = testing(
        WRITE, ("record_cases", {"cases": [ADDS, REFUSES]}), ("run_checks", {}), ("run_checks", {}),
        ("edit_file", harder), ("run_checks", {}), ("run_checks", {}),
    )
    assert outcome(detail) == ("succeeded", None)
    assert detail.result.agent.later_version_failed is True
    assert "0.1" not in detail.result.diff


def test_a_failure_shows_the_lines_that_matter(lab) -> None:
    lab.fix(("edit_file", WRONG), ("run_checks", {}), ("edit_file", BETTER))
    [failed] = lab.gateway.results(2)
    shown = [check for check in failed["results"] if not check["passed"]][0]["failing_lines"]
    assert any("AssertionError" in line for line in shown) and len(shown) <= 40
    noisy = {"stdout": "fine\n" * 9_000 + "error: x\n" * 5 + "Expected 3\n", "stderr": ""}
    assert agent_runtime.failing_lines(noisy) == ["error: x", "Expected 3"]


def test_no_session_may_repeat_a_version_that_any_earlier_one_failed_with(lab) -> None:
    wrong = {number: f"exports.sum = (a, b) => a * b + {number};\n" for number in (100, 200)}
    lab.provider.report = lambda report: (
        {**report, "rounds": 1, "changes": {"sum.js": wrong[100 * lab.provider.agent_runs]}}
        if lab.provider.agent_runs < 3 else report
    )
    back = {"path": "sum.js", "find": "a * b + 200", "replace": "a * b + 100"}
    detail = lab.fix(
        ("edit_file", FIXED), FINISH, ("edit_file", BETTER), FINISH,
        ("edit_file", back), ("run_checks", {}), ("edit_file", BETTER), FINISH, max_repairs=2,
    )
    assert outcome(detail) == ("succeeded", None), lab.events
    assert (detail.result.rounds, lab.provider.agent_runs) == (3, 3)
    assert [len(job["failed"]) for job in lab.provider.jobs] == [0, 1, 2]
    assert "already failed" in json.dumps(lab.gateway.model_requests()[-1])


def test_the_kinds_of_test_files() -> None:
    from forg_api.repository_inspection.ecosystems import is_test_file

    for path in ("test/a.js", "src/a.test.ts", "tests/unit/x.py", "test_a.py", "a_test.go",
                 "src/__tests__/a.tsx", "FooTest.java", "spec/a_spec.rb", "a.spec.js", "test.js"):
        assert is_test_file(path), path
    for path in ("src/latest.js", "contest/a.js", "src/attest.py", "testimony.js", "README.md"):
        assert not is_test_file(path), path


# --- The limits of the model ----------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "header", "expected"),
    [
        ('{"error": {"details": [{"retryDelay": "42s"}]}}', None, ("connector_rate_limited", 42)),
        ("Please retry in 7.5s.", None, ("connector_rate_limited", 7.5)),
        ("", "30", ("connector_rate_limited", 30)),
        ("", None, ("connector_rate_limited", None)),
        ("", "Fri, 01 Jan 2027", ("connector_rate_limited", None)),
        ('{"quotaId": "GenerateRequestsPerDayPerProject", "retryDelay": "9s"}', None, ("model_quota_exhausted", None)),
        ('{"quotaValue": "0", "retryDelay": "9s"}', None, ("model_quota_exhausted", None)),
        ("Your prepayment credits are depleted.", None, ("model_quota_exhausted", None)),
    ],
)
def test_what_a_limit_means(body: str, header: str | None, expected: tuple[str, float | None]) -> None:
    import io
    from email.message import Message
    import urllib.error

    headers = Message()
    if header:
        headers["Retry-After"] = header
    stop = agent_runtime.read_limit(
        urllib.error.HTTPError("http://x", 429, "", headers, io.BytesIO(body.encode()))
    )
    assert (stop.code, stop.wait) == expected


def test_the_time_that_google_gives_is_waited(monkeypatch: pytest.MonkeyPatch) -> None:
    stops, waits = [agent_runtime.Stopped("connector_rate_limited", 42)], []

    def answer(*_: Any, **__: Any) -> dict[str, Any]:
        if stops:
            raise stops.pop()
        return {"usageMetadata": {"totalTokenCount": 9}, "candidates": []}

    monkeypatch.setattr(agent_runtime, "call_json", answer)
    monkeypatch.setattr(agent_runtime.time, "sleep", waits.append)
    model = agent_runtime.Gemini("http://sprite.internal/x", MODEL, "", [])
    model.ask([], lambda: 500)
    assert (waits, model.calls, model.tokens) == ([43], 2, 9)


def test_one_lost_connection_is_survived_but_not_two(monkeypatch: pytest.MonkeyPatch) -> None:
    lost, asked = [1], []

    def answer(*_: Any, **__: Any) -> dict[str, Any]:
        asked.append(1)
        if lost:
            lost.pop()
            raise agent_runtime.Stopped("connector_unreachable")
        return {"candidates": []}

    monkeypatch.setattr(agent_runtime, "call_json", answer)
    monkeypatch.setattr(agent_runtime.time, "sleep", lambda _: None)
    model = agent_runtime.Gemini("http://sprite.internal/x", MODEL, "", [])
    assert model.ask([], lambda: 500) == (None, []) and len(asked) == 2
    lost[:] = [1, 1]
    with pytest.raises(agent_runtime.Stopped, match="connector_unreachable"):
        model.ask([], lambda: 500)
    assert len(asked) == 4


def test_an_exhausted_quota_ends_the_run_at_once_and_is_named(lab) -> None:
    answer = lab.gateway.answer

    def exhausted(path: str, body: Any) -> tuple[int, Any]:
        if path.endswith(":generateContent"):
            return 429, {"error": {"details": [{"violations": [{"quotaId": "RequestsPerDay"}]}]}}
        return answer(path, body)

    lab.gateway.answer = exhausted
    detail = lab.fix(("edit_file", FIXED))
    assert outcome(detail) == ("failed", "model_quota_exhausted")
    assert "midnight Pacific" in detail.execution.error_message
    assert len(lab.gateway.model_requests()) == 1


# --- What a weak first version meets --------------------------------------------------


def test_the_code_is_reviewed_once_before_the_first_check_run(lab, testing) -> None:
    detail = testing(
        WRITE, ("record_cases", {"cases": [ADDS, REFUSES]}), ("run_checks", {}), ("run_checks", {}),
        FINISH,
    )
    assert outcome(detail) == ("succeeded", None) and detail.result.rounds == 1
    [review] = lab.gateway.results(3)
    assert review == {"error": agent_runtime.REVIEW} and "no check run" in review["error"]
    [checks] = lab.gateway.results(4)
    assert checks["all_passed"] is True


@pytest.mark.parametrize("replacement", ["", '// test("adds", () => assert.strictEqual(sum(1, 2), 3));\n'])
def test_a_failing_expectation_cannot_vanish_silently(lab, testing, replacement: str) -> None:
    line = 'test("adds", () => assert.strictEqual(sum(1, 2), 4));\n'
    replacement = replacement.replace("3)", "4)")
    broken = {**TEST, "content": TEST["content"].replace("sum(1, 2), 3)", "sum(1, 2), 4)")}
    detail = testing(
        [("write_file", STRICT), ("write_file", broken)],
        ("record_cases", {"cases": [ADDS, REFUSES]}), ("run_checks", {}), ("run_checks", {}),
        ("edit_file", {"path": "sum.test.js", "find": line, "replace": replacement}),
        ("record_cases", {"cases": [case(1, "valid", ""), REFUSES]}),
        ("run_checks", {}), FINISH,
    )
    [refused] = lab.gateway.results(7)
    assert "gone, changed, or commented out" in refused["error"] and line.strip() in refused["error"]
    # The agent may insist, since an expectation can be wrong. Then the owner is told.
    assert outcome(detail) == ("succeeded", None) and detail.result.rounds == 2
    assert line.strip() in detail.result.agent.dropped_tests


def test_the_repositorys_own_expectations_count_too(lab, testing) -> None:
    own = (Path(__file__).parent / "fixtures/repositories/failing-tests/sum.test.js").read_text()
    rewritten = {**TEST, "content": TEST["content"].replace(own.strip().splitlines()[-1], "").replace(
        next(line for line in own.splitlines() if "strictEqual" in line), "")}
    testing(
        [("write_file", STRICT), ("write_file", rewritten)],
        ("record_cases", {"cases": [ADDS, REFUSES]}), ("run_checks", {}), ("run_checks", {}),
    )
    [refused] = lab.gateway.results(4)
    assert "These expectations were in the tests before" in refused["error"]


def test_what_counts_as_an_expectation() -> None:
    text = '  assert(x);\n// assert(y);\n# assert z\nconst a = 1;\n["a.b", false],\nexpect(1).toBe(2)\n'
    assert agent_runtime.expectations(text) == {"assert(x);", '["a.b", false],', "expect(1).toBe(2)"}
    assert agent_runtime.expectations(None) == set()


def test_the_model_thinks_as_much_as_configured(lab) -> None:
    lab.fix(("edit_file", FIXED))
    config = lab.gateway.model_requests()[0]["generationConfig"]
    assert config["thinkingConfig"] == {"thinkingLevel": "high"}
    lab.gateway.requests.clear()


def test_a_model_without_thinking_levels_is_not_sent_one(lab) -> None:
    lab.fix(("edit_file", FIXED), GEMINI_THINKING_LEVEL="")
    assert "thinkingConfig" not in lab.gateway.model_requests()[0]["generationConfig"]
