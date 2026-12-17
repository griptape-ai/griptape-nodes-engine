"""Spoken samples of Gemini voices, made with Gemini's text-to-speech model on Google Cloud (Vertex AI).

Google offers no ready-made sample of a Gemini Live voice, so the voice picker asks for one to be generated.
"""

from __future__ import annotations

import io
import re
import wave

from google.genai import types

from griptape_nodes.agents.pydantic_ai.realtime import build_google_cloud_provider

GEMINI_TTS_MODEL = "gemini-2.5-flash-tts"

_SAMPLE_RATE_PATTERN = re.compile(r"rate=(\d+)")
_DEFAULT_SAMPLE_RATE = 24000
_SAMPLE_WIDTH_BYTES = 2


class NoSampleAudioError(Exception):
    """Google answered the request but sent no audio."""


async def synthesize_gemini_voice_sample(voice: str, project: str | None = None, location: str | None = None) -> bytes:
    """Return a short WAV recording of ``voice`` introducing itself.

    Raises the errors ``build_google_cloud_provider`` raises for a missing project or login, ``google.genai`` errors
    when Google refuses or cannot be reached, and ``NoSampleAudioError`` when no audio comes back.
    """
    client = build_google_cloud_provider(project, location).client
    config = types.GenerateContentConfig(
        response_modalities=["AUDIO"],
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice))
        ),
    )
    response = await client.aio.models.generate_content(
        model=GEMINI_TTS_MODEL, contents=f"Hi, I'm {voice}. Let's build something together.", config=config
    )

    candidates = response.candidates or []
    content = candidates[0].content if candidates else None
    parts = (content.parts if content else None) or []
    inline = parts[0].inline_data if parts else None
    if inline is None or not inline.data:
        msg = f"Google Cloud returned no audio for the voice {voice}."
        raise NoSampleAudioError(msg)

    match = _SAMPLE_RATE_PATTERN.search(inline.mime_type or "")
    sample_rate = int(match.group(1)) if match else _DEFAULT_SAMPLE_RATE
    return _wav_from_pcm(inline.data, sample_rate)


def _wav_from_pcm(pcm: bytes, sample_rate: int) -> bytes:
    """Wrap mono 16-bit PCM in a WAV header so a browser can play it."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(_SAMPLE_WIDTH_BYTES)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)
    return buffer.getvalue()
