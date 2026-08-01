"""Otto's exception hierarchy.

Every error raised by Otto code derives from :class:`OttoError` so callers can
catch the whole family at integration boundaries. Errors carry a ``retryable``
flag that the retry layer (:mod:`otto.core.retry`) uses to decide whether a
failed operation is worth re-attempting.
"""

from __future__ import annotations

from typing import Any


class OttoError(Exception):
    """Base class for all Otto errors."""

    retryable: bool = False

    def __init__(self, message: str, *, context: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.context = context or {}


class ConfigurationError(OttoError):
    """Missing or invalid configuration (bad .env, absent API key, ...)."""


class AuthenticationError(OttoError):
    """Credential acquisition or validation failed."""


class IntegrationError(OttoError):
    """A third-party service call failed."""

    def __init__(
        self,
        message: str,
        *,
        service: str,
        status_code: int | None = None,
        retryable: bool = False,
        context: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, context=context)
        self.service = service
        self.status_code = status_code
        self.retryable = retryable


class RateLimitError(IntegrationError):
    """A third-party service rate-limited us. Always retryable."""

    def __init__(
        self,
        message: str,
        *,
        service: str,
        retry_after: float | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, service=service, status_code=429, retryable=True, context=context)
        self.retry_after = retry_after


class AgentError(OttoError):
    """An agent run failed in a way the orchestrator should surface."""

    def __init__(
        self,
        message: str,
        *,
        agent_name: str,
        retryable: bool = False,
        context: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, context=context)
        self.agent_name = agent_name
        self.retryable = retryable


class ApprovalDeniedError(OttoError):
    """The human reviewer rejected a proposed external action.

    Never retryable: a denial is a decision, not a transient failure.
    """


class ApprovalTimeoutError(OttoError):
    """No human decision arrived within the configured window."""


class BudgetExceededError(OttoError):
    """The run hit its token/cost ceiling. Never retryable — retrying spends more."""


class SendLimitError(OttoError):
    """A channel's rate limit or daily cap would be breached by this send.

    Never retryable inside a run: the limit is a deliberate throttle, and
    burning retries against it only delays the whole run.
    """


class ComplianceError(OttoError):
    """An outbound message would violate a hard compliance rule."""


class MemoryError_(OttoError):  # noqa: N801, N818 — trailing underscore avoids shadowing builtins
    """Persistence layer failure (named with a trailing underscore to avoid
    shadowing the builtin :class:`MemoryError`)."""


class PluginError(OttoError):
    """A plugin failed to load, validate, or register."""


class WorkflowError(OttoError):
    """A workflow could not complete after exhausting retries."""

    def __init__(
        self,
        message: str,
        *,
        workflow: str,
        failed_step: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, context=context)
        self.workflow = workflow
        self.failed_step = failed_step
