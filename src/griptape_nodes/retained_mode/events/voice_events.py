"""Requests and events for voice chat: talking to the chat agent with a microphone.

A voice session is a live speech-to-speech conversation on a chat thread. The editor opens one with
``StartVoiceSessionRequest``, streams the microphone to it with ``SendVoiceAudioRequest``, and plays
the ``VoiceAudioEvent`` chunks it receives. Audio is mono 16-bit PCM, base64 encoded, at the sample
rates the start result reports.
"""

import logging
from dataclasses import dataclass, field
from typing import Any, Literal

from griptape_nodes.retained_mode.events.agent_events import ToolApprovalDecision
from griptape_nodes.retained_mode.events.base_events import (
    ExecutionPayload,
    RequestPayload,
    ResultPayloadFailure,
    ResultPayloadSuccess,
    WorkflowNotAlteredMixin,
)
from griptape_nodes.retained_mode.events.payload_registry import PayloadRegistry

VoiceSessionState = Literal["listening", "ended", "error"]


@dataclass
@PayloadRegistry.register
class StartVoiceSessionRequest(RequestPayload):
    """Open a voice session on a chat thread.

    Use when: The user presses the microphone button in the chat panel.

    Needs the ``realtime_voice`` beta feature and the API key of the voice provider chosen in the chat
    settings (``agent.voice_provider``) saved as a secret.

    Args:
        thread_id: Chat thread the conversation is added to. A thread can have one voice session or
            one running reply at a time.
        additional_mcp_servers: Names of the user's MCP servers whose tools the agent can use, as in
            ``RunAgentRequest``.
        library_mcp_servers: Names of library MCP servers whose tools the agent can use, as in
            ``RunAgentRequest``.
        provider_name: Chat provider the agent's requests run on, as in ``RunAgentRequest``. The voice
            provider only speaks and listens, and hands each request to this chat agent. ``None`` uses the
            active provider.
        model_name: Model on that provider, as in ``RunAgentRequest``. ``None`` uses the provider's own.

    Results: StartVoiceSessionResultSuccess | StartVoiceSessionResultFailure
    """

    thread_id: str
    additional_mcp_servers: list[str] = field(default_factory=list)
    library_mcp_servers: list[str] = field(default_factory=list)
    provider_name: str | None = None
    model_name: str | None = None


@dataclass
@PayloadRegistry.register
class StartVoiceSessionResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The voice session is connected and listening.

    Args:
        session_id: Pass to ``SendVoiceAudioRequest`` and ``StopVoiceSessionRequest``.
        thread_id: Thread the session belongs to.
        provider: Voice provider in use, for display.
        input_sample_rate: Sample rate in Hz the microphone audio must be sent at.
        output_sample_rate: Sample rate in Hz of the ``VoiceAudioEvent`` audio.
    """

    session_id: str
    thread_id: str
    provider: str
    input_sample_rate: int
    output_sample_rate: int


@dataclass
@PayloadRegistry.register
class StartVoiceSessionResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The voice session could not start.

    Common causes: the beta feature is off, the provider's API key is missing or refused, or the thread
    is already busy.
    """


@dataclass
@PayloadRegistry.register
class SendVoiceAudioRequest(RequestPayload):
    """Send a chunk of microphone audio to a voice session.

    Args:
        session_id: Session from ``StartVoiceSessionResultSuccess``.
        audio: Base64 of mono 16-bit little-endian PCM at the session's ``input_sample_rate``.

    The result is not broadcast, and a failure is logged at debug level, since the editor sends many of these a
    second and keeps sending until it hears that the call ended.
    """

    session_id: str
    audio: str
    broadcast_result: bool = field(default=False, kw_only=True)
    failure_log_level: int | None = field(default=logging.DEBUG, kw_only=True)


@dataclass
@PayloadRegistry.register
class SendVoiceAudioResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The audio was passed to the session."""


@dataclass
@PayloadRegistry.register
class SendVoiceAudioResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The audio was not sent. Common causes: the session has ended or the audio is not valid base64."""


@dataclass
@PayloadRegistry.register
class StopVoiceSessionRequest(RequestPayload):
    """Hang up a voice session. The conversation is saved to its thread.

    Args:
        session_id: Session to end.
    """

    session_id: str


@dataclass
@PayloadRegistry.register
class StopVoiceSessionResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The session ended and its conversation was saved to the thread."""


@dataclass
@PayloadRegistry.register
class StopVoiceSessionResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The session could not be ended. Common cause: no session with that id is open."""


@dataclass
@PayloadRegistry.register
class ResolveVoiceToolApprovalsRequest(RequestPayload):
    """Answer the tool calls a voice session is waiting on.

    Use when: The user picks "Approve once", "Approve for conversation" or "Deny" on an approval card that
    came from a ``VoiceToolApprovalEvent``. The agent carries on talking with the answer.

    Args:
        session_id: Session that asked.
        decisions: One decision per call in the event. A call may be left out only when an "Approve for
            conversation" decision in the same request already covers its ``grant_keys``.

    Results: ResolveVoiceToolApprovalsResultSuccess | ResolveVoiceToolApprovalsResultFailure
    """

    session_id: str
    decisions: list[ToolApprovalDecision]


@dataclass
@PayloadRegistry.register
class ResolveVoiceToolApprovalsResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The agent received the answers."""


@dataclass
@PayloadRegistry.register
class ResolveVoiceToolApprovalsResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The answers were not accepted.

    Common causes: the agent is not waiting on that call any more, or a waiting call was left unanswered.
    """


@dataclass
@PayloadRegistry.register
class ListVoicesRequest(RequestPayload):
    """List the voices a voice provider offers, so the editor can let the user search and pick one.

    Use when: Filling the voice picker in the chat settings.

    Args:
        provider: ``elevenlabs``, ``openai``, ``xai`` or ``google_cloud``. Defaults to the provider chosen in the
            chat settings.

    Results: ListVoicesResultSuccess | ListVoicesResultFailure
    """

    provider: str | None = None


@dataclass
@PayloadRegistry.register
class ListVoicesResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The provider's voices, sorted by name.

    Args:
        provider: The provider the voices belong to.
        voices: One dict per voice with ``id`` (what to save under ``agent.voice_names``), ``name``, ``category``
            (for example ``premade`` or ``cloned``, empty when the provider has none), ``description``
            (empty when there is none) and ``preview_url`` (a sample the editor can play, empty when there
            is none).
    """

    provider: str
    voices: list[dict[str, str]]


@dataclass
@PayloadRegistry.register
class ListVoicesResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The voices could not be listed.

    Common causes: no API key saved, the provider refused it, or the provider could not be reached.
    """


@dataclass
@PayloadRegistry.register
class PreviewVoiceRequest(RequestPayload):
    """Generate a short spoken sample of a voice, for providers that offer no sample of their own.

    Use when: The user presses play next to a voice in the chat settings and the voice list gave it no ``preview_url``.

    Args:
        provider: The voice provider. Only ``google_cloud`` generates samples.
        voice: The ``id`` of the voice, as listed by ``ListVoicesRequest``.

    Results: PreviewVoiceResultSuccess | PreviewVoiceResultFailure
    """

    provider: str
    voice: str


@dataclass
@PayloadRegistry.register
class PreviewVoiceResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """A spoken sample of the voice.

    Args:
        audio_url: The sample as a ``data:audio/wav;base64,...`` URL the editor can play directly.
    """

    audio_url: str


@dataclass
@PayloadRegistry.register
class PreviewVoiceResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The sample could not be generated.

    Common causes: no Google login, a project that has not turned on Vertex AI, or a voice name Google does not know.
    """


@dataclass
class VoiceExecutionPayload(ExecutionPayload):
    """Base class for live payloads from a voice session, broadcast to every connected client.

    Args:
        session_id: Session this payload belongs to.
        thread_id: Chat thread of the session, matching the thread on the agent's other events.
    """

    session_id: str
    thread_id: str


@dataclass
@PayloadRegistry.register
class VoiceAudioEvent(VoiceExecutionPayload):
    """A chunk of the agent's spoken reply.

    Args:
        audio: Base64 of mono 16-bit little-endian PCM at the session's ``output_sample_rate``.
    """

    audio: str


@dataclass
@PayloadRegistry.register
class VoiceTranscriptEvent(VoiceExecutionPayload):
    """What was said so far in one turn of the conversation.

    Args:
        turn_id: Identifies the turn. A later event with the same ``turn_id`` replaces the earlier
            transcript, so render the latest one.
        speaker: Who is speaking.
        transcript: Everything said in this turn so far.
        is_final: ``True`` once the turn is complete.
    """

    turn_id: str
    speaker: Literal["user", "assistant"]
    transcript: str
    is_final: bool


@dataclass
@PayloadRegistry.register
class VoiceInterruptedEvent(VoiceExecutionPayload):
    """The user spoke over the agent. Clients should discard audio they have queued but not played."""


@dataclass
@PayloadRegistry.register
class VoiceSessionStateEvent(VoiceExecutionPayload):
    """The session's state changed.

    Args:
        state: ``listening`` once connected, ``ended`` after a hang-up or when the editor stopped sending audio,
            ``error`` when the session failed or the provider closed the connection.
        message: Artist-readable reason, set for ``error``.
    """

    state: VoiceSessionState
    message: str | None = None


@dataclass
@PayloadRegistry.register
class VoiceToolApprovalEvent(VoiceExecutionPayload):
    """The agent wants to run tools that need the user's approval, and is waiting for the answer.

    Show the same approval card as for a text reply, and answer with ``ResolveVoiceToolApprovalsRequest``.

    Args:
        approvals: One dict per call with ``tool_call_id``, ``tool_name``, ``args`` (JSON of the arguments),
            ``grant_keys`` (what "Approve for conversation" allows), ``workflow_name`` and
            ``switches_workflow``, as in ``pending_approvals`` of a text reply.
    """

    approvals: list[dict[str, Any]]
