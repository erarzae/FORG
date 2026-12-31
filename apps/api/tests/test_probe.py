"""The sandbox probe, with a fake provider. The real one is run by hand."""

import asyncio
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from forg_api.execution import probe as module
from forg_api.execution.probe import Probe, _has_no_privileges, _network_is_blocked, main
from forg_api.execution.sandbox import RootSandboxCommand, SandboxCommand
from forg_api.execution.sandbox.fake_provider import FakeSandboxProvider
from forg_api.execution.sandbox.ledger import SandboxLedgerState
from forg_api.execution.sandbox.models import (
    ISOLATE_SCRIPT,
    RUN_USER,
    RepositorySandboxCommand,
)
from forg_api.storage.database import Database, connection_scope
from forg_api.storage.sandbox_repository import SandboxLedger

BLOCKED = {f"way-{number}": "blocked TimeoutError" for number in range(10)}
PRIVILEGES = {
    "identity": RUN_USER,
    "NoNewPrivs": "1",
    "CapEff": "0" * 16,
    "CapPrm": "0" * 16,
    "CapBnd": "0" * 16,
    "CapInh": "0" * 16,
    "sudo": "refused",
    "read_trusted": "refused",
    "workspace": "writable",
    "home": "writable",
}


def test_failed_checks_are_reported_and_the_sandbox_is_deleted(tmp_path: Path) -> None:
    database = Database(str(tmp_path / "probe.sqlite"))
    database.initialize()
    provider, lines = FakeSandboxProvider(), []
    probe = Probe(SandboxLedger(database), provider, lines.append)
    assert asyncio.run(probe.run()) is False  # The fake provider prints nothing.
    assert "pass   test repository uploaded, verified, and installed (exit 0)" in lines
    assert any(line.startswith("FAIL   outbound connections fail") for line in lines)
    assert lines[-1] == "pass   sandbox deletion confirmed (deleted)"
    with connection_scope(database) as connection:
        states = connection.execute("SELECT state FROM sandbox_ledger").fetchall()
    assert [row[0] for row in states] == [SandboxLedgerState.DELETED]


def test_nothing_is_created_without_the_explicit_option() -> None:
    with pytest.raises(SystemExit):
        main([])


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({"control": "REACHED 204", **BLOCKED}, True),
        ({"control": "blocked", **BLOCKED}, False),
        ({"control": "REACHED 204", **BLOCKED, "way-3": "REACHED 200"}, False),
        ({"control": "REACHED 204"}, False),
    ],
)
def test_one_working_connection_or_a_broken_check_fails(
    values: dict[str, str], expected: bool
) -> None:
    assert _network_is_blocked(values) is expected


@pytest.mark.parametrize(
    "change",
    [{}, {"sudo": "0"}, {"CapEff": "1" * 16}, {"CapBnd": "1" * 16}, {"writable": "/etc"}, {"NoNewPrivs": "0"}],
)
def test_any_privilege_fails(change: dict[str, str]) -> None:
    assert _has_no_privileges({**PRIVILEGES, **change}) is (change == {})


def test_repository_code_is_never_root_or_the_default_user() -> None:
    command = RepositorySandboxCommand(argv=("node", "--test"), environment={"A": "b"})
    assert command.user == RUN_USER and command.argv == ("node", "--test")
    for user in ("root", "sprite", "0:0", None):
        with pytest.raises(ValueError):
            RepositorySandboxCommand(argv=("node",), user=user)  # type: ignore[arg-type]
    for program in ("A=b", "-u", "--"):
        with pytest.raises(ValueError):
            RepositorySandboxCommand(argv=(program,))
    # Root is only what FORG's wrapper starts with, to be able to isolate the command.
    assert (command.wire_user, command.wire_environment) == ("root", {})
    assert command.wire_argv[0] == "/usr/bin/unshare"
    assert command.wire_argv[-5:] == ("forg-run", RUN_USER, "A=b", "node", "--test")
    ordinary = SandboxCommand(argv=("printf",), environment={"A": "b"})
    assert (ordinary.wire_argv, ordinary.wire_user) == (("printf",), None)
    assert ordinary.wire_environment == {"A": "b"}


def isolated(script: str, user: str = "0:0", **replaced: str) -> subprocess.CompletedProcess[str]:
    """Run the real wrapper here, as "root" of a user namespace that has only one user."""
    argv = RepositorySandboxCommand(argv=("/bin/sh", "-c", script)).wire_argv
    # The one step that a user namespace without other users does not allow.
    changes = {"--clear-groups": "--keep-groups", **replaced}
    wrapper = ISOLATE_SCRIPT
    for old, new in changes.items():
        assert old in wrapper
        wrapper = wrapper.replace(old, new)
    parts = {RUN_USER: user, ISOLATE_SCRIPT: wrapper}
    argv = tuple(parts.get(part, part) for part in argv)
    return subprocess.run(
        ["unshare", "--map-root-user", *argv],
        capture_output=True, text=True, timeout=30, env={"PATH": os.environ["PATH"], "TOKEN": "x"},
    )


namespaces = pytest.mark.skipif(
    not shutil.which("unshare")
    or subprocess.run(["unshare", "-rmn", "true"], capture_output=True).returncode != 0,
    reason="Needs Linux user namespaces.",
)


@namespaces
def test_isolated_command_has_no_sockets_network_variables_or_privileges() -> None:
    result = isolated(
        "find /run /tmp -mindepth 1 -type s | wc -l; ls /sys/class/net 2>/dev/null | wc -l >/dev/null;"
        "ip -o link | wc -l; env | cut -d= -f1 | sort | tr '\\n' ' '; echo;"
        "grep -c -E '^Cap(Eff|Bnd|Prm):.0{16}$' /proc/self/status; exit 7"
    )
    assert result.returncode == 7
    assert result.stdout.splitlines() == ["0", "1", "LANG PATH PWD ", "3"]


@namespaces
def test_processes_end_with_their_command() -> None:
    marker = f"3{os.getpid()}"
    assert isolated(f"setsid sleep {marker} >/dev/null 2>&1 & sleep 0.3; echo up").stdout == "up\n"
    time.sleep(0.2)
    assert subprocess.run(["pgrep", "-f", f"sleep {marker}"], capture_output=True).stdout == b""


@namespaces
@pytest.mark.parametrize("step", ["/usr/bin/mount", "/usr/sbin/ip", "/usr/bin/prlimit"])
def test_nothing_runs_if_a_step_of_the_isolation_fails(step: str) -> None:
    result = isolated("echo ran", **{step: "/usr/bin/false"})
    assert result.returncode != 0 and result.stdout == ""


@namespaces
def test_nothing_runs_if_root_cannot_be_given_up() -> None:
    # This user does not exist in the namespace.
    result = isolated("echo ran", user="64137:64137")
    assert result.returncode != 0 and result.stdout == ""


def test_the_test_repository_is_harmless_and_complete() -> None:
    assert json.loads(module.FIXTURE["package.json"])["scripts"] == {"test": "node --test"}
