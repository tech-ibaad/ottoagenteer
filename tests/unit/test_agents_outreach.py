"""Unit tests for the outreach and research agents (no network)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from otto.agents.context import OttoContext
from otto.agents.outreach import email as email_mod
from otto.agents.outreach import lead_finder as lead_finder_mod
from otto.agents.outreach import twitter as twitter_mod
from otto.config.settings import Settings
from otto.core.approval import ApprovalDecision, ApprovalGate, ApprovalPolicy
from otto.core.events import EventBus
from otto.core.types import Channel, Lead, MessageStatus, OutreachMessage, Suppression
from otto.memory.db import Database
from otto.memory.store import MemoryStores


class FakeComposio:
    """Duck-typed ComposioMCP recording call_tool invocations."""

    name = "composio"

    def __init__(self, response: str = "ok") -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.response = response

    async def call_tool(self, group: str, tool: str, arguments: dict[str, Any]) -> str:
        self.calls.append((group, tool, arguments))
        return self.response


class Ctx:
    """Minimal RunContextWrapper stand-in: tools only touch .context."""

    def __init__(self, context: OttoContext) -> None:
        self.context = context


async def make_context(
    tmp_path: Path, policy: ApprovalPolicy = ApprovalPolicy.AUTO_APPROVE
) -> tuple[OttoContext, FakeComposio, Database]:
    settings = Settings(data_dir=tmp_path)
    db = Database(tmp_path / "t.db")
    await db.connect()
    stores = MemoryStores(db)
    bus = EventBus()
    approval = ApprovalGate(bus, policy=policy)
    fake = FakeComposio()
    context = OttoContext(
        settings=settings,
        bus=bus,
        approval=approval,
        stores=stores,
        integrations={"composio": fake},  # type: ignore[dict-item]
    )
    return context, fake, db


async def wait_for_request(context: OttoContext) -> str:
    """Wait until a tool has reached the approval gate; return its request id.

    The send tools do several awaits (load message, suppression lookup) before
    asking, so a single event-loop tick is not enough.
    """
    for _ in range(200):
        if context.approval.pending_ids:
            return context.approval.pending_ids[0]
        await asyncio.sleep(0.01)
    raise AssertionError("no approval request was raised")


async def make_lead(context: OttoContext) -> Lead:
    lead = Lead(full_name="Test Person", source="test")
    await context.stores.leads.upsert(lead)
    return lead


@pytest.fixture
async def ctx_env(tmp_path: Path):
    context, fake, db = await make_context(tmp_path)
    yield Ctx(context), fake, context
    await db.close()


async def test_save_lead_dedupes_by_email(ctx_env) -> None:
    ctx, _, context = ctx_env
    first = await lead_finder_mod._save_lead(
        ctx, "Ada Lovelace", "web", "notes", email="ada@example.com"
    )
    assert first.startswith("Saved lead ")
    second = await lead_finder_mod._save_lead(
        ctx, "Ada L.", "web", "again", email="ada@example.com"
    )
    assert "already exists" in second
    leads = await context.stores.leads.list()
    assert len(leads) == 1


async def test_send_email_happy_path(ctx_env) -> None:
    ctx, fake, context = ctx_env
    lead = await make_lead(context)
    message = OutreachMessage(
        lead_id=lead.id, channel=Channel.EMAIL, subject="Hi", body="Hello there"
    )
    await context.stores.messages.upsert(message)

    result = await email_mod._send_email(ctx, message.id, "person@example.com")
    assert "sent to person@example.com" in result

    (group, tool, arguments) = fake.calls[0]
    assert (group, tool) == ("email", "GMAIL_SEND_EMAIL")
    assert arguments["recipient_email"] == "person@example.com"
    assert arguments["subject"] == "Hi"
    # The opt-out line is appended before review, so it cannot be dropped after.
    assert arguments["body"].startswith("Hello there")
    assert "unsubscribe" in arguments["body"].lower()
    stored = await context.stores.messages.get(message.id)
    assert stored is not None
    assert stored.status is MessageStatus.SENT
    assert stored.sent_at is not None


async def test_send_email_denied_marks_rejected(tmp_path: Path) -> None:
    context, fake, db = await make_context(tmp_path, policy=ApprovalPolicy.DENY_ALL)
    try:
        ctx = Ctx(context)
        lead = await make_lead(context)
        message = OutreachMessage(
            lead_id=lead.id, channel=Channel.EMAIL, subject="Hi", body="Hello"
        )
        await context.stores.messages.upsert(message)

        result = await email_mod._send_email(ctx, message.id, "person@example.com")
        assert "denied" in result.lower()
        assert fake.calls == []
        stored = await context.stores.messages.get(message.id)
        assert stored is not None
        assert stored.status is MessageStatus.REJECTED
    finally:
        await db.close()


async def test_twitter_draft_length_guard(ctx_env) -> None:
    ctx, _, context = ctx_env
    lead = await make_lead(context)
    too_long = "x" * 281
    result = await twitter_mod._draft_message(ctx, lead.id, too_long)
    assert "281" in result and "limit is 280" in result

    ok = await twitter_mod._draft_message(ctx, lead.id, "short tweet")
    assert "Draft saved" in ok


async def test_build_wiring(tmp_path: Path) -> None:
    context, _, db = await make_context(tmp_path)
    try:
        agents: dict[str, Any] = {}
        runtime = SimpleNamespace(
            context=context,
            settings=context.settings,
            agent=lambda name: agents[name],
        )
        from otto.agents import research as research_mod
        from otto.agents.outreach import (
            lead_enricher as lead_enricher_mod,
        )
        from otto.agents.outreach import (
            linkedin as linkedin_mod,
        )
        from otto.agents.outreach import (
            manager as manager_mod,
        )

        for mod, name in [
            (lead_finder_mod, "lead_finder"),
            (lead_enricher_mod, "lead_enricher"),
            (email_mod, "email_outreach"),
            (linkedin_mod, "linkedin_outreach"),
            (twitter_mod, "twitter_outreach"),
            (research_mod, "idea_research"),
        ]:
            otto_agent = mod.build(runtime)
            assert otto_agent.name == name
            assert otto_agent.agent.name == name
            agents[name] = otto_agent

        manager = manager_mod.build(runtime)
        assert manager.name == "outreach_manager"
        tool_names = {t.name for t in manager.agent.tools}
        assert "outreach_status" in tool_names
        children = set(agents) - {"idea_research"}
        assert {f"call_{n}" for n in children} <= tool_names
        assert "call_idea_research" not in tool_names
    finally:
        await db.close()


# -- do-not-contact list ------------------------------------------------------


async def test_send_email_refuses_a_suppressed_recipient(ctx_env) -> None:
    """The suppression list outranks anything the model was told to do."""
    ctx, fake, context = ctx_env
    lead = await make_lead(context)
    message = OutreachMessage(
        lead_id=lead.id, channel=Channel.EMAIL, subject="Hi", body="Hello"
    )
    await context.stores.messages.upsert(message)
    await context.stores.suppressions.add(
        Suppression(target="Person@Example.com", channel="email", reason="unsubscribed")
    )

    result = await email_mod._send_email(ctx, message.id, "person@example.com")

    assert "do-not-contact" in result
    assert "unsubscribed" in result
    assert fake.calls == []  # nothing reached the provider
    stored = await context.stores.messages.get(message.id)
    assert stored is not None
    assert stored.status is MessageStatus.REJECTED


async def test_draft_refuses_a_suppressed_lead(ctx_env) -> None:
    ctx, _, context = ctx_env
    lead = Lead(full_name="Opted Out", source="test", email="stop@example.com")
    await context.stores.leads.upsert(lead)
    await context.stores.suppressions.add(
        Suppression(target="stop@example.com", reason="asked us to stop")
    )

    result = await email_mod._draft_message(ctx, lead.id, "Subject", "Body")

    assert "do-not-contact" in result
    assert await context.stores.messages.list_for_lead(lead.id) == []


async def test_wildcard_suppression_covers_every_channel(ctx_env) -> None:
    ctx, _, context = ctx_env
    lead = Lead(full_name="No Contact", source="test", twitter_handle="@nope")
    await context.stores.leads.upsert(lead)
    await context.stores.suppressions.add(Suppression(target="@nope", reason="blocked us"))

    result = await twitter_mod._draft_message(ctx, lead.id, "hello there")
    assert "do-not-contact" in result


async def test_draft_rejects_an_unknown_lead(ctx_env) -> None:
    ctx, _, _context = ctx_env
    result = await email_mod._draft_message(ctx, "no-such-lead", "Subject", "Body")
    assert "No lead found" in result


async def test_suppress_and_unsuppress_tools(ctx_env) -> None:
    from otto.agents.outreach import manager as manager_mod

    ctx, _, context = ctx_env
    added = await manager_mod._suppress_contact(ctx, "spam@example.com", "bounced", "email")
    assert "will not be contacted" in added
    assert await context.stores.suppressions.find("spam@example.com", "email") is not None

    listed = await manager_mod._list_suppressions(ctx)
    assert "spam@example.com" in listed

    removed = await manager_mod._unsuppress_contact(ctx, "spam@example.com", "email")
    assert "Removed" in removed
    assert await context.stores.suppressions.find("spam@example.com", "email") is None

    assert "Unknown channel" in await manager_mod._suppress_contact(ctx, "x@y.co", "r", "carrier")


# -- approval payload binding -------------------------------------------------


async def test_reviewer_edits_are_what_get_sent(tmp_path: Path) -> None:
    """An edited subject/body must reach Gmail, and be stored as sent."""
    context, fake, db = await make_context(tmp_path, policy=ApprovalPolicy.ALWAYS_ASK)
    try:
        ctx = Ctx(context)
        lead = await make_lead(context)
        message = OutreachMessage(
            lead_id=lead.id, channel=Channel.EMAIL, subject="Draft subject", body="Draft body"
        )
        await context.stores.messages.upsert(message)

        send = asyncio.create_task(email_mod._send_email(ctx, message.id, "person@example.com"))
        request_id = await wait_for_request(context)
        context.approval.resolve(
            request_id,
            ApprovalDecision.APPROVED,
            "tightened the copy",
            {"subject": "Edited subject", "body": "Edited body"},
        )
        result = await asyncio.wait_for(send, timeout=5)

        assert "reviewer edited" in result
        (group, tool, arguments) = fake.calls[0]
        assert (group, tool) == ("email", "GMAIL_SEND_EMAIL")
        assert arguments == {
            "recipient_email": "person@example.com",
            "subject": "Edited subject",
            "body": "Edited body",
        }
        stored = await context.stores.messages.get(message.id)
        assert stored is not None
        assert stored.subject == "Edited subject"
        assert stored.status is MessageStatus.SENT
    finally:
        await db.close()


async def test_tweet_edit_over_the_limit_is_not_posted(tmp_path: Path) -> None:
    context, fake, db = await make_context(tmp_path, policy=ApprovalPolicy.ALWAYS_ASK)
    try:
        ctx = Ctx(context)
        lead = await make_lead(context)
        message = OutreachMessage(lead_id=lead.id, channel=Channel.TWITTER, body="short")
        await context.stores.messages.upsert(message)

        post = asyncio.create_task(twitter_mod._post_tweet(ctx, message.id))
        context.approval.resolve(
            await wait_for_request(context),
            ApprovalDecision.APPROVED,
            "",
            {"text": "y" * 281},
        )
        result = await asyncio.wait_for(post, timeout=5)

        assert "over the" in result
        assert fake.calls == []
    finally:
        await db.close()


async def test_send_email_reports_an_approval_timeout(tmp_path: Path) -> None:
    context, fake, db = await make_context(tmp_path, policy=ApprovalPolicy.ALWAYS_ASK)
    context.approval._timeout = 0.05  # noqa: SLF001 - exercising the timeout path
    try:
        ctx = Ctx(context)
        lead = await make_lead(context)
        message = OutreachMessage(lead_id=lead.id, channel=Channel.EMAIL, subject="s", body="b")
        await context.stores.messages.upsert(message)

        result = await asyncio.wait_for(
            email_mod._send_email(ctx, message.id, "person@example.com"), timeout=5
        )

        assert "no reviewer decision" in result
        assert fake.calls == []
        stored = await context.stores.messages.get(message.id)
        assert stored is not None
        assert stored.status is MessageStatus.FAILED
    finally:
        await db.close()
