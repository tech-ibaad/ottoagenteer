"""Lead finder agent: discovers prospects matching an ICP via web search."""

from __future__ import annotations

import structlog
from agents import RunContextWrapper, function_tool
from pydantic import ValidationError

from otto.agents.base import OttoAgent, build_sdk_agent
from otto.agents.context import OttoContext
from otto.agents.outreach._tools import composio_search, to_json
from otto.core.errors import OttoError
from otto.core.types import Lead, LeadStatus

logger = structlog.get_logger("otto.agents.lead_finder")

INSTRUCTIONS = """\
You are Otto's lead finder. You discover prospects that match the ideal
customer profile (ICP) the user or manager describes, using web search.

Rules:
- Use search_web to find real people and companies; run several focused
  queries rather than one broad one.
- NEVER invent, guess, or extrapolate contact details (emails, LinkedIn
  URLs, handles). Only record details explicitly found in search results.
  Leave unknown fields empty.
- Save EVERY real prospect you find with save_lead, including the source
  (the URL or query where you found them) and useful notes.
- Use list_leads to check what is already saved and report a summary of
  discovered leads at the end.
"""


async def _search_web(ctx: RunContextWrapper[OttoContext], query: str) -> str:
    """Search the web for prospects, companies, or context."""
    return await composio_search(ctx, query)


async def _save_lead(
    ctx: RunContextWrapper[OttoContext],
    full_name: str,
    source: str,
    notes: str,
    company: str | None = None,
    title: str | None = None,
    email: str | None = None,
    linkedin_url: str | None = None,
    twitter_handle: str | None = None,
) -> str:
    """Save a discovered prospect. Dedupes by email; returns the lead id."""
    stores = ctx.context.stores
    try:
        if email:
            existing = await stores.leads.find_by_email(email)
            if existing is not None:
                return f"Lead with email {email} already exists: {existing.id}"
        lead = Lead(
            full_name=full_name,
            company=company,
            title=title,
            email=email,
            linkedin_url=linkedin_url,
            twitter_handle=twitter_handle,
            source=source,
            notes=notes,
        )
        await stores.leads.upsert(lead)
    except ValidationError as exc:
        return f"Could not save lead: {exc}"
    except OttoError as exc:
        return f"Could not save lead: {exc}"
    logger.info("lead_saved", lead_id=lead.id, full_name=full_name)
    return f"Saved lead {lead.id} ({full_name})"


async def _list_leads(
    ctx: RunContextWrapper[OttoContext],
    status: str | None = None,
    limit: int = 25,
) -> str:
    """List saved leads, optionally filtered by status."""
    try:
        lead_status = LeadStatus(status) if status else None
    except ValueError:
        return f"Unknown status {status!r}. Valid: {[s.value for s in LeadStatus]}"
    try:
        leads = await ctx.context.stores.leads.list(status=lead_status, limit=limit)
    except OttoError as exc:
        return f"Could not list leads: {exc}"
    return to_json(
        [
            {
                "id": lead.id,
                "full_name": lead.full_name,
                "company": lead.company,
                "title": lead.title,
                "email": str(lead.email) if lead.email else None,
                "status": lead.status.value,
            }
            for lead in leads
        ]
    )


def build(runtime: object) -> OttoAgent:
    context: OttoContext = runtime.context  # type: ignore[attr-defined]
    agent = build_sdk_agent(
        name="lead_finder",
        instructions=INSTRUCTIONS,
        context=context,
        tools=[
            function_tool(_search_web, name_override="search_web"),
            function_tool(_save_lead, name_override="save_lead"),
            function_tool(_list_leads, name_override="list_leads"),
        ],
    )
    return OttoAgent(
        name="lead_finder",
        description="Discovers and saves prospects matching an ICP via web search",
        agent=agent,
    )
