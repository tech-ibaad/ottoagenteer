"""Campaign sequencing: what is due, when, and what stops it."""

from __future__ import annotations

from datetime import timedelta

import pytest

from otto.core.errors import WorkflowError
from otto.core.events import EventBus
from otto.core.types import (
    CampaignStatus,
    Channel,
    EnrolmentState,
    Lead,
    Suppression,
    utcnow,
)
from otto.memory.store import MemoryStores
from otto.workflows.campaigns import CampaignScheduler, next_due_description

STEPS = [
    (1, Channel.EMAIL, 0.0, "short intro"),
    (2, Channel.EMAIL, 3.0, "bump the thread"),
    (3, Channel.LINKEDIN, 4.0, "connect"),
]


@pytest.fixture
def scheduler(stores: MemoryStores) -> CampaignScheduler:
    return CampaignScheduler(stores, EventBus())


async def _lead(stores: MemoryStores, name: str = "Ada L", email: str = "ada@acme.co") -> Lead:
    return await stores.leads.upsert(Lead(full_name=name, source="test", email=email))


async def test_create_requires_contiguous_steps(scheduler: CampaignScheduler):
    with pytest.raises(WorkflowError, match="at least one step"):
        await scheduler.create(name="c", objective="o", steps=[])
    with pytest.raises(WorkflowError, match="no gaps"):
        await scheduler.create(
            name="c",
            objective="o",
            steps=[(1, Channel.EMAIL, 0.0, "a"), (3, Channel.EMAIL, 1.0, "b")],
        )


async def test_create_records_channels_and_steps(scheduler, stores: MemoryStores):
    campaign, steps = await scheduler.create(
        name="Q3", objective="book demos", steps=STEPS, activate=True
    )
    assert campaign.status is CampaignStatus.ACTIVE
    assert campaign.channels == [Channel.EMAIL, Channel.LINKEDIN]
    assert [s.step_number for s in steps] == [1, 2, 3]
    assert len(await stores.steps.list_for(campaign.id)) == 3


async def test_enrol_is_idempotent(scheduler, stores: MemoryStores):
    campaign, _ = await scheduler.create(name="c", objective="o", steps=STEPS, activate=True)
    lead = await _lead(stores)
    first = await scheduler.enrol(campaign.id, lead.id)
    again = await scheduler.enrol(campaign.id, lead.id)
    assert first.id == again.id
    assert len(await stores.enrolments.list_for_campaign(campaign.id)) == 1


async def test_sequence_advances_with_the_configured_delay(scheduler, stores: MemoryStores):
    campaign, _ = await scheduler.create(name="c", objective="o", steps=STEPS, activate=True)
    lead = await _lead(stores)
    await scheduler.enrol(campaign.id, lead.id)

    (due,) = await scheduler.due()
    assert due.step.step_number == 1
    await scheduler.record_outcome(due, sent=True, detail="Email sent to ada@acme.co")

    assert await scheduler.due() == []  # step 2 waits three days
    later = utcnow() + timedelta(days=3, minutes=1)
    (second,) = await scheduler.due(now=later)
    assert second.step.step_number == 2
    assert "bump" in second.as_task()
    assert lead.id in second.as_task()


async def test_a_failed_step_is_parked_not_lost(scheduler, stores: MemoryStores):
    campaign, _ = await scheduler.create(name="c", objective="o", steps=STEPS, activate=True)
    lead = await _lead(stores)
    await scheduler.enrol(campaign.id, lead.id)
    (due,) = await scheduler.due()

    await scheduler.record_outcome(due, sent=False, detail="Hourly email limit reached")

    enrolment = await stores.enrolments.get(campaign.id, lead.id)
    assert enrolment is not None
    assert enrolment.current_step == 0  # not advanced
    assert enrolment.state is EnrolmentState.ACTIVE
    assert "limit" in (enrolment.last_error or "")
    assert await scheduler.due() == []
    assert len(await scheduler.due(now=utcnow() + timedelta(days=1, minutes=1))) == 1


async def test_completion_after_the_last_step(scheduler, stores: MemoryStores):
    campaign, _ = await scheduler.create(
        name="c", objective="o", steps=[(1, Channel.EMAIL, 0.0, "only step")], activate=True
    )
    lead = await _lead(stores)
    await scheduler.enrol(campaign.id, lead.id)
    (due,) = await scheduler.due()
    enrolment = await scheduler.record_outcome(due, sent=True, detail="sent to ada@acme.co")
    assert enrolment.state is EnrolmentState.COMPLETED
    assert await scheduler.due() == []


async def test_a_reply_stops_every_sequence(scheduler, stores: MemoryStores):
    """Following up after someone replied is the mistake this prevents."""
    first, _ = await scheduler.create(name="a", objective="o", steps=STEPS, activate=True)
    second, _ = await scheduler.create(name="b", objective="o", steps=STEPS, activate=True)
    lead = await _lead(stores)
    await scheduler.enrol(first.id, lead.id)
    await scheduler.enrol(second.id, lead.id)

    assert await scheduler.mark_replied(lead.id) == 2
    assert await scheduler.due() == []
    enrolment = await stores.enrolments.get(first.id, lead.id)
    assert enrolment is not None
    assert enrolment.state is EnrolmentState.REPLIED


async def test_suppression_removes_a_lead_from_the_sequence(scheduler, stores: MemoryStores):
    campaign, _ = await scheduler.create(name="c", objective="o", steps=STEPS, activate=True)
    lead = await _lead(stores)
    await scheduler.enrol(campaign.id, lead.id)
    await stores.suppressions.add(Suppression(target="ada@acme.co", reason="opted out"))

    assert await scheduler.due() == []
    enrolment = await stores.enrolments.get(campaign.id, lead.id)
    assert enrolment is not None
    assert enrolment.state is EnrolmentState.STOPPED
    assert "do-not-contact" in (enrolment.last_error or "")


async def test_paused_campaigns_produce_no_work(scheduler, stores: MemoryStores):
    campaign, _ = await scheduler.create(name="c", objective="o", steps=STEPS, activate=True)
    await scheduler.enrol(campaign.id, (await _lead(stores)).id)
    assert len(await scheduler.due()) == 1
    await scheduler.set_status(campaign.id, CampaignStatus.PAUSED)
    assert await scheduler.due() == []


async def test_an_erased_lead_stops_its_enrolment(scheduler, stores: MemoryStores):
    """A deletion request must not leave a sequence pointing at a ghost."""
    campaign, _ = await scheduler.create(name="c", objective="o", steps=STEPS, activate=True)
    lead = await _lead(stores)
    await scheduler.enrol(campaign.id, lead.id)
    await stores.retention.forget_lead(lead.id)

    assert await scheduler.due() == []
    assert await stores.enrolments.get(campaign.id, lead.id) is None


async def test_summary_counts_states(scheduler, stores: MemoryStores):
    campaign, _ = await scheduler.create(name="c", objective="o", steps=STEPS, activate=True)
    replied = await _lead(stores, "Replied", "r@acme.co")
    active = await _lead(stores, "Active", "a@acme.co")
    await scheduler.enrol(campaign.id, replied.id)
    await scheduler.enrol(campaign.id, active.id)
    await scheduler.mark_replied(replied.id)

    summary = await scheduler.summary(campaign.id)
    assert summary["name"] == "c"
    assert summary["enrolments"] == {"active": 1, "replied": 1}
    assert len(summary["steps"]) == 3  # type: ignore[arg-type]


def test_next_due_description(scheduler):
    from otto.core.types import Enrolment

    now = utcnow()
    assert next_due_description(Enrolment(campaign_id="c", lead_id="l"), now=now) == "now"
    soon = Enrolment(campaign_id="c", lead_id="l", due_at=now + timedelta(days=2))
    assert next_due_description(soon, now=now) == "in 2d"
    hours = Enrolment(campaign_id="c", lead_id="l", due_at=now + timedelta(hours=5))
    assert next_due_description(hours, now=now) == "in 5h"
    done = Enrolment(campaign_id="c", lead_id="l", state=EnrolmentState.REPLIED)
    assert next_due_description(done, now=now) == "replied"


# -- retention ----------------------------------------------------------------


async def test_forget_lead_erases_the_person(stores: MemoryStores):
    from otto.core.types import Channel as Ch
    from otto.core.types import OutreachMessage

    lead = await _lead(stores)
    await stores.messages.upsert(OutreachMessage(lead_id=lead.id, channel=Ch.EMAIL, body="hi"))

    removed = await stores.retention.forget_lead(lead.id)

    assert removed["leads"] == 1
    assert removed["messages"] == 1
    assert await stores.leads.get(lead.id) is None
    assert await stores.messages.list_for_lead(lead.id) == []


async def test_purge_respects_windows_and_spares_contacted_leads(stores: MemoryStores):
    from otto.core.types import Channel as Ch
    from otto.core.types import LeadStatus, OutreachMessage, ResearchFinding

    stale = Lead(full_name="Stale", source="t", email="stale@x.co")
    stale.updated_at = utcnow() - timedelta(days=400)
    await stores.leads.upsert(stale)
    # upsert() stamps updated_at, so age the row directly.
    async with stores.db.transaction() as conn:
        await conn.execute(
            "UPDATE leads SET updated_at = ? WHERE id = ?",
            ((utcnow() - timedelta(days=400)).isoformat(), stale.id),
        )

    contacted = Lead(
        full_name="Contacted", source="t", email="c@x.co", status=LeadStatus.CONTACTED
    )
    await stores.leads.upsert(contacted)
    await stores.messages.upsert(
        OutreachMessage(lead_id=contacted.id, channel=Ch.EMAIL, body="hi")
    )
    async with stores.db.transaction() as conn:
        await conn.execute(
            "UPDATE leads SET updated_at = ? WHERE id = ?",
            ((utcnow() - timedelta(days=400)).isoformat(), contacted.id),
        )

    finding = ResearchFinding(topic="old", summary="s")
    await stores.research.add(finding)

    deleted = await stores.retention.purge(lead_days=365, research_days=10_000)

    assert deleted.get("leads") == 1
    assert await stores.leads.get(stale.id) is None
    # A contacted lead is kept: their history is bound to messages and audit.
    assert await stores.leads.get(contacted.id) is not None
    assert "research_findings" not in deleted  # inside its window


async def test_purge_with_no_windows_deletes_nothing(stores: MemoryStores):
    await _lead(stores)
    assert await stores.retention.purge() == {}
    assert len(await stores.leads.list()) == 1
