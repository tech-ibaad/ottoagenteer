"""Plan screen: the manager's task ledger, live.

Reads the persisted plan rather than the event stream, so it is correct even
if the screen is opened halfway through a run.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from textual import work
from textual.app import ComposeResult
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Header, Static

from otto.core.types import TaskState
from otto.workflows.engine import TaskLedger

if TYPE_CHECKING:
    from otto.runtime import Runtime

_STATE_MARK = {
    TaskState.PENDING: "·",
    TaskState.RUNNING: "▶",
    TaskState.DONE: "✔",
    TaskState.FAILED: "✘",
    TaskState.SKIPPED: "–",
}


class PlanScreen(Screen[None]):
    BINDINGS = [
        ("r", "refresh", "Refresh"),
        ("escape", "close", "Close"),
        ("f4", "close", "Close"),
    ]

    def __init__(self, runtime: Runtime) -> None:
        super().__init__()
        self.runtime = runtime
        self._ledger = TaskLedger(runtime.stores, runtime.bus)

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static("", id="plan-goal", classes="screen-title")
        yield DataTable(id="plan-table")
        yield Static("", id="plan-summary", classes="screen-note")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#plan-table", DataTable).add_columns(
            "", "Step", "Assignee", "State", "Attempts", "Result / error"
        )
        self.action_refresh()

    def action_close(self) -> None:
        self.app.pop_screen()

    @work(exclusive=True)
    async def action_refresh(self) -> None:
        table = self.query_one("#plan-table", DataTable)
        table.clear()
        plan = await self._ledger.get_current_plan()
        if plan is None:
            self.query_one("#plan-goal", Static).update("No plan yet.")
            self.query_one("#plan-summary", Static).update(
                "The manager agent creates a plan when you give it a goal."
            )
            return
        self.query_one("#plan-goal", Static).update(f"Goal: {plan.goal}")
        counts: dict[str, int] = {}
        for index, task in enumerate(plan.tasks, start=1):
            counts[task.state.value] = counts.get(task.state.value, 0) + 1
            table.add_row(
                _STATE_MARK.get(task.state, "?"),
                f"{index}. {task.description}",
                task.assignee,
                task.state.value,
                f"{task.attempts}/{task.max_attempts}",
                (task.error or task.result or "—")[:120],
            )
        self.query_one("#plan-summary", Static).update(
            "  ".join(f"{state}: {n}" for state, n in sorted(counts.items()))
            + f"   ({len(plan.tasks)} step(s))"
        )
