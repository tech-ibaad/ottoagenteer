"""Otto's command-line entrypoint (``otto`` console script).

* ``otto`` with no subcommand launches the Textual TUI.
* ``otto run GOAL`` runs headless, streaming agent output to stdout.
* ``otto auth login [--codex]|status|logout`` manage credentials: an API key
  or a ChatGPT (Codex OAuth) sign-in.
* ``otto doctor`` probes every integration, auth, and the database.
* ``otto leads|messages|videos|approvals|runs|plan`` inspect stored state.
* ``otto campaigns|due|tick`` drive multi-touch sequences and follow-ups.
* ``otto suppress|unsuppress|suppressions`` manage the do-not-contact list.
* ``otto forget|purge|backup`` data-subject deletion, retention, and backups.
* ``otto version`` prints the version.

The read-only commands, ``auth status``, ``auth logout`` and ``version``
deliberately do NOT construct the full :class:`~otto.runtime.Runtime` (which
loads every plugin agent and integration): they read settings, the credential
store, and the database directly so they stay fast and hermetic for tests.
``doctor`` is the exception — probing integrations is the point.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.metadata
import json
import os
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import typer
from rich.console import Console
from rich.table import Table

from otto.auth.store import CredentialStore
from otto.config.settings import Settings, load_settings
from otto.core.approval import ApprovalPolicy
from otto.core.errors import AuthenticationError, OttoError
from otto.core.events import EventKind
from otto.core.types import Suppression

app = typer.Typer(
    name="otto",
    help="Otto — multi-agent AI marketing CLI.",
    invoke_without_command=True,
    no_args_is_help=False,
    add_completion=False,
)
auth_app = typer.Typer(help="Manage OpenAI authentication.")
app.add_typer(auth_app, name="auth")

console = Console()

T = TypeVar("T")


def emit_json(payload: Any) -> None:
    """Write JSON to stdout unstyled.

    Deliberately not `console.print_json`: Rich adds ANSI colour whenever it
    believes it is on a terminal (including when FORCE_COLOR is set), which
    corrupts `otto ... --json | jq`.
    """
    print(json.dumps(payload, indent=2, default=str))  # noqa: T201 - machine-readable output

JSON_OPTION = typer.Option(False, "--json", help="Emit JSON instead of a table.")


def main() -> None:
    """Console-script entry point (``otto = "otto.cli:main"``)."""
    app()


@app.callback()
def _root(ctx: typer.Context) -> None:
    """Launch the TUI when no subcommand is given."""
    if ctx.invoked_subcommand is None:
        asyncio.run(_launch_tui())


async def _launch_tui() -> None:
    from otto.runtime import Runtime
    from otto.tui.app import OttoApp

    settings = load_settings()
    runtime = await Runtime.create(settings, console_logging=False)
    try:
        with contextlib.suppress(AuthenticationError):
            await runtime.ensure_authenticated()  # TUI shows AuthScreen if this fails
        await OttoApp(runtime).run_async()
    finally:
        await runtime.aclose()


def _with_stores(operation: Callable[[Any], Awaitable[T]]) -> T:
    """Run ``operation(stores)`` against the database without building a Runtime."""

    async def _run() -> T:
        from otto.memory.db import Database
        from otto.memory.store import MemoryStores

        db = Database(load_settings().db_path)
        await db.connect()
        try:
            return await operation(MemoryStores(db))
        finally:
            await db.close()

    return asyncio.run(_run())


def _emit(rows: list[dict[str, Any]], *, title: str, as_json: bool) -> None:
    """Render rows as JSON or a table; column order follows the first row."""
    if as_json:
        emit_json(rows)
        return
    if not rows:
        console.print(f"[dim]{title}: nothing yet.[/]")
        return
    table = Table(title=title)
    for column in rows[0]:
        table.add_column(column.replace("_", " ").title())
    for row in rows:
        table.add_row(*["—" if v is None or v == "" else str(v) for v in row.values()])
    console.print(table)


# -- otto run ---------------------------------------------------------------------


@app.command()
def run(
    goal: str = typer.Argument(..., help="The goal to hand to Otto's manager agent."),
    approve_all: bool = typer.Option(
        False, "--approve-all", help="Auto-approve every external action (headless/CI)."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Deny every external action (safe rehearsal)."
    ),
    session: str = typer.Option("default", "--session", help="Conversation session id."),
) -> None:
    """Run one goal headlessly, streaming output to stdout."""
    if approve_all and dry_run:
        console.print("[red]--approve-all and --dry-run are mutually exclusive.[/]")
        raise typer.Exit(2)
    try:
        asyncio.run(_run_headless(goal, approve_all=approve_all, dry_run=dry_run, session=session))
    except AuthenticationError as exc:
        console.print(f"[bold red]Authentication failed:[/] {exc}")
        raise typer.Exit(1) from None
    except OttoError as exc:
        console.print(f"[bold red]Error:[/] {exc}")
        raise typer.Exit(1) from None


async def _run_headless(goal: str, *, approve_all: bool, dry_run: bool, session: str) -> None:
    from otto.runtime import Runtime

    settings = load_settings()
    runtime = await Runtime.create(settings, console_logging=True)
    try:
        if approve_all:
            runtime.approval.policy = ApprovalPolicy.AUTO_APPROVE
        elif dry_run:
            runtime.approval.policy = ApprovalPolicy.DENY_ALL
        await runtime.ensure_authenticated()

        async def _stream() -> None:
            async for event in runtime.bus.subscribe():
                if event.kind is EventKind.AGENT_DELTA:
                    text = event.payload.get("delta") or event.payload.get("text") or ""
                    print(text, end="", flush=True)  # noqa: T201 - raw streaming output
                elif event.kind is EventKind.TOOL_CALLED:
                    tool = event.payload.get("tool") or event.payload.get("name", "?")
                    console.print(f"\n[dim]🛠 {event.source} → {tool}[/]")
                elif event.kind is EventKind.APPROVAL_REQUESTED:
                    console.print(
                        f"\n[bold yellow]⚑ approval needed:[/] "
                        f"{event.payload.get('summary', '')}"
                    )

        stream_task = asyncio.create_task(_stream())
        try:
            answer = await runtime.run_goal(goal, session_id=session)
        finally:
            stream_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stream_task
        console.print()
        console.rule("[bold]Final answer")
        console.print(answer)
    finally:
        await runtime.aclose()


# -- otto doctor --------------------------------------------------------------------


@app.command()
def doctor(as_json: bool = JSON_OPTION) -> None:
    """Check auth, storage, and every configured integration."""
    from otto.runtime import Runtime

    async def _probe() -> list[dict[str, Any]]:
        runtime = await Runtime.create(load_settings(), console_logging=False)
        try:
            with contextlib.suppress(AuthenticationError):
                await runtime.ensure_authenticated()
            return [
                {
                    "ok": report.ok,
                    "subsystem": report.name,
                    "kind": report.kind,
                    "detail": report.detail,
                }
                for report in await runtime.health()
            ]
        finally:
            await runtime.aclose()

    try:
        reports = asyncio.run(_probe())
    except OttoError as exc:
        console.print(f"[bold red]Could not start Otto:[/] {exc}")
        raise typer.Exit(1) from None

    if as_json:
        emit_json(reports)
    else:
        table = Table(title="Otto health")
        for column in ("", "Subsystem", "Kind", "Detail"):
            table.add_column(column)
        for report in reports:
            mark = "[green]✔[/]" if report["ok"] else "[red]✘[/]"
            table.add_row(mark, report["subsystem"], report["kind"], report["detail"])
        console.print(table)

    blocking = [r for r in reports if not r["ok"] and r["kind"] in ("auth", "storage", "agent")]
    if blocking:
        console.print("[bold red]Otto is not ready:[/] fix the ✘ rows above.")
        raise typer.Exit(1)


# -- otto auth ----------------------------------------------------------------------


def _resolve_key(settings: Settings) -> tuple[str | None, str]:
    """Mirror OpenAIAuthProvider._resolve_key without building the runtime."""
    env_key = os.environ.get("OPENAI_API_KEY")
    if env_key:
        return env_key, "environment"
    if settings.openai.api_key is not None:
        return settings.openai.api_key.get_secret_value(), "settings"
    store = CredentialStore(settings.data_dir / "credentials.json")
    stored = store.load("openai")
    if stored is not None and stored.api_key:
        return stored.api_key, "credential_store"
    return None, "none"


def _redact(key: str) -> str:
    return f"{key[:6]}…" if len(key) > 6 else "…"


def _auth(settings: Settings) -> Any:
    """The auth facade, without building the whole runtime."""
    from otto.auth.openai_login import OpenAIAuth

    return OpenAIAuth(settings, CredentialStore(settings.data_dir / "credentials.json"))


@auth_app.command("login")
def auth_login(
    codex: bool = typer.Option(
        False,
        "--codex",
        help="Sign in with ChatGPT (Codex OAuth) instead of pasting an API key.",
    ),
    device_auth: bool = typer.Option(
        False,
        "--device-auth",
        help="Use a headless-friendly ChatGPT device-code sign-in (implies --codex).",
    ),
) -> None:
    """Save credentials: an API key, or a ChatGPT sign-in with `--codex`."""
    settings = load_settings()
    if codex or device_auth:
        _codex_login(settings, device_auth=device_auth)
        return

    key = typer.prompt("OpenAI API key", hide_input=True)
    try:
        credentials = asyncio.run(_auth(settings).login_with_api_key(key))
    except AuthenticationError as exc:
        console.print(f"[bold red]Login failed:[/] {exc}")
        raise typer.Exit(1) from None
    console.print(f"[bold green]Saved.[/] Key {_redact(credentials.api_key or '')} validated.")


def _codex_login(settings: Settings, *, device_auth: bool = False) -> None:
    """Run the browser OAuth flow, printing the URL for headless machines."""

    async def _flow() -> Any:
        auth = _auth(settings)
        if device_auth:
            flow = await auth.start_codex_device_login()
            console.print(
                "\n[bold]Sign in with ChatGPT using device code[/]\n"
                f"Open [link={flow.verification_url}]{flow.verification_url}[/] and enter:\n"
                f"[bold cyan]{flow.user_code}[/]\n"
                "[dim]Continue only if you started this sign-in in Otto. Waiting for approval "
                "(up to 15 minutes; ctrl+c to abort)…[/]"
            )
            return await flow.complete()
        flow = await auth.start_codex_login()
        console.print(
            "\n[bold]Sign in with ChatGPT[/]\n"
            "Opening your browser. If it does not open, visit this URL:\n"
        )
        console.print(f"[link={flow.authorize_url}]{flow.authorize_url}[/]\n")
        if not flow.open_browser():
            console.print("[dim](No browser could be launched on this machine.)[/]")
        console.print(
            f"[dim]Waiting for the redirect to {auth.codex_auth.redirect_uri} "
            f"(ctrl+c to abort)…[/]"
        )
        return await flow.complete()

    try:
        credentials = asyncio.run(_flow())
    except AuthenticationError as exc:
        console.print(f"[bold red]Sign-in failed:[/] {exc}")
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        console.print("\n[yellow]Sign-in aborted. Nothing was saved.[/]")
        raise typer.Exit(130) from None

    account = (
        credentials.extra.get("email")
        or credentials.extra.get("account_id")
        or "your account"
    )
    plan = credentials.extra.get("plan")
    console.print(
        f"[bold green]Signed in[/] as {account}" + (f" ({plan} plan)" if plan else "") + "."
    )
    console.print(
        "[dim]This session drives the ChatGPT/Codex backend rather than "
        "api.openai.com; Agents-SDK tracing is disabled while it is in use. "
        "See docs/configuration.md#chatgpt-codex-sign-in.[/]"
    )


@auth_app.command("status")
def auth_status(as_json: bool = JSON_OPTION) -> None:
    """Show which credentials Otto would use, and where they come from."""
    described = _auth(load_settings()).describe()
    if as_json:
        emit_json(described)
        return
    if described["api_key"] is None and described["codex_session"] is None:
        console.print(
            "[yellow]Not authenticated.[/] Set OPENAI_API_KEY, add OTTO_OPENAI__API_KEY "
            "to .env, run [bold]otto auth login[/], or sign in with ChatGPT via "
            "[bold]otto auth login --codex[/]."
        )
        return

    console.print(f"[bold]Method:[/] {described['method']}")
    if described["api_key"]:
        console.print(
            f"[bold green]API key[/] — source: {described['api_key_source']}, "
            f"key: {described['api_key']}"
        )
    if described["codex_session"]:
        account = described["codex_account"] or "unknown account"
        plan = f", {described['codex_plan']} plan" if described["codex_plan"] else ""
        console.print(
            f"[bold green]ChatGPT sign-in[/] — {account}{plan} "
            f"(from {described['codex_session']})"
        )
    if described["api_key"] and described["codex_session"]:
        console.print(
            "[dim]Both are present; under method 'auto' the API key is used. "
            "Pin the other with OTTO_AUTH__METHOD=codex_oauth.[/]"
        )


@auth_app.command("logout")
def auth_logout(
    codex_only: bool = typer.Option(
        False, "--codex", help="Remove only the ChatGPT sign-in, keeping any stored API key."
    ),
    api_key_only: bool = typer.Option(
        False, "--api-key", help="Remove only the stored API key, keeping the ChatGPT sign-in."
    ),
) -> None:
    """Remove stored credentials (both kinds by default)."""
    if codex_only and api_key_only:
        console.print("[red]--codex and --api-key are mutually exclusive.[/]")
        raise typer.Exit(2)
    auth = _auth(load_settings())
    auth.logout(api_key=not codex_only, codex=not api_key_only)
    what = (
        "ChatGPT sign-in"
        if codex_only
        else "stored API key"
        if api_key_only
        else "stored OpenAI credentials"
    )
    console.print(f"Removed the {what}.")
    console.print(
        "[dim]An API key in OPENAI_API_KEY or .env is still in effect — "
        "logout only clears Otto's credential store.[/]"
    )


# -- inspection commands ------------------------------------------------------------


@app.command()
def leads(
    limit: int = typer.Option(50, help="Maximum leads to show."),
    as_json: bool = JSON_OPTION,
) -> None:
    """List stored leads."""

    async def _fetch(stores: Any) -> tuple[list[dict[str, Any]], int]:
        rows = [
            {
                "name": lead.full_name,
                "company": lead.company,
                "title": lead.title,
                "email": str(lead.email) if lead.email else None,
                "status": lead.status.value,
            }
            for lead in await stores.leads.list(limit=limit)
        ]
        return rows, await stores.leads.count()

    rows, total = _with_stores(_fetch)
    _emit(rows, title=f"Leads ({total} total)", as_json=as_json)


@app.command()
def messages(
    limit: int = typer.Option(50, help="Maximum messages to show."),
    as_json: bool = JSON_OPTION,
) -> None:
    """List drafted, sent, and rejected outreach messages."""

    async def _fetch(stores: Any) -> list[dict[str, Any]]:
        return [
            {
                "channel": message.channel.value,
                "status": message.status.value,
                "preview": (message.subject or message.body).replace("\n", " ")[:60],
                "lead": message.lead_id[:8],
                "created": message.created_at.strftime("%Y-%m-%d %H:%M"),
            }
            for message in await stores.messages.list(limit=limit)
        ]

    _emit(_with_stores(_fetch), title="Messages", as_json=as_json)


@app.command()
def videos(
    limit: int = typer.Option(50, help="Maximum jobs to show."),
    as_json: bool = JSON_OPTION,
) -> None:
    """List video jobs and their assets."""

    async def _fetch(stores: Any) -> list[dict[str, Any]]:
        return [
            {
                "title": job.title,
                "kind": job.kind.value,
                "status": job.status.value,
                "youtube_url": job.youtube_url,
                "updated": job.updated_at.strftime("%Y-%m-%d %H:%M"),
            }
            for job in await stores.videos.list(limit=limit)
        ]

    _emit(_with_stores(_fetch), title="Video jobs", as_json=as_json)


@app.command()
def approvals(
    limit: int = typer.Option(50, help="Maximum decisions to show."),
    as_json: bool = JSON_OPTION,
) -> None:
    """Show the approval audit trail (every external action ever requested)."""

    async def _fetch(stores: Any) -> list[dict[str, Any]]:
        return [
            {
                "resolved": entry.resolved_at.strftime("%Y-%m-%d %H:%M"),
                "action": entry.action,
                "requested_by": entry.requested_by,
                "decision": entry.decision,
                "edited": "yes" if entry.edited else "",
                "summary": entry.summary[:60],
                "reason": entry.reason,
            }
            for entry in await stores.approvals.list(limit=limit)
        ]

    _emit(_with_stores(_fetch), title="Approval audit", as_json=as_json)


@app.command()
def runs(
    limit: int = typer.Option(20, help="Maximum runs to show."),
    as_json: bool = JSON_OPTION,
) -> None:
    """Show past goal runs with their token usage and estimated cost."""

    async def _fetch(stores: Any) -> tuple[list[dict[str, Any]], dict[str, float]]:
        rows = [
            {
                "started": record.started_at.strftime("%Y-%m-%d %H:%M"),
                "goal": record.goal.replace("\n", " ")[:50],
                "status": record.status.value,
                "input_tokens": record.input_tokens,
                "output_tokens": record.output_tokens,
                "cost_usd": f"{record.cost_usd:.4f}" if record.cost_usd is not None else None,
            }
            for record in await stores.runs.list(limit=limit)
        ]
        return rows, await stores.runs.totals()

    rows, totals = _with_stores(_fetch)
    _emit(rows, title="Runs", as_json=as_json)
    if not as_json:
        cost = totals["cost_usd"]
        suffix = f", ${cost:.4f} estimated" if cost else ""
        console.print(
            f"[dim]Total: {int(totals['runs'])} run(s), "
            f"{int(totals['input_tokens']):,} in / {int(totals['output_tokens']):,} out"
            f"{suffix}[/]"
        )


@app.command()
def plan(as_json: bool = JSON_OPTION) -> None:
    """Show the current plan and each task's state."""

    async def _fetch(stores: Any) -> list[dict[str, Any]]:
        from otto.core.types import Plan
        from otto.workflows.engine import CURRENT_PLAN_KEY, plan_key

        plan_id = await stores.kv.get(CURRENT_PLAN_KEY)
        raw = await stores.kv.get(plan_key(plan_id)) if plan_id else None
        if not raw:
            return []
        current = Plan.model_validate_json(raw)
        return [
            {
                "step": index,
                "description": task.description,
                "assignee": task.assignee,
                "state": task.state.value,
                "attempts": f"{task.attempts}/{task.max_attempts}",
                "detail": (task.error or task.result or "")[:60],
            }
            for index, task in enumerate(current.tasks, start=1)
        ]

    _emit(_with_stores(_fetch), title="Current plan", as_json=as_json)


# -- do-not-contact list --------------------------------------------------------------


@app.command()
def suppress(
    target: str = typer.Argument(..., help="Email, @handle, or profile URL."),
    reason: str = typer.Option("", "--reason", help="Why they must not be contacted."),
    channel: str = typer.Option("*", "--channel", help="email, linkedin, twitter, or *"),
) -> None:
    """Add someone to the do-not-contact list."""

    async def _add(stores: Any) -> None:
        await stores.suppressions.add(
            Suppression(target=target, channel=channel, reason=reason or "added via CLI")
        )

    _with_stores(_add)
    console.print(f"[bold green]Suppressed[/] {target} on channel {channel}.")


@app.command()
def unsuppress(
    target: str = typer.Argument(..., help="Email, @handle, or profile URL."),
    channel: str = typer.Option("*", "--channel", help="email, linkedin, twitter, or *"),
) -> None:
    """Remove someone from the do-not-contact list."""

    async def _remove(stores: Any) -> bool:
        removed: bool = await stores.suppressions.remove(target, channel)
        return removed

    if _with_stores(_remove):
        console.print(f"Removed {target} (channel {channel}) from the do-not-contact list.")
    else:
        console.print(f"[yellow]{target} was not suppressed on channel {channel}.[/]")


@app.command()
def suppressions(
    limit: int = typer.Option(100, help="Maximum entries to show."),
    as_json: bool = JSON_OPTION,
) -> None:
    """List the do-not-contact list."""

    async def _fetch(stores: Any) -> list[dict[str, Any]]:
        return [
            {
                "target": entry.target,
                "channel": entry.channel,
                "reason": entry.reason,
                "added": entry.created_at.strftime("%Y-%m-%d %H:%M"),
            }
            for entry in await stores.suppressions.list(limit=limit)
        ]

    _emit(_with_stores(_fetch), title="Do-not-contact list", as_json=as_json)


# -- campaigns and the follow-up loop ------------------------------------------------


@app.command()
def campaigns(as_json: bool = JSON_OPTION) -> None:
    """List campaigns and how their enrolled leads are progressing."""

    async def _fetch(stores: Any) -> list[dict[str, Any]]:
        rows = []
        for campaign in await stores.campaigns.list(limit=200):
            counts = await stores.enrolments.counts_by_state(campaign.id)
            steps = await stores.steps.list_for(campaign.id)
            rows.append(
                {
                    "id": campaign.id[:8],
                    "name": campaign.name,
                    "status": campaign.status.value,
                    "steps": len(steps),
                    "active": counts.get("active", 0),
                    "completed": counts.get("completed", 0),
                    "replied": counts.get("replied", 0),
                    "stopped": counts.get("stopped", 0),
                }
            )
        return rows

    _emit(_with_stores(_fetch), title="Campaigns", as_json=as_json)


@app.command()
def due(as_json: bool = JSON_OPTION) -> None:
    """Show campaign steps that are ready to run (without running them)."""

    async def _fetch(stores: Any) -> list[dict[str, Any]]:
        from otto.core.events import EventBus
        from otto.workflows.campaigns import CampaignScheduler, next_due_description

        scheduler = CampaignScheduler(stores, EventBus())
        return [
            {
                "campaign": item.campaign.name,
                "step": item.step.step_number,
                "channel": item.step.channel.value,
                "lead": item.lead.full_name,
                "when": next_due_description(item.enrolment),
            }
            for item in await scheduler.due(limit=100)
        ]

    _emit(_with_stores(_fetch), title="Due now", as_json=as_json)


@app.command()
def tick(
    limit: int = typer.Option(10, help="Maximum steps to run in this pass."),
    approve_all: bool = typer.Option(
        False, "--approve-all", help="Auto-approve sends (only for a supervised run)."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Draft everything, send nothing."
    ),
) -> None:
    """Run the campaign steps that are due.

    Every step still goes through the approval gate, the do-not-contact list,
    and the rate limits. Without --approve-all this waits for you to decide on
    each send, so use it interactively; schedule it only with a policy you
    have chosen deliberately.
    """
    if approve_all and dry_run:
        console.print("[red]--approve-all and --dry-run are mutually exclusive.[/]")
        raise typer.Exit(2)

    async def _run() -> list[str]:
        from otto.runtime import Runtime

        runtime = await Runtime.create(load_settings(), console_logging=True)
        try:
            if approve_all:
                runtime.approval.policy = ApprovalPolicy.AUTO_APPROVE
            elif dry_run:
                runtime.approval.policy = ApprovalPolicy.DENY_ALL
            await runtime.ensure_authenticated()
            return await runtime.tick(limit=limit)
        finally:
            await runtime.aclose()

    try:
        outcomes = asyncio.run(_run())
    except AuthenticationError as exc:
        console.print(f"[bold red]Authentication failed:[/] {exc}")
        raise typer.Exit(1) from None
    except OttoError as exc:
        console.print(f"[bold red]Error:[/] {exc}")
        raise typer.Exit(1) from None

    if not outcomes:
        console.print("[dim]Nothing was due.[/]")
        return
    for line in outcomes:
        console.print(f"• {line}")


# -- data protection -------------------------------------------------------------------


@app.command()
def forget(
    lead_id: str = typer.Argument(..., help="Lead id to erase."),
    yes: bool = typer.Option(False, "--yes", help="Skip the confirmation prompt."),
) -> None:
    """Erase one person: their lead record, messages, and enrolments.

    This is the data-subject deletion path. The approval audit keeps the fact
    that decisions were made, but the personal payload is removed.
    """

    async def _lookup(stores: Any) -> Any:
        return await stores.leads.get(lead_id)

    lead = _with_stores(_lookup)
    if lead is None:
        console.print(f"[yellow]No lead with id {lead_id}.[/]")
        raise typer.Exit(1)
    if not yes:
        typer.confirm(
            f"Permanently erase {lead.full_name} "
            f"({lead.email or 'no email'}) and all their messages?",
            abort=True,
        )

    async def _erase(stores: Any) -> dict[str, int]:
        result: dict[str, int] = await stores.retention.forget_lead(lead_id)
        return result

    removed = _with_stores(_erase)
    console.print(
        "[bold green]Erased.[/] "
        + ", ".join(f"{count} {table}" for table, count in removed.items() if count)
    )


@app.command()
def purge(
    yes: bool = typer.Option(False, "--yes", help="Skip the confirmation prompt."),
) -> None:
    """Apply the retention policy now (see OTTO_RETENTION__*)."""
    settings = load_settings()
    policy = settings.retention
    if not any((policy.lead_days, policy.message_days, policy.research_days, policy.run_days)):
        console.print(
            "[yellow]No retention windows configured.[/] Set OTTO_RETENTION__LEAD_DAYS "
            "and friends to enable this."
        )
        raise typer.Exit(1)
    if not yes:
        typer.confirm("Delete data older than the configured windows?", abort=True)

    async def _purge(stores: Any) -> dict[str, int]:
        result: dict[str, int] = await stores.retention.purge(
            lead_days=policy.lead_days,
            message_days=policy.message_days,
            research_days=policy.research_days,
            run_days=policy.run_days,
        )
        return result

    deleted = _with_stores(_purge)
    if not deleted:
        console.print("Nothing was old enough to delete.")
        return
    console.print(
        "[bold green]Purged.[/] "
        + ", ".join(f"{count} {table}" for table, count in deleted.items())
    )


@app.command()
def backup(
    destination: str = typer.Argument(..., help="Path to write the backup to."),
) -> None:
    """Write a consistent copy of the database (safe while Otto is running)."""
    import sqlite3
    from pathlib import Path as _Path

    settings = load_settings()
    source = settings.db_path
    if not source.exists():
        console.print(f"[yellow]No database at {source} yet.[/]")
        raise typer.Exit(1)
    target = _Path(destination).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    # sqlite3's online backup API is consistent under concurrent writers,
    # unlike copying the file.
    with sqlite3.connect(source) as src, sqlite3.connect(target) as dst:
        src.backup(dst)
    console.print(f"[bold green]Backed up[/] {source} → {target} ({target.stat().st_size:,} bytes)")


@app.command()
def version() -> None:
    """Print Otto's version."""
    try:
        release = importlib.metadata.version("otto-marketing")
    except importlib.metadata.PackageNotFoundError:
        release = "0.1.0 (uninstalled)"
    console.print(f"otto {release}")


if __name__ == "__main__":
    main()
