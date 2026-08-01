"""OpenAI authentication.

Status of user-account OAuth (checked against official docs, July 2026):
OpenAI's "Sign in with ChatGPT" flow is only available for OpenAI's own
Codex products — there is no public client registration or published
device-authorization spec for third-party apps, and tokens minted through
Codex's client are scoped to Codex, not the general API. Otto therefore
implements the officially supported path — project-scoped API keys — while
keeping the flow behind :class:`~otto.auth.base.AuthProvider` so a real
OAuth login can slot in the moment OpenAI ships one for third parties.

Key resolution order:

1. ``OPENAI_API_KEY`` environment variable (official SDK convention),
2. ``OTTO_OPENAI__API_KEY`` from settings / ``.env``,
3. the local credential store (``<data_dir>/credentials.json``, 0600),
4. interactive entry in the TUI (which validates then persists to 3).
"""

from __future__ import annotations

import os

import openai
from agents import set_default_openai_key, set_tracing_disabled

from otto.auth.base import AuthMethod, AuthProvider, Credentials
from otto.auth.store import CredentialStore
from otto.config.settings import Settings
from otto.core.errors import AuthenticationError

_MIN_PLAUSIBLE_KEY_LENGTH = 20


class OpenAIAuthProvider(AuthProvider):
    provider_name = "openai"

    def __init__(self, settings: Settings, store: CredentialStore) -> None:
        self._settings = settings
        self._store = store

    async def get_credentials(self) -> Credentials:
        key, source = self._resolve_key()
        if key is None:
            raise AuthenticationError(
                "No OpenAI API key found. Set OPENAI_API_KEY, add "
                "OTTO_OPENAI__API_KEY to .env, or enter a key in Otto's "
                "settings screen. Keys are created at "
                "https://platform.openai.com/api-keys (use a project-scoped "
                "'sk-proj-' key)."
            )
        return Credentials(
            provider=self.provider_name,
            method=AuthMethod.API_KEY,
            api_key=key,
            extra={"source": source},
        )

    async def validate(self, credentials: Credentials) -> bool:
        if not credentials.api_key or len(credentials.api_key) < _MIN_PLAUSIBLE_KEY_LENGTH:
            return False
        client = openai.AsyncOpenAI(
            api_key=credentials.api_key,
            organization=self._settings.openai.organization,
            project=self._settings.openai.project,
        )
        try:
            await client.models.list()
        except openai.AuthenticationError:
            return False
        except openai.OpenAIError as exc:
            # Reachability problems are not credential problems.
            raise AuthenticationError(
                f"Could not reach OpenAI to validate the API key: {exc}"
            ) from exc
        finally:
            await client.close()
        return True

    async def login_with_api_key(self, api_key: str) -> Credentials:
        """Validate and persist a key entered interactively (TUI onboarding)."""
        credentials = Credentials(
            provider=self.provider_name,
            method=AuthMethod.API_KEY,
            api_key=api_key.strip(),
            extra={"source": "interactive"},
        )
        if not await self.validate(credentials):
            raise AuthenticationError(
                "OpenAI rejected that API key. Double-check it at "
                "https://platform.openai.com/api-keys."
            )
        self._store.save(credentials)
        return credentials

    def activate(self, credentials: Credentials) -> None:
        """Install the credentials into the Agents SDK for this process."""
        if credentials.api_key is None:
            raise AuthenticationError("Cannot activate OpenAI credentials without an API key")
        set_default_openai_key(credentials.api_key)
        if not self._settings.openai.tracing_enabled:
            set_tracing_disabled(True)

    def logout(self) -> None:
        self._store.delete(self.provider_name)

    def _resolve_key(self) -> tuple[str | None, str]:
        env_key = os.environ.get("OPENAI_API_KEY")
        if env_key:
            return env_key, "environment"
        settings_key = self._settings.openai.api_key
        if settings_key is not None:
            return settings_key.get_secret_value(), "settings"
        stored = self._store.load(self.provider_name)
        if stored is not None and stored.api_key:
            return stored.api_key, "credential_store"
        return None, "none"
