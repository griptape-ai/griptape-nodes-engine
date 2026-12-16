"""Build Pydantic AI realtime (speech-to-speech) models from a user's own provider key.

Realtime needs a persistent websocket to the provider, which Griptape Cloud's chat endpoint does not
offer, so these models connect straight to the provider with the user's key.
"""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING

from pydantic_ai.providers.elevenlabs import ElevenLabsProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.realtime import TurnDetection
from pydantic_ai.realtime.elevenlabs import ElevenLabsRealtimeModel, ElevenLabsRealtimeModelSettings
from pydantic_ai.realtime.openai import OpenAIRealtimeModel, OpenAIRealtimeModelSettings

if TYPE_CHECKING:
    from pydantic_ai.realtime import RealtimeModel


class RealtimeProviderID(StrEnum):
    OPENAI = "openai"
    ELEVENLABS = "elevenlabs"
    # A server on the user's own machine or network that speaks OpenAI's realtime protocol.
    LOCAL = "local"


DEFAULT_REALTIME_MODELS = {
    RealtimeProviderID.OPENAI: "gpt-realtime",
    RealtimeProviderID.ELEVENLABS: "eleven_realtime_v1_mini",
    RealtimeProviderID.LOCAL: "local",
}

# Where Hugging Face speech-to-speech listens unless told otherwise.
DEFAULT_LOCAL_BASE_URL = "http://127.0.0.1:8765/v1"

# ElevenLabs ends a call after 10 minutes unless told otherwise. It bills per connected minute, so the cap also
# limits what a call left open by mistake costs.
ELEVENLABS_MAX_CALL_SECONDS = 1800

# The OpenAI client will not start without a key, and most local servers check none.
_LOCAL_PLACEHOLDER_KEY = "local"


def normalize_local_base_url(value: str) -> str:
    """The HTTP base URL of a local server's OpenAI-style API, from what the user typed.

    Accepts the base URL (``http://127.0.0.1:8765/v1``) as well as the realtime endpoint copied from a server's
    startup log (``ws://127.0.0.1:8765/v1/realtime``).
    """
    url = value.strip().rstrip("/").removesuffix("/realtime")
    if url.startswith("wss://"):
        return f"https://{url.removeprefix('wss://')}"
    if url.startswith("ws://"):
        return f"http://{url.removeprefix('ws://')}"
    return url


def build_realtime_model(  # noqa: PLR0913, PLR0917
    provider: RealtimeProviderID,
    api_key: str,
    model_name: str | None = None,
    voice: str | None = None,
    sensitivity: str | None = None,
    base_url: str | None = None,
) -> RealtimeModel:
    """Return a realtime model for ``provider`` authenticated with ``api_key``.

    ``model_name`` and ``voice`` fall back to the provider's defaults when empty. ``sensitivity`` is how readily the
    provider decides the user is speaking: ``low``, ``medium`` or ``high``. ``medium`` and empty leave the provider's
    own setting alone. ``base_url`` is where the ``local`` provider's server listens, which defaults to the Hugging Face server's
    address, and ``api_key`` may be empty for it. A local server keeps its own voice detection settings whatever ``sensitivity`` says.
    """
    resolved_name = model_name or DEFAULT_REALTIME_MODELS[provider]
    turn_detection: TurnDetection | None = None
    if sensitivity in ("low", "high") and provider != RealtimeProviderID.LOCAL:
        turn_detection = TurnDetection(sensitivity=sensitivity)  # type: ignore[typeddict-item]
    if provider == RealtimeProviderID.ELEVENLABS:
        elevenlabs_settings = ElevenLabsRealtimeModelSettings(
            elevenlabs_max_duration_seconds=ELEVENLABS_MAX_CALL_SECONDS
        )
        if voice:
            elevenlabs_settings["elevenlabs_voice"] = voice
        if turn_detection is not None:
            elevenlabs_settings["turn_detection"] = turn_detection
        return ElevenLabsRealtimeModel(
            resolved_name,
            provider=ElevenLabsProvider(api_key=api_key),  # type: ignore[arg-type]
            settings=elevenlabs_settings,
        )
    openai_settings = OpenAIRealtimeModelSettings()
    if voice:
        openai_settings["openai_voice"] = voice
    if turn_detection is not None:
        openai_settings["turn_detection"] = turn_detection
    if provider == RealtimeProviderID.LOCAL:
        openai_provider = OpenAIProvider(
            api_key=api_key or _LOCAL_PLACEHOLDER_KEY,
            base_url=normalize_local_base_url(base_url or DEFAULT_LOCAL_BASE_URL),
        )
    else:
        openai_provider = OpenAIProvider(api_key=api_key)
    return OpenAIRealtimeModel(resolved_name, provider=openai_provider, settings=openai_settings)
