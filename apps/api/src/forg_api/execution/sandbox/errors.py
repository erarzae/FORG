class SandboxError(RuntimeError):
    """Base class for sandbox domain errors."""


class SandboxConfigurationError(SandboxError):
    """Raised when sandbox settings or provider configuration is invalid."""


class SandboxUnavailableError(SandboxError):
    """Raised when sandbox execution is disabled or credentials are missing."""


class SandboxNotFoundError(SandboxError, LookupError):
    """Raised when a requested sandbox instance does not exist."""


class SandboxTimeoutError(SandboxError):
    """Raised when a provider request times out; command timeouts are results."""


class SandboxExecutionError(SandboxError):
    """Raised when a command's outcome cannot be determined."""
