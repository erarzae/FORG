"""Finishes what a stopped worker left: ends its planning and executions, and deletes its
sandboxes.

It runs in every API process, from startup. Leases and the ledger make that safe. It
starts no execution, creates no sandbox, and contacts the provider only for a sandbox
that is due for deletion.
"""

import asyncio
from collections.abc import Callable
from datetime import timedelta
import logging

from forg_api.core.config import Settings
from forg_api.execution.sandbox.base import SandboxProvider
from forg_api.execution.sandbox.cleanup import SandboxCleanupService
from forg_api.execution.sandbox.errors import SandboxError
from forg_api.execution.sandbox.factory import create_sandbox_provider
from forg_api.storage.database import Database
from forg_api.storage.execution_repository import ExecutionRepository
from forg_api.storage.sandbox_repository import SandboxLedger, error_code
from forg_api.storage.task_repository import TaskRepository

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 30.0
# Added to a lease, so that a worker that is only slow can still finish.
LEASE_GRACE = timedelta(minutes=1)
# Long enough to wait for another execution of the same kind to finish.
UNCLAIMED_AFTER = timedelta(minutes=20)
# Between a task's last change and the moment when missing planning counts as stopped.
PLANNING_GRACE = timedelta(seconds=30)


class ExecutionRecovery:
    def __init__(
        self,
        settings: Settings,
        database: Database,
        *,
        provider_factory: Callable[[Settings], SandboxProvider] = create_sandbox_provider,
    ) -> None:
        self.settings = settings
        self.tasks = TaskRepository(database)
        self.executions = ExecutionRepository(database)
        self.ledger = SandboxLedger(database)
        self.provider_factory = provider_factory

    async def run_once(self) -> int:
        """Return how many interrupted executions were ended."""
        if stopped := self.tasks.fail_interrupted_planning(PLANNING_GRACE):
            logger.warning("Ended the planning of %s interrupted tasks.", stopped)
        ended = self.executions.end_interrupted(
            lease_grace=LEASE_GRACE, unclaimed_after=UNCLAIMED_AFTER
        )
        self.ledger.request_finished_cleanup()
        try:
            provider = self.provider_factory(self.settings)
        except SandboxError:
            return ended  # Without a provider, sandboxes stay recorded as not deleted.
        await SandboxCleanupService(
            self.ledger,
            provider,
            lease_seconds=self.settings.sprites_request_timeout_seconds + 60,
        ).run_once()
        return ended

    async def run_forever(self) -> None:
        while True:
            try:
                if ended := await self.run_once():
                    logger.warning("Ended %s interrupted executions.", ended)
            except Exception as error:
                logger.error("Recovering executions failed: %s", error_code(error))
            await asyncio.sleep(INTERVAL_SECONDS)
