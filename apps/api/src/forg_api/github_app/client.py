"""The GitHub endpoints that the App uses. Tokens only ever leave in a header or body."""

from dataclasses import dataclass, field
from pathlib import Path
import re
import time
from typing import Any
from urllib.parse import quote, urlencode

import httpx
import jwt

from forg_api.core.config import Settings
from forg_api.repositories.github import GitHubIntakeError, GitHubRateLimitError

API = "https://api.github.com"
WEB = "https://github.com"
PAGE = 100
# Everything FORG may do with a repository. GitHub refuses it if the App has less.
READ_ONLY = {"contents": "read", "metadata": "read"}
_OWNER = re.compile(r"[A-Za-z0-9_-]{1,100}")
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,100}")


class GitHubUnauthorizedError(GitHubIntakeError):
    """GitHub no longer accepts the token."""

    def __init__(self) -> None:
        super().__init__("github_unauthorized", "GitHub refused the credentials.", 502)


class GitHubRefusedError(GitHubIntakeError):
    """Not found, or not allowed. GitHub often does not say which."""

    def __init__(self) -> None:
        super().__init__("github_refused", "GitHub refused the request.", 502)


@dataclass(frozen=True)
class UserTokens:
    access: str = field(repr=False)
    access_expires_at: float | None
    refresh: str | None = field(repr=False)
    refresh_expires_at: float | None


@dataclass(frozen=True)
class RemoteRepository:
    id: int
    owner: str
    name: str
    visibility: str
    default_branch: str | None
    updated_at: str | None
    archived: bool


def _invalid() -> GitHubIntakeError:
    return GitHubIntakeError(
        "github_invalid_response", "GitHub returned an invalid response.", 502
    )


def parse_repository(item: Any) -> RemoteRepository:
    try:
        owner, name, number = item["owner"]["login"], item["name"], item["id"]
        private = item["private"]
        if (
            type(number) is not int
            or type(private) is not bool
            or not _OWNER.fullmatch(owner)
            or not _NAME.fullmatch(name)
            or name in {".", ".."}
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError) as error:
        raise _invalid() from error
    visibility = item.get("visibility")
    if private and visibility not in {"private", "internal"}:
        visibility = "private"
    branch = item.get("default_branch")
    updated = item.get("pushed_at") or item.get("updated_at")
    return RemoteRepository(
        id=number,
        owner=owner,
        name=name,
        visibility=visibility if private else "public",
        default_branch=branch if isinstance(branch, str) and branch else None,
        updated_at=updated if isinstance(updated, str) else None,
        archived=item.get("archived") is True,
    )


class GitHubAppClient:
    def __init__(
        self, settings: Settings, transport: httpx.BaseTransport | None = None
    ) -> None:
        self._settings = settings
        self._transport = transport

    # Signing the user in to the App

    def authorize_url(self, state: str, challenge: str) -> str:
        return f"{WEB}/login/oauth/authorize?" + urlencode(
            {
                "client_id": self._settings.github_app_client_id,
                "redirect_uri": self.redirect_uri,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )

    @property
    def redirect_uri(self) -> str:
        return f"{self._settings.web_origin.rstrip('/')}/github/callback"

    def exchange_code(self, code: str, verifier: str) -> UserTokens:
        return self._tokens(
            {"code": code, "code_verifier": verifier, "redirect_uri": self.redirect_uri}
        )

    def refresh(self, refresh_token: str) -> UserTokens:
        return self._tokens(
            {"grant_type": "refresh_token", "refresh_token": refresh_token}
        )

    def revoke(self, access_token: str) -> None:
        """End the authorization, which also ends every token that came from it."""
        self._call(
            "DELETE",
            f"{API}/applications/{quote(self._client_id, safe='')}/grant",
            auth=(self._client_id, self._client_secret),
            json={"access_token": access_token},
        )

    # As the user: GitHub only shows what both the user and the App can access

    def account(self, token: str) -> tuple[str, str]:
        user = self._call("GET", f"{API}/user", token=token)
        if not isinstance(user, dict) or type(user.get("id")) is not int:
            raise _invalid()
        return str(user["id"]), str(user.get("login") or "")

    def installations(self, token: str) -> list[dict[str, Any]]:
        return self._pages(f"{API}/user/installations", "installations", token, 3)[0]

    def repositories(
        self, token: str, installation_id: int, pages: int
    ) -> tuple[list[RemoteRepository], bool]:
        items, more = self._pages(
            f"{API}/user/installations/{int(installation_id)}/repositories",
            "repositories",
            token,
            pages,
        )
        return [parse_repository(item) for item in items], more

    def repository(self, token: str, owner: str, name: str) -> RemoteRepository:
        return parse_repository(
            self._call("GET", f"{API}/repos/{owner}/{name}", token=token)
        )

    def branches(self, token: str, owner: str, name: str) -> tuple[list[str], bool]:
        items, more = self._pages(f"{API}/repos/{owner}/{name}/branches", None, token, 5)
        try:
            return [str(item["name"]) for item in items], more
        except (KeyError, TypeError) as error:
            raise _invalid() from error

    def has_branch(self, token: str, owner: str, name: str, branch: str) -> bool:
        try:
            self._call(
                "GET",
                f"{API}/repos/{owner}/{name}/branches/{quote(branch, safe='')}",
                token=token,
            )
        except GitHubRefusedError:
            return False
        return True

    # As the App

    def installation_token(
        self, installation_id: int, repository_id: int
    ) -> tuple[str, RemoteRepository]:
        """Make a token that can only read one repository. It is never stored."""
        try:
            answer = self._call(
                "POST",
                f"{API}/app/installations/{int(installation_id)}/access_tokens",
                token=self._app_token(),
                json={"repository_ids": [repository_id], "permissions": READ_ONLY},
            )
        except GitHubUnauthorizedError as error:
            raise GitHubIntakeError(
                "github_app_misconfigured",
                "GitHub refused FORG's App credentials. Check the backend settings.",
                503,
            ) from error
        try:
            token, repositories = answer["token"], answer["repositories"]
            if not isinstance(token, str) or not token or len(repositories) != 1:
                raise ValueError
        except (KeyError, TypeError, ValueError) as error:
            raise _invalid() from error
        repository = parse_repository(repositories[0])
        if repository.id != repository_id:
            raise _invalid()
        return token, repository

    def _app_token(self) -> str:
        try:
            key = Path(self._settings.github_app_private_key_path or "").read_bytes()
            now = int(time.time())
            # A minute in the past allows for clocks that differ.
            claims = {"iat": now - 60, "exp": now + 540, "iss": self._client_id}
            return jwt.encode(claims, key, algorithm="RS256")
        except (OSError, ValueError, TypeError, jwt.PyJWTError) as error:
            raise GitHubIntakeError(
                "github_app_misconfigured",
                "The GitHub App's private key cannot be read. Check the backend settings.",
                503,
            ) from error

    # Requests

    @property
    def _client_id(self) -> str:
        return self._settings.github_app_client_id or ""

    @property
    def _client_secret(self) -> str:
        secret = self._settings.github_app_client_secret
        return secret.get_secret_value() if secret else ""

    def _tokens(self, form: dict[str, str]) -> UserTokens:
        answer = self._call(
            "POST",
            f"{WEB}/login/oauth/access_token",
            data={
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                **form,
            },
        )
        if not isinstance(answer, dict):
            raise _invalid()
        # GitHub reports a refused code or refresh token with HTTP 200.
        error = answer.get("error")
        if error in {"bad_verification_code", "bad_refresh_token", "unverified_user_email"}:
            raise GitHubUnauthorizedError
        access, refresh = answer.get("access_token"), answer.get("refresh_token")
        if error or not isinstance(access, str) or not access:
            raise GitHubIntakeError(
                "github_app_misconfigured",
                "GitHub refused FORG's App credentials. Check the backend settings.",
                503,
            )
        now = time.time()

        def expiry(name: str) -> float | None:
            seconds = answer.get(name)
            return now + seconds if isinstance(seconds, int) else None

        return UserTokens(
            access=access,
            access_expires_at=expiry("expires_in"),
            refresh=refresh if isinstance(refresh, str) and refresh else None,
            refresh_expires_at=expiry("refresh_token_expires_in"),
        )

    def _pages(
        self, url: str, key: str | None, token: str, maximum: int
    ) -> tuple[list[Any], bool]:
        """Return the items, and whether there were more than ``maximum`` pages."""
        items: list[Any] = []
        for page in range(1, maximum + 1):
            answer = self._call(
                "GET", url, token=token, params={"per_page": PAGE, "page": page}
            )
            if key is not None:
                answer = answer.get(key) if isinstance(answer, dict) else None
            if not isinstance(answer, list):
                raise _invalid()
            items += answer
            if len(answer) < PAGE:
                return items, False
        return items, True

    def _call(
        self, method: str, url: str, *, token: str | None = None, **options: Any
    ) -> Any:
        headers = {
            "Accept": "application/json"
            if url.startswith(WEB)
            else "application/vnd.github+json",
            "User-Agent": "FORG",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        try:
            # Redirects are not followed, so a token cannot reach another address.
            with httpx.Client(transport=self._transport, timeout=15) as client:
                response = client.request(method, url, headers=headers, **options)
        except httpx.HTTPError as error:
            raise GitHubIntakeError(
                "github_network_error", "GitHub could not be reached.", 503
            ) from error
        status = response.status_code
        if status == 401:
            raise GitHubUnauthorizedError
        if status == 429 or (
            status == 403
            and (
                response.headers.get("x-ratelimit-remaining") == "0"
                or "retry-after" in response.headers
            )
        ):
            raise GitHubRateLimitError
        if status in {403, 404, 422}:
            raise GitHubRefusedError
        if not response.is_success:
            raise GitHubIntakeError(
                "github_request_failed", "GitHub could not complete the request.", 502
            )
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as error:
            raise _invalid() from error
