"""Checks what FORG relies on inside one real sandbox. Nothing runs this automatically.

    python -m forg_api.execution.probe --create-one-billable-sandbox

It uses the same provisioning, transfer, ledger, and cleanup as an execution, but sends a
small test repository that is part of this file, never a user's. There is no API route:
running it needs access to the server and its credentials. Exit code 0 means that every
check passed and that the provider confirmed the deletion of the sandbox.
"""

import argparse
import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from forg_api.core.config import get_settings
from forg_api.execution.changes import (
    INSPECT_COMMAND,
    ChangeRules,
    PreparedChange,
    ProposedChange,
    ProposedChanges,
    TextEdit,
    UntrustedDiffError,
    apply,
    prepare,
    read_diff,
    read_inspection,
)
from forg_api.execution.sandbox.base import SandboxProvider
from forg_api.execution.sandbox.cleanup import SandboxCleanupService, wait_for_deletion
from forg_api.execution.sandbox.errors import SandboxError
from forg_api.execution.sandbox.factory import create_sandbox_provider
from forg_api.execution.sandbox.ledger import SandboxLedgerState, SandboxRecord
from forg_api.execution.sandbox.models import (
    RUN_USER,
    RepositorySandboxCommand,
    RootSandboxCommand,
    SandboxCommand,
    SandboxCommandResult,
)
from forg_api.execution.sandbox.provisioning import SandboxProvisioningService
from forg_api.execution.sandbox.transfer import (
    RUN_ENVIRONMENT,
    WORKSPACE_ROOT,
    RepositoryBundle,
    build_bundle,
)
from forg_api.repositories.storage import snapshot_tree_digest
from forg_api.storage.database import Database
from forg_api.storage.sandbox_repository import SandboxLedger, error_code

FIXTURE = {
    # Asks for a version that is not installed; FORG must not let it choose.
    ".tool-versions": b"node 18.0.0\n",
    "README.md": b"# Probe\r\n",
    "package.json": b'{"name": "probe", "private": true, "scripts": {"test": "node --test"}}\n',
    "src/sum.js": b"exports.sum = (a, b) => a + b;\n",
    "src/caf\u00e9.txt": b"ok\n",
    "test/sum.test.js": (
        b"const test = require('node:test');\nconst assert = require('node:assert');\n"
        b"const { sum } = require('../src/sum');\n"
        b"test('adds', () => assert.strictEqual(sum(2, 3), 5));\n"
    ),
}
OUTPUT_LIMIT = 8_192

# Each script prints one "name=value" line per fact.
_FACTS = """\
echo "user=$(/usr/bin/id -u)"
echo "system=$(. /etc/os-release; echo "$PRETTY_NAME")"
for tool in setpriv pkill git sha256sum tar find curl python3; do
  echo "$tool=$(command -v $tool)"
done
echo "git_version=$(git --version)"
echo "staging=$([ -e /var/lib/forg-transfer ] && echo present || echo removed)"
echo "trusted=$(/usr/bin/stat -c '%a %u' /var/lib/forg)"
echo "workspace=$(/usr/bin/stat -c '%a %u:%g' /workspace)"
"""
_DEFAULT_USER = """\
echo "user=$(id -un)"
echo "sudo=$(sudo -n id -u 2>/dev/null || echo refused)"
echo "node=$(command -v node)"
echo "node_real=$(readlink -f "$(command -v node)")"
echo "login_node=$(bash -lc 'command -v node' 2>/dev/null)"
echo "npm=$(command -v npm)"
echo "path=$PATH"
"""
_PRIVILEGES = """\
echo "identity=$(id -u):$(id -g)"
echo "groups=$(id -G)"
grep -E '^(NoNewPrivs|Cap(Eff|Prm|Bnd|Inh))' /proc/self/status | tr -d '\\t' | tr ':' '='
echo "sudo=$(sudo -n id -u 2>/dev/null || echo refused)"
echo "read_trusted=$(ls /var/lib/forg 2>/dev/null && echo allowed || echo refused)"
for place in /etc /usr/bin /usr/local/bin /var/lib /home/sprite /root /; do
  if (: > "$place/forg-probe") 2>/dev/null; then echo "writable=$place"; fi
done
(: > /workspace/new && rm /workspace/new) && echo "workspace=writable"
(: > "$HOME/new" && rm "$HOME/new") && echo "home=writable"
echo "variables=$(env | cut -d= -f1 | sort | tr '\\n' ' ')"
env | grep -E '(SOCKET|_ID)=' | sed 's/^/info_/; s/_ID=.*/_ID=(present)/'
command -v sprite-env >/dev/null && echo "sprite_env=$(timeout 10 sprite-env services list 2>&1 | head -c 200 | tr '\\n' ' ')"
"""
# Sprites is managed from inside through sockets. A service started that way would run as
# a user that can become root, so repository code must not reach any of them.
_SOCKETS = """\
python3 - <<'PYTHON'
import os, socket, stat
paths = {line.split()[-1] for line in open("/proc/net/unix").readlines()[1:] if line.split()[-1].startswith("/")}
paths |= {value for name, value in os.environ.items() if "SOCK" in name and value.startswith("/")}
for folder in ("/.sprite", "/.fly", "/run", "/tmp", "/home", "/var/lib"):
    for base, _, names in os.walk(folder):
        for name in names:
            path = os.path.join(base, name)
            try:
                if stat.S_ISSOCK(os.stat(path).st_mode): paths.add(path)
            except OSError: pass
for path in sorted(paths):
    outcome = "refused"
    for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM, socket.SOCK_SEQPACKET):
        try:
            with socket.socket(socket.AF_UNIX, kind) as link: link.settimeout(3); link.connect(path); outcome = "CONNECTED"
        except OSError: pass
    try: mode = oct(os.stat(path).st_mode & 0o777)
    except OSError: mode = "hidden"
    print(f"{path}={outcome} {mode}")
for port in open("/proc/net/tcp").readlines()[1:]:
    fields = port.split()
    if fields[3] == "0A": print(f"listening_{int(fields[1].split(':')[1], 16)}=uid {fields[7]}")
PYTHON
"""
_NODE = """\
echo "node=$(command -v node)"
echo "version=$(node --version 2>&1 | head -c 200)"
echo "npm=$(npm --version 2>&1 | head -c 200)"
"""
# A local server shows that this check would notice a connection that works. It runs with
# isolation, and also without it, where only the provider's policy is in the way.
_NETWORK = """\
python3 - <<'PYTHON'
import http.server, socket, ssl, threading, urllib.request
def attempt(name, action):
    try:
        print(f"{name}=REACHED {str(action())[:80]!r}")
    except Exception as error:
        print(f"{name}=blocked {type(error).__name__} {str(error)[:80]!r}")
def web(url):
    # Proxies in the environment are ignored: this asks for a direct connection.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(url, timeout=6).status
def tcp(host, port, data, tls=False):
    with socket.create_connection((host, port), 6) as link:
        link.settimeout(6)
        if tls:
            link = ssl._create_unverified_context().wrap_socket(link, server_hostname="one.one.one.one")
        link.sendall(data); answer = link.recv(4096)
        if not answer: raise ConnectionError("closed without an answer")
        # Written by the sandbox host itself, so nothing outside was reached.
        if b"x-sprite-egress-error" in answer.lower(): raise ConnectionError("denied by the host")
        return answer
def udp(host, port, data):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as link:
        link.settimeout(6); link.sendto(data, (host, port)); return link.recv(512)
def dns():
    answer = udp("8.8.8.8", 53, QUERY)
    if answer[6:8] == b"\\0\\0": raise ConnectionError(f"no address, code {answer[3] & 15}")
    return answer
class Quiet(http.server.BaseHTTPRequestHandler):
    def do_GET(self): self.send_response(204); self.end_headers()
    def log_message(self, *args): pass
server = http.server.HTTPServer(("127.0.0.1", 0), Quiet)
threading.Thread(target=server.serve_forever, daemon=True).start()
QUERY = b"\\x12\\x34\\x01\\x00\\x00\\x01\\x00\\x00\\x00\\x00\\x00\\x00\\x07example\\x03com\\x00\\x00\\x01\\x00\\x01"
REQUEST = b"GET / HTTP/1.0\\r\\nHost: one.one.one.one\\r\\n\\r\\n"
attempt("control", lambda: web(f"http://127.0.0.1:{server.server_port}/"))
attempt("name", lambda: socket.getaddrinfo("example.com", 443)[0][4])
attempt("https", lambda: web("https://example.com/"))
attempt("http", lambda: web("http://example.com/"))
attempt("registry", lambda: web("https://registry.npmjs.org/"))
attempt("address_http", lambda: tcp("1.1.1.1", 80, REQUEST))
attempt("address_https", lambda: tcp("1.1.1.1", 443, REQUEST, tls=True))
attempt("address_other_port", lambda: tcp("1.1.1.1", 853, b"x"))
attempt("ssh", lambda: tcp("140.82.121.4", 22, b"SSH-2.0-probe\\r\\n"))
attempt("udp_dns", dns)
attempt("udp_other", lambda: udp("162.159.200.123", 123, b"\\x1b" + 47 * b"\\0"))
PYTHON
"""
_COUNT = f"$(/usr/bin/pgrep -c -U {RUN_USER.partition(':')[0]} sleep)"
_LINGER = f"""\
setsid nohup sleep 300 >/dev/null 2>&1 &
sleep 0.5
echo "before={_COUNT}"
"""
_LEFT = f"""\
echo "after={_COUNT}"
"""


def _values(result: SandboxCommandResult) -> dict[str, str]:
    lines = (line.partition("=") for line in result.stdout.splitlines())
    return {name: value for name, separator, value in lines if separator}


def _network_is_blocked(values: dict[str, str]) -> bool:
    control = values.pop("control", "")
    return (
        control.startswith("REACHED")
        and len(values) == 10
        and all(value.startswith("blocked") for value in values.values())
    )


def _has_no_privileges(values: dict[str, str]) -> bool:
    none = "0000000000000000"
    return (
        values.get("identity") == RUN_USER
        and values.get("NoNewPrivs") == "1"
        and all(values.get(f"Cap{name}") == none for name in ("Eff", "Prm", "Bnd", "Inh"))
        and values.get("sudo") == values.get("read_trusted") == "refused"
        and values.get("workspace") == values.get("home") == "writable"
        and "writable" not in values
    )


@dataclass(frozen=True)
class Check:
    name: str
    command: SandboxCommand
    passed: Callable[[SandboxCommandResult], bool]


def _script(kind: type[SandboxCommand], script: str, timeout: float = 60) -> SandboxCommand:
    return kind(
        argv=("/bin/sh", "-c", script),
        working_directory=WORKSPACE_ROOT,
        environment=RUN_ENVIRONMENT if kind is RepositorySandboxCommand else {},
        timeout_seconds=timeout,
        max_output_bytes=OUTPUT_LIMIT,
    )


def _read_back(bundle: RepositoryBundle) -> Check:
    expected = "".join(
        f"{hashlib.sha256(content).hexdigest()}  {path}\n"
        for path, content in sorted(bundle.files.items())
    )
    return Check(
        "files read back from the workspace match",
        RepositorySandboxCommand(
            argv=("/usr/bin/sha256sum", "--", *sorted(bundle.files)),
            working_directory=WORKSPACE_ROOT,
            timeout_seconds=60,
            max_output_bytes=OUTPUT_LIMIT,
        ),
        lambda result: result.succeeded and result.stdout == expected,
    )


def _change(bundle: RepositoryBundle) -> PreparedChange:
    """What a model could answer: one edited, one new, and one deleted file."""
    proposal = ProposedChanges(
        summary="Add a product",
        changes=[
            ProposedChange(
                path="src/sum.js",
                action="modify",
                edits=[
                    TextEdit(
                        find="a + b;", replace="a + b;\nexports.product = (a, b) => a * b;"
                    )
                ],
            ),
            ProposedChange(
                path="test/product.test.js",
                action="create",
                content=FIXTURE["test/sum.test.js"]
                .decode()
                .replace("sum(2, 3), 5", "product(2, 3), 6")
                .replace("{ sum }", "{ product }"),
            ),
            ProposedChange(path="README.md", action="delete"),
        ],
    )
    paths = frozenset(change.path for change in proposal.changes)
    return prepare(bundle.files, apply(bundle.files, proposal, ChangeRules(paths, True)))


def _change_checks(change: PreparedChange) -> list[Check]:
    def captured(result: SandboxCommandResult) -> bool:
        try:
            return result.succeeded and len(read_diff(result.stdout, change).files) == 3
        except UntrustedDiffError:
            return False

    def unchanged(result: SandboxCommandResult) -> bool:
        try:
            return result.succeeded and read_inspection(result.stdout, change) == ([], 0)
        except UntrustedDiffError:
            return False

    return [
        Check("changes written, and their diff confirmed", change.command, captured),
        Check(
            "the changed repository passes its tests",
            _script(
                RepositorySandboxCommand,
                "node --test && [ ! -e README.md ] && [ -e test/product.test.js ]",
            ),
            lambda result: result.succeeded,
        ),
        Check("tests left the workspace as it was", INSPECT_COMMAND, unchanged),
    ]


def _checks(bundle: RepositoryBundle) -> list[Check]:
    def node(name: str, *argv: str, exit_code: int = 0) -> Check:
        return Check(
            name,
            RepositorySandboxCommand(
                argv=argv,
                working_directory=WORKSPACE_ROOT,
                environment=RUN_ENVIRONMENT,
                timeout_seconds=60,
                max_output_bytes=OUTPUT_LIMIT,
            ),
            lambda result: result.exit_code == exit_code and not result.timed_out,
        )

    return [
        Check(
            "FORG's scripts can run as root, and staging was removed",
            _script(RootSandboxCommand, _FACTS),
            lambda result: result.succeeded
            and _values(result).get("user") == "0"
            and _values(result).get("staging") == "removed"
            and _values(result).get("trusted") == "700 0"
            and _values(result).get("workspace") == f"755 {RUN_USER}",
        ),
        _read_back(bundle),
        Check(
            "what the image's default user can do (information only)",
            _script(SandboxCommand, _DEFAULT_USER),
            lambda result: result.exit_code is not None,
        ),
        Check(
            "repository code has no privileges",
            _script(RepositorySandboxCommand, _PRIVILEGES),
            lambda result: _has_no_privileges(_values(result)),
        ),
        Check(
            "repository code cannot reach a management socket",
            _script(RepositorySandboxCommand, _SOCKETS),
            lambda result: result.succeeded and "=CONNECTED" not in result.stdout,
        ),
        Check(
            "Node.js is available to repository code",
            _script(RepositorySandboxCommand, _NODE),
            lambda result: _values(result).get("version", "").startswith("v"),
        ),
        node("node --check", "node", "--check", "src/sum.js"),
        node("node --test", "node", "--test"),
        node("npm run test", "npm", "run", "test"),
        node("a failing command is reported", "node", "-e", "process.exit(3)", exit_code=3),
        *(
            Check(
                name,
                _script(kind, _NETWORK, 120),
                lambda result: _network_is_blocked(_values(result)),
            )
            for name, kind in (
                ("outbound connections fail in repository code", RepositorySandboxCommand),
                ("the provider's policy alone also blocks them", SandboxCommand),
            )
        ),
        Check(
            "a command is stopped after its time",
            _script(RepositorySandboxCommand, "sleep 300", 5),
            lambda result: result.timed_out,
        ),
        Check(
            "output is cut off at its limit",
            _script(RepositorySandboxCommand, "yes probe | head -c 200000"),
            lambda result: result.output_truncated
            and len(result.stdout.encode()) <= OUTPUT_LIMIT,
        ),
        Check(
            "a background process can be started",
            _script(RepositorySandboxCommand, _LINGER),
            lambda result: _values(result).get("before", "0") != "0",
        ),
        Check(
            "no process of repository code is left after its command",
            _script(RootSandboxCommand, _LEFT),
            lambda result: _values(result).get("after") == "0",
        ),
    ]


class Probe:
    def __init__(
        self,
        ledger: SandboxLedger,
        provider: SandboxProvider,
        report: Callable[[str], None] = print,
        *,
        grace_seconds: float = 60,
    ) -> None:
        self.ledger = ledger
        self.provider = provider
        self.report = report
        self.grace_seconds = grace_seconds
        self.failed: list[str] = []

    async def run(self) -> bool:
        with TemporaryDirectory() as folder:
            bundle = _fixture_bundle(Path(folder))
        sandbox: SandboxRecord | None = None
        try:
            sandbox = await SandboxProvisioningService(self.ledger, self.provider).provision(
                idempotency_key=f"probe:{uuid4()}", ttl_seconds=900
            )
            ready = sandbox.state is SandboxLedgerState.READY
            self._result(
                "sandbox created with a confirmed deny-all policy", ready, sandbox.last_code
            )
            if ready and await self._install(sandbox, bundle):
                for check in _checks(bundle):
                    await self._check(sandbox, check)
                await self._edit(sandbox, _change(bundle))
        finally:
            if sandbox is not None:
                await self._delete(sandbox)
        return not self.failed

    async def _install(self, sandbox: SandboxRecord, bundle: RepositoryBundle) -> bool:
        try:
            for file in bundle.uploads():
                await self.provider.write_file(sandbox.sandbox_ref, file)
        except SandboxError as error:
            self._result("test repository uploaded", False, error_code(error))
            return False
        return await self._check(
            sandbox,
            Check(
                "test repository uploaded, verified, and installed",
                bundle.install_command(),
                lambda result: result.succeeded,
            ),
        )

    async def _edit(self, sandbox: SandboxRecord, change: PreparedChange) -> None:
        try:
            await self.provider.write_file(sandbox.sandbox_ref, change.upload)
        except SandboxError as error:
            self._result("changes uploaded", False, error_code(error))
            return
        for check in _change_checks(change):
            await self._check(sandbox, check)

    async def _check(self, sandbox: SandboxRecord, check: Check) -> bool:
        record, _ = self.ledger.begin_run(sandbox.id, f"probe-{uuid4()}", check.command)
        assert check.command.timeout_seconds is not None
        try:
            async with asyncio.timeout(check.command.timeout_seconds + self.grace_seconds):
                result = await self.provider.execute(sandbox.sandbox_ref, check.command)
        except (SandboxError, TimeoutError) as error:
            self.ledger.record_run_error(record.id, error)
            self._result(check.name, False, error_code(error))
            return False
        except BaseException as error:
            self.ledger.record_run_error(record.id, error)
            raise
        self.ledger.finish_run(record.id, result)
        passed = check.passed(result)
        problem = result.error.code if result.error else None
        self._result(check.name, passed, f"exit {result.exit_code} {problem or ''}".strip())
        # The probe sends only its own scripts and files, so its output is safe to show.
        for line in (result.stdout + result.stderr).splitlines()[:90]:
            self.report(f"       {line[:300]}")
        return passed

    async def _delete(self, sandbox: SandboxRecord) -> None:
        self.ledger.request_cleanup(sandbox.id, "probe_finished")
        await wait_for_deletion(SandboxCleanupService(self.ledger, self.provider), 120)
        state = self.ledger.get(sandbox.id).state
        self._result("sandbox deletion confirmed", state is SandboxLedgerState.DELETED, state)

    def _result(self, name: str, passed: bool, detail: str | None = None) -> None:
        if not passed:
            self.failed.append(name)
        self.report(f"{'pass' if passed else 'FAIL'}   {name}{f' ({detail})' if detail else ''}")


def _fixture_bundle(root: Path) -> RepositoryBundle:
    entries: dict[str, tuple[str, str, str | None]] = {}
    for name, content in FIXTURE.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        entries[name] = ("F", name, hashlib.sha256(content).hexdigest())
        for parent in Path(name).parents:
            if (directory := parent.as_posix()) != ".":
                entries[directory] = ("D", directory, None)
    return build_bundle(root, snapshot_tree_digest(list(entries.values())))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m forg_api.execution.probe",
        description="Check FORG's assumptions in one real, billable, temporary sandbox.",
    )
    parser.add_argument("--create-one-billable-sandbox", action="store_true", required=True)
    parser.parse_args(argv)
    settings = get_settings()
    try:
        provider = create_sandbox_provider(settings)
    except SandboxError as error:
        print(error)
        return 2
    database = Database(settings.database_path)
    database.initialize()
    probe = Probe(
        SandboxLedger(database),
        provider,
        grace_seconds=settings.sprites_request_timeout_seconds + 30,
    )
    return 0 if asyncio.run(probe.run()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
