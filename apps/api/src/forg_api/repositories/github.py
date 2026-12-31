import contextvars
import http.client
import io
import json
import re
import socket
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import (
    HTTPHandler,
    HTTPSHandler,
    HTTPRedirectHandler,
    Request,
    build_opener,
)


_TIMEOUT_MESSAGE = "GitHub request exceeded its time limit."
_ACTIVE_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "forg_github_request_deadline", default=None
)


class GitHubIntakeError(ValueError):
    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class GitHubRateLimitError(GitHubIntakeError):
    def __init__(self) -> None:
        super().__init__("github_rate_limited", "GitHub rate limit was reached.", 429)


def _timeout_error() -> GitHubIntakeError:
    return GitHubIntakeError("github_timeout", _TIMEOUT_MESSAGE, 504)


class _DeadlineSocket:
    """Socket proxy that applies an absolute request deadline to every read/write."""

    def __init__(self, sock: socket.socket, deadline: float | None) -> None:
        self._sock = sock
        self._deadline = deadline
        self._io_refs = 0
        self._closed = False
        self._raw_closed = False

    def _arm(self) -> None:
        if self._deadline is None:
            return
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(_TIMEOUT_MESSAGE)
        self._sock.settimeout(remaining)

    def recv_into(self, buffer, nbytes: int = 0, flags: int = 0) -> int:
        self._arm()
        try:
            if nbytes == 0 and flags == 0:
                return self._sock.recv_into(buffer)
            return self._sock.recv_into(buffer, nbytes, flags)
        except TimeoutError:
            if self._deadline is not None and time.monotonic() >= self._deadline:
                raise TimeoutError(_TIMEOUT_MESSAGE) from None
            raise

    def recv(self, bufsize: int, flags: int = 0) -> bytes:
        self._arm()
        try:
            if flags:
                return self._sock.recv(bufsize, flags)
            return self._sock.recv(bufsize)
        except TimeoutError:
            if self._deadline is not None and time.monotonic() >= self._deadline:
                raise TimeoutError(_TIMEOUT_MESSAGE) from None
            raise

    def sendall(self, data, flags: int = 0) -> None:
        self._arm()
        try:
            if flags:
                return self._sock.sendall(data, flags)
            return self._sock.sendall(data)
        except TimeoutError:
            if self._deadline is not None and time.monotonic() >= self._deadline:
                raise TimeoutError(_TIMEOUT_MESSAGE) from None
            raise

    def makefile(
        self,
        mode: str = "r",
        buffering: int | None = None,
        *,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ):
        if not set(mode) <= {"r", "w", "b"}:
            raise ValueError("invalid mode %r" % mode)
        writing = "w" in mode
        reading = "r" in mode or not writing
        if reading and writing:
            rawmode = "rw"
        elif reading:
            rawmode = "r"
        else:
            rawmode = "w"
        raw = socket.SocketIO(self, rawmode)
        self._io_refs += 1
        if buffering is None or buffering < 0:
            buffering = io.DEFAULT_BUFFER_SIZE
        if buffering == 0:
            if "b" not in mode:
                raise ValueError("unbuffered streams must be binary")
            return raw
        if reading and writing:
            buffer = io.BufferedRWPair(raw, raw, buffering)
        elif reading:
            buffer = io.BufferedReader(raw, buffering)
        else:
            buffer = io.BufferedWriter(raw, buffering)
        if "b" in mode:
            return buffer
        return io.TextIOWrapper(buffer, encoding, errors, newline)

    def settimeout(self, value: float | None) -> None:
        if self._raw_closed:
            # The response closes its connection as soon as its last byte has been read.
            return
        if value is not None and self._deadline is not None:
            remaining = self._deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(_TIMEOUT_MESSAGE)
            value = min(value, remaining)
        self._sock.settimeout(value)

    def _close_raw(self) -> None:
        if not self._raw_closed:
            self._raw_closed = True
            self._sock.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._io_refs <= 0:
            self._close_raw()

    def _decref_socketios(self) -> None:
        if self._io_refs > 0:
            self._io_refs -= 1
        if self._closed:
            self._close_raw()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
        return False

    def __getattr__(self, name: str):
        return getattr(self._sock, name)


class _DeadlineConnectionMixin:
    _request_deadline: float | None

    def _init_deadline(self) -> None:
        self._request_deadline = _ACTIVE_DEADLINE.get()

    def _connect_timeout(self):
        if self._request_deadline is None:
            return self.timeout
        remaining = self._request_deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(_TIMEOUT_MESSAGE)
        if isinstance(self.timeout, (int, float)):
            return min(self.timeout, remaining)
        return remaining

    def _check_deadline(self) -> float | None:
        if self._request_deadline is None:
            return None
        remaining = self._request_deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(_TIMEOUT_MESSAGE)
        return remaining


class _DeadlineHTTPConnection(_DeadlineConnectionMixin, http.client.HTTPConnection):
    def __init__(self, *args, **kwargs) -> None:
        self._init_deadline()
        super().__init__(*args, **kwargs)

    def connect(self) -> None:
        self.timeout = self._connect_timeout()
        super().connect()
        self.sock = _DeadlineSocket(self.sock, self._request_deadline)


class _DeadlineHTTPSConnection(_DeadlineConnectionMixin, http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs) -> None:
        self._init_deadline()
        super().__init__(*args, **kwargs)

    def connect(self) -> None:
        self.timeout = self._connect_timeout()
        # Establish the TCP connection (and any proxy tunnel) before TLS.
        http.client.HTTPConnection.connect(self)
        remaining = self._check_deadline()
        if remaining is not None:
            self.timeout = remaining
        server_hostname = self._tunnel_host or self.host
        self.sock = self._context.wrap_socket(
            self.sock, server_hostname=server_hostname
        )
        self._check_deadline()
        self.sock = _DeadlineSocket(self.sock, self._request_deadline)


class _DeadlineHTTPHandler(HTTPHandler):
    def http_open(self, req):
        return self.do_open(_DeadlineHTTPConnection, req)


class _DeadlineHTTPSHandler(HTTPSHandler):
    def https_open(self, req):
        return self.do_open(
            _DeadlineHTTPSConnection, req, context=self._context
        )


class GitHubRedirectHandler(HTTPRedirectHandler):
    ALLOWED_HOSTS = {"api.github.com", "github.com", "codeload.github.com"}

    def redirect_request(self, request, fp, code, message, headers, new_url):
        parsed = urlparse(new_url)
        try:
            port = parsed.port
        except ValueError:
            port = -1
        host = (parsed.hostname or "").lower()
        if (
            parsed.scheme != "https"
            or host not in self.ALLOWED_HOSTS
            or port not in (None, 443)
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise GitHubIntakeError(
                "github_unsafe_redirect", "GitHub returned an unsupported archive location.", 502
            )
        return super().redirect_request(request, fp, code, message, headers, new_url)


class GitHubPublicClient:
    """Repository adapter using only GitHub HTTPS APIs.

    Without a token it reads only public repositories. The GitHub App passes one that can
    read a single repository.
    """

    OWNER_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
    REPOSITORY_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")

    _token: str | None = None

    def __init__(self, timeout_seconds: float = 10.0, token: str | None = None) -> None:
        self.timeout_seconds = timeout_seconds
        self._token = token
        self._opener = build_opener(
            GitHubRedirectHandler(),
            _DeadlineHTTPHandler(),
            _DeadlineHTTPSHandler(),
        )

    @classmethod
    def parse_reference(cls, reference: str) -> tuple[str, str]:
        value = reference.strip()
        if not value or "\\" in value or any(ord(char) < 32 for char in value):
            raise GitHubIntakeError("invalid_github_reference", "Invalid GitHub repository reference.")
        if "://" in value:
            parsed = urlparse(value)
            try:
                port = parsed.port
            except ValueError as error:
                raise GitHubIntakeError(
                    "unsupported_github_host",
                    "Only HTTPS GitHub repository URLs are supported.",
                ) from error
            if (
                parsed.scheme != "https"
                or (parsed.hostname or "").lower() != "github.com"
                or parsed.username
                or parsed.password
                or port not in (None, 443)
                or parsed.query
                or parsed.fragment
            ):
                raise GitHubIntakeError(
                    "unsupported_github_host", "Only HTTPS GitHub repository URLs are supported."
                )
            parts = parsed.path.strip("/").split("/")
        else:
            if any(character in value for character in "?#@"):
                raise GitHubIntakeError(
                    "invalid_github_reference", "Invalid GitHub repository reference."
                )
            parts = value.split("/")
        if len(parts) != 2:
            raise GitHubIntakeError(
                "invalid_github_reference",
                "Use a GitHub owner/repository reference without a branch or subpath.",
            )
        owner, name = parts
        if name.endswith(".git"):
            name = name[:-4]
        if not cls.OWNER_PATTERN.fullmatch(owner) or not cls.REPOSITORY_PATTERN.fullmatch(name):
            raise GitHubIntakeError("invalid_github_reference", "Invalid GitHub owner or repository.")
        return owner, name

    def find_user(self, login: str) -> tuple[str, str]:
        """Return the permanent ID and current username of a person on GitHub."""
        user = self._json(f"https://api.github.com/users/{quote(login, safe='')}")
        number, name = user.get("id"), user.get("login")
        if user.get("type") != "User" or type(number) is not int or not isinstance(name, str):
            raise GitHubIntakeError(
                "github_user_unavailable", "This is not a person's GitHub account.", 422
            )
        return str(number), name

    def resolve_and_download(
        self,
        owner: str,
        name: str,
        branch: str | None,
        max_archive_bytes: int,
    ) -> tuple[str, str, bytes]:
        selected_branch, sha = self.resolve(owner, name, branch)
        return selected_branch, sha, self.download(owner, name, sha, max_archive_bytes)

    def resolve(self, owner: str, name: str, branch: str | None) -> tuple[str, str]:
        """Return the branch, or the default one, and its current commit."""
        repository = self._json(f"https://api.github.com/repos/{owner}/{name}")
        if repository.get("private") is True and self._token is None:
            raise GitHubIntakeError(
                "github_private_unsupported",
                "Private GitHub repositories require authenticated access, which is not configured.",
                403,
            )
        selected_branch = branch or repository.get("default_branch")
        if (
            not isinstance(selected_branch, str)
            or not selected_branch
            or selected_branch != selected_branch.strip()
            or len(selected_branch) > 255
            or any(ord(character) < 32 for character in selected_branch)
        ):
            raise GitHubIntakeError(
                "github_branch_unavailable", "GitHub repository has no usable default branch.", 502
            )
        encoded_branch = quote(selected_branch, safe="")
        branch_data = self._json(
            f"https://api.github.com/repos/{owner}/{name}/branches/{encoded_branch}"
        )
        commit = branch_data.get("commit")
        sha = commit.get("sha") if isinstance(commit, dict) else None
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40,64}", sha):
            raise GitHubIntakeError(
                "github_commit_unavailable", "GitHub did not return a valid commit SHA.", 502
            )
        return selected_branch, sha.lower()

    def download(self, owner: str, name: str, sha: str, max_archive_bytes: int) -> bytes:
        return self._bytes(
            f"https://api.github.com/repos/{owner}/{name}/zipball/{sha}",
            max_archive_bytes,
        )

    def _json(self, url: str) -> dict[str, Any]:
        data = self._bytes(url, 1024 * 1024, accept="application/vnd.github+json")
        try:
            parsed = json.loads(data)
        except (ValueError, UnicodeDecodeError) as error:
            raise GitHubIntakeError(
                "github_invalid_response", "GitHub returned an invalid response.", 502
            ) from error
        if not isinstance(parsed, dict):
            raise GitHubIntakeError(
                "github_invalid_response", "GitHub returned an invalid response.", 502
            )
        return parsed

    @staticmethod
    def _response_socket(response):
        current = response
        for _ in range(4):
            buffered = getattr(current, "fp", None)
            if buffered is None:
                return None
            raw = getattr(buffered, "raw", None)
            sock = getattr(raw, "_sock", None)
            if sock is not None:
                return sock
            current = buffered
        return None

    def _is_rate_limit_error(
        self, error: HTTPError, deadline: float | None = None
    ) -> bool:
        if error.code == 429:
            return True
        if error.code != 403:
            return False
        if error.headers.get("X-RateLimit-Remaining") == "0":
            return True
        if error.headers.get("Retry-After"):
            return True
        if deadline is not None and time.monotonic() >= deadline:
            raise _timeout_error()
        sock = self._response_socket(error)
        if sock is not None and deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _timeout_error()
            sock.settimeout(remaining)
        try:
            body = error.read(16 * 1024)
        except TimeoutError as error_timeout:
            raise _timeout_error() from error_timeout
        except Exception:
            if deadline is not None and time.monotonic() >= deadline:
                raise _timeout_error()
            return False
        if deadline is not None and time.monotonic() >= deadline:
            raise _timeout_error()
        if not isinstance(body, bytes):
            return False
        message = body.decode("utf-8", "ignore").lower()
        return any(
            marker in message
            for marker in (
                "secondary rate limit",
                "api rate limit exceeded",
                "rate limit exceeded",
                "abuse detection mechanism",
            )
        )

    def _bytes(
        self, url: str, maximum: int, accept: str = "application/vnd.github+json"
    ) -> bytes:
        deadline = time.monotonic() + self.timeout_seconds
        request = Request(
            url,
            headers={
                "Accept": accept,
                "User-Agent": "FORG-Repository-Intake",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        if self._token is not None:
            # GitHub redirects downloads to an address that must not get the token.
            request.add_unredirected_header("Authorization", f"Bearer {self._token}")
        deadline_token = _ACTIVE_DEADLINE.set(deadline)
        try:
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _timeout_error()
                with self._opener.open(request, timeout=remaining) as response:
                    if time.monotonic() >= deadline:
                        raise _timeout_error()
                    length = response.headers.get("Content-Length")
                    if length:
                        try:
                            declared_length = int(length)
                        except ValueError as error:
                            raise GitHubIntakeError(
                                "github_invalid_response",
                                "GitHub returned an invalid response.",
                                502,
                            ) from error
                        if declared_length < 0:
                            raise GitHubIntakeError(
                                "github_invalid_response",
                                "GitHub returned an invalid response.",
                                502,
                            )
                        if declared_length > maximum:
                            raise GitHubIntakeError(
                                "github_archive_too_large",
                                "GitHub archive exceeds the configured limit.",
                                413,
                            )
                    content = bytearray()
                    sock = self._response_socket(response)
                    reader = getattr(response, "read1", None)
                    if not callable(reader):
                        reader = response.read
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise _timeout_error()
                        if sock is not None:
                            sock.settimeout(remaining)
                        try:
                            chunk = reader(
                                min(64 * 1024, maximum + 1 - len(content))
                            )
                        except TimeoutError as error:
                            raise _timeout_error() from error
                        if time.monotonic() >= deadline:
                            raise _timeout_error()
                        if not chunk:
                            return bytes(content)
                        content.extend(chunk)
                        if len(content) > maximum:
                            raise GitHubIntakeError(
                                "github_archive_too_large",
                                "GitHub archive exceeds the configured limit.",
                                413,
                            )
            except HTTPError as error:
                try:
                    if self._is_rate_limit_error(error, deadline):
                        raise GitHubRateLimitError() from error
                    if error.code == 404:
                        raise GitHubIntakeError(
                            "github_not_found",
                            "This was not found on GitHub.",
                            404,
                        ) from error
                    raise GitHubIntakeError(
                        "github_request_failed",
                        "GitHub could not complete the repository request.",
                        502,
                    ) from error
                finally:
                    try:
                        error.close()
                    except Exception:
                        pass
            except GitHubIntakeError:
                raise
            except TimeoutError as error:
                raise _timeout_error() from error
            except URLError as error:
                if isinstance(error.reason, TimeoutError):
                    raise _timeout_error() from error
                raise GitHubIntakeError(
                    "github_network_error", "GitHub could not be reached.", 503
                ) from error
            except (OSError, ValueError) as error:
                raise GitHubIntakeError(
                    "github_network_error", "GitHub could not be reached.", 503
                ) from error
        finally:
            _ACTIVE_DEADLINE.reset(deadline_token)
