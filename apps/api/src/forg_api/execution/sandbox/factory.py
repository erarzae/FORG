from forg_api.core.config import Settings
from forg_api.execution.sandbox.base import SandboxProvider
from forg_api.execution.sandbox.errors import (
    SandboxConfigurationError,
    SandboxUnavailableError,
)
from forg_api.execution.sandbox.sprites_provider import SpritesSandboxProvider


def create_sandbox_provider(settings: Settings) -> SandboxProvider:
    """Select exactly the configured provider; never fall back or use the network."""
    if not settings.sandbox_enabled:
        raise SandboxUnavailableError(
            "Sandbox execution is disabled. Set FORG_SANDBOX_ENABLED=true on the backend."
        )
    if settings.sandbox_provider == "sprites":
        if settings.sprites_api_token is None:
            raise SandboxUnavailableError(
                "Sprites is not configured. Set SPRITES_TOKEN on the backend."
            )
        return SpritesSandboxProvider(
            api_token=settings.sprites_api_token.get_secret_value(),
            api_base_url=settings.sprites_api_base_url,
            api_version=settings.sprites_api_version,
            region=settings.sprites_region,
            request_timeout_seconds=settings.sprites_request_timeout_seconds,
            command_timeout_seconds=settings.sprites_command_timeout_seconds,
        )
    raise SandboxConfigurationError(
        "Unsupported FORG_SANDBOX_PROVIDER selection. Supported providers: sprites."
    )
