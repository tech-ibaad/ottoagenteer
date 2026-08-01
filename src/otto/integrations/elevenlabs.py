"""ElevenLabs text-to-speech integration.

Wraps the official async SDK (``elevenlabs>=2.x``). With
:class:`~elevenlabs.AsyncElevenLabs`, ``text_to_speech.convert`` is an
async generator yielding audio byte chunks, which we stream straight to a
destination file.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import structlog
from elevenlabs import AsyncElevenLabs

from otto.config.settings import ElevenLabsSettings
from otto.core.errors import ConfigurationError, IntegrationError
from otto.core.retry import with_retries
from otto.integrations.base import Integration

logger = structlog.get_logger("otto.integrations.elevenlabs")


class ElevenLabsIntegration(Integration):
    """Synthesize speech and enumerate available voices."""

    name = "elevenlabs"

    def __init__(self, settings: ElevenLabsSettings) -> None:
        self._settings = settings
        self._client: AsyncElevenLabs | None = None

    # -- lifecycle -----------------------------------------------------------

    async def start(self) -> None:
        if self._client is not None:
            return
        if self._settings.api_key is None:
            raise ConfigurationError("ElevenLabs is not configured: set OTTO_ELEVENLABS__API_KEY.")
        self._client = AsyncElevenLabs(api_key=self._settings.api_key.get_secret_value())

    async def aclose(self) -> None:
        self._client = None

    async def health_check(self) -> bool:
        if self._settings.api_key is None:
            return False
        try:
            await self.list_voices()
        except Exception:  # noqa: BLE001 — health checks report, never raise
            return False
        return True

    # -- API -----------------------------------------------------------------

    async def synthesize(
        self,
        text: str,
        *,
        voice_id: str | None = None,
        model_id: str | None = None,
        output_format: str | None = None,
        dest: Path,
    ) -> Path:
        """Convert ``text`` to speech, streaming audio chunks to ``dest``."""
        assert self._client is not None, "call start() first"
        voice = voice_id or self._settings.default_voice_id
        model = model_id or self._settings.model_id
        fmt = output_format or self._settings.output_format

        async def _convert() -> Path:
            assert self._client is not None
            dest.parent.mkdir(parents=True, exist_ok=True)
            written = 0
            try:
                with dest.open("wb") as fh:
                    async for chunk in self._client.text_to_speech.convert(
                        voice,
                        text=text,
                        model_id=model,
                        output_format=fmt,
                    ):
                        fh.write(chunk)
                        written += len(chunk)
            except Exception as exc:
                if isinstance(exc, IntegrationError):
                    raise
                raise IntegrationError(
                    f"ElevenLabs synthesis failed: {exc}",
                    service="elevenlabs",
                    retryable=True,
                ) from exc
            if written == 0:
                raise IntegrationError(
                    "ElevenLabs returned no audio data", service="elevenlabs", retryable=True
                )
            logger.info("elevenlabs_audio_written", dest=str(dest), bytes=written)
            return dest

        return await with_retries(_convert, op_name="elevenlabs.synthesize", max_attempts=3)

    async def list_voices(self) -> list[dict[str, str]]:
        """Return available voices as ``{"voice_id", "name"}`` dicts."""
        assert self._client is not None, "call start() first"

        async def _search() -> list[dict[str, str]]:
            assert self._client is not None
            response = await self._client.voices.search()
            raw: Any = getattr(response, "voices", None) or []
            voices: list[dict[str, str]] = []
            for voice in raw:
                voice_id = getattr(voice, "voice_id", None)
                name = getattr(voice, "name", None)
                if voice_id:
                    voices.append({"voice_id": str(voice_id), "name": str(name or voice_id)})
            return voices

        return await with_retries(_search, op_name="elevenlabs.list_voices", max_attempts=2)
