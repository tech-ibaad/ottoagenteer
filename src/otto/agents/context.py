"""The shared run context.

One :class:`OttoContext` instance is passed as ``context=`` to every
``Runner.run`` call. The Agents SDK hands it to tools and hooks as
``RunContextWrapper[OttoContext]`` — it is *local* wiring and is never sent
to the model.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from otto.config.settings import Settings
from otto.core.approval import ApprovalGate
from otto.core.errors import IntegrationError
from otto.core.events import EventBus
from otto.core.sending import SendGate
from otto.memory.store import MemoryStores

if TYPE_CHECKING:
    from otto.integrations.base import Integration


@dataclass(slots=True)
class OttoContext:
    """Everything a tool needs to act: config, memory, events, approvals."""

    settings: Settings
    bus: EventBus
    approval: ApprovalGate
    stores: MemoryStores
    integrations: dict[str, Integration] = field(default_factory=dict)
    #: Rate limits and compliance for outbound messages. Built lazily so
    #: existing call sites that construct a context by hand keep working.
    _sending: SendGate | None = None

    @property
    def sending(self) -> SendGate:
        if self._sending is None:
            self._sending = SendGate(self.stores, self.settings.sending)
        return self._sending

    def integration(self, name: str) -> Integration:
        """Fetch a started integration or fail with a clear message."""
        try:
            return self.integrations[name]
        except KeyError:
            raise IntegrationError(
                f"Integration {name!r} is not configured. Check your .env "
                f"(see .env.example) and restart Otto.",
                service=name,
            ) from None

    @property
    def assets_dir(self) -> Path:
        path = self.settings.data_dir / "assets"
        path.mkdir(parents=True, exist_ok=True)
        return path
