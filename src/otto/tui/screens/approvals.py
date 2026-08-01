"""Approvals screen: the pending queue plus the persisted decision history.

The modal flow handles one request at a time; this screen is where you see
everything that is waiting, deny a backlog in one keystroke, and audit past
decisions (read from the database, so it survives restarts).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from textual import work
from textual.app import ComposeResult
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Header, Static, TabbedContent, TabPane

from otto.core.approval import ApprovalDecision

if TYPE_CHECKING:
    from otto.runtime import Runtime


class ApprovalsScreen(Screen[None]):
    BINDINGS = [
        ("r", "refresh", "Refresh"),
        ("d", "deny_all", "Deny all pending"),
        ("u", "untrust_all", "Clear trusted actions"),
        ("escape", "close", "Close"),
        ("f3", "close", "Close"),
    ]

    def __init__(self, runtime: Runtime) -> None:
        super().__init__()
        self.runtime = runtime

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with TabbedContent(id="approvals-tabs"):
            with TabPane("Pending", id="tab-pending"):
                yield DataTable(id="pending-table")
                yield Static("", id="trusted-line", classes="screen-note")
            with TabPane("History", id="tab-history"):
                yield DataTable(id="history-table")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#pending-table", DataTable).add_columns(
            "Requested", "Action", "By", "Summary"
        )
        self.query_one("#history-table", DataTable).add_columns(
            "Resolved", "Action", "By", "Decision", "Edited", "Reason"
        )
        self.action_refresh()

    def action_close(self) -> None:
        self.app.pop_screen()

    def action_deny_all(self) -> None:
        pending = self.runtime.approval.pending_requests
        denied = sum(
            1
            for request in pending
            if self.runtime.approval.resolve(
                request.id, ApprovalDecision.DENIED, "denied from the approvals screen"
            )
        )
        self.notify(f"Denied {denied} pending request(s).", severity="warning")
        self.action_refresh()

    def action_untrust_all(self) -> None:
        gate = self.runtime.approval
        for action in gate.trusted_actions:
            gate.untrust_action(action)
        self.notify("Cleared session-trusted actions.")
        self.action_refresh()

    @work(exclusive=True)
    async def action_refresh(self) -> None:
        gate = self.runtime.approval
        pending = self.query_one("#pending-table", DataTable)
        pending.clear()
        for request in gate.pending_requests:
            pending.add_row(
                request.created_at.strftime("%H:%M:%S"),
                request.action,
                request.requested_by,
                request.summary,
            )
        trusted = gate.trusted_actions
        self.query_one("#trusted-line", Static).update(
            f"Trusted this session: {', '.join(trusted)}" if trusted else "No trusted actions."
        )

        history = self.query_one("#history-table", DataTable)
        history.clear()
        for entry in await self.runtime.stores.approvals.list(limit=200):
            history.add_row(
                entry.resolved_at.strftime("%Y-%m-%d %H:%M"),
                entry.action,
                entry.requested_by,
                entry.decision,
                "yes" if entry.edited else "—",
                entry.reason or "—",
            )
