"""Video manager agent: orchestrates end-to-end video production."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import structlog
from agents import RunContextWrapper, function_tool

from otto.agents.base import OttoAgent, build_sdk_agent
from otto.agents.context import OttoContext
from otto.core.errors import OttoError

if TYPE_CHECKING:
    from otto.runtime import Runtime

logger = structlog.get_logger("otto.agents.video_manager")

AGENT_NAME = "video_manager"
CHILD_AGENTS = ("asset_generator", "motion_graphics", "youtube_uploader")

INSTRUCTIONS = """\
You are Otto's video production manager. You orchestrate end-to-end video
creation through three specialists (each is a tool):
- call_asset_generator: HeyGen avatar videos and ElevenLabs voiceovers.
- call_motion_graphics: Remotion motion-graphics projects rendered locally.
- call_youtube_uploader: publishes READY jobs to YouTube.

Process:
1. FIRST clarify which kind of video is wanted: AVATAR (a talking HeyGen
   avatar), FACELESS (voiceover-driven, no avatar), or MOTION_GRAPHICS
   (animated Remotion graphics). If ambiguous, decide from context and say
   what you chose.
2. AVATAR: delegate to asset_generator asking for an avatar video.
3. FACELESS: delegate to asset_generator with explicit "faceless" framing —
   it must produce an ElevenLabs voiceover ONLY (never HeyGen). Optionally
   delegate to motion_graphics afterwards to build visuals around the
   voiceover (it can import the mp3 into the project).
4. MOTION_GRAPHICS: delegate to motion_graphics.
5. Hand READY jobs to youtube_uploader ONLY when the user asked for an
   upload; pass the job id, title, description, and tags.

Track jobs with video_status. Generation and uploads require human
approval; report denials honestly and never claim an external action
happened unless the tool result confirms it.
"""


async def _video_status(ctx: RunContextWrapper[OttoContext]) -> str:
    """Summarise all video jobs (id, kind, title, status, assets)."""
    try:
        jobs = await ctx.context.stores.videos.list()
    except OttoError as exc:
        return f"Could not list video jobs: {exc}"
    if not jobs:
        return "No video jobs yet."
    return json.dumps(
        [
            {
                "job_id": job.id,
                "kind": job.kind.value,
                "title": job.title,
                "status": job.status.value,
                "assets": job.assets,
                "youtube_url": job.youtube_url,
                "error": job.error,
            }
            for job in jobs
        ],
        default=str,
    )


def build(runtime: Runtime) -> OttoAgent:
    context: OttoContext = runtime.context
    tools = [runtime.agent(name).as_tool() for name in CHILD_AGENTS]
    tools.append(function_tool(_video_status, name_override="video_status"))
    agent = build_sdk_agent(
        name=AGENT_NAME,
        instructions=INSTRUCTIONS,
        context=context,
        tools=tools,
    )
    return OttoAgent(
        name=AGENT_NAME,
        description="Orchestrates video creation workflows",
        agent=agent,
    )
