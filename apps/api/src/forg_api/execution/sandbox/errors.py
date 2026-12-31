class SandboxError(RuntimeError):
    """Base class for sandbox domain errors; messages are safe to show to users.

    ``outcome_unknown`` is True when the request may have taken effect remotely.
    Callers must reconcile (for example with ``get``) instead of blindly retrying.
    ``code`` is an optional machine-readable provider error code.
    """

    def __init__(
        self, message: str, *, code: str | None = None, outcome_unknown: bool = False
    ) -> None:
        super().__init__(message)
        self.code = code
        self.outcome_unknown = outcome_unknown


class SandboxConfigurationError(SandboxError):
    """Raised when sandbox settings or provider configuration is invalid."""


class SandboxUnavailableError(SandboxError):
    """Raised when sandbox execution is disabled, unconfigured, or blocked by billing."""


class SandboxNotFoundError(SandboxError, LookupError):
    """Raised when a requested sandbox instance does not exist."""


class SandboxTimeoutError(SandboxError):
    """Raised when a provider request times out; command timeouts are results."""


class SandboxExecutionError(SandboxError):
    """Raised when a command's outcome cannot be determined.

    Output received before the failure is kept in the ``partial_*`` attributes. It
    is untrusted and may contain secrets, so it is never part of the message.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        outcome_unknown: bool = False,
        partial_stdout: str = "",
        partial_stderr: str = "",
        output_truncated: bool = False,
    ) -> None:
        super().__init__(message, code=code, outcome_unknown=outcome_unknown)
        self.partial_stdout = partial_stdout
        self.partial_stderr = partial_stderr
        self.output_truncated = output_truncated


class SandboxAuthenticationError(SandboxError):
    """Raised when the provider rejects the configured credential."""


class SandboxPermissionError(SandboxError):
    """Raised when the credential is valid but does not allow the operation."""


class SandboxConflictError(SandboxError):
    """Raised when the sandbox name or state conflicts with the operation."""


class SandboxInvalidRequestError(SandboxError, ValueError):
    """Raised when a request is invalid, before sending or by the provider."""


class SandboxRateLimitError(SandboxError):
    """Raised when a provider rate or capacity limit refuses the operation."""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(message, code=code)
        self.retry_after_seconds = retry_after_seconds


class SandboxProviderError(SandboxError):
    """Raised when the provider fails or returns an unusable response."""


class SandboxNetworkError(SandboxError):
    """Raised when the provider cannot be reached or the connection breaks."""
