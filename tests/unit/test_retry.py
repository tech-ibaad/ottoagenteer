"""Tests for otto.core.retry.with_retries."""

from __future__ import annotations

import httpx
import pytest

from otto.core.errors import IntegrationError, RateLimitError
from otto.core.retry import is_retryable, with_retries


class Flaky:
    """Fails ``failures`` times with ``exc``, then returns ``result``."""

    def __init__(self, exc: BaseException, failures: int, result: str = "ok") -> None:
        self.exc = exc
        self.failures = failures
        self.result = result
        self.calls = 0

    async def __call__(self) -> str:
        self.calls += 1
        if self.calls <= self.failures:
            raise self.exc
        return self.result


def _http_status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://api.example.com/x")
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError(f"HTTP {status}", request=request, response=response)


async def test_succeeds_after_transient_failures():
    op = Flaky(IntegrationError("blip", service="clay", retryable=True), failures=2)
    result = await with_retries(op, max_attempts=4, max_wait=0.01)
    assert result == "ok"
    assert op.calls == 3


async def test_non_retryable_raises_immediately():
    op = Flaky(IntegrationError("nope", service="clay", retryable=False), failures=99)
    with pytest.raises(IntegrationError, match="nope"):
        await with_retries(op, max_attempts=4, max_wait=0.01)
    assert op.calls == 1


async def test_rate_limit_retry_after_honored():
    exc = RateLimitError("slow down", service="composio", retry_after=0.01)
    op = Flaky(exc, failures=2)
    result = await with_retries(op, max_attempts=4, max_wait=30.0)
    assert result == "ok"
    assert op.calls == 3


async def test_http_500_is_retried():
    op = Flaky(_http_status_error(500), failures=2)
    assert is_retryable(_http_status_error(500))
    result = await with_retries(op, max_attempts=4, max_wait=0.01)
    assert result == "ok"
    assert op.calls == 3


async def test_http_400_is_not_retried():
    op = Flaky(_http_status_error(400), failures=99)
    assert not is_retryable(_http_status_error(400))
    with pytest.raises(httpx.HTTPStatusError):
        await with_retries(op, max_attempts=4, max_wait=0.01)
    assert op.calls == 1


async def test_max_attempts_exhaustion_reraises():
    op = Flaky(IntegrationError("still down", service="heygen", retryable=True), failures=99)
    with pytest.raises(IntegrationError, match="still down"):
        await with_retries(op, max_attempts=3, max_wait=0.01)
    assert op.calls == 3
