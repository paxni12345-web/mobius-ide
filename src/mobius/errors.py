"""Domain exception hierarchy for Möbius.ide."""


class MobiusError(Exception):
    """Base error for all Möbius exceptions."""


class ConfigError(MobiusError):
    """Invalid or incomplete application configuration."""


class NotFound(MobiusError):
    """Requested resource does not exist or is not visible to the caller."""


class Conflict(MobiusError):
    """Invalid state transition or optimistic concurrency mismatch."""


class LeaseLost(MobiusError):
    """Worker lease expired or was reassigned to another owner."""


class LLMError(MobiusError):
    """Error returned by an LLM provider."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        status_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code
        self.retry_after = retry_after


class ContextTooLarge(LLMError):
    """Request exceeded the model context window."""

    def __init__(self, message: str, *, status_code: int | None = 400) -> None:
        super().__init__(message, retryable=False, status_code=status_code)


class SandboxError(MobiusError):
    """Sandbox or browser container operation failed."""


class ToolInputError(MobiusError):
    """Invalid or unsafe tool input (e.g., path traversal)."""


class CorruptLog(MobiusError):
    """Event log violates fold() state invariants."""


class InsufficientCredits(MobiusError):
    """User lacks sufficient credits for the operation."""


class RateLimited(MobiusError):
    """User exceeded request, concurrency, or daily spend limits."""


class Forbidden(MobiusError):
    """Authenticated user is not permitted to perform the action."""
