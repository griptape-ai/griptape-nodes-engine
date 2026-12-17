"""Tests for the spoken samples of Gemini voices."""

from __future__ import annotations

import io
import wave
from types import SimpleNamespace
from typing import Any

import pytest

from griptape_nodes.agents.pydantic_ai import voice_preview
from griptape_nodes.agents.pydantic_ai.voice_preview import (
    GEMINI_TTS_MODEL,
    NoSampleAudioError,
    synthesize_gemini_voice_sample,
)

_TWO_SAMPLES = b"\x01\x00\x02\x00"
_CALL_RATE = 16000


def _response(data: bytes | None, mime_type: str = "audio/L16;codec=pcm;rate=24000") -> SimpleNamespace:
    inline = SimpleNamespace(data=data, mime_type=mime_type)
    part = SimpleNamespace(inline_data=inline)
    return SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]))])


class _FakeModels:
    def __init__(self, response: Any) -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []

    async def generate_content(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return self.response


def _use_client(monkeypatch: pytest.MonkeyPatch, response: Any) -> _FakeModels:
    models = _FakeModels(response)
    client = SimpleNamespace(aio=SimpleNamespace(models=models))
    seen: list[tuple[str | None, str | None]] = []

    def fake_provider(project: str | None = None, location: str | None = None) -> Any:
        seen.append((project, location))
        return SimpleNamespace(client=client)

    monkeypatch.setattr(voice_preview, "build_google_cloud_provider", fake_provider)
    models.seen = seen  # type: ignore[attr-defined]
    return models


class TestSynthesizeGeminiVoiceSample:
    @pytest.mark.asyncio
    async def test_returns_a_wav_at_the_rate_google_sent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _use_client(monkeypatch, _response(_TWO_SAMPLES, f"audio/L16;codec=pcm;rate={_CALL_RATE}"))

        wav = await synthesize_gemini_voice_sample("Puck")

        with wave.open(io.BytesIO(wav)) as reader:
            assert reader.getframerate() == _CALL_RATE
            assert reader.getnchannels() == 1
            assert reader.readframes(reader.getnframes()) == _TWO_SAMPLES

    @pytest.mark.asyncio
    async def test_assumes_24_khz_when_google_names_no_rate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _use_client(monkeypatch, _response(_TWO_SAMPLES, "audio/L16"))

        wav = await synthesize_gemini_voice_sample("Puck")

        with wave.open(io.BytesIO(wav)) as reader:
            assert reader.getframerate() == 24000  # noqa: PLR2004

    @pytest.mark.asyncio
    async def test_asks_the_tts_model_for_the_chosen_voice_in_the_chosen_project(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        models = _use_client(monkeypatch, _response(_TWO_SAMPLES))

        await synthesize_gemini_voice_sample("Kore", "my-project", "europe-west4")

        call = models.calls[0]
        assert call["model"] == GEMINI_TTS_MODEL
        assert "Kore" in call["contents"]
        voice_config = call["config"].speech_config.voice_config.prebuilt_voice_config
        assert voice_config.voice_name == "Kore"
        assert models.seen == [("my-project", "europe-west4")]  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "response",
        [
            SimpleNamespace(candidates=None),
            SimpleNamespace(candidates=[]),
            SimpleNamespace(candidates=[SimpleNamespace(content=None)]),
            _response(None),
            _response(b""),
        ],
    )
    async def test_says_so_when_no_audio_comes_back(self, monkeypatch: pytest.MonkeyPatch, response: Any) -> None:
        _use_client(monkeypatch, response)

        with pytest.raises(NoSampleAudioError, match="Puck"):
            await synthesize_gemini_voice_sample("Puck")
