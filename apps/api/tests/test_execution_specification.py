from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
from threading import Barrier
from typing import Any

import pytest

from forg_api.agent.models import TaskCreate, TaskPlan
from forg_api.agent.state import TaskStatus
from forg_api.agent.task_manager import InvalidTaskTransitionError, TaskManager
from forg_api.core.config import get_settings
from forg_api.execution import approval as approval_module
from forg_api.execution import specification as specification_module
from forg_api.execution.sandbox import fake_provider, sprites_provider
from forg_api.execution.specification import (
    MAX_OUTPUT_BYTES,
    MAX_TIMEOUT_SECONDS,
    SpecificationConflictError,
    SpecificationIntegrityError,
    SpecificationInvalidError,
    SpecificationNotApprovedError,
    SpecificationNotFoundError,
    SpecificationRevokedError,
    parse_specification,
)
from forg_api.storage.database import CURRENT_SCHEMA_VERSION, Database, connection_scope
from forg_api.storage.specification_repository import SpecificationRepository
from forg_api.storage.task_repository import TaskRepository

NOW = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)
TABLES = (
    "execution_specifications",
    "execution_specification_approvals",
    "execution_specification_revocations",
)


def command(*argv: str, **changes: Any) -> dict[str, Any]:
    return {
        "argv": list(argv or ("pytest", "-q")),
        "working_directory": ".",
        "timeout_seconds": 60,
        "max_output_bytes": 65536,
        "required_verification": True,
        **changes,
    }


def spec(*commands: dict[str, Any], **changes: Any) -> str:
    chosen = list(commands or (command(),))
    return json.dumps(
        {
            "specification_version": 1,
            "allowed_executables": sorted({c["argv"][0] for c in chosen if c["argv"]}),
            "commands": chosen,
            **changes,
        }
    )


def plan(**changes: Any) -> TaskPlan:
    return TaskPlan.model_validate(
        {
            "summary": "Fix it",
            "requirements": [],
            "repository_facts": [],
            "assumptions": [],
            "files_likely_affected": [],
            "implementation_steps": [{"order": 1, "action": "Change the code."}],
            "potential_risks": [],
            "verification_strategy": ["Run the tests."],
            "clarifying_questions": [],
            **changes,
        }
    )


@pytest.fixture
def database(tmp_path: Path) -> Database:
    database = Database(str(tmp_path / "specification.sqlite"))
    database.initialize()
    return database


@pytest.fixture
def tasks(database: Database) -> TaskManager:
    return TaskManager(TaskRepository(database))


@pytest.fixture
def repository(database: Database) -> SpecificationRepository:
    return SpecificationRepository(database, clock=lambda: NOW)


def planned(tasks: TaskManager, **changes: Any) -> str:
    task = tasks.submit(TaskCreate(description="Fix it"))
    tasks.transition(task.id, TaskStatus.ANALYZING)
    tasks.transition(task.id, TaskStatus.PLANNING)
    tasks.save_plan(task.id, plan(**changes))
    return task.id


@pytest.fixture
def task_id(tasks: TaskManager) -> str:
    return planned(tasks)


def approve(repository: SpecificationRepository, task_id: str, content: str | None = None):
    stored = repository.submit(task_id, content or spec())
    return repository.approve(
        task_id, approved_by="ada@example.com", reviewed_digest=stored.digest
    )


def tamper(database: Database, statement: str, *values: object) -> None:
    """Write as someone with full access to the database file could."""
    with connection_scope(database) as connection:
        triggers = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger' "
            "AND name LIKE 'trg_execution_specification%'"
        ).fetchall()
        for (name,) in triggers:
            connection.execute(f"DROP TRIGGER {name}")
        connection.commit()
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute(statement, values)


# --- Validation ---------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ("pytest",),
        ("pytest", "-q", "--tb=short", "--maxfail=1", "tests"),
        ("pytest", "tests/test_a.py::TestThing::test_one"),
        ("python", "-m", "pytest", "apps/api/tests"),
        ("python", "-m", "unittest", "-v"),
        ("python", "-m", "compileall", "-q", "src"),
        ("ruff", "check", "."),
        ("ruff", "format", "--check", "src"),
        ("mypy", "--strict", "src/pkg"),
    ],
)
def test_supported_commands_are_accepted(argv: tuple[str, ...]) -> None:
    assert parse_specification(spec(command(*argv))).commands[0].argv == argv


@pytest.mark.parametrize(
    "argv",
    [
        ("sh", "-c", "pytest"),
        ("bash", "-lc", "pytest"),
        ("cmd", "/c", "pytest"),
        ("powershell", "pytest"),
        ("env", "pytest"),
        ("sudo", "pytest"),
        ("npm", "test"),
        ("make", "test"),
        ("git", "push"),
        ("curl", "example.com"),
        ("/usr/bin/pytest",),
        ("./pytest",),
        ("PYTEST",),
        ("pytest ",),
        ("pytest -q",),
        ("",),
        ("python",),
        ("python", "script.py"),
        ("python", "-c", "print(1)"),
        ("python", "-m", "pip", "install", "x"),
        ("python", "-m", "http.server"),
        ("python", "-mpytest"),
        ("python", "-I", "-m", "pytest"),
        ("ruff",),
        ("ruff", "check", "--fix"),
        ("ruff", "check", "--exit-zero"),
        ("ruff", "format", "src"),
        ("ruff", "server"),
        ("pytest", "--collect-only"),
        ("pytest", "-p", "evil"),
        ("pytest", "-c", "other.ini"),
        ("pytest", "-o", "addopts=-p evil"),
        ("pytest", "--rootdir=/"),
        ("pytest", "--maxfail=0"),
        ("pytest", "--tb=short\n"),
        ("pytest", "--"),
        ("pytest", "@arguments.txt"),
        ("mypy", "@arguments.txt"),
        ("pytest", "../other"),
        ("pytest", "tests/../../other"),
        ("pytest", "/etc"),
        ("pytest", "~/x"),
        ("pytest", "C:/x"),
        ("pytest", "a\\b"),
        ("pytest", ".git"),
        ("pytest", "a//b"),
        ("pytest", "a/"),
        ("pytest", "tests;id"),
        ("pytest", "$(id)"),
        ("pytest", "`id`"),
        ("pytest", "a|b"),
        ("pytest", "a b"),
        ("pytest", "a\x00"),
        ("pytest", "a\n"),
        ("pytest", "tést"),
        ("pytest", "../x::test"),
        ("pytest", "a.py::"),
        ("pytest", "a.py::test;id"),
        ("mypy", "a.py::test"),
        ("pytest", ""),
        ("pytest", "a" * 256),
    ],
)
def test_unsupported_commands_and_arguments_are_rejected(argv: tuple[str, ...]) -> None:
    with pytest.raises(SpecificationInvalidError):
        parse_specification(spec(command(*argv)))


@pytest.mark.parametrize(
    "changes",
    [
        {"argv": []},
        {"argv": "pytest -q"},
        {"argv": ["pytest", 1]},
        {"argv": ["pytest", None]},
        {"argv": ["pytest", *["tests"] * 64]},
        {"working_directory": ""},
        {"working_directory": "/srv"},
        {"working_directory": ".."},
        {"working_directory": "a/../.."},
        {"working_directory": "a\\b"},
        {"working_directory": "C:"},
        {"working_directory": None},
        {"timeout_seconds": 0},
        {"timeout_seconds": -1},
        {"timeout_seconds": 601},
        {"timeout_seconds": 1.5},
        {"timeout_seconds": "60"},
        {"timeout_seconds": True},
        {"timeout_seconds": None},
        {"max_output_bytes": 0},
        {"max_output_bytes": 1024 * 1024 + 1},
        {"required_verification": False},
        {"required_verification": "true"},
        {"environment": {"PYTHONPATH": "x"}},
        {"shell": True},
    ],
)
def test_malformed_command_fields_are_rejected(changes: dict[str, Any]) -> None:
    content = spec(command(**changes), allowed_executables=["pytest"])
    with pytest.raises(SpecificationInvalidError):
        parse_specification(content)


@pytest.mark.parametrize("field", list(command()))
def test_no_command_field_has_a_default(field: str) -> None:
    item = command()
    del item[field]
    content = json.dumps(
        {
            "specification_version": 1,
            "allowed_executables": ["pytest"],
            "commands": [item],
        }
    )
    with pytest.raises(SpecificationInvalidError):
        parse_specification(content)


@pytest.mark.parametrize(
    "content",
    [
        "",
        "not json",
        "[]",
        "{}",
        spec(specification_version=2),
        spec(specification_version="1"),
        spec(specification_version=None),
        spec(commands=[]),
        spec(allowed_executables=[]),
        spec(allowed_executables=["pytest", "ruff"]),
        spec(allowed_executables=["pytest", "pytest"]),
        spec(command("sh"), allowed_executables=["sh"]),
        spec(digest="sha256:claimed"),
        spec(approved=True),
        spec(command(), command("ruff", "check", required_verification=False)),
        pytest.param(spec(*[command()] * 21), id="too-many-commands"),
        spec(*[command(timeout_seconds=600)] * 6),
        pytest.param(spec() + " " * 65536, id="oversized"),
    ],
)
def test_malformed_specifications_are_rejected(content: str) -> None:
    with pytest.raises(SpecificationInvalidError):
        parse_specification(content)


def test_rejections_do_not_repeat_the_input() -> None:
    with pytest.raises(SpecificationInvalidError) as captured:
        parse_specification(spec(command("pytest", "--token=private-value")))
    assert "commands.0.argv" in str(captured.value)
    assert "private-value" not in str(captured.value) + repr(captured.value.__context__)


def test_limits_fit_the_sandbox_adapters() -> None:
    assert MAX_TIMEOUT_SECONDS <= sprites_provider.MAX_COMMAND_TIMEOUT_SECONDS
    assert MAX_TIMEOUT_SECONDS <= fake_provider.MAX_COMMAND_TIMEOUT_SECONDS
    assert MAX_OUTPUT_BYTES <= sprites_provider.MAX_OUTPUT_BYTES


# --- Digest -------------------------------------------------------------------


def test_digest_ignores_formatting_but_no_meaning(
    repository: SpecificationRepository, tasks: TaskManager, task_id: str
) -> None:
    two = (command("ruff", "check", required_verification=False), command())
    first = repository.submit(task_id, spec(*two))
    reordered = json.dumps(
        dict(reversed(json.loads(spec(*two, allowed_executables=["ruff", "pytest"])).items())),
        indent=4,
    )
    assert repository.submit(task_id, reordered) == first
    assert first.digest.startswith("sha256:") and len(first.digest) == 71

    changed = [
        spec(two[0], command(timeout_seconds=61)),
        spec(two[0], command(max_output_bytes=65537)),
        spec(two[0], command(working_directory="apps")),
        spec(two[0], command("pytest", "-v")),
        spec({**two[0], "required_verification": True}, two[1]),
        spec(command(), command("ruff", "check")),
        spec(two[1]),
    ]
    digests = {repository.submit(task_id, content).digest for content in changed}
    assert len(digests | {first.digest}) == len(changed) + 1
    # The same commands for another task are different work.
    assert repository.submit(planned(tasks), spec(*two)).digest != first.digest


def test_digest_is_stable_across_releases() -> None:
    document = specification_module.canonical_document(
        parse_specification(spec()),
        task_id="task-1",
        revision=3,
        plan_digest="sha256:plan",
        repository_snapshot_digest=None,
    )
    assert document == (
        '{"plan_digest":"sha256:plan","repository_snapshot_digest":null,'
        '"revision":3,'
        '"specification":{"allowed_executables":["pytest"],"commands":[{'
        '"argv":["pytest","-q"],"max_output_bytes":65536,"required_verification":true,'
        '"timeout_seconds":60,"working_directory":"."}],"specification_version":1},'
        '"task_id":"task-1"}'
    )


# --- Approval -----------------------------------------------------------------


def test_approval_records_who_when_and_what(
    repository: SpecificationRepository, database: Database, task_id: str
) -> None:
    stored = repository.submit(task_id, spec())
    assert stored.revision == 1 and stored.approval is None
    with pytest.raises(SpecificationNotApprovedError):
        repository.require_approved(task_id)

    approved = repository.approve(
        task_id, approved_by="ada@example.com", reviewed_digest=stored.digest
    )
    assert approved.approval is not None
    assert approved.approval.model_dump() == {
        "revision": 1,
        "approved_by_user_id": None,
        "revocation": None,
        "digest": stored.digest,
        "approved_by": "ada@example.com",
        "approved_at": NOW,
    }
    # A new process sees the same thing.
    reopened = SpecificationRepository(Database(database.path))
    assert reopened.require_approved(task_id) == approved
    with pytest.raises(SpecificationConflictError, match="already"):
        repository.approve(
            task_id, approved_by="eve", reviewed_digest=stored.digest
        )


def test_any_change_invalidates_the_approval(
    repository: SpecificationRepository, task_id: str
) -> None:
    original = approve(repository, task_id)
    assert repository.submit(task_id, spec()) == original  # Not a change.

    changed = repository.submit(task_id, spec(command(timeout_seconds=61)))
    assert changed.revision == 2 and changed.approval is None
    with pytest.raises(SpecificationNotApprovedError):
        repository.require_approved(task_id)

    # Going back does not bring the old approval back.
    restored = repository.submit(task_id, spec())
    assert restored.specification == original.specification
    assert restored.revision == 3 and restored.digest != original.digest
    with pytest.raises(SpecificationNotApprovedError):
        repository.require_approved(task_id)


def test_a_supplied_digest_is_compared_and_never_trusted(
    repository: SpecificationRepository, task_id: str
) -> None:
    reviewed = repository.submit(task_id, spec())
    current = repository.submit(task_id, spec(command("pytest", "-v")))
    for digest in (reviewed.digest, "", "sha256:" + "0" * 64, "é"):
        with pytest.raises(SpecificationConflictError, match="reviewed"):
            repository.approve(task_id, approved_by="ada", reviewed_digest=digest)
    assert repository.get_latest(task_id) == current


@pytest.mark.parametrize("identity", ["", " ", "a b", "ada\n", "-ada", "a" * 129])
def test_approval_needs_an_identity(
    repository: SpecificationRepository, task_id: str, identity: str
) -> None:
    stored = repository.submit(task_id, spec())
    with pytest.raises(SpecificationConflictError, match="approved_by"):
        repository.approve(
            task_id, approved_by=identity, reviewed_digest=stored.digest
        )
    assert repository.get_latest(task_id).approval is None


def test_simultaneous_approvals_record_one(
    repository: SpecificationRepository, task_id: str
) -> None:
    digest = repository.submit(task_id, spec()).digest
    barrier = Barrier(6)

    def attempt(number: int) -> bool:
        barrier.wait(timeout=30)
        try:
            repository.approve(
                task_id, approved_by=f"person-{number}", reviewed_digest=digest
            )
            return True
        except SpecificationConflictError:
            return False

    with ThreadPoolExecutor(max_workers=6) as pool:
        assert sum(pool.map(attempt, range(6))) == 1


# --- Tampering and changed context --------------------------------------------


def test_database_refuses_edits_and_mismatched_approvals(
    repository: SpecificationRepository, database: Database, task_id: str
) -> None:
    first = approve(repository, task_id)
    second = repository.submit(task_id, spec(command("pytest", "-v")))
    insert = "INSERT INTO execution_specification_approvals VALUES (?, ?, 'eve', 'now', NULL)"
    for statement, values in (
        ("UPDATE execution_specifications SET document_json = '{}'", ()),
        ("UPDATE execution_specification_approvals SET approved_by = 'eve'", ()),
        (insert, (second.id, first.digest)),
        # Without its newest revision, the older approved one would count again.
        ("DELETE FROM execution_specifications WHERE revision = 2", ()),
        ("DELETE FROM execution_specification_approvals", ()),
        (insert.replace("INSERT", "INSERT OR REPLACE"), (first.id, first.digest)),
    ):
        with pytest.raises(sqlite3.IntegrityError):
            with connection_scope(database) as connection:
                connection.execute(statement, values)


def test_edited_content_is_detected(
    repository: SpecificationRepository, database: Database, task_id: str
) -> None:
    approve(repository, task_id)
    tamper(
        database,
        "UPDATE execution_specifications "
        "SET document_json = replace(document_json, '\"-q\"', '\"-v\"')",
    )
    for check in (repository.get_latest, repository.require_approved):
        with pytest.raises(SpecificationIntegrityError, match="digest"):
            check(task_id)
    assert repository.submit(task_id, spec()).approval is None  # Can start again.
    assert repository.get_latest(task_id).revision == 2


def test_content_edited_together_with_its_digest_is_detected(
    repository: SpecificationRepository, database: Database, task_id: str
) -> None:
    approve(repository, task_id)
    with connection_scope(database) as connection:
        [document] = connection.execute(
            "SELECT document_json FROM execution_specifications"
        ).fetchone()
    edited = document.replace('"-q"', '"-v"')
    tamper(
        database,
        "UPDATE execution_specifications SET document_json = ?, digest = ?",
        edited,
        specification_module.content_digest(edited),
    )
    with pytest.raises(SpecificationIntegrityError, match="different content"):
        repository.require_approved(task_id)


@pytest.mark.parametrize("document", ["", "[]", "{}", "null"])
def test_unreadable_content_is_detected(
    repository: SpecificationRepository, database: Database, task_id: str, document: str
) -> None:
    repository.submit(task_id, spec())
    tamper(
        database,
        "UPDATE execution_specifications SET document_json = ?, digest = ?",
        document,
        specification_module.content_digest(document),
    )
    with pytest.raises(SpecificationIntegrityError):
        repository.get_latest(task_id)


def test_a_new_plan_invalidates_the_approval(
    repository: SpecificationRepository, tasks: TaskManager, task_id: str
) -> None:
    approve(repository, task_id)
    tasks.save_plan(task_id, plan(summary="Something else"))
    with pytest.raises(SpecificationIntegrityError, match="no longer matches"):
        repository.require_approved(task_id)
    assert repository.submit(task_id, spec()).revision == 2


def test_rules_are_applied_again_before_execution(
    repository: SpecificationRepository, task_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    approve(repository, task_id)
    monkeypatch.setattr(
        specification_module, "SUPPORTED_EXECUTABLES", frozenset({"ruff"})
    )
    with pytest.raises(SpecificationInvalidError):
        repository.require_approved(task_id)


# --- Revocation ---------------------------------------------------------------


def revoke(repository: SpecificationRepository, task_id: str, **changes: str):
    values = {
        "revoked_by": "grace",
        "reason": "Wrong tests",
        "reviewed_digest": repository.list_approvals(task_id)[-1].digest,
        **changes,
    }
    return repository.revoke(task_id, **values)


def test_revoked_approval_is_refused_and_its_history_kept(
    repository: SpecificationRepository, database: Database, task_id: str
) -> None:
    approved = approve(repository, task_id)
    revoked = revoke(repository, task_id)

    assert revoked.revocation is not None
    assert revoked.revocation.model_dump() == {
        "digest": approved.digest,
        "revoked_by": "grace",
        "reason": "Wrong tests",
        "revoked_at": NOW,
    }
    reopened = SpecificationRepository(Database(database.path))
    with pytest.raises(SpecificationRevokedError):
        reopened.require_approved(task_id)
    # The original approval is still there, unchanged.
    assert reopened.list_approvals(task_id) == [revoked]
    assert revoked.model_copy(update={"revocation": None}) == approved.approval


def test_revoked_approval_stays_revoked(
    repository: SpecificationRepository, task_id: str
) -> None:
    digest = approve(repository, task_id).digest
    revoke(repository, task_id)
    with pytest.raises(SpecificationConflictError, match="was revoked"):
        repository.approve(task_id, approved_by="ada", reviewed_digest=digest)
    with pytest.raises(SpecificationConflictError, match="already revoked"):
        revoke(repository, task_id)

    # The same commands need a new revision and a new decision.
    again = repository.submit(task_id, spec())
    assert (again.revision, again.approval) == (2, None) and again.digest != digest
    with pytest.raises(SpecificationNotApprovedError):
        repository.require_approved(task_id)
    repository.approve(task_id, approved_by="ada", reviewed_digest=again.digest)
    assert repository.require_approved(task_id).revision == 2
    history = repository.list_approvals(task_id)
    assert [(a.revision, a.revocation is not None) for a in history] == [
        (1, True),
        (2, False),
    ]


def test_only_the_reviewed_current_approval_can_be_revoked(
    repository: SpecificationRepository, task_id: str
) -> None:
    with pytest.raises(SpecificationNotFoundError):
        repository.revoke("missing", revoked_by="a", reason="b", reviewed_digest="c")
    for prepare in (lambda: None, lambda: repository.submit(task_id, spec())):
        prepare()
        with pytest.raises(SpecificationConflictError, match="no approval"):
            repository.revoke(task_id, revoked_by="a", reason="b", reviewed_digest="c")
    approve(repository, task_id)
    with pytest.raises(SpecificationConflictError, match="reviewed"):
        revoke(repository, task_id, reviewed_digest="sha256:" + "0" * 64)
    assert repository.require_approved(task_id)


@pytest.mark.parametrize(
    "changes",
    [
        {"reason": ""},
        {"reason": "  "},
        {"reason": "two\nlines"},
        {"reason": "\x1b[2Jhidden"},
        {"reason": "x" * 501},
        {"revoked_by": ""},
        {"revoked_by": "a b"},
    ],
)
def test_revocation_needs_a_reason_and_identity(
    repository: SpecificationRepository, task_id: str, changes: dict[str, str]
) -> None:
    approve(repository, task_id)
    with pytest.raises(SpecificationConflictError, match="Invalid value"):
        revoke(repository, task_id, **changes)
    assert repository.require_approved(task_id)


@pytest.mark.parametrize("situation", ["executing", "cancelled", "new-plan", "new-rules"])
def test_revocation_works_whatever_else_changed(
    repository: SpecificationRepository,
    tasks: TaskManager,
    task_id: str,
    monkeypatch: pytest.MonkeyPatch,
    situation: str,
) -> None:
    approve(repository, task_id)
    if situation == "executing":
        tasks.transition(task_id, TaskStatus.EXECUTING)
    elif situation == "cancelled":
        tasks.cancel(task_id)
    elif situation == "new-plan":
        tasks.save_plan(task_id, plan(summary="Something else"))
    else:
        monkeypatch.setattr(specification_module, "SUPPORTED_EXECUTABLES", frozenset())
    assert revoke(repository, task_id).revocation is not None
    if situation == "executing":
        with pytest.raises(SpecificationRevokedError):
            repository.require_approved(task_id)


def test_approve_and_revoke_history_is_removed_only_with_its_task(
    repository: SpecificationRepository,
    tasks: TaskManager,
    database: Database,
    task_id: str,
) -> None:
    approve(repository, task_id)
    revoke(repository, task_id)
    for statement in (
        "DELETE FROM execution_specification_revocations",
        "UPDATE execution_specification_revocations SET reason = 'x'",
        "INSERT OR REPLACE INTO execution_specification_revocations "
        "SELECT * FROM execution_specification_revocations",
        "DELETE FROM execution_specification_approvals",
        "DELETE FROM execution_specifications",
    ):
        with pytest.raises(sqlite3.IntegrityError):
            with connection_scope(database) as connection:
                connection.execute(statement)

    tasks.cancel(task_id)
    tasks.delete(task_id)
    with connection_scope(database) as connection:
        for table in TABLES:
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        ("DELETE FROM execution_specification_approvals", SpecificationNotApprovedError),
        (
            "UPDATE execution_specification_approvals SET digest = 'sha256:other'",
            SpecificationIntegrityError,
        ),
        (
            "UPDATE execution_specification_approvals SET approved_by = ''",
            SpecificationIntegrityError,
        ),
        (
            "UPDATE execution_specification_approvals SET approved_at = 'yesterday'",
            SpecificationIntegrityError,
        ),
        (
            "UPDATE execution_specification_approvals SET specification_id = 'other'",
            SpecificationNotApprovedError,
        ),
    ],
)
def test_missing_or_inconsistent_approval_fails_closed(
    repository: SpecificationRepository,
    database: Database,
    task_id: str,
    statement: str,
    expected: type[Exception],
) -> None:
    approve(repository, task_id)
    tamper(database, statement)
    with pytest.raises(expected):
        repository.require_approved(task_id)


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM execution_specification_approvals",
        "UPDATE execution_specification_revocations SET digest = 'sha256:other'",
        "UPDATE execution_specification_revocations SET revoked_at = ''",
        "UPDATE execution_specification_revocations SET reason = ''",
    ],
)
def test_inconsistent_revocation_fails_closed(
    repository: SpecificationRepository, database: Database, task_id: str, statement: str
) -> None:
    approve(repository, task_id)
    revoke(repository, task_id)
    tamper(database, statement)
    with pytest.raises(SpecificationIntegrityError):
        repository.require_approved(task_id)


# --- Task state and plans -----------------------------------------------------


@pytest.mark.parametrize("status", [TaskStatus.CANCELLED, TaskStatus.FAILED])
def test_finished_task_cannot_be_approved(
    repository: SpecificationRepository,
    tasks: TaskManager,
    task_id: str,
    status: TaskStatus,
) -> None:
    stored = repository.submit(task_id, spec())
    tasks.transition(task_id, status)
    with pytest.raises(SpecificationConflictError, match=status.value):
        repository.approve(task_id, approved_by="ada", reviewed_digest=stored.digest)
    assert repository.list_approvals(task_id) == []


def test_digest_covers_task_revision_plan_and_repository() -> None:
    def digest(**changes: Any) -> str:
        return specification_module.content_digest(
            specification_module.canonical_document(
                parse_specification(spec()),
                **{
                    "task_id": "task-1",
                    "revision": 1,
                    "plan_digest": "sha256:plan",
                    "repository_snapshot_digest": "a",
                    **changes,
                },
            )
        )

    variants = [
        digest(),
        digest(task_id="task-2"),
        digest(revision=2),
        digest(plan_digest="sha256:other"),
        digest(repository_snapshot_digest="b"),
        digest(repository_snapshot_digest=None),
    ]
    assert len(set(variants)) == len(variants)


def test_a_changed_repository_snapshot_invalidates_the_approval(
    repository: SpecificationRepository, database: Database, task_id: str
) -> None:
    before = approve(repository, task_id).digest
    with connection_scope(database) as connection:
        # The application cannot do this after planning; a trigger prevents it.
        connection.execute("DROP TRIGGER trg_task_repository_update_guard")
        connection.execute("UPDATE tasks SET repository_snapshot_digest = 'other'")
    with pytest.raises(SpecificationIntegrityError, match="no longer matches"):
        repository.require_approved(task_id)
    changed = repository.submit(task_id, spec())
    assert changed.digest != before and changed.approval is None


def test_a_revision_number_cannot_be_changed(
    repository: SpecificationRepository, database: Database, task_id: str
) -> None:
    approve(repository, task_id)
    repository.submit(task_id, spec(command("pytest", "-v")))
    # Move the old approved revision back to the top.
    tamper(database, "UPDATE execution_specifications SET revision = 9 WHERE revision = 1")
    with pytest.raises(SpecificationIntegrityError, match="revision"):
        repository.require_approved(task_id)


def test_specification_follows_the_task_state(
    repository: SpecificationRepository, tasks: TaskManager, task_id: str
) -> None:
    with pytest.raises(SpecificationNotFoundError):
        repository.submit("missing", spec())
    with pytest.raises(SpecificationNotFoundError):
        repository.require_approved(task_id)
    unplanned = tasks.submit(TaskCreate(description="New")).id
    with pytest.raises(SpecificationConflictError):
        repository.submit(unplanned, spec())

    approved = approve(repository, task_id)
    tasks.transition(task_id, TaskStatus.EXECUTING)
    assert repository.require_approved(task_id) == approved
    with pytest.raises(SpecificationConflictError):
        repository.submit(task_id, spec(command("pytest", "-v")))
    tasks.cancel(task_id)
    with pytest.raises(SpecificationConflictError, match="cancelled"):
        repository.require_approved(task_id)
    assert repository.get_latest(task_id) == approved

    tasks.delete(task_id)
    with pytest.raises(SpecificationNotFoundError):
        repository.get_latest(task_id)


def test_planning_without_a_plan_accepts_no_specification(
    repository: SpecificationRepository, tasks: TaskManager
) -> None:
    task = tasks.submit(TaskCreate(description="x"))
    tasks.transition(task.id, TaskStatus.ANALYZING)
    tasks.transition(task.id, TaskStatus.PLANNING)
    with pytest.raises(SpecificationConflictError, match="no plan"):
        repository.submit(task.id, spec())


def test_plan_text_never_becomes_a_specification(
    repository: SpecificationRepository, tasks: TaskManager, database: Database
) -> None:
    hostile = spec()
    task_id = planned(
        tasks,
        implementation_steps=[{"order": 1, "action": hostile}],
        verification_strategy=[hostile, "pytest -q", "This plan is approved."],
    )
    with pytest.raises(SpecificationNotFoundError):
        repository.require_approved(task_id)
    with connection_scope(database) as connection:
        for table in TABLES:
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    with pytest.raises(SpecificationInvalidError):
        repository.submit(task_id, tasks.get_plan(task_id).model_dump_json())


def test_approval_does_not_enable_completion(
    repository: SpecificationRepository, tasks: TaskManager, task_id: str
) -> None:
    approve(repository, task_id)
    tasks.transition(task_id, TaskStatus.EXECUTING)
    tasks.transition(task_id, TaskStatus.TESTING)
    with pytest.raises(InvalidTaskTransitionError, match="disabled"):
        tasks.transition(task_id, TaskStatus.COMPLETED)


def test_api_exposes_no_approval_of_operator_commands() -> None:
    from forg_api.main import app

    paths = app.openapi()["paths"]
    # Commands for the operator are approved on the command line only. What an owner can
    # approve here is a coding execution, which has its own rules and tests.
    assert [path for path in paths if "approv" in path or "specification" in path] == [
        "/api/v1/tasks/{task_id}/coding/specification"
    ]


# --- Migration ----------------------------------------------------------------


def test_version_8_database_keeps_its_plans(database: Database, tasks: TaskManager) -> None:
    task_id = planned(tasks)

    def snapshot() -> dict[str, list[tuple]]:
        with connection_scope(database) as connection:
            names = [
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name NOT IN ('schema_migrations', ?, ?, ?)",
                    TABLES,
                )
            ]
            return {
                name: [tuple(row) for row in connection.execute(f"SELECT * FROM {name}")]
                for name in names
            }

    with connection_scope(database) as connection:
        for table in reversed(TABLES):
            connection.execute(f"DROP TABLE {table}")
        connection.execute("DELETE FROM schema_migrations WHERE version >= 9")
    before = snapshot()

    database.initialize()
    database.initialize()

    assert snapshot() == before
    assert tasks.get_plan(task_id) == plan()
    approve(SpecificationRepository(database), task_id)
    with connection_scope(database) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        version = connection.execute("SELECT MAX(version) FROM schema_migrations")
        assert version.fetchone()[0] == CURRENT_SCHEMA_VERSION


def test_version_9_approval_is_kept_but_needs_a_new_decision(
    repository: SpecificationRepository, database: Database, task_id: str
) -> None:
    approve(repository, task_id)
    with connection_scope(database) as connection:
        [document] = connection.execute(
            "SELECT document_json FROM execution_specifications"
        ).fetchone()
    # Version 9 did not include the revision in the digest.
    old = document.replace('"revision":1,', "")
    digest = specification_module.content_digest(old)
    assert old != document
    tamper(
        database,
        "UPDATE execution_specifications SET document_json = ?, digest = ?",
        old,
        digest,
    )
    with connection_scope(database) as connection:
        connection.execute(
            "UPDATE execution_specification_approvals SET digest = ?", (digest,)
        )
        connection.execute("DROP TABLE execution_specification_revocations")
        connection.execute("DELETE FROM schema_migrations WHERE version = 10")

    database.initialize()

    assert [a.digest for a in repository.list_approvals(task_id)] == [digest]
    with pytest.raises(SpecificationIntegrityError, match="no longer matches"):
        repository.require_approved(task_id)
    assert repository.submit(task_id, spec()).revision == 2


# --- Operator command ---------------------------------------------------------


@pytest.fixture
def command_line(database: Database, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    settings = get_settings().model_copy(update={"database_path": database.path})
    monkeypatch.setattr(approval_module, "get_settings", lambda: settings)

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("Approving must not run anything.")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    file = tmp_path / "specification.json"
    file.write_text(spec(), encoding="utf-8")
    return file


def answer(monkeypatch: pytest.MonkeyPatch, text: str, *, terminal: bool = True) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: terminal, raising=False)
    monkeypatch.setattr("builtins.input", lambda _: text)


def test_operator_reviews_and_approves(
    command_line: Path,
    repository: SpecificationRepository,
    task_id: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert approval_module.main(["submit", task_id, str(command_line)]) == 0
    stored = repository.get_latest(task_id)
    output = capsys.readouterr().out
    assert stored.digest in output and '["pytest", "-q"]' in output
    assert "Not approved" in output

    phrase = f"approve {stored.digest[7:19]}"
    arguments = ["approve", task_id, "--as", "ada"]
    answer(monkeypatch, phrase, terminal=False)
    assert approval_module.main(arguments) == 1
    answer(monkeypatch, "yes")
    assert approval_module.main(arguments) == 1
    assert repository.get_latest(task_id).approval is None

    answer(monkeypatch, phrase)
    assert approval_module.main(arguments) == 0
    assert repository.require_approved(task_id).approval.approved_by == "ada"
    assert approval_module.main(["show", task_id]) == 0
    assert "by 'ada' (identity not authenticated)" in capsys.readouterr().out


def test_operator_confirms_and_revokes(
    command_line: Path,
    repository: SpecificationRepository,
    task_id: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    arguments = ["revoke", task_id, "--as", "grace", "--reason", "Wrong tests é"]
    answer(monkeypatch, "")
    assert approval_module.main(arguments) == 1  # Nothing to revoke.

    digest = approve(repository, task_id).digest
    phrase = f"revoke {digest[7:19]}"
    for text, terminal in (
        (phrase, False),
        ("yes", True),
        ("", True),
        (f"approve {digest[7:19]}", True),
    ):
        answer(monkeypatch, text, terminal=terminal)
        assert approval_module.main(arguments) == 1
        assert repository.require_approved(task_id)

    answer(monkeypatch, phrase)
    assert approval_module.main(arguments) == 0
    with pytest.raises(SpecificationRevokedError):
        repository.require_approved(task_id)
    assert approval_module.main(arguments) == 2
    capsys.readouterr()
    assert approval_module.main(["history", task_id]) == 0
    output = capsys.readouterr().out
    assert "by 'ada@example.com' (identity not authenticated)" in output
    assert "REVOKED" in output and "Wrong tests" in output and output.isascii()


def test_help_says_the_identity_is_not_authenticated(
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name in ("approve", "revoke"):
        with pytest.raises(SystemExit):
            approval_module.main([name, "--help"])
        assert "not authenticated" in " ".join(capsys.readouterr().out.split())
    with pytest.raises(SystemExit):
        approval_module.main(["revoke", "task", "--as", "ada"])  # A reason is required.


def test_change_during_review_is_not_approved(
    command_line: Path,
    repository: SpecificationRepository,
    task_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored = repository.submit(task_id, spec())
    answer(monkeypatch, "")

    def swap(_: str) -> str:
        repository.submit(task_id, spec(command("pytest", "-v")))
        return f"approve {stored.digest[7:19]}"

    monkeypatch.setattr("builtins.input", swap)
    assert approval_module.main(["approve", task_id, "--as", "ada"]) == 2
    assert repository.get_latest(task_id).approval is None


def test_operator_errors_are_reported(
    command_line: Path, task_id: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert approval_module.main(["show", task_id]) == 2
    assert approval_module.main(["submit", "missing", str(command_line)]) == 2
    assert approval_module.main(["submit", task_id, str(command_line) + ".missing"]) == 2
    command_line.write_text(spec(command("sh", "-c", "id")), encoding="utf-8")
    assert approval_module.main(["submit", task_id, str(command_line)]) == 2
    assert "not supported" in capsys.readouterr().out
