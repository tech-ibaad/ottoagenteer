"""Asset generator agent: HeyGen avatar videos and ElevenLabs voiceovers."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

import structlog
from agents import RunContextWrapper, function_tool

from otto.agents.base import OttoAgent, build_sdk_agent
from otto.agents.context import OttoContext
from otto.core.errors import ApprovalDeniedError, OttoError
from otto.core.types import SpendRecord, VideoJob, VideoKind, VideoStatus

if TYPE_CHECKING:
    from otto.runtime import Runtime

logger = structlog.get_logger("otto.agents.asset_generator")

AGENT_NAME = "asset_generator"

INSTRUCTIONS = """\
You are Otto's video asset generator. You produce raw video assets:
ElevenLabs voiceovers and HeyGen avatar videos.

CRITICAL routing rule:
- For a FACELESS video request, use ONLY generate_voiceover (ElevenLabs) —
  NEVER HeyGen. Faceless videos have no avatar; they need an audio track
  only (visuals come from the motion_graphics agent).
- For AVATAR videos, use generate_avatar_video (HeyGen). Use
  list_heygen_avatars / list_heygen_voices to pick ids when the user has
  no preference.

Both generation tools spend paid credits and go through human approval; if
approval is denied, report that honestly and stop — do not retry the same
request. Check results with get_video_job. Never claim an asset exists
unless the tool result confirms it.
"""


def _slugify(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return slug or "video"


async def _record_spend(
    ctx: RunContextWrapper[OttoContext],
    *,
    service: str,
    action: str,
    units: float,
    unit: str,
    **detail: Any,
) -> None:
    """Append to the spend ledger; never let bookkeeping fail the generation."""
    try:
        await ctx.context.stores.spend.add(
            SpendRecord(
                service=service, action=action, units=units, unit=unit, detail=detail
            )
        )
    except OttoError:
        logger.warning("spend_record_failed", service=service, action=action)


def _job_json(job: VideoJob, **extra: Any) -> str:
    payload = {
        "job_id": job.id,
        "kind": job.kind.value,
        "title": job.title,
        "status": job.status.value,
        "assets": job.assets,
        "error": job.error,
        **extra,
    }
    return json.dumps(payload, default=str)


async def _generate_voiceover(
    ctx: RunContextWrapper[OttoContext], script: str, title: str
) -> str:
    """Synthesize an ElevenLabs voiceover for a faceless video. Returns job id + audio path."""
    context = ctx.context
    try:
        await context.approval.require(
            action="elevenlabs.synthesize",
            summary=f"Synthesize voiceover for {title!r} ({len(script)} characters)",
            detail={"title": title, "characters": len(script), "script": script[:500]},
            requested_by=AGENT_NAME,
        )
    except ApprovalDeniedError as exc:
        return f"denied: {exc}"
    except OttoError as exc:
        return f"Approval failed: {exc}"

    job = VideoJob(
        kind=VideoKind.FACELESS,
        title=title,
        script=script,
        status=VideoStatus.GENERATING_ASSETS,
    )
    try:
        await context.stores.videos.upsert(job)
        elevenlabs = context.integration("elevenlabs")
        dest = context.assets_dir / f"{_slugify(title)}.mp3"
        audio_path = await elevenlabs.synthesize(script, dest=dest)  # type: ignore[attr-defined]
        job.assets["audio"] = str(audio_path)
        job.status = VideoStatus.READY
        await context.stores.videos.upsert(job)
        await _record_spend(
            ctx,
            service="elevenlabs",
            action="synthesize",
            units=float(len(script)),
            unit="characters",
            job_id=job.id,
            title=title,
        )
    except OttoError as exc:
        job.status = VideoStatus.FAILED
        job.error = str(exc)
        await context.stores.videos.upsert(job)
        return f"Voiceover generation failed: {exc}"
    logger.info("voiceover_generated", job_id=job.id, path=str(audio_path))
    return _job_json(job, audio_path=str(audio_path))


async def _generate_avatar_video(
    ctx: RunContextWrapper[OttoContext],
    script: str,
    title: str,
    avatar_id: str | None = None,
    voice_id: str | None = None,
) -> str:
    """Generate a HeyGen avatar video (spends credits). Returns job id + video path."""
    context = ctx.context
    try:
        await context.approval.require(
            action="heygen.generate",
            summary=f"Generate HeyGen avatar video {title!r} (spends HeyGen credits)",
            detail={
                "title": title,
                "characters": len(script),
                "avatar_id": avatar_id,
                "voice_id": voice_id,
                "script": script[:500],
            },
            requested_by=AGENT_NAME,
        )
    except ApprovalDeniedError as exc:
        return f"denied: {exc}"
    except OttoError as exc:
        return f"Approval failed: {exc}"

    job = VideoJob(
        kind=VideoKind.AVATAR,
        title=title,
        script=script,
        status=VideoStatus.GENERATING_ASSETS,
    )
    try:
        await context.stores.videos.upsert(job)
        heygen = context.integration("heygen")
        video_id = await heygen.create_avatar_video(  # type: ignore[attr-defined]
            script=script, avatar_id=avatar_id, voice_id=voice_id, title=title
        )
        url = await heygen.wait_for_video(video_id)  # type: ignore[attr-defined]
        dest = context.assets_dir / f"{_slugify(title)}.mp4"
        path = await heygen.download_video(url, dest)  # type: ignore[attr-defined]
        job.assets["video"] = str(path)
        job.status = VideoStatus.READY
        await context.stores.videos.upsert(job)
        await _record_spend(
            ctx,
            service="heygen",
            action="avatar_video",
            units=1.0,
            unit="videos",
            job_id=job.id,
            title=title,
            characters=len(script),
        )
    except OttoError as exc:
        job.status = VideoStatus.FAILED
        job.error = str(exc)
        await context.stores.videos.upsert(job)
        return f"Avatar video generation failed: {exc}"
    logger.info("avatar_video_generated", job_id=job.id, path=str(path))
    return _job_json(job, video_path=str(path))


async def _list_heygen_avatars(ctx: RunContextWrapper[OttoContext]) -> str:
    """List available HeyGen avatars (read-only)."""
    try:
        heygen = ctx.context.integration("heygen")
        avatars = await heygen.list_avatars()  # type: ignore[attr-defined]
    except OttoError as exc:
        return f"Could not list avatars: {exc}"
    return json.dumps(avatars, default=str)


async def _list_heygen_voices(ctx: RunContextWrapper[OttoContext]) -> str:
    """List available HeyGen voices (read-only)."""
    try:
        heygen = ctx.context.integration("heygen")
        voices = await heygen.list_voices()  # type: ignore[attr-defined]
    except OttoError as exc:
        return f"Could not list voices: {exc}"
    return json.dumps(voices, default=str)


async def _get_video_job(ctx: RunContextWrapper[OttoContext], job_id: str) -> str:
    """Fetch one video job's status and assets."""
    try:
        job = await ctx.context.stores.videos.get(job_id)
    except OttoError as exc:
        return f"Could not load job: {exc}"
    if job is None:
        return f"No video job with id {job_id!r}"
    return _job_json(job)


def build(runtime: Runtime) -> OttoAgent:
    context: OttoContext = runtime.context
    agent = build_sdk_agent(
        name=AGENT_NAME,
        instructions=INSTRUCTIONS,
        context=context,
        tools=[
            function_tool(_generate_voiceover, name_override="generate_voiceover"),
            function_tool(_generate_avatar_video, name_override="generate_avatar_video"),
            function_tool(_list_heygen_avatars, name_override="list_heygen_avatars"),
            function_tool(_list_heygen_voices, name_override="list_heygen_voices"),
            function_tool(_get_video_job, name_override="get_video_job"),
        ],
    )
    return OttoAgent(
        name=AGENT_NAME,
        description="Generates avatar videos (HeyGen) and voiceovers (ElevenLabs)",
        agent=agent,
    )
