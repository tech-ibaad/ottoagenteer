"""Unit tests for the HeyGen integration."""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest
from pydantic import SecretStr

from otto.config.settings import HeyGenSettings
from otto.core.errors import ConfigurationError, IntegrationError, RateLimitError
from otto.integrations.heygen import HeyGenIntegration


def _settings() -> HeyGenSettings:
    return HeyGenSettings(
        api_key=SecretStr("hg-key"),
        default_avatar_id="avatar-1",
        default_voice_id="voice-1",
        poll_interval_seconds=0.01,
        poll_timeout_seconds=1.0,
    )


def _integration(handler: Callable[[httpx.Request], httpx.Response]) -> HeyGenIntegration:
    integration = HeyGenIntegration(_settings())
    integration._http = httpx.AsyncClient(
        base_url="https://api.heygen.com",
        headers={"x-api-key": "hg-key"},
        transport=httpx.MockTransport(handler),
    )
    return integration


async def test_create_and_poll_happy_path() -> None:
    statuses = iter(["pending", "processing", "completed"])
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v3/videos":
            seen["body"] = json.loads(request.content)
            seen["api_key"] = request.headers.get("x-api-key")
            return httpx.Response(200, json={"video_id": "vid-123"})
        if request.method == "GET" and request.url.path == "/v3/videos/vid-123":
            status = next(statuses)
            data: dict[str, object] = {"status": status}
            if status == "completed":
                data["video_url"] = "https://cdn.heygen.com/vid-123.mp4?sig=x"
            return httpx.Response(200, json={"data": data})
        return httpx.Response(404)

    integration = _integration(handler)
    video_id = await integration.create_avatar_video(script="Hello world", title="Demo")
    assert video_id == "vid-123"
    body = seen["body"]
    assert body == {
        "type": "avatar",
        "avatar_id": "avatar-1",
        "voice_id": "voice-1",
        "script": "Hello world",
        "resolution": "1080p",
        "aspect_ratio": "16:9",
        "title": "Demo",
    }
    assert seen["api_key"] == "hg-key"

    observed: list[str] = []
    url = await integration.wait_for_video("vid-123", on_status=observed.append)
    assert url == "https://cdn.heygen.com/vid-123.mp4?sig=x"
    assert observed == ["pending", "processing", "completed"]
    await integration.aclose()


async def test_failed_status_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"data": {"status": "failed", "failure_message": "avatar not found"}}
        )

    integration = _integration(handler)
    with pytest.raises(IntegrationError) as excinfo:
        await integration.wait_for_video("vid-bad")
    assert "avatar not found" in excinfo.value.message
    assert excinfo.value.retryable is False
    await integration.aclose()


async def test_rate_limit_raises_rate_limit_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        # Retry-After 0 keeps the retry loop instant; every attempt still 429s.
        return httpx.Response(429, headers={"Retry-After": "0"})

    integration = _integration(handler)
    with pytest.raises(RateLimitError) as excinfo:
        await integration.list_avatars()
    assert excinfo.value.retry_after == 0.0
    await integration.aclose()


async def test_missing_defaults_raise_configuration_error() -> None:
    integration = HeyGenIntegration(HeyGenSettings(api_key=SecretStr("k")))
    with pytest.raises(ConfigurationError):
        await integration.create_avatar_video(script="hi")
