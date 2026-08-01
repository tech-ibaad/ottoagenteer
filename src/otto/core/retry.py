"""Retry policy for flaky external calls.

Built on tenacity, but centralised here so every integration retries the
same way: exponential backoff with jitter, honouring ``Retry-After`` on
rate limits, and never retrying errors marked non-retryable (a denial from
the approval gate must never be retried into a duplicate send).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TypeVar

import httpx
import structlog
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception,
    stop_after_attempt,
    wait_random_exponential,
)

from otto.core.errors import OttoError, RateLimitError

T = TypeVar("T")

logger = structlog.get_logger("otto.retry")

_TRANSIENT_HTTPX = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ReadTimeout,
    httpx.WriteTimeout,
    httpx.PoolTimeout,
    httpx.RemoteProtocolError,
)


def is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, OttoError):
        return exc.retryable
    if isinstance(exc, _TRANSIENT_HTTPX):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in (408, 429, 500, 502, 503, 504)
    return False


def _wait_with_retry_after(base: wait_random_exponential) -> Callable[[RetryCallState], float]:
    def wait(state: RetryCallState) -> float:
        exc = state.outcome.exception() if state.outcome else None
        if isinstance(exc, RateLimitError) and exc.retry_after is not None:
            return exc.retry_after
        return base(state)

    return wait


async def with_retries(
    operation: Callable[[], Awaitable[T]],
    *,
    max_attempts: int = 4,
    max_wait: float = 30.0,
    op_name: str | None = None,
) -> T:
    """Run a zero-argument async ``operation`` with Otto's retry policy.

    Callers pass a closure (that is how every integration uses it), which
    keeps the signature typeable — ``ParamSpec`` cannot be combined with the
    keyword-only options below.

    Only exceptions classified retryable by :func:`is_retryable` are
    retried; everything else propagates immediately.
    """
    name = op_name or getattr(operation, "__qualname__", repr(operation))
    base_wait = wait_random_exponential(multiplier=1, max=max_wait)

    async for attempt in AsyncRetrying(
        retry=retry_if_exception(is_retryable),
        stop=stop_after_attempt(max_attempts),
        wait=_wait_with_retry_after(base_wait),
        reraise=True,
    ):
        with attempt:
            if attempt.retry_state.attempt_number > 1:
                logger.warning(
                    "retrying", operation=name, attempt=attempt.retry_state.attempt_number
                )
            return await operation()
    raise AssertionError("unreachable")  # pragma: no cover — reraise=True guarantees exit above
