"""Unit tests for the video agents' tool implementations (fakes only, no network)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from otto.agents.context import OttoContext
from otto.agents.video.asset_generator import (
    _generate_avatar_video,
    _generate_voiceover,
    _get_video_job,
    _list_heygen_avatars,
)
from otto.agents.video.motion_graphics import (
    _import_asset,
    _read_remotion_file,
    _render_remotion_video,
    _scaffold_remotion_project,
    _write_remotion_file,
)
from otto.agents.video.youtube_uploader import _upload_to_youtube
from otto.config.settings import RemotionSettings, Settings
from otto.core.approval import ApprovalGate, ApprovalPolicy
from otto.core.errors import IntegrationError
from otto.core.events import EventBus
from otto.core.types import VideoJob, VideoKind, VideoStatus
from otto.integrations.remotion import RemotionIntegration
from otto.memory.db import Database
from otto.memory.store import MemoryStores

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeHeyGen:
    def __init__(self, assets_dir: Path, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[str] = []

    async def create_avatar_video(self, *, script, avatar_id=None, voice_id=None,
                                  title=None, resolution="1080p", aspect_ratio="16:9",
                                  background_color=None) -> str:
        self.calls.append("create")
        if self.fail:
            raise IntegrationError("heygen exploded", service="heygen")
        return "vid-123"

    async def wait_for_video(self, video_id: str) -> str:
        self.calls.append("wait")
        return f"https://cdn.heygen.example/{video_id}.mp4"

    async def download_video(self, url: str, dest: Path) -> Path:
        self.calls.append("download")
        dest.write_bytes(b"fake-mp4")
        return dest

    async def list_avatars(self):
        return [{"avatar_id": "ava-1", "name": "Ava"}]

    async def list_voices(self):
        return [{"voice_id": "voi-1", "name": "Vox"}]


class FakeElevenLabs:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def synthesize(self, text, *, voice_id=None, model_id=None,
                         output_format=None, dest: Path) -> Path:
        self.calls.append({"text": text, "dest": dest})
        dest.write_bytes(b"fake-mp3")
        return dest


class FakeRemotion(RemotionIntegration):
    """Subclasses the real integration so signatures cannot drift.

    Only the three methods that shell out to ``npx``/``npm`` are faked;
    ``write_file``/``read_file`` and their path-safety checks are the real
    implementations, which is what the agent tools actually call.
    """

    def __init__(self, root: Path) -> None:
        super().__init__(RemotionSettings(projects_dir=root))
        self.root = root
        self.rendered: list[tuple[Path, str]] = []

    async def scaffold_project(self, slug: str) -> Path:
        project = self.root / slug
        (project / "src").mkdir(parents=True, exist_ok=True)
        (project / "public").mkdir(parents=True, exist_ok=True)
        return project

    async def install_skills(self, project: Path) -> bool:
        return True

    async def render(self, project: Path, composition_id: str,
                     output_name: str = "video.mp4",
                     props: dict[str, object] | None = None) -> Path:
        self.rendered.append((project, composition_id))
        out = project / "out" / output_name
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"fake-render")
        return out


class FakeComposio:
    def __init__(self, result: str = "uploaded: https://youtube.com/watch?v=abc123") -> None:
        self.result = result
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def call_tool(self, group: str, tool: str, arguments: dict[str, Any]) -> str:
        self.calls.append((group, tool, arguments))
        return self.result


@dataclass
class Ctx:
    """Minimal stand-in for RunContextWrapper[OttoContext]."""

    context: OttoContext


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def env(tmp_path: Path):
    settings = Settings(data_dir=tmp_path, _env_file=None)
    db = Database(settings.db_path)
    await db.connect()
    stores = MemoryStores(db)
    bus = EventBus()
    gate = ApprovalGate(bus, policy=ApprovalPolicy.AUTO_APPROVE)
    integrations: dict[str, Any] = {
        "heygen": FakeHeyGen(tmp_path),
        "elevenlabs": FakeElevenLabs(),
        "remotion": FakeRemotion(tmp_path / "remotion"),
        "composio": FakeComposio(),
    }
    context = OttoContext(
        settings=settings, bus=bus, approval=gate, stores=stores,
        integrations=integrations,
    )
    yield Ctx(context=context)
    await db.close()


# ---------------------------------------------------------------------------
# Asset generator
# ---------------------------------------------------------------------------


async def test_faceless_voiceover_creates_job_with_audio(env):
    result = await _generate_voiceover(env, "Hello world script", "My Faceless Video")
    assert "denied" not in result
    jobs = await env.context.stores.videos.list()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.kind is VideoKind.FACELESS
    assert job.status is VideoStatus.READY
    audio = Path(job.assets["audio"])
    assert audio.exists() and audio.read_bytes() == b"fake-mp3"
    assert audio.suffix == ".mp3"
    assert job.id in result and str(audio) in result
    # HeyGen must not be involved in a faceless flow
    assert env.context.integrations["heygen"].calls == []


async def test_avatar_flow_ready_with_video(env):
    result = await _generate_avatar_video(env, "Avatar script", "Launch Teaser", "ava-1", "voi-1")
    jobs = await env.context.stores.videos.list()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.kind is VideoKind.AVATAR
    assert job.status is VideoStatus.READY
    assert Path(job.assets["video"]).exists()
    assert env.context.integrations["heygen"].calls == ["create", "wait", "download"]
    assert job.id in result

    fetched = await _get_video_job(env, job.id)
    assert "ready" in fetched


async def test_avatar_failure_marks_job_failed(env):
    env.context.integrations["heygen"].fail = True
    result = await _generate_avatar_video(env, "s", "Boom", None, None)
    assert "failed" in result.lower()
    job = (await env.context.stores.videos.list())[0]
    assert job.status is VideoStatus.FAILED
    assert "heygen exploded" in (job.error or "")


async def test_deny_all_blocks_generation(env):
    env.context.approval.policy = ApprovalPolicy.DENY_ALL
    result = await _generate_voiceover(env, "script", "Denied Video")
    assert result.startswith("denied:")
    assert await env.context.stores.videos.list() == []
    assert env.context.integrations["elevenlabs"].calls == []

    result = await _generate_avatar_video(env, "script", "Denied Avatar", None, None)
    assert result.startswith("denied:")
    assert env.context.integrations["heygen"].calls == []


async def test_list_avatars(env):
    assert "ava-1" in await _list_heygen_avatars(env)


# ---------------------------------------------------------------------------
# YouTube uploader
# ---------------------------------------------------------------------------


async def _ready_job(env, tmp_path_name: str = "ready.mp4") -> VideoJob:
    video = env.context.assets_dir / tmp_path_name
    video.write_bytes(b"fake-mp4")
    job = VideoJob(
        kind=VideoKind.AVATAR, title="Ready", status=VideoStatus.READY,
        assets={"video": str(video)},
    )
    await env.context.stores.videos.upsert(job)
    return job


async def test_upload_flow_calls_composio_and_marks_uploaded(env):
    job = await _ready_job(env)
    result = await _upload_to_youtube(env, job.id, "Title", "Desc", "a, b", "private")
    composio = env.context.integrations["composio"]
    assert len(composio.calls) == 1
    group, tool, args = composio.calls[0]
    assert (group, tool) == ("youtube", "YOUTUBE_UPLOAD_VIDEO")
    assert args["title"] == "Title"
    assert args["tags"] == ["a", "b"]
    assert args["privacyStatus"] == "private"
    assert args["video_file"] == job.assets["video"]

    stored = await env.context.stores.videos.get(job.id)
    assert stored.status is VideoStatus.UPLOADED
    assert stored.youtube_url == "https://youtube.com/watch?v=abc123"
    assert "uploaded" in result


async def test_upload_denied_leaves_job_ready(env):
    env.context.approval.policy = ApprovalPolicy.DENY_ALL
    job = await _ready_job(env)
    result = await _upload_to_youtube(env, job.id, "T", "D", "x")
    assert result.startswith("denied:")
    assert env.context.integrations["composio"].calls == []
    stored = await env.context.stores.videos.get(job.id)
    assert stored.status is VideoStatus.READY  # job not sent


async def test_upload_rejects_non_ready_job(env):
    job = VideoJob(kind=VideoKind.FACELESS, title="Not done", status=VideoStatus.PLANNED)
    await env.context.stores.videos.upsert(job)
    result = await _upload_to_youtube(env, job.id, "T", "D", "x")
    assert "not uploadable" in result
    assert env.context.integrations["composio"].calls == []


# ---------------------------------------------------------------------------
# Motion graphics
# ---------------------------------------------------------------------------


async def test_motion_graphics_scaffold_write_render(env):
    result = await _scaffold_remotion_project(env, "promo-video")
    job = (await env.context.stores.videos.list())[0]
    assert job.kind is VideoKind.MOTION_GRAPHICS
    assert job.status is VideoStatus.GENERATING_ASSETS
    project = Path(job.assets["project_dir"])
    assert project.is_dir()
    assert job.id in result

    write = await _write_remotion_file(env, job.id, "src/Root.tsx", "export const x = 1;")
    assert "Wrote" in write
    assert await _read_remotion_file(env, job.id, "src/Root.tsx") == "export const x = 1;"

    # import a voiceover into public/
    mp3 = env.context.assets_dir / "voice.mp3"
    mp3.write_bytes(b"fake-mp3")
    imported = await _import_asset(env, job.id, str(mp3), "voice.mp3")
    assert (project / "public" / "voice.mp3").read_bytes() == b"fake-mp3"
    assert "staticFile" in imported

    rendered = await _render_remotion_video(env, job.id, "Main")
    fresh = await env.context.stores.videos.get(job.id)
    assert fresh.status is VideoStatus.READY
    assert Path(fresh.assets["video"]).exists()
    assert env.context.integrations["remotion"].rendered == [(project, "Main")]
    assert "ready" in rendered


async def test_import_asset_refuses_outside_assets_dir(env, tmp_path):
    await _scaffold_remotion_project(env, "safe")
    job = (await env.context.stores.videos.list())[0]
    outside = tmp_path / "outside.mp3"
    outside.write_bytes(b"nope")
    result = await _import_asset(env, job.id, str(outside), "outside.mp3")
    assert "Refusing" in result
    result = await _import_asset(env, job.id, str(outside), "../escape.mp3")
    assert "Invalid public_name" in result
