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
_SCOPE = "openid profile email offline_access"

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
            return await self._provider.exchange_code(code, self._pkce)
        finally:
            await self._server.aclose()

    async def cancel(self) -> None:
        await self._server.aclose()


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
                    "scope": "openid profile email",
                },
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
            host=auth.callback_host,
            port=auth.callback_port,
            path=auth.callback_path,
            state=state,
        )
        await server.start()
        url = build_authorize_url(
            issuer=auth.codex_issuer,
            path=_AUTHORIZE_PATH,
            params={
                "response_type": "code",
                "client_id": auth.codex_client_id,
                "redirect_uri": self.redirect_uri,
                "scope": _SCOPE,
                "code_challenge": pkce.challenge,
                "code_challenge_method": pkce.method,
                "state": state,
                "id_token_add_organizations": "true",
            },
        )
        logger.info("codex_login_started", redirect_uri=self.redirect_uri)
        return CodexLoginFlow(
            authorize_url=url, _provider=self, _server=server, _pkce=pkce
        )

    async def interactive_login(self) -> Credentials:
        flow = await self.start_login()
        flow.open_browser()
        return await flow.complete()

    async def exchange_code(self, code: str, pkce: PKCEPair) -> Credentials:
        """Swap an authorization code for tokens and persist them."""
        async with httpx.AsyncClient(timeout=30.0) as client:
            tokens = await exchange_token(
                client,
                url=self._token_url,
                data={
                    "grant_type": "authorization_code",
                    "client_id": self.settings.auth.codex_client_id,
                    "code": code,
                    "redirect_uri": self.redirect_uri,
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
        auth = self.settings.auth
        return f"http://{auth.callback_host}:{auth.callback_port}{auth.callback_path}"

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


def _needs_refresh(credentials: Credentials) -> bool:
    tokens = TokenSet(
        access_token=credentials.access_token or "", expires_at=credentials.expires_at
    )
    if credentials.expires_at is None:
        # An adopted CLI session carries no expiry: refresh once so we know.
        return credentials.extra.get("source") == "codex_cli"
    return tokens.needs_refresh or datetime.now(UTC) >= credentials.expires_at
