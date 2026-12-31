import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
from io import BytesIO
import tarfile

from forg_api.execution.sandbox.errors import (
    SandboxConflictError,
    SandboxError,
    SandboxInvalidRequestError,
    SandboxNotFoundError,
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
from forg_api.execution.sandbox.transfer import INSTALL_SCRIPT

MAX_COMMAND_TIMEOUT_SECONDS = 600.0
_OPERATIONS = {
    "create",
    "get",
    "get_status",
    "set_network_policy",
    "get_network_policy",
    "execute",
    "write_file",
    "stop",
    "delete",
}
_LOSABLE_OPERATIONS = {"create", "set_network_policy", "write_file"}
_EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc)


@dataclass(frozen=True)
class FakeCommandOutcome:
    """A scripted command outcome; a timeout reports no exit code."""

    exit_code: int = 0
    stdout: str = field(default="", repr=False)
    stderr: str = field(default="", repr=False)
    timed_out: bool = False
    output_truncated: bool = False
    error: SandboxErrorInfo | None = None


@dataclass(frozen=True)
class FakeOperation:
    """A recorded call, without argument values, environment values, or output."""

    operation: str
    sandbox: str
    program: str | None = None
    argument_count: int = 0
    environment_names: tuple[str, ...] = ()
    timeout_seconds: float | None = None
    # None means the image's default user.
    user: str | None = None


@dataclass(frozen=True)
class FakeHold:
    """Pauses one call: wait for ``reached``, then set ``release``."""

    reached: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)


class FakeSandboxProvider:
    """Deterministic in-memory provider for tests and development.

    It runs nothing and never uses the network. It keeps written files in memory and
    imitates FORG's own install command on them; every other command takes the
    next queued outcome, then one registered for its exact argv, then the default.
    """

    provider_id = "fake"

    def __init__(
        self,
        *,
        command_timeout_seconds: float = 300.0,
        default_outcome: FakeCommandOutcome = FakeCommandOutcome(),
    ) -> None:
        self.command_timeout_seconds = command_timeout_seconds
        self.default_outcome = default_outcome
        self._sandboxes: dict[str, SandboxInfo] = {}
        self._created = 0
        self._operations: list[FakeOperation] = []
        self._queue: deque[FakeCommandOutcome] = deque()
        self._outcomes: dict[tuple[str, ...], FakeCommandOutcome] = {}
        self._failures: dict[str, deque[SandboxError]] = {}
        self._lost_responses: dict[str, deque[SandboxError]] = {}
        self._holds: dict[str, deque[FakeHold]] = {}
        self._policies: dict[str, SandboxNetworkPolicy] = {}
        self._reported_policies: deque[SandboxNetworkPolicy] = deque()
        self._files: dict[str, dict[str, bytes]] = {}
        self._directories: dict[str, set[str]] = {}
        self._damaged_writes: deque[bytes] = deque()

    @property
    def operations(self) -> tuple[FakeOperation, ...]:
        """Every attempted operation in order, including failed ones."""
        return tuple(self._operations)

    def queue_outcome(self, outcome: FakeCommandOutcome) -> None:
        self._queue.append(outcome)

    def set_outcome(self, argv: tuple[str, ...], outcome: FakeCommandOutcome) -> None:
        self._outcomes[tuple(argv)] = outcome

    def fail_next(self, operation: str, error: SandboxError) -> None:
        """Raise ``error`` from the next call to ``operation`` with no state change."""
        if operation not in _OPERATIONS:
            raise ValueError("Unknown sandbox operation.")
        self._failures.setdefault(operation, deque()).append(error)

    def lose_response(self, operation: str, error: SandboxError) -> None:
        """Let the next call to ``operation`` take effect, then raise ``error``."""
        if operation not in _LOSABLE_OPERATIONS or not error.outcome_unknown:
            raise ValueError(
                "Only an unknown create, policy, or write outcome can be lost."
            )
        self._lost_responses.setdefault(operation, deque()).append(error)

    def hold_next(self, operation: str) -> FakeHold:
        """Pause the next call to ``operation`` before it takes effect."""
        if operation not in _OPERATIONS:
            raise ValueError("Unknown sandbox operation.")
        hold = FakeHold()
        self._holds.setdefault(operation, deque()).append(hold)
        return hold

    def report_policy(self, policy: SandboxNetworkPolicy) -> None:
        """Return ``policy`` from the next read, whatever was applied."""
        self._reported_policies.append(policy)

    def damage_next_write(self, content: bytes) -> None:
        """Store ``content`` in place of the next written file, but report success."""
        self._damaged_writes.append(content)

    def files(self, sandbox_id: str) -> dict[str, bytes]:
        """Every file in the sandbox, by absolute path."""
        return dict(self._files[self._require(sandbox_id).sandbox_id])

    def directories(self, sandbox_id: str) -> set[str]:
        """Every directory that the install command created."""
        return set(self._directories[self._require(sandbox_id).sandbox_id])

    async def create(self, request: SandboxCreateRequest) -> SandboxInfo:
        await self._begin(FakeOperation("create", request.name))
        if any(info.name == request.name for info in self._sandboxes.values()):
            raise SandboxConflictError(
                "The fake sandbox name is already in use.", code="already_exists"
            )
        self._created += 1
        info = SandboxInfo(
            sandbox_id=f"fake-sandbox-{self._created}",
            provider=self.provider_id,
            name=request.name,
            status=SandboxStatus.STOPPED,
            region=request.region,
            created_at=_EPOCH + timedelta(seconds=self._created),
        )
        self._sandboxes[info.sandbox_id] = info
        self._policies[info.sandbox_id] = SandboxNetworkPolicy(rules=())
        self._files[info.sandbox_id] = {}
        self._directories[info.sandbox_id] = set()
        self._finish("create")
        return info

    async def get(self, sandbox_id: str) -> SandboxInfo:
        await self._begin(FakeOperation("get", sandbox_id))
        return self._require(sandbox_id)

    async def get_status(self, sandbox_id: str) -> SandboxStatus:
        await self._begin(FakeOperation("get_status", sandbox_id))
        return self._require(sandbox_id).status

    async def set_network_policy(
        self, sandbox_id: str, policy: SandboxNetworkPolicy
    ) -> None:
        await self._begin(FakeOperation("set_network_policy", sandbox_id))
        self._require(sandbox_id)
        if not policy.rules:
            raise SandboxInvalidRequestError(
                "A network policy without rules would allow all traffic."
            )
        self._policies[sandbox_id] = policy
        self._finish("set_network_policy")

    async def get_network_policy(self, sandbox_id: str) -> SandboxNetworkPolicy:
        await self._begin(FakeOperation("get_network_policy", sandbox_id))
        self._require(sandbox_id)
        if self._reported_policies:
            return self._reported_policies.popleft()
        return self._policies[sandbox_id]

    async def execute(
        self, sandbox_id: str, command: SandboxCommand
    ) -> SandboxCommandResult:
        timeout = (
            self.command_timeout_seconds
            if command.timeout_seconds is None
            else command.timeout_seconds
        )
        await self._begin(
            FakeOperation(
                "execute",
                sandbox_id,
                program=command.argv[0],
                argument_count=len(command.argv) - 1,
                environment_names=tuple(sorted(command.environment)),
                timeout_seconds=timeout,
                user=command.user,
            )
        )
        if timeout > MAX_COMMAND_TIMEOUT_SECONDS:
            raise SandboxInvalidRequestError("The command timeout is too long.")
        # Like Sprites, running a command starts a stopped sandbox.
        self._set_status(sandbox_id, SandboxStatus.RUNNING)
        if command.argv[1:3] == ("-c", INSTALL_SCRIPT):
            # As in a real sandbox, only root can read the uploaded files.
            outcome = FakeCommandOutcome(
                self._install(sandbox_id, command.argv[4:])
                if command.user == "root"
                else 2
            )
        elif self._queue:
            outcome = self._queue.popleft()
        else:
            outcome = self._outcomes.get(command.argv, self.default_outcome)
        limit = command.max_output_bytes or MAX_COMMAND_OUTPUT_BYTES
        streams = [
            text.encode("utf-8", errors="replace")
            for text in (outcome.stdout, outcome.stderr)
        ]
        stdout, stderr = (
            data[:limit].decode("utf-8", errors="ignore") for data in streams
        )
        return SandboxCommandResult(
            sandbox_id=sandbox_id,
            provider=self.provider_id,
            exit_code=(
                None if outcome.timed_out or outcome.error else outcome.exit_code
            ),
            stdout=stdout,
            stderr=stderr,
            output_truncated=(
                outcome.output_truncated or any(len(data) > limit for data in streams)
            ),
            timed_out=outcome.timed_out,
            timeout_seconds=timeout,
            duration_ms=0,
            error=outcome.error,
        )

    async def write_file(self, sandbox_id: str, file: SandboxFile) -> None:
        await self._begin(FakeOperation("write_file", sandbox_id))
        # Like Sprites, a write starts a stopped sandbox.
        self._set_status(sandbox_id, SandboxStatus.RUNNING)
        self._files[sandbox_id][file.path] = (
            self._damaged_writes.popleft() if self._damaged_writes else file.content
        )
        self._finish("write_file")

    async def stop(self, sandbox_id: str) -> SandboxInfo:
        await self._begin(FakeOperation("stop", sandbox_id))
        return self._set_status(sandbox_id, SandboxStatus.STOPPED)

    async def delete(self, sandbox_id: str) -> None:
        await self._begin(FakeOperation("delete", sandbox_id))
        self._require(sandbox_id)
        del self._sandboxes[sandbox_id]
        del self._policies[sandbox_id]
        del self._files[sandbox_id]
        del self._directories[sandbox_id]

    def _install(self, sandbox_id: str, arguments: tuple[str, ...]) -> int:
        """Do what ``INSTALL_SCRIPT`` does, with the same exit codes."""
        staging, workspace, digest, part_count, file_count = arguments[:5]
        files = self._files[sandbox_id]
        parts = sorted(path for path in files if path.startswith(f"{staging}/parts/"))
        if len(parts) != int(part_count):
            return 21
        archive = b"".join(files[path] for path in parts)
        if hashlib.sha256(archive).hexdigest() != digest:
            return 22
        unpacked: dict[str, bytes] = {}
        directories: set[str] = set()
        with tarfile.open(fileobj=BytesIO(archive), mode="r:gz") as source:
            for member in source:
                if member.isdir():
                    directories.add(member.name)
                elif member.isreg() and (content := source.extractfile(member)):
                    unpacked[member.name] = content.read()
                else:
                    return 24
        sums = unpacked.pop("SHA256SUMS").decode("utf-8")
        if len(unpacked) != int(file_count):
            return 24
        listed = {line[66:]: line[:64] for line in sums.splitlines()}
        present = {
            f"./{path.removeprefix('files/')}": hashlib.sha256(content).hexdigest()
            for path, content in unpacked.items()
        }
        if sorted(present) != sorted(line[66:] for line in sums.splitlines()):
            return 27
        if present != listed:
            return 25
        if any(path.startswith(f"{workspace}/") for path in files):
            return 26
        for path in [path for path in files if path.startswith(f"{staging}/")]:
            del files[path]
        for path, content in unpacked.items():
            files[workspace + path.removeprefix("files")] = content
        self._directories[sandbox_id] = {
            workspace + path.removeprefix("files") for path in directories
        }
        return 0

    async def _begin(self, operation: FakeOperation) -> None:
        self._operations.append(operation)
        if holds := self._holds.get(operation.operation):
            hold = holds.popleft()
            hold.reached.set()
            await hold.release.wait()
        if failures := self._failures.get(operation.operation):
            raise failures.popleft()

    def _finish(self, operation: str) -> None:
        if errors := self._lost_responses.get(operation):
            raise errors.popleft()

    def _require(self, sandbox_id: str) -> SandboxInfo:
        info = self._sandboxes.get(sandbox_id)
        if info is None:
            raise SandboxNotFoundError("The fake sandbox was not found.")
        return info

    def _set_status(self, sandbox_id: str, status: SandboxStatus) -> SandboxInfo:
        info = self._require(sandbox_id).model_copy(update={"status": status})
        self._sandboxes[sandbox_id] = info
        return info
