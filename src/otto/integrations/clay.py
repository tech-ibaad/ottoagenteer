"""Clay lead-enrichment integration.

Clay (clay.com) has **no public synchronous enrichment REST API**. The
supported automation pattern is asynchronous, table-mediated:

1. Otto POSTs a flat JSON lead row to a Clay table's *webhook source* URL
   (``settings.webhook_url``), authenticated with the table's
   ``x-clay-webhook-auth`` token, and includes a unique ``request_id``.
2. Clay runs its enrichment columns on the new row.
3. A final **HTTP API column** in the Clay table POSTs the enriched row
   back to Otto's local callback listener at
   ``http://<callback_host>:<callback_port>/webhooks/clay``.

Clay table configuration (one-time, in the Clay UI):

* Add a **"Monitor Webhook" source** to the table; copy its URL into
  ``OTTO_CLAY__WEBHOOK_URL`` and its auth token into
  ``OTTO_CLAY__WEBHOOK_AUTH_TOKEN``.
* Add your enrichment columns (Find Email, Enrich Person, ...).
* Add a trailing **"HTTP API" column** that POSTs JSON to
  ``http://<host>:<port>/webhooks/clay`` with header
  ``Authorization: Bearer <webhook_auth_token>`` (the webhook auth token
  doubles as the callback shared secret) and a body containing the
  original ``request_id`` (mapped through from the source row) plus every
  enriched field.

:meth:`ClayIntegration.enrich_and_wait` correlates the callback to the
submission via ``request_id`` and resolves an in-process future.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any

import httpx
import structlog

from otto.config.settings import ClaySettings
from otto.core.errors import ConfigurationError, IntegrationError
from otto.core.retry import with_retries
from otto.core.types import Lead
from otto.integrations.base import Integration
from otto.memory.store import KVStore

logger = structlog.get_logger("otto.integrations.clay")

_MAX_PAYLOAD_BYTES = 100_000  # Clay webhook sources reject bodies >= 100 KB
_MAX_CALLBACK_BODY = 1_000_000
_CALLBACK_PATH = "/webhooks/clay"


class _Throttle:
    """Simple interval lock: at most ``rate`` acquisitions per second."""

    def __init__(self, rate: float) -> None:
        self._interval = 1.0 / rate
        self._lock = asyncio.Lock()
        self._next_at = 0.0

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            delay = self._next_at - now
            self._next_at = max(now, self._next_at) + self._interval
            if delay > 0:
                await asyncio.sleep(delay)


class _CallbackServer:
    """Minimal HTTP/1.1 listener for Clay's small JSON callback POSTs.

    Deliberately not a full HTTP server: Clay's HTTP API column sends one
    small ``POST`` with ``Content-Length``, which is all we parse.
    """

    def __init__(
        self,
        host: str,
        port: int,
        secret: str | None,
        dispatch: Any,  # Callable[[dict[str, Any]], None]
    ) -> None:
        self._host = host
        self._port = port
        self._secret = secret
        self._dispatch = dispatch
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        if self._server is None:
            self._server = await asyncio.start_server(self._handle, self._host, self._port)

    async def aclose(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            status, body = await self._process(reader)
            payload = json.dumps(body).encode()
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode() + payload
            )
            await writer.drain()
        except Exception:  # noqa: BLE001 — a bad client must not kill the listener
            logger.warning("clay_callback_handler_error", exc_info=True)
        finally:
            writer.close()

    async def _process(self, reader: asyncio.StreamReader) -> tuple[str, dict[str, Any]]:
        request_line = (await reader.readline()).decode("latin-1").strip()
        parts = request_line.split(" ")
        if len(parts) != 3 or parts[0] != "POST" or parts[1] != _CALLBACK_PATH:
            return "404 Not Found", {"error": "not found"}
        headers: dict[str, str] = {}
        while True:
            line = (await reader.readline()).decode("latin-1").strip()
            if not line:
                break
            key, _, value = line.partition(":")
            headers[key.strip().lower()] = value.strip()
        if self._secret is not None and headers.get("authorization") != f"Bearer {self._secret}":
            return "401 Unauthorized", {"error": "bad token"}
        try:
            length = int(headers.get("content-length", ""))
        except ValueError:
            return "411 Length Required", {"error": "content-length required"}
        if length < 0 or length > _MAX_CALLBACK_BODY:
            return "413 Payload Too Large", {"error": "body too large"}
        raw = await reader.readexactly(length)
        try:
            body = json.loads(raw)
        except ValueError:
            return "400 Bad Request", {"error": "invalid json"}
        if not isinstance(body, dict):
            return "400 Bad Request", {"error": "expected a JSON object"}
        self._dispatch(body)
        return "200 OK", {"ok": True}


class ClayIntegration(Integration):
    """Push leads into a Clay table and await enriched rows back."""

    name = "clay"

    #: KV prefix for submitted-but-unanswered enrichments.
    PENDING_PREFIX = "clay.pending."
    #: KV prefix for rows that arrived with nobody waiting (late callbacks).
    RESULT_PREFIX = "clay.result."

    def __init__(self, settings: ClaySettings, kv: KVStore | None = None) -> None:
        self._settings = settings
        self._kv = kv
        self._http: httpx.AsyncClient | None = None
        self._throttle = _Throttle(rate=8.0)  # Clay webhook sources cap ~10 req/s
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._callback = _CallbackServer(
            settings.callback_host,
            settings.callback_port,
            (
                settings.webhook_auth_token.get_secret_value()
                if settings.webhook_auth_token
                else None
            ),
            self._on_callback,
        )

    # -- lifecycle -----------------------------------------------------------

    async def start(self) -> None:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=30.0)
        self._loop = asyncio.get_running_loop()
        await self._callback.start()
        logger.info(
            "clay_callback_listening",
            host=self._settings.callback_host,
            port=self._settings.callback_port,
            callback_url=self._settings.callback_url,
        )
        if not self._settings.public_callback_url:
            logger.warning(
                "clay_callback_not_publicly_reachable",
                hint=(
                    "Clay's cloud cannot POST to a loopback address. Expose the listener "
                    "(e.g. a tunnel) and set OTTO_CLAY__PUBLIC_CALLBACK_URL, or enrichment "
                    "will always time out."
                ),
            )

    async def aclose(self) -> None:
        try:
            await self._callback.aclose()
        except Exception:  # noqa: BLE001 — aclose must never raise
            logger.warning("clay_callback_close_failed", exc_info=True)
        for future in self._pending.values():
            if not future.done():
                future.cancel()
        self._pending.clear()
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def health_check(self) -> bool:
        """Configured *and* able to receive answers.

        A loopback-only callback is reported unhealthy on purpose: submissions
        would succeed and then silently never complete.
        """
        return self._settings.webhook_url is not None and bool(
            self._settings.public_callback_url
        )

    # -- API -----------------------------------------------------------------

    async def submit_lead(self, lead: Lead) -> str:
        """POST one lead row to the Clay table webhook; returns the request_id."""
        if self._settings.webhook_url is None:
            raise ConfigurationError("Clay is not configured: set OTTO_CLAY__WEBHOOK_URL.")
        assert self._http is not None, "call start() first"
        request_id = uuid.uuid4().hex
        payload: dict[str, Any] = {
            "request_id": request_id,
            "lead_id": lead.id,
            "full_name": lead.full_name,
            "company": lead.company,
            "title": lead.title,
            "email": lead.email,
            "linkedin_url": lead.linkedin_url,
            "twitter_handle": lead.twitter_handle,
            "website": lead.website,
            "location": lead.location,
        }
        body = json.dumps(payload).encode()
        if len(body) >= _MAX_PAYLOAD_BYTES:
            raise IntegrationError(
                "Clay webhook payload exceeds the 100KB limit", service="clay"
            )
        headers = {"Content-Type": "application/json"}
        if self._settings.webhook_auth_token is not None:
            headers["x-clay-webhook-auth"] = self._settings.webhook_auth_token.get_secret_value()

        async def _post() -> None:
            assert self._http is not None
            await self._throttle.acquire()
            response = await self._http.post(
                str(self._settings.webhook_url), content=body, headers=headers
            )
            if response.status_code >= 400:
                raise IntegrationError(
                    f"Clay webhook rejected the lead with HTTP {response.status_code}: "
                    f"{response.text[:300]}",
                    service="clay",
                    status_code=response.status_code,
                    retryable=response.status_code in (408, 429) or response.status_code >= 500,
                )

        await with_retries(_post, op_name="clay.submit_lead")
        # Record the outstanding request before we start waiting: Clay may
        # answer minutes later, possibly after a restart.
        if self._kv is not None:
            await self._kv.set(
                f"{self.PENDING_PREFIX}{request_id}",
                json.dumps({"lead_id": lead.id, "submitted_at": time.time()}),
            )
        logger.info("clay_lead_submitted", request_id=request_id, lead_id=lead.id)
        return request_id

    async def enrich_and_wait(
        self, lead: Lead, timeout: float | None = None  # noqa: ASYNC109 — public contract
    ) -> dict[str, Any]:
        """Submit a lead and block until Clay's callback returns the enriched row."""
        request_id = await self.submit_lead(lead)
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        effective_timeout = (
            timeout if timeout is not None else self._settings.enrichment_timeout_seconds
        )
        try:
            row = await asyncio.wait_for(future, timeout=effective_timeout)
        except TimeoutError:
            raise IntegrationError(
                f"Clay enrichment for request {request_id} did not call back within "
                f"{effective_timeout:.0f}s. The row is still queued: if Clay answers later, "
                f"'otto enrichments' will show it. Check that the table's HTTP API column "
                f"POSTs to {self._settings.callback_url} and that the URL is reachable from "
                f"Clay's cloud (a loopback address is not).",
                service="clay",
                retryable=False,
            ) from None
        finally:
            self._pending.pop(request_id, None)
        await self._forget_pending(request_id)
        return row

    async def take_result(self, request_id: str) -> dict[str, Any] | None:
        """Claim a row that arrived while nobody was waiting, if any."""
        if self._kv is None:
            return None
        raw = await self._kv.get(f"{self.RESULT_PREFIX}{request_id}")
        if raw is None:
            return None
        await self._kv.delete(f"{self.RESULT_PREFIX}{request_id}")
        await self._forget_pending(request_id)
        try:
            payload: dict[str, Any] = json.loads(raw)
        except ValueError:
            return None
        return payload

    async def _forget_pending(self, request_id: str) -> None:
        if self._kv is not None:
            await self._kv.delete(f"{self.PENDING_PREFIX}{request_id}")

    # -- callback dispatch -----------------------------------------------------

    def _on_callback(self, body: dict[str, Any]) -> None:
        request_id = body.get("request_id")
        if not isinstance(request_id, str):
            logger.warning("clay_callback_missing_request_id", keys=sorted(body))
            return
        future = self._pending.get(request_id)
        if future is None or future.done():
            # Nobody is waiting — most likely Otto restarted while Clay was
            # working. Keep the row so the work is not lost.
            logger.info("clay_callback_stored_for_later", request_id=request_id)
            if self._kv is not None and self._loop is not None:
                self._loop.create_task(  # noqa: RUF006 — fire-and-forget persistence
                    self._kv.set(f"{self.RESULT_PREFIX}{request_id}", json.dumps(body, default=str))
                )
            return
        future.set_result(body)
        logger.info("clay_enrichment_received", request_id=request_id)
