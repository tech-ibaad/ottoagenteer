"""Main chat screen: conversation on the left, live activity on the right.

Owns the prompt input (with history and slash commands), the streaming
transcript, and the status bar. Running a goal is a cancellable worker so a
long run can be abandoned without killing the app.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

import structlog
from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.screen import Screen
from textual.widgets import Footer, Header, Input
from textual.worker import Worker, WorkerCancelled

from otto.tui.widgets.activity import ActivityPanel
from otto.tui.widgets.chat_log import AgentMessage, AgentTurn, UserMessage
from otto.tui.widgets.status_bar import StatusBar

if TYPE_CHECKING:
    from otto.runtime import Runtime
    from otto.tui.app import OttoApp

logger = structlog.get_logger("otto.tui.chat")

_WELCOME = (
    "Tell Otto what to do — e.g. *find 10 leads at seed-stage fintechs and draft intro "
    "emails*. `f1` for help, `/` for commands. Nothing leaves your machine without your "
    "approval."
)


class ChatScreen(Screen[None]):
    """Otto's main conversational surface."""

    BINDINGS = [
        ("ctrl+r", "cancel_run", "Cancel run"),
        ("up", "history_prev", "Previous prompt"),
        ("down", "history_next", "Next prompt"),
    ]

    def __init__(self, runtime: Runtime) -> None:
        super().__init__()
        self.runtime = runtime
        self.session_id = "default"
        self._turns: dict[str, AgentTurn] = {}
        self._history: list[str] = []
        self._history_index: int | None = None
        self._worker: Worker[None] | None = None

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal(id="chat-body"):
            yield VerticalScroll(id="chat-scroll")
            yield ActivityPanel(id="activity-panel")
        yield StatusBar(
            policy=self.runtime.settings.approval.policy.value,
            session=self.session_id,
            id="status-bar",
        )
        yield Input(placeholder="Tell Otto what to do…  (/help for commands)", id="chat-input")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#chat-input", Input).focus()
        # Mounting a child from on_mount runs before the screen is live; wait
        # for the first refresh so the welcome bubble attaches cleanly.
        self.call_after_refresh(self._show_welcome)

    def _show_welcome(self) -> None:
        self._append(AgentMessage(_WELCOME))

    # -- accessors used by OttoApp's bus consumer -------------------------------

    @property
    def otto_app(self) -> OttoApp:
        """The owning app, typed — screens need its screen-opening actions."""
        from otto.tui.app import OttoApp

        if not isinstance(self.app, OttoApp):  # pragma: no cover - wiring error
            raise RuntimeError("ChatScreen must be mounted inside OttoApp")
        return self.app

    @property
    def activity(self) -> ActivityPanel:
        return self.query_one(ActivityPanel)

    @property
    def status(self) -> StatusBar:
        return self.query_one("#status-bar", StatusBar)

    @property
    def is_busy(self) -> bool:
        """True while a goal is running. (Not ``is_running`` — that is Textual's.)"""
        return self._worker is not None and self._worker.is_running

    # -- streaming API ----------------------------------------------------------

    def begin_agent_block(self, agent: str) -> AgentTurn:
        turn = AgentTurn(agent)
        self._turns[agent] = turn
        self._append(turn)
        return turn

    def append_delta(self, agent: str, text: str) -> None:
        turn = self._turns.get(agent) or self.begin_agent_block(agent)
        turn.append_delta(text)
        self._scroll_to_end()

    def finish_agent_block(self, agent: str, final_text: str | None = None) -> None:
        turn = self._turns.pop(agent, None)
        if turn is not None:
            turn.finish(final_text)

    def clear_chat(self) -> None:
        self._turns.clear()
        self.query_one("#chat-scroll", VerticalScroll).remove_children()

    def notify_system(self, text: str, *, error: bool = False) -> None:
        self._append(AgentMessage(text, error=error))

    # -- input handling ---------------------------------------------------------

    def on_input_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        if not text:
            return
        event.input.value = ""
        self._history.append(text)
        self._history_index = None
        if text.startswith("/"):
            self._append(UserMessage(text))
            self.run_command(text)
            return
        if self.is_busy:
            self.notify_system(
                "A goal is already running. Press ctrl+r to cancel it first.", error=True
            )
            return
        self._append(UserMessage(text))
        event.input.disabled = True
        self._worker = self._run_goal(text)

    def action_history_prev(self) -> None:
        if not self._history:
            return
        chat_input = self.query_one("#chat-input", Input)
        if chat_input.value and self._history_index is None:
            return  # don't clobber a half-typed prompt
        index = len(self._history) - 1 if self._history_index is None else self._history_index - 1
        self._history_index = max(0, index)
        chat_input.value = self._history[self._history_index]
        chat_input.cursor_position = len(chat_input.value)

    def action_history_next(self) -> None:
        if self._history_index is None:
            return
        chat_input = self.query_one("#chat-input", Input)
        self._history_index += 1
        if self._history_index >= len(self._history):
            self._history_index = None
            chat_input.value = ""
            return
        chat_input.value = self._history[self._history_index]
        chat_input.cursor_position = len(chat_input.value)

    def action_cancel_run(self) -> None:
        if not self.is_busy or self._worker is None:
            self.notify_system("Nothing is running.")
            return
        self._worker.cancel()
        self.notify_system("Run cancelled. Anything already approved and sent still happened.")

    # -- commands ---------------------------------------------------------------

    @work(exclusive=False)
    async def run_command(self, text: str) -> None:
        """Handle a /slash command."""
        command, _, rest = text[1:].partition(" ")
        argument = rest.strip()
        match command.lower():
            case "help" | "?":
                self.otto_app.action_help()
            case "dashboard" | "leads":
                self.otto_app.action_dashboard()
            case "approvals":
                self.otto_app.action_approvals()
            case "plan":
                self.otto_app.action_plan()
            case "health" | "doctor":
                self.otto_app.action_health()
            case "clear":
                self.clear_chat()
            case "quit" | "exit":
                self.app.exit()
            case "session":
                if not argument:
                    self.notify_system(f"Current session: {self.session_id}")
                else:
                    self.session_id = argument
                    self.status.session = argument
                    self.notify_system(f"Switched to session {argument!r} (separate memory).")
            case "campaigns":
                self.otto_app.action_dashboard()
            case "tick":
                await self._tick()
            case "suppress":
                await self._suppress(argument)
            case "unsuppress":
                await self._unsuppress(argument)
            case _:
                self.notify_system(
                    f"Unknown command /{command}. Try /help.", error=True
                )

    async def _tick(self) -> None:
        """Run whatever campaign steps are due, with approvals as normal."""
        self.notify_system("Checking for campaign steps that are due…")
        try:
            outcomes = await self.runtime.tick()
        except Exception as exc:  # noqa: BLE001 - report, never crash the UI
            logger.exception("tick_failed")
            self.notify_system(f"Campaign run failed: {exc}", error=True)
            return
        self.notify_system(
            "\n".join(f"• {line}" for line in outcomes)
            if outcomes
            else "Nothing was due."
        )

    async def _suppress(self, argument: str) -> None:
        target, _, reason = argument.partition(" ")
        if not target:
            self.notify_system("Usage: /suppress <email|handle|url> [reason]", error=True)
            return
        from otto.core.types import Suppression

        await self.runtime.stores.suppressions.add(
            Suppression(target=target, reason=reason.strip() or "added from the TUI")
        )
        self.notify_system(f"{target} added to the do-not-contact list (all channels).")

    async def _unsuppress(self, argument: str) -> None:
        target = argument.strip()
        if not target:
            self.notify_system("Usage: /unsuppress <email|handle|url>", error=True)
            return
        removed = await self.runtime.stores.suppressions.remove(target)
        self.notify_system(
            f"{target} removed from the do-not-contact list."
            if removed
            else f"{target} was not on the do-not-contact list."
        )

    # -- running ----------------------------------------------------------------

    @work(exclusive=True)
    async def _run_goal(self, goal: str) -> None:
        try:
            answer = await self.runtime.run_goal(goal, session_id=self.session_id)
            for agent in list(self._turns):
                self.finish_agent_block(agent)
            self._append(AgentMessage(answer))
        except WorkerCancelled:  # pragma: no cover - cancellation path
            pass
        except Exception as exc:  # noqa: BLE001 - surface any runtime failure in the UI
            logger.exception("run_goal_failed")
            self._append(AgentMessage(f"Error: {exc}", error=True))
        finally:
            with contextlib.suppress(Exception):
                chat_input = self.query_one("#chat-input", Input)
                chat_input.disabled = False
                chat_input.focus()
            self.status.agent = "idle"
            self.status.tool = ""

    # -- helpers ------------------------------------------------------------------

    def _append(self, widget: UserMessage | AgentMessage | AgentTurn) -> None:
        self.query_one("#chat-scroll", VerticalScroll).mount(widget)
        self._scroll_to_end()

    def _scroll_to_end(self) -> None:
        self.query_one("#chat-scroll", VerticalScroll).scroll_end(animate=False)
