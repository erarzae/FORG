"""Creates sandboxes that are locked down before anything can run in them.

Nothing calls this automatically, and it never runs a command.
"""

import asyncio
from dataclasses import dataclass
import logging

from forg_api.execution.sandbox.base import SandboxProvider
from forg_api.execution.sandbox.errors import SandboxError
from forg_api.execution.sandbox.ledger import (
    InvalidSandboxTransitionError,
    SandboxLedgerState,
    SandboxRecord,
)
from forg_api.execution.sandbox.models import (
    DENY_ALL_NETWORK_POLICY,
    SandboxCreateRequest,
    SandboxNetworkPolicy,
    SandboxStatus,
)
from forg_api.storage.sandbox_repository import SandboxLedger, error_code

logger = logging.getLogger(__name__)

# Right after a policy is set, Sprites can answer that the Sprite is unavailable. Pauses
# before reading it again; nothing runs in the meantime.
POLICY_READ_PAUSES = (1.0, 2.0, 4.0)


@dataclass(frozen=True)
class NetworkPolicyVerification:
    """``code`` says why verification failed; it is None only on success."""

    code: str | None = None

    @property
    def verified(self) -> bool:
        return self.code is None


async def verify_network_policy(
    provider: SandboxProvider,
    sandbox_id: str,
    expected: SandboxNetworkPolicy = DENY_ALL_NETWORK_POLICY,
) -> NetworkPolicyVerification:
    """Read the policy back from the provider and compare it exactly.

    Sprites documents no alternative spelling of a deny-all policy, so nothing is
    normalized. This checks configuration only, not that traffic is blocked.
    """
    for pause in (*POLICY_READ_PAUSES, None):
        try:
            actual = await provider.get_network_policy(sandbox_id)
            break
        except SandboxError as error:
            logger.warning("Reading a sandbox policy failed: %s", error_code(error))
            if pause is None or error.code != "sprite_unavailable":
                return NetworkPolicyVerification("policy_read_failed")
        await asyncio.sleep(pause)
    if actual != expected:
        return NetworkPolicyVerification("policy_mismatch")
    return NetworkPolicyVerification()


class SandboxProvisioningService:
    """Takes a sandbox from reservation to ``ready``, one persisted step at a time.

    Failures queue cleanup in the ledger; ``SandboxCleanupService`` then deletes the
    sandbox. Only reading the policy back is ever repeated.
    """

    def __init__(self, ledger: SandboxLedger, provider: SandboxProvider) -> None:
        self.ledger = ledger
        self.provider = provider

    async def provision(
        self,
        *,
        idempotency_key: str,
        execution_id: str | None = None,
        ttl_seconds: float = 3600,
    ) -> SandboxRecord:
        """Provision once per key; use the sandbox only if the result is ``ready``.

        Provider failures are reported by the returned record's state and code. A
        repeated or concurrent call sends nothing and returns the current record,
        which may still be in progress. Cancellation and unexpected errors are
        recorded and then raised.
        """
        record = self.ledger.reserve(
            provider=self.provider.provider_id,
            idempotency_key=idempotency_key,
            execution_id=execution_id,
            ttl_seconds=ttl_seconds,
        )
        if record.state is not SandboxLedgerState.REQUESTED:
            return record
        try:
            self.ledger.begin_create(record.id)
        except InvalidSandboxTransitionError:
            current = self.ledger.get(record.id)
            if current.state is SandboxLedgerState.REQUESTED:
                raise  # The reservation expired before it was used.
            return current  # Another caller owns the create request.

        try:
            info = await self.provider.create(SandboxCreateRequest(name=record.name))
            record = self.ledger.record_created(record.id, info)
        except BaseException as error:
            record = self.ledger.record_create_error(record.id, error)
            if isinstance(error, SandboxError):
                return record
            raise
        if record.state is not SandboxLedgerState.CREATED:
            return record  # Cleanup started while the create was in progress.
        if info.status is not SandboxStatus.STOPPED:
            # It may be running with unrestricted network access.
            return self.ledger.request_cleanup(record.id, "not_stopped")
        return await self._lock_down(record)

    async def _lock_down(self, record: SandboxRecord) -> SandboxRecord:
        try:
            self.ledger.begin_policy(record.id)
            await self.provider.set_network_policy(
                record.sandbox_ref, DENY_ALL_NETWORK_POLICY
            )
            result = await verify_network_policy(self.provider, record.sandbox_ref)
            if result.code is None:
                return self.ledger.record_policy_confirmed(record.id)
            reason = result.code
        except InvalidSandboxTransitionError:
            return self.ledger.get(record.id)  # Cleanup took over; leave it alone.
        except SandboxError as error:
            logger.warning(
                "Applying the policy to sandbox %s failed: %s",
                record.id,
                error_code(error),
            )
            reason = "policy_apply_failed"
        except BaseException:
            self.ledger.request_cleanup(record.id, "provisioning_interrupted")
            raise
        return self.ledger.request_cleanup(record.id, reason)
