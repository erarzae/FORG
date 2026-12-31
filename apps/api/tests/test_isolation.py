"""Several developers at once: nobody reaches another one's code, data, or quota.

The routes, the database, GitHub's rules, the indexing, and the worker are real. GitHub,
Pinecone, the model, and the sandbox are fakes, and every repository is synthetic.
"""

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from threading import Barrier
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from forg_api.api.v1.routes import executions as execution_routes
from forg_api.api.v1.routes import repositories as repository_routes
from forg_api.api.v1.routes import tasks as task_routes
from forg_api.execution import service as service_module
from forg_api.execution.authorization import NotAuthorizedError
from forg_api.execution.coding import CodingRequest, CodingService
from forg_api.execution.models import ExecutionCreate, ExecutionKind, ExecutionState
from forg_api.execution.recovery import ExecutionRecovery
from forg_api.execution.sandbox.fake_provider import FakeSandboxProvider
from forg_api.knowledge.pinecone import PineconeKnowledge, project_identity
from forg_api.repositories.deletion import RepositoryDeletionService
from forg_api.repositories.storage import open_snapshot_storage
from forg_api.repositories.workspaces import TaskWorkspaceResolver, snapshot_identity
from forg_api.repository_retrieval.service import RepositoryRetrievalService
from forg_api.storage.consent_repository import CONSENT_VERSION
from forg_api.storage.database import CURRENT_SCHEMA_VERSION, connection_scope
from forg_api.storage.execution_repository import ExecutionRepository, NotTaskOwnerError
from forg_api.storage.index_repository import IndexedFileState, RepositoryIndexRepository
from forg_api.storage.repository_repository import RepositoryRepository
from test_coding import LocalSandbox, Model
from test_github_app import ACME, OCTO, SHOP, SITE, GitHubWorld, lose_membership, reason
from test_repository_indexing import FakePineconeClient
from test_task_workspaces import SearchableDocuments

pytestmark = pytest.mark.skipif(
    not Path("/usr/bin/git").exists(), reason="Needs Linux and Git."
)

BODY = {"files": ["root/main.py"], "checks": [], "check_syntax": True, "max_repairs": 0}
EDIT = {
    "summary": "Renamed it.",
    "changes": [
        {
            "path": "root/main.py",
            "action": "modify",
            "edits": [{"find": "NAME", "replace": "TITLE"}],
        }
    ],
}
NO_CODE = "sha256:" + "0" * 64


class Documents(SearchableDocuments):
    """Also deletes by filter, as Pinecone does."""

    broken = False

    def delete(self, *, namespace: str, ids: Any = None, filter: Any = None) -> object:
        if self.broken:
            raise ConnectionError("detail from Pinecone")
        if filter is None:
            return super().delete(namespace=namespace, ids=ids)
        self.delete_calls.append((namespace, filter))
        wanted = {key: rule["$eq"] for part in filter["$and"] for key, rule in part.items()}
        bucket = self.data.get(namespace, {})
        for key in [
            key
            for key, document in bucket.items()
            if all(document.get(name) == value for name, value in wanted.items())
        ]:
            del bucket[key]
        return object()


class Lab(GitHubWorld):
    """alice and bob are ordinary developers; the administrator is one as well."""

    def __init__(self, tmp_path: Path, patch: pytest.MonkeyPatch, **changes: Any) -> None:
        super().__init__(
            tmp_path,
            patch,
            **{
                "pinecone_enabled": True,
                "PINECONE_API_KEY": "not-a-real-key",
                "FORG_CODING_ON_CONNECTED_REPOSITORIES": True,
                "agent_runtime": "backend",
                **changes,
            },
        )
        self.documents = Documents()
        self.pinecone = PineconeKnowledge(self.settings, FakePineconeClient(self.documents))
        patch.setattr(task_routes, "PineconeKnowledge", lambda _: self.pinecone)
        self.model = Model()
        self.model.answers = [EDIT] * 50
        self.folder = tmp_path
        self.provider = self.new_sandbox("first")
        self.repositories = RepositoryRepository(self.database)
        self.executions = ExecutionRepository(self.database)
        self.workspaces = TaskWorkspaceResolver(
            self.repositories, lambda: open_snapshot_storage(self.settings)
        )
        self.coding = self.new_service()
        self.deletion = RepositoryDeletionService(
            self.database, lambda: open_snapshot_storage(self.settings), self.pinecone
        )
        self.app.dependency_overrides |= {
            execution_routes.get_coding_service: lambda: self.coding,
            repository_routes.get_deletion_service: lambda: self.deletion,
        }
        del self.app.dependency_overrides[execution_routes.may_check]

    def new_sandbox(self, name: str) -> LocalSandbox:
        (self.folder / name / "var/lib").mkdir(parents=True)
        return LocalSandbox(self.folder / name)

    def new_service(self) -> CodingService:
        """As another API process would have."""
        return CodingService(
            self.settings,
            self.database,
            generator_factory=lambda _: self.model,
            snapshots=self.workspaces,
            provider_factory=lambda _: self.provider,
            access=self.service,
        )

    def hold(self) -> None:
        """Requested executions stay queued."""

        async def nothing() -> None: ...

        self.coding.run_requested = nothing  # type: ignore[method-assign]

    def planned(self, user: str, number: int = SHOP, installation: int = ACME) -> str:
        """A planned task of this developer with a repository from GitHub."""
        picked = self.pick(user, number, installation)
        assert picked.status_code == 200, picked.text
        task_id = self.submit(user, picked.json()["id"]).json()["id"]
        self.ok(user, "POST", f"/tasks/{task_id}/plan")
        return task_id

    def review(self, user: str, task_id: str) -> str:
        return self.ok(user, "POST", f"/tasks/{task_id}/coding/specification", json=BODY)["digest"]

    def start(self, user: str, task_id: str, digest: str, key: str = "key-00001") -> httpx.Response:
        return self.call(
            user, "POST", f"/tasks/{task_id}/executions",
            json={"kind": "coding", "approved_digest": digest},
            headers={"Idempotency-Key": key},
        )

    def request(self, user: str, task_id: str | None = None) -> str:
        """Queue one execution of a new task, and return its ID."""
        task_id = task_id or self.planned(user)
        answer = self.start(user, task_id, self.review(user, task_id))
        assert answer.status_code == 202, answer.text
        return answer.json()["id"]

    def index(self, user: str, task_id: str) -> dict[str, Any]:
        path = f"/tasks/{task_id}/repository"
        self.ok(user, "POST", f"{path}/inspect")
        self.ok(user, "POST", f"{path}/index")
        return self.ok(user, "GET", f"{path}/index")

    def repository_of(self, task_id: str) -> str:
        return self.sql("SELECT repository_id FROM tasks WHERE id = ?", task_id)[0][0]

    def identity(self, task_id: str) -> str:
        found = self.workspaces.attached_identity(task_id)
        assert found is not None
        return found

    def end(self, execution_id: str) -> None:
        """As after a stop that ended badly. FORG changes the execution and its task together."""
        self.sql(
            "UPDATE task_execution_runs SET state = 'failed', lease_token = NULL, "
            "lease_expires_at = NULL, cancellation_requested_at = updated_at WHERE id = ?",
            execution_id,
        )
        self.sql(
            "UPDATE tasks SET status = 'cancelled' WHERE id = "
            "(SELECT task_id FROM task_execution_runs WHERE id = ?)",
            execution_id,
        )

    def count(self, table: str) -> int:
        return self.sql(f"SELECT COUNT(*) FROM {table}")[0][0]


@pytest.fixture
def make(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Lab]:
    monkeypatch.setattr(service_module, "CLEANUP_POLL_SECONDS", 0.01)
    monkeypatch.setattr(service_module, "QUEUE_POLL_SECONDS", 0.01)

    def create(**changes: Any) -> Lab:
        lab = Lab(tmp_path, monkeypatch, **changes)
        lab.join("alice", "bob")
        lab.connect("alice")
        lab.connect("bob")
        return lab

    return create


@pytest.fixture
def lab(make: Callable[..., Lab]) -> Lab:
    return make()


# --- Developers and their own work ----------------------------------------------------


def test_two_developers_change_the_same_repository_independently(lab: Lab) -> None:
    tasks = {user: lab.planned(user) for user in ("alice", "bob")}
    assert lab.repository_of(tasks["alice"]) != lab.repository_of(tasks["bob"])
    for user, task_id in tasks.items():
        assert lab.ok(user, "GET", "/me")["is_admin"] is False
        lab.provider = lab.new_sandbox(user)
        execution_id = lab.request(user, task_id)
        detail = lab.ok(user, "GET", f"/tasks/{task_id}/executions/{execution_id}/coding")
        assert detail["execution"]["error_code"] is None
        assert detail["approval"]["approved_by_user_id"] == lab.id(user)
        assert "+TITLE = 'shop'" in detail["result"]["diff"]
    requested = lab.audit("coding.requested")
    assert {item["actor_user_id"] for item in requested} == {lab.id("alice"), lab.id("bob")}
    assert len(lab.audit("specification.approved")) == 2


@pytest.mark.parametrize("other", ["bob", "admin"])
def test_nobody_else_reaches_a_task_its_index_its_runs_or_results(lab: Lab, other: str) -> None:
    """Being an administrator changes nothing here."""
    task_id = lab.planned("alice")
    lab.index("alice", task_id)
    execution_id = lab.request("alice", task_id)
    repository_id = lab.repository_of(task_id)
    own = lab.planned("bob") if other == "bob" else lab.task("admin")
    before = [tuple(row) for row in lab.sql("SELECT * FROM tasks WHERE id = ?", task_id)]
    starting = {"kind": "coding", "approved_digest": NO_CODE}
    key = {"Idempotency-Key": "key-of-another"}
    for method, path, body in (
        ("GET", f"/tasks/{task_id}", None),
        ("DELETE", f"/tasks/{task_id}", None),
        ("POST", f"/tasks/{task_id}/cancel", None),
        ("GET", f"/tasks/{task_id}/plan", None),
        ("POST", f"/tasks/{task_id}/plan", None),
        ("GET", f"/tasks/{task_id}/repository", None),
        ("POST", f"/tasks/{task_id}/repository/inspect", None),
        ("GET", f"/tasks/{task_id}/repository/index", None),
        ("POST", f"/tasks/{task_id}/repository/index", None),
        ("GET", f"/tasks/{task_id}/coding", None),
        ("GET", f"/tasks/{task_id}/coding/proposal", None),
        ("POST", f"/tasks/{task_id}/coding/specification", BODY),
        ("POST", f"/tasks/{task_id}/executions", starting),
        ("GET", f"/tasks/{task_id}/executions/latest", None),
        ("GET", f"/tasks/{task_id}/executions/{execution_id}/coding", None),
        ("POST", f"/tasks/{task_id}/executions/{execution_id}/cancel", None),
        ("GET", f"/repositories/{repository_id}", None),
        ("DELETE", f"/repositories/{repository_id}?include_tasks=true", None),
        # With a task of one's own, but another's repository or execution.
        ("PUT", f"/tasks/{own}/repository", {"repository_id": repository_id}),
        ("GET", f"/tasks/{own}/executions/{execution_id}/coding", None),
        ("POST", f"/tasks/{own}/executions/{execution_id}/cancel", None),
        ("POST", "/tasks", {"description": "x", "repository_id": repository_id}),
    ):
        answer = lab.call(other, method, path, json=body, headers=key)
        assert answer.status_code == 404, (method, path, answer.text)
        assert "shop" not in answer.text
    assert [tuple(row) for row in lab.sql("SELECT * FROM tasks WHERE id = ?", task_id)] == before
    bulk = lab.ok(other, "POST", "/tasks/bulk-delete", json={"task_ids": [task_id]})
    assert task_id not in json.dumps(bulk.get("deleted", bulk.get("deleted_ids", [])))
    assert lab.ok("alice", "GET", f"/tasks/{task_id}")["id"] == task_id


# --- Around the API -------------------------------------------------------------------


@pytest.mark.parametrize("other", ["bob", "admin"])
def test_the_service_and_the_storage_refuse_other_people_themselves(lab: Lab, other: str) -> None:
    """As if a route had forgotten to check."""
    task_id, stranger = lab.planned("alice"), lab.id(other)
    digest = lab.review("alice", task_id)
    for attempt in (
        lambda: lab.coding.start(task_id, stranger, digest, "key-00001"),
        lambda: lab.coding.suggest(task_id, stranger),
        lambda: lab.coding.submit(task_id, stranger, CodingRequest(**BODY, allow_deletion=False)),
    ):
        with pytest.raises(NotAuthorizedError) as refused:
            attempt()
        assert refused.value.code == "not_permitted"
    for user_id in (stranger, None):
        with pytest.raises(NotTaskOwnerError):
            lab.executions.create(
                ExecutionCreate(
                    task_id=task_id, kind=ExecutionKind.CODING, plan_digest=digest,
                    requested_by_user_id=user_id,
                )
            )
        with pytest.raises(sqlite3.IntegrityError, match="only the owner"):
            lab.sql(
                "INSERT INTO task_execution_runs (id, task_id, state, plan_digest, updated_at, "
                "kind, requested_by_user_id) VALUES ('x', ?, 'accepted', ?, 'now', 'coding', ?)",
                task_id, digest, user_id,
            )
    assert lab.count("task_execution_runs") == 0
    assert lab.count("execution_specification_approvals") == 0


@pytest.mark.parametrize(
    ("tamper", "code"),
    [
        ("UPDATE task_execution_runs SET requested_by_user_id = :other", "not_permitted"),
        ("UPDATE tasks SET owner_user_id = :other", "specification_invalid"),
        ("UPDATE repositories SET owner_user_id = :other", "not_permitted"),
        (
            "UPDATE execution_specification_approvals SET approved_by_user_id = :other",
            "approval_mismatch",
        ),
    ],
)
@pytest.mark.parametrize("other", ["bob", "admin"])
def test_the_worker_refuses_what_somebody_else_put_into_the_database(
    lab: Lab, tamper: str, code: str, other: str
) -> None:
    lab.hold()
    execution_id = lab.request("alice")
    for name in (
        "trg_execution_requester_fixed", "trg_tasks_owner_fixed", "trg_repositories_owner_fixed",
        "trg_task_repository_same_owner", "trg_execution_specification_approvals_immutable",
    ):
        lab.sql(f"DROP TRIGGER IF EXISTS {name}")
    with connection_scope(lab.database) as connection:
        connection.execute(tamper, {"other": lab.id(other)})
    asyncio.run(lab.coding._worker().run_once())
    run = lab.executions.get(execution_id)
    assert (run.state, run.safe_error_code) == (ExecutionState.FAILED, code)
    assert lab.model.requests == [] and lab.provider.operations == ()


@pytest.mark.parametrize("change", ["approval", "requester"])
def test_an_accepted_execution_keeps_who_asked_and_approved(lab: Lab, change: str) -> None:
    lab.hold()
    lab.request("alice")
    table, column = {
        "approval": ("execution_specification_approvals", "approved_by_user_id"),
        "requester": ("task_execution_runs", "requested_by_user_id"),
    }[change]
    with pytest.raises(sqlite3.IntegrityError):
        lab.sql(f"UPDATE {table} SET {column} = ?", lab.id("bob"))


def test_an_approval_does_not_carry_over_to_another_developer(lab: Lab) -> None:
    lab.hold()
    first, second = lab.planned("alice"), lab.planned("bob")
    digest = lab.review("alice", first)
    lab.review("bob", second)
    assert lab.start("bob", second, digest).status_code == 409
    assert lab.start("bob", second, NO_CODE).status_code == 409
    assert lab.count("task_execution_runs") == 0


# --- GitHub ---------------------------------------------------------------------------


def test_a_connection_must_be_the_account_that_signs_in(lab: Lab) -> None:
    lab.ok("bob", "DELETE", "/github/connection")
    url = lab.ok("bob", "POST", "/github/connect")["authorize_url"]
    revoked = len(lab.github.revoked_grants)
    body = lab.github.approve("alice", url)
    answer = lab.call("bob", "POST", "/github/callback", json=body)
    assert reason(answer) == (409, "github_account_mismatch")
    assert len(lab.github.revoked_grants) == revoked + 1
    assert lab.ok("bob", "GET", "/github/status")["state"] == "disconnected"
    assert lab.pick("bob", 102).status_code == 409


def test_a_stored_connection_of_another_account_is_not_used(lab: Lab) -> None:
    lab.sql("UPDATE github_connections SET github_user_id = '2002' WHERE user_id = ?", lab.id("bob"))
    assert reason(lab.pick("bob")) == (409, "github_account_mismatch")
    assert reason(lab.call("bob", "GET", "/github/repositories")) == (409, "github_account_mismatch")


@pytest.mark.parametrize("how", ["membership", "disconnected", "token", "down"])
def test_revoked_github_access_stops_every_step(lab: Lab, how: str) -> None:
    lab.hold()
    task_id = lab.planned("alice")
    queued = lab.request("alice")
    digest = lab.review("alice", task_id)
    if how == "membership":
        lose_membership(lab.github)
    elif how == "disconnected":
        lab.ok("alice", "DELETE", "/github/connection")
    elif how == "token":
        for tokens in (lab.github.access, lab.github.refreshes):
            for token in [item for item, person in tokens.items() if person == "alice"]:
                del tokens[token]
    else:
        lab.github.down = True
    plans, uploads = len(lab.plans), len(lab.documents.upsert_calls)
    for method, path in (
        ("POST", "plan"), ("POST", "repository/inspect"), ("POST", "repository/index"),
        ("GET", "coding/proposal"),
    ):
        assert lab.call("alice", method, f"/tasks/{task_id}/{path}").status_code >= 400, path
    refused = lab.start("alice", task_id, digest)
    expected = "repository_access_unverified" if how == "down" else "repository_access_lost"
    assert refused.headers["X-FORG-Reason"] == expected
    asyncio.run(lab.coding._worker().run_once())
    assert lab.executions.get(queued).safe_error_code == expected
    assert (len(lab.plans), len(lab.documents.upsert_calls)) == (plans, uploads)
    assert lab.model.requests == [] and lab.provider.operations == ()
    # bob, who still has access, is not affected.
    if how != "down":
        lab.planned("bob")


def test_only_repositories_from_the_github_app_can_be_changed(lab: Lab) -> None:
    uploaded = lab.repository("alice").json()["id"]
    task_id = lab.submit("alice", uploaded).json()["id"]
    lab.ok("alice", "POST", f"/tasks/{task_id}/plan")  # Planning it is fine.
    answer = lab.call("alice", "POST", f"/tasks/{task_id}/coding/specification", json=BODY)
    assert reason(answer) == (403, "repository_not_connected")


# --- Suspension -----------------------------------------------------------------------


def test_a_suspension_stops_queued_and_new_work(lab: Lab) -> None:
    lab.hold()
    task_id = lab.planned("alice")
    queued = lab.request("alice")
    digest = lab.review("alice", task_id)
    assert lab.suspend("alice")["executions_cancelled"] == 1
    assert reason(lab.start("alice", task_id, digest)) == (403, "suspended")
    with pytest.raises(NotAuthorizedError):
        lab.coding.start(task_id, lab.id("alice"), digest, "key-00002")
    asyncio.run(lab.coding._worker().run_once())
    assert lab.executions.get(queued).state is ExecutionState.CANCELLED
    assert lab.model.requests == [] and lab.provider.operations == ()


def test_a_suspension_stops_an_indexing_batch(lab: Lab) -> None:
    task_id = lab.planned("alice")
    lab.ok("alice", "POST", f"/tasks/{task_id}/repository/inspect")
    indexer = task_routes.get_repository_indexing_service(
        task_id, lab.workspaces.resolve(task_id), lab.workspaces
    )
    assert indexer is not None and indexer.start(task_id)
    lab.suspend("alice")
    inspection = SimpleNamespace(
        repository_id=lab.identity(task_id),
        workspace_name=lab.workspaces.resolve(task_id).workspace_name,
    )
    indexer.run(task_id, inspection)
    assert lab.documents.upsert_calls == []


# --- Consent --------------------------------------------------------------------------


def test_repository_content_is_not_processed_without_consent(lab: Lab) -> None:
    lab.hold()
    task_id = lab.planned("alice")
    chosen = lab.repository_of(task_id)
    queued = lab.request("alice")
    shown = lab.ok("alice", "GET", "/me/consent")
    assert shown["accepted_at"] and shown["version"] == CONSENT_VERSION
    for provider in ("Gemini", "Pinecone", "Fly.io Sprites"):
        assert provider in shown["text"]
    lab.ok("alice", "DELETE", "/me/consent")
    assert lab.ok("alice", "GET", "/me/consent")["accepted_at"] is None
    plans, calls = len(lab.plans), len(lab.github.calls)
    for answer in (
        lab.pick("alice"),
        lab.repository("alice"),
        lab.call("alice", "POST", "/repositories/github", json={"repository": "octo/site"}),
        lab.submit("alice", chosen),
        lab.call("alice", "PUT", f"/tasks/{task_id}/repository", json={"repository_id": chosen}),
        lab.call("alice", "POST", f"/tasks/{task_id}/plan"),
        lab.call("alice", "POST", f"/tasks/{task_id}/repository/index"),
        lab.call("alice", "GET", f"/tasks/{task_id}/coding/proposal"),
        lab.call("alice", "POST", f"/tasks/{task_id}/coding/specification", json=BODY),
        lab.start("alice", task_id, NO_CODE),
    ):
        assert reason(answer) == (403, "consent_required"), answer.request.url
    assert (len(lab.plans), len(lab.github.calls)) == (plans, calls)
    asyncio.run(lab.coding._worker().run_once())
    assert lab.executions.get(queued).safe_error_code == "consent_required"
    assert lab.model.requests == []
    # What exists stays, and bob's answer is his own.
    lab.ok("alice", "GET", f"/repositories/{chosen}")
    assert lab.pick("bob").status_code == 200
    stale = lab.call("alice", "PUT", "/me/consent", json={"version": CONSENT_VERSION - 1})
    assert reason(stale) == (409, "consent_changed")
    lab.ok("alice", "PUT", "/me/consent", json={"version": CONSENT_VERSION})
    assert lab.pick("alice").status_code == 200
    assert [len(lab.audit(f"consent.{name}")) for name in ("accepted", "withdrawn")] == [4, 1]


# --- The search index -----------------------------------------------------------------


def test_each_developer_has_an_index_of_their_own(lab: Lab) -> None:
    tasks = {user: lab.planned(user) for user in ("alice", "bob")}
    for user, task_id in tasks.items():
        assert lab.index(user, task_id)["status"] == "complete"
    assert set(lab.documents.data) == {f"project-code--{lab.id(user)}" for user in tasks}
    for user, task_id in tasks.items():
        [document] = lab.documents.data[f"project-code--{lab.id(user)}"].values()
        assert document["owner_id"] == lab.id(user)
        assert document["repository_id"] == lab.identity(task_id)
        assert document["project_id"] == project_identity(lab.id(user), lab.identity(task_id))
    # Planning searches only what belongs to the task's owner.
    lab.documents.searches.clear()
    again = lab.submit("alice", lab.repository_of(tasks["alice"])).json()["id"]
    plan = lab.ok("alice", "POST", f"/tasks/{again}/plan")
    assert plan["retrieval_status"] == "successful"
    assert all({"owner_id": {"$eq": lab.id("alice")}} in s["$and"] for s in lab.documents.searches)


def test_manipulated_identities_find_nothing_of_another_developer(lab: Lab) -> None:
    task_id = lab.planned("alice")
    lab.index("alice", task_id)
    workspace, alice, bob = lab.workspaces.resolve(task_id), lab.id("alice"), lab.id("bob")
    assert RepositoryRetrievalService(workspace, lab.pinecone, alice).retrieve("NAME").evidence
    # Even with alice's own files at hand, bob's namespaces are searched.
    stolen = RepositoryRetrievalService(workspace, lab.pinecone, bob).retrieve("NAME")
    assert stolen.status == "no_results" and stolen.context is None
    assert RepositoryRetrievalService(workspace, lab.pinecone).retrieve("NAME").status == "unavailable"
    identity = lab.identity(task_id)
    for project in (project_identity(alice, identity), f"project-{identity}"):
        found = lab.pinecone.search_project_documents(
            "project-code", query="NAME", owner_id=bob, project_id=project,
            repository_id=identity, top_k=5, timeout=1,
        )
        assert list(found.matches) == []
    # A document that somehow names another owner is not used.
    [document] = lab.documents.data[f"project-code--{alice}"].values()
    document["owner_id"] = bob
    assert not RepositoryRetrievalService(workspace, lab.pinecone, alice).retrieve("NAME").evidence


@pytest.mark.parametrize("owner", [None, "", "a--b/..", "a b", "*", "a\nb", "x" * 65])
def test_a_namespace_needs_a_real_owner(lab: Lab, owner: str | None) -> None:
    for category in ("project-code", "project-docs", "project-memory"):
        with pytest.raises(ValueError):
            lab.pinecone.namespace_for(category, owner)
    with pytest.raises(ValueError):
        lab.pinecone.namespace_for("global-memory", "ada")
    with pytest.raises(ValueError):
        lab.pinecone.upsert_project_documents(
            "project-code", [{"_id": "1", "owner_id": "bob"}], owner_id="alice"
        )


def test_a_request_cannot_choose_whose_index_is_used(lab: Lab) -> None:
    task_id = lab.planned("bob")
    lab.ok("bob", "POST", f"/tasks/{task_id}/repository/inspect")
    more = f"?owner_id={lab.id('alice')}&project_id=x&repository_id=y"
    lab.call("bob", "POST", f"/tasks/{task_id}/repository/index{more}", json={"owner_id": lab.id("alice")})
    assert set(lab.documents.data) == {f"project-code--{lab.id('bob')}"}


# --- Deleting a repository ------------------------------------------------------------


def legacy(lab: Lab, task_id: str) -> tuple[str, str]:
    """Content from when everybody shared one namespace, with its manifest."""
    identity = lab.identity(task_id)
    project = f"project-{identity}"
    lab.documents.data.setdefault("project-code", {})[f"old-{identity}"] = {
        "_id": f"old-{identity}", "project_id": project, "repository_id": identity,
    }
    RepositoryIndexRepository(lab.database).save_file(
        IndexedFileState(
            project_id=project, repository_id=identity, category="project-code",
            source_path="main.py", content_hash="0" * 64, language="Python",
            chunk_ids=[f"old-{identity}"], indexed_at="2026-01-01T00:00:00+00:00",
        )
    )
    return identity, project


def test_deleting_a_repository_removes_everything_of_it_and_nothing_else(lab: Lab) -> None:
    mine, other, theirs = lab.planned("alice"), lab.planned("alice", SITE, OCTO), lab.planned("bob")
    for user, task_id in (("alice", mine), ("alice", other), ("bob", theirs)):
        legacy(lab, task_id)
        lab.index(user, task_id)
    lab.request("alice", mine)
    repository_id, identity = lab.repository_of(mine), lab.identity(mine)
    record = lab.repositories.get(repository_id)
    folder = Path(open_snapshot_storage(lab.settings).root) / record.storage_ref
    assert folder.is_dir()

    path = f"/repositories/{repository_id}"
    unconfirmed = lab.call("alice", "DELETE", path)
    assert reason(unconfirmed) == (409, "repository_in_use") and "1 of your tasks" in unconfirmed.text
    assert folder.is_dir() and lab.repositories.get(repository_id).deletion_requested_at is None

    assert lab.ok("alice", "DELETE", f"{path}?include_tasks=true") == {"deleted_tasks": 1}
    assert not folder.exists()
    assert lab.call("alice", "GET", path).status_code == 404
    assert lab.call("alice", "GET", f"/tasks/{mine}").status_code == 404
    left = [d for bucket in lab.documents.data.values() for d in bucket.values()]
    assert identity not in {d["repository_id"] for d in left}
    kept = {lab.identity(other), lab.identity(theirs)}
    assert {d["repository_id"] for d in left} == kept and len(left) == 4  # Old and new.
    files = {row[0] for row in lab.sql("SELECT repository_id FROM repository_index_files")}
    assert files == kept
    assert lab.count("execution_results") == 0
    lab.ok("alice", "GET", f"/tasks/{other}")
    lab.ok("bob", "GET", f"/tasks/{theirs}")
    assert len(lab.audit("repository.deleted")) == 1
    # It can be added again, as a new repository.
    assert lab.pick("alice").json()["id"] != repository_id


def test_a_failed_deletion_blocks_the_repository_and_can_be_repeated(lab: Lab) -> None:
    task_id = lab.planned("alice")
    lab.index("alice", task_id)
    repository_id = lab.repository_of(task_id)
    path = f"/repositories/{repository_id}?include_tasks=true"
    lab.documents.broken = True
    failed = lab.call("alice", "DELETE", path)
    assert reason(failed) == (503, "repository_deletion_incomplete")
    assert "detail from Pinecone" not in failed.text
    [shown] = lab.ok("alice", "GET", "/repositories")["items"]
    assert shown["deletion_requested_at"]
    for method, route, body in (
        ("POST", "/tasks", {"description": "x", "repository_id": repository_id}),
        ("POST", f"/tasks/{task_id}/repository/index", None),
        ("GET", f"/tasks/{task_id}/coding/proposal", None),
        ("PUT", f"/tasks/{lab.task('alice')}/repository", {"repository_id": repository_id}),
    ):
        assert lab.call("alice", method, route, json=body).status_code in {403, 404, 409}, route
    with pytest.raises(sqlite3.IntegrityError, match="cannot be undone"):
        lab.sql("UPDATE repositories SET deletion_requested_at = NULL")
    assert lab.pick("alice").json()["id"] != repository_id
    lab.documents.broken = False
    lab.ok("alice", "DELETE", path)
    assert lab.repositories.get(repository_id) is None
    assert not any(lab.documents.data.values())


def test_a_deletion_without_pinecone_does_not_claim_success(lab: Lab) -> None:
    task_id = lab.planned("alice")
    lab.index("alice", task_id)
    lab.pinecone.settings = lab.settings.model_copy(update={"pinecone_enabled": False})
    path = f"/repositories/{lab.repository_of(task_id)}?include_tasks=true"
    assert reason(lab.call("alice", "DELETE", path)) == (503, "repository_deletion_incomplete")
    never_indexed = lab.repository_of(lab.planned("bob"))
    lab.ok("bob", "DELETE", f"/repositories/{never_indexed}?include_tasks=true")


def test_a_repository_in_use_is_not_deleted(lab: Lab) -> None:
    lab.hold()
    task_id = lab.planned("alice")
    execution_id = lab.request("alice", task_id)
    path = f"/repositories/{lab.repository_of(task_id)}?include_tasks=true"
    answer = lab.call("alice", "DELETE", path)
    assert reason(answer) == (409, "repository_in_use") and "still" in answer.json()["detail"]
    lab.end(execution_id)
    lab.ok("alice", "DELETE", path)


def test_validated_repositories_stay_protected_until_their_owner_asks(lab: Lab) -> None:
    lab.pick("alice")
    with pytest.raises(sqlite3.IntegrityError, match="cannot be deleted"):
        lab.sql("DELETE FROM repositories")


# --- Quotas ---------------------------------------------------------------------------


def test_the_daily_limits_have_the_agreed_defaults(lab: Lab) -> None:
    assert lab.settings.limit_coding_executions_per_user_per_day == 3
    assert lab.settings.limit_coding_executions_per_day == 20


def test_each_developer_has_three_executions_a_day(lab: Lab) -> None:
    lab.hold()
    for _ in range(3):
        task_id = lab.planned("alice")
        digest = lab.review("alice", task_id)
        first = lab.start("alice", task_id, digest)
        # A repeated request is the same execution, and costs nothing more.
        assert lab.start("alice", task_id, digest).json()["id"] == first.json()["id"]
        lab.end(first.json()["id"])
        # Deleting the task does not give it back.
        lab.ok("alice", "POST", f"/tasks/{task_id}/cancel")
        lab.ok("alice", "DELETE", f"/tasks/{task_id}")
    task_id = lab.planned("alice")
    refused = lab.start("alice", task_id, lab.review("alice", task_id))
    assert refused.status_code == 429 and 1 <= int(refused.headers["retry-after"]) <= 86_400
    assert "for today" in refused.json()["detail"]
    assert lab.count("task_execution_runs") == 0
    lab.request("bob")


def test_the_platform_has_a_daily_total(make) -> None:
    lab = make(limit_coding_executions_per_day=3)
    lab.hold()
    for user in ("alice", "bob", "alice"):
        lab.end(lab.request(user))
    task_id = lab.planned("bob")
    refused = lab.start("bob", task_id, lab.review("bob", task_id))
    assert refused.status_code == 429 and "FORG has reached" in refused.json()["detail"]
    # The refusal did not cost bob one of his own.
    used = lab.sql(
        "SELECT COUNT(*) FROM rate_limit_hits WHERE bucket = 'coding_execution' AND subject = ?",
        f"user:{lab.id('bob')}",
    )
    assert used[0][0] == 1


def simultaneously(*actions: Callable[[], Any]) -> list[Any]:
    barrier = Barrier(len(actions))

    def run(action: Callable[[], Any]) -> Any:
        barrier.wait()
        try:
            return action()
        except Exception as error:
            return error

    with ThreadPoolExecutor(len(actions)) as pool:
        return list(pool.map(run, actions))


@pytest.mark.parametrize(
    ("changes", "accepted"),
    [
        ({"max_active_executions_per_user": 99}, 3),
        ({}, 1),
        ({"max_active_executions_per_user": 99, "limit_coding_executions_per_day": 2}, 2),
    ],
)
def test_simultaneous_requests_cannot_pass_a_limit(make, changes, accepted: int) -> None:
    lab = make(**changes)
    alice = lab.id("alice")
    tasks = [lab.planned("alice") for _ in range(6)]
    digests = [lab.review("alice", task_id) for task_id in tasks]
    # Every request has its own service, like requests to different processes.
    results = simultaneously(
        *(
            lambda t=task_id, d=digest: lab.new_service().start(t, alice, d, "key-00001")
            for task_id, digest in zip(tasks, digests, strict=True)
        )
    )
    started = [item for item in results if not isinstance(item, Exception)]
    assert len(started) == accepted, results
    assert lab.count("task_execution_runs") == accepted
    assert lab.count("rate_limit_hits WHERE bucket = 'coding_execution'") == accepted


def test_simultaneous_repeats_of_one_request_start_one_execution(lab: Lab) -> None:
    task_id, alice = lab.planned("alice"), lab.id("alice")
    digest = lab.review("alice", task_id)
    results = simultaneously(
        *[lambda: lab.new_service().start(task_id, alice, digest, "key-00001")] * 6
    )
    assert len({item.id for item in results if not isinstance(item, Exception)}) == 1
    assert lab.count("task_execution_runs") == 1
    assert lab.count("rate_limit_hits WHERE bucket = 'coding_execution'") == 1


# --- Taking turns ---------------------------------------------------------------------


def claimed_by(lab: Lab, **options: Any) -> str | None:
    run = lab.executions.claim(kind=ExecutionKind.CODING, **options)
    if run is None:
        return None
    names = {lab.id(user): user for user in ("alice", "bob")}
    return names[run.requested_by_user_id]


def test_developers_take_turns(make) -> None:
    lab = make(max_active_executions_per_user=9)
    lab.hold()
    for user in ("alice", "alice", "alice", "bob"):
        lab.request(user)
    # alice asked first and more often, but bob does not wait for all of hers.
    assert claimed_by(lab) == "bob"
    assert [claimed_by(lab) for _ in range(4)] == ["alice"] * 3 + [None]


def test_who_used_less_today_goes_first_even_if_tasks_were_deleted(make) -> None:
    lab = make(max_active_executions_per_user=9)
    lab.hold()
    task_id = lab.planned("alice")
    lab.end(lab.request("alice", task_id))
    lab.ok("alice", "POST", f"/tasks/{task_id}/cancel")
    lab.ok("alice", "DELETE", f"/tasks/{task_id}")
    for user in ("alice", "bob"):
        lab.request(user)
    assert [claimed_by(lab) for _ in range(2)] == ["bob", "alice"]


def test_no_more_run_than_allowed_in_all_processes_together(make) -> None:
    lab = make(max_active_executions_per_user=9, max_active_executions=2)
    lab.hold()
    for user in ("alice", "bob", "alice", "bob"):
        lab.request(user)
    claims = simultaneously(*[lambda: claimed_by(lab, max_running=2)] * 4)
    assert sorted(item or "" for item in claims) == ["", "", "alice", "bob"]
    # A cancelled one needs no free place to end.
    waiting = lab.sql("SELECT id FROM task_execution_runs WHERE lease_token IS NULL")[0][0]
    lab.executions.request_cancellation(waiting)
    assert lab.executions.claim(kind=ExecutionKind.CODING, max_running=2).id == waiting


def test_waiting_executions_all_run_and_never_too_many_at_once(make) -> None:
    lab = make(max_active_executions_per_user=9, max_active_executions=2)
    hold = lab.coding.run_requested
    lab.hold()
    for user in ("alice", "bob", "alice", "bob"):
        lab.request(user)
    service, running, most = lab.new_service(), 0, 0

    async def scenario() -> None:
        async def carry_out(worker: Any, run: Any) -> None:
            nonlocal running, most
            running += 1
            most = max(most, running)
            await asyncio.sleep(0.03)
            running -= 1
            lab.end(run.id)

        service._carry_out = carry_out  # type: ignore[method-assign]
        # Three requests, one dispatcher.
        await asyncio.wait_for(asyncio.gather(*[service.run_requested() for _ in range(3)]), 20)

    asyncio.run(scenario())
    assert hold is not None and most == 2
    assert lab.count("task_execution_runs WHERE state = 'failed'") == 4


def test_a_waiting_execution_is_kept_only_while_a_process_waits_with_it(lab: Lab) -> None:
    lab.hold()
    execution_id = lab.request("alice")
    old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    recovery = ExecutionRecovery(
        lab.settings, lab.database, provider_factory=lambda _: FakeSandboxProvider()
    )
    lab.sql("UPDATE task_execution_runs SET updated_at = ?", old)
    assert lab.executions.keep_waiting(ExecutionKind.CODING, timedelta(seconds=15)) == 1
    assert asyncio.run(recovery.run_once()) == 0
    lab.sql("UPDATE task_execution_runs SET updated_at = ?", old)
    assert asyncio.run(recovery.run_once()) == 1
    assert lab.executions.get(execution_id).safe_error_code == "worker_interrupted"


def test_stopping_the_process_abandons_its_work(lab: Lab) -> None:
    lab.hold()
    lab.request("alice")
    service = lab.new_service()

    async def scenario() -> None:
        reached = lab.provider.hold_next("write_file").reached
        running = asyncio.create_task(service.run_requested())
        await asyncio.wait_for(reached.wait(), 20)
        running.cancel()
        await asyncio.wait_for(asyncio.gather(running, return_exceptions=True), 5)

    asyncio.run(scenario())
    assert service._dispatching is False


# --- The database ---------------------------------------------------------------------


def test_preparing_the_database_again_changes_no_record(lab: Lab) -> None:
    lab.planned("alice")
    legacy(lab, lab.planned("bob"))
    tables = ("tasks", "repositories", "repository_index_files", "users", "processing_consents")
    before = {t: [tuple(row) for row in lab.sql(f"SELECT * FROM {t}")] for t in tables}
    lab.database.initialize()
    assert {t: [tuple(row) for row in lab.sql(f"SELECT * FROM {t}")] for t in tables} == before
    assert CURRENT_SCHEMA_VERSION == 16


def test_an_index_from_the_shared_namespaces_does_not_count_as_the_developers(lab: Lab) -> None:
    task_id = lab.planned("alice")
    identity, project = legacy(lab, task_id)
    index = RepositoryIndexRepository(lab.database)
    assert index.start_run(task_id, project, identity, [])
    assert lab.call("alice", "GET", f"/tasks/{task_id}/repository/index").status_code == 404
    lab.sql("UPDATE repository_index_runs SET status = 'succeeded', completion_state = 'complete'")
    # Indexing again writes everything to the developer's own namespace.
    assert lab.index("alice", task_id)["indexed_files"] == 1
    assert len(lab.documents.data[f"project-code--{lab.id('alice')}"]) == 1
    assert len(lab.documents.data["project-code"]) == 1  # Untouched.
    assert identity == snapshot_identity(
        lab.repository_of(task_id), lab.repositories.get(lab.repository_of(task_id)).snapshot_digest
    )
