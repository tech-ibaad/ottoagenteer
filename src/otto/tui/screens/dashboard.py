"""Dashboard: tabbed tables over everything Otto has persisted."""

from __future__ import annotations

from typing import TYPE_CHECKING

from textual import work
from textual.app import ComposeResult
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Header, TabbedContent, TabPane

if TYPE_CHECKING:
    from otto.runtime import Runtime

_EM_DASH = "—"


class DashboardScreen(Screen[None]):
    BINDINGS = [
        ("r", "refresh", "Refresh"),
        ("escape", "close", "Close"),
        ("f2", "close", "Close"),
    ]

    def __init__(self, runtime: Runtime) -> None:
        super().__init__()
        self.runtime = runtime

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with TabbedContent(id="dashboard-tabs"):
            with TabPane("Leads", id="tab-leads"):
                yield DataTable(id="leads-table")
            with TabPane("Messages", id="tab-messages"):
                yield DataTable(id="messages-table")
            with TabPane("Videos", id="tab-videos"):
                yield DataTable(id="videos-table")
            with TabPane("Campaigns", id="tab-campaigns"):
                yield DataTable(id="campaigns-table")
            with TabPane("Research", id="tab-research"):
                yield DataTable(id="research-table")
            with TabPane("Do-not-contact", id="tab-suppressions"):
                yield DataTable(id="suppressions-table")
            with TabPane("Runs", id="tab-runs"):
                yield DataTable(id="runs-table")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#leads-table", DataTable).add_columns(
            "Name", "Company", "Title", "Email", "Status"
        )
        self.query_one("#messages-table", DataTable).add_columns(
            "Channel", "Status", "Subject / body", "Lead", "Created"
        )
        self.query_one("#videos-table", DataTable).add_columns(
            "Title", "Kind", "Status", "YouTube URL", "Updated"
        )
        self.query_one("#campaigns-table", DataTable).add_columns(
            "Name", "Status", "Steps", "Active", "Replied", "Done", "Stopped"
        )
        self.query_one("#research-table", DataTable).add_columns(
            "Topic", "Summary", "Sources", "Created"
        )
        self.query_one("#suppressions-table", DataTable).add_columns(
            "Target", "Channel", "Reason", "Added"
        )
        self.query_one("#runs-table", DataTable).add_columns(
            "Started", "Goal", "Status", "Tokens (in/out)", "Cost"
        )
        self.action_refresh()

    def action_close(self) -> None:
        self.app.pop_screen()

    @work(exclusive=True)
    async def action_refresh(self) -> None:
        stores = self.runtime.stores

        leads = self.query_one("#leads-table", DataTable)
        leads.clear()
        for lead in await stores.leads.list(limit=500):
            leads.add_row(
                lead.full_name,
                lead.company or _EM_DASH,
                lead.title or _EM_DASH,
                str(lead.email) if lead.email else _EM_DASH,
                lead.status.value,
            )

        messages = self.query_one("#messages-table", DataTable)
        messages.clear()
        for message in await stores.messages.list(limit=300):
            preview = (message.subject or message.body).replace("\n", " ")
            messages.add_row(
                message.channel.value,
                message.status.value,
                preview[:70],
                message.lead_id[:8],
                message.created_at.strftime("%Y-%m-%d %H:%M"),
            )

        videos = self.query_one("#videos-table", DataTable)
        videos.clear()
        for job in await stores.videos.list(limit=200):
            videos.add_row(
                job.title,
                job.kind.value,
                job.status.value,
                job.youtube_url or _EM_DASH,
                job.updated_at.strftime("%Y-%m-%d %H:%M"),
            )

        campaigns = self.query_one("#campaigns-table", DataTable)
        campaigns.clear()
        for campaign in await stores.campaigns.list(limit=200):
            counts = await stores.enrolments.counts_by_state(campaign.id)
            steps = await stores.steps.list_for(campaign.id)
            campaigns.add_row(
                campaign.name,
                campaign.status.value,
                str(len(steps)),
                str(counts.get("active", 0)),
                str(counts.get("replied", 0)),
                str(counts.get("completed", 0)),
                str(counts.get("stopped", 0)),
            )

        research = self.query_one("#research-table", DataTable)
        research.clear()
        for finding in await stores.research.list(limit=200):
            research.add_row(
                finding.topic,
                finding.summary.replace("\n", " ")[:80],
                str(len(finding.sources)),
                finding.created_at.strftime("%Y-%m-%d %H:%M"),
            )

        suppressions = self.query_one("#suppressions-table", DataTable)
        suppressions.clear()
        for entry in await stores.suppressions.list(limit=300):
            suppressions.add_row(
                entry.target,
                entry.channel,
                entry.reason or _EM_DASH,
                entry.created_at.strftime("%Y-%m-%d %H:%M"),
            )

        runs = self.query_one("#runs-table", DataTable)
        runs.clear()
        for run in await stores.runs.list(limit=100):
            runs.add_row(
                run.started_at.strftime("%Y-%m-%d %H:%M"),
                run.goal.replace("\n", " ")[:60],
                run.status.value,
                f"{run.input_tokens:,}/{run.output_tokens:,}",
                f"${run.cost_usd:.4f}" if run.cost_usd is not None else _EM_DASH,
            )
