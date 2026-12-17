"""Spoken samples of Gemini voices, made with Gemini's text-to-speech model on Google Cloud (Vertex AI).

Google offers no ready-made sample of a Gemini Live voice, so the voice picker asks for one to be generated.
Each sample is saved on disk, so a voice is only synthesized once.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import wave
from typing import TYPE_CHECKING

from google.genai import types

from griptape_nodes.agents.pydantic_ai.realtime import build_google_cloud_provider

if TYPE_CHECKING:
    from pathlib import Path

logger = logging.getLogger("griptape_nodes")

GEMINI_TTS_MODEL = "gemini-2.5-flash-tts"

# What Google names its voices. Only a name of this shape is used as a file name, so a typed voice
# can never point outside the cache folder.
_CACHEABLE_VOICE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_SAMPLE_RATE_PATTERN = re.compile(r"rate=(\d+)")
_DEFAULT_SAMPLE_RATE = 24000
_SAMPLE_WIDTH_BYTES = 2


class NoSampleAudioError(Exception):
    """Google answered the request but sent no audio."""


async def cached_gemini_voice_sample(voice: str, project: str | None, location: str | None, cache_dir: Path) -> bytes:
    """Return the saved sample of ``voice`` from ``cache_dir``, synthesizing and saving it the first time.

    A voice name that is not a plain Google voice name is synthesized every time, and a sample that cannot be
    saved is still returned. Raises what ``synthesize_gemini_voice_sample`` raises.
    """
    if not _CACHEABLE_VOICE.fullmatch(voice):
        return await synthesize_gemini_voice_sample(voice, project, location)

    path = cache_dir / GEMINI_TTS_MODEL / f"{voice}.wav"
    try:
        return await asyncio.to_thread(path.read_bytes)
    except OSError:
        # Not saved yet, or not readable. Either way the sample is made again.
        pass

    wav = await synthesize_gemini_voice_sample(voice, project, location)
    try:
        await asyncio.to_thread(_save_atomically, path, wav)
    except OSError as e:
        logger.warning("Could not save the sample of the voice %s to %s: %s", voice, path, e)
    return wav


async def synthesize_gemini_voice_sample(voice: str, project: str | None = None, location: str | None = None) -> bytes:
    """Return a short WAV recording of ``voice`` introducing itself.

    Raises the errors ``build_google_cloud_provider`` raises for a missing project or login, ``google.genai`` errors
    when Google refuses or cannot be reached, and ``NoSampleAudioError`` when no audio comes back.
    """
    # Building the provider looks up the user's Google login, which can wait on the network.
    client = (await asyncio.to_thread(build_google_cloud_provider, project, location)).client
    config = types.GenerateContentConfig(
        response_modalities=["AUDIO"],
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice))
        ),
    )
    response = await client.aio.models.generate_content(
        model=GEMINI_TTS_MODEL, contents=f"Hi, I'm {voice}. Let's build something together.", config=config
    )

    no_audio = f"Google Cloud returned no audio for the voice {voice}."
    if not response.candidates:
        raise NoSampleAudioError(no_audio)
    content = response.candidates[0].content
    if content is None or not content.parts:
        raise NoSampleAudioError(no_audio)
    inline = content.parts[0].inline_data
    if inline is None or not inline.data:
        raise NoSampleAudioError(no_audio)

    sample_rate = _DEFAULT_SAMPLE_RATE
    match = _SAMPLE_RATE_PATTERN.search(inline.mime_type or "")
    if match:
        sample_rate = int(match.group(1))
    return _wav_from_pcm(inline.data, sample_rate)


def _save_atomically(path: Path, data: bytes) -> None:
    """Write ``data`` so a reader never finds half of it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".partial")
    partial.write_bytes(data)
    partial.replace(path)


def _wav_from_pcm(pcm: bytes, sample_rate: int) -> bytes:
    """Wrap mono 16-bit PCM in a WAV header so a browser can play it."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(_SAMPLE_WIDTH_BYTES)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)
    return buffer.getvalue()
