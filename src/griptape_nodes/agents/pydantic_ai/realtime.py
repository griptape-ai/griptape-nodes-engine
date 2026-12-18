"""Build Pydantic AI realtime (speech-to-speech) models from a user's own provider key.

Realtime needs a persistent websocket to the provider, which Griptape Cloud's chat endpoint does not
offer, so these models connect straight to the provider with the user's key.
"""

from __future__ import annotations

import os
from enum import StrEnum
from typing import TYPE_CHECKING

from pydantic_ai.providers.elevenlabs import ElevenLabsProvider
from pydantic_ai.providers.google_cloud import GoogleCloudProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.providers.xai import XaiProvider
from pydantic_ai.realtime import TurnDetection
from pydantic_ai.realtime.elevenlabs import ElevenLabsRealtimeModel, ElevenLabsRealtimeModelSettings
from pydantic_ai.realtime.google import GoogleRealtimeModel, GoogleRealtimeModelSettings
from pydantic_ai.realtime.openai import OpenAIRealtimeModel, OpenAIRealtimeModelSettings
from pydantic_ai.realtime.xai import XaiRealtimeModel, XaiRealtimeModelSettings

if TYPE_CHECKING:
    from pydantic_ai.realtime import RealtimeModel


class RealtimeProviderID(StrEnum):
    OPENAI = "openai"
    ELEVENLABS = "elevenlabs"
    XAI = "xai"
    GOOGLE_CLOUD = "google_cloud"


DEFAULT_REALTIME_MODELS = {
    RealtimeProviderID.OPENAI: "gpt-realtime",
    RealtimeProviderID.ELEVENLABS: "eleven_realtime_v1_mini",
    RealtimeProviderID.XAI: "grok-voice-latest",
    RealtimeProviderID.GOOGLE_CLOUD: "gemini-3.8-live",
}

# Where Gemini Live is reached on Google Cloud when the user names no location.
DEFAULT_GOOGLE_CLOUD_LOCATION = "us-central1"

# ElevenLabs ends a call after 10 minutes unless told otherwise. It bills per connected minute, so the cap also
# limits what a call left open by mistake costs.
ELEVENLABS_MAX_CALL_SECONDS = 1800


def build_google_cloud_realtime_model(
    model_name: str | None = None,
    voice: str | None = None,
    sensitivity: str | None = None,
    project: str | None = None,
    location: str | None = None,
) -> RealtimeModel:
    """Return a Gemini Live model on Google Cloud (Vertex AI), signed in with the user's own Google login.

    No key is involved. Google's Application Default Credentials supply the login, for example from
    ``gcloud auth application-default login``. ``project`` falls back to ``GOOGLE_CLOUD_PROJECT`` and then to the
    project of the login. ``location`` falls back to ``GOOGLE_CLOUD_LOCATION`` and then to
    :data:`DEFAULT_GOOGLE_CLOUD_LOCATION`. The other arguments are as for :func:`build_realtime_model`.
    Raises ``ValueError`` when no project can be found.
    """
    settings = GoogleRealtimeModelSettings()
    if voice:
        settings["google_voice"] = voice
    turn_detection = _turn_detection(sensitivity)
    if turn_detection is not None:
        settings["turn_detection"] = turn_detection
    google_provider = build_google_cloud_provider(project, location)
    return GoogleRealtimeModel(
        model_name or DEFAULT_REALTIME_MODELS[RealtimeProviderID.GOOGLE_CLOUD],
        provider=google_provider,
        settings=settings,
    )


def build_google_cloud_provider(project: str | None = None, location: str | None = None) -> GoogleCloudProvider:
    """Return the Google Cloud (Vertex AI) provider, signed in with Application Default Credentials.

    ``project`` falls back to ``GOOGLE_CLOUD_PROJECT`` and then to the project of the login. ``location`` falls back
    to ``GOOGLE_CLOUD_LOCATION`` and then to :data:`DEFAULT_GOOGLE_CLOUD_LOCATION`. Raises ``ValueError`` when no
    project can be found, and ``DefaultCredentialsError`` when there is no login.
    """
    # An explicit location keeps an API key in the environment from switching the call to Express Mode.
    return GoogleCloudProvider(
        project=project or None,
        location=location or os.getenv("GOOGLE_CLOUD_LOCATION") or DEFAULT_GOOGLE_CLOUD_LOCATION,
    )


def build_realtime_model(
    provider: RealtimeProviderID,
    api_key: str,
    model_name: str | None = None,
    voice: str | None = None,
    sensitivity: str | None = None,
) -> RealtimeModel:
    """Return a realtime model for ``provider`` authenticated with ``api_key``.

    ``model_name`` and ``voice`` fall back to the provider's defaults when empty. ``sensitivity`` is how readily the
    provider decides the user is speaking: ``low``, ``medium`` or ``high``. ``medium`` and empty leave the provider's
    own setting alone.
    """
    resolved_name = model_name or DEFAULT_REALTIME_MODELS[provider]
    turn_detection = _turn_detection(sensitivity)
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
    if provider == RealtimeProviderID.XAI:
        xai_settings = XaiRealtimeModelSettings()
        if voice:
            xai_settings["xai_voice"] = voice
        if turn_detection is not None:
            xai_settings["turn_detection"] = turn_detection
        return XaiRealtimeModel(resolved_name, provider=XaiProvider(api_key=api_key), settings=xai_settings)
    openai_settings = OpenAIRealtimeModelSettings()
    if voice:
        openai_settings["openai_voice"] = voice
    if turn_detection is not None:
        openai_settings["turn_detection"] = turn_detection
    return OpenAIRealtimeModel(resolved_name, provider=OpenAIProvider(api_key=api_key), settings=openai_settings)


def _turn_detection(sensitivity: str | None) -> TurnDetection | None:
    if sensitivity in ("low", "high"):
        return TurnDetection(sensitivity=sensitivity)  # type: ignore[typeddict-item]
    return None
