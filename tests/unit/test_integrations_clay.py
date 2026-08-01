"""Unit tests for the Clay integration."""

from __future__ import annotations

import asyncio
import json
import socket
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from otto.config.settings import ClaySettings
from otto.core.errors import ConfigurationError, IntegrationError
from otto.core.types import Lead
from otto.integrations.clay import ClayIntegration


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _lead() -> Lead:
    return Lead(full_name="Ada Lovelace", company="Analytical Engines", source="test")


def _settings(port: int | None = None) -> ClaySettings:
    return ClaySettings(
        webhook_url="https://api.clay.com/v3/sources/webhook/abc",
        webhook_auth_token=SecretStr("secret-token"),
        callback_host="127.0.0.1",
        callback_port=port or _free_port(),
        enrichment_timeout_seconds=5.0,
    )


async def test_submit_lead_payload_and_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True})

    integration = ClayIntegration(_settings())
    integration._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        request_id = await integration.submit_lead(_lead())
    finally:
        await integration._http.aclose()
        integration._http = None

    assert captured["body"]["request_id"] == request_id
    assert captured["body"]["full_name"] == "Ada Lovelace"
    assert captured["headers"]["x-clay-webhook-auth"] == "secret-token"


async def test_submit_lead_requires_webhook_url() -> None:
    integration = ClayIntegration(ClaySettings(callback_port=_free_port()))
    with pytest.raises(ConfigurationError):
        await integration.submit_lead(_lead())


async def test_throttle_spaces_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    integration = ClayIntegration(_settings())
    integration._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    loop = asyncio.get_running_loop()
    start = loop.time()
    try:
        for _ in range(3):
            await integration.submit_lead(_lead())
    finally:
        await integration._http.aclose()
        integration._http = None
    # 8 req/s -> third request must wait at least ~2 intervals (0.25s)
    assert loop.time() - start >= 0.2


async def test_callback_round_trip() -> None:
    settings = _settings()
    outbound_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        outbound_calls.append(request.url.path)
        return httpx.Response(200)

    async with ClayIntegration(settings) as integration:
        assert integration._http is not None
        await integration._http.aclose()
        integration._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))

        task = asyncio.ensure_future(integration.enrich_and_wait(_lead(), timeout=5.0))
        while not integration._pending:  # noqa: ASYNC110 — simple test poll
            await asyncio.sleep(0.01)
        request_id = next(iter(integration._pending))

        async with httpx.AsyncClient() as client:
            response = await client.post(
                f"http://127.0.0.1:{settings.callback_port}/webhooks/clay",
                json={"request_id": request_id, "email": "ada@example.com"},
                headers={"Authorization": "Bearer secret-token"},
            )
        assert response.status_code == 200
        result = await task
        assert result["email"] == "ada@example.com"


async def test_callback_rejects_bad_token() -> None:
    settings = _settings()
    async with ClayIntegration(settings) as integration:
        assert integration is not None
        async with httpx.AsyncClient() as client:
            response = await client.post(
                f"http://127.0.0.1:{settings.callback_port}/webhooks/clay",
                json={"request_id": "nope"},
                headers={"Authorization": "Bearer wrong"},
            )
        assert response.status_code == 401


async def test_enrich_and_wait_timeout() -> None:
    settings = _settings()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    async with ClayIntegration(settings) as integration:
        assert integration._http is not None
        await integration._http.aclose()
        integration._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with pytest.raises(IntegrationError) as excinfo:
            await integration.enrich_and_wait(_lead(), timeout=0.05)
        assert excinfo.value.retryable is False
        assert "/webhooks/clay" in excinfo.value.message
        assert not integration._pending
