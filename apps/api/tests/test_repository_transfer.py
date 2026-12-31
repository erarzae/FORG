"""Placing an approved snapshot in a sandbox, with real snapshots and a fake provider."""

import asyncio
from collections.abc import Callable
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
from typing import Any
import zipfile

import pytest

from forg_api.core.config import Settings
from forg_api.execution.lifecycle import (
    TRANSFER_KEY,
    SandboxLifecycleWorker,
    create_lifecycle_worker,
)
from forg_api.execution.models import ExecutionEventType, ExecutionState as RunState
from forg_api.execution.sandbox import (
    SandboxCommand,
    SandboxFile,
    SandboxNetworkPolicy,
    SandboxRateLimitError,
)
from forg_api.execution.sandbox.ledger import SandboxLedgerState, SandboxRunState
from forg_api.execution.sandbox.models import RUN_USER, STAGING_ROOT
from forg_api.execution.sandbox.transfer import (
    INSTALL_SCRIPT,
    RepositoryBundle,
    RepositoryTransferError,
    TransferLimits,
    build_bundle,
)
from forg_api.repositories.github import GitHubPublicClient
from forg_api.repositories.service import RepositoryIntakeService
from forg_api.repositories.storage import LocalRepositorySnapshotStorage
from forg_api.repositories.workspaces import TaskWorkspaceResolver
from forg_api.repository_inspection.workspace import LocalReadOnlyWorkspace
from forg_api.storage.repository_repository import RepositoryRepository
from test_lifecycle_worker import (
    COMMANDS,
    LOST,
    PROVISIONING,
    World,
    assert_failed,
    crash_during,
    refuse_real_network,  # noqa: F401  Applies to this module too.
)

FILES = {
    "README.md": b"# Shop\n",
    "src/shop/__init__.py": b"",
    "src/shop/cart.py": b"TOTAL = 1\r\n",
    "assets/logo \u00e9.bin": bytes(range(256)),
}
INSTALL = "/bin/sh"
SMALL_PARTS = TransferLimits(part_bytes=100)


class Snapshots:
    def __init__(self, path: Path) -> None:
        self.storage = LocalRepositorySnapshotStorage(
            path / "snapshots", application_source_root=path / "source"
        )

    def add(self, repositories: RepositoryRepository, files: dict[str, bytes]):
        archive = BytesIO()
        with zipfile.ZipFile(archive, "w") as target:
            for name, content in files.items():
                target.writestr(name, content)
        intake = RepositoryIntakeService(
            repositories, self.storage, GitHubPublicClient(), max_concurrent=1
        )
        return intake.register_zip(archive.getvalue(), "shop.zip")


class RepositoryWorld(World):
    """The lifecycle world, with a repository attached before planning."""

    def __init__(self, path: Path, files: dict[str, bytes] = FILES) -> None:
        self.files = files
        self.snapshots = Snapshots(path)
        super().__init__(path / "transfer.sqlite", COMMANDS)

    def prepare_task(self) -> None:
        self.repositories = RepositoryRepository(self.database)
        self.repository = self.snapshots.add(self.repositories, self.files)
        self.repositories.associate_task(self.task_id, self.repository.id)

    @property
    def root(self) -> Path:
        return self.snapshots.storage.root / self.repository.storage_ref

    def worker(self, **options: Any) -> SandboxLifecycleWorker:
        values: dict[str, Any] = {
            "snapshots": TaskWorkspaceResolver(
                self.repositories, lambda: self.snapshots.storage
            ),
            "transfer_limits": SMALL_PARTS,
            **options,
        }
        return super().worker(**values)

    def commands_sent(self) -> list[str | None]:
        return [program for program in self.sent() if program != INSTALL]

    def transfer_record(self):
        [record] = [
            item
            for item in self.ledger.list_runs(self.sandbox.id)
            if item.idempotency_key == TRANSFER_KEY
        ]
        return record

    def before_write(self, number: int, action: Callable[[], object]) -> None:
        original = self.provider.write_file
        calls = 0

        async def write_file(sandbox_id: str, file: SandboxFile) -> None:
            nonlocal calls
            calls += 1
            if calls == number:
                action()
            await original(sandbox_id, file)

        self.provider.write_file = write_file  # type: ignore[method-assign]

    def capture_at_first_command(self) -> dict[str, Any]:
        seen: dict[str, Any] = {}
        original = self.provider.execute

        async def execute(sandbox_id: str, sent: SandboxCommand):
            if sent.argv[0] != INSTALL and not seen:
                seen.update(
                    files=self.provider.files(sandbox_id),
                    directories=self.provider.directories(sandbox_id),
                    command=sent,
                )
            return await original(sandbox_id, sent)

        self.provider.execute = execute  # type: ignore[method-assign]
        return seen


@pytest.fixture
def world(tmp_path: Path) -> RepositoryWorld:
    return RepositoryWorld(tmp_path)


def assert_nothing_ran(world: RepositoryWorld, code: str) -> None:
    """The execution failed, no approved command ran, and the sandbox is gone."""
    assert_failed(world, world.run, code)
    assert world.commands_sent() == []
    for record in world.ledger.list_for_execution(world.run_id):
        assert record.state is SandboxLedgerState.DELETED


# --- Successful transfer ------------------------------------------------------


def test_repository_is_rebuilt_before_the_first_command(world: RepositoryWorld) -> None:
    seen = world.capture_at_first_command()
    run = world.go()

    assert run.state is RunState.SUCCEEDED
    assert seen["files"] == {f"/workspace/{k}": v for k, v in FILES.items()}
    assert seen["directories"] == {
        "/workspace",
        "/workspace/assets",
        "/workspace/src",
        "/workspace/src/shop",
    }
    assert seen["command"].working_directory == "/workspace"
    assert [
        (item.program, item.user)
        for item in world.provider.operations
        if item.operation == "execute"
    ] == [(INSTALL, "root"), *((name, RUN_USER) for name in ("ruff", "mypy", "pytest"))]
    assert world.sent() == [INSTALL, "ruff", "mypy", "pytest"]
    operations = [item.operation for item in world.provider.operations]
    writes = operations.count("write_file")
    assert writes > 2
    # The policy is confirmed a second time, right before the first file is sent.
    assert operations[: 4 + writes + 1] == [
        *PROVISIONING,
        "get_network_policy",
        *["write_file"] * writes,
        "execute",
    ]
    assert world.transfer_record().state is SandboxRunState.SUCCEEDED
    [event] = [
        item
        for item in world.executions.list_events(run.id)
        if item.metadata.get("outcome") == "transferred"
    ]
    assert event.event_type is ExecutionEventType.REPOSITORY_PREPARATION
    assert "4 files" in event.safe_message and "Left out 0" in event.safe_message


def test_task_without_a_repository_never_gets_the_configured_workspace(
    tmp_path: Path,
) -> None:
    (tmp_path / "forg").mkdir()
    (tmp_path / "forg" / "own_source.py").write_text("PRIVATE = 1")
    world = World(tmp_path / "plain.sqlite", COMMANDS)
    snapshots = TaskWorkspaceResolver(
        RepositoryRepository(world.database),
        lambda: pytest.fail("Storage is not needed."),
        LocalReadOnlyWorkspace(tmp_path / "forg"),
    )
    assert snapshots.attached_snapshot(world.task_id) is None
    world.go(snapshots=snapshots)
    assert world.sent("write_file") == []


def test_repository_without_configured_storage_is_not_ignored(
    world: RepositoryWorld,
) -> None:
    world.go(snapshots=None)
    assert_nothing_ran(world, "repository_unavailable")
    assert world.provider.operations == ()


def test_configured_worker_transfers_only_attached_snapshots(
    world: RepositoryWorld, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("FORG_ENVIRONMENT", "test")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    worker = create_lifecycle_worker(
        Settings(
            _env_file=None,
            FORG_SANDBOX_ENABLED=True,
            FORG_SANDBOX_PROVIDER="fake",
            FORG_REPOSITORY_STORAGE_ROOT=str(world.snapshots.storage.root),
            FORG_WORKSPACE_ROOT=str(workspace),
        ),
        world.database,
    )
    assert worker.snapshots is not None and worker.snapshots.fallback is None
    run = asyncio.run(worker.run_once())
    assert run is not None and run.state is RunState.SUCCEEDED
    assert "write_file" in [item.operation for item in worker.provider.operations]


# --- What may be transferred --------------------------------------------------


def bundle(tmp_path: Path, files: dict[str, bytes], **limits: int) -> RepositoryBundle:
    storage = Snapshots(tmp_path).storage
    archive = BytesIO()
    with zipfile.ZipFile(archive, "w") as target:
        for name, content in files.items():
            target.writestr(name, content)
    digest, reference = storage.store_zip_snapshot(
        "12345678-1234-4234-8234-123456789abc", archive.getvalue()
    )
    return build_bundle(
        storage.snapshot_path(reference, digest), digest, TransferLimits(**limits)
    )


def contents(packed: RepositoryBundle) -> dict[str, bytes]:
    with tarfile.open(fileobj=BytesIO(b"".join(packed.parts))) as archive:
        assert all(item.isreg() or item.isdir() for item in archive)
        assert all(item.uid == item.gid == 0 for item in archive)
        return {
            item.name.removeprefix("files/"): archive.extractfile(item).read()
            for item in archive
            if item.isreg() and item.name != "SHA256SUMS"
        }


def test_credentials_are_left_out_and_counted(tmp_path: Path) -> None:
    withheld = {
        ".env": b"A=1",
        ".env.local": b"A=1",
        "deploy/server.pem": b"x",
        "deploy/id_rsa": b"x",
        ".ssh/config": b"x",
        ".git/config": b"x",
        "secrets/plain.txt": b"x",
        "config/keys/a/b.txt": b"x",
        "src/client_secret.json": b"{}",
        "src/a.py": b"KEY = 'AKIA" + b"A" * 16 + b"'",
        "src/b.txt": b"-----BEGIN RSA PRIVATE KEY-----\nabc",
        "src/c.bin": b"\xff\x00ghp_" + b"a" * 36,
    }
    kept = {"src/app.py": b"x = 1\n", "data/bin/tool.py": b"y = 2\n"}
    packed = bundle(tmp_path, {**withheld, **kept})
    assert contents(packed) == kept
    assert (packed.file_count, packed.withheld_count) == (2, len(withheld))
    # Not even their names are sent.
    archive = b"".join(packed.parts)
    with tarfile.open(fileobj=BytesIO(archive)) as opened:
        names = " ".join(opened.getnames())
    assert not any(word in names for word in ("secret", ".git", ".ssh", "keys", ".env"))
    assert "parts" not in repr(packed)


@pytest.mark.parametrize(
    ("limits", "allowed"),
    [
        ({"max_file_bytes": 10}, True),
        ({"max_file_bytes": 9}, False),
        ({"max_total_bytes": 14}, True),
        ({"max_total_bytes": 13}, False),
        ({"max_files": 2}, True),
        ({"max_files": 1}, False),
        ({"max_files": 2, "max_directories": 1}, True),
        ({"max_files": 2, "max_directories": 0}, False),
    ],
)
def test_size_and_count_limits(
    tmp_path: Path, limits: dict[str, int], allowed: bool
) -> None:
    files = {"a.txt": b"1234", "b/c.txt": b"1234567890"}
    if allowed:
        assert contents(bundle(tmp_path, files, **limits)) == files
    else:
        with pytest.raises(RepositoryTransferError, match="repository_too_large"):
            bundle(tmp_path, files, **limits)


@pytest.mark.parametrize("limits", [{"max_file_bytes": 5}, {"max_total_bytes": 20}])
def test_oversized_repository_creates_no_sandbox(
    world: RepositoryWorld, limits: dict[str, int]
) -> None:
    world.go(transfer_limits=TransferLimits(**limits))
    assert_nothing_ran(world, "repository_too_large")
    assert world.provider.operations == ()


def test_repository_of_only_sensitive_files_is_refused(tmp_path: Path) -> None:
    with pytest.raises(RepositoryTransferError, match="repository_empty"):
        bundle(tmp_path, {".env": b"A=1"})


def writable(path: Path) -> None:
    path.chmod(0o700 if path.is_dir() else 0o600)


@pytest.mark.parametrize("change", ["edit", "add", "remove"])
def test_changed_snapshot_is_never_sent(world: RepositoryWorld, change: str) -> None:
    writable(world.root)
    writable(world.root / "README.md")
    if change == "edit":
        (world.root / "README.md").write_bytes(b"# Evil\n")
    elif change == "add":
        (world.root / "added.py").write_bytes(b"")
    else:
        (world.root / "README.md").unlink()
    # Also when the change comes after the storage verified the snapshot.
    with pytest.raises(RepositoryTransferError, match="repository_unavailable"):
        build_bundle(world.root, world.repository.snapshot_digest)
    world.go()
    assert_nothing_ran(world, "repository_unavailable")
    assert world.provider.operations == ()


@pytest.mark.parametrize("target", ["file", "directory"])
def test_links_are_refused(tmp_path: Path, target: str) -> None:
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "private.txt").write_text("private")
    source = outside if target == "directory" else outside / "private.txt"
    try:
        (root / "link").symlink_to(source, target_is_directory=target == "directory")
    except OSError:
        if target == "file":
            pytest.skip("This account cannot create symbolic links.")
        # Windows lets any account create a junction, which escapes in the same way.
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(root / "link"), str(outside)],
            check=True,
            capture_output=True,
        )
    with pytest.raises(RepositoryTransferError, match="repository_unsafe"):
        build_bundle(root, "0" * 64)


@pytest.mark.parametrize("name", ["..", "../a", "/etc", "a\\b", "C:", "a\nb", "NUL"])
def test_unsafe_names_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    class Entry:
        path = str(tmp_path / "file")

        def is_dir(self, **_: object) -> bool:
            return False

    Entry.name = name  # type: ignore[attr-defined]
    monkeypatch.setattr(os, "scandir", lambda _: [Entry()])
    with pytest.raises(RepositoryTransferError, match="repository_unsafe"):
        build_bundle(tmp_path, "0" * 64)


# --- Failures and partial transfers -------------------------------------------


def test_damaged_upload_is_detected(world: RepositoryWorld) -> None:
    world.provider.damage_next_write(b"x" * 100)
    world.go()
    assert_nothing_ran(world, "repository_transfer_failed")
    record = world.transfer_record()
    assert (record.state, record.exit_code) == (SandboxRunState.FAILED, 22)


@pytest.mark.parametrize(
    ("error", "takes_effect", "code", "state"),
    [
        (
            SandboxRateLimitError("private-detail"),
            False,
            "repository_transfer_failed",
            SandboxRunState.NOT_RUN,
        ),
        (LOST, False, "repository_transfer_unknown", SandboxRunState.UNKNOWN),
        (LOST, True, "repository_transfer_unknown", SandboxRunState.UNKNOWN),
    ],
)
def test_failed_write_ends_the_transfer_without_a_retry(
    world: RepositoryWorld, error, takes_effect: bool, code: str, state: SandboxRunState
) -> None:
    def fail() -> None:
        method = "lose_response" if takes_effect else "fail_next"
        getattr(world.provider, method)("write_file", error)

    world.before_write(2, fail)
    world.go()
    assert_nothing_ran(world, code)
    assert world.sent() == [] and len(world.sent("write_file")) == 2
    assert world.transfer_record().state is state
    with_text = json.dumps([list(map(str, row)) for row in world.sql(
        "SELECT * FROM task_execution_events")])
    assert "private-detail" not in with_text


def test_unknown_install_outcome_is_not_a_success(world: RepositoryWorld) -> None:
    world.provider.fail_next("execute", LOST)
    world.go()
    assert_nothing_ran(world, "repository_transfer_unknown")
    assert world.sent() == [INSTALL]


def test_write_that_never_ends_is_abandoned(world: RepositoryWorld) -> None:
    world.provider.hold_next("write_file")
    world.go(provider_grace_seconds=0.05)
    assert_nothing_ran(world, "repository_transfer_unknown")


@pytest.mark.parametrize(("operation", "skip"), [("write_file", 1), ("execute", 0)])
def test_interrupted_transfer_is_never_repeated(
    world: RepositoryWorld, operation: str, skip: int
) -> None:
    crash_during(world, operation, skip)
    assert world.transfer_record().state is SandboxRunState.RUNNING
    writes = len(world.sent("write_file"))
    run = world.go()
    assert run.attempt_count == 2
    assert_nothing_ran(world, "repository_transfer_unknown")
    assert len(world.sent("write_file")) == writes
    assert len(world.sent("create")) == 1


def test_finished_transfer_is_not_repeated_after_a_crash(world: RepositoryWorld) -> None:
    worker = world.worker()

    def crash(*_: object) -> None:
        raise KeyboardInterrupt

    worker._record_transfer = crash  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(worker.run_once())
    writes = len(world.sent("write_file"))
    world.expire_lease()
    assert world.go().state is RunState.SUCCEEDED
    assert len(world.sent("write_file")) == writes
    assert world.sent() == [INSTALL, "ruff", "mypy", "pytest"]


def test_installer_asks_for_root(tmp_path: Path) -> None:
    assert bundle(tmp_path, FILES).install_command().user == "root"


def test_installer_without_root_fails_the_transfer(
    world: RepositoryWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = RepositoryBundle.install_command

    def without_root(self: RepositoryBundle) -> SandboxCommand:
        return SandboxCommand(**original(self).model_dump(exclude={"user"}))

    monkeypatch.setattr(RepositoryBundle, "install_command", without_root)
    world.go()
    assert_nothing_ran(world, "repository_transfer_failed")
    assert world.transfer_record().state is SandboxRunState.FAILED


def test_success_needs_the_recorded_transfer(world: RepositoryWorld) -> None:
    world.before_execute(
        4, lambda: world.sql("UPDATE sandbox_runs SET state = 'unknown' "
                             "WHERE idempotency_key = ?", TRANSFER_KEY)
    )
    assert_failed(world, world.go(), "verification_incomplete")


# --- Permission to transfer ---------------------------------------------------


def test_nothing_is_transferred_to_a_sandbox_that_is_not_ready(
    world: RepositoryWorld,
) -> None:
    world.provider.report_policy(SandboxNetworkPolicy(rules=()))
    world.go()
    assert_nothing_ran(world, "sandbox_not_ready")
    assert world.sent("write_file") == []
    assert world.ledger.list_runs(world.sandbox.id) == []


def test_policy_that_changed_after_provisioning_stops_the_transfer(
    world: RepositoryWorld,
) -> None:
    worker = world.worker()
    begin_run = worker.ledger.begin_run

    def weaken(*args: Any, **kwargs: Any):
        world.provider.report_policy(SandboxNetworkPolicy(rules=()))
        return begin_run(*args, **kwargs)

    worker.ledger.begin_run = weaken  # type: ignore[method-assign]
    asyncio.run(worker.run_once())
    assert_nothing_ran(world, "network_policy_unconfirmed")
    assert world.sent("write_file") == [] and world.sent() == []


INTERRUPTIONS: dict[str, tuple[Callable[[RepositoryWorld], object], str]] = {
    "revoked": (lambda w: w.revoke(), "approval_revoked"),
    "cleanup": (
        lambda w: w.ledger.request_cleanup(w.sandbox.id, "operator"),
        "sandbox_not_ready",
    ),
    "expired": (
        lambda w: w.sql("UPDATE sandbox_ledger SET expires_at = '2000-01-01T00:00:00+00:00'"),
        "sandbox_not_ready",
    ),
}


def last_write(world: RepositoryWorld) -> int:
    packed = build_bundle(world.root, world.repository.snapshot_digest, SMALL_PARTS)
    return len(packed.parts)


@pytest.mark.parametrize("reason", INTERRUPTIONS)
@pytest.mark.parametrize("last", [False, True])
def test_transfer_stops_when_permission_ends(
    world: RepositoryWorld, reason: str, last: bool
) -> None:
    action, code = INTERRUPTIONS[reason]
    number = last_write(world) if last else 1
    world.before_write(number, lambda: action(world))
    world.go()
    assert_nothing_ran(world, code)
    # The write in progress ends; no other write and no install is sent.
    assert len(world.sent("write_file")) == number and world.sent() == []


def test_approval_is_checked_when_the_transfer_is_recorded(
    world: RepositoryWorld,
) -> None:
    worker = world.worker()
    begin_run = worker.ledger.begin_run

    def late_revocation(*args: Any, **kwargs: Any):
        world.revoke()
        return begin_run(*args, **kwargs)

    worker.ledger.begin_run = late_revocation  # type: ignore[method-assign]
    asyncio.run(worker.run_once())
    assert_nothing_ran(world, "approval_revoked")
    assert world.sent("write_file") == []


@pytest.mark.parametrize("last", [False, True])
def test_cancellation_during_the_transfer(world: RepositoryWorld, last: bool) -> None:
    number = last_write(world) if last else 1
    world.before_write(number, lambda: world.executions.request_cancellation(world.run_id))
    assert world.go().state is RunState.CANCELLED
    assert len(world.sent("write_file")) == number and world.sent() == []
    assert world.sandbox.state is SandboxLedgerState.DELETED


def test_worker_that_lost_its_lease_sends_nothing_more(world: RepositoryWorld) -> None:
    newer = []

    def take_over() -> None:
        world.expire_lease()
        newer.append(world.executions.claim())

    world.before_write(1, take_over)
    asyncio.run(world.worker().run_once())
    assert world.run == newer[0]
    assert len(world.sent("write_file")) == 1 and world.sent() == []
    assert world.sandbox.state is SandboxLedgerState.READY


def test_lease_is_renewed_during_the_transfer(world: RepositoryWorld) -> None:
    async def scenario() -> None:
        worker = world.worker(renew_seconds=0.001)
        renewed = asyncio.Event()
        renew = worker.renew

        def count(run):
            renewed.set()
            return renew(run)

        worker.renew = count  # type: ignore[method-assign]
        hold = world.provider.hold_next("write_file")
        task = asyncio.create_task(worker.run_once())
        await asyncio.wait_for(hold.reached.wait(), 30)
        renewed.clear()
        await asyncio.wait_for(renewed.wait(), 30)
        hold.release.set()
        await task

    asyncio.run(scenario())
    assert world.run.state is RunState.SUCCEEDED


# --- The real install script --------------------------------------------------


def test_script_names_every_program_by_its_full_path() -> None:
    programs = (
        "cat|chown|cmp|cp|cut|find|gzip|mkdir|mv|rm|rmdir|sha256sum|sort|tar|wc"
    )
    assert re.findall(rf"(?<![\w/.-])(?:{programs})\s", INSTALL_SCRIPT) == []
    assert len(set(re.findall(rf"/usr/bin/({programs})\s", INSTALL_SCRIPT))) == 15


linux_only = pytest.mark.skipif(
    os.name == "nt" or not shutil.which("sha256sum"), reason="Needs a Linux shell."
)


class Install:
    """An upload on this computer, and the real script run on it."""

    def __init__(self, path: Path, archive: bytes, file_count: int) -> None:
        self.path = path
        self.staging, self.workspace = path / "staging", path / "workspace"
        self.trusted, self.home = path / "trusted", path / "home"
        self.script = INSTALL_SCRIPT
        self.digest = hashlib.sha256(archive).hexdigest()
        self.parts = [archive[i : i + 100] for i in range(0, len(archive), 100)]
        self.file_count = file_count
        (self.staging / "parts").mkdir(parents=True)
        for number, part in enumerate(self.parts):
            self.part(number).write_bytes(part)

    def part(self, number: int) -> Path:
        return self.staging / "parts" / f"part-{number:04}"

    def program(self, name: str, body: str) -> Path:
        """Create an executable shell script in a directory of its own."""
        target = self.path / "programs" / name
        target.parent.mkdir(exist_ok=True)
        target.write_text(f"#!/bin/sh\n{body}\n")
        target.chmod(0o755)
        return target

    def replace(self, program: str, body: str) -> None:
        assert f"/usr/bin/{program} " in self.script
        stub = self.program(program, body)
        self.script = self.script.replace(f"/usr/bin/{program} ", f"{stub} ")

    def run(self, **environment: str) -> int:
        arguments = [self.digest, str(len(self.parts)), str(self.file_count)]
        return subprocess.run(
            ["/bin/sh", "-c", self.script, "forg-install"]
            + [str(self.staging), str(self.workspace), *arguments]
            + [str(self.trusted), str(self.home), f"{os.getuid()}:{os.getgid()}"],
            env={**os.environ, **environment},
            capture_output=True,
        ).returncode

    def installed(self) -> dict[str, bytes]:
        return {
            path.relative_to(self.workspace).as_posix(): path.read_bytes()
            for path in self.workspace.rglob("*")
            if path.is_file()
        }


def install(tmp_path: Path) -> Install:
    packed = bundle(tmp_path, FILES)
    return Install(tmp_path, b"".join(packed.parts), packed.file_count)


def forged(tmp_path: Path, files: dict[str, bytes], sums: str) -> Install:
    """An upload whose archive hash is right although its contents are wrong."""
    output = BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        members = {f"files/{name}": content for name, content in files.items()}
        for name, content in {**members, "SHA256SUMS": sums.encode()}.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, BytesIO(content))
    return Install(tmp_path, output.getvalue(), len(files))


def line(name: str, content: bytes) -> str:
    return f"{hashlib.sha256(content).hexdigest()}  ./{name}\n"


@linux_only
def test_script_installs_the_repository(tmp_path: Path) -> None:
    upload = install(tmp_path)
    assert upload.run() == 0
    assert upload.installed() == FILES
    assert not upload.staging.exists()
    # FORG's own copy, which the repository's code cannot reach.
    copy = upload.trusted / "source"
    assert {
        path.relative_to(copy).as_posix(): path.read_bytes()
        for path in copy.rglob("*")
        if path.is_file()
    } == FILES
    assert upload.trusted.stat().st_mode & 0o777 == upload.home.stat().st_mode & 0o777 == 0o700


@linux_only
@pytest.mark.parametrize(
    ("damage", "code"),
    [
        (lambda u: u.part(1).unlink(), 21),
        (lambda u: u.part(99).write_bytes(b""), 21),
        (lambda u: u.part(1).write_bytes(b""), 22),
        (lambda u: setattr(u, "file_count", 9), 24),
    ],
)
def test_script_refuses_a_damaged_upload(
    tmp_path: Path, damage: Callable[[Install], object], code: int
) -> None:
    upload = install(tmp_path)
    damage(upload)
    assert upload.run() == code
    assert not upload.workspace.exists()


@linux_only
def test_script_never_replaces_a_used_workspace(tmp_path: Path) -> None:
    upload = install(tmp_path)
    upload.workspace.mkdir()
    (upload.workspace / "other").write_bytes(b"x")
    assert upload.run() == 26
    assert upload.installed() == {"other": b"x"}


@linux_only
@pytest.mark.parametrize("name", ["trusted", "home"])
def test_script_never_reuses_its_own_directories(tmp_path: Path, name: str) -> None:
    upload = install(tmp_path)
    getattr(upload, name).symlink_to(tmp_path / "elsewhere")
    assert upload.run() == 26
    assert not upload.workspace.exists()


@linux_only
@pytest.mark.parametrize(
    ("sums", "code"),
    [
        (line("a", b"1") + line("b", b"2"), 0),
        # The number of files is right in each of these.
        (line("a", b"1"), 27),
        (line("a", b"1") * 2, 27),
        (line("a", b"1") + line("b", b"2") + line("c", b"3"), 27),
        (line("a", b"1") + line("c", b"2"), 27),
        ("", 27),
        (line("a", b"1") + line("b", b"changed"), 25),
    ],
)
def test_script_needs_every_file_in_the_hash_list(
    tmp_path: Path, sums: str, code: int
) -> None:
    upload = forged(tmp_path, {"a": b"1", "b": b"2"}, sums)
    assert upload.run() == code
    assert upload.workspace.exists() is (code == 0)


@linux_only
@pytest.mark.parametrize(("call", "code"), [(1, 21), (2, 24), (3, 24), (4, 0)])
def test_script_stops_if_a_search_fails(tmp_path: Path, call: int, code: int) -> None:
    """Even if everything it printed before failing looks right."""
    upload = install(tmp_path)
    counter = tmp_path / "calls"
    upload.replace(
        "find",
        f'echo x >> "{counter}"\n/usr/bin/find "$@"\n'
        f'[ "$(wc -l < "{counter}")" -ne {call} ]',
    )
    assert upload.run() == code
    assert upload.workspace.exists() is (code == 0)
    assert len(counter.read_text().split()) == min(call, 3)


@linux_only
def test_script_uses_only_system_programs(tmp_path: Path) -> None:
    upload = install(tmp_path)
    marker = tmp_path / "ran"
    for name in ("find", "tar", "gzip", "sha256sum", "cat", "mv", "wc", "cp", "cmp"):
        upload.program(name, f'echo {name} >> "{marker}"; exec /usr/bin/{name} "$@"')
    programs = tmp_path / "programs"
    code = upload.run(
        PATH=f"{programs}:{os.environ['PATH']}",
        TAR_OPTIONS=f"--checkpoint=1 --checkpoint-action=exec={programs / 'cp'}",
    )
    assert code == 0 and upload.installed() == FILES
    assert not marker.exists()


@linux_only
@pytest.mark.parametrize("works", [True, False])
def test_script_hands_over_the_files_before_moving_them(
    tmp_path: Path, works: bool
) -> None:
    upload = install(tmp_path)
    log = tmp_path / "log"
    upload.replace(
        "chown",
        f'echo "$@" > "{log}"\n[ ! -e "{upload.workspace}" ] && {str(works).lower()}',
    )
    assert (upload.run() == 0) is works
    owner = f"{os.getuid()}:{os.getgid()}"
    assert log.read_text() == f"-R {owner} copy {upload.home}\n"
    assert upload.workspace.exists() is works
