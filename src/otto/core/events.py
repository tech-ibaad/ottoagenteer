"""Async event bus connecting the agent runtime to the TUI (and logs).

Agents and integrations publish :class:`OttoEvent` objects; subscribers
(the TUI, the structured logger, tests) consume them from independent
queues so a slow subscriber never blocks the runtime.
"""

from __future__ import annotations

import asyncio
import enum
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class EventKind(enum.StrEnum):
    # Agent lifecycle
    AGENT_STARTED = "agent_started"
    AGENT_FINISHED = "agent_finished"
    AGENT_FAILED = "agent_failed"
    AGENT_DELTA = "agent_delta"  # streaming token/text delta
    AGENT_HANDOFF = "agent_handoff"
    TOOL_CALLED = "tool_called"
    TOOL_RESULT = "tool_result"
    # Human-in-the-loop
    APPROVAL_REQUESTED = "approval_requested"
    APPROVAL_RESOLVED = "approval_resolved"
    # Workflow progress
    PLAN_CREATED = "plan_created"
    TASK_UPDATED = "task_updated"
    # Generic
    STATUS = "status"
    ERROR = "error"


class OttoEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: EventKind
    source: str = Field(description="Agent or component that emitted the event")
    payload: dict[str, Any] = Field(default_factory=dict)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))


class EventBus:
    """Fan-out pub/sub. Each subscriber gets its own bounded queue.

    Queues are bounded so a wedged subscriber degrades gracefully: once its
    queue is full, new events for that subscriber are dropped (counted in
    :attr:`dropped`) instead of stalling publishers.
    """

    def __init__(self, *, max_queue_size: int = 2048) -> None:
        self._max_queue_size = max_queue_size
        self._queues: set[asyncio.Queue[OttoEvent]] = set()
        self.dropped: int = 0

    def publish(self, event: OttoEvent) -> None:
        for queue in self._queues:
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                self.dropped += 1

    def emit(
        self, kind: EventKind, source: str, /, **payload: Any
    ) -> None:  # convenience wrapper
        self.publish(OttoEvent(kind=kind, source=source, payload=payload))

    async def subscribe(self) -> AsyncIterator[OttoEvent]:
        """Async-iterate events published after subscription.

        Usage::

            async for event in bus.subscribe():
                ...
        """
        queue: asyncio.Queue[OttoEvent] = asyncio.Queue(maxsize=self._max_queue_size)
        self._queues.add(queue)
        try:
            while True:
                yield await queue.get()
        finally:
            self._queues.discard(queue)
