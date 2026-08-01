"""Provider-agnostic OAuth 2.0 building blocks: PKCE, loopback capture, tokens.

Only what a native/CLI app needs (RFC 8252): authorization code with PKCE
(RFC 7636) and a loopback redirect. There is no client secret — a public
client cannot keep one — so the code verifier is what binds the callback to
this process, alongside a random ``state``.

These pieces are deliberately provider-neutral; :mod:`otto.auth.codex_auth`
supplies the endpoints and claims handling.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
import structlog

from otto.core.errors import AuthenticationError

logger = structlog.get_logger("otto.auth.oauth")

_SUCCESS_HTML = b"""<!doctype html><meta charset="utf-8">
<title>Signed in</title>
<body style="font-family:system-ui;margin:4rem auto;max-width:30rem;text-align:center">
<h1>Signed in</h1><p>You can close this tab and return to Otto.</p></body>"""

_FAILURE_HTML = b"""<!doctype html><meta charset="utf-8">
<title>Sign-in failed</title>
<body style="font-family:system-ui;margin:4rem auto;max-width:30rem;text-align:center">
<h1>Sign-in failed</h1><p>Otto did not receive a valid authorization code.
Check the terminal for details.</p></body>"""

#: Refresh a token this long before it actually expires.
REFRESH_MARGIN = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class PKCEPair:
    verifier: str
    challenge: str
    method: str = "S256"


def generate_pkce() -> PKCEPair:
    """A fresh PKCE verifier/challenge pair (RFC 7636, S256)."""
    verifier = _b64url(secrets.token_bytes(32))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return PKCEPair(verifier=verifier, challenge=challenge)


def generate_state() -> str:
    return secrets.token_urlsafe(24)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def build_authorize_url(
    *, issuer: str, path: str, params: dict[str, str | None]
) -> str:
    query = urlencode({k: v for k, v in params.items() if v is not None})
    return f"{issuer.rstrip('/')}{path}?{query}"


def decode_jwt_claims(token: str) -> dict[str, Any]:
    """Read a JWT's payload **without verifying its signature**.

    Otto is not the audience for these tokens and holds no verification key;
    the claims are only used to pick up routing metadata (account id, plan)
    that the provider also enforces server-side. Never make a trust decision
    on this output.
    """
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    payload = parts[1]
    padded = payload + "=" * (-len(payload) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(padded))
    except (ValueError, TypeError):
        logger.warning("jwt_claims_undecodable")
        return {}
    return claims if isinstance(claims, dict) else {}


def jwt_expiry(token: str) -> datetime | None:
    """Return a JWT's ``exp`` timestamp when it is present and usable.

    Like :func:`decode_jwt_claims`, this is routing/freshness metadata only,
    not signature validation.  ChatGPT/Codex access tokens normally carry
    their lifetime in ``exp`` even when the OAuth response omits
    ``expires_in``.
    """
    exp = decode_jwt_claims(token).get("exp")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(exp, UTC)
    except (OverflowError, OSError, ValueError):
        return None


@dataclass(slots=True)
class TokenSet:
    access_token: str
    refresh_token: str | None = None
    id_token: str | None = None
    expires_at: datetime | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def needs_refresh(self) -> bool:
        if self.expires_at is None:
            return False
        return datetime.now(UTC) >= self.expires_at - REFRESH_MARGIN


class LoopbackCallbackServer:
    """One-shot loopback listener that captures ``?code=…&state=…``.

    Deliberately not a general HTTP server: it answers exactly one path, on
    localhost, for the duration of a sign-in. The redirect URI is registered
    with the provider, so the port cannot be chosen freely — a busy port is
    an error the user must resolve, not something to work around.
    """

    def __init__(
        self,
        *,
        host: str,
        port: int,
        path: str,
        state: str,
        fallback_port: int | None = None,
    ) -> None:
        self._host = host
        self._port = port
        self._fallback_port = fallback_port
        self._path = path
        self._state = state
        self._server: asyncio.Server | None = None
        self._code: asyncio.Future[str] = asyncio.get_event_loop().create_future()

    async def start(self) -> None:
        try:
            self._server = await asyncio.start_server(self._handle, self._host, self._port)
        except OSError as exc:
            if self._fallback_port is not None and self._fallback_port != self._port:
                try:
                    self._server = await asyncio.start_server(
                        self._handle, self._host, self._fallback_port
                    )
                    self._port = self._fallback_port
                    logger.info("oauth_callback_using_fallback_port", port=self._port)
                    return
                except OSError:
                    pass
            raise AuthenticationError(
                f"Cannot listen on {self._host}:{self._port} for the sign-in redirect: {exc}. "
                "Close whatever is using it (another sign-in in progress?) and try again."
            ) from exc

    @property
    def port(self) -> int:
        """The bound port, including a registered fallback when used."""
        return self._port

    async def aclose(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        if not self._code.done():
            self._code.cancel()

    async def wait_for_code(self, timeout: float) -> str:  # noqa: ASYNC109 — public contract
        """The authorization code, or raise if none arrives in time."""
        try:
            return await asyncio.wait_for(asyncio.shield(self._code), timeout=timeout)
        except TimeoutError:
            raise AuthenticationError(
                f"No sign-in callback arrived within {timeout:.0f}s. "
                f"Nothing was changed; run the login again."
            ) from None

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            ok, message = await self._process(reader)
            body = _SUCCESS_HTML if ok else _FAILURE_HTML
            status = "200 OK" if ok else "400 Bad Request"
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Type: text/html; charset=utf-8\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body
            )
            await writer.drain()
            if not ok:
                logger.warning("oauth_callback_rejected", reason=message)
        except Exception:  # noqa: BLE001 — a bad client must not kill the listener
            logger.warning("oauth_callback_handler_error", exc_info=True)
        finally:
            writer.close()

    async def _process(self, reader: asyncio.StreamReader) -> tuple[bool, str]:
        request_line = (await reader.readline()).decode("latin-1").strip()
        parts = request_line.split(" ")
        if len(parts) != 3 or parts[0] != "GET":
            return False, "not a GET request"
        parsed = urlparse(parts[1])
        if parsed.path != self._path:
            return False, f"unexpected path {parsed.path!r}"
        query = parse_qs(parsed.query)
        error = query.get("error", [None])[0]
        if error:
            description = query.get("error_description", [""])[0]
            self._fail(f"the provider returned {error}: {description}".strip())
            return False, error
        state = query.get("state", [None])[0]
        if state != self._state:
            # Never resolve on a state mismatch: a mismatched callback is not
            # ours, and answering it would let a third party inject a code.
            return False, "state mismatch"
        code = query.get("code", [None])[0]
        if not code:
            self._fail("the callback contained no authorization code")
            return False, "missing code"
        if not self._code.done():
            self._code.set_result(code)
        return True, "ok"

    def _fail(self, reason: str) -> None:
        if not self._code.done():
            self._code.set_exception(AuthenticationError(f"Sign-in failed: {reason}"))


async def exchange_token(
    client: httpx.AsyncClient, *, url: str, data: dict[str, str], json_body: bool = False
) -> TokenSet:
    """POST an OAuth token request and parse the response into a TokenSet."""
    try:
        if json_body:
            response = await client.post(url, json=data)
        else:
            response = await client.post(
                url, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"}
            )
    except httpx.HTTPError as exc:
        raise AuthenticationError(f"Could not reach the token endpoint at {url}: {exc}") from exc
    if response.status_code >= 400:
        raise AuthenticationError(
            f"The token endpoint rejected the request with HTTP "
            f"{response.status_code}: {_safe_error(response)}"
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise AuthenticationError("The token endpoint returned a non-JSON response") from exc
    access_token = payload.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise AuthenticationError("The token response contained no access_token")
    expires_in = payload.get("expires_in")
    expires_at = (
        datetime.now(UTC) + timedelta(seconds=int(expires_in))
        if isinstance(expires_in, (int, float, str)) and str(expires_in).isdigit()
        else jwt_expiry(access_token)
    )
    return TokenSet(
        access_token=access_token,
        refresh_token=payload.get("refresh_token"),
        id_token=payload.get("id_token"),
        expires_at=expires_at,
        raw={k: v for k, v in payload.items() if k not in {"access_token", "refresh_token"}},
    )


def _safe_error(response: httpx.Response) -> str:
    """An error message from a token response, without echoing any secrets."""
    try:
        payload = response.json()
    except ValueError:
        return response.text[:200]
    if not isinstance(payload, dict):
        return str(payload)[:200]
    fields = {k: payload[k] for k in ("error", "error_description") if k in payload}
    return json.dumps(fields)[:300] if fields else "no error detail"
