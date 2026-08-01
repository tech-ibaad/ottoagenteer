"""Lead enricher agent: enriches saved leads through Clay."""

from __future__ import annotations

from typing import Any

import structlog
from agents import RunContextWrapper, function_tool

from otto.agents.base import OttoAgent, build_sdk_agent
from otto.agents.context import OttoContext
from otto.agents.outreach._tools import to_json
from otto.core.errors import IntegrationError, OttoError
from otto.core.types import LeadStatus

logger = structlog.get_logger("otto.agents.lead_enricher")

INSTRUCTIONS = """\
You are Otto's lead enricher. Given lead ids, you enrich them with firmographic
and contact data through the Clay integration.

Rules:
- Use get_lead first to confirm the lead exists and see what is known.
- Use enrich_lead to run enrichment; report what new data was added.
- If enrichment fails, report the error clearly and move on to the next lead.
"""


async def _get_lead(ctx: RunContextWrapper[OttoContext], lead_id: str) -> str:
    """Fetch one lead by id as JSON."""
    try:
        lead = await ctx.context.stores.leads.get(lead_id)
    except OttoError as exc:
        return f"Could not load lead {lead_id}: {exc}"
    if lead is None:
        return f"No lead found with id {lead_id}"
    return lead.model_dump_json()


async def _enrich_lead(ctx: RunContextWrapper[OttoContext], lead_id: str) -> str:
    """Enrich a lead through Clay and persist the enrichment data."""
    stores = ctx.context.stores
    try:
        lead = await stores.leads.get(lead_id)
    except OttoError as exc:
        return f"Could not load lead {lead_id}: {exc}"
    if lead is None:
        return f"No lead found with id {lead_id}"

    try:
        clay = ctx.context.integration("clay")
    except IntegrationError as exc:
        return str(exc)

    lead.status = LeadStatus.ENRICHING
    await stores.leads.upsert(lead)
    try:
        enrichment: dict[str, Any] = await clay.enrich_and_wait(lead)  # type: ignore[attr-defined]
    except IntegrationError as exc:
        lead.status = LeadStatus.NEW
        await stores.leads.upsert(lead)
        logger.warning("enrichment_failed", lead_id=lead_id, error=str(exc))
        return f"Enrichment failed for lead {lead_id}: {exc}"

    lead.enrichment = {**lead.enrichment, **enrichment}
    lead.status = LeadStatus.ENRICHED
    await stores.leads.upsert(lead)
    logger.info("lead_enriched", lead_id=lead_id)
    return to_json(lead.enrichment)


def build(runtime: object) -> OttoAgent:
    context: OttoContext = runtime.context  # type: ignore[attr-defined]
    agent = build_sdk_agent(
        name="lead_enricher",
        instructions=INSTRUCTIONS,
        context=context,
        tools=[
            function_tool(_get_lead, name_override="get_lead"),
            function_tool(_enrich_lead, name_override="enrich_lead"),
        ],
    )
    return OttoAgent(
        name="lead_enricher",
        description="Enriches saved leads with contact and firmographic data via Clay",
        agent=agent,
    )
