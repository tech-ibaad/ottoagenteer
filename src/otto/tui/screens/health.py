"""Health screen: what is configured, what is reachable, what it has cost.

Same probe as ``otto doctor`` (:meth:`Runtime.health`), plus the usage and
spend ledgers.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from textual import work
from textual.app import ComposeResult
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Header, Static

if TYPE_CHECKING:
    from otto.runtime import Runtime


class HealthScreen(Screen[None]):
    BINDINGS = [
        ("r", "refresh", "Refresh"),
        ("escape", "close", "Close"),
        ("f5", "close", "Close"),
    ]

    def __init__(self, runtime: Runtime) -> None:
        super().__init__()
        self.runtime = runtime

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static("Subsystems", classes="screen-title")
        yield DataTable(id="health-table")
        yield Static("Usage", classes="screen-title")
        yield Static("", id="usage-line", classes="screen-note")
        yield DataTable(id="spend-table")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#health-table", DataTable).add_columns("", "Subsystem", "Kind", "Detail")
        self.query_one("#spend-table", DataTable).add_columns("Service", "Action", "Units", "When")
        self.action_refresh()

    def action_close(self) -> None:
        self.app.pop_screen()

    @work(exclusive=True)
    async def action_refresh(self) -> None:
        table = self.query_one("#health-table", DataTable)
        table.clear()
        for report in await self.runtime.health():
            table.add_row(report.symbol, report.name, report.kind, report.detail)

        totals = await self.runtime.stores.runs.totals()
        cost = totals["cost_usd"]
        cost_text = (
            f", ${cost:.4f} estimated"
            if cost
            else ", cost not estimated (set OTTO_OPENAI__PRICE_INPUT_PER_MTOK)"
        )
        self.query_one("#usage-line", Static).update(
            f"{int(totals['runs'])} run(s), "
            f"{int(totals['input_tokens']):,} in / {int(totals['output_tokens']):,} out tokens"
            f"{cost_text}"
        )

        spend = self.query_one("#spend-table", DataTable)
        spend.clear()
        for record in await self.runtime.stores.spend.list(limit=100):
            spend.add_row(
                record.service,
                record.action,
                f"{record.units:g} {record.unit}",
                record.created_at.strftime("%Y-%m-%d %H:%M"),
            )
