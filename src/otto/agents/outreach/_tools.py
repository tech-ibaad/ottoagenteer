"""Shared tool helpers for outreach and research agents.

These are plain async functions; agent modules wrap them with
``function_tool`` at build time and export them directly for tests.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import structlog
from agents import RunContextWrapper

from otto.agents.context import OttoContext
from otto.agents.guardrails import wrap_untrusted
from otto.core.errors import OttoError
from otto.core.types import Channel, Lead

if TYPE_CHECKING:
    from otto.integrations.composio import ComposioMCP

logger = structlog.get_logger("otto.agents.outreach")

MISSING_COMPOSIO = (
    "The Composio integration is not configured. Set OTTO_COMPOSIO__API_KEY "
    "(or an explicit MCP URL) in .env and restart Otto."
)


def lead_target(lead: Lead, channel: Channel) -> str | None:
    """The address this lead is reachable at on ``channel``, if known."""
    if channel is Channel.EMAIL:
        return str(lead.email) if lead.email else None
    if channel is Channel.LINKEDIN:
        return lead.linkedin_url
    return lead.twitter_handle


async def suppression_block(
    ctx: RunContextWrapper[OttoContext], target: str | None, channel: Channel
) -> str | None:
    """Return a refusal message when ``target`` is on the do-not-contact list.

    Checked before drafting and again before sending: the suppression list is
    the hard stop that outranks anything the model was asked to do.
    """
    if not target:
        return None
    try:
        hit = await ctx.context.stores.suppressions.find(target, channel.value)
    except OttoError as exc:  # a failed lookup must not silently allow a send
        logger.warning("suppression_lookup_failed", target=target, error=str(exc))
        return f"Could not check the do-not-contact list for {target}: {exc}. Not proceeding."
    if hit is None:
        return None
    logger.info("suppression_blocked", target=target, channel=channel.value)
    return (
        f"{target} is on the do-not-contact list "
        f"(channel {hit.channel}, reason: {hit.reason or 'none given'}). "
        "Do not contact them on this channel; remove the suppression first if this is wrong."
    )


def get_composio(ctx: RunContextWrapper[OttoContext]) -> ComposioMCP | None:
    """Return the started Composio integration, or None if unconfigured."""
    return ctx.context.integrations.get("composio")  # type: ignore[return-value]


async def composio_call(
    ctx: RunContextWrapper[OttoContext],
    group: str,
    tool: str,
    arguments: dict[str, Any],
) -> str:
    """Call one Composio tool, converting Otto errors into readable text."""
    composio = get_composio(ctx)
    if composio is None:
        return MISSING_COMPOSIO
    try:
        return await composio.call_tool(group, tool, arguments)
    except OttoError as exc:
        logger.warning("composio_call_failed", group=group, tool=tool, error=str(exc))
        return f"Error calling {tool}: {exc}"


async def composio_search(ctx: RunContextWrapper[OttoContext], query: str) -> str:
    """Web search via Composio Search (Tavily first, generic web fallback).

    Results are fenced as untrusted: a page Otto reads can and does try to
    instruct the agent reading it.
    """
    composio = get_composio(ctx)
    if composio is None:
        return MISSING_COMPOSIO
    last_error = ""
    for tool in ("COMPOSIO_SEARCH_TAVILY", "COMPOSIO_SEARCH_WEB"):
        try:
            result = await composio.call_tool("search", tool, {"query": query})
        except OttoError as exc:
            last_error = str(exc)
            logger.warning("composio_search_failed", tool=tool, error=last_error)
            continue
        return wrap_untrusted(result, source=f"web search ({tool})")
    return f"Web search failed: {last_error}"


def to_json(payload: Any) -> str:
    return json.dumps(payload, default=str, ensure_ascii=False)
