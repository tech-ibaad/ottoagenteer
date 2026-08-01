"""Live activity side panel: agent lifecycle feed plus plan/task status line."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import RichLog, Static

from otto.core.events import EventKind, OttoEvent

_TRUNCATE = 120


def _truncate(value: object, limit: int = _TRUNCATE) -> str:
    text = str(value).replace("\n", " ")
    return text if len(text) <= limit else text[: limit - 1] + "…"


class ActivityPanel(Vertical):
    """Renders a compact feed of runtime events and a status line."""

    BORDER_TITLE = "Activity"

    def compose(self) -> ComposeResult:
        yield RichLog(id="activity-log", wrap=True, markup=True, highlight=False)
        yield Static("idle", id="activity-status")

    def record(self, event: OttoEvent) -> None:
        line = self._format(event)
        if line is not None:
            self.query_one("#activity-log", RichLog).write(line)
        status = self._status(event)
        if status is not None:
            self.query_one("#activity-status", Static).update(status)

    def _format(self, event: OttoEvent) -> str | None:  # noqa: PLR0911
        payload = event.payload
        source = event.source
        match event.kind:
            case EventKind.AGENT_STARTED:
                return f"[bold cyan]▶[/] {source} started"
            case EventKind.AGENT_FINISHED:
                return f"[bold green]✔[/] {source} finished"
            case EventKind.AGENT_FAILED:
                return f"[bold red]✘[/] {source} failed: {_truncate(payload.get('error', ''))}"
            case EventKind.AGENT_HANDOFF:
                target = payload.get("to") or payload.get("target") or payload.get("agent", "?")
                return f"[yellow]↪[/] handoff → {target}"
            case EventKind.TOOL_CALLED:
                tool = payload.get("tool") or payload.get("name", "?")
                return f"[magenta]🛠[/] tool_called {tool}"
            case EventKind.TOOL_RESULT:
                tool = payload.get("tool") or payload.get("name", "?")
                result = _truncate(payload.get("result") or payload.get("output") or "")
                return f"[dim]⇢ {tool}: {result}[/]"
            case EventKind.APPROVAL_REQUESTED:
                return f"[bold yellow]⚑[/] approval requested: {_truncate(payload.get('summary'))}"
            case EventKind.APPROVAL_RESOLVED:
                return f"[bold yellow]⚑[/] approval {payload.get('decision', '?')}"
            case EventKind.STATUS:
                return f"[dim]{_truncate(payload.get('message') or payload)}[/]"
            case EventKind.ERROR:
                return f"[red]error: {_truncate(payload.get('message') or payload)}[/]"
            case _:
                return None

    def _status(self, event: OttoEvent) -> str | None:
        payload = event.payload
        if event.kind is EventKind.PLAN_CREATED:
            tasks = payload.get("tasks") or payload.get("steps") or []
            return f"plan: {len(tasks)} task(s)" if isinstance(tasks, list) else "plan created"
        if event.kind is EventKind.TASK_UPDATED:
            task = payload.get("task") or payload.get("title") or payload.get("id", "?")
            status = payload.get("status", "")
            return _truncate(f"task: {task} {status}")
        return None
