"""Codex "Sign in with ChatGPT" authentication.

What this is, precisely, so nobody is surprised in production:

* It runs the same OAuth 2.0 + PKCE loopback flow the Codex CLI uses — a
  **public client**, no secret, redirect back to ``http://localhost:1455``.
* The resulting token authenticates against the **ChatGPT/Codex backend**
  (``settings.auth.codex_base_url``), *not* ``api.openai.com``. Otto points
  the Agents SDK at that base URL for the process.
* It is billed against the signed-in ChatGPT plan, not an API account, so
  usage limits are the plan's. Whether a given account or plan may drive it
  is enforced server-side; a 401/403 at run time means "not this account",
  and the fix is an API key.
* Agents-SDK **tracing is disabled** while active: the trace exporter posts
  to ``api.openai.com`` with an API key, which an OAuth session does not
  have. Leaving it on would only produce a stream of export failures.
* OpenAI documents this flow for its own Codex clients; using it from a
  third-party app is not something they publish support for, and the client
  id or endpoints can change under you. An API key
  (:class:`~otto.auth.openai_auth.OpenAIAuthProvider`) remains the
  officially supported path, and Otto still prefers it when one is present.

If you already signed in with the Codex CLI, Otto can adopt that session
from ``~/.codex/auth.json`` instead of making you log in twice
(``OTTO_AUTH__REUSE_CODEX_CLI_LOGIN``, on by default). Refreshes are then
written to Otto's own store, never back to Codex's file.
"""

from __future__ import annotations

import asyncio
import json
import webbrowser
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import structlog
from agents import set_default_openai_client, set_tracing_disabled
from openai import AsyncOpenAI

from otto.auth.base import AuthMethod, AuthProvider, Credentials
from otto.auth.oauth import (
    LoopbackCallbackServer,
    PKCEPair,
    TokenSet,
    build_authorize_url,
    decode_jwt_claims,
    exchange_token,
    generate_pkce,
    generate_state,
)
from otto.auth.store import CredentialStore
from otto.config.settings import Settings
from otto.core.errors import AuthenticationError

logger = structlog.get_logger("otto.auth.codex")

#: Where the account id lives inside the id_token.
_AUTH_CLAIM = "https://api.openai.com/auth"
_AUTHORIZE_PATH = "/oauth/authorize"
_TOKEN_PATH = "/oauth/token"  # noqa: S105 - a URL path, not a secret
# Keep this in step with ``codex-rs/login/src/server.rs``.  The connector
# permissions are harmless when unused, but are part of Codex's registered
# public-client authorization request.
_SCOPE = "openid profile email offline_access api.connectors.read api.connectors.invoke"
_FALLBACK_CALLBACK_PORT = 1457

NOT_SIGNED_IN = (
    "Not signed in with ChatGPT. Run 'otto auth login --codex' (or press 'c' on "
    "Otto's auth screen) to sign in, or set an OpenAI API key instead."
)


@dataclass(slots=True)
class CodexLoginFlow:
    """An in-progress browser sign-in.

    Held by the caller so a TUI can show :attr:`authorize_url` while
    :meth:`complete` waits for the redirect.
    """

    authorize_url: str
    _redirect_uri: str
    _provider: CodexOAuthProvider
    _server: LoopbackCallbackServer
    _pkce: PKCEPair

    def open_browser(self) -> bool:
        """Best-effort: launch a browser. False means show the URL instead."""
        try:
            return webbrowser.open(self.authorize_url)
        except Exception:  # noqa: BLE001 — headless boxes have no browser
            logger.info("codex_browser_open_failed")
            return False

    async def complete(self) -> Credentials:
        try:
            code = await self._server.wait_for_code(
                self._provider.settings.auth.callback_timeout_seconds
            )
            return await self._provider.exchange_code(
                code, self._pkce, redirect_uri=self._redirect_uri
            )
        finally:
            await self._server.aclose()

    async def cancel(self) -> None:
        await self._server.aclose()


@dataclass(slots=True)
class CodexDeviceCodeFlow:
    """An OAuth device-code sign-in for remote or headless environments."""

    verification_url: str
    user_code: str
    _provider: CodexOAuthProvider
    _device_auth_id: str
    _interval_seconds: float

    async def complete(self) -> Credentials:
        """Wait for the user to approve the code, then exchange it with PKCE."""
        code, pkce = await self._provider._poll_device_code(  # noqa: SLF001
            self._device_auth_id, self.user_code, self._interval_seconds
        )
        return await self._provider.exchange_code(
            code,
            pkce,
            redirect_uri=f"{self._provider.settings.auth.codex_issuer.rstrip('/')}/deviceauth/callback",
        )


class CodexOAuthProvider(AuthProvider):
    """OAuth against OpenAI's Codex sign-in, storing tokens locally."""

    #: Separate slot from the API-key provider so both can coexist.
    provider_name = "openai_codex"

    def __init__(self, settings: Settings, store: CredentialStore) -> None:
        self.settings = settings
        self._store = store

    def supports_interactive_login(self) -> bool:
        return True

    # -- reading and refreshing -------------------------------------------------

    def stored_credentials(self) -> Credentials | None:
        """Otto's own saved session, or an adopted Codex CLI one."""
        stored = self._store.load(self.provider_name)
        if stored is not None and stored.access_token:
            return stored
        return self._import_codex_cli_session()

    async def get_credentials(self) -> Credentials:
        credentials = self.stored_credentials()
        if credentials is None:
            raise AuthenticationError(NOT_SIGNED_IN)
        if not _needs_refresh(credentials):
            return credentials
        if not credentials.refresh_token:
            raise AuthenticationError(
                "The ChatGPT sign-in has expired and no refresh token was stored. "
                "Run 'otto auth login --codex' again."
            )
        logger.info("codex_token_refreshing")
        return await self.refresh(credentials)

    async def refresh(self, credentials: Credentials) -> Credentials:
        """Exchange the refresh token for a new access token and persist it."""
        if not credentials.refresh_token:
            raise AuthenticationError("Cannot refresh a ChatGPT session without a refresh token")
        async with httpx.AsyncClient(timeout=30.0) as client:
            tokens = await exchange_token(
                client,
                url=self._token_url,
                data={
                    "grant_type": "refresh_token",
                    "client_id": self.settings.auth.codex_client_id,
                    "refresh_token": credentials.refresh_token,
                },
                # Codex uses JSON for its refresh request; authorization-code
                # exchange remains standard form encoding.
                json_body=True,
            )
        # A refresh response may omit the refresh token; keep the old one.
        if not tokens.refresh_token:
            tokens.refresh_token = credentials.refresh_token
        refreshed = self._to_credentials(tokens, source=credentials.extra.get("source", "oauth"))
        self._store.save(refreshed)
        logger.info("codex_token_refreshed", **refreshed.redacted())
        return refreshed

    async def validate(self, credentials: Credentials) -> bool:
        """Structural check only.

        There is no documented, stable "whoami" endpoint on the Codex backend
        to probe cheaply, so Otto does not pretend to have verified the token
        with the server — the first real request is the test.
        """
        return bool(credentials.access_token) and not _needs_refresh(credentials)

    # -- logging in -------------------------------------------------------------

    async def start_login(self) -> CodexLoginFlow:
        """Begin the browser flow: bind the loopback listener, build the URL."""
        auth = self.settings.auth
        pkce = generate_pkce()
        state = generate_state()
        server = LoopbackCallbackServer(
            # Always bind the IPv4 loopback interface.  The registered URI is
            # ``localhost``; binding the hostname can resolve to IPv6 only on
            # some systems and make the browser redirect miss the listener.
            host="127.0.0.1",
            port=auth.callback_port,
            path=auth.callback_path,
            state=state,
            fallback_port=(
                _FALLBACK_CALLBACK_PORT if auth.callback_port == 1455 else None
            ),
        )
        await server.start()
        redirect_uri = self._redirect_uri_for_port(server.port)
        url = build_authorize_url(
            issuer=auth.codex_issuer,
            path=_AUTHORIZE_PATH,
            params={
                "response_type": "code",
                "client_id": auth.codex_client_id,
                "redirect_uri": redirect_uri,
                "scope": _SCOPE,
                "code_challenge": pkce.challenge,
                "code_challenge_method": pkce.method,
                "state": state,
                "id_token_add_organizations": "true",
                "codex_cli_simplified_flow": "true",
                # Must match the current Codex CLI authorization request. The
                # issuer rejects this public client when paired with another
                # originator value (``invalid_client``).
                "originator": "codex_cli_rs",
            },
        )
        logger.info("codex_login_started", redirect_uri=redirect_uri)
        return CodexLoginFlow(
            authorize_url=url,
            _redirect_uri=redirect_uri,
            _provider=self,
            _server=server,
            _pkce=pkce,
        )

    async def interactive_login(self) -> Credentials:
        flow = await self.start_login()
        flow.open_browser()
        return await flow.complete()

    async def start_device_login(self) -> CodexDeviceCodeFlow:
        """Request a device code compatible with ``codex login --device-auth``."""
        auth = self.settings.auth
        url = f"{auth.codex_issuer.rstrip('/')}/api/accounts/deviceauth/usercode"
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(url, json={"client_id": auth.codex_client_id})
        except httpx.HTTPError as exc:
            raise AuthenticationError(f"Could not start device-code sign-in: {exc}") from exc
        if response.status_code == 404:
            raise AuthenticationError(
                "Device-code sign-in is not enabled for this Codex server. Use browser sign-in."
            )
        if response.status_code >= 400:
            raise AuthenticationError(
                f"The device-code endpoint rejected the request with HTTP {response.status_code}: "
                f"{_response_error(response)}"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise AuthenticationError(
                "The device-code endpoint returned a non-JSON response"
            ) from exc
        if not isinstance(payload, dict):
            raise AuthenticationError("The device-code endpoint returned an invalid response")
        device_auth_id = payload.get("device_auth_id")
        user_code = payload.get("user_code", payload.get("usercode"))
        if (
            not isinstance(device_auth_id, str)
            or not device_auth_id
            or not isinstance(user_code, str)
            or not user_code
        ):
            raise AuthenticationError(
                "The device-code endpoint omitted the device authorization code"
            )
        try:
            interval = max(1.0, float(payload.get("interval", 5)))
        except (TypeError, ValueError):
            interval = 5.0
        return CodexDeviceCodeFlow(
            verification_url=f"{auth.codex_issuer.rstrip('/')}/codex/device",
            user_code=user_code,
            _provider=self,
            _device_auth_id=device_auth_id,
            _interval_seconds=interval,
        )

    async def exchange_code(
        self, code: str, pkce: PKCEPair, *, redirect_uri: str | None = None
    ) -> Credentials:
        """Swap an authorization code for tokens and persist them."""
        async with httpx.AsyncClient(timeout=30.0) as client:
            tokens = await exchange_token(
                client,
                url=self._token_url,
                data={
                    "grant_type": "authorization_code",
                    "client_id": self.settings.auth.codex_client_id,
                    "code": code,
                    "redirect_uri": redirect_uri or self.redirect_uri,
                    "code_verifier": pkce.verifier,
                },
            )
        credentials = self._to_credentials(tokens, source="oauth")
        self._store.save(credentials)
        logger.info("codex_login_complete", **credentials.redacted())
        return credentials

    def logout(self) -> None:
        self._store.delete(self.provider_name)

    # -- activation -------------------------------------------------------------

    def activate(self, credentials: Credentials) -> None:
        """Point the Agents SDK at the Codex backend with this token."""
        if not credentials.access_token:
            raise AuthenticationError("Cannot activate a ChatGPT session without an access token")
        headers = {"originator": "otto"}
        account_id = credentials.extra.get("account_id")
        if isinstance(account_id, str) and account_id:
            headers["chatgpt-account-id"] = account_id
        client = AsyncOpenAI(
            api_key=credentials.access_token,
            base_url=self.settings.auth.codex_base_url,
            default_headers=headers,
        )
        # use_for_tracing=False and tracing off: the exporter needs an
        # api.openai.com API key, which an OAuth session has no equivalent of.
        set_default_openai_client(client, use_for_tracing=False)
        set_tracing_disabled(True)
        logger.info(
            "codex_session_activated",
            base_url=self.settings.auth.codex_base_url,
            account_id=account_id,
            tracing="disabled",
        )

    # -- internals --------------------------------------------------------------

    @property
    def redirect_uri(self) -> str:
        return self._redirect_uri_for_port(self.settings.auth.callback_port)

    def _redirect_uri_for_port(self, port: int) -> str:
        auth = self.settings.auth
        return f"http://{auth.callback_host}:{port}{auth.callback_path}"

    @property
    def _token_url(self) -> str:
        return f"{self.settings.auth.codex_issuer.rstrip('/')}{_TOKEN_PATH}"

    def _to_credentials(self, tokens: TokenSet, *, source: str) -> Credentials:
        claims = decode_jwt_claims(tokens.id_token) if tokens.id_token else {}
        auth_claims = claims.get(_AUTH_CLAIM) if isinstance(claims, dict) else None
        auth_claims = auth_claims if isinstance(auth_claims, dict) else {}
        extra: dict[str, Any] = {
            "source": source,
            "account_id": auth_claims.get("chatgpt_account_id"),
            "plan": auth_claims.get("chatgpt_plan_type"),
            "email": claims.get("email"),
        }
        # The id_token itself is deliberately NOT stored: Otto only needs the
        # claims above, and an extra long-lived credential on disk is an extra
        # thing to leak.
        return Credentials(
            provider=self.provider_name,
            method=AuthMethod.OAUTH,
            access_token=tokens.access_token,
            refresh_token=tokens.refresh_token,
            expires_at=tokens.expires_at,
            extra={k: v for k, v in extra.items() if v is not None},
        )

    def _import_codex_cli_session(self) -> Credentials | None:
        """Adopt an existing ``~/.codex/auth.json`` session, if allowed."""
        auth = self.settings.auth
        if not auth.reuse_codex_cli_login:
            return None
        path = Path(auth.codex_cli_auth_path).expanduser()
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("codex_cli_auth_unreadable", path=str(path), error=str(exc))
            return None
        tokens = payload.get("tokens") if isinstance(payload, dict) else None
        if not isinstance(tokens, dict) or not tokens.get("access_token"):
            return None
        credentials = self._to_credentials(
            TokenSet(
                access_token=str(tokens["access_token"]),
                refresh_token=tokens.get("refresh_token"),
                id_token=tokens.get("id_token"),
                # Codex's file records when it last refreshed, not an expiry;
                # treat the session as needing a refresh on first use so we
                # learn the real lifetime from the token endpoint.
                expires_at=None,
            ),
            source="codex_cli",
        )
        if not credentials.extra.get("account_id") and tokens.get("account_id"):
            credentials.extra["account_id"] = str(tokens["account_id"])
        logger.info("codex_cli_session_adopted", path=str(path))
        return credentials

    async def _poll_device_code(
        self, device_auth_id: str, user_code: str, interval_seconds: float
    ) -> tuple[str, PKCEPair]:
        """Poll Codex's device endpoint, respecting its 15-minute lifetime."""
        url = f"{self.settings.auth.codex_issuer.rstrip('/')}/api/accounts/deviceauth/token"
        deadline = asyncio.get_running_loop().time() + 15 * 60
        async with httpx.AsyncClient(timeout=30.0) as client:
            while True:
                try:
                    response = await client.post(
                        url, json={"device_auth_id": device_auth_id, "user_code": user_code}
                    )
                except httpx.HTTPError as exc:
                    raise AuthenticationError(f"Could not poll device-code sign-in: {exc}") from exc
                if response.is_success:
                    try:
                        payload = response.json()
                    except ValueError as exc:
                        raise AuthenticationError(
                            "The device-code endpoint returned a non-JSON response"
                        ) from exc
                    if not isinstance(payload, dict):
                        raise AuthenticationError(
                            "The device-code endpoint returned an invalid response"
                        )
                    code = payload.get("authorization_code")
                    verifier = payload.get("code_verifier")
                    challenge = payload.get("code_challenge")
                    if not all(
                        isinstance(value, str) and value
                        for value in (code, verifier, challenge)
                    ):
                        raise AuthenticationError(
                            "The device-code endpoint omitted authorization data"
                        )
                    # The all() predicate above validates the provider's JSON
                    # values; explicit assertions also narrow them for mypy.
                    assert isinstance(code, str)
                    assert isinstance(verifier, str)
                    assert isinstance(challenge, str)
                    return code, PKCEPair(verifier=verifier, challenge=challenge)
                if response.status_code not in {403, 404}:
                    raise AuthenticationError(
                        f"Device-code sign-in failed with HTTP {response.status_code}: "
                        f"{_response_error(response)}"
                    )
                if asyncio.get_running_loop().time() >= deadline:
                    raise AuthenticationError("Device-code sign-in timed out after 15 minutes")
                remaining = max(0.0, deadline - asyncio.get_running_loop().time())
                await asyncio.sleep(min(interval_seconds, remaining))


def _response_error(response: httpx.Response) -> str:
    """Render non-sensitive OAuth errors for a user-facing message."""
    try:
        payload = response.json()
    except ValueError:
        return response.text[:200]
    if not isinstance(payload, dict):
        return str(payload)[:200]
    error = payload.get("error")
    if isinstance(error, dict):
        error = error.get("message") or error.get("code")
    return str(error or payload.get("error_description") or "no error detail")[:300]


def _needs_refresh(credentials: Credentials) -> bool:
    tokens = TokenSet(
        access_token=credentials.access_token or "", expires_at=credentials.expires_at
    )
    if credentials.expires_at is None:
        # An adopted CLI session carries no expiry: refresh once so we know.
        return credentials.extra.get("source") == "codex_cli"
    return tokens.needs_refresh or datetime.now(UTC) >= credentials.expires_at
