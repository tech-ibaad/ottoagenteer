"""OttoApp: the Textual application shell.

Owns one main :class:`ChatScreen` plus the auth, dashboard, approvals, plan,
health, and help screens. A single async worker consumes
``runtime.bus.subscribe()`` on the app's event loop and fans events out to
the chat log, the activity panel, and the status bar — updating widgets
directly is safe because the worker shares the UI event loop.

Approval requests are queued and shown one modal at a time, in arrival
order: two agents asking at once must not race for the screen, and every
request must get a decision even if its modal fails to open.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import structlog
from textual.app import App
from textual.binding import Binding
from textual.screen import Screen

from otto.core.approval import ApprovalDecision
from otto.core.events import EventKind, OttoEvent
from otto.tui.screens.approval import ApprovalModal, ApprovalOutcome
from otto.tui.screens.approvals import ApprovalsScreen
from otto.tui.screens.auth import AuthScreen
from otto.tui.screens.chat import ChatScreen
from otto.tui.screens.dashboard import DashboardScreen
from otto.tui.screens.health import HealthScreen
from otto.tui.screens.help import HelpScreen
from otto.tui.screens.plan import PlanScreen

if TYPE_CHECKING:
    from otto.runtime import Runtime

logger = structlog.get_logger("otto.tui.app")

_ACTIVITY_KINDS = frozenset(
    {
        EventKind.AGENT_STARTED,
        EventKind.AGENT_FINISHED,
        EventKind.AGENT_FAILED,
        EventKind.AGENT_HANDOFF,
        EventKind.TOOL_CALLED,
        EventKind.TOOL_RESULT,
        EventKind.APPROVAL_REQUESTED,
        EventKind.APPROVAL_RESOLVED,
        EventKind.PLAN_CREATED,
        EventKind.TASK_UPDATED,
        EventKind.STATUS,
        EventKind.ERROR,
    }
)

_DONE_STATES = frozenset({"done", "skipped"})


def _delta_text(payload: dict[str, Any]) -> str:
    for key in ("delta", "text", "content"):
        value = payload.get(key)
        if isinstance(value, str):
            return value
    return ""


class OttoApp(App[None]):
    TITLE = "Otto"
    SUB_TITLE = "multi-agent AI marketing"
    CSS_PATH = "styles.tcss"
    BINDINGS = [
        Binding("f1", "help", "Help"),
        Binding("question_mark", "help", "Help", show=False),
        Binding("f2", "dashboard", "Dashboard"),
        Binding("f3", "approvals", "Approvals"),
        Binding("f4", "plan", "Plan"),
        Binding("f5", "health", "Health"),
        Binding("ctrl+l", "clear_chat", "Clear chat"),
        Binding("ctrl+q", "quit", "Quit"),
    ]

    def __init__(self, runtime: Runtime) -> None:
        super().__init__()
        self.runtime = runtime
        self.chat_screen = ChatScreen(runtime)
        self._approval_queue: asyncio.Queue[OttoEvent] = asyncio.Queue()
        self._plan_tasks: dict[str, str] = {}

    def on_mount(self) -> None:
        self.theme = "tokyo-night"
        self.push_screen(self.chat_screen)
        if not self.runtime.is_authenticated:
            self.push_screen(AuthScreen(self.runtime))
        self.run_worker(self._consume_events(), name="bus-consumer", exclusive=False)
        self.run_worker(self._consume_approvals(), name="approval-queue", exclusive=False)

    # -- actions -----------------------------------------------------------------

    def _toggle(self, screen_type: type[Screen[None]], screen: Screen[None]) -> None:
        """Open a screen, or close it if it is already the active one."""
        if isinstance(self.screen, screen_type):
            self.pop_screen()
        else:
            self.push_screen(screen)

    def action_help(self) -> None:
        self._toggle(HelpScreen, HelpScreen())

    def action_dashboard(self) -> None:
        self._toggle(DashboardScreen, DashboardScreen(self.runtime))

    def action_approvals(self) -> None:
        self._toggle(ApprovalsScreen, ApprovalsScreen(self.runtime))

    def action_plan(self) -> None:
        self._toggle(PlanScreen, PlanScreen(self.runtime))

    def action_health(self) -> None:
        self._toggle(HealthScreen, HealthScreen(self.runtime))

    def action_clear_chat(self) -> None:
        self.chat_screen.clear_chat()

    # -- event plumbing -------------------------------------------------------------

    async def _consume_events(self) -> None:
        async for event in self.runtime.bus.subscribe():
            try:
                self._dispatch(event)
            except Exception:  # noqa: BLE001 - one bad event must not kill the feed
                logger.exception("event_dispatch_failed", kind=event.kind.value)

    def _dispatch(self, event: OttoEvent) -> None:
        if not self.chat_screen.is_mounted:
            return
        if event.kind in _ACTIVITY_KINDS:
            self.chat_screen.activity.record(event)
        self._update_status(event)
        match event.kind:
            case EventKind.AGENT_STARTED:
                self.chat_screen.begin_agent_block(event.source)
            case EventKind.AGENT_DELTA:
                self.chat_screen.append_delta(event.source, _delta_text(event.payload))
            case EventKind.AGENT_FINISHED | EventKind.AGENT_FAILED:
                self.chat_screen.finish_agent_block(event.source)
            case EventKind.APPROVAL_REQUESTED:
                self._approval_queue.put_nowait(event)
            case _:
                pass

    def _update_status(self, event: OttoEvent) -> None:
        status = self.chat_screen.status
        payload = event.payload
        match event.kind:
            case EventKind.AGENT_STARTED | EventKind.AGENT_DELTA:
                status.agent = event.source
            case EventKind.TOOL_CALLED:
                status.tool = str(payload.get("tool") or "")
            case EventKind.TOOL_RESULT:
                status.tool = ""
            case EventKind.PLAN_CREATED:
                tasks = payload.get("tasks")
                self._plan_tasks = {}
                status.tasks_total = len(tasks) if isinstance(tasks, list) else 0
                status.tasks_done = 0
            case EventKind.TASK_UPDATED:
                task_id, state = payload.get("task_id"), str(payload.get("state", ""))
                if isinstance(task_id, str):
                    self._plan_tasks[task_id] = state
                status.tasks_done = sum(
                    1 for s in self._plan_tasks.values() if s in _DONE_STATES
                )
            case _:
                pass
        status.pending_approvals = len(self.runtime.approval.pending_ids)
        status.dropped = self.runtime.bus.dropped

    # -- approvals ---------------------------------------------------------------

    async def _consume_approvals(self) -> None:
        """Show one approval modal at a time; never leave a request undecided."""
        while True:
            event = await self._approval_queue.get()
            request_id = str(event.payload.get("request_id", ""))
            try:
                await self._ask(event, request_id)
            except Exception:  # noqa: BLE001 - a broken modal must not wedge a tool
                logger.exception("approval_modal_failed", request_id=request_id)
                self.runtime.approval.resolve(
                    request_id,
                    ApprovalDecision.DENIED,
                    "the approval dialog failed to open — denied to fail closed",
                )
            finally:
                self._approval_queue.task_done()

    async def _ask(self, event: OttoEvent, request_id: str) -> None:
        # A modal that raises is handled by the caller, which denies the
        # request — a request must never be left without a decision.
        outcome: ApprovalOutcome = await self.push_screen_wait(
            ApprovalModal(event.payload, requested_by=event.source)
        )
        action = str(event.payload.get("action", ""))
        if outcome.trust and action:
            self.runtime.approval.trust_action(action)
        decision = (
            ApprovalDecision.APPROVED if outcome.approved else ApprovalDecision.DENIED
        )
        resolved = self.runtime.approval.resolve(
            request_id, decision, outcome.reason, outcome.edits
        )
        if not resolved:
            self.chat_screen.notify_system(
                f"That approval ({action}) was already resolved elsewhere.", error=True
            )
        elif outcome.edits:
            self.chat_screen.notify_system(
                f"Approved {action} with your edits to: {', '.join(sorted(outcome.edits))}."
            )
