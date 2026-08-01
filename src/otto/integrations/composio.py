"""Composio MCP integration.

Composio (July 2026) serves per-user **Tool Router** sessions over
streamable HTTP: ``POST /api/v3.1/tool_router/session`` with an
``x-api-key`` header returns an MCP URL bound to a ``user_id`` and a set of
toolkits. Otto creates one session per *channel group* so each agent only
ever sees its own tools, and connects to each with the Agents SDK's
``MCPServerStreamableHttp``.

Safety model:

* **Read tools** (fetch email, search web, get profile, ...) are exposed to
  agents directly via each MCP server's static allowlist filter.
* **Write tools** (send email, create post, upload video) are *never*
  exposed to the model. They are invoked exclusively through
  :meth:`ComposioMCP.call_tool` from Otto's own function tools, which run
  the human-approval gate first. A model cannot bypass the gate because the
  write tools simply do not exist in its tool list.

Explicit MCP URLs from settings (``OTTO_COMPOSIO__<GROUP>_MCP_URL``)
override session creation — useful for dedicated MCP servers generated in
the Composio dashboard.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx
import structlog
from agents.mcp import MCPServer, MCPServerStreamableHttp, create_static_tool_filter

from otto.config.settings import Settings
from otto.core.errors import ConfigurationError, IntegrationError
from otto.core.retry import with_retries
from otto.integrations.base import Integration
from otto.memory.store import KVStore

logger = structlog.get_logger("otto.integrations.composio")

_SESSION_ENDPOINT = "https://backend.composio.dev/api/v3.1/tool_router/session"


@dataclass(frozen=True, slots=True)
class ToolkitGroup:
    """One channel's toolkit bundle and its tool exposure policy."""

    name: str  # otto-side group id: "email", "linkedin", ...
    toolkits: tuple[str, ...]  # composio toolkit slugs
    read_tools: tuple[str, ...]  # exposed to the model via MCP
    write_tools: tuple[str, ...]  # reachable only through gated call_tool()
    #: read_tools == ("*",) exposes every tool (safe for no-auth search kits)
    settings_url_field: str = ""


TOOLKIT_GROUPS: dict[str, ToolkitGroup] = {
    "email": ToolkitGroup(
        name="email",
        toolkits=("gmail",),
        read_tools=("GMAIL_FETCH_EMAILS", "GMAIL_CREATE_EMAIL_DRAFT", "GMAIL_GET_PROFILE"),
        write_tools=("GMAIL_SEND_EMAIL", "GMAIL_REPLY_TO_THREAD"),
        settings_url_field="gmail_mcp_url",
    ),
    "linkedin": ToolkitGroup(
        name="linkedin",
        toolkits=("linkedin",),
        read_tools=("LINKEDIN_GET_MY_INFO",),
        write_tools=(
            "LINKEDIN_CREATE_LINKED_IN_POST",
            "LINKEDIN_CREATE_ARTICLE_OR_URL_SHARE",
        ),
        settings_url_field="linkedin_mcp_url",
    ),
    "twitter": ToolkitGroup(
        name="twitter",
        toolkits=("twitter",),
        read_tools=("TWITTER_RECENT_SEARCH", "TWITTER_USER_LOOKUP_ME"),
        write_tools=("TWITTER_CREATION_OF_A_POST", "TWITTER_UPLOAD_MEDIA"),
        settings_url_field="twitter_mcp_url",
    ),
    "youtube": ToolkitGroup(
        name="youtube",
        toolkits=("youtube",),
        read_tools=("YOUTUBE_LIST_USER_VIDEOS",),
        write_tools=("YOUTUBE_UPLOAD_VIDEO", "YOUTUBE_MULTIPART_UPLOAD_VIDEO"),
        settings_url_field="youtube_mcp_url",
    ),
    "search": ToolkitGroup(
        name="search",
        toolkits=("composio_search",),
        read_tools=("*",),  # entire toolkit is read-only, no-auth
        write_tools=(),
        settings_url_field="search_mcp_url",
    ),
}


class ComposioMCP(Integration):
    name = "composio"

    def __init__(self, settings: Settings, kv: KVStore) -> None:
        self._settings = settings.composio
        self._kv = kv
        self._servers: dict[str, MCPServer] = {}
        self._http: httpx.AsyncClient | None = None

    # -- lifecycle -----------------------------------------------------------

    async def start(self) -> None:
        if self._http is not None:
            return
        self._http = httpx.AsyncClient(timeout=30.0)

    async def aclose(self) -> None:
        for group_name, server in list(self._servers.items()):
            try:
                await server.cleanup()  # type: ignore[no-untyped-call]
            except Exception:  # noqa: BLE001 — aclose must never raise
                logger.warning("composio_server_cleanup_failed", group=group_name)
        self._servers.clear()
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def health_check(self) -> bool:
        return self._settings.api_key is not None or any(
            getattr(self._settings, g.settings_url_field) for g in TOOLKIT_GROUPS.values()
        )

    # -- MCP servers ---------------------------------------------------------

    def group_configured(self, group_name: str) -> bool:
        group = TOOLKIT_GROUPS[group_name]
        explicit = getattr(self._settings, group.settings_url_field)
        return bool(explicit) or self._settings.api_key is not None

    async def server_for(self, group_name: str) -> MCPServer:
        """Return a connected MCP server for a group, creating it on demand.

        The returned server exposes only the group's read tools. A cached
        Tool Router session URL can go stale (Composio expires it), which
        surfaces as a connect failure: drop the cached URL, mint a fresh
        session, and try once more before giving up.
        """
        if group_name in self._servers:
            return self._servers[group_name]
        group = TOOLKIT_GROUPS[group_name]
        url = await self._resolve_url(group)
        try:
            server = await self._connect(group, url)
        except IntegrationError:
            if not self._session_is_recoverable(group):
                raise
            logger.warning("composio_session_stale", group=group.name)
            await self.invalidate_session(group_name)
            server = await self._connect(group, await self._resolve_url(group))
        self._servers[group_name] = server
        logger.info("composio_mcp_connected", group=group.name)
        return server

    def _session_is_recoverable(self, group: ToolkitGroup) -> bool:
        """True when the URL came from a cached session we can re-mint."""
        explicit: str | None = getattr(self._settings, group.settings_url_field)
        return not explicit and self._settings.api_key is not None

    async def _connect(self, group: ToolkitGroup, url: str) -> MCPServer:
        headers = {}
        if self._settings.api_key is not None:
            headers["x-api-key"] = self._settings.api_key.get_secret_value()

        tool_filter = None
        if group.read_tools != ("*",):
            tool_filter = create_static_tool_filter(allowed_tool_names=list(group.read_tools))

        server = MCPServerStreamableHttp(
            name=f"composio-{group.name}",
            params={"url": url, "headers": headers, "timeout": 30.0},
            cache_tools_list=True,
            client_session_timeout_seconds=30.0,
            tool_filter=tool_filter,
            max_retry_attempts=2,
        )
        try:
            await server.connect()  # type: ignore[no-untyped-call]
        except Exception as exc:
            raise IntegrationError(
                f"Could not connect to the Composio MCP server for {group.name!r}: {exc}",
                service="composio",
                retryable=True,
            ) from exc
        return server

    async def call_tool(
        self, group_name: str, tool_name: str, arguments: dict[str, Any]
    ) -> str:
        """Invoke one Composio tool directly (used by Otto's gated tools).

        Only tools declared in the group's read/write lists may be called —
        a typo'd or unexpected tool name fails closed.
        """
        group = TOOLKIT_GROUPS[group_name]
        allowed = set(group.write_tools) | set(group.read_tools)
        if group.read_tools != ("*",) and tool_name not in allowed:
            raise IntegrationError(
                f"Tool {tool_name!r} is not permitted for group {group_name!r}",
                service="composio",
            )
        # Writes are never retried: a send that succeeded but whose response
        # was lost would be re-sent, duplicating an email or a post. Reads are
        # idempotent, so a transient failure there is worth one more attempt.
        is_write = tool_name in group.write_tools
        server = await self.server_for(group_name)

        async def _invoke() -> str:
            result = await server.call_tool(tool_name, arguments)
            texts = [
                str(getattr(item, "text", ""))
                for item in (result.content or [])
                if getattr(item, "type", None) == "text"
            ]
            payload = "\n".join(texts) if texts else ""
            if result.isError:
                raise IntegrationError(
                    f"Composio tool {tool_name} failed: {payload[:800]}",
                    service="composio",
                    retryable=False,
                )
            return payload

        return await with_retries(
            _invoke,
            op_name=f"composio.{tool_name}",
            max_attempts=1 if is_write else 2,
        )

    # -- session management ---------------------------------------------------

    async def _resolve_url(self, group: ToolkitGroup) -> str:
        explicit: str | None = getattr(self._settings, group.settings_url_field)
        if explicit:
            return explicit
        if self._settings.api_key is None:
            raise ConfigurationError(
                f"Composio is not configured for {group.name!r}: set "
                f"OTTO_COMPOSIO__API_KEY (plus a connected account) or an "
                f"explicit OTTO_COMPOSIO__{group.settings_url_field.upper()}."
            )
        cache_key = f"composio.session.{group.name}.{self._user_id}"
        cached = await self._kv.get(cache_key)
        if cached:
            return cached
        url = await self._create_session(group)
        await self._kv.set(cache_key, url)
        return url

    async def invalidate_session(self, group_name: str) -> None:
        """Drop a cached session URL (e.g. after Composio returns 404 for it)."""
        group = TOOLKIT_GROUPS[group_name]
        await self._kv.delete(f"composio.session.{group.name}.{self._user_id}")
        server = self._servers.pop(group_name, None)
        if server is not None:
            try:
                await server.cleanup()  # type: ignore[no-untyped-call]
            except Exception:  # noqa: BLE001
                logger.warning("composio_server_cleanup_failed", group=group_name)

    @property
    def _user_id(self) -> str:
        return self._settings.user_id or "otto-default"

    async def _create_session(self, group: ToolkitGroup) -> str:
        assert self._http is not None, "call start() first"
        assert self._settings.api_key is not None

        async def _post() -> str:
            assert self._http is not None
            response = await self._http.post(
                _SESSION_ENDPOINT,
                headers={"x-api-key": self._settings.api_key.get_secret_value()},  # type: ignore[union-attr]
                json={"user_id": self._user_id, "toolkits": list(group.toolkits)},
            )
            if response.status_code == 429:
                raise IntegrationError(
                    "Composio rate limited session creation",
                    service="composio",
                    status_code=429,
                    retryable=True,
                )
            if response.status_code >= 400:
                raise IntegrationError(
                    f"Composio session creation failed with HTTP "
                    f"{response.status_code}: {response.text[:500]}",
                    service="composio",
                    status_code=response.status_code,
                    retryable=response.status_code >= 500,
                )
            body = response.json()
            mcp = body.get("mcp") or {}
            url = mcp.get("url") or body.get("mcp_url")
            if not url:
                raise IntegrationError(
                    f"Composio session response had no MCP URL: {str(body)[:300]}",
                    service="composio",
                )
            return str(url)

        url = await with_retries(_post, op_name=f"composio.session.{group.name}")
        logger.info("composio_session_created", group=group.name, user_id=self._user_id)
        return url
