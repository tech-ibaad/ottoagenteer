"""HeyGen avatar-video integration (API v3).

Uses HeyGen's v3 REST API (v2 sunsets 2026-10-31): ``x-api-key`` auth, a
flat ``POST /v3/videos`` body for avatar videos, and polling
``GET /v3/videos/{id}`` until the render completes. Completed videos expose
a short-lived presigned ``video_url`` which :meth:`download_video` streams
to disk.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import structlog

from otto.config.settings import HeyGenSettings
from otto.core.errors import ConfigurationError, IntegrationError, RateLimitError
from otto.core.retry import with_retries
from otto.integrations.base import Integration

logger = structlog.get_logger("otto.integrations.heygen")


class HeyGenIntegration(Integration):
    """Create avatar videos, poll them to completion, and download results."""

    name = "heygen"

    def __init__(self, settings: HeyGenSettings) -> None:
        self._settings = settings
        self._http: httpx.AsyncClient | None = None

    # -- lifecycle -----------------------------------------------------------

    async def start(self) -> None:
        if self._http is not None:
            return
        if self._settings.api_key is None:
            raise ConfigurationError("HeyGen is not configured: set OTTO_HEYGEN__API_KEY.")
        self._http = httpx.AsyncClient(
            base_url=self._settings.base_url,
            headers={"x-api-key": self._settings.api_key.get_secret_value()},
            timeout=60.0,
        )

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def health_check(self) -> bool:
        if self._settings.api_key is None:
            return False
        try:
            await self.list_avatars()
        except Exception:  # noqa: BLE001 — health checks report, never raise
            return False
        return True

    # -- API -----------------------------------------------------------------

    async def list_avatars(self) -> list[dict[str, Any]]:
        data = await self._request("GET", "/v3/avatars")
        avatars = data.get("avatars", data.get("data", []))
        return list(avatars) if isinstance(avatars, list) else []

    async def list_voices(self) -> list[dict[str, Any]]:
        data = await self._request("GET", "/v3/voices")
        voices = data.get("voices", data.get("data", []))
        return list(voices) if isinstance(voices, list) else []

    async def create_avatar_video(
        self,
        *,
        script: str,
        avatar_id: str | None = None,
        voice_id: str | None = None,
        title: str | None = None,
        resolution: str = "1080p",
        aspect_ratio: str = "16:9",
        background_color: str | None = None,
    ) -> str:
        """Submit an avatar video render; returns the HeyGen video_id."""
        avatar = avatar_id or self._settings.default_avatar_id
        voice = voice_id or self._settings.default_voice_id
        if not avatar or not voice:
            raise ConfigurationError(
                "HeyGen avatar_id/voice_id missing: pass them explicitly or set "
                "OTTO_HEYGEN__DEFAULT_AVATAR_ID and OTTO_HEYGEN__DEFAULT_VOICE_ID."
            )
        body: dict[str, Any] = {
            "type": "avatar",
            "avatar_id": avatar,
            "voice_id": voice,
            "script": script,
            "resolution": resolution,
            "aspect_ratio": aspect_ratio,
        }
        if title is not None:
            body["title"] = title
        if background_color is not None:
            body["background_color"] = background_color
        data = await self._request("POST", "/v3/videos", json=body)
        video_id = data.get("video_id") or (data.get("data") or {}).get("video_id")
        if not video_id:
            raise IntegrationError(
                f"HeyGen response had no video_id: {str(data)[:300]}", service="heygen"
            )
        logger.info("heygen_video_created", video_id=video_id)
        return str(video_id)

    async def wait_for_video(
        self, video_id: str, *, on_status: Callable[[str], None] | None = None
    ) -> str:
        """Poll until the render finishes; returns the presigned video URL."""
        elapsed = 0.0
        while elapsed <= self._settings.poll_timeout_seconds:
            data = await self._request("GET", f"/v3/videos/{video_id}")
            nested = data.get("data")
            record: dict[str, Any] = nested if isinstance(nested, dict) else data
            status = str(record.get("status", "unknown"))
            if on_status is not None:
                on_status(status)
            if status == "completed":
                url = record.get("video_url")
                if not url:
                    raise IntegrationError(
                        f"HeyGen video {video_id} completed without a video_url",
                        service="heygen",
                    )
                logger.info("heygen_video_ready", video_id=video_id)
                return str(url)
            if status == "failed":
                raise IntegrationError(
                    f"HeyGen video {video_id} failed: "
                    f"{record.get('failure_message') or record.get('error') or 'unknown error'}",
                    service="heygen",
                    retryable=False,
                )
            await asyncio.sleep(self._settings.poll_interval_seconds)
            elapsed += self._settings.poll_interval_seconds
        raise IntegrationError(
            f"HeyGen video {video_id} did not finish within "
            f"{self._settings.poll_timeout_seconds:.0f}s",
            service="heygen",
            retryable=False,
        )

    async def download_video(self, url: str, dest: Path) -> Path:
        """Stream a completed video from its presigned URL to ``dest``."""
        assert self._http is not None, "call start() first"

        async def _download() -> Path:
            assert self._http is not None
            dest.parent.mkdir(parents=True, exist_ok=True)
            # Presigned URL: absolute, no auth headers needed (or wanted).
            async with (
                httpx.AsyncClient(timeout=300.0) as client,
                client.stream("GET", url) as response,
            ):
                if response.status_code >= 400:
                    raise IntegrationError(
                        f"HeyGen video download failed with HTTP {response.status_code}",
                        service="heygen",
                        status_code=response.status_code,
                        retryable=response.status_code >= 500,
                    )
                with dest.open("wb") as fh:
                    async for chunk in response.aiter_bytes():
                        fh.write(chunk)
            return dest

        return await with_retries(_download, op_name="heygen.download_video")

    # -- internals -------------------------------------------------------------

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        assert self._http is not None, "call start() first"

        async def _call() -> dict[str, Any]:
            assert self._http is not None
            response = await self._http.request(method, path, **kwargs)
            if response.status_code == 429:
                retry_after: float | None = None
                header = response.headers.get("Retry-After")
                if header is not None:
                    try:
                        retry_after = float(header)
                    except ValueError:
                        retry_after = None
                raise RateLimitError(
                    f"HeyGen rate limited {method} {path}",
                    service="heygen",
                    retry_after=retry_after,
                )
            if response.status_code >= 400:
                raise IntegrationError(
                    f"HeyGen {method} {path} failed with HTTP {response.status_code}: "
                    f"{response.text[:400]}",
                    service="heygen",
                    status_code=response.status_code,
                    retryable=response.status_code >= 500,
                )
            body = response.json()
            return body if isinstance(body, dict) else {"data": body}

        return await with_retries(_call, op_name=f"heygen.{method}.{path}")
