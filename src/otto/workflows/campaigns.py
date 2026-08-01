"""Campaign sequencing: the follow-up loop Otto was missing.

A campaign is an objective plus an ordered sequence of steps ("day 0 email,
day 3 bump, day 7 LinkedIn"). Leads are *enrolled*; each enrolment tracks how
far that lead has got and when the next step is due.

:class:`CampaignScheduler` is the part with no LLM in it. It answers "what is
due right now?", advances state, and stops a sequence when someone replies or
is suppressed. Drafting the actual message is the outreach agent's job — the
scheduler hands it a task and records the outcome, so the approval gate,
rate limits, and do-not-contact checks all still apply to every follow-up.

Nothing here sends anything on its own. ``otto tick`` (or the TUI) drives it,
which keeps the human in the loop exactly as a one-shot run does.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import structlog

from otto.core.errors import WorkflowError
from otto.core.events import EventBus, EventKind
from otto.core.types import (
    Campaign,
    CampaignStatus,
    CampaignStep,
    Channel,
    Enrolment,
    EnrolmentState,
    Lead,
    utcnow,
)
from otto.memory.store import MemoryStores

logger = structlog.get_logger("otto.workflows.campaigns")


@dataclass(frozen=True, slots=True)
class DueStep:
    """One piece of work the scheduler wants done now."""

    enrolment: Enrolment
    campaign: Campaign
    step: CampaignStep
    lead: Lead

    @property
    def channel(self) -> Channel:
        return self.step.channel

    def as_task(self) -> str:
        """The instruction handed to the outreach manager for this step."""
        return (
            f"Campaign {self.campaign.name!r} (objective: {self.campaign.objective}), "
            f"step {self.step.step_number} on {self.step.channel.value}.\n"
            f"Lead id: {self.lead.id} — {self.lead.full_name}"
            + (f" at {self.lead.company}" if self.lead.company else "")
            + (f", {self.lead.title}" if self.lead.title else "")
            + ".\n"
            f"What to write: {self.step.instruction}\n"
            f"Draft it, then send it through the normal approval flow. If the "
            f"send is refused (do-not-contact, rate limit, denial), report that "
            f"plainly and do not retry."
        )


class CampaignScheduler:
    """Creates campaigns, enrols leads, and hands out what is due."""

    def __init__(self, stores: MemoryStores, bus: EventBus) -> None:
        self._stores = stores
        self._bus = bus

    # -- authoring -------------------------------------------------------------

    async def create(
        self,
        *,
        name: str,
        objective: str,
        steps: list[tuple[int, Channel, float, str]],
        activate: bool = False,
    ) -> tuple[Campaign, list[CampaignStep]]:
        """Create a campaign and its sequence.

        ``steps`` are ``(step_number, channel, delay_days, instruction)``.
        """
        if not steps:
            raise WorkflowError("A campaign needs at least one step", workflow="campaigns")
        numbers = sorted(number for number, _, _, _ in steps)
        if numbers != list(range(1, len(steps) + 1)):
            raise WorkflowError(
                f"Step numbers must run 1..{len(steps)} with no gaps; got {numbers}",
                workflow="campaigns",
            )
        campaign = Campaign(
            name=name,
            objective=objective,
            channels=sorted({channel for _, channel, _, _ in steps}),
            status=CampaignStatus.ACTIVE if activate else CampaignStatus.PLANNING,
        )
        await self._stores.campaigns.upsert(campaign)
        built = [
            CampaignStep(
                campaign_id=campaign.id,
                step_number=number,
                channel=channel,
                delay_days=delay,
                instruction=instruction,
            )
            for number, channel, delay, instruction in sorted(steps, key=lambda s: s[0])
        ]
        await self._stores.steps.replace_all(campaign.id, built)
        logger.info("campaign_created", campaign_id=campaign.id, steps=len(built))
        return campaign, built

    async def set_status(self, campaign_id: str, status: CampaignStatus) -> Campaign:
        campaign = await self._require_campaign(campaign_id)
        campaign.status = status
        await self._stores.campaigns.upsert(campaign)
        logger.info("campaign_status", campaign_id=campaign_id, status=status.value)
        return campaign

    # -- enrolment -------------------------------------------------------------

    async def enrol(self, campaign_id: str, lead_id: str) -> Enrolment:
        """Add a lead to a campaign. Idempotent; the first step is due at once."""
        await self._require_campaign(campaign_id)
        existing = await self._stores.enrolments.get(campaign_id, lead_id)
        if existing is not None:
            return existing
        enrolment = Enrolment(campaign_id=campaign_id, lead_id=lead_id, due_at=None)
        await self._stores.enrolments.upsert(enrolment)
        logger.info("lead_enrolled", campaign_id=campaign_id, lead_id=lead_id)
        return enrolment

    async def stop(self, campaign_id: str, lead_id: str, reason: str) -> Enrolment | None:
        """Take a lead out of a sequence — a reply, an opt-out, a bad fit."""
        enrolment = await self._stores.enrolments.get(campaign_id, lead_id)
        if enrolment is None:
            return None
        enrolment.state = EnrolmentState.STOPPED
        enrolment.last_error = reason
        enrolment.due_at = None
        await self._stores.enrolments.upsert(enrolment)
        logger.info("enrolment_stopped", campaign_id=campaign_id, lead_id=lead_id, reason=reason)
        return enrolment

    async def stop_all_for_lead(self, lead_id: str, reason: str) -> int:
        """Stop this lead everywhere — what a reply or an opt-out should do."""
        stopped = 0
        for campaign in await self._stores.campaigns.list(limit=500):
            if await self.stop(campaign.id, lead_id, reason) is not None:
                stopped += 1
        return stopped

    # -- the loop --------------------------------------------------------------

    async def due(self, *, now: datetime | None = None, limit: int = 25) -> list[DueStep]:
        """Work that is ready: active enrolments in active campaigns.

        Skips (and quietly parks) enrolments whose campaign is paused, whose
        lead has vanished, or whose sequence has run out.
        """
        moment = now or utcnow()
        ready: list[DueStep] = []
        for enrolment in await self._stores.enrolments.due(now=moment, limit=limit * 3):
            campaign = await self._stores.campaigns.get(enrolment.campaign_id)
            if campaign is None or campaign.status is not CampaignStatus.ACTIVE:
                continue
            step = await self._stores.steps.get(
                enrolment.campaign_id, enrolment.current_step + 1
            )
            if step is None:
                await self._complete(enrolment)
                continue
            lead = await self._stores.leads.get(enrolment.lead_id)
            if lead is None:
                # The lead was erased (retention or a deletion request); the
                # enrolment must not keep pointing at a person who is gone.
                await self.stop(enrolment.campaign_id, enrolment.lead_id, "lead no longer exists")
                continue
            if await self._is_suppressed(lead, step.channel):
                await self.stop(
                    enrolment.campaign_id, enrolment.lead_id, "on the do-not-contact list"
                )
                continue
            ready.append(DueStep(enrolment=enrolment, campaign=campaign, step=step, lead=lead))
            if len(ready) >= limit:
                break
        return ready

    async def record_outcome(self, due: DueStep, *, sent: bool, detail: str = "") -> Enrolment:
        """Advance (or park) an enrolment after its step was attempted."""
        enrolment = due.enrolment
        if sent:
            enrolment.current_step = due.step.step_number
            enrolment.last_error = None
            following = await self._stores.steps.get(
                enrolment.campaign_id, enrolment.current_step + 1
            )
            if following is None:
                return await self._complete(enrolment)
            enrolment.due_at = utcnow() + timedelta(days=following.delay_days)
        else:
            # Not sent: hold this lead for a day rather than hammering a
            # limit or a reviewer who already said no.
            enrolment.last_error = detail[:500] or "step was not sent"
            enrolment.due_at = utcnow() + timedelta(days=1)
        await self._stores.enrolments.upsert(enrolment)
        self._bus.emit(
            EventKind.TASK_UPDATED,
            "campaigns",
            plan_id=enrolment.campaign_id,
            task_id=enrolment.id,
            state="done" if sent else "failed",
            result=detail[:200] if sent else None,
            error=None if sent else detail[:200],
        )
        return enrolment

    async def mark_replied(self, lead_id: str) -> int:
        """A reply ends the sequence — following up after one is the cardinal sin."""
        stopped = 0
        for campaign in await self._stores.campaigns.list(limit=500):
            enrolment = await self._stores.enrolments.get(campaign.id, lead_id)
            if enrolment is None or enrolment.state is not EnrolmentState.ACTIVE:
                continue
            enrolment.state = EnrolmentState.REPLIED
            enrolment.due_at = None
            await self._stores.enrolments.upsert(enrolment)
            stopped += 1
        if stopped:
            logger.info("enrolments_stopped_on_reply", lead_id=lead_id, count=stopped)
        return stopped

    async def summary(self, campaign_id: str) -> dict[str, object]:
        campaign = await self._require_campaign(campaign_id)
        steps = await self._stores.steps.list_for(campaign_id)
        return {
            "campaign_id": campaign.id,
            "name": campaign.name,
            "objective": campaign.objective,
            "status": campaign.status.value,
            "steps": [
                {
                    "step": step.step_number,
                    "channel": step.channel.value,
                    "delay_days": step.delay_days,
                    "instruction": step.instruction,
                }
                for step in steps
            ],
            "enrolments": await self._stores.enrolments.counts_by_state(campaign_id),
        }

    # -- internals -------------------------------------------------------------

    async def _complete(self, enrolment: Enrolment) -> Enrolment:
        enrolment.state = EnrolmentState.COMPLETED
        enrolment.due_at = None
        await self._stores.enrolments.upsert(enrolment)
        return enrolment

    async def _is_suppressed(self, lead: Lead, channel: Channel) -> bool:
        from otto.agents.outreach._tools import lead_target

        target = lead_target(lead, channel)
        if not target:
            return False
        return await self._stores.suppressions.find(target, channel.value) is not None

    async def _require_campaign(self, campaign_id: str) -> Campaign:
        campaign = await self._stores.campaigns.get(campaign_id)
        if campaign is None:
            raise WorkflowError(f"No campaign with id {campaign_id!r}", workflow="campaigns")
        return campaign


def next_due_description(enrolment: Enrolment, *, now: datetime | None = None) -> str:
    """Human phrasing for when a step runs, for CLI and TUI tables."""
    if enrolment.state is not EnrolmentState.ACTIVE:
        return enrolment.state.value
    if enrolment.due_at is None:
        return "now"
    delta = enrolment.due_at - (now or datetime.now(UTC))
    if delta.total_seconds() <= 0:
        return "now"
    days, seconds = delta.days, delta.seconds
    if days:
        return f"in {days}d"
    return f"in {seconds // 3600}h" if seconds >= 3600 else f"in {max(1, seconds // 60)}m"
