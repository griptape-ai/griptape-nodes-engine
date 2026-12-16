"""Build Pydantic AI realtime (speech-to-speech) models from a user's own provider key.

Realtime needs a persistent websocket to the provider, which Griptape Cloud's chat endpoint does not
offer, so these models connect straight to the provider with the user's key.
"""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING

from pydantic_ai.providers.elevenlabs import ElevenLabsProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.realtime.elevenlabs import ElevenLabsRealtimeModel, ElevenLabsRealtimeModelSettings
from pydantic_ai.realtime.openai import OpenAIRealtimeModel, OpenAIRealtimeModelSettings

if TYPE_CHECKING:
    from pydantic_ai.realtime import RealtimeModel


class RealtimeProviderID(StrEnum):
    OPENAI = "openai"
    ELEVENLABS = "elevenlabs"


DEFAULT_REALTIME_MODELS = {
    RealtimeProviderID.OPENAI: "gpt-realtime",
    RealtimeProviderID.ELEVENLABS: "eleven_realtime_v1_mini",
}


def build_realtime_model(
    provider: RealtimeProviderID, api_key: str, model_name: str | None = None, voice: str | None = None
) -> RealtimeModel:
    """Return a realtime model for ``provider`` authenticated with ``api_key``.

    ``model_name`` and ``voice`` fall back to the provider's defaults when empty.
    """
    resolved_name = model_name or DEFAULT_REALTIME_MODELS[provider]
    if provider == RealtimeProviderID.ELEVENLABS:
        elevenlabs_settings = ElevenLabsRealtimeModelSettings()
        if voice:
            elevenlabs_settings["elevenlabs_voice"] = voice
        return ElevenLabsRealtimeModel(
            resolved_name,
            provider=ElevenLabsProvider(api_key=api_key),  # type: ignore[arg-type]
            settings=elevenlabs_settings,
        )
    openai_settings = OpenAIRealtimeModelSettings()
    if voice:
        openai_settings["openai_voice"] = voice
    return OpenAIRealtimeModel(resolved_name, provider=OpenAIProvider(api_key=api_key), settings=openai_settings)
