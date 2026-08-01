"""LinkedIn outreach agent: drafts and (with approval) publishes posts."""

from __future__ import annotations

from datetime import UTC, datetime

import structlog
from agents import RunContextWrapper, function_tool

from otto.agents.base import OttoAgent, build_sdk_agent
from otto.agents.context import OttoContext
from otto.agents.outreach._tools import composio_call, lead_target, suppression_block
from otto.core.errors import (
    ApprovalDeniedError,
    ApprovalTimeoutError,
    OttoError,
    SendLimitError,
)
from otto.core.types import Channel, MessageStatus, OutreachMessage

logger = structlog.get_logger("otto.agents.linkedin_outreach")

INSTRUCTIONS = """\
You are Otto's LinkedIn outreach specialist. You write professional,
value-first LinkedIn posts and manage LinkedIn presence.

Rules:
- Check get_my_profile to understand whose voice you are writing in.
- Write posts that offer insight, not sales pitches; respect LinkedIn
  etiquette (no spam, no mass tagging).
- Draft with draft_message first, then publish with publish_linkedin_post.
  Publishing requires human approval; a denial is final — report it.
"""


async def _get_my_profile(ctx: RunContextWrapper[OttoContext]) -> str:
    """Fetch the connected LinkedIn account's profile info."""
    return await composio_call(ctx, "linkedin", "LINKEDIN_GET_MY_INFO", {})


async def _draft_message(ctx: RunContextWrapper[OttoContext], lead_id: str, body: str) -> str:
    """Persist a LinkedIn post/message draft; returns the message id."""
    stores = ctx.context.stores
    try:
        lead = await stores.leads.get(lead_id)
    except OttoError as exc:
        return f"Could not load lead {lead_id}: {exc}"
    if lead is None:
        return f"No lead found with id {lead_id}. Save the lead first."
    blocked = await suppression_block(ctx, lead_target(lead, Channel.LINKEDIN), Channel.LINKEDIN)
    if blocked is not None:
        return blocked

    message = OutreachMessage(lead_id=lead_id, channel=Channel.LINKEDIN, body=body)
    try:
        await stores.messages.upsert(message)
    except OttoError as exc:
        return f"Could not save draft: {exc}"
    logger.info("linkedin_drafted", message_id=message.id, lead_id=lead_id)
    return f"Draft saved with message id {message.id}"


async def _publish_linkedin_post(ctx: RunContextWrapper[OttoContext], message_id: str) -> str:
    """Publish a drafted LinkedIn post (requires human approval)."""
    stores = ctx.context.stores
    try:
        message = await stores.messages.get(message_id)
    except OttoError as exc:
        return f"Could not load message {message_id}: {exc}"
    if message is None:
        return f"No message found with id {message_id}"

    try:
        await ctx.context.sending.check(Channel.LINKEDIN, message.lead_id)
    except SendLimitError as exc:
        return str(exc)

    post_args = {"commentary": message.body, "visibility": "PUBLIC"}
    try:
        record = await ctx.context.approval.require(
            action="linkedin.post",
            summary=f"Publish LinkedIn post: {message.body[:80]}",
            detail={**post_args, "message_id": message_id},
            payload=post_args,
            editable_fields=("commentary",),
            requested_by="linkedin_outreach",
        )
    except ApprovalDeniedError as exc:
        message.status = MessageStatus.REJECTED
        message.error = str(exc)
        await stores.messages.upsert(message)
        return f"Post denied by reviewer: {exc}"
    except ApprovalTimeoutError as exc:
        message.status = MessageStatus.FAILED
        message.error = str(exc)
        await stores.messages.upsert(message)
        return f"Post not published — no reviewer decision: {exc}"

    approved = record.approved_payload
    if record.was_edited:
        message.body = str(approved.get("commentary") or "")

    result = await composio_call(ctx, "linkedin", "LINKEDIN_CREATE_LINKED_IN_POST", approved)
    if result.startswith(("Error calling", "The Composio integration")):
        message.status = MessageStatus.FAILED
        message.error = result
        await stores.messages.upsert(message)
        return result

    message.status = MessageStatus.SENT
    message.sent_at = datetime.now(UTC)
    message.error = None
    await stores.messages.upsert(message)
    await ctx.context.sending.record(Channel.LINKEDIN, message.lead_id, message_id=message.id)
    logger.info("linkedin_posted", message_id=message_id)
    return f"LinkedIn post {message_id} published. Provider response: {result[:500]}"


def build(runtime: object) -> OttoAgent:
    context: OttoContext = runtime.context  # type: ignore[attr-defined]
    agent = build_sdk_agent(
        name="linkedin_outreach",
        instructions=INSTRUCTIONS,
        context=context,
        tools=[
            function_tool(_get_my_profile, name_override="get_my_profile"),
            function_tool(_draft_message, name_override="draft_message"),
            function_tool(_publish_linkedin_post, name_override="publish_linkedin_post"),
        ],
    )
    return OttoAgent(
        name="linkedin_outreach",
        description="Writes and publishes LinkedIn posts and outreach",
        agent=agent,
    )
