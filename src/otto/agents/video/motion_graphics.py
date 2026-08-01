"""Motion graphics agent: builds and renders Remotion projects locally."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from agents import RunContextWrapper, function_tool

from otto.agents.base import OttoAgent, build_sdk_agent
from otto.agents.context import OttoContext
from otto.core.errors import OttoError
from otto.core.types import VideoJob, VideoKind, VideoStatus

if TYPE_CHECKING:
    from otto.runtime import Runtime

logger = structlog.get_logger("otto.agents.motion_graphics")

AGENT_NAME = "motion_graphics"

PROJECT_LAYOUT = """\
Standard project layout:
- src/index.ts        — calls registerRoot(RemotionRoot)
- src/Root.tsx        — registers every <Composition>
- src/Composition.tsx — main composition component
- public/             — static assets, referenced via staticFile()
"""

INSTRUCTIONS = f"""\
You are Otto's motion-graphics agent. You build Remotion (React) video
projects and render them locally into MP4s.

Remotion ground rules — follow them EXACTLY (from the official Remotion AI
skills):
- ALL motion must be driven by useCurrentFrame() combined with
  interpolate(). Prefer interpolate over spring, and always clamp:
  interpolate(frame, [0, 30], [0, 1], {{extrapolateLeft: 'clamp',
  extrapolateRight: 'clamp'}}).
- NEVER use CSS animations or CSS transitions. They do not sync with
  Remotion's frame-based rendering.
- Register every composition in src/Root.tsx with
  <Composition id="..." component={{...}} fps={{30}} durationInFrames={{...}}
  width={{1920}} height={{1080}} /> and call registerRoot in src/index.ts.
- Use <Audio> and <Video> from '@remotion/media' — NOT from 'remotion'.
- Reference files in public/ with staticFile('name.ext'); never absolute
  filesystem paths. Voiceover mp3s produced elsewhere must first be copied
  into public/ with import_asset — staticFile cannot reach files outside
  the project.
- Use individual transform properties (translate, rotate, scale), not the
  combined `transform` shorthand.
- Always pass the composition id when rendering.

{PROJECT_LAYOUT}
Typical flow: scaffold_remotion_project → write_remotion_file for
src/Root.tsx and src/Composition.tsx (read existing files first when
editing) → import_asset for any audio → render_remotion_video with the
composition id you registered. Rendering is local and needs no approval,
but is slow — call it once the code is complete.
"""


def _slug_ok(slug: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug))


def _job_json(job: VideoJob, **extra: Any) -> str:
    return json.dumps(
        {
            "job_id": job.id,
            "kind": job.kind.value,
            "title": job.title,
            "status": job.status.value,
            "assets": job.assets,
            "error": job.error,
            **extra,
        },
        default=str,
    )


async def _load_job(ctx: RunContextWrapper[OttoContext], job_id: str) -> tuple[VideoJob, Path]:
    job = await ctx.context.stores.videos.get(job_id)
    if job is None:
        raise OttoError(f"No video job with id {job_id!r}")
    project_dir = job.assets.get("project_dir")
    if not project_dir:
        raise OttoError(f"Job {job_id} has no Remotion project (scaffold one first)")
    return job, Path(project_dir)


async def _scaffold_remotion_project(ctx: RunContextWrapper[OttoContext], slug: str) -> str:
    """Scaffold a new Remotion project and create a motion-graphics video job."""
    if not _slug_ok(slug):
        return "Invalid slug: use lowercase letters, digits, and hyphens only."
    context = ctx.context
    try:
        remotion = context.integration("remotion")
        project = await remotion.scaffold_project(slug)  # type: ignore[attr-defined]
    except OttoError as exc:
        return f"Scaffolding failed: {exc}"
    skills_installed = False
    try:
        skills_installed = bool(await remotion.install_skills(project))  # type: ignore[attr-defined]
    except OttoError as exc:  # best effort only
        logger.warning("remotion_skills_install_failed", slug=slug, error=str(exc))
    job = VideoJob(
        kind=VideoKind.MOTION_GRAPHICS,
        title=slug,
        status=VideoStatus.GENERATING_ASSETS,
        assets={"project_dir": str(project)},
    )
    try:
        await context.stores.videos.upsert(job)
    except OttoError as exc:
        return f"Could not persist job: {exc}"
    logger.info("remotion_scaffolded", job_id=job.id, project=str(project))
    return _job_json(job, project_dir=str(project), skills_installed=skills_installed,
                     layout=PROJECT_LAYOUT)


async def _write_remotion_file(
    ctx: RunContextWrapper[OttoContext], job_id: str, relpath: str, content: str
) -> str:
    """Write one file inside the job's Remotion project (path relative to project root)."""
    try:
        _job, project = await _load_job(ctx, job_id)
        remotion = ctx.context.integration("remotion")
        path = await remotion.write_file(project, relpath, content)  # type: ignore[attr-defined]
    except OttoError as exc:
        return f"Could not write {relpath}: {exc}"
    return f"Wrote {path}"


async def _read_remotion_file(
    ctx: RunContextWrapper[OttoContext], job_id: str, relpath: str
) -> str:
    """Read one file from the job's Remotion project."""
    try:
        _job, project = await _load_job(ctx, job_id)
        remotion = ctx.context.integration("remotion")
        content = await remotion.read_file(project, relpath)  # type: ignore[attr-defined]
        return str(content)
    except OttoError as exc:
        return f"Could not read {relpath}: {exc}"


def _copy_into_public(assets_dir: Path, project: Path, source_path: str, public_name: str) -> Path:
    """Validate and copy one asset into ``<project>/public/`` (blocking)."""
    source = Path(source_path).resolve()
    if not source.is_relative_to(assets_dir.resolve()):
        raise OttoError(
            f"Refusing to import {source_path}: only files under {assets_dir} may be imported."
        )
    if not source.is_file():
        raise OttoError(f"Source file not found: {source}")
    public_dir = project / "public"
    public_dir.mkdir(parents=True, exist_ok=True)
    dest = public_dir / public_name
    shutil.copyfile(source, dest)
    return dest


async def _import_asset(
    ctx: RunContextWrapper[OttoContext], job_id: str, source_path: str, public_name: str
) -> str:
    """Copy a generated asset (e.g. a voiceover mp3) from the assets dir into <project>/public/."""
    if "/" in public_name or "\\" in public_name or public_name.startswith("."):
        return "Invalid public_name: must be a bare file name."
    context = ctx.context
    try:
        job, project = await _load_job(ctx, job_id)
        dest = await asyncio.to_thread(
            _copy_into_public, context.assets_dir, project, source_path, public_name
        )
    except OttoError as exc:
        return f"Could not import asset: {exc}"
    logger.info("remotion_asset_imported", job_id=job.id, dest=str(dest))
    return f"Copied to {dest}. Reference it in code as staticFile({public_name!r})."


async def _render_remotion_video(
    ctx: RunContextWrapper[OttoContext], job_id: str, composition_id: str
) -> str:
    """Render the project's composition to MP4 (local, no approval; may take minutes)."""
    context = ctx.context
    try:
        job, project = await _load_job(ctx, job_id)
    except OttoError as exc:
        return f"Could not render: {exc}"
    job.status = VideoStatus.RENDERING
    try:
        await context.stores.videos.upsert(job)
        remotion = context.integration("remotion")
        output = await remotion.render(project, composition_id)  # type: ignore[attr-defined]
        job.assets["video"] = str(output)
        job.status = VideoStatus.READY
        await context.stores.videos.upsert(job)
    except OttoError as exc:
        job.status = VideoStatus.FAILED
        job.error = str(exc)
        await context.stores.videos.upsert(job)
        return f"Render failed: {exc}"
    logger.info("remotion_rendered", job_id=job.id, output=str(output))
    return _job_json(job, video_path=str(output))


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
            function_tool(_scaffold_remotion_project, name_override="scaffold_remotion_project"),
            function_tool(_write_remotion_file, name_override="write_remotion_file"),
            function_tool(_read_remotion_file, name_override="read_remotion_file"),
            function_tool(_import_asset, name_override="import_asset"),
            function_tool(_render_remotion_video, name_override="render_remotion_video"),
            function_tool(_get_video_job, name_override="get_video_job"),
        ],
    )
    return OttoAgent(
        name=AGENT_NAME,
        description="Generates and renders Remotion motion-graphics projects locally",
        agent=agent,
    )
