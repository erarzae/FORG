"""Verifies WorkOS AuthKit access tokens."""

import logging
from threading import Lock
import time
from urllib.parse import urlsplit

import httpx
import jwt

logger = logging.getLogger(__name__)

DISCOVERY_URL = (
    "https://api.workos.com/user_management/{client_id}/.well-known/openid-configuration"
)
_MAX_TOKEN_LENGTH = 16 * 1024


class InvalidTokenError(ValueError):
    """The token does not prove who is calling."""


class VerificationUnavailableError(RuntimeError):
    """WorkOS's signing keys could not be loaded, so no token can be checked."""


def _belongs_to_a_person(claims: dict) -> bool:
    """Tell a person's session from agent and widget tokens, which share its key.

    AuthKit's own library applies the same rules to its session cookie.
    """
    return (
        claims["sub"].startswith("user_")
        and isinstance(claims.get("sid"), str)
        and isinstance(claims.get("auth_time"), (int, float))
        and claims.get("sub_profile", "user") == "user"
        and "sub_type" not in claims
    )


class WorkOSTokenVerifier:
    """Checks a token's signature, times, issuer, and application.

    The issuer comes from WorkOS's discovery document. It names the environment's
    default application, which can differ from ``client_id``, so it cannot be built
    from ``client_id``.
    """

    KEYS_MAX_AGE_SECONDS = 3_600
    # Limits how often callers sending unknown key IDs can make FORG contact WorkOS.
    REFRESH_INTERVAL_SECONDS = 10
    LEEWAY_SECONDS = 30

    def __init__(
        self, client_id: str, transport: httpx.BaseTransport | None = None
    ) -> None:
        self._client_id = client_id
        self._transport = transport
        self._lock = Lock()
        self._issuer: str | None = None
        self._keys: dict[str, jwt.PyJWK] = {}
        self._loaded_at = float("-inf")
        self._attempted_at = float("-inf")

    def verify(self, token: str) -> str:
        """Return the WorkOS user ID that the token was issued to."""
        try:
            if len(token) > _MAX_TOKEN_LENGTH:
                raise jwt.DecodeError("too long")
            key, issuer = self._key(jwt.get_unverified_header(token).get("kid"))
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                issuer=issuer,
                leeway=self.LEEWAY_SECONDS,
                # AuthKit tokens have no audience by default; client_id is checked below.
                options={
                    "require": ["exp", "iat", "iss", "sub"],
                    "verify_aud": False,
                },
            )
            if claims.get("client_id") != self._client_id:
                raise jwt.InvalidTokenError("another application")
            if not _belongs_to_a_person(claims):
                raise jwt.InvalidTokenError("not a user")
        except jwt.PyJWTError as error:
            # The type says which check failed without logging any of the token.
            logger.warning("Rejected an access token: %s", type(error).__name__)
            raise InvalidTokenError("The access token is not valid.") from None
        return claims["sub"]

    def _key(self, key_id: object) -> tuple[jwt.PyJWK, str]:
        with self._lock:
            now = time.monotonic()
            stale = now - self._loaded_at > self.KEYS_MAX_AGE_SECONDS
            if (stale or key_id not in self._keys) and (
                now - self._attempted_at >= self.REFRESH_INTERVAL_SECONDS
            ):
                self._attempted_at = now
                self._refresh(now)
            if self._issuer is None:
                raise VerificationUnavailableError
            if not isinstance(key_id, str) or key_id not in self._keys:
                raise jwt.InvalidKeyError("unknown key")
            return self._keys[key_id], self._issuer

    def _refresh(self, now: float) -> None:
        """Load the issuer and keys, keeping the previous ones if that fails."""
        try:
            with httpx.Client(transport=self._transport, timeout=5) as client:
                document = self._get(
                    client, DISCOVERY_URL.format(client_id=self._client_id)
                )
                issuer = document["issuer"]
                if urlsplit(issuer).scheme != "https":
                    raise ValueError("unsafe issuer")
                key_set = jwt.PyJWKSet.from_dict(
                    self._get(client, document["jwks_uri"])
                )
            keys = {key.key_id: key for key in key_set.keys if key.key_id}
            if not keys:
                raise ValueError("no keys")
        except (httpx.HTTPError, httpx.InvalidURL, jwt.PyJWTError, KeyError,
                TypeError, ValueError, AttributeError) as error:
            logger.warning("Could not load WorkOS keys: %s", type(error).__name__)
            return
        self._issuer, self._keys, self._loaded_at = issuer, keys, now

    @staticmethod
    def _get(client: httpx.Client, url: str) -> dict:
        if urlsplit(url).scheme != "https":
            raise ValueError("unsafe URL")
        response = client.get(url, headers={"Accept": "application/json"})
        response.raise_for_status()
        return response.json()
