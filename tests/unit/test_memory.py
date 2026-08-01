"""Tests for otto.memory (db migrations + stores)."""

from __future__ import annotations

import aiosqlite
import pytest

from otto.core.approval import (
    ApprovalDecision,
    ApprovalRecord,
    ApprovalRequest,
)
from otto.core.errors import MemoryError_
from otto.core.types import (
    Channel,
    Lead,
    LeadStatus,
    MessageStatus,
    OutreachMessage,
    ResearchFinding,
    RunRecord,
    RunStatus,
    SpendRecord,
    Suppression,
    VideoJob,
    VideoKind,
    VideoStatus,
    utcnow,
)
from otto.memory.db import MIGRATIONS, Database
from otto.memory.store import MemoryStores


def _lead(**overrides) -> Lead:
    defaults = {"full_name": "Ada Lovelace", "source": "test", "email": "ada@example.com"}
    return Lead(**{**defaults, **overrides})


async def test_migrations_idempotent(tmp_path):
    path = tmp_path / "otto.db"
    latest = len(MIGRATIONS)
    async with Database(path) as first:
        cursor = await first.connection.execute("PRAGMA user_version")
        assert (await cursor.fetchone())[0] == latest
    # Reconnecting to the same file re-runs _migrate without error.
    async with Database(path) as second:
        cursor = await second.connection.execute("PRAGMA user_version")
        assert (await cursor.fetchone())[0] == latest
        cursor = await second.connection.execute("SELECT COUNT(*) FROM leads")
        assert (await cursor.fetchone())[0] == 0


async def test_migrations_upgrade_an_existing_v1_database(tmp_path):
    """An older database gains only the migrations it is missing."""
    path = tmp_path / "otto.db"
    async with Database(path) as db:
        await db.connection.execute("PRAGMA user_version = 1")
        await db.connection.commit()
        for table in ("suppressions", "runs", "spend", "sends", "campaign_steps", "enrolments"):
            await db.connection.execute(f"DROP TABLE {table}")
        await db.connection.commit()
    async with Database(path) as upgraded:
        cursor = await upgraded.connection.execute("PRAGMA user_version")
        assert (await cursor.fetchone())[0] == len(MIGRATIONS)
        cursor = await upgraded.connection.execute("SELECT COUNT(*) FROM suppressions")
        assert (await cursor.fetchone())[0] == 0


async def test_lead_store_crud(stores: MemoryStores):
    lead = _lead()
    await stores.leads.upsert(lead)

    got = await stores.leads.get(lead.id)
    assert got is not None
    assert got.full_name == "Ada Lovelace"

    assert (await stores.leads.find_by_email("ada@example.com")).id == lead.id
    assert await stores.leads.find_by_email("nobody@example.com") is None
    assert await stores.leads.get("missing") is None

    # Update through upsert (same id).
    lead.status = LeadStatus.ENRICHED
    await stores.leads.upsert(lead)
    assert (await stores.leads.get(lead.id)).status is LeadStatus.ENRICHED

    other = _lead(full_name="Grace Hopper", email="grace@example.com", status=LeadStatus.NEW)
    await stores.leads.upsert(other)

    enriched = await stores.leads.list(status=LeadStatus.ENRICHED)
    assert [lead_.id for lead_ in enriched] == [lead.id]
    assert len(await stores.leads.list()) == 2
    assert await stores.leads.count() == 2


async def test_lead_unique_email_index(stores: MemoryStores):
    """Two distinct leads with the same email: the second upsert violates the
    unique partial index idx_leads_email and raises IntegrityError.

    This documents current behavior — LeadStore does not dedupe by email
    itself, nor wrap the sqlite error in MemoryError_.
    """
    await stores.leads.upsert(_lead())
    duplicate = _lead(full_name="Ada Clone")  # new id, same email
    with pytest.raises(aiosqlite.IntegrityError):
        await stores.leads.upsert(duplicate)


async def test_message_store(stores: MemoryStores):
    lead = await stores.leads.upsert(_lead())
    m1 = OutreachMessage(lead_id=lead.id, channel=Channel.EMAIL, body="hi")
    m2 = OutreachMessage(
        lead_id=lead.id, channel=Channel.LINKEDIN, body="hello", status=MessageStatus.SENT
    )
    await stores.messages.upsert(m1)
    await stores.messages.upsert(m2)

    assert (await stores.messages.get(m1.id)).body == "hi"
    for_lead = await stores.messages.list_for_lead(lead.id)
    assert {m.id for m in for_lead} == {m1.id, m2.id}

    drafts = await stores.messages.list_by_status(MessageStatus.DRAFT)
    assert [m.id for m in drafts] == [m1.id]

    m1.status = MessageStatus.SENT
    await stores.messages.upsert(m1)
    assert await stores.messages.list_by_status(MessageStatus.DRAFT) == []
    assert len(await stores.messages.list_by_status(MessageStatus.SENT)) == 2


async def test_video_store(stores: MemoryStores):
    job = VideoJob(kind=VideoKind.FACELESS, title="Demo")
    await stores.videos.upsert(job)
    assert (await stores.videos.get(job.id)).title == "Demo"

    job.status = VideoStatus.READY
    await stores.videos.upsert(job)
    ready = await stores.videos.list(status=VideoStatus.READY)
    assert [j.id for j in ready] == [job.id]
    assert await stores.videos.list(status=VideoStatus.FAILED) == []
    assert len(await stores.videos.list()) == 1


async def test_research_store_search(stores: MemoryStores):
    a = ResearchFinding(topic="AI marketing trends", summary="s1")
    b = ResearchFinding(topic="Cold outreach benchmarks", summary="s2")
    await stores.research.add(a)
    await stores.research.add(b)

    hits = await stores.research.search("marketing")
    assert [f.id for f in hits] == [a.id]
    assert await stores.research.search("nonexistent") == []


async def test_kv_store(stores: MemoryStores):
    assert await stores.kv.get("session") is None
    await stores.kv.set("session", "abc")
    assert await stores.kv.get("session") == "abc"
    await stores.kv.set("session", "def")  # overwrite
    assert await stores.kv.get("session") == "def"
    await stores.kv.delete("session")
    assert await stores.kv.get("session") is None


async def test_approval_audit_store(stores: MemoryStores, db: Database):
    request = ApprovalRequest(
        action="email.send",
        summary="Send email",
        detail={"to": "x@example.com"},
        requested_by="email_outreach",
    )
    record = ApprovalRecord(request=request, decision=ApprovalDecision.APPROVED, reason="ok")
    await stores.approvals.add(record)

    cursor = await db.connection.execute(
        "SELECT action, decision, requested_by, data FROM approval_audit WHERE id = ?",
        (request.id,),
    )
    row = await cursor.fetchone()
    assert row is not None
    assert row["action"] == "email.send"
    assert row["decision"] == "approved"
    assert row["requested_by"] == "email_outreach"
    assert "Send email" in row["data"]


# -- suppressions -------------------------------------------------------------


async def test_suppression_normalises_and_matches_channel(stores: MemoryStores):
    await stores.suppressions.add(
        Suppression(target="  Person@Example.COM ", channel="email", reason="unsubscribed")
    )
    hit = await stores.suppressions.find("person@example.com", "email")
    assert hit is not None
    assert hit.reason == "unsubscribed"
    # A different channel is not covered by a channel-specific entry.
    assert await stores.suppressions.find("person@example.com", "linkedin") is None


async def test_wildcard_suppression_matches_any_channel(stores: MemoryStores):
    await stores.suppressions.add(Suppression(target="@nope", reason="blocked"))
    for channel in ("email", "linkedin", "twitter"):
        assert await stores.suppressions.find("@nope", channel) is not None


async def test_suppression_remove_and_list(stores: MemoryStores):
    await stores.suppressions.add(Suppression(target="a@b.co", channel="email"))
    assert len(await stores.suppressions.list()) == 1
    assert await stores.suppressions.remove("A@B.co", "email") is True
    assert await stores.suppressions.remove("a@b.co", "email") is False
    assert await stores.suppressions.list() == []


# -- approval audit -----------------------------------------------------------


async def test_approval_audit_round_trip(stores: MemoryStores):
    """The audit trail must be readable, not just writable — the TUI reads it."""
    request = ApprovalRequest(
        action="email.send",
        summary="Send to jane",
        detail={"recipient_email": "jane@example.com"},
        requested_by="email_outreach",
    )
    await stores.approvals.add(
        ApprovalRecord(
            request=request,
            decision=ApprovalDecision.APPROVED,
            reason="looks good",
            edits={"subject": "tightened"},
        )
    )
    (entry,) = await stores.approvals.list()
    assert entry.action == "email.send"
    assert entry.decision == "approved"
    assert entry.requested_by == "email_outreach"
    assert entry.summary == "Send to jane"
    assert entry.detail == {"recipient_email": "jane@example.com"}
    assert entry.edited is True
    assert await stores.approvals.count() == 1


# -- runs and spend ledgers ---------------------------------------------------


async def test_run_ledger_records_usage_and_totals(stores: MemoryStores):
    run = RunRecord(goal="find leads", session_id="s1")
    await stores.runs.upsert(run)
    run.status = RunStatus.COMPLETED
    run.input_tokens, run.output_tokens, run.cost_usd = 1000, 250, 0.0125
    run.finished_at = utcnow()
    await stores.runs.upsert(run)

    (stored,) = await stores.runs.list()
    assert stored.status is RunStatus.COMPLETED
    assert stored.total_tokens == 1250
    assert stored.cost_usd == pytest.approx(0.0125)

    totals = await stores.runs.totals()
    assert totals["runs"] == 1
    assert totals["input_tokens"] == 1000
    assert totals["cost_usd"] == pytest.approx(0.0125)


async def test_spend_ledger(stores: MemoryStores):
    await stores.spend.add(
        SpendRecord(service="elevenlabs", action="synthesize", units=420, unit="characters")
    )
    await stores.spend.add(
        SpendRecord(service="heygen", action="avatar_video", units=1, unit="videos")
    )
    records = await stores.spend.list()
    assert {r.service for r in records} == {"elevenlabs", "heygen"}
    assert await stores.spend.totals_by_service() == {"elevenlabs": 420.0, "heygen": 1.0}


# -- transactions -------------------------------------------------------------


async def test_failed_transaction_rolls_back(stores: MemoryStores):
    """A partial write must not be committed by someone else's commit."""
    with pytest.raises(RuntimeError):
        async with stores.db.transaction() as conn:
            await conn.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?)", ("half", "written")
            )
            raise RuntimeError("boom")
    assert await stores.kv.get("half") is None


async def test_message_without_a_lead_is_rejected(stores: MemoryStores):
    message = OutreachMessage(lead_id="ghost", channel=Channel.EMAIL, body="hi")
    with pytest.raises(MemoryError_):
        await stores.messages.upsert(message)
    assert await stores.messages.list() == []
