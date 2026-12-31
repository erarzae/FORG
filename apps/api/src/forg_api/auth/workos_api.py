"""The few WorkOS management calls that FORG makes, all from the backend."""

from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import SecretStr

BASE_URL = "https://api.workos.com/user_management"


class WorkOSUnavailableError(RuntimeError):
    """WorkOS did not give a usable answer. The message never holds its response."""


class GitHubIdentityError(ValueError):
    """The person did not sign in with GitHub, or has another sign-in method as well."""


@dataclass(frozen=True)
class GitHubIdentity:
    user_id: str
    email: str | None


class WorkOSManagement:
    def __init__(
        self, api_key: SecretStr | None, transport: httpx.BaseTransport | None = None
    ) -> None:
        self._api_key = api_key
        self._transport = transport

    def github_identity(self, workos_user_id: str) -> GitHubIdentity:
        """Return the GitHub account that WorkOS verified when the person signed in."""
        path = f"/users/{quote(workos_user_id, safe='')}"
        identities = self._call("GET", f"{path}/identities")
        if isinstance(identities, dict):
            identities = identities.get("data")
        if not isinstance(identities, list):
            raise WorkOSUnavailableError("WorkOS gave an unexpected answer.")
        # Anything else linked to this person could be used to sign in without GitHub.
        if len(identities) != 1 or not isinstance(identities[0], dict):
            raise GitHubIdentityError
        identity = identities[0]
        number = str(identity.get("idp_id", ""))
        if (
            str(identity.get("provider", "")).lower() != "githuboauth"
            or not (number.isascii() and number.isdigit())
            or int(number) == 0
        ):
            raise GitHubIdentityError
        user = self._call("GET", path)
        email = user.get("email") if isinstance(user, dict) else None
        return GitHubIdentity(
            user_id=str(int(number)), email=email if isinstance(email, str) else None
        )

    def revoke_sessions(self, workos_user_id: str) -> int:
        """End every active session and return how many there were."""
        path = f"/users/{quote(workos_user_id, safe='')}/sessions?limit=100"
        revoked: set[str] = set()
        after = ""
        for _ in range(20):
            page = self._call("GET", path + after)
            try:
                active = [
                    item["id"] for item in page["data"] if item.get("status") == "active"
                ]
                cursor = page["list_metadata"]["after"]
            except (KeyError, TypeError, AttributeError) as error:
                raise WorkOSUnavailableError("WorkOS gave an unexpected answer.") from error
            for session_id in active:
                if session_id not in revoked:
                    self._call("POST", "/sessions/revoke", {"session_id": session_id})
                    revoked.add(session_id)
            if not cursor:
                return len(revoked)
            after = f"&after={quote(cursor, safe='')}"
        raise WorkOSUnavailableError("WorkOS reported too many sessions.")

    def _call(self, method: str, path: str, body: dict | None = None) -> Any:
        if self._api_key is None:
            raise WorkOSUnavailableError("WORKOS_API_KEY is not set on the backend.")
        try:
            with httpx.Client(transport=self._transport, timeout=10) as client:
                response = client.request(
                    method,
                    BASE_URL + path,
                    json=body,
                    headers={"Authorization": f"Bearer {self._api_key.get_secret_value()}"},
                )
            response.raise_for_status()
            return response.json() if response.content else None
        except (httpx.HTTPError, ValueError) as error:
            raise WorkOSUnavailableError("WorkOS could not be reached.") from error
