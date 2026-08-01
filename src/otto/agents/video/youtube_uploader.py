"""YouTube uploader agent: publishes READY video jobs via Composio."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from agents import RunContextWrapper, function_tool

from otto.agents.base import OttoAgent, build_sdk_agent
from otto.agents.context import OttoContext
from otto.core.errors import ApprovalDeniedError, OttoError
from otto.core.types import VideoJob, VideoStatus

if TYPE_CHECKING:
    from otto.runtime import Runtime

logger = structlog.get_logger("otto.agents.youtube_uploader")

AGENT_NAME = "youtube_uploader"

INSTRUCTIONS = """\
You are Otto's YouTube uploader. You publish finished videos to YouTube
via the Composio integration.

Rules:
- Only upload jobs that are READY and have a rendered video file; check
  with get_video_job first.
- Uploads are external, irreversible actions and go through human
  approval. If approval is denied, report it honestly and stop.
- Default to privacy_status="private" unless the user explicitly asked
  for public or unlisted.
- Never claim a video is live unless the tool result confirms the upload.
"""

_URL_RE = re.compile(r"https?://(?:www\.)?(?:youtube\.com|youtu\.be)/\S+")


def _video_file_exists(path: str) -> bool:
    return Path(path).is_file()


def _job_json(job: VideoJob, **extra: Any) -> str:
    return json.dumps(
        {
            "job_id": job.id,
            "kind": job.kind.value,
            "title": job.title,
            "status": job.status.value,
            "assets": job.assets,
            "youtube_url": job.youtube_url,
            "error": job.error,
            **extra,
        },
        default=str,
    )


async def _upload_to_youtube(
    ctx: RunContextWrapper[OttoContext],
    job_id: str,
    title: str,
    description: str,
    tags: str,
    privacy_status: str = "private",
) -> str:
    """Upload a READY video job to YouTube (tags: comma-separated). Requires approval."""
    context = ctx.context
    try:
        job = await context.stores.videos.get(job_id)
    except OttoError as exc:
        return f"Could not load job: {exc}"
    if job is None:
        return f"No video job with id {job_id!r}"
    video_path = job.assets.get("video")
    if job.status is not VideoStatus.READY or not video_path:
        return (
            f"Job {job_id} is not uploadable: status={job.status.value}, "
            f"video asset={'present' if video_path else 'missing'}. "
            "Only READY jobs with a rendered video can be uploaded."
        )
    if not _video_file_exists(video_path):
        return f"Video file is missing on disk: {video_path}"

    # Composio's YOUTUBE_UPLOAD_VIDEO accepts a local file path and handles
    # the resumable upload to YouTube on our behalf. Build the arguments once
    # so the reviewer approves exactly what is uploaded.
    upload_args: dict[str, Any] = {
        "title": title,
        "description": description,
        "tags": [t.strip() for t in tags.split(",") if t.strip()],
        "privacyStatus": privacy_status,
        "video_file": video_path,
    }
    try:
        record = await context.approval.require(
            action="youtube.upload",
            summary=f"Upload {title!r} to YouTube ({privacy_status})",
            detail=upload_args,
            payload=upload_args,
            editable_fields=("title", "description", "privacyStatus"),
            requested_by=AGENT_NAME,
        )
    except ApprovalDeniedError as exc:
        return f"denied: {exc}"
    except OttoError as exc:
        return f"Approval failed: {exc}"

    try:
        composio = context.integration("composio")
        result = await composio.call_tool(  # type: ignore[attr-defined]
            "youtube", "YOUTUBE_UPLOAD_VIDEO", record.approved_payload
        )
    except OttoError as exc:
        job.status = VideoStatus.FAILED
        job.error = str(exc)
        await context.stores.videos.upsert(job)
        return f"Upload failed: {exc}"

    job.status = VideoStatus.UPLOADED
    match = _URL_RE.search(result or "")
    if match:
        job.youtube_url = match.group(0).rstrip('",)')
    await context.stores.videos.upsert(job)
    logger.info("youtube_uploaded", job_id=job.id, url=job.youtube_url)
    return _job_json(job, upload_result=(result or "")[:800])


async def _get_video_job(ctx: RunContextWrapper[OttoContext], job_id: str) -> str:
    """Fetch one video job's status, assets, and YouTube URL."""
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
            function_tool(_upload_to_youtube, name_override="upload_to_youtube"),
            function_tool(_get_video_job, name_override="get_video_job"),
        ],
    )
    return OttoAgent(
        name=AGENT_NAME,
        description="Uploads finished videos to YouTube (Composio MCP)",
        agent=agent,
    )
