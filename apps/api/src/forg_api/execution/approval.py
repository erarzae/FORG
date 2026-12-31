"""Lets an operator review, approve, and revoke the exact commands for a task.

    python -m forg_api.execution.approval submit <task-id> <specification.json>
    python -m forg_api.execution.approval show <task-id>
    python -m forg_api.execution.approval approve <task-id> --as <identity>
    python -m forg_api.execution.approval revoke <task-id> --as <identity> --reason <text>
    python -m forg_api.execution.approval history <task-id>

``--as`` records who the operator says they are. This command cannot check it, so such an
approval shows that someone with terminal access to the backend confirmed the commands, not
who that was. It cannot start a coding execution, which its owner approves in the dashboard.
These commands use only the local database and never run anything.
"""

import argparse
from collections.abc import Sequence
import json
from pathlib import Path
import sys

from forg_api.core.config import get_settings
from forg_api.execution.specification import (
    CodingSpecification,
    MAX_SPECIFICATION_BYTES,
    SpecificationApproval,
    SpecificationError,
    StoredSpecification,
)
from forg_api.storage.database import Database
from forg_api.storage.specification_repository import SpecificationRepository


IDENTITY_HELP = "who you say you are; recorded as stated and not authenticated"


def _describe_approval(approval: SpecificationApproval) -> str:
    lines = [
        f"Revision {approval.revision} ({approval.digest})",
        f"  approved {approval.approved_at.isoformat()} "
        f"by '{approval.approved_by}' (identity not authenticated)",
    ]
    if approval.revocation is not None:
        lines.append(
            f"  REVOKED {approval.revocation.revoked_at.isoformat()} "
            f"by '{approval.revocation.revoked_by}' (identity not authenticated)\n"
            f"  reason: {json.dumps(approval.revocation.reason)}"
        )
    return "\n".join(lines)


def _describe(stored: StoredSpecification) -> str:
    specification = stored.specification
    lines = [
        f"Task:        {stored.task_id}",
        f"Revision:    {stored.revision}",
        f"Version:     {specification.specification_version}",
        f"Digest:      {stored.digest}",
        f"Executables: {', '.join(specification.allowed_executables)}",
        "Commands:",
    ]
    if isinstance(specification, CodingSpecification):
        lines.append(f"  May change: {json.dumps(list(specification.permitted_files))}")
        lines.append(f"  May delete them: {specification.allow_deletion}")
    for number, command in enumerate(specification.commands, start=1):
        lines.append(
            f"  {number}. {json.dumps(list(command.argv))}\n"
            f"     in {command.working_directory}, "
            f"at most {command.timeout_seconds} s and {command.max_output_bytes} bytes per output stream"
            f"{', REQUIRED VERIFICATION' if command.required_verification else ''}"
        )
    if stored.approval is None:
        lines.append("Not approved")
    else:
        lines.append(_describe_approval(stored.approval))
    return "\n".join(lines)


def _read(path: Path) -> bytes:
    with path.open("rb") as file:
        return file.read(MAX_SPECIFICATION_BYTES + 1)


def _confirmed(action: str, digest: str) -> bool:
    phrase = f"{action} {digest.removeprefix('sha256:')[:12]}"
    if input(f"Type '{phrase}' to {action}: ").strip() == phrase:
        return True
    print("Nothing was changed.")
    return False


def _approve(
    repository: SpecificationRepository, task_id: str, identity: str
) -> StoredSpecification | None:
    stored = repository.get_latest(task_id)
    print(_describe(stored))
    if not _confirmed("approve", stored.digest):
        return None
    return repository.approve(
        task_id, approved_by=identity, reviewed_digest=stored.digest
    )


def _revoke(
    repository: SpecificationRepository, task_id: str, identity: str, reason: str
) -> SpecificationApproval | None:
    approvals = repository.list_approvals(task_id)
    if not approvals:
        print("The task has no approval to revoke.")
        return None
    print(_describe_approval(approvals[-1]))
    print("Revoking is permanent. Running these commands would need a new revision.")
    if not _confirmed("revoke", approvals[-1].digest):
        return None
    return repository.revoke(
        task_id,
        revoked_by=identity,
        reason=reason,
        reviewed_digest=approvals[-1].digest,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m forg_api.execution.approval",
        description="Review, approve, and revoke the exact commands for a task.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    submit = commands.add_parser("submit", help="store a new, unapproved revision")
    submit.add_argument("task_id")
    submit.add_argument("file", type=Path)
    show = commands.add_parser("show", help="show the latest revision")
    show.add_argument("task_id")
    approve = commands.add_parser("approve", help="approve the latest revision")
    approve.add_argument("task_id")
    approve.add_argument("--as", dest="identity", required=True, help=IDENTITY_HELP)
    revoke = commands.add_parser(
        "revoke", help="permanently withdraw the latest revision's approval"
    )
    revoke.add_argument("task_id")
    revoke.add_argument("--as", dest="identity", required=True, help=IDENTITY_HELP)
    revoke.add_argument(
        "--reason", required=True, help="stored permanently; do not include secrets"
    )
    history = commands.add_parser("history", help="show every approval ever given")
    history.add_argument("task_id")
    options = parser.parse_args(argv)
    if options.command in ("approve", "revoke") and not sys.stdin.isatty():
        print("This needs confirmation at an interactive terminal.")
        return 1

    database = Database(get_settings().database_path)
    database.initialize()
    repository = SpecificationRepository(database)
    try:
        if options.command == "history":
            for approval in repository.list_approvals(options.task_id):
                print(_describe_approval(approval))
            return 0
        if options.command == "revoke":
            revoked = _revoke(
                repository, options.task_id, options.identity, options.reason
            )
            if revoked is None:
                return 1
            print(_describe_approval(revoked))
            return 0
        if options.command == "submit":
            stored = repository.submit(options.task_id, _read(options.file))
        elif options.command == "show":
            stored = repository.get_latest(options.task_id)
        else:
            stored = _approve(repository, options.task_id, options.identity)
    except (SpecificationError, OSError) as error:
        print(error)
        return 2
    if stored is None:
        return 1
    print(_describe(stored))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
