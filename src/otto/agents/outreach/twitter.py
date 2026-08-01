"""X/Twitter outreach agent: drafts and (with approval) posts tweets."""

from __future__ import annotations

from datetime import UTC, datetime

import structlog
from agents import RunContextWrapper, function_tool

from otto.agents.base import OttoAgent, build_sdk_agent
from otto.agents.context import OttoContext
from otto.agents.guardrails import wrap_untrusted
from otto.agents.outreach._tools import composio_call, lead_target, suppression_block
from otto.core.errors import (
    ApprovalDeniedError,
    ApprovalTimeoutError,
    OttoError,
    SendLimitError,
)
from otto.core.types import Channel, MessageStatus, OutreachMessage

logger = structlog.get_logger("otto.agents.twitter_outreach")

TWEET_MAX_CHARS = 280

INSTRUCTIONS = """\
You are Otto's X/Twitter outreach specialist. You write sharp, engaging
posts and monitor relevant conversations.

Rules:
- Posts must be at most 280 characters; draft_message enforces this.
- Use search_recent_tweets to find relevant conversations before posting.
- Draft with draft_message first, then post with post_tweet. Posting
  requires human approval; a denial is final — report it.
- No spam, no repetitive replies, no aggressive tagging.
"""


async def _search_recent_tweets(ctx: RunContextWrapper[OttoContext], query: str) -> str:
    """Search recent tweets matching a query."""
    result = await composio_call(ctx, "twitter", "TWITTER_RECENT_SEARCH", {"query": query})
    if result.startswith(("Error calling", "The Composio integration")):
        return result
    return wrap_untrusted(result, source="X/Twitter search")


async def _draft_message(ctx: RunContextWrapper[OttoContext], lead_id: str, body: str) -> str:
    """Persist a tweet draft (max 280 chars); returns the message id."""
    if len(body) > TWEET_MAX_CHARS:
        return (
            f"Tweet is {len(body)} characters; the limit is {TWEET_MAX_CHARS}. "
            "Shorten it and draft again."
        )
    stores = ctx.context.stores
    try:
        lead = await stores.leads.get(lead_id)
    except OttoError as exc:
        return f"Could not load lead {lead_id}: {exc}"
    if lead is None:
        return f"No lead found with id {lead_id}. Save the lead first."
    blocked = await suppression_block(ctx, lead_target(lead, Channel.TWITTER), Channel.TWITTER)
    if blocked is not None:
        return blocked

    message = OutreachMessage(lead_id=lead_id, channel=Channel.TWITTER, body=body)
    try:
        await stores.messages.upsert(message)
    except OttoError as exc:
        return f"Could not save draft: {exc}"
    logger.info("tweet_drafted", message_id=message.id, lead_id=lead_id)
    return f"Draft saved with message id {message.id}"


async def _post_tweet(ctx: RunContextWrapper[OttoContext], message_id: str) -> str:
    """Post a drafted tweet (requires human approval)."""
    stores = ctx.context.stores
    try:
        message = await stores.messages.get(message_id)
    except OttoError as exc:
        return f"Could not load message {message_id}: {exc}"
    if message is None:
        return f"No message found with id {message_id}"

    try:
        await ctx.context.sending.check(Channel.TWITTER, message.lead_id)
    except SendLimitError as exc:
        return str(exc)

    post_args = {"text": message.body}
    try:
        record = await ctx.context.approval.require(
            action="twitter.post",
            summary=f"Post tweet: {message.body[:80]}",
            detail={**post_args, "message_id": message_id},
            payload=post_args,
            editable_fields=("text",),
            requested_by="twitter_outreach",
        )
    except ApprovalDeniedError as exc:
        message.status = MessageStatus.REJECTED
        message.error = str(exc)
        await stores.messages.upsert(message)
        return f"Tweet denied by reviewer: {exc}"
    except ApprovalTimeoutError as exc:
        message.status = MessageStatus.FAILED
        message.error = str(exc)
        await stores.messages.upsert(message)
        return f"Tweet not posted — no reviewer decision: {exc}"

    approved = record.approved_payload
    edited_text = str(approved.get("text") or "")
    if record.was_edited:
        if len(edited_text) > TWEET_MAX_CHARS:
            message.status = MessageStatus.FAILED
            message.error = f"Edited tweet is {len(edited_text)} characters"
            await stores.messages.upsert(message)
            return (
                f"The reviewer's edit is {len(edited_text)} characters, over the "
                f"{TWEET_MAX_CHARS}-character limit. Nothing was posted."
            )
        message.body = edited_text

    result = await composio_call(ctx, "twitter", "TWITTER_CREATION_OF_A_POST", approved)
    if result.startswith(("Error calling", "The Composio integration")):
        message.status = MessageStatus.FAILED
        message.error = result
        await stores.messages.upsert(message)
        return result

    message.status = MessageStatus.SENT
    message.sent_at = datetime.now(UTC)
    message.error = None
    await stores.messages.upsert(message)
    await ctx.context.sending.record(Channel.TWITTER, message.lead_id, message_id=message.id)
    logger.info("tweet_posted", message_id=message_id)
    return f"Tweet {message_id} posted. Provider response: {result[:500]}"


def build(runtime: object) -> OttoAgent:
    context: OttoContext = runtime.context  # type: ignore[attr-defined]
    agent = build_sdk_agent(
        name="twitter_outreach",
        instructions=INSTRUCTIONS,
        context=context,
        tools=[
            function_tool(_search_recent_tweets, name_override="search_recent_tweets"),
            function_tool(_draft_message, name_override="draft_message"),
            function_tool(_post_tweet, name_override="post_tweet"),
        ],
    )
    return OttoAgent(
        name="twitter_outreach",
        description="Writes and posts X/Twitter content and outreach",
        agent=agent,
    )
