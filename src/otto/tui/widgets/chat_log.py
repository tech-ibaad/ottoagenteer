"""Chat log building blocks: user/agent message bubbles and streaming turns."""

from __future__ import annotations

import time

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import Label, Markdown, Static

_THROTTLE_SECONDS = 0.1  # ~10 refreshes per second while streaming


class UserMessage(Static):
    """A right-aligned bubble holding one user prompt."""

    def __init__(self, text: str) -> None:
        super().__init__(text, classes="user-message")


class AgentMessage(Static):
    """A left-aligned bubble holding one complete agent (or error) message."""

    def __init__(self, text: str, *, error: bool = False) -> None:
        classes = "agent-message error-message" if error else "agent-message"
        super().__init__(text, classes=classes)


class AgentTurn(Vertical):
    """One streaming agent turn: a caption plus a Markdown body.

    Deltas accumulate in a plain-text buffer; the Markdown widget is
    re-rendered from the full buffer at most ~10 times per second, with a
    guaranteed final flush from :meth:`finish`.
    """

    def __init__(self, agent: str) -> None:
        super().__init__(classes="agent-turn")
        self.agent = agent
        self._buffer: list[str] = []
        self._last_render = 0.0
        self._body = Markdown("", classes="agent-turn-body")

    def compose(self) -> ComposeResult:
        yield Label(f"● {self.agent}", classes="agent-turn-caption")
        yield self._body

    @property
    def text(self) -> str:
        return "".join(self._buffer)

    def append_delta(self, text: str) -> None:
        self._buffer.append(text)
        now = time.monotonic()
        if now - self._last_render >= _THROTTLE_SECONDS:
            self._last_render = now
            self._body.update(self.text)

    def finish(self, final_text: str | None = None) -> None:
        if final_text is not None and not self._buffer:
            self._buffer.append(final_text)
        self._body.update(self.text)
