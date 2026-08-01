"""Unit tests for the ElevenLabs integration."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr

from otto.config.settings import ElevenLabsSettings
from otto.core.errors import IntegrationError
from otto.integrations.elevenlabs import ElevenLabsIntegration


class _FakeTTS:
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.calls: list[dict[str, Any]] = []

    def convert(self, voice_id: str, **kwargs: Any) -> AsyncIterator[bytes]:
        self.calls.append({"voice_id": voice_id, **kwargs})

        async def _gen() -> AsyncIterator[bytes]:
            for chunk in self.chunks:
                yield chunk

        return _gen()


class _FakeVoices:
    async def search(self, **kwargs: Any) -> Any:
        return SimpleNamespace(
            voices=[
                SimpleNamespace(voice_id="v1", name="Rachel"),
                SimpleNamespace(voice_id="v2", name=None),
                SimpleNamespace(voice_id=None, name="ignored"),
            ]
        )


def _integration(tts: _FakeTTS) -> ElevenLabsIntegration:
    integration = ElevenLabsIntegration(ElevenLabsSettings(api_key=SecretStr("el-key")))
    integration._client = SimpleNamespace(text_to_speech=tts, voices=_FakeVoices())  # type: ignore[assignment]
    return integration


async def test_synthesize_writes_chunks(tmp_path: Path) -> None:
    tts = _FakeTTS([b"abc", b"def"])
    integration = _integration(tts)
    dest = tmp_path / "audio" / "out.mp3"
    result = await integration.synthesize("hello", dest=dest)
    assert result == dest
    assert dest.read_bytes() == b"abcdef"
    call = tts.calls[0]
    assert call["voice_id"] == "21m00Tcm4TlvDq8ikWAM"
    assert call["text"] == "hello"
    assert call["model_id"] == "eleven_multilingual_v2"
    assert call["output_format"] == "mp3_44100_128"


async def test_synthesize_overrides(tmp_path: Path) -> None:
    tts = _FakeTTS([b"x"])
    integration = _integration(tts)
    await integration.synthesize(
        "hi", voice_id="v9", model_id="m1", output_format="pcm_16000", dest=tmp_path / "a.raw"
    )
    call = tts.calls[0]
    assert (call["voice_id"], call["model_id"], call["output_format"]) == (
        "v9",
        "m1",
        "pcm_16000",
    )


async def test_synthesize_empty_audio_raises(tmp_path: Path) -> None:
    integration = _integration(_FakeTTS([]))
    with pytest.raises(IntegrationError):
        await integration.synthesize("hello", dest=tmp_path / "empty.mp3")


async def test_list_voices() -> None:
    integration = _integration(_FakeTTS([]))
    voices = await integration.list_voices()
    assert voices == [
        {"voice_id": "v1", "name": "Rachel"},
        {"voice_id": "v2", "name": "v2"},
    ]
