"""Connects FORG accounts to GitHub and decides which repositories they may use.

A repository is used only if all three hold, checked with GitHub each time: the user can
see the installation, the installation includes the repository, and the user can read it.
Installation and repository IDs from the browser only say what to check.
"""

import base64
from collections.abc import Callable
from hashlib import sha256
import logging
import secrets
import time
from typing import Literal, TypeVar

from pydantic import BaseModel

from forg_api.core.config import Settings
from forg_api.github_app.client import (
    GitHubAppClient,
    GitHubRefusedError,
    GitHubUnauthorizedError,
    RemoteRepository,
    UserTokens,
)
from forg_api.github_app.credentials import (
    CredentialCipher,
    CredentialError,
    CredentialKeyError,
)
from forg_api.repositories.github import GitHubIntakeError, GitHubPublicClient
from forg_api.repositories.models import GitHubOrigin, RepositoryRecord
from forg_api.repositories.service import RepositoryIntakeService
from forg_api.storage.database import Database
from forg_api.storage.github_repository import GitHubConnection, GitHubConnectionRepository
from forg_api.storage.user_repository import UserRepository

logger = logging.getLogger(__name__)
T = TypeVar("T")

AUTHORIZATION_SECONDS = 600
# Refresh a little early, so that a token does not expire during a request.
EARLY_SECONDS = 120
REFRESH_SECONDS = 30
LISTED_REPOSITORIES = 1_000

# These codes tell the web app what the user can do about it.
NOT_CONFIGURED = "github_not_configured"
NOT_CONNECTED = "github_not_connected"
RECONNECT = "github_reconnect"
ACCESS_LOST = "github_access_lost"
WRONG_ACCOUNT = "github_account_mismatch"
# Answers that say the user has no access, unlike those that say nothing about it.
REFUSED = frozenset({NOT_CONNECTED, RECONNECT, ACCESS_LOST, WRONG_ACCOUNT})


def _reconnect() -> GitHubIntakeError:
    return GitHubIntakeError(
        RECONNECT, "Your GitHub connection has ended. Reconnect GitHub to continue.", 409
    )


def _access_lost() -> GitHubIntakeError:
    return GitHubIntakeError(
        ACCESS_LOST,
        "FORG cannot access this repository on GitHub. Give the FORG App access to it, "
        "or choose another repository.",
        409,
    )


def _wrong_account() -> GitHubIntakeError:
    return GitHubIntakeError(
        WRONG_ACCOUNT,
        "This is another GitHub account than the one you use to sign in to FORG. Connect "
        "with the account you sign in with.",
        409,
    )


class GitHubStatus(BaseModel):
    state: Literal["not_configured", "disconnected", "connected", "revoked"]
    login: str | None = None
    # Where the user chooses which repositories the App may read.
    install_url: str | None = None
    message: str


class GitHubRepository(BaseModel):
    installation_id: int
    github_repository_id: int
    owner: str
    name: str
    visibility: Literal["public", "private", "internal"]
    default_branch: str | None
    updated_at: str | None
    archived: bool


class GitHubRepositoryList(BaseModel):
    items: list[GitHubRepository]
    installations: int
    suspended_installations: int
    # More exist than FORG lists.
    truncated: bool


class GitHubBranches(BaseModel):
    items: list[str]
    default_branch: str | None
    truncated: bool


class Authorization(BaseModel):
    authorize_url: str


class ConnectionResult(BaseModel):
    login: str
    # The next step, if the App is not installed anywhere yet.
    install_url: str | None


class GitHubAppService:
    def __init__(
        self,
        settings: Settings,
        database: Database,
        client: GitHubAppClient | None = None,
        source_client: Callable[[str], GitHubPublicClient] | None = None,
    ) -> None:
        self.settings = settings
        self.connections = GitHubConnectionRepository(database)
        self.users = UserRepository(database)
        self.client = client or GitHubAppClient(settings)
        self._source_client = source_client or (
            lambda token: GitHubPublicClient(timeout_seconds=60, token=token)
        )

    # Connecting

    @property
    def install_url(self) -> str:
        return (
            f"https://github.com/apps/{self.settings.github_app_slug}/installations/new"
        )

    def status(self, user_id: str) -> GitHubStatus:
        """Report what is stored. Asking GitHub is left to the actions that need it."""
        problem = self._configuration_problem()
        if problem:
            return GitHubStatus(state="not_configured", message=problem)
        connection = self.connections.get(user_id)
        if connection is None:
            return GitHubStatus(
                state="disconnected", message="Connect GitHub to choose a repository."
            )
        if connection.state != "connected":
            return GitHubStatus(
                state="revoked", login=connection.github_login, message=str(_reconnect())
            )
        return GitHubStatus(
            state="connected",
            login=connection.github_login,
            install_url=self.install_url,
            message=f"Connected as {connection.github_login}.",
        )

    def authorize(self, user_id: str) -> Authorization:
        cipher = self._cipher()
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(sha256(verifier.encode()).digest())
        state_hash = sha256(state.encode()).hexdigest()
        self.connections.begin(
            state_hash,
            user_id,
            cipher.encrypt(verifier, f"verifier:{user_id}:{state_hash}"),
            time.time() + AUTHORIZATION_SECONDS,
        )
        return Authorization(
            authorize_url=self.client.authorize_url(
                state, challenge.rstrip(b"=").decode()
            )
        )

    def complete(self, user_id: str, code: str, state: str) -> ConnectionResult:
        cipher = self._cipher()
        refused = GitHubIntakeError(
            "github_authorization_refused",
            "This GitHub authorization is not valid or has expired. Connect again.",
            400,
        )
        state_hash = sha256(state.encode()).hexdigest()
        sealed = self.connections.finish(state_hash, user_id)
        if sealed is None:
            raise refused
        try:
            verifier = cipher.decrypt(sealed, f"verifier:{user_id}:{state_hash}")
            tokens = self.client.exchange_code(code, verifier)
            github_user_id, login = self.client.account(tokens.access)
        except (CredentialError, GitHubUnauthorizedError) as error:
            raise refused from error
        if not self._is_own_account(user_id, github_user_id):
            try:
                self.client.revoke(tokens.access)
            except GitHubIntakeError as error:
                logger.warning(
                    "GitHub did not end an authorization (%s).", type(error).__name__
                )
            raise _wrong_account()
        self.connections.connect(
            user_id, github_user_id, login, *self._sealed(user_id, tokens)
        )
        try:
            installed = bool(self.client.installations(tokens.access))
        except GitHubIntakeError:
            installed = True  # Unknown. The repository list reports the problem.
        return ConnectionResult(
            login=login, install_url=None if installed else self.install_url
        )

    def disconnect(self, user_id: str) -> None:
        """Delete the stored tokens, and ask GitHub to end them as well."""
        held = self.connections.disconnect(user_id)
        if held is None or held.access_token is None:
            return
        try:
            self.client.revoke(
                self._cipher().decrypt(held.access_token, f"access:{user_id}")
            )
        except (CredentialError, GitHubIntakeError) as error:
            # Already deleted here, and an access token ends by itself within 8 hours.
            logger.warning("GitHub did not end an authorization (%s).", type(error).__name__)

    # Repositories

    def repositories(self, user_id: str, search: str = "") -> GitHubRepositoryList:
        def load(token: str) -> GitHubRepositoryList:
            installations = self.client.installations(token)
            active = [item for item in installations if not item.get("suspended_at")]
            found: dict[int, GitHubRepository] = {}
            truncated = False
            for installation in active:
                room = LISTED_REPOSITORIES - len(found)
                if room <= 0:
                    truncated = True
                    break
                try:
                    items, more = self.client.repositories(
                        token, installation["id"], -(-room // 100)
                    )
                except GitHubRefusedError:
                    continue  # Removed since the installations were listed.
                truncated = truncated or more
                for item in items:
                    found.setdefault(item.id, self._view(installation["id"], item))
            words = search.lower().split()
            items = [
                item
                for item in found.values()
                if all(word in f"{item.owner}/{item.name}".lower() for word in words)
            ]
            items.sort(key=lambda item: item.updated_at or "", reverse=True)
            return GitHubRepositoryList(
                items=items,
                installations=len(active),
                suspended_installations=len(installations) - len(active),
                truncated=truncated,
            )

        return self._as_user(user_id, load)

    def repository(
        self, user_id: str, installation_id: int, repository_id: int
    ) -> GitHubRepository:
        return self._as_user(
            user_id,
            lambda token: self._view(
                installation_id, self._verify(token, installation_id, repository_id)[1]
            ),
        )

    def branches(
        self, user_id: str, installation_id: int, repository_id: int
    ) -> GitHubBranches:
        def load(token: str) -> GitHubBranches:
            _, repository = self._verify(token, installation_id, repository_id)
            items, truncated = self.client.branches(
                token, repository.owner, repository.name
            )
            return GitHubBranches(
                items=items,
                default_branch=repository.default_branch,
                truncated=truncated,
            )

        return self._as_user(user_id, load)

    def select(
        self,
        user_id: str,
        installation_id: int,
        repository_id: int,
        branch: str | None,
        intake: RepositoryIntakeService,
        before_download: Callable[[], None],
    ) -> RepositoryRecord:
        """Save a snapshot of the branch, or return the one FORG already has of it."""
        source_token, repository = self._as_user(
            user_id, lambda token: self._verify(token, installation_id, repository_id)
        )
        return intake.register_github_app(
            self._source_client(source_token),
            repository.owner,
            repository.name,
            branch or repository.default_branch,
            origin=GitHubOrigin(
                installation_id=installation_id,
                repository_id=repository_id,
                visibility=repository.visibility,
            ),
            owner_id=user_id,
            before_download=before_download,
        )

    def verify_current_access(self, user_id: str, record: RepositoryRecord) -> None:
        """Refuse a snapshot from the App whose source the user can no longer read."""
        installation_id = record.github_installation_id
        repository_id = record.github_repository_id
        if installation_id is None or repository_id is None:
            return

        def check(token: str) -> None:
            _, repository = self._verify(token, installation_id, repository_id)
            branch = record.selected_branch or ""
            if not self.client.has_branch(
                token, repository.owner, repository.name, branch
            ):
                raise GitHubIntakeError(
                    "github_branch_not_found",
                    f"The branch “{branch}” no longer exists on GitHub. Choose another.",
                    409,
                )

        self._as_user(user_id, check)

    def require_access(self, user_id: str, record: RepositoryRecord) -> None:
        """Before code runs: the snapshot is from the App, and the user can still read it.

        Unlike ``verify_current_access``, a snapshot of any other origin is refused. The
        branch may be gone by now, because the approval is for one commit of it.
        """
        installation_id = record.github_installation_id
        repository_id = record.github_repository_id
        if installation_id is None or repository_id is None:
            raise _access_lost()
        self._as_user(
            user_id, lambda token: self._verify(token, installation_id, repository_id)
        )

    # Checks and credentials

    def _is_own_account(self, user_id: str, github_user_id: str) -> bool:
        """Whether this is the GitHub account that signs in to the FORG account."""
        user = self.users.get(user_id)
        return user is not None and user.github_user_id == github_user_id

    def _verify(
        self, token: str, installation_id: int, repository_id: int
    ) -> tuple[str, RemoteRepository]:
        """Return a read-only token for this repository alone, and the user's view of it."""
        installation = next(
            (
                item
                for item in self.client.installations(token)
                if item.get("id") == installation_id and not item.get("suspended_at")
            ),
            None,
        )
        if installation is None:
            raise _access_lost()
        try:
            source_token, included = self.client.installation_token(
                installation_id, repository_id
            )
            seen = self.client.repository(token, included.owner, included.name)
        except GitHubRefusedError as error:
            raise _access_lost() from error
        if seen.id != repository_id:
            raise _access_lost()
        return source_token, seen

    @staticmethod
    def _view(installation_id: int, item: RemoteRepository) -> GitHubRepository:
        return GitHubRepository(
            installation_id=installation_id,
            github_repository_id=item.id,
            owner=item.owner,
            name=item.name,
            visibility=item.visibility,  # type: ignore[arg-type]
            default_branch=item.default_branch,
            updated_at=item.updated_at,
            archived=item.archived,
        )

    def _as_user(self, user_id: str, action: Callable[[str], T]) -> T:
        connection = self._current(user_id)
        try:
            token = self._cipher().decrypt(
                connection.access_token or b"", f"access:{user_id}"
            )
            return action(token)
        except (CredentialError, GitHubUnauthorizedError) as error:
            self.connections.mark_revoked(connection)
            raise _reconnect() from error

    def _current(self, user_id: str) -> GitHubConnection:
        """Return the connection with a token that has not expired."""
        cipher = self._cipher()
        deadline = time.monotonic() + REFRESH_SECONDS
        while True:
            held = self.connections.get(user_id)
            if held is None:
                raise GitHubIntakeError(
                    NOT_CONNECTED, "Connect GitHub to use this repository.", 409
                )
            if held.state != "connected":
                raise _reconnect()
            if not self._is_own_account(user_id, held.github_user_id):
                raise _wrong_account()
            if (
                held.access_expires_at is None
                or held.access_expires_at > time.time() + EARLY_SECONDS
            ):
                return held
            if self.connections.claim_refresh(held, REFRESH_SECONDS):
                self._refresh(cipher, held)
            elif time.monotonic() >= deadline:
                raise GitHubIntakeError(
                    "github_busy", "GitHub access is being renewed. Try again.", 503
                )
            else:
                time.sleep(0.2)  # Another request is renewing it.

    def _refresh(self, cipher: CredentialCipher, held: GitHubConnection) -> None:
        try:
            if held.refresh_token is None:
                raise GitHubUnauthorizedError
            tokens = self.client.refresh(
                cipher.decrypt(held.refresh_token, f"refresh:{held.user_id}")
            )
        except (CredentialError, GitHubUnauthorizedError) as error:
            self.connections.mark_revoked(held)
            raise _reconnect() from error
        except Exception:
            self.connections.release_refresh(held)
            raise
        # Changes nothing if the user disconnected or reconnected in the meantime.
        self.connections.replace_tokens(held, *self._sealed(held.user_id, tokens))

    def _sealed(
        self, user_id: str, tokens: UserTokens
    ) -> tuple[bytes, float | None, bytes | None, float | None]:
        cipher = self._cipher()
        return (
            cipher.encrypt(tokens.access, f"access:{user_id}"),
            tokens.access_expires_at,
            cipher.encrypt(tokens.refresh, f"refresh:{user_id}")
            if tokens.refresh
            else None,
            tokens.refresh_expires_at,
        )

    def _configuration_problem(self) -> str | None:
        missing = self.settings.missing_github_app_settings
        if missing:
            return f"GitHub is not configured. Set {', '.join(missing)} on the backend."
        try:
            CredentialCipher(self.settings.credential_key)  # type: ignore[arg-type]
        except CredentialKeyError as error:
            return f"GitHub is not configured. {error}"
        return None

    def _cipher(self) -> CredentialCipher:
        problem = self._configuration_problem()
        if problem:
            raise GitHubIntakeError(NOT_CONFIGURED, problem, 503)
        return CredentialCipher(self.settings.credential_key)  # type: ignore[arg-type]
