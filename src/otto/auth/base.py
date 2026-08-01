"""Provider-agnostic authentication contracts.

Otto talks to model providers through :class:`AuthProvider`. The OpenAI
implementation lives in :mod:`otto.auth.openai_auth`; adding Anthropic,
Azure OpenAI, or a local gateway later means implementing this interface
and registering it — nothing else changes.
"""

from __future__ import annotations

import abc
import enum
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any


class AuthMethod(enum.StrEnum):
    API_KEY = "api_key"
    OAUTH = "oauth"
    NONE = "none"


@dataclass(slots=True)
class Credentials:
    """Materialised credentials for one provider."""

    provider: str
    method: AuthMethod
    api_key: str | None = None
    access_token: str | None = None
    refresh_token: str | None = None
    expires_at: datetime | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def is_expired(self) -> bool:
        return self.expires_at is not None and datetime.now(UTC) >= self.expires_at

    def redacted(self) -> dict[str, Any]:
        """Log-safe view."""

        def mask(value: str | None) -> str | None:
            if value is None:
                return None
            return f"{value[:6]}…" if len(value) > 6 else "…"

        return {
            "provider": self.provider,
            "method": self.method.value,
            "api_key": mask(self.api_key),
            "access_token": mask(self.access_token),
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
        }


class AuthProvider(abc.ABC):
    """One model-provider's authentication strategy."""

    #: Stable identifier, e.g. "openai".
    provider_name: str = "provider"

    @abc.abstractmethod
    async def get_credentials(self) -> Credentials:
        """Return valid credentials, refreshing/acquiring as needed.

        Raises:
            AuthenticationError: no valid credentials could be obtained.
        """

    @abc.abstractmethod
    async def validate(self, credentials: Credentials) -> bool:
        """Cheaply verify the credentials actually work."""

    def supports_interactive_login(self) -> bool:
        """Whether :meth:`interactive_login` is implemented."""
        return False

    async def interactive_login(self) -> Credentials:
        """Run an interactive (browser/device-code) login, if supported."""
        raise NotImplementedError(f"{self.provider_name} does not support interactive login")
