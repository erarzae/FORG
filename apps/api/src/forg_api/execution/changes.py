"""Turns proposed edits into files that may be written, and proves what was written.

A model proposes edits; nothing it says is trusted. The edits are applied here, in memory,
to FORG's own copy of the snapshot, after checking every path against the approved list.
Two fixed scripts then rebuild the workspace in the sandbox from root's copy of the
snapshot, and let Git compare the two. Code from the repository has no part in either.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
import hashlib
import re
from typing import Literal

from pydantic import BaseModel, Field

from forg_api.execution.models import ChangedFile
from forg_api.execution.sandbox.models import (
    MAX_COMMAND_OUTPUT_BYTES,
    RUN_USER,
    STAGING_ROOT,
    RootSandboxCommand,
    SandboxFile,
)
from forg_api.execution.sandbox.transfer import (
    RUN_HOME,
    TRUSTED_ROOT,
    WITHHELD_DIRECTORIES,
    WORKSPACE_ROOT,
    contains_credential,
    pack,
)
from forg_api.repository_inspection.workspace import is_sensitive_path

MAX_PERMITTED_FILES = 20
MAX_FILE_BYTES = 256 * 1024
MAX_WRITTEN_BYTES = 512 * 1024
SCRIPT_TIMEOUT_SECONDS = 120

_PART = re.compile(r"[A-Za-z0-9_.@()\[\]+~][A-Za-z0-9_.@()\[\]+~ -]*")
# They decide which packages, or which shell for npm scripts, a later command uses.
_PACKAGE_CONTROL = {
    ".npmrc", ".yarnrc", ".yarnrc.yml", ".pnp.cjs", "npm-shrinkwrap.json",
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb",
}
_RESERVED = re.compile(r"(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\..*)?")
_ZERO = "0" * 64


def is_editable_path(value: str) -> bool:
    """Whether FORG may ever change this file, even with an approval.

    Refused are anything outside the workspace, credentials, hidden directories, which
    hold Git's own files and automation such as .github, installed packages, and what npm
    is configured by.
    """
    parts = value.split("/")
    if len(value) > 255 or not all(
        _PART.fullmatch(part)
        and part not in {".", ".."}
        and not part.endswith((" ", "."))
        and not _RESERVED.fullmatch(part)
        for part in parts
    ):
        return False
    folders, name = [part.lower() for part in parts[:-1]], parts[-1].lower()
    return not (
        any(f.startswith(".") or f in WITHHELD_DIRECTORIES or f == "node_modules" for f in folders)
        or (name.startswith(".git") and name != ".gitignore")
        or name in _PACKAGE_CONTROL
        or is_sensitive_path(value)
    )


# --- What a model may propose ---------------------------------------------------------


class TextEdit(BaseModel):
    find: str = Field(description="Exact text that occurs once in the current file.")
    replace: str


class ProposedChange(BaseModel):
    path: str
    action: Literal["create", "modify", "delete"]
    content: str | None = Field(default=None, description="The whole new file, for create.")
    edits: list[TextEdit] | None = Field(default=None, description="Only for modify.")


class ProposedChanges(BaseModel):
    summary: str
    changes: list[ProposedChange]


class ChangeRefusedError(ValueError):
    """A proposal that must not be applied. The message is FORG's own text and paths."""


@dataclass(frozen=True)
class ChangeRules:
    permitted_files: frozenset[str]
    allow_deletion: bool


def read_text(content: bytes) -> str | None:
    """Decode a file that can be shown and edited as text, or return None."""
    if len(content) > MAX_FILE_BYTES or b"\0" in content:
        return None
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _uses_crlf(text: str) -> bool:
    return "\r\n" in text and "\n" not in text.replace("\r\n", "")


def for_model(text: str) -> str:
    """Show Windows line endings as ordinary ones; ``apply`` puts them back."""
    return text.replace("\r\n", "\n") if _uses_crlf(text) else text


def apply(
    current: Mapping[str, bytes], proposal: ProposedChanges, rules: ChangeRules
) -> dict[str, bytes]:
    """Return the repository's files with every proposed change, or refuse all of them."""
    files = dict(current)
    if not proposal.changes:
        raise ChangeRefusedError("No changes were proposed.")
    seen: set[str] = set()
    for change in proposal.changes:
        path = change.path
        _require_permitted(path, rules)
        if path in seen:
            raise ChangeRefusedError(f"{path}: more than one change was proposed.")
        seen.add(path)
        if change.action == "delete":
            _delete(files, path, rules)
            continue
        if change.action == "create":
            if path in files:
                raise ChangeRefusedError(f"{path}: this file already exists; modify it.")
            if change.content is None:
                raise ChangeRefusedError(f"{path}: the content is missing.")
            text = change.content
        else:
            text = _edited(path, files.get(path), change.edits or [])
        files[path] = _checked(path, text)
    _check_layout(files)
    return files


def apply_files(
    current: Mapping[str, bytes], written: Mapping[str, str | None], rules: ChangeRules
) -> dict[str, bytes]:
    """Like ``apply``, for whole files as the agent in a sandbox returns them.

    None deletes a file. The agent is not trusted, so the same rules apply to it.
    """
    files = dict(current)
    if not written:
        raise ChangeRefusedError("No changes were proposed.")
    for path, text in written.items():
        _require_permitted(path, rules)
        if text is None:
            _delete(files, path, rules)
            continue
        if path in files:
            original = read_text(files[path])
            if original is None:
                raise ChangeRefusedError(f"{path}: only text files can be modified.")
            if _uses_crlf(original):
                text = text.replace("\r\n", "\n").replace("\n", "\r\n")
        files[path] = _checked(path, text)
    _check_layout(files)
    return files


def _require_permitted(path: str, rules: ChangeRules) -> None:
    if path not in rules.permitted_files or not is_editable_path(path):
        # The path itself is not repeated: it is the model's text.
        raise ChangeRefusedError("A change to a file that is not approved was proposed.")


def _delete(files: dict[str, bytes], path: str, rules: ChangeRules) -> None:
    if not rules.allow_deletion:
        raise ChangeRefusedError(f"{path}: deleting files is not approved.")
    if path not in files:
        raise ChangeRefusedError(f"{path}: this file does not exist.")
    del files[path]


def _edited(path: str, content: bytes | None, edits: list[TextEdit]) -> str:
    if content is None:
        raise ChangeRefusedError(f"{path}: this file does not exist; create it.")
    original = read_text(content)
    if original is None:
        raise ChangeRefusedError(f"{path}: only text files can be modified.")
    if not edits:
        raise ChangeRefusedError(f"{path}: the edits are missing.")
    text = for_model(original)
    for number, edit in enumerate(edits, start=1):
        if not edit.find or (count := text.count(edit.find)) == 0:
            raise ChangeRefusedError(f"{path}: the text of edit {number} was not found.")
        if count > 1:
            raise ChangeRefusedError(
                f"{path}: the text of edit {number} occurs {count} times; include more of it."
            )
        text = text.replace(edit.find, edit.replace)
    return text.replace("\n", "\r\n") if _uses_crlf(original) else text


def _checked(path: str, text: str) -> bytes:
    try:
        content = text.encode("utf-8")
    except UnicodeEncodeError:
        raise ChangeRefusedError(f"{path}: the content is not valid text.") from None
    if b"\0" in content:
        raise ChangeRefusedError(f"{path}: the content is not valid text.")
    if len(content) > MAX_FILE_BYTES:
        raise ChangeRefusedError(f"{path}: the new content is too large.")
    if contains_credential(content):
        raise ChangeRefusedError(f"{path}: the new content seems to contain a credential.")
    return content


def _check_layout(files: Mapping[str, bytes]) -> None:
    """A path cannot be a file and a directory, and must be unique on every system."""
    folded = {path.casefold() for path in files}
    if len(folded) != len(files):
        raise ChangeRefusedError("Two files would differ only in upper and lower case.")
    for path in folded:
        parent = path.rpartition("/")[0]
        while parent:
            if parent in folded:
                raise ChangeRefusedError("A file would be needed as a directory as well.")
            parent = parent.rpartition("/")[0]


# --- Writing them in the sandbox ------------------------------------------------------

_PRELUDE = """\
set -eu
PATH=/usr/bin:/bin
LC_ALL=C
export PATH LC_ALL
unset TAR_OPTIONS
umask 022
"""
# Exit codes: 22 archive hash, 23 unpacking, 24 unexpected entries, 25 file hashes,
# 28 the original files are not as expected, 29 the change could not be made, 31 Git.
#
# Everything is rebuilt from root's copy of the snapshot each time, so whatever code from
# the repository did to the workspace is gone, and it never influences the comparison.
APPLY_SCRIPT = _PRELUDE + """\
staging=$1 trusted=$2 workspace=$3 home=$4 digest=$5 owner=$6
cd "$staging"
printf '%s  change\\n' "$digest" | /usr/bin/sha256sum -c --status - || exit 22
/usr/bin/mkdir unpacked
/usr/bin/tar -x -I /usr/bin/gzip -f change -C unpacked \\
  --no-same-owner --no-same-permissions || exit 23
/usr/bin/find unpacked ! -type f ! -type d > special || exit 24
[ ! -s special ] || exit 24
if [ -s unpacked/SHA256SUMS ]; then
  (cd unpacked/files && /usr/bin/sha256sum -c --status --strict ../SHA256SUMS) || exit 25
fi
if [ -s unpacked/BEFORE ]; then
  before=$PWD/unpacked/BEFORE
  (cd "$trusted/source" && /usr/bin/sha256sum -c --status --strict "$before") || exit 28
fi
while IFS= read -r path; do
  [ ! -e "$trusted/source/$path" ] || exit 28
done < unpacked/CREATED
/usr/bin/rm -rf "$trusted/next" "$trusted/copy" "$trusted/git" "$trusted/empty"
/usr/bin/cp -a -T "$trusted/source" "$trusted/next"
while IFS= read -r path; do
  /usr/bin/rm -- "$trusted/next/$path" || exit 29
done < unpacked/DELETED
/usr/bin/cp -a -T unpacked/files "$trusted/next" || exit 29
cd "$trusted"
/usr/bin/rm -rf "$staging"
(cd next && /usr/bin/find . -type f -exec /usr/bin/sha256sum -- {} +) > expected
GIT_DIR=$trusted/git
HOME=$trusted/empty
GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_ATTR_NOSYSTEM=1
export GIT_DIR HOME GIT_CONFIG_NOSYSTEM GIT_CONFIG_GLOBAL GIT_ATTR_NOSYSTEM
/usr/bin/mkdir empty
/usr/bin/git init -q --object-format=sha256 --template= || exit 31
/usr/bin/mkdir -p git/info
echo '* -text -filter -ident -working-tree-encoding diff' > git/info/attributes
tree() {
  /usr/bin/rm -f "$trusted/git/index"
  (cd "$1" && /usr/bin/git --work-tree=. -c core.autocrlf=false -c core.fileMode=false \\
    -c core.excludesFile=/dev/null add -A -f . && /usr/bin/git write-tree)
}
old=$(tree source) || exit 31
new=$(tree next) || exit 31
/usr/bin/cp -a -T next copy
/usr/bin/rm -rf "$workspace" "$home"
/usr/bin/mkdir -m 0700 "$home"
/usr/bin/chown -R "$owner" copy "$home"
/usr/bin/mv -T copy "$workspace"
/usr/bin/git diff --raw --patch --no-abbrev --full-index --no-renames --no-ext-diff \\
  --no-textconv --no-color "$old" "$new" || exit 31
"""
# Reads only the names in root's own list. A link or a pipe in place of a file at most
# makes this fail or run out of time.
INSPECT_SCRIPT = _PRELUDE + """\
trusted=$1 workspace=$2
cd "$workspace"
code=0
/usr/bin/timeout 60 /usr/bin/sha256sum -c --quiet "$trusted/expected" \\
  > "$trusted/report" 2>/dev/null || code=$?
[ "$code" -le 1 ] || exit 30
echo "files=$(/usr/bin/find . -type f | /usr/bin/wc -l)"
/usr/bin/head -c 30000 "$trusted/report"
"""


@dataclass(frozen=True)
class PreparedChange:
    """Everything that will differ from the snapshot, ready to be written and checked."""

    file_count: int
    # path -> (status letter, old Git object, new Git object), as Git must report it.
    expected: Mapping[str, tuple[str, str, str]] = field(repr=False)
    archive: bytes = field(repr=False)

    @property
    def upload(self) -> SandboxFile:
        return SandboxFile(path=f"{STAGING_ROOT}/change", content=self.archive)

    @property
    def command(self) -> RootSandboxCommand:
        digest = hashlib.sha256(self.archive).hexdigest()
        return RootSandboxCommand(
            argv=(
                *("/bin/sh", "-c", APPLY_SCRIPT, "forg-apply"),
                *(STAGING_ROOT, TRUSTED_ROOT, WORKSPACE_ROOT, RUN_HOME, digest, RUN_USER),
            ),
            timeout_seconds=SCRIPT_TIMEOUT_SECONDS,
            max_output_bytes=MAX_COMMAND_OUTPUT_BYTES,
        )


INSPECT_COMMAND = RootSandboxCommand(
    argv=("/bin/sh", "-c", INSPECT_SCRIPT, "forg-inspect", TRUSTED_ROOT, WORKSPACE_ROOT),
    timeout_seconds=SCRIPT_TIMEOUT_SECONDS,
    max_output_bytes=64 * 1024,
)


def prepare(original: Mapping[str, bytes], changed: Mapping[str, bytes]) -> PreparedChange:
    """Describe the difference between the snapshot and the changed files."""
    written = {p: c for p, c in changed.items() if original.get(p) != c}
    deleted = sorted(original.keys() - changed.keys())
    created = sorted(written.keys() - original.keys())
    if not written and not deleted:
        raise ChangeRefusedError("The proposed changes leave every file as it was.")
    if sum(len(content) for content in written.values()) > MAX_WRITTEN_BYTES:
        raise ChangeRefusedError("The changes are too large.")
    before = "".join(
        f"{hashlib.sha256(original[path]).hexdigest()}  ./{path}\n"
        for path in sorted({*written, *deleted} - {*created})
    )
    folders = {
        parent
        for path in written
        for parent in _parents(path)
    }
    archive = pack(
        sorted(folders),
        written,
        {
            "BEFORE": before.encode(),
            "CREATED": "".join(f"{path}\n" for path in created).encode(),
            "DELETED": "".join(f"{path}\n" for path in deleted).encode(),
        },
    )
    expected = {
        path: (
            "D" if path in deleted else "A" if path in created else "M",
            _ZERO if path in created else _git_object(original[path]),
            _ZERO if path in deleted else _git_object(changed[path]),
        )
        for path in {*written, *deleted}
    }
    return PreparedChange(file_count=len(changed), expected=expected, archive=archive)


def _parents(path: str) -> list[str]:
    parts = path.split("/")[:-1]
    return ["/".join(parts[: index + 1]) for index in range(len(parts))]


def _git_object(content: bytes) -> str:
    return hashlib.sha256(b"blob %d\0" % len(content) + content).hexdigest()


class UntrustedDiffError(ValueError):
    """What Git reported is not exactly what FORG wrote."""


@dataclass(frozen=True)
class CapturedDiff:
    files: tuple[ChangedFile, ...]
    text: str = field(repr=False)


_RAW = re.compile(r":([0-7]{6}) ([0-7]{6}) ([0-9a-f]{64}) ([0-9a-f]{64}) ([AMD])\t(.+)")
_MODES = {"A": ("000000", "100644"), "M": ("100644", "100644"), "D": ("100644", "000000")}
_ACTIONS = {"A": "created", "M": "modified", "D": "deleted"}


def read_diff(output: str, change: PreparedChange) -> CapturedDiff:
    """Accept Git's answer only if it describes exactly the bytes that FORG sent.

    Git names each file's content by its hash, so comparing those compares the contents.
    """
    raw, separator, patch = output.partition("\n\n")
    reported: dict[str, tuple[str, str, str]] = {}
    for line in raw.splitlines():
        match = _RAW.fullmatch(line)
        if match is None or match[6] in reported or (match[1], match[2]) != _MODES[match[5]]:
            raise UntrustedDiffError("Git reported something unexpected.")
        reported[match[6]] = (match[5], match[3], match[4])
    if not separator or reported != change.expected:
        raise UntrustedDiffError("Git reported other contents than FORG wrote.")

    # Inside a file's part every line starts with a space, "+", "-", "@", or "\".
    sections = re.split(r"(?m)^(?=diff --git )", patch)
    files = []
    if sections[0] or len(sections) - 1 != len(reported):
        raise UntrustedDiffError("The diff does not match the list of changed files.")
    for path, section in zip(sorted(reported), sections[1:], strict=True):
        if not section.startswith(f"diff --git a/{path} b/{path}\n"):
            raise UntrustedDiffError("The diff does not match the list of changed files.")
        body = section.partition("\n@@ ")[2].split("\n")[1:]
        files.append(
            ChangedFile(
                path=path,
                action=_ACTIONS[reported[path][0]],
                added_lines=sum(line.startswith("+") for line in body),
                removed_lines=sum(line.startswith("-") for line in body),
            )
        )
    return CapturedDiff(files=tuple(files), text=patch)


def read_inspection(output: str, change: PreparedChange) -> tuple[list[str], int]:
    """Return which files the checks altered, and how many files they left behind."""
    first, _, report = output.partition("\n")
    match = re.fullmatch(r"files=([0-9]+)", first)
    if match is None:
        raise UntrustedDiffError("The workspace could not be inspected.")
    altered = []
    missing = 0
    for line in report.splitlines():
        name, separator, reason = line.rpartition(": FAILED")
        if separator:
            missing += reason == " open or read"
            altered.append(name.removeprefix("\\").removeprefix("./"))
    return altered, max(0, int(match[1]) + missing - change.file_count)
