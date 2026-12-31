import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
import json
import math
import re
import time
from typing import Any, NoReturn

import httpx
from pydantic import ValidationError

from forg_api.execution.sandbox.errors import (
    SandboxAuthenticationError,
    SandboxConfigurationError,
    SandboxConflictError,
    SandboxError,
    SandboxExecutionError,
    SandboxInvalidRequestError,
    SandboxNetworkError,
    SandboxNotFoundError,
    SandboxPermissionError,
    SandboxProviderError,
    SandboxRateLimitError,
    SandboxTimeoutError,
    SandboxUnavailableError,
)
from forg_api.execution.sandbox.models import (
    MAX_COMMAND_OUTPUT_BYTES,
    SandboxCommand,
    SandboxCommandResult,
    SandboxCreateRequest,
    SandboxErrorInfo,
    SandboxFile,
    SandboxInfo,
    SandboxNetworkPolicy,
    SandboxStatus,
)

# Sprites 2 runs only here and accepts no region choice.
SPRITES_REGION = "iad"
MAX_COMMAND_TIMEOUT_SECONDS = 600.0
MAX_CONNECT_TIMEOUT_SECONDS = 10.0
CONNECT_RETRIES = 2
# The server's default grace period for a cold stop, sent explicitly.
STOP_SHUTDOWN_SECONDS = 90
# Slow uploads get extra time on top of the request timeout.
MIN_UPLOAD_BYTES_PER_SECOND = 256 * 1024
MAX_OUTPUT_BYTES = MAX_COMMAND_OUTPUT_BYTES
MAX_JSON_BYTES = 1024 * 1024
# The final event repeats both streams, and JSON escaping can expand them.
MAX_EVENT_BYTES = 16 * 1024 * 1024

_SPRITE_NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
_ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_TOKEN = re.compile(r"[\x21-\x7e]+")
_STATUSES = {
    "running": SandboxStatus.RUNNING,
    "warm": SandboxStatus.STOPPED,
    "suspended": SandboxStatus.STOPPED,
    "cold": SandboxStatus.STOPPED,
    "deleting": SandboxStatus.DELETING,
    "error": SandboxStatus.ERROR,
}


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Refuse JSON objects that repeat a key, since parsers disagree on the winner."""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("repeated key")
    return result


class _StreamedOutput:
    """Bounded output collected from stream events."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._data = {"stdout": bytearray(), "stderr": bytearray()}
        self.truncated = False

    def add(self, stream: str, text: str) -> None:
        data = text.encode("utf-8", errors="replace")
        room = self.limit - len(self._data[stream])
        self._data[stream].extend(data[:room])
        self.truncated = self.truncated or len(data) > room

    def text(self, stream: str) -> str:
        return self._data[stream].decode("utf-8", errors="ignore")


class SpritesSandboxProvider:
    """Fly.io Sprites 2 HTTP adapter.

    A Sprite is addressed by name, so ``sandbox_id`` is the Sprite name. Requests
    are never retried. Provider messages are not surfaced because they may echo
    command arguments; only recognized machine-readable codes are.
    """

    provider_id = "sprites"

    def __init__(
        self,
        *,
        api_token: str,
        api_base_url: str,
        api_version: str,
        region: str,
        request_timeout_seconds: float,
        command_timeout_seconds: float,
        names: re.Pattern[str] = _SPRITE_NAME,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not _TOKEN.fullmatch(api_token):
            raise SandboxConfigurationError(
                "SPRITES_TOKEN contains characters that are not allowed in a token."
            )
        if not api_base_url.startswith("https://"):
            raise SandboxConfigurationError("The Sprites API URL must use HTTPS.")
        if region != SPRITES_REGION:
            raise SandboxConfigurationError(
                f"FORG_SPRITES_REGION must be '{SPRITES_REGION}': Sprites 2 does not "
                "support choosing a region."
            )
        self._api_token = api_token
        self.api_base_url = api_base_url.rstrip("/")
        self.api_version = api_version
        self.region = region
        self.request_timeout_seconds = request_timeout_seconds
        self.command_timeout_seconds = command_timeout_seconds
        self._names = names
        self._transport = transport

    async def create(self, request: SandboxCreateRequest) -> SandboxInfo:
        name = self._sprite_name(request.name)
        if request.region not in (None, SPRITES_REGION):
            raise SandboxInvalidRequestError(
                "Sprites 2 does not support choosing a region."
            )
        # The API starts new Sprites by default, before a policy could be applied.
        async with self._request(
            "POST", "/sprites", body={"name": name, "start": False}, mutating=True
        ) as response:
            self._expect(response, 201, mutating=True)
            return self._sprite(await self._json(response), name, mutating=True)

    async def get(self, sandbox_id: str) -> SandboxInfo:
        name = self._sprite_name(sandbox_id)
        async with self._request("GET", f"/sprites/{name}") as response:
            self._expect(response, 200)
            return self._sprite(await self._json(response), name)

    async def get_status(self, sandbox_id: str) -> SandboxStatus:
        return (await self.get(sandbox_id)).status

    async def set_network_policy(
        self, sandbox_id: str, policy: SandboxNetworkPolicy
    ) -> None:
        name = self._sprite_name(sandbox_id)
        if not policy.rules:
            raise SandboxInvalidRequestError(
                "A network policy without rules would allow all traffic."
            )
        async with self._request(
            "POST",
            f"/sprites/{name}/policy/network",
            body=policy.model_dump(mode="json", exclude_none=True),
            mutating=True,
        ) as response:
            # The echoed policy is ignored: only a separate read is evidence.
            self._expect(response, 200, mutating=True)

    async def get_network_policy(self, sandbox_id: str) -> SandboxNetworkPolicy:
        name = self._sprite_name(sandbox_id)
        async with self._request("GET", f"/sprites/{name}/policy/network") as response:
            self._expect(response, 200)
            payload = await self._json(response, unique_keys=True)
        try:
            return SandboxNetworkPolicy.model_validate(payload)
        except ValidationError:
            raise SandboxProviderError(
                "Sprites returned an unusable network policy."
            ) from None

    async def execute(
        self, sandbox_id: str, command: SandboxCommand
    ) -> SandboxCommandResult:
        name = self._sprite_name(sandbox_id)
        timeout = (
            self.command_timeout_seconds
            if command.timeout_seconds is None
            else command.timeout_seconds
        )
        if timeout > MAX_COMMAND_TIMEOUT_SECONDS:
            raise SandboxInvalidRequestError(
                "Sprites commands can run for at most "
                f"{MAX_COMMAND_TIMEOUT_SECONDS:.0f} seconds."
            )
        output_limit = min(command.max_output_bytes or MAX_OUTPUT_BYTES, MAX_OUTPUT_BYTES)
        body: dict[str, Any] = {
            "argv": list(command.wire_argv),
            "timeout_ms": math.ceil(timeout * 1000),
            "max_output_bytes": output_limit,
        }
        if command.working_directory is not None:
            body["dir"] = command.working_directory
        if command.wire_user is not None:
            body["user"] = command.wire_user
        if command.wire_environment:
            body["env"] = dict(command.wire_environment)

        output = _StreamedOutput(output_limit)
        started = time.monotonic()
        try:
            # The server enforces the command timeout; allow it time to answer.
            async with self._request(
                "POST",
                f"/sprites/{name}/exec",
                body=body,
                mutating=True,
                timeout=timeout + self.request_timeout_seconds,
            ) as response:
                self._expect(response, 200, mutating=True)
                result = await self._command_result(response, name, timeout, output)
            # Sprites reports no duration. This one includes starting the Sprite.
            return result.model_copy(
                update={"duration_ms": round((time.monotonic() - started) * 1000)}
            )
        except SandboxError as error:
            if not error.outcome_unknown:
                raise
            raise SandboxExecutionError(
                f"{error} The command may have run.",
                code=error.code,
                outcome_unknown=True,
                partial_stdout=output.text("stdout"),
                partial_stderr=output.text("stderr"),
                output_truncated=output.truncated,
            ) from None

    async def write_file(self, sandbox_id: str, file: SandboxFile) -> None:
        """Use ``fs/write``, the only documented HTTP upload.

        Sprites marks it deprecated without naming an HTTP replacement or an end
        date. Only this method depends on it.
        """
        name = self._sprite_name(sandbox_id)
        async with self._request(
            "PUT",
            f"/sprites/{name}/fs/write",
            params={"path": file.path, "mode": "0600", "mkdirParents": "true"},
            content=file.content,
            mutating=True,
            timeout=self.request_timeout_seconds
            + len(file.content) / MIN_UPLOAD_BYTES_PER_SECOND,
        ) as response:
            self._expect(response, 200, mutating=True)
            written = await self._json(response)
        size = written.get("size") if isinstance(written, dict) else None
        if type(size) is not int or size != len(file.content):
            raise SandboxProviderError(
                "Sprites did not confirm that the whole file was written.",
                outcome_unknown=True,
            )

    async def stop(self, sandbox_id: str) -> SandboxInfo:
        name = self._sprite_name(sandbox_id)
        # A warm stop would leave a suspended Sprite's processes saved in memory.
        async with self._request(
            "POST",
            f"/sprites/{name}/stop",
            body={"cold": True, "shutdown_timeout_ms": STOP_SHUTDOWN_SECONDS * 1000},
            mutating=True,
            timeout=STOP_SHUTDOWN_SECONDS + self.request_timeout_seconds,
        ) as response:
            self._expect(response, 200, mutating=True)
            async for event in self._events(response):
                if event.get("type") == "sprite_stopped":
                    return SandboxInfo(
                        sandbox_id=name,
                        provider=self.provider_id,
                        name=name,
                        status=SandboxStatus.STOPPED,
                    )
                if event.get("type") == "error":
                    raise SandboxProviderError(
                        "Sprites could not confirm that the sandbox stopped.",
                        code=self._error_code(event),
                        outcome_unknown=True,
                    )
        raise SandboxProviderError(
            "Sprites ended the stop request without confirming it.",
            outcome_unknown=True,
        )

    async def delete(self, sandbox_id: str) -> None:
        name = self._sprite_name(sandbox_id)
        async with self._request(
            "DELETE", f"/sprites/{name}", mutating=True
        ) as response:
            self._expect(response, 204, mutating=True)

    def _sprite_name(self, value: str) -> str:
        if not _SPRITE_NAME.fullmatch(value) or "--" in value:
            raise SandboxInvalidRequestError("The Sprites sandbox name is invalid.")
        if not self._names.fullmatch(value):
            raise SandboxInvalidRequestError("This is not one of FORG's temporary Sprites.")
        return value

    @asynccontextmanager
    async def _request(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
        content: bytes | None = None,
        params: Mapping[str, str] | None = None,
        mutating: bool = False,
        timeout: float | None = None,
    ) -> AsyncIterator[httpx.Response]:
        """Send one request, translating failures while its response is read."""
        headers = {
            "Authorization": f"Bearer {self._api_token}",
            "Sprites-Api-Version": self.api_version,
            "Accept": "application/json, application/x-ndjson",
            "Accept-Encoding": "identity",
            "User-Agent": "FORG-Sandbox",
        }
        if content is not None:
            headers["Content-Type"] = "application/octet-stream"
        if body is not None:
            headers["Content-Type"] = "application/json"
            try:
                content = json.dumps(body, ensure_ascii=False).encode("utf-8")
            except UnicodeEncodeError:
                raise SandboxInvalidRequestError(
                    "The sandbox request contains text that is not valid Unicode."
                ) from None

        limit = self.request_timeout_seconds if timeout is None else timeout
        connect = min(MAX_CONNECT_TIMEOUT_SECONDS, self.request_timeout_seconds)
        try:
            # httpx limits each read; asyncio.timeout bounds the whole exchange.
            async with (
                asyncio.timeout(limit),
                httpx.AsyncClient(
                    timeout=httpx.Timeout(limit, connect=connect),
                    follow_redirects=False,
                    # Only connecting is retried, before any request has been sent.
                    transport=self._transport
                    or httpx.AsyncHTTPTransport(retries=CONNECT_RETRIES),
                ) as client,
                client.stream(
                    method,
                    f"{self.api_base_url}{path}",
                    headers=headers,
                    params=params,
                    content=content,
                ) as response,
            ):
                if not response.is_success:
                    await self._raise_http_error(response, mutating=mutating)
                yield response
        except httpx.ConnectTimeout:
            raise SandboxTimeoutError("Connecting to Sprites timed out.") from None
        except httpx.ConnectError:
            raise SandboxNetworkError("Sprites could not be reached.") from None
        except (httpx.TimeoutException, TimeoutError):
            raise SandboxTimeoutError(
                "The Sprites request timed out.", outcome_unknown=mutating
            ) from None
        except httpx.HTTPError:
            raise SandboxNetworkError(
                "The connection to Sprites was interrupted.", outcome_unknown=mutating
            ) from None

    @staticmethod
    def _expect(
        response: httpx.Response, status_code: int, *, mutating: bool = False
    ) -> None:
        if response.status_code != status_code:
            raise SandboxProviderError(
                f"Sprites returned an unexpected status (HTTP {response.status_code}).",
                outcome_unknown=mutating,
            )

    async def _raise_http_error(
        self, response: httpx.Response, *, mutating: bool
    ) -> NoReturn:
        status = response.status_code
        try:
            code = self._error_code(json.loads(await self._read(response)))
        except (SandboxError, httpx.HTTPError, ValueError, RecursionError):
            code = None  # The status alone is enough to classify the failure.

        if status == 401:
            raise SandboxAuthenticationError(
                "Sprites rejected the credential. Check SPRITES_TOKEN on the backend.",
                code=code,
            )
        if status == 402:
            raise SandboxUnavailableError(
                "The Sprites organization's plan or billing blocks this request.",
                code=code,
            )
        if status == 403:
            raise SandboxPermissionError(
                "The Sprites credential does not allow this operation.", code=code
            )
        if status == 404:
            raise SandboxNotFoundError("The Sprites sandbox was not found.", code=code)
        if status == 409:
            raise SandboxConflictError(
                "The Sprites sandbox name or state conflicts with this operation.",
                code=code,
            )
        if status == 429:
            retry_after = response.headers.get("Retry-After", "")
            raise SandboxRateLimitError(
                "A Sprites rate or capacity limit was reached.",
                code=code,
                retry_after_seconds=(
                    int(retry_after)
                    if re.fullmatch(r"[0-9]{1,6}", retry_after)
                    else None
                ),
            )
        if status in {400, 413, 422}:
            raise SandboxInvalidRequestError(
                f"Sprites rejected the request as invalid (HTTP {status}).", code=code
            )
        # A failing or timed-out server may already have acted on the request.
        raise SandboxProviderError(
            f"Sprites could not complete the request (HTTP {status}).",
            code=code,
            outcome_unknown=mutating and (status >= 500 or status == 408),
        )

    @staticmethod
    def _error_code(payload: object) -> str | None:
        """Read the code from any documented error shape, ignoring free text."""
        if not isinstance(payload, dict):
            return None
        error = payload.get("error")
        nested = error.get("code") if isinstance(error, dict) else error
        for candidate in (payload.get("code"), nested):
            if isinstance(candidate, str) and _ERROR_CODE.fullmatch(candidate):
                return candidate
        return None

    @staticmethod
    async def _chunks(response: httpx.Response) -> AsyncIterator[bytes]:
        # Identity was requested. Decompressing could expand past the size limits.
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise SandboxProviderError(
                "Sprites returned an unsupported response encoding.",
                outcome_unknown=True,
            )
        async for chunk in response.aiter_bytes():
            yield chunk

    async def _read(self, response: httpx.Response) -> bytes:
        content = bytearray()
        async for chunk in self._chunks(response):
            content.extend(chunk)
            if len(content) > MAX_JSON_BYTES:
                raise SandboxProviderError("The Sprites response was too large.")
        return bytes(content)

    async def _json(
        self, response: httpx.Response, *, unique_keys: bool = False
    ) -> object:
        try:
            return json.loads(
                await self._read(response),
                object_pairs_hook=_unique_keys if unique_keys else None,
            )
        except (ValueError, RecursionError, SandboxProviderError):
            return None  # Reported as an unusable response by the caller.

    def _sprite(
        self, payload: object, name: str, *, mutating: bool = False
    ) -> SandboxInfo:
        try:
            if not isinstance(payload, dict) or payload.get("name") != name:
                raise ValueError("unexpected sprite")
            last_error = payload.get("last_error")
            return SandboxInfo(
                sandbox_id=name,
                provider=self.provider_id,
                name=name,
                status=_STATUSES.get(str(payload.get("status")), SandboxStatus.UNKNOWN),
                # The API does not report a region, so none is claimed here.
                created_at=payload.get("created_at"),
                error=(
                    SandboxErrorInfo(
                        code=(
                            last_error
                            if isinstance(last_error, str)
                            and _ERROR_CODE.fullmatch(last_error)
                            else "sandbox_failed"
                        ),
                        message="Sprites reported a runtime failure for this sandbox.",
                    )
                    if last_error
                    else None
                ),
            )
        except (ValidationError, ValueError):
            raise SandboxProviderError(
                "Sprites returned an unusable sandbox response.",
                outcome_unknown=mutating,
            ) from None

    async def _events(
        self, response: httpx.Response
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield NDJSON events, splitting on newline bytes only.

        ``Response.aiter_lines`` also splits on characters such as U+2028, which
        may appear unescaped inside a JSON string.
        """

        def parse(line: bytes) -> dict[str, Any]:
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                event = None
            if not isinstance(event, dict):
                raise SandboxProviderError(
                    "Sprites returned an unusable event.", outcome_unknown=True
                )
            return event

        buffer = bytearray()
        async for chunk in self._chunks(response):
            start = 0
            while (end := chunk.find(b"\n", start)) >= 0:
                buffer.extend(chunk[start:end])
                start = end + 1
                if len(buffer) > MAX_EVENT_BYTES:
                    break
                if buffer.strip():
                    yield parse(bytes(buffer))
                buffer.clear()
            else:
                buffer.extend(chunk[start:])
            if len(buffer) > MAX_EVENT_BYTES:
                raise SandboxProviderError(
                    "A Sprites event was too large.", outcome_unknown=True
                )
        if buffer.strip():
            yield parse(bytes(buffer))

    @staticmethod
    def _require_text(event: dict[str, Any], value: object) -> None:
        """Refuse output that is not the plain text FORG asked for."""
        if not isinstance(value, str) or event.get("encoding") not in (None, "text"):
            raise SandboxProviderError(
                "Sprites returned unusable command output.", outcome_unknown=True
            )

    async def _command_result(
        self,
        response: httpx.Response,
        name: str,
        timeout: float,
        output: _StreamedOutput,
    ) -> SandboxCommandResult:
        async for event in self._events(response):
            kind = event.get("type")
            if kind in ("stdout", "stderr"):
                self._require_text(event, event.get("data"))
                output.add(kind, event["data"])
            elif kind == "exec":
                exit_code = event.get("exit_status")
                if not isinstance(exit_code, int) or isinstance(exit_code, bool):
                    break
                # The collected streams are optional here; prefer them when present.
                final = _StreamedOutput(output.limit)
                for stream in ("stdout", "stderr"):
                    text = event.get(stream)
                    if text is not None:
                        self._require_text(event, text)
                        final.add(stream, text)
                    else:
                        final.add(stream, output.text(stream))
                        final.truncated = final.truncated or output.truncated
                return SandboxCommandResult(
                    sandbox_id=name,
                    provider=self.provider_id,
                    exit_code=exit_code,
                    stdout=final.text("stdout"),
                    stderr=final.text("stderr"),
                    output_truncated=final.truncated or event.get("truncated") is True,
                    timeout_seconds=timeout,
                )
            elif kind == "error":
                code = self._error_code(event)
                if code == "exec_timeout":
                    return SandboxCommandResult(
                        sandbox_id=name,
                        provider=self.provider_id,
                        stdout=output.text("stdout"),
                        stderr=output.text("stderr"),
                        output_truncated=output.truncated,
                        timed_out=True,
                        timeout_seconds=timeout,
                    )
                raise SandboxProviderError(
                    "Sprites failed while running the command.",
                    code=code,
                    outcome_unknown=True,
                )
        raise SandboxProviderError(
            "Sprites ended the command without reporting its outcome.",
            outcome_unknown=True,
        )
