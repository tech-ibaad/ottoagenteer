"""The Otto runtime: constructs and owns every subsystem.

Lifecycle::

    runtime = await Runtime.create(settings)   # wire everything
    await runtime.ensure_authenticated()        # may raise AuthenticationError
    result = await runtime.run_goal("...")      # streams events to runtime.bus
    await runtime.aclose()

The TUI (and the headless CLI path) only ever talk to this object.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Self

import structlog
from agents import SQLiteSession

from otto.agents.base import DEFAULT_MAX_TURNS, OttoAgent, run_streamed_to_bus
from otto.agents.context import OttoContext
from otto.auth.base import AuthMethod, Credentials
from otto.auth.openai_login import OpenAIAuth
from otto.auth.store import CredentialStore
from otto.config.settings import Settings
from otto.core.approval import ApprovalGate, ApprovalRecord
from otto.core.budget import BudgetGuard
from otto.core.errors import BudgetExceededError, OttoError, PluginError
from otto.core.events import EventBus, EventKind
from otto.core.instance import InstanceLock
from otto.core.logging import setup_logging
from otto.core.types import RunRecord, RunStatus, VideoStatus
from otto.integrations.base import Integration
from otto.memory.db import Database
from otto.memory.store import MemoryStores
from otto.plugins.registry import PluginRegistry

logger = structlog.get_logger("otto.runtime")

#: Phrases in an agent's final answer that mean the step actually went out.
#: Deliberately conservative — an ambiguous answer counts as NOT sent, so a
#: step is retried tomorrow rather than silently skipped.
_SENT_MARKERS = ("sent to", "published", "posted", "was sent")
_NOT_SENT_MARKERS = (
    "denied",
    "not sent",
    "do-not-contact",
    "limit reached",
    "nothing was sent",
    "nothing was posted",
    "too soon",
    "failed",
    "could not",
)


def _looks_sent(answer: str) -> bool:
    """Whether an agent's summary describes a completed send."""
    lowered = answer.lower()
    if any(marker in lowered for marker in _NOT_SENT_MARKERS):
        return False
    return any(marker in lowered for marker in _SENT_MARKERS)

MANAGER_AGENT = "manager"

#: Event-loop turns given to tools waiting on a cancelled approval at
#: shutdown, so their audit rows land before the database closes.
_SHUTDOWN_SETTLE_TURNS = 6


@dataclass(frozen=True, slots=True)
class HealthReport:
    """One subsystem's readiness, as shown by ``otto doctor`` and the TUI."""

    name: str
    kind: str  # "auth" | "integration" | "agent" | "storage"
    ok: bool
    detail: str = ""

    @property
    def symbol(self) -> str:
        return "✔" if self.ok else "✘"


class Runtime:
    def __init__(
        self,
        settings: Settings,
        *,
        bus: EventBus,
        db: Database,
        stores: MemoryStores,
        approval: ApprovalGate,
        registry: PluginRegistry,
    ) -> None:
        self.settings = settings
        self.bus = bus
        self.db = db
        self.stores = stores
        self.approval = approval
        self.registry = registry
        self.integrations: dict[str, Integration] = {}
        self.agents: dict[str, OttoAgent] = {}
        self.disabled_integrations: dict[str, str] = {}
        self._lock: InstanceLock | None = None
        self.budget = BudgetGuard(settings)
        self.credential_store = CredentialStore(settings.data_dir / "credentials.json")
        self.auth = OpenAIAuth(settings, self.credential_store)
        self.credentials: Credentials | None = None
        self.context = OttoContext(
            settings=settings,
            bus=bus,
            approval=approval,
            stores=stores,
            integrations=self.integrations,
        )

    # -- construction ---------------------------------------------------------

    @classmethod
    async def create(cls, settings: Settings, *, console_logging: bool = False) -> Self:
        setup_logging(
            level=settings.log_level,
            log_file=settings.log_file,
            console=console_logging,
            max_bytes=settings.log_max_bytes,
            backup_count=settings.log_backup_count,
        )
        # Before touching the database: one Otto per data directory.
        lock = InstanceLock(settings.data_dir)
        lock.acquire()
        db = Database(settings.db_path)
        await db.connect()
        stores = MemoryStores(db)
        bus = EventBus()

        async def persist_approval(record: ApprovalRecord) -> None:
            await stores.approvals.add(record)

        approval = ApprovalGate(
            bus,
            policy=settings.approval.policy,
            timeout_seconds=settings.approval.timeout_seconds,
            auto_approve_actions=settings.approval.auto_approve_actions,
            on_record=persist_approval,
        )
        registry = PluginRegistry()
        # Imported lazily: builtin pulls in every agent/integration module.
        from otto.plugins.builtin import plugin_set

        registry.register(plugin_set())
        registry.discover()

        runtime = cls(
            settings, bus=bus, db=db, stores=stores, approval=approval, registry=registry
        )
        runtime._lock = lock
        try:
            await runtime._start_integrations()
            runtime._build_agents()
            await runtime._reconcile()
            await runtime._apply_retention()
        except BaseException:
            # Never leave a lock (or a half-started integration) behind if
            # construction fails.
            await runtime.aclose()
            raise
        logger.info(
            "runtime_ready",
            integrations=list(runtime.integrations),
            agents=list(runtime.agents),
        )
        return runtime

    async def _reconcile(self) -> None:
        """Clean up work a previous process left mid-flight.

        A crash strands rows: runs still marked RUNNING, and video jobs stuck
        in GENERATING_ASSETS/RENDERING that no process is driving any more.
        Nothing can resume them — the subprocess and the provider poll are
        gone — so they are marked failed with a reason rather than left to
        look active forever.
        """
        started_before = datetime.now(UTC)
        repaired: dict[str, int] = {}

        stale_runs = await self.stores.runs.stale_running(older_than=started_before)
        for run in stale_runs:
            run.status = RunStatus.FAILED
            run.error = "Otto exited before this run finished (recovered at startup)"
            run.finished_at = started_before
            await self.stores.runs.upsert(run)
        if stale_runs:
            repaired["runs"] = len(stale_runs)

        in_flight = (VideoStatus.GENERATING_ASSETS, VideoStatus.RENDERING)
        stranded = [job for status in in_flight for job in await self.stores.videos.list(
            status=status, limit=500
        )]
        for job in stranded:
            job.status = VideoStatus.FAILED
            job.error = (
                "Otto exited while this job was in progress; nothing was resumable. "
                "Re-run the request to start it again."
            )
            await self.stores.videos.upsert(job)
        if stranded:
            repaired["video_jobs"] = len(stranded)

        if repaired:
            logger.info("startup_reconciled", **repaired)
            self.bus.emit(
                EventKind.STATUS,
                "runtime",
                message="recovered interrupted work: "
                + ", ".join(f"{n} {name}" for name, n in repaired.items()),
            )

    async def _apply_retention(self) -> None:
        policy = self.settings.retention
        if not policy.purge_on_startup:
            return
        deleted = await self.stores.retention.purge(
            lead_days=policy.lead_days,
            message_days=policy.message_days,
            research_days=policy.research_days,
            run_days=policy.run_days,
        )
        if deleted:
            logger.info("retention_purged", **deleted)

    async def _start_integrations(self) -> None:
        for spec in self.registry.integration_specs:
            if not spec.enabled(self.settings):
                logger.info("integration_disabled", integration=spec.name)
                self.disabled_integrations[spec.name] = "not configured"
                continue
            integration = spec.build(self)
            await integration.start()
            self.integrations[spec.name] = integration

    def _build_agents(self) -> None:
        pending = {
            spec.name: spec
            for spec in self.registry.agent_specs
            if spec.enabled(self.settings)
        }
        # Children before managers: build a spec once everything it manages
        # (and that is enabled) is already built.
        while pending:
            progressed = False
            for name, spec in list(pending.items()):
                deps = [d for d in spec.manages if d in pending]
                if deps:
                    continue
                self.agents[name] = spec.build(self)
                del pending[name]
                progressed = True
            if not progressed:
                raise PluginError(
                    f"Agent dependency cycle or missing dependency among: {sorted(pending)}"
                )

    # -- accessors -------------------------------------------------------------

    def agent(self, name: str) -> OttoAgent:
        try:
            return self.agents[name]
        except KeyError:
            raise PluginError(f"Agent {name!r} is not built (disabled or unknown)") from None

    # -- auth -------------------------------------------------------------------

    async def ensure_authenticated(self) -> Credentials:
        """Resolve, validate lazily, and activate OpenAI credentials."""
        credentials = await self.auth.get_credentials()
        self.auth.activate(credentials)
        self.credentials = credentials
        logger.info("authenticated", **credentials.redacted())
        return credentials

    @property
    def is_authenticated(self) -> bool:
        return self.credentials is not None

    # -- health -----------------------------------------------------------------

    async def health(self) -> list[HealthReport]:
        """Probe every subsystem. Backs ``otto doctor`` and the TUI health pane."""
        reports = [
            HealthReport(
                name="database",
                kind="storage",
                ok=True,
                detail=str(self.settings.db_path),
            ),
            HealthReport(
                name="openai",
                kind="auth",
                ok=self.is_authenticated,
                detail=self._auth_detail(),
            ),
        ]
        for name, integration in sorted(self.integrations.items()):
            try:
                ok = await integration.health_check()
                detail = "ready" if ok else "started but not usable — check its configuration"
            except Exception as exc:  # noqa: BLE001 — a probe must never break the report
                ok, detail = False, f"health check raised: {exc}"
            reports.append(
                HealthReport(name=name, kind="integration", ok=ok, detail=detail)
            )
        for name, why in sorted(self.disabled_integrations.items()):
            reports.append(
                HealthReport(name=name, kind="integration", ok=False, detail=f"disabled ({why})")
            )
        reports.append(
            HealthReport(
                name="agents",
                kind="agent",
                ok=MANAGER_AGENT in self.agents,
                detail=f"{len(self.agents)} built: {', '.join(sorted(self.agents))}",
            )
        )
        # Compliance is reported as a subsystem because a missing opt-out is
        # a legal problem, not a preference.
        warnings = self.context.sending.compliance_warnings()
        reports.append(
            HealthReport(
                name="compliance",
                kind="policy",
                ok=not warnings,
                detail=" ".join(warnings)
                if warnings
                else (
                    f"opt-out appended to cold email; caps "
                    f"{self.settings.sending.max_per_day} per day"
                ),
            )
        )
        budget = self.settings.budget
        limits = [
            f"{budget.max_tokens_per_run:,} tokens/run" if budget.max_tokens_per_run else "",
            f"${budget.max_cost_per_run_usd:.2f}/run" if budget.max_cost_per_run_usd else "",
            f"${budget.max_cost_per_day_usd:.2f}/day" if budget.max_cost_per_day_usd else "",
        ]
        active = [limit for limit in limits if limit]
        reports.append(
            HealthReport(
                name="budget",
                kind="policy",
                ok=True,
                detail=", ".join(active)
                if active
                else "no spend ceilings set (OTTO_BUDGET__*) — runs are unbounded",
            )
        )
        return reports

    def _auth_detail(self) -> str:
        if self.credentials is None:
            return (
                "no credentials — run 'otto auth login' (API key) or "
                "'otto auth login --codex' (ChatGPT)"
            )
        if self.credentials.method is AuthMethod.OAUTH:
            account = self.credentials.extra.get("email") or self.credentials.extra.get(
                "account_id", "unknown account"
            )
            plan = self.credentials.extra.get("plan")
            return (
                f"ChatGPT sign-in as {account}"
                + (f" ({plan} plan)" if plan else "")
                + f", via {self.settings.auth.codex_base_url}, tracing disabled"
            )
        source = self.credentials.extra.get("source", "unknown source")
        return f"API key from {source}, model {self.settings.openai.default_model}"

    # -- running ------------------------------------------------------------------

    def open_session(self, session_id: str = "default") -> SQLiteSession:
        """Persistent conversation memory, one SQLite file for all sessions."""
        return SQLiteSession(session_id, str(self.settings.data_dir / "sessions.db"))

    async def run_goal(
        self,
        goal: str,
        *,
        session_id: str = "default",
        max_turns: int = DEFAULT_MAX_TURNS,
    ) -> str:
        """Hand a goal to the ManagerAgent; returns its final answer.

        Model usage for the run is recorded in the ``runs`` ledger whether it
        succeeds or fails, so spend is auditable after the fact.
        """
        manager = self.agent(MANAGER_AGENT)
        session = self.open_session(session_id)

        # Refuse to start if today is already over budget.
        guard = BudgetGuard(self.settings)
        self.budget = guard
        midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        await guard.check_daily(await self.stores.runs.cost_since(midnight))

        record = RunRecord(goal=goal, session_id=session_id)
        await self._save_run(record)

        def enforce_budget(streaming: object) -> None:
            usage = getattr(getattr(streaming, "context_wrapper", None), "usage", None)
            if usage is None:
                return
            guard.record(
                input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
                output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
            )
            guard.check()

        try:
            result = await run_streamed_to_bus(
                manager,
                goal,
                self.context,
                session=session,
                max_turns=max_turns or self.settings.budget.max_turns,
                on_progress=enforce_budget,
            )
        except BaseException as exc:
            record.status = RunStatus.FAILED
            record.error = str(exc)[:2000]
            record.finished_at = datetime.now(UTC)
            # Usage up to the abort still counts — a budget stop is not free.
            record.input_tokens = guard.usage.input_tokens
            record.output_tokens = guard.usage.output_tokens
            record.cost_usd = guard.cost_usd
            await self._save_run(record)
            raise
        self._apply_usage(record, result)
        record.status = RunStatus.COMPLETED
        record.finished_at = datetime.now(UTC)
        await self._save_run(record)
        output = result.final_output
        return output if isinstance(output, str) else str(output)

    def _apply_usage(self, record: RunRecord, result: object) -> None:
        """Copy token usage off the SDK result, tolerating SDK shape changes."""
        usage = getattr(getattr(result, "context_wrapper", None), "usage", None)
        if usage is None:
            return
        record.requests = int(getattr(usage, "requests", 0) or 0)
        record.input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
        record.output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
        record.cost_usd = self.settings.openai.estimate_cost(
            record.input_tokens, record.output_tokens
        )

    async def _save_run(self, record: RunRecord) -> None:
        try:
            await self.stores.runs.upsert(record)
        except Exception:  # noqa: BLE001 — accounting must not break a run
            logger.warning("run_ledger_write_failed", run_id=record.id)

    # -- campaigns ------------------------------------------------------------------

    async def tick(self, *, limit: int = 10, session_id: str = "campaigns") -> list[str]:
        """Run whatever campaign steps are due, one goal per step.

        This is the follow-up loop. It changes nothing about the safety model:
        each step is drafted by the outreach agent and still passes the
        approval gate, the do-not-contact list, and the rate limits. Call it
        from ``otto tick`` on a schedule, or from the TUI.
        """
        from otto.workflows.campaigns import CampaignScheduler

        scheduler = CampaignScheduler(self.stores, self.bus)
        outcomes: list[str] = []
        for due in await scheduler.due(limit=limit):
            self.bus.emit(
                EventKind.STATUS,
                "campaigns",
                message=(
                    f"{due.campaign.name}: step {due.step.step_number} "
                    f"for {due.lead.full_name}"
                ),
            )
            try:
                answer = await self.run_goal(due.as_task(), session_id=session_id)
            except OttoError as exc:
                # A budget stop or an integration failure parks the lead for a
                # day rather than losing it.
                await scheduler.record_outcome(due, sent=False, detail=str(exc))
                outcomes.append(f"{due.lead.full_name}: not sent — {exc}")
                if isinstance(exc, BudgetExceededError):
                    break  # no point starting the next step
                continue
            sent = _looks_sent(answer)
            await scheduler.record_outcome(due, sent=sent, detail=answer)
            outcomes.append(
                f"{due.lead.full_name}: {'sent' if sent else 'not sent'} — {answer[:160]}"
            )
        return outcomes

    # -- shutdown --------------------------------------------------------------------

    async def aclose(self) -> None:
        # Fail pending approvals closed first: a reviewer who is gone can never
        # answer, and the awaiting tool coroutine would hang forever.
        cancelled = self.approval.cancel_pending("Otto shut down before a decision was made")
        if cancelled:
            self.bus.emit(
                EventKind.STATUS, "runtime", message=f"cancelled {cancelled} pending approval(s)"
            )
            # Let the waiting tools observe the denial and write their audit
            # rows while the database is still open. Each needs a few turns:
            # resume, record, persist.
            for _ in range(_SHUTDOWN_SETTLE_TURNS):
                await asyncio.sleep(0)
        for name, integration in self.integrations.items():
            try:
                await integration.aclose()
            except Exception:  # noqa: BLE001 — shutdown must not raise
                logger.warning("integration_close_failed", integration=name, exc_info=True)
        self.integrations.clear()
        await self.db.close()
        if self._lock is not None:
            self._lock.release()
            self._lock = None
