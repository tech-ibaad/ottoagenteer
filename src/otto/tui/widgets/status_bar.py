"""One-line status bar: what Otto is doing, and what it is spending.

Fed by the same event stream as everything else, so it never queries the
runtime on the UI thread.
"""

from __future__ import annotations

from textual.reactive import reactive
from textual.widgets import Static


class StatusBar(Static):
    """Compact runtime state: agent, approvals, tokens, policy."""

    agent: reactive[str] = reactive("idle")
    tool: reactive[str] = reactive("")
    pending_approvals: reactive[int] = reactive(0)
    tasks_done: reactive[int] = reactive(0)
    tasks_total: reactive[int] = reactive(0)
    dropped: reactive[int] = reactive(0)
    policy: reactive[str] = reactive("")
    session: reactive[str] = reactive("default")

    def __init__(self, *, policy: str = "", session: str = "default", **kwargs: object) -> None:
        super().__init__("", **kwargs)  # type: ignore[arg-type]
        self.set_reactive(StatusBar.policy, policy)
        self.set_reactive(StatusBar.session, session)

    def on_mount(self) -> None:
        self._render_line()

    def watch_agent(self) -> None:
        self._render_line()

    def watch_tool(self) -> None:
        self._render_line()

    def watch_pending_approvals(self) -> None:
        self._render_line()

    def watch_tasks_done(self) -> None:
        self._render_line()

    def watch_tasks_total(self) -> None:
        self._render_line()

    def watch_dropped(self) -> None:
        self._render_line()

    def line(self) -> str:
        """The rendered status text (also used by tests)."""
        parts = [f"[b]{self.agent}[/b]"]
        if self.tool:
            parts.append(f"→ {self.tool}")
        if self.tasks_total:
            parts.append(f"plan {self.tasks_done}/{self.tasks_total}")
        if self.pending_approvals:
            parts.append(f"[yellow]⚑ {self.pending_approvals} awaiting approval[/]")
        if self.dropped:
            parts.append(f"[red]{self.dropped} events dropped[/]")
        parts.append(f"[dim]session {self.session}[/]")
        if self.policy:
            parts.append(f"[dim]approvals: {self.policy}[/]")
        return "  ".join(parts)

    def _render_line(self) -> None:
        self.update(self.line())
