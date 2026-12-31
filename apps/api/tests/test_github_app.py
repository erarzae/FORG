"""The GitHub App: connecting, choosing repositories, and losing access.

A fake GitHub follows the documented API. The routes, the storage and the intake are real.
"""

import base64
from collections.abc import Callable
from hashlib import sha256
import io
import json
import logging
from pathlib import Path
import sqlite3
from threading import Thread
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request
import zipfile

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
import httpx
import jwt
from pydantic import SecretStr
import pytest

from forg_api.api.v1.routes import repositories as repository_routes
from forg_api.core.config import Settings
from forg_api.github_app.client import GitHubAppClient
from forg_api.github_app.credentials import (
    CredentialCipher,
    CredentialError,
    CredentialKeyError,
)
from forg_api.github_app.service import GitHubAppService
from forg_api.repositories.github import (
    GitHubIntakeError,
    GitHubPublicClient,
    GitHubRedirectHandler,
)
from test_accounts import World

CLIENT_ID, CLIENT_SECRET = "Iv1.client", "client-secret-never-shown"
KEY = base64.b64encode(b"k" * 32).decode()
SELECT = "/github/repositories/select"
PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = PRIVATE_KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
)
ACME, OCTO = 11, 22
SHOP, SECRET, SITE = 101, 102, 201


class FakeGitHub:
    """alice is in the organization acme. bob is too, but cannot see acme/secret."""

    def __init__(self) -> None:
        self.repositories: dict[int, dict[str, Any]] = {}
        self.installed: dict[int, list[int]] = {}
        self.suspended: set[int] = set()
        self.members: dict[str, set[int]] = {}
        self.readable: dict[str, set[int]] = {}
        self.codes: dict[str, tuple[str, str]] = {}
        self.access: dict[str, str] = {}
        self.refreshes: dict[str, str] = {}
        self.source_tokens: dict[str, int] = {}
        self.revoked_grants: list[str] = []
        self.calls: list[str] = []
        self.downloads = 0
        self.refresh_count = 0
        self.refresh_delay = 0.0
        self.expires_in: int | None = 28_800
        self.down = False
        self.limited = False
        self.serial = 0
        self.add(ACME, SHOP, "acme", "shop", True, "alice", "bob")
        self.add(ACME, SECRET, "acme", "secret", True, "alice")
        self.add(OCTO, SITE, "octo", "site", False, "alice")

    def add(
        self, installation: int, number: int, owner: str, name: str, private: bool, *who: str
    ) -> None:
        self.repositories[number] = {
            "id": number,
            "name": name,
            "owner": {"login": owner},
            "private": private,
            "visibility": "private" if private else "public",
            "default_branch": "main",
            "pushed_at": f"2026-01-01T00:00:{number % 60:02}Z",
            "archived": False,
            "branches": {"main": "a" * 40, "feature/x": "b" * 40},
        }
        self.installed.setdefault(installation, []).append(number)
        for person in who:
            self.readable.setdefault(person, set()).add(number)
            self.members.setdefault(person, set()).add(installation)

    def approve(self, person: str, authorize_url: str) -> dict[str, str]:
        """What GitHub sends to the callback after the person agrees."""
        query = {k: v[0] for k, v in parse_qs(urlsplit(authorize_url).query).items()}
        assert query["client_id"] == CLIENT_ID and query["code_challenge_method"] == "S256"
        assert query["redirect_uri"] == "http://localhost:3000/github/callback"
        self.serial += 1
        code = f"code-{self.serial}"
        self.codes[code] = (person, query["code_challenge"])
        return {"code": code, "state": query["state"]}

    def issue(self, person: str) -> dict[str, Any]:
        self.serial += 1
        access, refresh = f"ghu_access{self.serial}", f"ghr_refresh{self.serial}"
        self.access[access] = person
        if self.expires_in is None:
            return {"access_token": access}
        self.refreshes[refresh] = person
        return {
            "access_token": access,
            "expires_in": self.expires_in,
            "refresh_token": refresh,
            "refresh_token_expires_in": 15_897_600,
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append(f"{request.method} {path}")
        if self.down:
            raise httpx.ConnectError("down")
        if self.limited:
            return httpx.Response(403, headers={"x-ratelimit-remaining": "0"})
        if path == "/login/oauth/access_token":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            if (form["client_id"], form["client_secret"]) != (CLIENT_ID, CLIENT_SECRET):
                return httpx.Response(200, json={"error": "incorrect_client_credentials"})
            if form.get("grant_type") == "refresh_token":
                time.sleep(self.refresh_delay)
                self.refresh_count += 1
                # Each refresh token works once.
                person = self.refreshes.pop(form["refresh_token"], None)
                if person is None:
                    return httpx.Response(200, json={"error": "bad_refresh_token"})
                return httpx.Response(200, json=self.issue(person))
            person, challenge = self.codes.pop(form["code"], (None, None))
            digest = sha256(form["code_verifier"].encode()).digest()
            if base64.urlsafe_b64encode(digest).rstrip(b"=").decode() != challenge:
                return httpx.Response(200, json={"error": "bad_verification_code"})
            return httpx.Response(200, json=self.issue(person))
        if path == f"/applications/{CLIENT_ID}/grant":
            expected = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
            assert request.headers["authorization"] == f"Basic {expected}"
            self.revoked_grants.append(json.loads(request.content)["access_token"])
            return httpx.Response(204)

        token = request.headers["authorization"].removeprefix("Bearer ")
        parts = path.strip("/").split("/")
        if parts[:2] == ["app", "installations"]:
            claims = jwt.decode(token, PRIVATE_KEY.public_key(), algorithms=["RS256"])
            assert claims["iss"] == CLIENT_ID and claims["exp"] - claims["iat"] <= 600
            body = json.loads(request.content)
            assert body["permissions"] == {"contents": "read", "metadata": "read"}
            [number] = body["repository_ids"]
            installation = int(parts[2])
            if installation not in self.installed or installation in self.suspended:
                return httpx.Response(404)
            if number not in self.installed[installation]:
                return httpx.Response(422)
            self.serial += 1
            source = f"ghs_source{self.serial}"
            self.source_tokens[source] = number
            return httpx.Response(
                201, json={"token": source, "repositories": [self.repositories[number]]}
            )

        person = self.access.get(token)
        if person is None:
            return httpx.Response(401)
        if path == "/user":
            numbers = {"alice": 2002, "bob": 3003}
            return httpx.Response(200, json={"id": numbers[person], "login": f"{person}-gh"})
        mine = [
            item
            for item in sorted(self.members.get(person, ()))
            if item in self.installed
        ]
        if path == "/user/installations":
            data = [
                {"id": item, "suspended_at": "2026-01-01" if item in self.suspended else None}
                for item in mine
            ]
            return httpx.Response(200, json={"installations": data})
        page, size = int(request.url.params.get("page", 1)), 100
        window = slice((page - 1) * size, page * size)
        if parts[:2] == ["user", "installations"]:
            if int(parts[2]) not in mine:
                return httpx.Response(404)
            visible = [
                self.repositories[number]
                for number in self.installed[int(parts[2])]
                if number in self.readable[person]
            ]
            return httpx.Response(200, json={"repositories": visible[window]})
        assert parts[0] == "repos", path
        found = next(
            (
                item
                for item in self.repositories.values()
                if [item["owner"]["login"], item["name"]] == parts[1:3]
                and (not item["private"] or item["id"] in self.readable[person])
            ),
            None,
        )
        if found is None:
            return httpx.Response(404)
        if len(parts) == 3:
            return httpx.Response(200, json=found)
        names = [{"name": name} for name in found["branches"]]
        if len(parts) == 4:
            return httpx.Response(200, json=names[window])
        name = "/".join(parts[4:])
        return httpx.Response(200 if name in found["branches"] else 404, json={"name": name})

    def source(self, token: str) -> GitHubPublicClient:
        """Reads code with an installation token, which only opens its own repository."""
        world = self

        class Client(GitHubPublicClient):
            def _bytes(self, url: str, maximum: int, accept: str = "") -> bytes:
                parts = urlsplit(url).path.strip("/").split("/")
                item = world.repositories[world.source_tokens[token]]
                assert parts[:3] == ["repos", item["owner"]["login"], item["name"]]
                if len(parts) == 3:
                    return json.dumps(item).encode()
                if parts[3] == "branches":
                    sha = item["branches"].get(parts[4].replace("%2F", "/"))
                    if sha is None:
                        raise GitHubIntakeError("github_not_found", "Not found.", 404)
                    return json.dumps({"commit": {"sha": sha}}).encode()
                assert parts[3] == "zipball"
                world.downloads += 1
                archive = io.BytesIO()
                with zipfile.ZipFile(archive, "w") as target:
                    target.writestr("root/main.py", f"NAME = '{item['name']}'\n")
                return archive.getvalue()

        return Client(token=token)


class GitHubWorld(World):
    def __init__(self, tmp_path: Path, patch: pytest.MonkeyPatch, **changes: Any) -> None:
        key = tmp_path / "app.pem"
        key.write_bytes(PEM)
        super().__init__(
            tmp_path,
            patch,
            **{
                "github_app_client_id": CLIENT_ID,
                "github_app_client_secret": CLIENT_SECRET,
                "github_app_slug": "forg-test",
                "github_app_private_key_path": str(key),
                "credential_key": KEY,
                **changes,
            },
        )
        self.github = FakeGitHub()
        self.service = GitHubAppService(
            self.settings,
            self.database,
            GitHubAppClient(self.settings, httpx.MockTransport(self.github)),
            self.github.source,
        )
        self.app.dependency_overrides[repository_routes.get_github_service] = (
            lambda: self.service
        )

    def connect(self, user: str, person: str | None = None) -> Any:
        url = self.ok(user, "POST", "/github/connect")["authorize_url"]
        body = self.github.approve(person or user, url)
        return self.ok(user, "POST", "/github/callback", json=body)

    def pick(
        self, user: str, number: int = SHOP, installation: int = ACME, **more: Any
    ) -> httpx.Response:
        body = {"installation_id": installation, "github_repository_id": number, **more}
        return self.call(user, "POST", SELECT, json=body)

    def submit(self, user: str, repository_id: str) -> httpx.Response:
        body = {"description": "Do it", "repository_id": repository_id}
        return self.call(user, "POST", "/tasks", json=body)

    def names(self, user: str, query: str = "") -> list[str]:
        items = self.ok(user, "GET", f"/github/repositories{query}")["items"]
        return [f"{item['owner']}/{item['name']}" for item in items]

    def expire(self) -> None:
        self.sql("UPDATE github_connections SET access_expires_at = 1")


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GitHubWorld:
    created = GitHubWorld(tmp_path, monkeypatch)
    created.join("alice", "bob")
    return created


def reason(response: httpx.Response) -> tuple[int, str | None]:
    return response.status_code, response.headers.get("x-forg-reason")


# --- Connecting ----------------------------------------------------------------


def test_connecting_stores_only_encrypted_tokens(
    world: GitHubWorld, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    status = world.ok("alice", "GET", "/github/status")
    assert (status["state"], status["login"]) == ("disconnected", None)
    assert world.connect("alice") == {"login": "alice-gh", "install_url": None}
    status = world.ok("alice", "GET", "/github/status")
    assert (status["state"], status["login"]) == ("connected", "alice-gh")
    assert status["install_url"].endswith("/apps/forg-test/installations/new")
    assert world.ok("bob", "GET", "/github/status")["state"] == "disconnected"

    world.pick("alice")
    stored = Path(world.settings.database_path).read_bytes()
    answers = json.dumps(
        [
            world.ok("alice", "GET", path)
            for path in ("/github/status", "/github/repositories", "/repositories")
        ]
    )
    for secret in ("ghu_", "ghr_", "ghs_", CLIENT_SECRET, "code-"):
        assert secret.encode() not in stored
        assert secret not in answers
        assert secret not in caplog.text


def test_first_connection_leads_to_the_installation_page(world: GitHubWorld) -> None:
    world.github.members["bob"] = set()
    assert world.connect("bob")["install_url"].endswith("/apps/forg-test/installations/new")
    listed = world.ok("bob", "GET", "/github/repositories")
    assert (listed["items"], listed["installations"]) == ([], 0)


def test_an_authorization_works_once_for_the_person_who_started_it(
    world: GitHubWorld,
) -> None:
    url = world.ok("alice", "POST", "/github/connect")["authorize_url"]
    body = world.github.approve("alice", url)
    # Someone else's browser must not end up connected to alice's GitHub account.
    assert world.call("bob", "POST", "/github/callback", json=body).status_code == 400
    world.ok("alice", "POST", "/github/callback", json=body)
    again = world.call("alice", "POST", "/github/callback", json=body)
    assert reason(again) == (400, "github_authorization_refused")

    url = world.ok("alice", "POST", "/github/connect")["authorize_url"]
    body = world.github.approve("alice", url)
    world.sql("UPDATE github_authorizations SET expires_at = 1")
    assert world.call("alice", "POST", "/github/callback", json=body).status_code == 400

    invented = {"code": "x", "state": "y"}
    assert world.call("bob", "POST", "/github/callback", json=invented).status_code == 400
    assert world.ok("bob", "GET", "/github/status")["state"] == "disconnected"


@pytest.mark.parametrize(
    ("changes", "named"),
    [
        ({"credential_key": None}, "FORG_CREDENTIAL_KEY"),
        ({"credential_key": "c2hvcnQ="}, "32 bytes"),
        ({"github_app_client_secret": " "}, "FORG_GITHUB_APP_CLIENT_SECRET"),
    ],
)
def test_missing_settings_turn_off_only_github(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any], named: str
) -> None:
    world = GitHubWorld(tmp_path, monkeypatch, **changes)
    world.join("alice")
    status = world.ok("alice", "GET", "/github/status")
    assert status["state"] == "not_configured" and named in status["message"]
    assert "c2hvcnQ=" not in status["message"]
    assert reason(world.call("alice", "POST", "/github/connect")) == (
        503,
        "github_not_configured",
    )
    archive = world.repository("alice").json()["id"]
    assert world.submit("alice", archive).status_code == 201


def test_an_unreadable_private_key_is_reported_without_details(
    world: GitHubWorld,
) -> None:
    world.connect("alice")
    path = Path(world.settings.github_app_private_key_path or "")
    path.write_text("not a key")
    for _ in range(2):
        response = world.pick("alice")
        assert reason(response) == (503, "github_app_misconfigured")
        assert str(path) not in response.text
        path.unlink(missing_ok=True)


# --- Finding repositories ------------------------------------------------------


def test_everyone_sees_only_what_they_can_read_on_github(world: GitHubWorld) -> None:
    world.connect("alice")
    world.connect("bob")
    assert world.names("alice") == ["acme/secret", "acme/shop", "octo/site"]
    assert world.names("bob") == ["acme/shop"]
    assert world.names("alice", "?search=ACME%20sh") == ["acme/shop"]
    item = world.ok("alice", "GET", f"/github/installations/{ACME}/repositories/{SECRET}")
    assert (item["visibility"], item["default_branch"]) == ("private", "main")
    branches = f"/github/installations/{ACME}/repositories/{SHOP}/branches"
    assert world.ok("alice", "GET", branches) == {
        "items": ["main", "feature/x"], "default_branch": "main", "truncated": False,
    }  # fmt: skip


def test_long_lists_are_read_page_by_page(world: GitHubWorld) -> None:
    for number in range(1_000, 1_150):
        world.github.add(ACME, number, "acme", f"extra-{number}", True, "bob")
    world.connect("bob")
    listed = world.ok("bob", "GET", "/github/repositories")
    assert len(listed["items"]) == 151 and listed["truncated"] is False
    for number in range(2_000, 3_000):
        world.github.add(ACME, number, "acme", f"extra-{number}", True, "bob")
    listed = world.ok("bob", "GET", "/github/repositories")
    assert len(listed["items"]) == 1_000 and listed["truncated"] is True


def test_ids_from_the_browser_give_no_access(world: GitHubWorld) -> None:
    world.connect("alice")
    world.connect("bob")
    for installation, number in (
        (ACME, SECRET),  # In bob's organization, but he cannot read it.
        (OCTO, SITE),  # Public, but the installation is someone else's.
        (ACME, SITE),  # Not part of this installation.
        (999, SHOP),
    ):
        assert reason(world.pick("bob", number, installation)) == (409, "github_access_lost")
        base = f"/github/installations/{installation}/repositories/{number}"
        for path in (base, f"{base}/branches"):
            assert world.call("bob", "GET", path).status_code == 409
    assert world.github.downloads == 0
    assert world.ok("bob", "GET", "/repositories")["total"] == 0


# --- Selecting and switching ---------------------------------------------------


def test_selecting_a_private_repository_saves_a_snapshot(world: GitHubWorld) -> None:
    world.connect("alice")
    response = world.pick("alice", SECRET)
    assert response.status_code == 200, response.text
    chosen = response.json()
    assert {
        key: chosen[key]
        for key in (
            "owner", "name", "visibility", "selected_branch", "commit_sha",
            "github_installation_id", "github_repository_id", "source_type",
        )
    } == {
        "owner": "acme", "name": "secret", "visibility": "private",
        "selected_branch": "main", "commit_sha": "a" * 40,
        "github_installation_id": ACME, "github_repository_id": SECRET,
        "source_type": "github",
    }  # fmt: skip
    task = world.submit("alice", chosen["id"])
    assert task.status_code == 201
    assert task.json()["repository_id"] == chosen["id"]
    assert task.json()["repository_snapshot_digest"] == chosen["snapshot_digest"]
    assert task.json()["status"] == "queued"
    path = f"/tasks/{task.json()['id']}/repository/inspect"
    files = world.ok("alice", "POST", path)["inspected_source_files"]
    assert files[0]["content"].strip() == "NAME = 'secret'"

    # Neither the snapshot nor the task is visible to someone else in the organization.
    world.connect("bob")
    assert world.call("bob", "GET", f"/repositories/{chosen['id']}").status_code == 404
    assert world.submit("bob", chosen["id"]).status_code == 404
    own = world.task("bob")
    body = {"repository_id": chosen["id"]}
    assert (
        world.call("bob", "PUT", f"/tasks/{own}/repository", json=body).status_code == 404
    )


def test_unchanged_commits_reuse_their_snapshot(world: GitHubWorld) -> None:
    world.connect("alice")
    first = world.pick("alice").json()
    assert world.pick("alice").json()["id"] == first["id"]
    assert world.github.downloads == 1
    other = world.pick("alice", branch="feature/x").json()
    assert (other["selected_branch"], other["commit_sha"]) == ("feature/x", "b" * 40)
    assert world.pick("alice", SITE, OCTO).json()["name"] == "site"
    world.github.repositories[SHOP]["branches"]["main"] = "c" * 40
    assert world.pick("alice").json()["commit_sha"] == "c" * 40
    assert world.github.downloads == 4
    # Another account never gets this one's snapshot.
    world.connect("bob")
    assert world.pick("bob").json()["id"] not in {first["id"], other["id"]}

    missing = world.pick("alice", branch="gone")
    assert reason(missing) == (404, "github_branch_not_found")


def test_only_downloads_count_as_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = GitHubWorld(tmp_path, monkeypatch, limit_repository_imports_per_hour=1)
    world.join("alice")
    world.connect("alice")
    assert [world.pick("alice").status_code for _ in range(3)] == [200] * 3
    refused = world.pick("alice", branch="feature/x")
    assert refused.status_code == 429 and "retry-after" in refused.headers
    assert world.repository("alice").status_code == 429


def test_connecting_and_listing_are_limited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = GitHubWorld(
        tmp_path,
        monkeypatch,
        limit_github_connections_per_hour=1,
        limit_github_requests_per_hour=2,
    )
    world.join("alice")
    world.connect("alice")
    assert world.call("alice", "POST", "/github/connect").status_code == 429
    assert world.names("alice")
    assert world.call("alice", "GET", "/github/repositories").status_code == 429


# --- Losing access -------------------------------------------------------------


def lose_installation(github: FakeGitHub) -> None:
    del github.installed[ACME]


def lose_repository(github: FakeGitHub) -> None:
    github.installed[ACME].remove(SHOP)


def lose_membership(github: FakeGitHub) -> None:
    github.readable["alice"].remove(SHOP)


def suspend_installation(github: FakeGitHub) -> None:
    github.suspended.add(ACME)


@pytest.mark.parametrize(
    "lose", [lose_installation, lose_repository, lose_membership, suspend_installation]
)
def test_lost_access_blocks_new_work_but_keeps_what_exists(
    world: GitHubWorld, lose: Callable[[FakeGitHub], None]
) -> None:
    world.connect("alice")
    chosen = world.pick("alice").json()["id"]
    existing = world.submit("alice", chosen).json()["id"]
    empty = world.task("alice")
    lose(world.github)
    assert "acme/shop" not in world.names("alice")
    assert reason(world.pick("alice")) == (409, "github_access_lost")
    assert reason(world.submit("alice", chosen)) == (409, "github_access_lost")
    body = {"repository_id": chosen}
    attach = world.call("alice", "PUT", f"/tasks/{empty}/repository", json=body)
    assert reason(attach) == (409, "github_access_lost")
    assert world.ok("alice", "GET", "/tasks")["total"] == 2
    world.ok("alice", "GET", f"/repositories/{chosen}")
    for step in ("repository/inspect", "repository/index", "plan"):
        answer = world.call("alice", "POST", f"/tasks/{existing}/{step}")
        assert reason(answer) == (409, "github_access_lost"), step
    assert world.plans == []


def test_a_suspended_installation_is_counted_separately(world: GitHubWorld) -> None:
    world.connect("alice")
    world.github.suspended.add(ACME)
    listed = world.ok("alice", "GET", "/github/repositories")
    assert (listed["installations"], listed["suspended_installations"]) == (1, 1)


def test_a_deleted_branch_is_noticed_when_submitting(world: GitHubWorld) -> None:
    world.connect("alice")
    chosen = world.pick("alice", branch="feature/x").json()["id"]
    del world.github.repositories[SHOP]["branches"]["feature/x"]
    assert reason(world.submit("alice", chosen)) == (409, "github_branch_not_found")


def test_a_renamed_repository_keeps_working(world: GitHubWorld) -> None:
    world.connect("alice")
    chosen = world.pick("alice").json()["id"]
    world.github.repositories[SHOP]["name"] = "store"
    assert world.submit("alice", chosen).status_code == 201


def test_revoking_the_authorization_on_github_asks_to_reconnect(
    world: GitHubWorld,
) -> None:
    world.connect("alice")
    chosen = world.pick("alice").json()["id"]
    world.github.access.clear()
    assert reason(world.submit("alice", chosen)) == (409, "github_reconnect")
    status = world.ok("alice", "GET", "/github/status")
    assert (status["state"], status["login"]) == ("revoked", "alice-gh")
    assert world.sql(
        "SELECT access_token, refresh_token FROM github_connections"
    )[0][:] == (None, None)
    world.connect("alice")
    assert world.submit("alice", chosen).status_code == 201


@pytest.mark.parametrize(("switch", "code"), [("down", 503), ("limited", 429)])
def test_a_github_outage_neither_submits_nor_disconnects(
    world: GitHubWorld, switch: str, code: int
) -> None:
    world.connect("alice")
    chosen = world.pick("alice").json()["id"]
    setattr(world.github, switch, True)
    assert world.submit("alice", chosen).status_code == code
    assert world.call("alice", "GET", "/github/repositories").status_code == code
    assert world.ok("alice", "GET", "/tasks")["total"] == 0
    assert world.ok("alice", "GET", "/github/status")["state"] == "connected"


# --- Expiring tokens -----------------------------------------------------------


def test_an_expired_token_is_refreshed_once_for_parallel_requests(
    world: GitHubWorld,
) -> None:
    world.connect("alice")
    world.expire()
    world.github.refresh_delay = 0.3
    user, results = world.id("alice"), []

    def load() -> None:
        results.append(len(world.service.repositories(user).items))

    threads = [Thread(target=load) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == [3] * 5
    assert world.github.refresh_count == 1


def test_a_refused_refresh_token_asks_to_reconnect(world: GitHubWorld) -> None:
    world.connect("alice")
    world.expire()
    world.github.refreshes.clear()
    assert reason(world.call("alice", "GET", "/github/repositories")) == (
        409,
        "github_reconnect",
    )
    assert world.ok("alice", "GET", "/github/status")["state"] == "revoked"


def test_an_outage_during_a_refresh_can_be_retried(world: GitHubWorld) -> None:
    world.connect("alice")
    world.expire()
    world.github.down = True
    assert world.call("alice", "GET", "/github/repositories").status_code == 503
    world.github.down = False
    assert len(world.names("alice")) == 3


def test_a_disconnection_during_a_refresh_stays(world: GitHubWorld) -> None:
    world.connect("alice")
    world.expire()
    refresh = world.service.client.refresh

    def disconnect_first(token: str) -> Any:
        tokens = refresh(token)
        world.service.disconnect(world.id("alice"))
        return tokens

    world.service.client.refresh = disconnect_first  # type: ignore[method-assign]
    assert reason(world.call("alice", "GET", "/github/repositories")) == (
        409,
        "github_not_connected",
    )
    assert world.sql("SELECT COUNT(*) FROM github_connections")[0][0] == 0


def test_tokens_that_never_expire_are_accepted(world: GitHubWorld) -> None:
    world.github.expires_in = None
    world.connect("alice")
    assert len(world.names("alice")) == 3
    assert world.github.refresh_count == 0


def test_a_replaced_encryption_key_asks_to_reconnect(world: GitHubWorld) -> None:
    world.connect("alice")
    world.settings.credential_key = SecretStr(base64.b64encode(b"n" * 32).decode())
    assert reason(world.call("alice", "GET", "/github/repositories")) == (
        409,
        "github_reconnect",
    )


# --- Disconnecting -------------------------------------------------------------


@pytest.mark.parametrize("down", [False, True])
def test_disconnecting_deletes_the_tokens_and_keeps_the_snapshots(
    world: GitHubWorld, down: bool
) -> None:
    world.connect("alice")
    chosen = world.pick("alice").json()["id"]
    world.github.down = down
    assert world.call("alice", "DELETE", "/github/connection").status_code == 204
    world.github.down = False
    assert len(world.github.revoked_grants) == (0 if down else 1)
    assert world.sql("SELECT COUNT(*) FROM github_connections")[0][0] == 0
    assert world.ok("alice", "GET", "/github/status")["state"] == "disconnected"
    world.ok("alice", "GET", f"/repositories/{chosen}")
    assert reason(world.submit("alice", chosen)) == (409, "github_not_connected")
    assert world.call("alice", "GET", "/github/repositories").status_code == 409
    assert world.call("alice", "DELETE", "/github/connection").status_code == 204
    assert len(world.audit("github.connected")) == len(world.audit("github.disconnected")) == 1


# --- Existing repositories -----------------------------------------------------


def test_zip_and_public_repositories_need_no_connection(world: GitHubWorld) -> None:
    archive = world.repository("alice").json()
    assert archive["github_repository_id"] is None and archive["visibility"] is None
    intake = repository_routes.get_repository_intake_service()
    intake.github.resolve_and_download = lambda *_: (  # type: ignore[method-assign]
        "main", "d" * 40, world_archive(),
    )  # fmt: skip
    body = {"repository": "octo/site"}
    public = world.ok("alice", "POST", "/repositories/github", json=body)
    for item in (archive, public):
        assert world.submit("alice", item["id"]).status_code == 201
        assert world.submit("bob", item["id"]).status_code == 404
    assert world.github.calls == []
    assert world.submit("alice", "0" * 32).status_code == 404
    assert world.ok("alice", "GET", "/tasks")["total"] == 2
    plain = world.call("alice", "POST", "/tasks", json={"description": "Only text"})
    assert plain.json()["repository_id"] is None


def world_archive() -> bytes:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as target:
        target.writestr("root/a.py", "A = 1\n")
    return archive.getvalue()


def test_a_snapshot_cannot_change_its_source(world: GitHubWorld) -> None:
    world.connect("alice")
    world.pick("alice")
    for column in ("github_installation_id", "github_repository_id"):
        with pytest.raises(sqlite3.IntegrityError):
            world.sql(f"UPDATE repositories SET {column} = 5")


# --- Credentials ---------------------------------------------------------------


def test_the_download_address_never_gets_the_token() -> None:
    sent: list[Request] = []

    class Opener:
        def open(self, request: Request, timeout: float) -> Any:
            sent.append(request)
            raise OSError

    client = GitHubPublicClient(token="ghs_secret")
    client._opener = Opener()  # type: ignore[assignment]
    with pytest.raises(GitHubIntakeError):
        client.download("a", "b", "c" * 40, 10)
    assert sent[0].get_header("Authorization") == "Bearer ghs_secret"
    followed = GitHubRedirectHandler().redirect_request(
        sent[0], io.BytesIO(), 302, "Found", {}, "https://codeload.github.com/a/b/zip"
    )
    assert followed is not None and followed.get_header("Authorization") is None


def test_encrypted_values_are_bound_to_their_owner_and_use() -> None:
    cipher = CredentialCipher(SecretStr(KEY))
    sealed = cipher.encrypt("value", "access:alice")
    assert cipher.decrypt(sealed, "access:alice") == "value"
    assert cipher.encrypt("value", "access:alice") != sealed
    for damaged, purpose in (
        (sealed, "access:bob"),
        (sealed, "refresh:alice"),
        (sealed[:-1] + bytes([sealed[-1] ^ 1]), "access:alice"),
        (b"", "access:alice"),
    ):
        with pytest.raises(CredentialError):
            cipher.decrypt(damaged, purpose)
    for bad in ("", "short", "!" * 44):
        with pytest.raises(CredentialKeyError):
            CredentialCipher(SecretStr(bad))


def test_settings_do_not_show_secrets() -> None:
    settings = Settings(
        _env_file=None, github_app_client_secret=CLIENT_SECRET, credential_key=KEY
    )
    assert CLIENT_SECRET not in repr(settings) and KEY not in repr(settings)
