"""Access, ownership, limits, suspension, and administration, through the real checks."""

import json
import logging
import sqlite3
import subprocess
import sys
import textwrap
import zipfile
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from forg_api.agent.models import TaskCreate, TaskPlan
from forg_api.agent.task_manager import TaskManager
from forg_api.api.v1.router import api_router
from forg_api.api.v1.routes import admin as admin_routes
from forg_api.api.v1.routes import executions as execution_routes
from forg_api.api.v1.routes import repositories as repository_routes
from forg_api.api.v1.routes import tasks as task_routes
from forg_api.auth import claim, dependencies
from forg_api.auth.accounts import AccountService
from forg_api.auth.workos_api import WorkOSManagement
from forg_api.core.config import Settings
from forg_api.execution.admission import AccountInactiveError
from forg_api.execution.connectivity import ConnectivityCheckService
from forg_api.execution.models import ExecutionState
from forg_api.repositories.github import GitHubIntakeError, GitHubPublicClient
from forg_api.storage import limit_repository
from forg_api.storage.consent_repository import CONSENT_VERSION
from forg_api.storage.database import CURRENT_SCHEMA_VERSION, Database, connection_scope
from forg_api.storage.execution_repository import ExecutionRepository
from forg_api.storage.limit_repository import Limit, LimitExceededError, LimitRepository
from forg_api.storage.task_repository import TaskRepository

API_KEY = "sk_test_never_shown"
ADMIN, ALICE, BOB = "1001", "2002", "3003"
CHECK = {"kind": "connectivity_check"}


class FakeWorkOS:
    """Answers like the documented management API."""

    def __init__(self) -> None:
        self.identities: dict[str, list[dict[str, Any]]] = {}
        self.sessions: dict[str, list[str]] = {}
        self.revoked: list[str] = []
        self.requests = 0
        self.down = False

    def add(self, user: str, github_id: str, provider: str = "GithubOAuth") -> None:
        self.identities.setdefault(user, []).append(
            {"idp_id": github_id, "type": "OAuth", "provider": provider}
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {API_KEY}"
        self.requests += 1
        if self.down:
            raise httpx.ConnectError("down")
        path = request.url.path.removeprefix("/user_management")
        if path == "/sessions/revoke":
            self.revoked.append(json.loads(request.content)["session_id"])
            return httpx.Response(200, json={})
        user, _, rest = path.removeprefix("/users/").partition("/")
        if user not in self.identities:
            return httpx.Response(404, json={"message": "private detail"})
        if rest == "identities":
            return httpx.Response(200, json=self.identities[user])
        if rest == "sessions":
            data = [
                {"id": item, "status": "revoked" if item in self.revoked else "active"}
                for item in self.sessions.get(user, [])
            ]
            # One session on each page.
            position = int(request.url.params.get("after", 0))
            after = str(position + 1) if position + 1 < len(data) else None
            return httpx.Response(
                200,
                json={
                    "data": data[position : position + 1],
                    "list_metadata": {"before": None, "after": after},
                },
            )
        return httpx.Response(200, json={"email": f"{user}@example.com"})


class World:
    def __init__(self, tmp_path: Path, patch: pytest.MonkeyPatch, **changes: Any) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "host.py").write_text("HOST_ONLY = 1\n")
        self.settings = Settings(
            _env_file=None,
            **{
                "database_path": str(tmp_path / "forg.db"),
                "FORG_REPOSITORY_STORAGE_ROOT": str(tmp_path / "snapshots"),
                "FORG_WORKSPACE_ROOT": str(workspace),
                "admin_github_ids": f" {ADMIN}, 9009",
                **changes,
            },
        )
        self.database = Database(self.settings.database_path)
        self.database.initialize()
        self.workos = FakeWorkOS()
        self.accounts = AccountService(
            self.settings,
            self.database,
            WorkOSManagement(SecretStr(API_KEY), httpx.MockTransport(self.workos)),
        )
        for user, github_id in (("admin", ADMIN), ("alice", ALICE), ("bob", BOB)):
            self.workos.add(user, github_id)
            self.workos.sessions[user] = [f"session_{user}_1", f"session_{user}_2"]

        for module in (task_routes, repository_routes):
            patch.setattr(module, "get_settings", lambda: self.settings)
        for cached in (
            task_routes.get_workspace_resolver,
            task_routes.get_orchestrator,
            task_routes.get_task_workspace,
            repository_routes.get_repository_intake_service,
            repository_routes.get_repository_repository,
            repository_routes.get_github_service,
        ):
            getattr(cached, "cache_clear", lambda: None)()

        self.plans: list[str] = []
        self.during_plan: Callable[[], None] = lambda: None
        world = self

        class Planner:
            def __init__(self, provider: object) -> None: ...

            async def plan(self, description: str, context: str | None) -> TaskPlan:
                world.plans.append(description)
                world.during_plan()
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

        patch.setattr(task_routes, "create_planning_provider", lambda _: None)
        patch.setattr(task_routes, "GroundedPlanner", Planner)

        # Runs are recorded and stay active: no sandbox provider exists here at all.
        self.checks = ConnectivityCheckService(
            self.settings, self.database, provider_factory=lambda _: None  # type: ignore
        )

        async def never_run() -> None: ...

        self.checks.run_requested = never_run  # type: ignore[method-assign]
        self.app = FastAPI()
        self.app.include_router(api_router, prefix="/api/v1")
        self.app.dependency_overrides |= {
            # test_authentication.py covers tokens; here the token names the person.
            dependencies.get_token_verifier: lambda: SimpleNamespace(verify=lambda t: t),
            dependencies.get_account_service: lambda: self.accounts,
            execution_routes.get_connectivity_service: lambda: self.checks,
            # Ownership, limits, and suspension are tested for ordinary members too.
            execution_routes.may_check: lambda: True,
            admin_routes.get_github_client: lambda: SimpleNamespace(find_user=self.find),
        }
        self.http = TestClient(self.app)

    @staticmethod
    def find(login: str) -> tuple[str, str]:
        try:
            return {"alice-gh": ALICE, "bob-gh": BOB}[login], login
        except KeyError:
            raise GitHubIntakeError("github_not_found", "Not found.", 404) from None

    def call(self, user: str, method: str, path: str, **options: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {user}"} | options.pop("headers", {})
        return self.http.request(method, f"/api/v1{path}", headers=headers, **options)

    def ok(self, user: str, method: str, path: str, **options: Any) -> Any:
        response = self.call(user, method, path, **options)
        assert response.status_code < 300, response.text
        return response.json() if response.content else None

    def invite(self, login: str) -> str:
        body = {"github_username": login}
        return self.ok("admin", "POST", "/admin/invitations", json=body)["code"]

    def join(self, *users: str) -> None:
        for user in ("admin", *users):
            assert self.ok(user, "GET", "/me")["has_access"] is True
            self.ok(user, "PUT", "/me/consent", json={"version": CONSENT_VERSION})

    def id(self, user: str) -> str:
        found = self.accounts.users.by_workos_id(user)
        assert found is not None
        return found.id

    def task(self, user: str) -> str:
        return self.ok(user, "POST", "/tasks", json={"description": f"By {user}"})["id"]

    def repository(self, user: str) -> httpx.Response:
        archive = BytesIO()
        with zipfile.ZipFile(archive, "w") as target:
            target.writestr("main.py", "print(1)\n")
        return self.call(
            user,
            "POST",
            "/repositories/zip?filename=code.zip",
            content=archive.getvalue(),
            headers={"Content-Type": "application/zip"},
        )

    def check(self, user: str, task_id: str, key: str = "key-00000001") -> httpx.Response:
        return self.call(
            user,
            "POST",
            f"/tasks/{task_id}/executions",
            json=CHECK,
            headers={"Idempotency-Key": key},
        )

    def suspend(self, user: str, reason: str = "Abuse") -> Any:
        path = f"/admin/accounts/{self.id(user)}/suspend"
        return self.ok("admin", "POST", path, json={"reason": reason})

    def reinstate(self, user: str) -> None:
        path = f"/admin/accounts/{self.id(user)}/reinstate"
        self.ok("admin", "POST", path, json={"reason": "Resolved"})

    def audit(self, action: str) -> list[dict[str, Any]]:
        items = self.ok("admin", "GET", "/admin/audit?limit=100")["items"]
        return [item for item in items if item["action"] == action]

    def sql(self, statement: str, *values: Any) -> list[sqlite3.Row]:
        with connection_scope(self.database) as connection:
            return connection.execute(statement, values).fetchall()

    def member_routes(self) -> list[tuple[str, str]]:
        """Every route except the few that work before someone has access."""
        return [
            (method.upper(), path.removeprefix("/api/v1"))
            for path, operations in self.app.openapi()["paths"].items()
            for method in operations
            if path not in ("/api/v1/me", "/api/v1/invitations/redeem")
        ]


@pytest.fixture
def make(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., World]:
    return lambda **changes: World(tmp_path, monkeypatch, **changes)


@pytest.fixture
def world(make: Callable[..., World]) -> World:
    return make()


@pytest.fixture
def closed(make: Callable[..., World]) -> World:
    return make(signup_mode="invite_only")


@pytest.fixture
def team(world: World) -> World:
    world.join("alice", "bob")
    return world


def filled(path: str, value: str = "x") -> str:
    for name in ("task_id", "repository_id", "account_id", "invitation_id"):
        path = path.replace("{%s}" % name, value)
    return path


# --- Who gets in --------------------------------------------------------------


def test_anyone_with_a_github_account_can_register(world: World) -> None:
    """With the default settings, and without any step after signing in."""
    me = world.ok("alice", "GET", "/me")
    assert (me["has_access"], me["is_admin"], me["signup_mode"]) == (True, False, "public")
    task_id = world.task("alice")
    # Being let in opens nothing that belongs to someone else, and no administration.
    assert world.ok("bob", "GET", "/tasks")["total"] == 0
    assert world.call("bob", "GET", f"/tasks/{task_id}").status_code == 404
    assert world.call("bob", "GET", "/admin/accounts").status_code == 404
    granted = world.audit("account.access_granted")
    assert {item["detail"]["reason"] for item in granted} == {
        "public_registration",
        "configured_administrator",
    }


@pytest.mark.parametrize("same_workos_user", [True, False])
def test_first_requests_at_once_create_one_account(world: World, same_workos_user) -> None:
    """A dashboard sends several requests at once, and WorkOS users can be recreated."""
    results = in_processes(
        6,
        """
        from forg_api.storage.user_repository import UserRepository
        users = UserRepository(database)
        user = users.link(sys.argv[3 + worker], "777", "new@example.com")
        print(users.grant_directly(user, "public_registration").id)
        """,
        world.settings.database_path,
        *(["new"] * 6 if same_workos_user else [f"new-{n}" for n in range(6)]),
    )
    assert len(set(results)) == 1 and len(results) == 6
    with connection_scope(world.database) as connection:
        rows = connection.execute("SELECT * FROM users WHERE github_user_id = '777'").fetchall()
        assert [row["id"] for row in rows] == [results[0]]
        assert connection.execute(
            "SELECT COUNT(*) FROM users WHERE workos_user_id LIKE 'new%'"
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM audit_events WHERE action = 'account.access_granted' "
            "AND target_user_id = ?", (results[0],),
        ).fetchone()[0] == 1


def test_the_github_id_identifies_a_person_and_not_the_email(world: World) -> None:
    users = world.accounts.users
    first = users.link("w-1", "801", "old@example.com")
    # Someone else with the same address gets an account of their own.
    assert users.link("w-2", "802", "old@example.com").id != first.id
    # The same person with another address keeps theirs.
    again = users.link("w-3", "801", "new@example.com")
    assert (again.id, again.email) == (first.id, "new@example.com")


def test_registering_needs_a_github_identity(world: World) -> None:
    world.workos.add("mail", "x@example.com", provider="Password")
    assert world.call("mail", "GET", "/me").status_code == 403
    assert world.call("mail", "GET", "/tasks").status_code == 403


def test_people_who_waited_for_an_invitation_get_in_with_their_account(make) -> None:
    world = make(signup_mode="invite_only")
    before = world.ok("alice", "GET", "/me")
    world.ok("bob", "GET", "/me")
    world.suspend("bob")
    world.settings.signup_mode = "public"
    after = world.ok("alice", "GET", "/me")
    assert (before["has_access"], after["has_access"]) == (False, True)
    assert after["id"] == before["id"]
    assert world.call("bob", "GET", "/me").status_code == 403  # Still suspended.


def test_closing_registration_keeps_existing_people(world: World) -> None:
    task_id = world.task("alice")
    world.settings.signup_mode = "invite_only"
    assert world.ok("alice", "GET", f"/tasks/{task_id}")["id"] == task_id
    assert world.call("bob", "GET", "/tasks").status_code == 403


def test_signing_in_does_not_give_access_in_invite_only_mode(closed: World) -> None:
    world = closed
    me = world.ok("alice", "GET", "/me")
    assert (me["has_access"], me["is_admin"], me["github_user_id"]) == (False, False, ALICE)
    routes = world.member_routes()
    assert len(routes) > 25
    for method, path in routes:
        response = world.call("alice", method, filled(path))
        assert response.status_code in (403, 404), (method, path)
        if not path.startswith("/admin"):
            assert response.status_code == 403, (method, path)
            assert response.headers["x-forg-reason"] == "invitation_required"


def test_unknown_signup_mode_is_refused() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, signup_mode="open")
    assert Settings(_env_file=None).signup_mode == "public"


@pytest.mark.parametrize(
    "identities",
    [
        [],
        [("5005", "GoogleOAuth")],
        [("not-a-number", "GithubOAuth")],
        [("0", "GithubOAuth")],
        [("-5", "GithubOAuth")],
        [("٥٠٠٥", "GithubOAuth")],
        [(ADMIN, "GithubOAuth"), ("5005", "GoogleOAuth")],
        [(ADMIN, "GithubOAuth"), ("5005", "GithubOAuth")],
    ],
)
def test_only_one_verified_github_identity_is_accepted(world: World, identities) -> None:
    world.workos.identities["mallory"] = []
    for number, provider in identities:
        world.workos.add("mallory", number, provider)
    response = world.call("mallory", "GET", "/me")
    assert response.status_code == 403
    assert response.headers["x-forg-reason"] == "github_required"
    assert world.sql("SELECT 1 FROM users WHERE workos_user_id = 'mallory'") == []


def test_a_github_identity_in_the_request_is_ignored(world: World) -> None:
    forged = {
        "X-GitHub-User-Id": ADMIN,
        "X-GitHub-Id": ADMIN,
        "X-User-Id": "admin",
        "X-Forg-Admin": "true",
    }
    me = world.ok("alice", "GET", f"/me?github_user_id={ADMIN}", headers=forged)
    assert (me["github_user_id"], me["is_admin"]) == (ALICE, False)
    assert world.call("alice", "GET", "/admin/accounts", headers=forged).status_code == 404
    body = {"code": "x", "github_user_id": ADMIN}
    assert world.call("alice", "POST", "/invitations/redeem", json=body).status_code == 422


def test_identity_is_checked_once_and_failures_let_nobody_in(world: World) -> None:
    world.workos.down = True
    refused = world.call("alice", "GET", "/me")
    assert refused.status_code == 503 and API_KEY not in refused.text
    world.workos.down = False
    world.ok("alice", "GET", "/me")
    before = world.workos.requests
    world.workos.down = True
    world.ok("alice", "GET", "/me")
    assert world.workos.requests == before
    world.accounts.workos = WorkOSManagement(None)
    missing = world.call("bob", "GET", "/me")
    assert missing.status_code == 503 and "WORKOS_API_KEY" in missing.text


# --- Invitations (invite-only mode) --------------------------------------------------------------


def redeem(world: World, user: str, code: str) -> int:
    return world.call(user, "POST", "/invitations/redeem", json={"code": code}).status_code


def test_invitation_works_once_for_the_invited_github_account(closed: World) -> None:
    world = closed
    code = world.invite("alice-gh")
    assert redeem(world, "bob", code) == 400
    assert redeem(world, "alice", "forg_wrong") == 400
    assert redeem(world, "alice", code) == 204
    assert world.ok("alice", "GET", "/me")["has_access"] is True
    assert world.ok("alice", "GET", "/tasks")["total"] == 0

    # Used: not again by the same person, even after access was taken away by hand.
    world.sql("UPDATE users SET access_granted_at = NULL WHERE github_user_id = ?", ALICE)
    assert redeem(world, "alice", code) == 400

    reasons = [item["detail"]["reason"] for item in world.audit("invitation.rejected")]
    assert sorted(reasons) == ["already_used", "another_account", "unknown"]
    assert world.audit("invitation.redeemed")[0]["actor_user_id"] == world.id("alice")
    assert world.audit("invitation.created")[0]["actor_user_id"] == world.id("admin")


def test_expired_and_revoked_invitations_are_refused(closed: World) -> None:
    world = closed
    code = world.invite("alice-gh")
    world.sql("UPDATE invitations SET expires_at = '2026-01-01T00:00:00+00:00'")
    assert redeem(world, "alice", code) == 400

    created = world.ok(
        "admin", "POST", "/admin/invitations", json={"github_username": "alice-gh"}
    )
    path = f"/admin/invitations/{created['invitation']['id']}/revoke"
    world.ok("admin", "POST", path)
    assert world.call("admin", "POST", path).status_code == 409
    assert redeem(world, "alice", created["code"]) == 400
    assert world.ok("alice", "GET", "/me")["has_access"] is False
    assert len(world.audit("invitation.revoked")) == 1


def test_invitation_codes_are_not_stored_or_listed(closed: World) -> None:
    world = closed
    code = world.invite("alice-gh")
    redeem(world, "alice", code)
    with connection_scope(world.database) as connection:
        dump = "\n".join(connection.iterdump())
    listed = world.call("admin", "GET", "/admin/invitations").text
    assert code not in dump + listed + world.call("admin", "GET", "/admin/audit").text
    assert "code_hash" not in listed


def test_invitations_need_an_existing_person_without_access(team: World) -> None:
    for name, status in (("nobody", 404), ("alice-gh", 409), ("../x", 422), ("", 422)):
        body = {"github_username": name}
        response = team.call("admin", "POST", "/admin/invitations", json=body)
        assert response.status_code == status


@pytest.mark.parametrize(
    ("answer", "accepted"),
    [
        ({"id": 7, "login": "Octo", "type": "User"}, True),
        ({"id": 7, "login": "Octo", "type": "Organization"}, False),
        ({"id": "7", "login": "Octo", "type": "User"}, False),
        ({"id": True, "login": "Octo", "type": "User"}, False),
        ({}, False),
    ],
)
def test_github_usernames_become_permanent_ids(monkeypatch, answer, accepted) -> None:
    urls: list[str] = []
    monkeypatch.setattr(
        GitHubPublicClient, "_json", lambda self, url: urls.append(url) or answer
    )
    if accepted:
        assert GitHubPublicClient().find_user("octo") == ("7", "Octo")
        assert urls == ["https://api.github.com/users/octo"]
    else:
        with pytest.raises(GitHubIntakeError):
            GitHubPublicClient().find_user("octo")


# --- Ownership ----------------------------------------------------------------


def test_nobody_reaches_the_records_of_someone_else(team: World) -> None:
    task_id = team.task("alice")
    repository_id = team.repository("alice").json()["id"]
    tried = 0
    for method, path in team.member_routes():
        value = task_id if "{task_id}" in path else repository_id
        if "{task_id}" not in path and "{repository_id}" not in path:
            continue
        for user in ("bob", "admin"):  # Administrators manage accounts, not their work.
            tried += 1
            response = team.call(user, method, filled(path, value))
            assert response.status_code == 404, (user, method, path)
    assert tried > 20
    assert team.ok("alice", "GET", f"/tasks/{task_id}")["status"] == "queued"
    assert team.ok("alice", "GET", f"/repositories/{repository_id}")["id"] == repository_id

    for user in ("bob", "admin"):
        assert team.ok(user, "GET", "/tasks") == {"items": [], "total": 0}
        assert team.ok(user, "GET", "/repositories")["items"] == []
        team.call(user, "POST", "/tasks/bulk-delete", json={"task_ids": [task_id]})
        team.ok(user, "DELETE", "/tasks")
    assert team.ok("alice", "GET", "/tasks")["total"] == 1


def test_clearing_history_only_clears_your_own(team: World) -> None:
    for user in ("alice", "bob"):
        team.ok(user, "POST", f"/tasks/{team.task(user)}/cancel")
    assert team.ok("bob", "DELETE", "/tasks") == {"deleted_count": 1}
    assert team.ok("alice", "GET", "/tasks")["total"] == 1


def test_a_task_cannot_use_the_repository_of_someone_else(team: World) -> None:
    repository_id = team.repository("alice").json()["id"]
    body = {"repository_id": repository_id}
    task_id = team.task("bob")
    path = f"/tasks/{task_id}/repository"
    assert team.call("bob", "PUT", path, json=body).status_code == 404
    team.ok("alice", "PUT", f"/tasks/{team.task('alice')}/repository", json=body)
    with pytest.raises(sqlite3.IntegrityError, match="one owner"):
        team.sql(
            "UPDATE tasks SET repository_id = ?, repository_snapshot_digest = "
            "(SELECT snapshot_digest FROM repositories) WHERE id = ?",
            repository_id,
            task_id,
        )


def test_records_cannot_change_owner(team: World) -> None:
    team.task("alice")
    team.repository("alice")
    for table in ("tasks", "repositories"):
        for value in (team.id("bob"), None):
            with pytest.raises(sqlite3.IntegrityError, match="change owner"):
                team.sql(f"UPDATE {table} SET owner_user_id = ?", value)


def test_only_administrators_read_the_configured_workspace(team: World) -> None:
    path = f"/tasks/{team.task('alice')}/repository/inspect"
    refused = team.call("alice", "POST", path)
    assert refused.status_code >= 400 and "host.py" not in refused.text
    path = f"/tasks/{team.task('admin')}/repository/inspect"
    assert "host.py" in team.call("admin", "POST", path).text


def test_legacy_records_stay_hidden_until_they_are_assigned(
    closed: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world = closed
    legacy = TaskManager(TaskRepository(world.database)).submit(
        TaskCreate(description="Before accounts")
    )
    for user in ("admin", "alice"):
        world.call(user, "GET", "/me")
    assert world.ok("admin", "GET", "/tasks")["total"] == 0
    assert world.call("admin", "GET", f"/tasks/{legacy.id}").status_code == 404

    assert claim.main(["list"], world.database) == 0
    assert legacy.id in capsys.readouterr().out
    assert claim.main(["assign", ALICE], world.database) == 1  # Has no access.
    assert claim.main(["assign", "424242"], world.database) == 1
    assert claim.main(["assign", ADMIN], world.database) == 0
    assert world.ok("admin", "GET", f"/tasks/{legacy.id}")["description"] == "Before accounts"
    assert world.audit("legacy.assigned")[0]["detail"] == {"tasks": 1, "repositories": 0}


# --- Suspension ---------------------------------------------------------------


def test_suspension_blocks_everything_at_once_for_existing_sessions(team: World) -> None:
    task_id = team.task("alice")
    repository_id = team.repository("alice").json()["id"]
    run = team.check("alice", task_id).json()
    team.suspend("alice", "Sent spam")

    for method, path in [*team.member_routes(), ("GET", "/me"), ("POST", "/invitations/redeem")]:
        value = repository_id if "{repository_id}" in path else task_id
        response = team.call("alice", method, filled(path, value))
        assert response.status_code == 403, (method, path)
        assert response.headers["x-forg-reason"] == "suspended"
        assert "spam" not in response.text
    team.ok("bob", "GET", "/tasks")

    # Work in progress is told to stop, and nothing was deleted.
    stored = team.checks.executions.get(run["id"])
    assert stored.state in (ExecutionState.CANCELLING, ExecutionState.CANCELLED)
    assert sorted(team.workos.revoked) == ["session_alice_1", "session_alice_2"]
    assert len(team.sql("SELECT 1 FROM tasks")) == len(team.sql("SELECT 1 FROM repositories"))

    team.reinstate("alice")
    assert team.ok("alice", "GET", f"/tasks/{task_id}")["id"] == task_id
    assert team.ok("alice", "GET", f"/repositories/{repository_id}")["id"] == repository_id
    suspended, reinstated = team.audit("account.suspended")[0], team.audit("account.reinstated")[0]
    for event, reason in ((suspended, "Sent spam"), (reinstated, "Resolved")):
        assert event["actor_user_id"] == team.id("admin")
        assert event["target_user_id"] == team.id("alice")
        assert event["detail"] == {"reason": reason} and event["at"]


def test_suspension_holds_when_workos_is_down_and_can_be_repeated(team: World) -> None:
    team.workos.down = True
    assert team.suspend("alice")["sessions_revoked"] is None
    assert team.call("alice", "GET", "/tasks").status_code == 403
    team.workos.down = False
    assert team.suspend("alice")["sessions_revoked"] == 2
    assert len(team.audit("account.suspended")) == 1


def test_a_new_workos_user_does_not_escape_a_suspension(team: World) -> None:
    team.suspend("alice")
    team.workos.add("alice2", ALICE)
    assert team.call("alice2", "GET", "/me").status_code == 403
    team.reinstate("alice2")
    assert team.ok("alice2", "GET", "/me")["has_access"] is True
    assert team.sql("SELECT COUNT(*) FROM users WHERE github_user_id = ?", ALICE)[0][0] == 1


def test_a_suspended_person_cannot_use_an_invitation(closed: World) -> None:
    world = closed
    code = world.invite("alice-gh")
    world.ok("alice", "GET", "/me")
    world.suspend("alice")
    assert redeem(world, "alice", code) == 403


def test_an_execution_cannot_slip_in_during_a_suspension(team: World) -> None:
    """The request was accepted just before the account was suspended."""
    task_id = team.task("alice")
    team.suspend("alice")
    with pytest.raises(AccountInactiveError):
        team.checks.request(task_id, "key-00000001")
    assert team.checks.latest(task_id) is None


# --- Administration -----------------------------------------------------------


def test_only_configured_administrators_reach_administration(team: World) -> None:
    routes = [route for route in team.member_routes() if route[1].startswith("/admin")]
    assert len(routes) == 7
    for method, path in routes:
        response = team.call("alice", method, filled(path, team.id("bob")), json={"reason": "x"})
        assert (response.status_code, response.json()["detail"]) == (404, "Not Found")
    assert team.sql("SELECT 1 FROM users WHERE status = 'suspended'") == []
    assert team.audit("admin.refused")[0]["actor_user_id"] == team.id("alice")


def test_nobody_is_an_administrator_by_default(make) -> None:
    world = make(admin_github_ids="")
    assert world.ok("admin", "GET", "/me")["is_admin"] is False
    assert world.call("admin", "GET", "/admin/accounts").status_code == 404


@pytest.mark.parametrize("value", ["octocat", "1;2", "1,,2", "-1"])
def test_administrators_must_be_numeric_ids(value: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, admin_github_ids=value)


def test_administrators_are_not_suspended_here(world: World) -> None:
    world.ok("admin", "GET", "/me")
    path = f"/admin/accounts/{world.id('admin')}/suspend"
    assert world.call("admin", "POST", path, json={"reason": "x"}).status_code == 409
    missing = world.call("admin", "POST", "/admin/accounts/none/suspend", json={"reason": "x"})
    assert missing.status_code == 404


@pytest.mark.parametrize("reason", ["", "   ", None, "x" * 501])
def test_a_suspension_needs_a_reason(team: World, reason) -> None:
    path = f"/admin/accounts/{team.id('alice')}/suspend"
    assert team.call("admin", "POST", path, json={"reason": reason}).status_code == 422
    team.ok("alice", "GET", "/tasks")


def test_accounts_show_activity_without_credentials(team: World) -> None:
    team.check("alice", team.task("alice"))
    team.repository("alice")
    page = team.call("admin", "GET", "/admin/accounts")
    assert page.json()["total"] == 3
    alice = next(item for item in page.json()["items"] if item["github_user_id"] == ALICE)
    assert (alice["task_count"], alice["repository_count"], alice["execution_count"]) == (1, 1, 1)
    assert alice["email"] == "alice@example.com" and alice["last_task_at"]
    text = page.text + team.call("admin", "GET", "/admin/audit").text
    for secret in (API_KEY, "session_", "forg_", "workos"):
        assert secret not in text


def test_the_audit_history_cannot_be_changed(team: World) -> None:
    for statement in ("UPDATE audit_events SET action = 'x'", "DELETE FROM audit_events"):
        with pytest.raises(sqlite3.IntegrityError, match="audit history"):
            team.sql(statement)
    only = team.ok("admin", "GET", f"/admin/audit?account_id={team.id('bob')}")
    assert only["total"] == 2  # Registering and consenting.


# --- Limits -------------------------------------------------------------------


def refused(response: httpx.Response, at_most: int) -> None:
    assert response.status_code == 429, response.text
    assert 1 <= int(response.headers["retry-after"]) <= at_most


def test_actions_are_limited_for_each_user(make) -> None:
    world = make(
        limit_tasks_per_hour=2, limit_repository_imports_per_hour=1, limit_plans_per_hour=1,
        limit_indexing_batches_per_hour=1,
    )  # fmt: skip
    world.join("alice", "bob")
    first, second = world.task("alice"), world.task("alice")
    refused(world.call("alice", "POST", "/tasks", json={"description": "3"}), 3600)
    assert world.ok("alice", "GET", "/tasks")["total"] == 2
    world.task("bob")

    assert world.repository("alice").status_code == 201
    refused(world.repository("alice"), 3600)
    refused(
        world.call("alice", "POST", "/repositories/github", json={"repository": "a/b"}), 3600
    )

    world.ok("alice", "POST", f"/tasks/{first}/plan")
    refused(world.call("alice", "POST", f"/tasks/{second}/plan"), 3600)
    assert len(world.plans) == 1

    world.call("alice", "POST", f"/tasks/{first}/repository/inspect")
    refused(world.call("alice", "POST", f"/tasks/{first}/repository/inspect"), 3600)
    refused(world.call("alice", "POST", f"/tasks/{first}/repository/index"), 3600)

    events = [item for item in world.audit("limit.exceeded")]
    assert {item["detail"]["limit"] for item in events} == {
        "task", "repository_import", "plan", "indexing",
    }  # fmt: skip
    assert len(events) == 4  # Repeated refusals are recorded once.
    assert {item["actor_user_id"] for item in events} == {world.id("alice")}


def test_a_limit_ends_after_its_window(world: World, monkeypatch) -> None:
    limits, limit = world.accounts.limits, Limit("x", 1, 60)
    limits.hit(limit, "a")
    with pytest.raises(LimitExceededError) as caught:
        limits.hit(limit, "a")
    assert 55 <= caught.value.retry_after <= 60
    limits.hit(limit, "b")
    now = limit_repository.time.time()
    monkeypatch.setattr(limit_repository.time, "time", lambda: now + 61)
    limits.hit(limit, "a")


def test_invitation_codes_cannot_be_guessed_quickly(make) -> None:
    world = make(signup_mode="invite_only", limit_invitation_attempts_per_user=3)
    code = world.invite("alice-gh")
    assert [redeem(world, "alice", "guess") for _ in range(4)] == [400, 400, 400, 429]
    assert redeem(world, "alice", code) == 429


def test_failed_sign_ins_are_limited_by_address_but_valid_ones_are_not(make) -> None:
    world = make(limit_auth_failures_per_ip=3, trusted_proxies="testclient")

    def verify(value: str) -> str:
        if value == "bad":
            raise dependencies.InvalidTokenError
        return value

    world.app.dependency_overrides[dependencies.get_token_verifier] = lambda: SimpleNamespace(
        verify=verify
    )

    def attempt(user: str, address: str) -> int:
        headers = {"X-Forwarded-For": address}
        return world.call(user, "GET", "/me", headers=headers).status_code

    # An invented first address does not help; the web app adds the last one.
    seen = [attempt("bad", f"6.6.6.{n}, 203.0.113.9") for n in range(4)]
    assert seen == [401, 401, 401, 429]
    assert attempt("alice", "203.0.113.9") == 200
    assert attempt("bad", "203.0.113.10") == 401
    event = world.audit("limit.exceeded")[0]
    assert event["detail"]["subject"] == "ip:203.0.113.9"


def test_forwarded_addresses_from_strangers_are_ignored(world: World) -> None:
    def address(peer: str, header: str | None) -> str:
        request = SimpleNamespace(
            client=SimpleNamespace(host=peer),
            headers={"x-forwarded-for": header} if header else {},
        )
        return dependencies.client_ip(request, world.settings)

    assert address("198.51.100.7", "203.0.113.9") == "198.51.100.7"
    assert address("127.0.0.1", "203.0.113.9") == "203.0.113.9"
    assert address("127.0.0.1", "nonsense") == address("127.0.0.1", None) == "127.0.0.1"


def test_planning_has_a_place_for_each_user_and_frees_it(team: World) -> None:
    first, second = team.task("alice"), team.task("alice")
    seen: list[int] = []

    def meanwhile() -> None:
        team.during_plan = lambda: None
        response = team.call("alice", "POST", f"/tasks/{second}/plan")
        refused(response, 60)
        seen.append(team.call("bob", "POST", f"/tasks/{team.task('bob')}/plan").status_code)

    team.during_plan = meanwhile
    team.ok("alice", "POST", f"/tasks/{first}/plan")
    assert seen == [200]
    team.ok("alice", "POST", f"/tasks/{second}/plan")
    assert team.sql("SELECT 1 FROM operation_slots") == []


def test_a_place_is_freed_after_a_failure_or_a_crash(world: World) -> None:
    limits = world.accounts.limits
    options = {"per_subject": 1, "total": 1}
    with pytest.raises(RuntimeError, match="boom"), limits.slot("x", "a", seconds=60, **options):
        raise RuntimeError("boom")
    crashed = limits.slot("x", "a", seconds=-1, **options)
    crashed.__enter__()
    with limits.slot("x", "b", seconds=60, **options):
        with pytest.raises(LimitExceededError, match="busy"):
            limits.slot("x", "c", seconds=60, **options).__enter__()


# --- Executions ---------------------------------------------------------------


def test_repeating_a_request_never_starts_a_second_execution(team: World) -> None:
    task_id = team.task("alice")
    first = team.check("alice", task_id).json()["id"]
    assert team.check("alice", task_id).json()["id"] == first
    assert team.check("alice", task_id, "key-00000002").json()["id"] == first
    finish(team, first)
    assert team.check("alice", task_id).json()["id"] == first  # A late repeat.
    assert len(team.sql("SELECT 1 FROM task_execution_runs")) == 1
    assert team.check("alice", task_id, "key-00000003").json()["id"] != first
    for headers in ({}, {"Idempotency-Key": "short"}, {"Idempotency-Key": "bad key !!"}):
        path = f"/tasks/{task_id}/executions"
        assert team.call("alice", "POST", path, json=CHECK, headers=headers).status_code == 422


def finish(world: World, run_id: str) -> None:
    world.sql(
        "UPDATE task_execution_runs SET state = 'cancelled', completed_at = updated_at "
        "WHERE id = ?",
        run_id,
    )


def test_only_administrators_can_check_the_connection(world: World) -> None:
    del world.app.dependency_overrides[execution_routes.may_check]
    world.join("alice")
    for user, expected in (("alice", 403), ("admin", 202)):
        task_id = world.task(user)
        path = f"/tasks/{task_id}"
        key = {"Idempotency-Key": "key-for-this-test"}
        started = world.call(user, "POST", f"{path}/executions", json=CHECK, headers=key)
        assert started.status_code == expected
        status = world.ok(user, "GET", "/execution/status")
        assert (status["allowed"], status["may_check"]) == (True, user == "admin")
    assert started.status_code == 202
    with connection_scope(world.database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM task_execution_runs").fetchone()[0] == 1


def test_active_executions_are_limited(make) -> None:
    world = make(max_active_executions=2)
    world.join("alice", "bob")
    first = world.check("alice", world.task("alice"))
    refused(world.check("alice", world.task("alice")), 60)
    assert world.check("bob", world.task("bob")).status_code == 202
    refused(world.check("admin", world.task("admin")), 60)  # The total.
    finish(world, first.json()["id"])
    assert world.check("admin", world.task("admin")).status_code == 202


def test_an_abandoned_execution_does_not_block_everybody(make) -> None:
    world = make(max_active_executions=1)
    world.join("alice", "bob")
    world.check("alice", world.task("alice"))
    refused(world.check("bob", world.task("bob")), 60)
    world.sql("UPDATE task_execution_runs SET updated_at = '2026-01-01T00:00:00+00:00'")
    assert world.check("bob", world.task("bob")).status_code == 202


def test_deleting_tasks_does_not_give_executions_back(make) -> None:
    world = make(limit_executions_per_day=2)
    world.join("alice")
    for _ in range(2):
        task_id = world.task("alice")
        finish(world, world.check("alice", task_id).json()["id"])
        world.ok("alice", "POST", f"/tasks/{task_id}/cancel")
        world.ok("alice", "DELETE", f"/tasks/{task_id}")
    task_id = world.task("alice")
    refused(world.check("alice", task_id), 86_400)
    assert world.checks.latest(task_id) is None


# --- Several API workers ------------------------------------------------------


def in_processes(count: int, code: str, *arguments: str) -> list[str]:
    """Run the code in separate processes that all start at the same moment."""
    prelude = (
        "import sys, time\n"
        "from forg_api.core.config import Settings\n"
        "from forg_api.storage.database import Database\n"
        "from forg_api.storage.limit_repository import *\n"
        "worker, database = int(sys.argv[1]), Database(sys.argv[2])\n"
        "print('ready', flush=True); sys.stdin.readline()\n"
    )
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", prelude + textwrap.dedent(code), str(number), *arguments],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        for number in range(count)
    ]  # fmt: skip
    for process in processes:
        assert process.stdout.readline() == "ready\n"
    for process in processes:
        process.stdin.write("go\n")
        process.stdin.flush()
    results = []
    for process in processes:
        output, _ = process.communicate(timeout=60)
        assert process.returncode == 0
        results += output.split()
    return results


def test_limits_are_shared_by_all_workers(world: World) -> None:
    results = in_processes(
        4,
        """
        for _ in range(10):
            try:
                LimitRepository(database).hit(Limit("x", 13, 3600), "user:a")
                print("yes")
            except LimitExceededError:
                print("no")
        """,
        world.settings.database_path,
    )
    assert (results.count("yes"), results.count("no")) == (13, 27)


def test_planning_places_are_shared_by_all_workers(world: World) -> None:
    results = in_processes(
        5,
        """
        try:
            with LimitRepository(database).slot(
                "planning", f"user:{worker}", per_subject=1, total=2, seconds=60
            ):
                time.sleep(3)
                print("yes")
        except LimitExceededError:
            print("no")
        """,
        world.settings.database_path,
    )
    assert (results.count("yes"), results.count("no")) == (2, 3)


@pytest.mark.parametrize("same_task", [True, False])
def test_workers_cannot_start_two_executions_for_one_user(team: World, same_task) -> None:
    tasks = [team.task("alice") for _ in range(1 if same_task else 5)] * (5 if same_task else 1)
    results = in_processes(
        5,
        """
        from forg_api.execution.connectivity import ConnectivityCheckService
        service = ConnectivityCheckService(
            Settings(_env_file=None), database, provider_factory=lambda _: None
        )
        try:
            print(service.request(sys.argv[3 + worker], "key-00000001").id)
        except LimitExceededError:
            print("no")
        """,
        team.settings.database_path,
        *tasks,
    )
    assert len(team.sql("SELECT 1 FROM task_execution_runs")) == 1
    assert len(set(results) - {"no"}) == 1
    assert results.count("no") == (0 if same_task else 4)


# --- Migration ----------------------------------------------------------------


def test_version_12_database_is_upgraded_without_losing_anything(tmp_path: Path) -> None:
    """Build a real version 12 file by removing what versions 13 and 14 added."""
    database = Database(str(tmp_path / "old.db"))
    database.initialize()
    legacy = TaskManager(
        TaskRepository(database), execution_repository=ExecutionRepository(database)
    ).submit(TaskCreate(description="kept"))
    connection = sqlite3.connect(database.path)
    for kind, name in connection.execute(
        "SELECT type, name FROM sqlite_master WHERE name LIKE 'trg_%owner%' "
        "OR name LIKE 'idx_%owner' OR name LIKE 'idx_%_github' "
        "OR name LIKE 'trg_%_github_%' OR name IN "
        "('github_connections', 'github_authorizations') OR name IN "
        "('invitations', 'audit_events', 'rate_limit_hits', 'operation_slots')"
    ).fetchall():
        connection.execute(f"DROP {kind} {name}")
    connection.execute("ALTER TABLE tasks DROP COLUMN owner_user_id")
    connection.execute("ALTER TABLE repositories DROP COLUMN owner_user_id")
    for column in ("github_installation_id", "github_repository_id", "visibility"):
        connection.execute(f"ALTER TABLE repositories DROP COLUMN {column}")
    connection.executescript(
        """
        DROP TABLE users;
        CREATE TABLE users (id TEXT PRIMARY KEY, workos_user_id TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL);
        INSERT INTO users VALUES ('u', 'user_01A', '2026-12-29T00:00:00+00:00');
        DELETE FROM schema_migrations WHERE version >= 13;
        """
    )
    connection.close()

    database.initialize()
    database.initialize()
    with connection_scope(database) as connection:
        user = connection.execute("SELECT * FROM users").fetchone()
        assert (user["id"], user["status"], user["access_granted_at"]) == ("u", "active", None)
        task = connection.execute("SELECT * FROM tasks").fetchone()
        assert (task["id"], task["description"], task["owner_user_id"]) == (
            legacy.id, "kept", None,
        )  # fmt: skip
        version = connection.execute("SELECT MAX(version) FROM schema_migrations")
        assert version.fetchone()[0] == CURRENT_SCHEMA_VERSION == 16
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_the_existing_user_keeps_their_account(world: World) -> None:
    world.sql("INSERT INTO users (id, workos_user_id, created_at) VALUES "
              "('u', 'admin', '2026-12-29T00:00:00+00:00')")  # fmt: skip
    me = world.ok("admin", "GET", "/me")
    assert (me["id"], me["is_admin"], me["has_access"]) == ("u", True, True)


def test_the_api_key_is_never_logged(world: World, caplog) -> None:
    assert API_KEY not in repr(Settings(_env_file=None, WORKOS_API_KEY=API_KEY))
    with caplog.at_level(logging.DEBUG):
        world.join("alice")
        world.workos.down = True
        world.suspend("alice")
    assert API_KEY not in caplog.text
