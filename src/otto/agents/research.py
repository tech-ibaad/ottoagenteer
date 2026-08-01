"""Idea research agent: web/news research with persisted, cited findings."""

from __future__ import annotations

import structlog
from agents import RunContextWrapper, function_tool

from otto.agents.base import OttoAgent, build_sdk_agent
from otto.agents.context import OttoContext
from otto.agents.outreach._tools import composio_call, composio_search, to_json
from otto.core.errors import OttoError
from otto.core.types import ResearchFinding

logger = structlog.get_logger("otto.agents.idea_research")

INSTRUCTIONS = """\
You are Otto's marketing researcher. You investigate markets, competitors,
trends, and content ideas with rigour.

Rules:
- Run multiple focused searches (search_web for general, search_news for
  current events) and cross-check claims across sources.
- ALWAYS cite source URLs for every claim; never state unsourced facts.
- Save EVERY substantive finding with save_finding, including its source
  URLs, so it can be recalled later.
- Check recall_findings first to build on prior research instead of
  repeating it.
"""


async def _search_web(ctx: RunContextWrapper[OttoContext], query: str) -> str:
    """Search the web for information on a topic."""
    return await composio_search(ctx, query)


async def _search_news(ctx: RunContextWrapper[OttoContext], query: str) -> str:
    """Search recent news for a topic."""
    return await composio_call(ctx, "search", "COMPOSIO_SEARCH_NEWS", {"query": query})


async def _save_finding(
    ctx: RunContextWrapper[OttoContext], topic: str, summary: str, sources: list[str]
) -> str:
    """Persist a research finding with its source URLs; returns its id."""
    finding = ResearchFinding(topic=topic, summary=summary, sources=sources)
    try:
        await ctx.context.stores.research.add(finding)
    except OttoError as exc:
        return f"Could not save finding: {exc}"
    logger.info("finding_saved", finding_id=finding.id, topic=topic)
    return f"Saved finding {finding.id} on topic {topic!r}"


async def _recall_findings(ctx: RunContextWrapper[OttoContext], topic_substring: str) -> str:
    """Recall previously saved findings whose topic matches a substring."""
    try:
        findings = await ctx.context.stores.research.search(topic_substring)
    except OttoError as exc:
        return f"Could not recall findings: {exc}"
    if not findings:
        return f"No saved findings match {topic_substring!r}"
    return to_json(
        [
            {
                "id": f.id,
                "topic": f.topic,
                "summary": f.summary,
                "sources": f.sources,
                "created_at": f.created_at.isoformat(),
            }
            for f in findings
        ]
    )


def build(runtime: object) -> OttoAgent:
    context: OttoContext = runtime.context  # type: ignore[attr-defined]
    agent = build_sdk_agent(
        name="idea_research",
        instructions=INSTRUCTIONS,
        context=context,
        tools=[
            function_tool(_search_web, name_override="search_web"),
            function_tool(_search_news, name_override="search_news"),
            function_tool(_save_finding, name_override="save_finding"),
            function_tool(_recall_findings, name_override="recall_findings"),
        ],
    )
    return OttoAgent(
        name="idea_research",
        description="Researches markets, trends, and ideas with cited, saved findings",
        agent=agent,
    )
