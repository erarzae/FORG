import base64
import json
import logging
import re
import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from pydantic import SecretStr

from forg_api.auth import dependencies
from forg_api.auth.tokens import (
    InvalidTokenError,
    VerificationUnavailableError,
    WorkOSTokenVerifier,
)
from forg_api.core.config import Settings
from forg_api.main import app
from forg_api.storage.database import CURRENT_SCHEMA_VERSION, Database, connection_scope
from forg_api.auth.accounts import AccountService
from forg_api.auth.workos_api import WorkOSManagement

CLIENT = "client_01FORG"
# As in a real environment, the issuer names a different, default application.
ISSUER = "https://api.workos.com/user_management/client_01DEFAULT"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def token(key=KEY, kid="one", algorithm="RS256", drop=(), **changes) -> str:
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "sub": "user_01A",
        "sid": "session_01",
        "client_id": CLIENT,
        "auth_time": now,
        "iat": now,
        "exp": now + 300,
    } | changes
    claims = {name: value for name, value in claims.items() if name not in drop}
    return jwt.encode(claims, key, algorithm=algorithm, headers={"kid": kid})


class FakeWorkOS:
    def __init__(self) -> None:
        self.keys = {"one": KEY}
        self.issuer = ISSUER
        self.jwks_uri = "https://api.workos.com/sso/jwks/client_01DEFAULT"
        self.down = False
        self.requests: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(str(request.url))
        if self.down:
            raise httpx.ConnectError("down")
        if request.url.path.endswith("openid-configuration"):
            return httpx.Response(
                200, json={"issuer": self.issuer, "jwks_uri": self.jwks_uri}
            )
        return httpx.Response(
            200,
            json={
                "keys": [
                    json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
                    | {"kid": kid, "alg": "RS256", "use": "sig"}
                    for kid, key in self.keys.items()
                ]
            },
        )


@pytest.fixture
def workos() -> FakeWorkOS:
    return FakeWorkOS()


@pytest.fixture
def verifier(workos: FakeWorkOS) -> WorkOSTokenVerifier:
    return WorkOSTokenVerifier(CLIENT, httpx.MockTransport(workos))


@pytest.fixture
def client(tmp_path, verifier: WorkOSTokenVerifier) -> TestClient:
    database = Database(str(tmp_path / "forg.db"))
    database.initialize()

    def identities(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/identities"):
            return httpx.Response(200, json={"email": "a@example.com"})
        number = str(sum(request.url.path.encode()))
        identity = {"idp_id": number, "type": "OAuth", "provider": "GithubOAuth"}
        return httpx.Response(200, json=[identity])

    accounts = AccountService(
        Settings(_env_file=None, limit_auth_failures_per_ip=10_000),
        database,
        WorkOSManagement(SecretStr("key"), httpx.MockTransport(identities)),
    )
    # The signed_in fixture restores these.
    app.dependency_overrides.clear()
    app.dependency_overrides[dependencies.get_token_verifier] = lambda: verifier
    app.dependency_overrides[dependencies.get_account_service] = lambda: accounts
    return TestClient(app)


def bearer(value: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {value}"}


def test_valid_token_identifies_one_lasting_user(client: TestClient) -> None:
    first = client.get("/api/v1/me", headers=bearer(token()))
    again = client.get("/api/v1/me", headers=bearer(token(sid="session_02")))
    other = client.get("/api/v1/me", headers=bearer(token(sub="user_01B")))

    assert first.status_code == 200
    assert first.json() == again.json()
    assert first.json()["id"] not in {other.json()["id"], "user_01A"}


def test_identity_is_never_taken_from_the_request(client: TestClient) -> None:
    mine = client.get("/api/v1/me", headers=bearer(token())).json()
    client.get("/api/v1/me", headers=bearer(token(sub="user_01B")))
    claimed = client.get(
        "/api/v1/me?user_id=user_01B",
        headers=bearer(token()) | {"X-User-Id": "user_01B", "X-WorkOS-User": "user_01B"},
    )
    assert claimed.json() == mine


def unsigned() -> str:
    def part(value: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    claims = jwt.decode(token(), options={"verify_signature": False})
    return f"{part({'alg': 'none', 'kid': 'one'})}.{part(claims)}."


def signed_with_public_key() -> str:
    import hashlib
    import hmac

    secret = KEY.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    head = base64.urlsafe_b64encode(b'{"alg":"HS256","kid":"one"}').rstrip(b"=")
    message = head + b"." + token().split(".")[1].encode()
    signature = hmac.new(secret, message, hashlib.sha256).digest()
    return (message + b"." + base64.urlsafe_b64encode(signature).rstrip(b"=")).decode()


NOW = int(time.time())
REJECTED = {
    "expired": lambda: token(iat=NOW - 900, exp=NOW - 600),
    "issued in the future": lambda: token(iat=NOW + 900, exp=NOW + 1200),
    "forged signature": lambda: token(key=OTHER_KEY),
    "unknown key": lambda: token(kid="two"),
    "another issuer": lambda: token(iss="https://evil.example"),
    "issuer guessed from the client ID": lambda: token(
        iss=f"https://api.workos.com/user_management/{CLIENT}"
    ),
    "another application": lambda: token(client_id="client_01OTHER"),
    "no application": lambda: token(drop=["client_id"]),
    "no expiry": lambda: token(drop=["exp"]),
    "no subject": lambda: token(drop=["sub"]),
    "not a user": lambda: token(sub="client_01M2M"),
    "agent": lambda: token(sub_profile="agent"),
    "typed subject": lambda: token(sub_type="widget"),
    "no session": lambda: token(drop=["sid"]),
    "no sign-in time": lambda: token(drop=["auth_time"]),
    "unsigned": unsigned,
    "HMAC with the public key": signed_with_public_key,
    "not a token": lambda: "garbage",
    "oversized": lambda: "a" * 20_000,
}


@pytest.mark.parametrize("make", REJECTED.values(), ids=REJECTED)
def test_invalid_tokens_are_refused(client: TestClient, make, caplog) -> None:
    value = make()
    with caplog.at_level(logging.DEBUG):
        response = client.get("/api/v1/me", headers=bearer(value))

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    if len(value) > 20:
        assert value not in response.text and value not in caplog.text


def every_route() -> list[tuple[str, str]]:
    return [
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        for method in operations
    ]


def test_every_route_needs_a_signed_in_user(client: TestClient) -> None:
    routes = every_route()
    assert len(routes) >= 25
    assert {path for _, path in routes if not path.startswith("/api/v1/")} == set()
    for method, path in routes:
        url = re.sub(r"\{\w+\}", "x", path)
        for headers in ({}, bearer("garbage"), {"Authorization": "Basic eDp5"}):
            response = client.request(method, url, headers=headers)
            assert response.status_code == 401, (method, path)


def test_api_refuses_everyone_until_sign_in_is_configured(client: TestClient) -> None:
    app.dependency_overrides[dependencies.get_token_verifier] = lambda: None
    response = client.get("/api/v1/tasks", headers=bearer(token()))
    assert response.status_code == 503
    assert "WORKOS_CLIENT_ID" in response.json()["detail"]


def test_workos_outage_never_lets_anyone_in(client: TestClient, workos) -> None:
    workos.down = True
    assert client.get("/api/v1/me", headers=bearer(token())).status_code == 503


def test_known_keys_survive_an_outage(verifier, workos, monkeypatch) -> None:
    assert verifier.verify(token()) == "user_01A"
    workos.down = True
    monkeypatch.setattr(verifier, "KEYS_MAX_AGE_SECONDS", -1)
    monkeypatch.setattr(verifier, "REFRESH_INTERVAL_SECONDS", 0)
    assert verifier.verify(token()) == "user_01A"


def test_new_signing_key_is_picked_up(verifier, workos, monkeypatch) -> None:
    verifier.verify(token())
    workos.keys = {"two": OTHER_KEY}
    monkeypatch.setattr(verifier, "REFRESH_INTERVAL_SECONDS", 0)
    assert verifier.verify(token(key=OTHER_KEY, kid="two")) == "user_01A"
    with pytest.raises(InvalidTokenError):
        verifier.verify(token())


def test_unknown_keys_cannot_flood_workos(verifier, workos) -> None:
    verifier.verify(token())
    for number in range(50):
        with pytest.raises(InvalidTokenError):
            verifier.verify(token(kid=f"unknown-{number}"))
    assert len(workos.requests) == 2


@pytest.mark.parametrize("field", ["issuer", "jwks_uri"])
def test_insecure_discovery_is_refused(verifier, workos, field) -> None:
    setattr(workos, field, "http://api.workos.com/x")
    with pytest.raises(VerificationUnavailableError):
        verifier.verify(token())


def test_client_id_setting() -> None:
    def load(value: str) -> str | None:
        return Settings(_env_file=None, WORKOS_CLIENT_ID=value).workos_client_id

    assert load(" client_01ABC ") == "client_01ABC"
    assert load("") is None
    with pytest.raises(ValueError):
        load("client_01/../../other")


def test_version_11_database_gains_users_and_keeps_its_data(tmp_path) -> None:
    database = Database(str(tmp_path / "old.db"))
    database.initialize()
    with connection_scope(database) as connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("DROP TABLE users")
        connection.execute("DELETE FROM schema_migrations WHERE version >= 12")
        connection.execute(
            "INSERT INTO tasks (id, description, status, created_at, updated_at) "
            "VALUES ('t', 'kept', 'queued', '2026-01-01', '2026-01-01')"
        )
    database.initialize()
    database.initialize()
    with connection_scope(database) as connection:
        assert connection.execute("SELECT description FROM tasks").fetchone()[0] == "kept"
        assert connection.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
        version = connection.execute("SELECT MAX(version) FROM schema_migrations")
        assert version.fetchone()[0] == CURRENT_SCHEMA_VERSION
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
