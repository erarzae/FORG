"""Runs FORG's whole workflow on one of its own synthetic repositories.

    python -m forg_api.execution.trial list
    python -m forg_api.execution.trial prepare node-service --task "Add ..."
    python -m forg_api.execution.trial run <task-id> --approve <digest> \\
        --create-one-billable-sandbox

``prepare`` inspects the repository, asks the configured model for a plan, and shows what
would be approved. It creates no sandbox. ``run`` approves exactly that digest and creates
one real sandbox. Everything is kept in a database and storage folder of its own, and only
the synthetic repositories in this source tree are accepted, never a user's.
"""

import argparse
import asyncio
from collections.abc import Callable, Sequence
import logging
from pathlib import Path
import sys
from uuid import uuid4

from forg_api.agent.models import TaskCreate, TaskPlan
from forg_api.agent.orchestrator import AgentOrchestrator
from forg_api.agent.planner import GroundedPlanner, Planner, PlannerError
from forg_api.agent.providers.factory import create_code_generator, create_planning_provider
from forg_api.agent.task_manager import TaskManager
from forg_api.core.config import Settings, get_settings
from forg_api.execution import synthetic
from forg_api.execution.coding import (
    CodeGenerator,
    CodingApproval,
    CodingCheck,
    CodingDetail,
    CodingRequest,
    CodingService,
)
from forg_api.execution.recovery import ExecutionRecovery
from forg_api.execution.sandbox.base import SandboxProvider
from forg_api.execution.sandbox.errors import SandboxError
from forg_api.execution.sandbox.factory import create_sandbox_provider
from forg_api.execution.specification import MAX_REPAIRS, SpecificationError
from forg_api.repositories.github import GitHubPublicClient
from forg_api.repositories.service import RepositoryIntakeService
from forg_api.repositories.storage import open_snapshot_storage
from forg_api.repositories.workspaces import TaskWorkspaceResolver
from forg_api.storage.database import Database, connection_scope
from forg_api.storage.execution_repository import ExecutionRepository
from forg_api.storage.repository_repository import RepositoryRepository
from forg_api.storage.task_repository import TaskRepository
from forg_api.storage.user_repository import UserRepository

DATA = Path.home() / ".forg" / "trials"


def trial_settings(settings: Settings, data: Path) -> Settings:
    """The configured providers with separate data, and without any user's repository."""
    return settings.model_copy(
        update={
            "database_path": str(data / "trials.db"),
            "repository_storage_root": str(data / "snapshots"),
            "repository_workspace_root": None,
            "coding_on_connected_repositories": False,
            # A trial needs nobody's rights: its stand-in account owns the task and the
            # synthetic repository, and no one can sign in to it.
            "admin_github_ids": "",
            "pinecone_enabled": False,
        }
    )


class Trial:
    def __init__(
        self,
        settings: Settings,
        data: Path,
        *,
        planner: Planner | None = None,
        generator_factory: Callable[[Settings], CodeGenerator | None] = create_code_generator,
        provider_factory: Callable[[Settings], SandboxProvider] = create_sandbox_provider,
        report: Callable[[str], None] = print,
    ) -> None:
        self.settings = trial_settings(settings, data)
        self.report = report
        self.database = Database(self.settings.database_path)
        self.database.initialize()
        self.owner = UserRepository(self.database).link("synthetic-trial", "0", None).id
        self.repositories = RepositoryRepository(self.database)
        self.storage = open_snapshot_storage(self.settings)
        workspaces = TaskWorkspaceResolver(self.repositories, lambda: self.storage)
        self.executions = ExecutionRepository(self.database)
        self.tasks = AgentOrchestrator(
            TaskManager(TaskRepository(self.database), execution_repository=self.executions),
            planner or GroundedPlanner(create_planning_provider(self.settings)),
            workspaces=workspaces,
        )
        self.coding = CodingService(
            self.settings,
            self.database,
            generator_factory=generator_factory,
            snapshots=workspaces,
            provider_factory=provider_factory,
            synthetic_snapshots=frozenset(
                synthetic.snapshot_digest(synthetic.load(name)) for name in synthetic.names()
            ),
        )
        self.recovery = ExecutionRecovery(
            self.settings, self.database, provider_factory=provider_factory
        )

    async def prepare(
        self,
        name: str,
        description: str,
        files: Sequence[str] = (),
        max_repairs: int = MAX_REPAIRS,
    ) -> tuple[str, TaskPlan, CodingApproval]:
        """Inspect, plan, and store what could be approved. Creates no sandbox."""
        intake = RepositoryIntakeService(self.repositories, self.storage, GitHubPublicClient())
        record = intake.register_zip(synthetic.archive(synthetic.load(name)), f"{name}.zip")
        task = self.tasks.submit(TaskCreate(description=description), self.owner)
        with connection_scope(self.database) as connection:
            connection.execute(
                "UPDATE repositories SET owner_user_id = ? WHERE id = ?", (self.owner, record.id)
            )
        self.repositories.associate_task(task.id, record.id)
        plan = (await self.tasks.plan_task(task.id)).plan
        assert plan is not None
        proposal = self.coding.suggest(task.id, self.owner)
        self.report(f"Repository {name}, snapshot {record.snapshot_digest}")
        for line in proposal.repository.describe():
            self.report(f"  {line}")
        self.report(f"Plan: {plan.summary}")
        for step in plan.implementation_steps:
            self.report(f"  {step.order}. {step.action}")
        for item in plan.files_likely_affected:
            self.report(f"  file {item.path} ({item.basis})")
        approval = self.coding.submit(
            task.id,
            self.owner,
            CodingRequest(
                files=list(files) or proposal.files,
                allow_deletion=False,
                max_repairs=max_repairs,
                check_syntax=True,
                checks=[
                    CodingCheck(argv=check.argv, working_directory=check.working_directory)
                    for check in proposal.checks
                    if not check.needs
                ],
            ),
        )
        self.report("To approve:")
        self.report(f"  may change: {', '.join(approval.permitted_files)}")
        for check in approval.checks:
            self.report(
                f"  {check.kind}: {' '.join(check.argv)} (in {check.working_directory})"
            )
        self.report(f"  corrections: {approval.max_repairs}")
        self.report(f"Task {task.id}\nDigest {approval.digest}")
        return task.id, plan, approval

    async def run(self, task_id: str, digest: str) -> CodingDetail:
        """Approve exactly this digest and carry it out in one sandbox."""
        # Deletes what an earlier trial that was stopped halfway may have left.
        await self.recovery.run_once()
        view = self.coding.start(task_id, self.owner, digest, f"trial-{uuid4()}")
        await self.coding.run_requested()
        for event in self.executions.list_events(view.id, limit=500):
            extra = event.metadata.get("path") or event.metadata.get("command") or ""
            self.report(f"  {event.created_at:%H:%M:%S} {event.safe_message} {extra}".rstrip())
        detail = self.coding.detail(task_id, view.id)
        assert detail is not None
        self.show(detail)
        return detail

    def show(self, detail: CodingDetail) -> None:
        run, result = detail.execution, detail.result
        self.report(f"State: {run.state}. {run.error_message or run.message}")
        self.report(f"Sandbox: {run.sandbox_state}, cleanup {run.cleanup_state}")
        if result is None:
            return
        self.report(f"{result.summary}\nVerification: {result.verification}")
        if result.agent is not None:
            for connector in result.agent.connectors:
                self.report(f"  connector {connector.service}: {connector.state}")
            self.report(
                f"  in the Sprite: {result.agent.model_calls} model calls, "
                f"{result.agent.github_calls} GitHub lookups, {result.rounds} check runs"
            )
            for step in result.agent.steps:
                outcome = "" if step.ok else " (refused)"
                self.report(f"  agent: {step.action} {step.path or ''}".rstrip() + outcome)
        for check in result.checks:
            outcome = "passed" if check.passed else f"FAILED, exit {check.exit_code}"
            self.report(f"  {check.kind}: {' '.join(check.argv)}: {outcome}")
            if not check.passed:
                self.report(check.stdout[-1_500:] + check.stderr[-1_500:])
        self.report(
            f"Left by the checks: {result.created_by_checks} new files, "
            f"{len(result.side_effects)} changed"
        )
        self.report(result.diff)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m forg_api.execution.trial")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    prepare = commands.add_parser("prepare", help="Creates no sandbox.")
    prepare.add_argument("repository", choices=synthetic.names())
    prepare.add_argument("--task", required=True)
    run = commands.add_parser("run")
    run.add_argument("task_id")
    run.add_argument("--approve", required=True, metavar="DIGEST")
    run.add_argument("--create-one-billable-sandbox", action="store_true", required=True)
    options = parser.parse_args(argv)
    if options.command == "list":
        print("\n".join(synthetic.names()))
        return 0
    logging.basicConfig(level=logging.WARNING)
    try:
        trial = Trial(get_settings(), DATA)
        if options.command == "prepare":
            asyncio.run(trial.prepare(options.repository, options.task))
            return 0
        detail = asyncio.run(trial.run(options.task_id, options.approve))
    except (PlannerError, SandboxError, SpecificationError) as error:
        print(error, file=sys.stderr)
        return 2
    finished = detail.execution.state == "succeeded" and detail.execution.cleanup_state == "deleted"
    return 0 if finished else 1


if __name__ == "__main__":
    raise SystemExit(main())
