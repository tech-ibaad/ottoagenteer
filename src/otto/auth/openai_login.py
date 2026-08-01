"""Method selection across OpenAI's two sign-in paths.

Otto supports an API key (officially documented, works against
``api.openai.com``) and a ChatGPT/Codex OAuth session (see
:mod:`otto.auth.codex_auth` for what that does and does not cover). This
module is the one object the runtime, CLI, and TUI talk to: it decides which
credentials to use, activates whichever it returns, and exposes both login
paths.

Resolution under ``method="auto"`` (the default):

1. an API key from the environment, settings, or the credential store;
2. otherwise a stored ChatGPT session (Otto's own, or an adopted
   ``codex login`` one);
3. otherwise an error naming both ways to fix it.

An API key wins when both exist: it is the supported path, it is not tied to
a consumer plan's limits, and it keeps tracing available.
"""

from __future__ import annotations

import structlog

from otto.auth.base import AuthMethod, AuthProvider, Credentials
from otto.auth.codex_auth import CodexDeviceCodeFlow, CodexLoginFlow, CodexOAuthProvider
from otto.auth.openai_auth import OpenAIAuthProvider
from otto.auth.store import CredentialStore
from otto.config.settings import Settings
from otto.core.errors import AuthenticationError

logger = structlog.get_logger("otto.auth.login")

_NO_CREDENTIALS = (
    "Otto has no OpenAI credentials. Either:\n"
    "  • set an API key — OPENAI_API_KEY, OTTO_OPENAI__API_KEY in .env, or "
    "'otto auth login'; or\n"
    "  • sign in with ChatGPT — 'otto auth login --codex' (uses your ChatGPT "
    "plan via the Codex backend)."
)


class OpenAIAuth(AuthProvider):
    """Chooses between the API-key and ChatGPT sign-in strategies."""

    provider_name = "openai"

    def __init__(self, settings: Settings, store: CredentialStore) -> None:
        self._settings = settings
        self.api_key_auth = OpenAIAuthProvider(settings, store)
        self.codex_auth = CodexOAuthProvider(settings, store)

    # -- resolution ---------------------------------------------------------

    @property
    def method(self) -> str:
        return self._settings.auth.method

    def supports_interactive_login(self) -> bool:
        return True

    async def get_credentials(self) -> Credentials:
        if self.method == "api_key":
            return await self.api_key_auth.get_credentials()
        if self.method == "codex_oauth":
            return await self.codex_auth.get_credentials()

        key, source = self.api_key_auth._resolve_key()  # noqa: SLF001 - same package
        if key is not None:
            logger.debug("auth_method_selected", method="api_key", source=source)
            return await self.api_key_auth.get_credentials()
        if self.codex_auth.stored_credentials() is not None:
            logger.debug("auth_method_selected", method="codex_oauth")
            return await self.codex_auth.get_credentials()
        raise AuthenticationError(_NO_CREDENTIALS)

    async def validate(self, credentials: Credentials) -> bool:
        return await self._for(credentials).validate(credentials)

    def activate(self, credentials: Credentials) -> None:
        """Install credentials into the Agents SDK for this process."""
        self._for(credentials).activate(credentials)

    def _for(self, credentials: Credentials) -> OpenAIAuthProvider | CodexOAuthProvider:
        return (
            self.codex_auth if credentials.method is AuthMethod.OAUTH else self.api_key_auth
        )

    # -- logging in / out ---------------------------------------------------

    async def login_with_api_key(self, api_key: str) -> Credentials:
        return await self.api_key_auth.login_with_api_key(api_key)

    async def start_codex_login(self) -> CodexLoginFlow:
        return await self.codex_auth.start_login()

    async def start_codex_device_login(self) -> CodexDeviceCodeFlow:
        """Begin headless-friendly ChatGPT/Codex device-code sign-in."""
        return await self.codex_auth.start_device_login()

    async def interactive_login(self) -> Credentials:
        """The browser flow; the API-key path is not interactive here."""
        return await self.codex_auth.interactive_login()

    def logout(self, *, api_key: bool = True, codex: bool = True) -> None:
        if api_key:
            self.api_key_auth.logout()
        if codex:
            self.codex_auth.logout()

    # -- reporting ----------------------------------------------------------

    def describe(self) -> dict[str, str | None]:
        """What is configured, for ``otto auth status`` and the health screen."""
        key, source = self.api_key_auth._resolve_key()  # noqa: SLF001 - same package
        session = self.codex_auth.stored_credentials()
        return {
            "method": self.method,
            "api_key_source": source if key else None,
            "api_key": f"{key[:6]}…" if key else None,
            "codex_session": session.extra.get("source") if session else None,
            "codex_account": session.extra.get("email")
            or session.extra.get("account_id")
            if session
            else None,
            "codex_plan": session.extra.get("plan") if session else None,
        }
