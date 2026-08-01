"""Tests for otto.core.approval.ApprovalGate."""

from __future__ import annotations

import asyncio

import pytest

from otto.core.approval import (
    ApprovalDecision,
    ApprovalGate,
    ApprovalPolicy,
    ApprovalRecord,
)
from otto.core.errors import ApprovalDeniedError, ApprovalTimeoutError
from otto.core.events import EventBus, EventKind


def _require(gate: ApprovalGate):
    return gate.require(
        action="email.send",
        summary="Send intro email",
        detail={"to": "lead@example.com"},
        requested_by="email_outreach",
    )


async def _collect_events(bus: EventBus, n: int):
    events = []
    agen = bus.subscribe()
    try:
        for _ in range(n):
            events.append(await asyncio.wait_for(agen.__anext__(), timeout=5))
    finally:
        await agen.aclose()
    return events


async def test_always_ask_approved(bus: EventBus):
    gate = ApprovalGate(bus, policy=ApprovalPolicy.ALWAYS_ASK)
    collector = asyncio.create_task(_collect_events(bus, 2))
    await asyncio.sleep(0)

    task = asyncio.create_task(_require(gate))
    await asyncio.sleep(0)
    # require() is suspended: no result yet, and the request is pending.
    assert not task.done()
    assert len(gate.pending_ids) == 1
    request_id = gate.pending_ids[0]

    assert gate.resolve(request_id, ApprovalDecision.APPROVED, "looks good") is True
    record = await asyncio.wait_for(task, timeout=5)

    assert isinstance(record, ApprovalRecord)
    assert record.decision is ApprovalDecision.APPROVED
    assert record.reason == "looks good"
    assert gate.audit_log == [record]
    assert gate.pending_ids == []

    events = await asyncio.wait_for(collector, timeout=5)
    assert [e.kind for e in events] == [EventKind.APPROVAL_REQUESTED, EventKind.APPROVAL_RESOLVED]
    assert events[0].payload["request_id"] == request_id
    assert events[1].payload["decision"] == "approved"


async def test_always_ask_denied(bus: EventBus):
    gate = ApprovalGate(bus, policy=ApprovalPolicy.ALWAYS_ASK)
    task = asyncio.create_task(_require(gate))
    await asyncio.sleep(0)
    gate.resolve(gate.pending_ids[0], ApprovalDecision.DENIED, "too spammy")
    with pytest.raises(ApprovalDeniedError, match="too spammy"):
        await asyncio.wait_for(task, timeout=5)
    assert gate.audit_log[-1].decision is ApprovalDecision.DENIED


async def test_timeout(bus: EventBus):
    gate = ApprovalGate(bus, policy=ApprovalPolicy.ALWAYS_ASK, timeout_seconds=0.05)
    with pytest.raises(ApprovalTimeoutError):
        await asyncio.wait_for(_require(gate), timeout=5)
    assert gate.audit_log[-1].decision is ApprovalDecision.TIMED_OUT
    assert gate.pending_ids == []


async def test_auto_approve_policy(bus: EventBus):
    gate = ApprovalGate(bus, policy=ApprovalPolicy.AUTO_APPROVE)
    record = await asyncio.wait_for(_require(gate), timeout=5)
    assert record.decision is ApprovalDecision.APPROVED
    assert "auto-approved" in record.reason
    assert gate.audit_log == [record]


async def test_deny_all_policy(bus: EventBus):
    gate = ApprovalGate(bus, policy=ApprovalPolicy.DENY_ALL)
    with pytest.raises(ApprovalDeniedError):
        await asyncio.wait_for(_require(gate), timeout=5)
    assert gate.audit_log[-1].decision is ApprovalDecision.DENIED


async def test_resolve_unknown_id(bus: EventBus):
    gate = ApprovalGate(bus)
    assert gate.resolve("no-such-id", ApprovalDecision.APPROVED) is False


async def test_on_record_callback(bus: EventBus):
    seen: list[ApprovalRecord] = []

    async def on_record(record: ApprovalRecord) -> None:
        seen.append(record)

    gate = ApprovalGate(bus, policy=ApprovalPolicy.AUTO_APPROVE, on_record=on_record)
    record = await asyncio.wait_for(_require(gate), timeout=5)
    assert seen == [record]


async def test_raising_on_record_does_not_break_require(bus: EventBus):
    async def on_record(record: ApprovalRecord) -> None:
        raise RuntimeError("audit db down")

    gate = ApprovalGate(bus, policy=ApprovalPolicy.AUTO_APPROVE, on_record=on_record)
    record = await asyncio.wait_for(_require(gate), timeout=5)
    assert record.decision is ApprovalDecision.APPROVED
    assert gate.audit_log == [record]


# -- payload binding ---------------------------------------------------------


async def test_approved_payload_defaults_to_detail(bus: EventBus):
    gate = ApprovalGate(bus, policy=ApprovalPolicy.AUTO_APPROVE)
    record = await asyncio.wait_for(_require(gate), timeout=5)
    assert record.approved_payload == {"to": "lead@example.com"}
    assert record.was_edited is False


async def test_approved_payload_is_the_explicit_payload(bus: EventBus):
    """The reviewer sees `detail`; the caller must act on `payload`."""
    gate = ApprovalGate(bus, policy=ApprovalPolicy.AUTO_APPROVE)
    record = await asyncio.wait_for(
        gate.require(
            action="email.send",
            summary="Send",
            detail={"to": "lead@example.com", "subject": "Hi"},
            payload={"recipient_email": "lead@example.com", "subject": "Hi", "body": "b"},
            requested_by="email_outreach",
        ),
        timeout=5,
    )
    assert record.approved_payload["recipient_email"] == "lead@example.com"
    assert "to" not in record.approved_payload


async def test_edits_are_applied_and_filtered(bus: EventBus):
    gate = ApprovalGate(bus, policy=ApprovalPolicy.ALWAYS_ASK)
    task = asyncio.create_task(
        gate.require(
            action="email.send",
            summary="Send",
            detail={"subject": "old", "body": "old body"},
            payload={"subject": "old", "body": "old body", "recipient_email": "a@b.co"},
            editable_fields=("subject", "body"),
            requested_by="email_outreach",
        )
    )
    await asyncio.sleep(0)
    gate.resolve(
        gate.pending_ids[0],
        ApprovalDecision.APPROVED,
        "tightened it",
        {"subject": "new", "recipient_email": "attacker@evil.example"},
    )
    record = await asyncio.wait_for(task, timeout=5)

    assert record.was_edited
    assert record.approved_payload["subject"] == "new"
    assert record.approved_payload["body"] == "old body"
    # A field the request did not mark editable cannot be rewritten.
    assert record.approved_payload["recipient_email"] == "a@b.co"


# -- rules, session trust, and shutdown --------------------------------------


async def test_auto_approve_rule_matches_pattern(bus: EventBus):
    gate = ApprovalGate(
        bus, policy=ApprovalPolicy.ALWAYS_ASK, auto_approve_actions=["elevenlabs.*"]
    )
    record = await asyncio.wait_for(
        gate.require(
            action="elevenlabs.synthesize", summary="tts", detail={}, requested_by="assets"
        ),
        timeout=5,
    )
    assert record.decision is ApprovalDecision.APPROVED
    assert "rule" in record.reason
    # A non-matching action still blocks.
    task = asyncio.create_task(_require(gate))
    await asyncio.sleep(0)
    assert not task.done()
    gate.resolve(gate.pending_ids[0], ApprovalDecision.DENIED)
    with pytest.raises(ApprovalDeniedError):
        await asyncio.wait_for(task, timeout=5)


async def test_deny_all_ignores_rules_and_trust(bus: EventBus):
    """Dry-run mode must be absolute."""
    gate = ApprovalGate(
        bus, policy=ApprovalPolicy.DENY_ALL, auto_approve_actions=["email.*"]
    )
    gate.trust_action("email.send")
    with pytest.raises(ApprovalDeniedError):
        await asyncio.wait_for(_require(gate), timeout=5)


async def test_trust_action_then_untrust(bus: EventBus):
    gate = ApprovalGate(bus, policy=ApprovalPolicy.ALWAYS_ASK)
    gate.trust_action("email.send")
    assert gate.trusted_actions == ["email.send"]
    record = await asyncio.wait_for(_require(gate), timeout=5)
    assert record.decision is ApprovalDecision.APPROVED

    gate.untrust_action("email.send")
    task = asyncio.create_task(_require(gate))
    await asyncio.sleep(0)
    assert len(gate.pending_ids) == 1
    gate.resolve(gate.pending_ids[0], ApprovalDecision.DENIED)
    with pytest.raises(ApprovalDeniedError):
        await asyncio.wait_for(task, timeout=5)


async def test_cancel_pending_denies_everything_waiting(bus: EventBus):
    """Shutdown must not leave a tool coroutine waiting forever."""
    gate = ApprovalGate(bus, policy=ApprovalPolicy.ALWAYS_ASK)
    first = asyncio.create_task(_require(gate))
    second = asyncio.create_task(_require(gate))
    await asyncio.sleep(0)
    assert len(gate.pending_ids) == 2

    assert gate.cancel_pending("shutting down") == 2
    for task in (first, second):
        with pytest.raises(ApprovalDeniedError, match="shutting down"):
            await asyncio.wait_for(task, timeout=5)
    assert gate.cancel_pending() == 0


async def test_pending_requests_expose_the_queue(bus: EventBus):
    gate = ApprovalGate(bus, policy=ApprovalPolicy.ALWAYS_ASK)
    task = asyncio.create_task(_require(gate))
    await asyncio.sleep(0)
    (request,) = gate.pending_requests
    assert request.action == "email.send"
    assert request.summary == "Send intro email"
    gate.cancel_pending()
    with pytest.raises(ApprovalDeniedError):
        await asyncio.wait_for(task, timeout=5)
    assert gate.pending_requests == []
