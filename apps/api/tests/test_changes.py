"""Applying proposed edits, and the real scripts and Git that write and compare them."""

import os
from pathlib import Path
import subprocess

import pytest

from forg_api.execution import changes as module
from forg_api.execution.changes import (
    APPLY_SCRIPT,
    INSPECT_SCRIPT,
    ChangeRefusedError,
    ChangeRules,
    ProposedChanges,
    UntrustedDiffError,
    apply,
    is_editable_path,
    prepare,
    read_diff,
    read_inspection,
)

FILES = {
    "README.md": b"# Shop\r\nold\r\n",
    "src/cart.js": b"const a = 1;\nconst b = 1;\n",
    "src/old.js": b"gone\n",
    "app/[slug]/page (1).tsx": b"no newline at the end",
    ".gitattributes": b"*.js filter=evil diff=evil binary\n",
    ".gitignore": b"*\n",
    "logo.png": bytes(range(256)),
}
RULES = ChangeRules(frozenset({*FILES, "src/new/deep.js"}) - {".gitattributes"}, True)


def proposal(*changes: dict) -> ProposedChanges:
    return ProposedChanges.model_validate({"summary": "x", "changes": changes})


def modify(path: str, find: str, replace: str) -> dict:
    return {"path": path, "action": "modify", "edits": [{"find": find, "replace": replace}]}


def create(path: str, content: str) -> dict:
    return {"path": path, "action": "create", "content": content}


ALL_KINDS = proposal(
    modify("README.md", "old\n", "new\nlines\n"),
    modify("src/cart.js", "const b = 1;", "const b = 2; // diff --git a/x b/x"),
    modify("app/[slug]/page (1).tsx", "no newline", "still no newline"),
    create("src/new/deep.js", "diff --git a/y b/y\n-- not a header\n\u00e9\n"),
    {"path": "src/old.js", "action": "delete"},
)


# --- Proposals ----------------------------------------------------------------


def test_edits_keep_everything_else_and_the_line_endings() -> None:
    result = apply(FILES, ALL_KINDS, RULES)
    assert result["README.md"] == b"# Shop\r\nnew\r\nlines\r\n"
    assert result["src/cart.js"].startswith(b"const a = 1;\nconst b = 2;")
    assert "src/old.js" not in result and "src/new/deep.js" in result
    assert result["logo.png"] == FILES["logo.png"]
    assert FILES["README.md"] == b"# Shop\r\nold\r\n"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (create("other.js", "x"), "not approved"),
        (create("../x.js", "x"), "not approved"),
        (create("src/cart.js", "x"), "already exists"),
        ({"path": "src/new/deep.js", "action": "create"}, "missing"),
        (modify("src/new/deep.js", "a", "b"), "does not exist"),
        (modify("src/cart.js", "nowhere", "b"), "not found"),
        (modify("src/cart.js", "", "b"), "not found"),
        (modify("src/cart.js", "const", "let"), "occurs 2 times"),
        ({"path": "src/cart.js", "action": "modify"}, "edits are missing"),
        (modify("logo.png", "a", "b"), "only text files"),
        ({"path": "src/new/deep.js", "action": "delete"}, "does not exist"),
        (create("src/new/deep.js", "a\0b"), "not valid text"),
        (create("src/new/deep.js", "x" * (module.MAX_FILE_BYTES + 1)), "too large"),
        (create("src/new/deep.js", "ghp_" + "a1" * 18), "credential"),
        (create("src/new/deep.js", "-----BEGIN RSA PRIVATE KEY-----"), "credential"),
    ],
)
def test_unsafe_or_unclear_proposals_change_nothing(change: dict, message: str) -> None:
    before = dict(FILES)
    with pytest.raises(ChangeRefusedError, match=message):
        apply(FILES, proposal(modify("README.md", "old", "new"), change), RULES)
    assert FILES == before


def test_deletion_repetition_and_emptiness_are_refused() -> None:
    delete = {"path": "src/old.js", "action": "delete"}
    with pytest.raises(ChangeRefusedError, match="not approved"):
        apply(FILES, proposal(delete), ChangeRules(RULES.permitted_files, False))
    with pytest.raises(ChangeRefusedError, match="more than one"):
        apply(FILES, proposal(delete, delete), RULES)
    with pytest.raises(ChangeRefusedError, match="No changes"):
        apply(FILES, proposal(), RULES)
    with pytest.raises(ChangeRefusedError, match="as it was"):
        prepare(FILES, dict(FILES))


@pytest.mark.parametrize("path", ["readme.MD", "src/cart.js/x.js"])
def test_paths_that_collide_are_refused(path: str) -> None:
    with pytest.raises(ChangeRefusedError):
        apply(FILES, proposal(create(path, "x")), ChangeRules(frozenset({path}), True))


@pytest.mark.parametrize(
    ("path", "allowed"),
    [
        ("server.js", True),
        ("src/app/[slug]/(group)/page.tsx", True),
        (".gitignore", True),
        (".eslintrc.json", True),
        ("a b.txt", True),
        *((path, False) for path in (
            "", ".", "..", "/etc/passwd", "../x", "a/../b", "a//b", "a/", "a\\b", "a\nb",
            "-rf", "src/-x", "a:b", "x. ", "NUL", "aux.js", "caf\u00e9.js", '"q"',
            ".git/config", ".git", ".gitattributes", ".gitmodules", ".github/workflows/ci.yml",
            ".husky/pre-commit", ".vscode/tasks.json", "node_modules/x/index.js",
            ".env", ".env.example", ".npmrc", "package-lock.json", "web/yarn.lock", "secrets/a.js", "id_rsa", "x" * 256,
        )),
    ],
)
def test_which_files_can_ever_be_edited(path: str, allowed: bool) -> None:
    assert is_editable_path(path) is allowed


# --- The real scripts ---------------------------------------------------------


class Sandbox:
    """The directories of a sandbox on this computer, and the scripts run on them."""

    def __init__(self, path: Path) -> None:
        self.path = path
        for name, content in FILES.items():
            for root in ("trusted/source", "workspace"):
                target = path / root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
        (path / "home").mkdir()

    def write(self, change: module.PreparedChange, script: str = APPLY_SCRIPT, digest: str = ""):
        staging = self.path / "staging"
        staging.mkdir(exist_ok=True)
        (staging / "change").write_bytes(change.archive)
        places = [str(self.path / n) for n in ("staging", "trusted", "workspace", "home")]
        return self.run(
            script, *places, digest or change.command.argv[-2], f"{os.getuid()}:{os.getgid()}"
        )

    def inspect(self):
        return self.run(INSPECT_SCRIPT, str(self.path / "trusted"), str(self.path / "workspace"))

    def run(self, script: str, *arguments: str):
        return subprocess.run(
            ["/bin/sh", "-c", script, "forg", *arguments], capture_output=True, timeout=60
        )

    def files(self, root: str = "workspace") -> dict[str, bytes]:
        base = self.path / root
        return {
            p.relative_to(base).as_posix(): p.read_bytes() for p in base.rglob("*") if p.is_file()
        }


linux_only = pytest.mark.skipif(not Path("/usr/bin/git").exists(), reason="Needs Linux and Git.")


@pytest.fixture
def sandbox(tmp_path: Path) -> Sandbox:
    return Sandbox(tmp_path)


@linux_only
def test_git_reports_exactly_what_was_written(sandbox: Sandbox, tmp_path: Path) -> None:
    changed = apply(FILES, ALL_KINDS, RULES)
    change = prepare(FILES, changed)
    result = sandbox.write(change)
    assert (result.returncode, result.stderr) == (0, b"")
    assert sandbox.files() == changed and sandbox.files("trusted/source") == FILES
    diff = read_diff(result.stdout.decode(), change)
    assert [(f.path, f.action, f.added_lines, f.removed_lines) for f in diff.files] == [
        ("README.md", "modified", 2, 1),
        ("app/[slug]/page (1).tsx", "modified", 1, 1),
        ("src/cart.js", "modified", 1, 1),
        ("src/new/deep.js", "created", 3, 0),
        ("src/old.js", "deleted", 0, 1),
    ]
    # The diff is a real one: Git can apply it to the original files.
    copy = tmp_path / "copy"
    for name, content in FILES.items():
        (copy / name).parent.mkdir(parents=True, exist_ok=True)
        (copy / name).write_bytes(content)
    subprocess.run(
        ["git", "apply", "--whitespace=nowarn", "-"],
        cwd=copy, input=diff.text.encode(), check=True,
        env={"PATH": "/usr/bin", "GIT_CEILING_DIRECTORIES": str(tmp_path)},
    )
    assert {p.relative_to(copy).as_posix(): p.read_bytes() for p in copy.rglob("*") if p.is_file()} == changed


@linux_only
def test_a_second_round_starts_from_the_snapshot(sandbox: Sandbox, tmp_path: Path) -> None:
    first = prepare(FILES, apply(FILES, proposal(create("src/new/deep.js", "1\n")), RULES))
    assert sandbox.write(first).returncode == 0
    # What code from the repository might leave behind.
    workspace = tmp_path / "workspace"
    (workspace / "src/cart.js").unlink()
    (workspace / "src/cart.js").symlink_to("/etc/passwd")
    (workspace / ".git").mkdir()
    (workspace / ".git/config").write_text("[core]\n fsmonitor = touch /tmp/owned\n")
    (tmp_path / "home/left").write_text("x")
    changed = apply(FILES, proposal(modify("src/cart.js", "a = 1", "a = 3")), RULES)
    second = prepare(FILES, changed)
    result = sandbox.write(second)
    assert result.returncode == 0 and sandbox.files() == changed
    assert [f.path for f in read_diff(result.stdout.decode(), second).files] == ["src/cart.js"]
    assert list((tmp_path / "home").iterdir()) == []


@linux_only
def test_damage_or_surprises_leave_the_workspace_alone(sandbox: Sandbox, tmp_path: Path) -> None:
    change = prepare(FILES, apply(FILES, ALL_KINDS, RULES))
    before = sandbox.files()
    assert sandbox.write(change, digest="0" * 64).returncode == 22
    source = tmp_path / "trusted/source"
    (source / "README.md").write_bytes(b"other")
    assert sandbox.write(change).returncode == 28
    (source / "README.md").write_bytes(FILES["README.md"])
    (tmp_path / "staging/unpacked").rename(tmp_path / "old")
    (source / "src/new").mkdir()
    (source / "src/new/deep.js").write_bytes(b"already here")
    assert sandbox.write(change).returncode == 28
    assert sandbox.files() == before


@linux_only
def test_inspection_finds_what_checks_changed(sandbox: Sandbox, tmp_path: Path) -> None:
    change = prepare(FILES, apply(FILES, ALL_KINDS, RULES))
    assert sandbox.write(change).returncode == 0
    assert read_inspection(sandbox.inspect().stdout.decode(), change) == ([], 0)
    workspace = tmp_path / "workspace"
    (workspace / "src/cart.js").write_text("replaced")
    (workspace / "logo.png").unlink()
    (workspace / "coverage").mkdir()
    (workspace / "coverage/x: FAILED").write_text("x")
    altered, created = read_inspection(sandbox.inspect().stdout.decode(), change)
    assert (sorted(altered), created) == (["logo.png", "src/cart.js"], 1)


# --- Reading the diff ---------------------------------------------------------


def forged() -> tuple[str, module.PreparedChange]:
    changed = apply(FILES, proposal(modify("src/cart.js", "a = 1", "a = 3")), RULES)
    change = prepare(FILES, changed)
    status, old, new = change.expected["src/cart.js"]
    return (
        f":100644 100644 {old} {new} {status}\tsrc/cart.js\n\n"
        "diff --git a/src/cart.js b/src/cart.js\n--- a/src/cart.js\n+++ b/src/cart.js\n"
        "@@ -1,2 +1,2 @@\n-const a = 1;\n+const a = 3;\n const b = 1;\n",
        change,
    )


def test_a_diff_of_anything_else_is_refused() -> None:
    output, change = forged()
    assert read_diff(output, change).files[0].added_lines == 1
    _, old, new = change.expected["src/cart.js"]
    for wrong in (
        "",
        output.replace(new, "0" * 64),
        output.replace(old, new),
        output.replace(":100644 100644", ":100644 120000"),
        output.replace(":100644 100644", ":100644 100755"),
        output.replace("\tsrc/cart.js", "\tsrc/other.js"),
        output.replace("diff --git a/src/cart.js", "diff --git a/src/fake.js"),
        output + "diff --git a/z b/z\n",
        output.split("\n\n")[0] + "\n\n",
        output.replace("\n\n", "\nnoise\n\n", 1),
    ):
        with pytest.raises(UntrustedDiffError):
            read_diff(wrong, change)


def test_an_unreadable_inspection_is_refused() -> None:
    with pytest.raises(UntrustedDiffError):
        read_inspection("nonsense", forged()[1])
