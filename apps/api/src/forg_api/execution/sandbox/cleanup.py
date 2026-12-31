"""Deletes sandboxes recorded in the ledger. Nothing runs this automatically.

    python -m forg_api.execution.sandbox.cleanup list
    python -m forg_api.execution.sandbox.cleanup run
    python -m forg_api.execution.sandbox.cleanup resolve <record-id>

``run`` calls the configured provider, so it needs FORG_SANDBOX_ENABLED=true, and for
Sprites also SPRITES_ENABLED=true, for that one process. The other commands only use the local database.
"""

import argparse
import asyncio
from collections.abc import Sequence
import time

from forg_api.core.config import get_settings
from forg_api.execution.sandbox.base import SandboxProvider
from forg_api.execution.sandbox.errors import SandboxError, SandboxNotFoundError
from forg_api.execution.sandbox.factory import create_sandbox_provider
from forg_api.execution.sandbox.ledger import (
    InvalidSandboxTransitionError,
    SandboxLeaseLostError,
    SandboxLedgerState,
    SandboxRecord,
    SandboxRecordNotFoundError,
)
from forg_api.storage.database import Database
from forg_api.storage.sandbox_repository import SandboxLedger, error_code


class SandboxCleanupService:
    """Deletes due sandboxes and confirms that they are gone.

    Every step is persisted by the ledger, so an interrupted pass is resumed by the
    next one. A failure on one sandbox never stops the others.
    """

    def __init__(
        self,
        ledger: SandboxLedger,
        provider: SandboxProvider,
        *,
        lease_seconds: float = 120,
    ) -> None:
        self.ledger = ledger
        self.provider = provider
        # Must exceed the time one provider request can take.
        self.lease_seconds = lease_seconds

    async def run_once(self, limit: int = 100) -> int:
        """Process each due sandbox and return how many steps were taken."""
        self.ledger.request_overdue_cleanup()
        for step in range(limit):
            record = self.ledger.claim_cleanup(
                self.provider.provider_id, self.lease_seconds
            )
            if record is None:
                return step
            try:
                if record.state is SandboxLedgerState.DELETING:
                    await self._check(record)
                else:
                    await self._delete(record)
            except (SandboxLeaseLostError, InvalidSandboxTransitionError):
                continue  # Another worker or a late create result took over.
        return limit

    async def _delete(self, record: SandboxRecord) -> None:
        assert record.lease_token is not None
        self.ledger.begin_deletion(record.id, record.lease_token)
        failure: Exception | None = None
        try:
            await self.provider.delete(record.sandbox_ref)
        except Exception as error:
            failure = error
        self.ledger.finish_deletion(record.id, record.lease_token, failure)

    async def _check(self, record: SandboxRecord) -> None:
        assert record.lease_token is not None
        gone, code = False, None
        try:
            await self.provider.get_status(record.sandbox_ref)
        except SandboxNotFoundError:
            gone = True
        except Exception as error:
            code = error_code(error)
        self.ledger.record_deletion_check(
            record.id, record.lease_token, gone=gone, code=code
        )


async def wait_for_deletion(service: SandboxCleanupService, wait_seconds: float) -> None:
    """Delete what is due, and wait until the provider confirms it or time runs out."""
    deadline = time.monotonic() + wait_seconds
    while True:
        await service.run_once()
        waiting = any(
            record.state is SandboxLedgerState.DELETING
            and record.provider == service.provider.provider_id
            for record in service.ledger.list_unresolved()
        )
        if not waiting or time.monotonic() >= deadline:
            return
        await asyncio.sleep(1)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m forg_api.execution.sandbox.cleanup",
        description="Inspect and clean up sandboxes recorded by FORG.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="show sandboxes that may still exist")
    run = commands.add_parser("run", help="delete sandboxes that are due")
    run.add_argument("--wait", type=float, default=60, help="seconds to await deletion")
    resolve = commands.add_parser(
        "resolve", help="close a record after confirming the sandbox is gone"
    )
    resolve.add_argument("record_id")
    options = parser.parse_args(argv)

    settings = get_settings()
    database = Database(settings.database_path)
    database.initialize()
    ledger = SandboxLedger(database)

    if options.command == "run":
        try:
            provider = create_sandbox_provider(settings)
        except SandboxError as error:
            print(error)
            return 2
        service = SandboxCleanupService(
            ledger,
            provider,
            lease_seconds=settings.sprites_request_timeout_seconds + 60,
        )
        asyncio.run(wait_for_deletion(service, options.wait))
    elif options.command == "resolve":
        try:
            ledger.resolve_manually(options.record_id)
        except (SandboxRecordNotFoundError, InvalidSandboxTransitionError) as error:
            print(error)
            return 2

    records = ledger.list_unresolved()
    for record in records:
        print(
            f"{record.id}  {record.provider}  {record.name}  {record.state.value}  "
            f"attempts={record.deletion_attempts}  code={record.last_code or '-'}"
            f"{'  NEEDS ATTENTION' if record.needs_attention else ''}"
        )
    print(f"{len(records)} unresolved")
    return 1 if options.command == "run" and records else 0


if __name__ == "__main__":
    raise SystemExit(main())
