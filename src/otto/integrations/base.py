"""Base contract every integration implements.

An *integration* wraps one external service (Clay, HeyGen, ElevenLabs,
Remotion, a Composio MCP server, ...) behind an async, typed interface.
Integrations are constructed by the plugin registry, live on the runtime,
and are closed on shutdown.
"""

from __future__ import annotations

import abc
from types import TracebackType
from typing import Self


class Integration(abc.ABC):  # noqa: B024 — lifecycle hooks are optional by design
    """Async lifecycle + health for one external service."""

    #: Unique, stable identifier (e.g. "clay", "heygen").
    name: str = "integration"

    async def start(self) -> None:  # noqa: B027
        """Acquire connections/clients. Idempotent."""

    async def aclose(self) -> None:  # noqa: B027
        """Release resources. Idempotent; must never raise."""

    async def health_check(self) -> bool:
        """Cheap liveness/credential check. Default: assume healthy."""
        return True

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()
