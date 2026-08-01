"""Tests for the Composio integration's safety-critical behaviour.

The MCP server itself is faked: what matters here is the tool-exposure
policy, that writes are never retried (a retried send is a duplicate send),
and that a stale cached session URL recovers exactly once.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from otto.config.settings import ComposioSettings, Settings
from otto.core.errors import ConfigurationError, IntegrationError
from otto.integrations.composio import TOOLKIT_GROUPS, ComposioMCP
from otto.memory.db import Database
from otto.memory.store import MemoryStores


class FakeContent:
    def __init__(self, text: str) -> None:
        self.type = "text"
        self.text = text


class FakeResult:
    def __init__(self, text: str = "ok", is_error: bool = False) -> None:
        self.content = [FakeContent(text)]
        self.isError = is_error  # noqa: N815 - mirrors the MCP SDK's field name


class FakeServer:
    """Records calls and can fail a given number of times first."""

    def __init__(self, *, fail_times: int = 0, exc: Exception | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._fail_times = fail_times
        self._exc = exc or IntegrationError(
            "transient", service="composio", retryable=True
        )

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> FakeResult:
        self.calls.append((tool_name, arguments))
        if self._fail_times > 0:
            self._fail_times -= 1
            raise self._exc
        return FakeResult()

    async def cleanup(self) -> None:
        pass


@pytest.fixture
async def kv(tmp_path: Path):
    db = Database(tmp_path / "otto.db")
    await db.connect()
    try:
        yield MemoryStores(db).kv
    finally:
        await db.close()


def _settings(**overrides: Any) -> Settings:
    composio = ComposioSettings(api_key=SecretStr("key"), user_id="u1", **overrides)
    return Settings(composio=composio, _env_file=None)  # type: ignore[call-arg]


async def test_write_tools_are_never_retried(kv, monkeypatch: pytest.MonkeyPatch) -> None:
    """A send that fails after reaching the provider must not be repeated."""
    integration = ComposioMCP(_settings(gmail_mcp_url="https://mcp.example/gmail"), kv)
    server = FakeServer(fail_times=1)
    monkeypatch.setattr(integration, "_connect", _connect_returning(server))

    with pytest.raises(IntegrationError):
        await integration.call_tool("email", "GMAIL_SEND_EMAIL", {"body": "hi"})
    assert len(server.calls) == 1  # one attempt only


async def test_read_tools_are_retried_once(kv, monkeypatch: pytest.MonkeyPatch) -> None:
    integration = ComposioMCP(_settings(gmail_mcp_url="https://mcp.example/gmail"), kv)
    server = FakeServer(fail_times=1)
    monkeypatch.setattr(integration, "_connect", _connect_returning(server))

    result = await integration.call_tool("email", "GMAIL_FETCH_EMAILS", {"query": "x"})
    assert result == "ok"
    assert len(server.calls) == 2


async def test_unknown_tool_fails_closed(kv) -> None:
    integration = ComposioMCP(_settings(gmail_mcp_url="https://mcp.example/gmail"), kv)
    with pytest.raises(IntegrationError, match="not permitted"):
        await integration.call_tool("email", "GMAIL_DELETE_EVERYTHING", {})


async def test_stale_session_is_reminted_once(kv, monkeypatch: pytest.MonkeyPatch) -> None:
    """A cached Tool Router URL that no longer connects is dropped and retried."""
    integration = ComposioMCP(_settings(), kv)
    await kv.set("composio.session.email.u1", "https://mcp.example/stale")
    created: list[str] = []

    async def fake_create_session(group: Any) -> str:
        created.append(group.name)
        return "https://mcp.example/fresh"

    monkeypatch.setattr(integration, "_create_session", fake_create_session)

    attempts: list[str] = []
    good = FakeServer()

    async def fake_connect(group: Any, url: str) -> FakeServer:
        attempts.append(url)
        if url.endswith("stale"):
            raise IntegrationError("session expired", service="composio", retryable=True)
        return good

    monkeypatch.setattr(integration, "_connect", fake_connect)

    server = await integration.server_for("email")

    assert server is good
    assert attempts == ["https://mcp.example/stale", "https://mcp.example/fresh"]
    assert created == ["email"]
    assert await kv.get("composio.session.email.u1") == "https://mcp.example/fresh"


async def test_explicit_url_failure_is_not_reminted(
    kv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With an operator-supplied URL there is no session to re-mint."""
    integration = ComposioMCP(_settings(gmail_mcp_url="https://mcp.example/fixed"), kv)
    attempts: list[str] = []

    async def fake_connect(group: Any, url: str) -> FakeServer:
        attempts.append(url)
        raise IntegrationError("down", service="composio", retryable=True)

    monkeypatch.setattr(integration, "_connect", fake_connect)

    with pytest.raises(IntegrationError):
        await integration.server_for("email")
    assert attempts == ["https://mcp.example/fixed"]


async def test_unconfigured_group_raises_configuration_error(kv) -> None:
    integration = ComposioMCP(Settings(_env_file=None), kv)  # type: ignore[call-arg]
    with pytest.raises(ConfigurationError, match="not configured"):
        await integration.server_for("email")


def test_no_write_tool_is_exposed_to_the_model() -> None:
    """The core safety property: reads and writes never overlap."""
    for group in TOOLKIT_GROUPS.values():
        assert not (set(group.read_tools) & set(group.write_tools)), group.name
        if group.write_tools:
            assert group.read_tools != ("*",), (
                f"{group.name} exposes every tool but also declares write tools"
            )


def _connect_returning(server: FakeServer):
    async def _connect(group: Any, url: str) -> FakeServer:
        return server

    return _connect
