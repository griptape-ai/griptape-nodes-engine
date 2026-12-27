"""Voice chat: live speech-to-speech sessions on a chat thread.

A session borrows the chat agent's tools and instructions from the ``AgentManager``, connects straight
to the voice provider with the user's own API key, and relays audio and transcripts to the editor as
execution events. Hanging up saves the conversation to the chat thread as ordinary text messages.
"""

from __future__ import annotations

import array
import asyncio
import base64
import binascii
import dataclasses
import logging
import math
import re
import textwrap
import typing
import uuid
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

import httpx
import httpx2
from google.auth.exceptions import DefaultCredentialsError, GoogleAuthError, RefreshError
from google.genai import errors as genai_errors
from pydantic_ai.capabilities import HandleDeferredToolCalls
from pydantic_ai.exceptions import UserError
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    ModelRequest,
    ModelResponse,
    RealtimeInputSpeechEndEvent,
    RealtimeInputSpeechStartEvent,
    RealtimeResponseInterruptedEvent,
    RealtimeSessionErrorEvent,
    RealtimeTurnCompleteEvent,
    RetryPromptPart,
    SpeechPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.realtime import RealtimeError
from pydantic_ai.realtime.openai import KnownOpenAIRealtimeVoiceName
from pydantic_ai.tools import DeferredToolResults, ToolApproved, ToolDenied

from griptape_nodes.agents.pydantic_ai.mcp_servers import grant_keys_for_call, waiting_calls_can_switch_workflow
from griptape_nodes.agents.pydantic_ai.realtime import (
    ELEVENLABS_MAX_CALL_SECONDS,
    RealtimeProviderID,
    build_google_cloud_realtime_model,
    build_realtime_model,
)
from griptape_nodes.agents.pydantic_ai.runner import pending_approvals_for
from griptape_nodes.agents.pydantic_ai.voice_preview import NoSampleAudioError, cached_gemini_voice_sample
from griptape_nodes.retained_mode.beta_features import REALTIME_VOICE, is_beta_enabled
from griptape_nodes.retained_mode.engine import EngineScoped
from griptape_nodes.retained_mode.events.agent_events import AgentToolCallEvent, AgentToolResultEvent
from griptape_nodes.retained_mode.events.base_events import ExecutionEvent, ExecutionGriptapeNodeEvent, ResultPayload
from griptape_nodes.retained_mode.events.voice_events import (
    ListVoicesRequest,
    ListVoicesResultFailure,
    ListVoicesResultSuccess,
    PreviewVoiceRequest,
    PreviewVoiceResultFailure,
    PreviewVoiceResultSuccess,
    ResolveVoiceToolApprovalsRequest,
    ResolveVoiceToolApprovalsResultFailure,
    ResolveVoiceToolApprovalsResultSuccess,
    SendVoiceAudioRequest,
    SendVoiceAudioResultFailure,
    SendVoiceAudioResultSuccess,
    StartVoiceSessionRequest,
    StartVoiceSessionResultFailure,
    StartVoiceSessionResultSuccess,
    StopVoiceSessionRequest,
    StopVoiceSessionResultFailure,
    StopVoiceSessionResultSuccess,
    VoiceAudioEvent,
    VoiceInterruptedEvent,
    VoiceSessionStateEvent,
    VoiceToolApprovalEvent,
    VoiceTranscriptEvent,
)
from griptape_nodes.retained_mode.managers.agent_manager import plan_tool_approvals
from griptape_nodes.retained_mode.request_handlers import handles
from griptape_nodes.utils.engine_dirs import engine_data_dir

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from pydantic_ai.messages import ModelMessage, ModelRequestPart, ModelResponsePart
    from pydantic_ai.realtime import RealtimeSession
    from pydantic_ai.tools import DeferredToolRequests, RunContext

    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.managers.agent_manager import VoiceAgentSetup
    from griptape_nodes.retained_mode.managers.event_manager import EventManager
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

logger = logging.getLogger("griptape_nodes")

VOICE_PROVIDER_CONFIG_KEY = "agent.voice_provider"
# Each provider keeps its own voice and model, under its id: agent.voice_names.elevenlabs, and so on.
VOICE_MODELS_CONFIG_KEY = "agent.voice_models"
VOICE_NAMES_CONFIG_KEY = "agent.voice_names"
VOICE_SENSITIVITY_CONFIG_KEY = "agent.voice_interrupt_sensitivity"
VOICE_GOOGLE_PROJECT_CONFIG_KEY = "agent.voice_google_project"
VOICE_GOOGLE_LOCATION_CONFIG_KEY = "agent.voice_google_location"
DEFAULT_SENSITIVITY = "medium"
DEFAULT_VOICE_PROVIDER = RealtimeProviderID.ELEVENLABS

_PROVIDER_LABELS = {
    RealtimeProviderID.ELEVENLABS: "ElevenLabs",
    RealtimeProviderID.OPENAI: "OpenAI",
    RealtimeProviderID.XAI: "xAI",
    RealtimeProviderID.GOOGLE_CLOUD: "Google Cloud",
}
_PROVIDER_SECRET_NAMES = {
    RealtimeProviderID.ELEVENLABS: "ELEVEN_LABS_API_KEY",
    RealtimeProviderID.OPENAI: "OPENAI_API_KEY",
    # The same secret the Grok nodes read, so a user who set those up already has it.
    RealtimeProviderID.XAI: "GROK_API_KEY",
    # Google Cloud has no entry: it signs in with the Google login on this computer, not with a key.
}
# xAI documents only its default voice and has no endpoint that lists voices. Any other voice, including a
# cloned one, is typed by its ID.
_XAI_VOICES = ("eve",)
# Folder under the engine's data directory that keeps the generated voice samples.
_VOICE_SAMPLES_DIR = "voice_samples"
# What a call to Google Cloud raises when it has no login or project, is refused, or cannot be reached.
_GOOGLE_CALL_ERRORS = (genai_errors.APIError, GoogleAuthError, ValueError, OSError, httpx.HTTPError)
# The Gemini Live voices Google lists for Vertex AI. Google has others, which can be typed by name.
_GOOGLE_VOICES = ("Aoede", "Charon", "Fenrir", "Kore", "Leda", "Orus", "Puck", "Zephyr")

_STOP_TIMEOUT_SECONDS = 10.0
_CONNECT_TIMEOUT_SECONDS = 30.0
# The editor sends microphone audio all through a call. Once it stops for this long, the editor is gone: the
# page was reloaded or closed, or the connection dropped. The call ends instead of running on to the provider's
# own limit, which holds the thread and bills for the connection.
_EDITOR_SILENCE_SECONDS = 15.0
# How long the user must keep making voice-like sound, by sensitivity, before the agent stops talking.
_INTERRUPT_GATE_MS = {"low": 500, "medium": 300, "high": 0}
# Average loudness of a 16-bit sample, out of 32767, above which a short slice of microphone audio counts as
# voice, and the share of a chunk's slices that must be that loud for the chunk to count. Speech fills most
# of a 100 ms chunk. A key click is loud for a few milliseconds only.
_VOICED_RMS = 400
_SUB_WINDOWS = 10
_VOICED_SHARE = 0.6
_ELEVENLABS_API_URL = "https://api.elevenlabs.io"
_LIST_VOICES_TIMEOUT_SECONDS = 15.0
_VOICES_PAGE_SIZE = 100
_MAX_VOICE_PAGES = 20
_TOOL_RESULT_LIMIT = 20_000
# How much of a tool call's arguments or result the debug log keeps.
_TOOL_LOG_LIMIT = 600
_THREAD_TITLE_WIDTH = 50
_AUTH_FAILURE = re.compile(r"\b(?:401|4001)\b|authentication|unauthorized|(?:incorrect|invalid) api key", re.IGNORECASE)


@dataclass
class _SessionRates:
    input_sample_rate: int
    output_sample_rate: int


@dataclass
class _SpeechGate:
    """Decides whether sound the provider heard as speech lasted long enough to interrupt the agent.

    The provider reports a speech start for a key click as readily as for a word. The microphone audio
    tells them apart: a word keeps the level up for a while, a click does not.
    """

    required_ms: int
    voiced_ms: int = 0
    candidate: bool = False

    def hear(self, audio: bytes, sample_rate: int) -> None:
        """Count a stretch of microphone audio towards, or away from, the time the user has been speaking."""
        samples = array.array("h")
        samples.frombytes(audio[: len(audio) - len(audio) % samples.itemsize])
        if sample_rate <= 0 or len(samples) < _SUB_WINDOWS:
            return
        window = len(samples) // _SUB_WINDOWS
        voiced_windows = sum(
            1 for index in range(_SUB_WINDOWS) if _rms(samples[index * window : (index + 1) * window]) >= _VOICED_RMS
        )
        chunk_ms = round(1000 * len(samples) / sample_rate)
        if voiced_windows / _SUB_WINDOWS >= _VOICED_SHARE:
            self.voiced_ms = min(self.voiced_ms + chunk_ms, self.required_ms * 2)
        else:
            self.voiced_ms = max(self.voiced_ms - chunk_ms, 0)

    def passed(self) -> bool:
        """Whether the provider heard speech and it has lasted long enough to count."""
        return self.candidate and self.voiced_ms >= self.required_ms


@dataclass
class _PendingApproval:
    """Tool calls the agent is waiting on, and the answer the user's decisions will resolve."""

    calls: list[ToolCallPart]
    answer: asyncio.Future[DeferredToolResults]


@dataclass
class _LiveVoiceSession:
    """One open voice session and the handles used to feed and end it."""

    session_id: str
    provider: RealtimeProviderID
    setup: VoiceAgentSetup
    emit: Callable[[Any], None]
    ready: asyncio.Future[_SessionRates]
    stop_requested: asyncio.Event = field(default_factory=asyncio.Event)
    reply_generating: bool = False
    gate: _SpeechGate = field(default_factory=lambda: _SpeechGate(0))
    granted: frozenset[str] = frozenset()
    pending_approvals: list[_PendingApproval] = field(default_factory=list)
    audio_seen: asyncio.Event = field(default_factory=asyncio.Event)
    session: RealtimeSession | None = None
    task: asyncio.Task[None] | None = None


class _VoiceStartError(Exception):
    """A call could not be set up. The message says why, in words the user can act on."""


class VoiceManager(EngineScoped):
    """Owns the open voice sessions."""

    def __init__(self, event_manager: EventManager | None = None, *, engine: Engine | None = None) -> None:
        super().__init__(engine)
        self._sessions: dict[str, _LiveVoiceSession] = {}
        if event_manager is not None:
            event_manager.register_request_handlers(self)

    @handles(StartVoiceSessionRequest)
    async def on_handle_start_voice_session_request(
        self, request: StartVoiceSessionRequest, workflow: WorkflowRuntime | None = None
    ) -> ResultPayload:
        if not is_beta_enabled(REALTIME_VOICE, self.engine.config_manager):
            details = (
                f"Attempted to start voice chat on thread {request.thread_id}. "
                "Failed because the Voice chat beta feature is turned off. Turn it on in the Beta settings."
            )
            return StartVoiceSessionResultFailure(result_details=details)

        provider_value = self.engine.config_manager.get_config_value(
            VOICE_PROVIDER_CONFIG_KEY, default=DEFAULT_VOICE_PROVIDER.value
        )
        try:
            provider = RealtimeProviderID(provider_value)
        except ValueError:
            details = (
                f"Attempted to start voice chat on thread {request.thread_id}. "
                f"Failed because the voice provider '{provider_value}' is not supported. "
                "Choose ElevenLabs, OpenAI, xAI or Google Cloud in the chat settings."
            )
            return StartVoiceSessionResultFailure(result_details=details)

        label = _PROVIDER_LABELS[provider]
        secret_name = _PROVIDER_SECRET_NAMES.get(provider)
        sensitivity = self.engine.config_manager.get_config_value(
            VOICE_SENSITIVITY_CONFIG_KEY, default=DEFAULT_SENSITIVITY
        )
        if sensitivity not in _INTERRUPT_GATE_MS:
            sensitivity = DEFAULT_SENSITIVITY
        try:
            # Google's login lookup can wait on the network, so it runs off the event loop.
            model = await asyncio.to_thread(self._build_model, provider, sensitivity)
        except _VoiceStartError as e:
            details = f"Attempted to start voice chat on thread {request.thread_id}. Failed because {e}"
            return StartVoiceSessionResultFailure(result_details=details)

        setup = await self._claim_agent(request, workflow)
        if isinstance(setup, StartVoiceSessionResultFailure):
            return setup

        live = _LiveVoiceSession(
            session_id=uuid.uuid4().hex,
            provider=provider,
            setup=setup,
            emit=self._emitter(workflow),
            ready=asyncio.get_running_loop().create_future(),
            gate=_SpeechGate(required_ms=_INTERRUPT_GATE_MS[sensitivity]),
        )
        # A chat turn checks the latest grants itself, so a call it still asks about needs the user's answer.
        setup.resolve_deferred = lambda requests: self._ask_for_approval(live, requests.approvals)
        task = asyncio.create_task(self._run_session(live, model))
        live.task = task
        try:
            rates = await asyncio.wait_for(asyncio.shield(live.ready), timeout=_CONNECT_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            # Nothing can stop a session that was never registered, and the provider bills while it is open.
            task.cancel()
            raise
        except Exception as e:
            if live.ready.done():
                reason = self._explain_failure(e, label, secret_name)
            else:
                task.cancel()
                reason = (
                    f"{label} did not answer within {_CONNECT_TIMEOUT_SECONDS:.0f} seconds. "
                    "Check your internet connection and try again."
                )
            details = f"Attempted to start voice chat on thread {setup.thread_id}. Failed because {reason}"
            logger.warning(details)
            return StartVoiceSessionResultFailure(result_details=details)

        self._sessions[live.session_id] = live
        return StartVoiceSessionResultSuccess(
            session_id=live.session_id,
            thread_id=setup.thread_id,
            provider=label,
            input_sample_rate=rates.input_sample_rate,
            output_sample_rate=rates.output_sample_rate,
            result_details=f"Voice chat connected through {label}.",
        )

    @handles(SendVoiceAudioRequest)
    async def on_handle_send_voice_audio_request(self, request: SendVoiceAudioRequest) -> ResultPayload:
        live = self._sessions.get(request.session_id)
        if live is None or live.session is None:
            details = (
                f"Attempted to send microphone audio to voice session {request.session_id}. "
                "Failed because that session is not open."
            )
            return SendVoiceAudioResultFailure(result_details=details)

        try:
            audio = base64.b64decode(request.audio, validate=True)
        except binascii.Error:
            details = (
                f"Attempted to send microphone audio to voice session {request.session_id}. "
                "Failed because the audio was not valid base64."
            )
            return SendVoiceAudioResultFailure(result_details=details)

        live.audio_seen.set()
        live.gate.hear(audio, live.session.audio_input_sample_rate)
        try:
            await live.session.send_audio(audio)
        except (RealtimeError, UserError):
            # The call ended, either closed by the provider or after the session failed. The editor learns that
            # from the session state, so each chunk it still sends gets a short answer in place of a traceback.
            details = (
                f"Attempted to send microphone audio to voice session {request.session_id}. "
                "Failed because the voice provider has closed the connection."
            )
            return SendVoiceAudioResultFailure(result_details=details)
        if live.gate.passed():
            live.gate.candidate = False
            await self._interrupt_reply(live, live.session)
        return SendVoiceAudioResultSuccess(result_details="Audio sent.")

    @handles(StopVoiceSessionRequest)
    async def on_handle_stop_voice_session_request(self, request: StopVoiceSessionRequest) -> ResultPayload:
        live = self._sessions.get(request.session_id)
        if live is None or live.task is None:
            details = f"Attempted to stop voice session {request.session_id}. Failed because that session is not open."
            return StopVoiceSessionResultFailure(result_details=details)

        live.stop_requested.set()
        try:
            await asyncio.wait_for(asyncio.shield(live.task), timeout=_STOP_TIMEOUT_SECONDS)
        except TimeoutError:
            # A call that will not close still holds the provider connection open, and the provider bills for it.
            live.task.cancel()
            details = (
                f"Attempted to stop voice session {request.session_id}. "
                f"Failed because it did not finish closing within {_STOP_TIMEOUT_SECONDS:.0f} seconds, "
                "so the connection was dropped."
            )
            return StopVoiceSessionResultFailure(result_details=details)

        return StopVoiceSessionResultSuccess(result_details="Voice chat ended and saved to the conversation.")

    @handles(ResolveVoiceToolApprovalsRequest)
    async def on_handle_resolve_voice_tool_approvals_request(
        self, request: ResolveVoiceToolApprovalsRequest
    ) -> ResultPayload:
        live = self._sessions.get(request.session_id)
        if live is None:
            details = (
                f"Attempted to answer an approval request on voice session {request.session_id}. "
                "Failed because that session is not open."
            )
            return ResolveVoiceToolApprovalsResultFailure(result_details=details)

        answered_ids = {decision.tool_call_id for decision in request.decisions}
        pending = next(
            (item for item in live.pending_approvals if answered_ids & {call.tool_call_id for call in item.calls}),
            None,
        )
        if pending is None or pending.answer.done():
            details = (
                f"Attempted to answer an approval request on voice session {request.session_id}. "
                "Failed because the agent is not waiting on those calls. They may already have been answered."
            )
            return ResolveVoiceToolApprovalsResultFailure(result_details=details)

        try:
            plan = plan_tool_approvals(
                pending.calls,
                request.decisions,
                live.granted,
                in_chat_workflow=live.setup.deps.in_chat_workflow()
                and not waiting_calls_can_switch_workflow(pending.calls),
            )
        except ValueError as e:
            return ResolveVoiceToolApprovalsResultFailure(result_details=str(e))

        if plan.granted != live.granted:
            live.granted = plan.granted
            live.setup.thread_storage.update_thread_metadata(live.setup.thread_id, tool_grants=sorted(plan.granted))
        pending.answer.set_result(plan.results)
        return ResolveVoiceToolApprovalsResultSuccess(result_details="The agent has your answer.")

    @handles(ListVoicesRequest)
    async def on_handle_list_voices_request(self, request: ListVoicesRequest) -> ResultPayload:
        provider_value = request.provider or self.engine.config_manager.get_config_value(
            VOICE_PROVIDER_CONFIG_KEY, default=DEFAULT_VOICE_PROVIDER.value
        )
        try:
            provider = RealtimeProviderID(provider_value)
        except ValueError:
            details = (
                f"Attempted to list voices. Failed because the voice provider '{provider_value}' is not supported. "
                "Choose ElevenLabs, OpenAI, xAI or Google Cloud."
            )
            return ListVoicesResultFailure(result_details=details)

        fixed_names = _fixed_voice_names(provider)
        if fixed_names is not None:
            voices = [
                {"id": name, "name": name, "category": "", "description": "", "preview_url": ""} for name in fixed_names
            ]
            return ListVoicesResultSuccess(
                provider=provider.value,
                voices=voices,
                result_details=f"Found {len(voices)} {_PROVIDER_LABELS[provider]} voices.",
            )

        secret_name = _PROVIDER_SECRET_NAMES[provider]
        api_key = self.engine.secrets_manager.get_secret(secret_name, should_error_on_not_found=False)
        if not api_key:
            details = (
                "Attempted to list ElevenLabs voices. Failed because no ElevenLabs API key was found. "
                f"Add your ElevenLabs API key as a secret named {secret_name} in Settings, then try again."
            )
            return ListVoicesResultFailure(result_details=details)

        try:
            voices = await _fetch_elevenlabs_voices(api_key)
        except httpx2.HTTPStatusError as e:
            details = f"Attempted to list ElevenLabs voices. Failed because {_explain_voices_status(e, secret_name)}"
            return ListVoicesResultFailure(result_details=details)
        except httpx2.RequestError as e:
            details = (
                "Attempted to list ElevenLabs voices. Failed because ElevenLabs could not be reached. "
                f"Check your internet connection and try again. ({e})"
            )
            return ListVoicesResultFailure(result_details=details)

        return ListVoicesResultSuccess(
            provider=provider.value, voices=voices, result_details=f"Found {len(voices)} ElevenLabs voices."
        )

    @handles(PreviewVoiceRequest)
    async def on_handle_preview_voice_request(self, request: PreviewVoiceRequest) -> ResultPayload:
        voice = request.voice.strip()
        if request.provider != RealtimeProviderID.GOOGLE_CLOUD.value or not voice:
            details = (
                f"Attempted to preview the voice '{voice}' from provider '{request.provider}'. "
                "Failed because only a named Google Cloud voice has a sample to generate."
            )
            return PreviewVoiceResultFailure(result_details=details)

        config = self.engine.config_manager
        project = config.get_config_value(VOICE_GOOGLE_PROJECT_CONFIG_KEY, default="").strip() or None
        location = config.get_config_value(VOICE_GOOGLE_LOCATION_CONFIG_KEY, default="").strip() or None
        try:
            wav = await cached_gemini_voice_sample(voice, project, location, engine_data_dir() / _VOICE_SAMPLES_DIR)
        except NoSampleAudioError as e:
            return PreviewVoiceResultFailure(
                result_details=f"Attempted to preview the voice {voice}. Failed because {e}"
            )
        except _GOOGLE_CALL_ERRORS as e:
            reason = self._explain_failure(e, _PROVIDER_LABELS[RealtimeProviderID.GOOGLE_CLOUD], None)
            return PreviewVoiceResultFailure(
                result_details=f"Attempted to preview the voice {voice}. Failed because {reason}"
            )

        audio_url = "data:audio/wav;base64," + base64.b64encode(wav).decode("ascii")
        return PreviewVoiceResultSuccess(
            audio_url=audio_url, result_details=f"Generated a sample of the {voice} voice."
        )

    async def _claim_agent(
        self, request: StartVoiceSessionRequest, workflow: WorkflowRuntime | None
    ) -> VoiceAgentSetup | StartVoiceSessionResultFailure:
        """Take the thread for the call and build its agent, or say why the call cannot start."""
        try:
            setup = await self.engine.agent_manager.prepare_voice_agent(
                request.thread_id,
                workflow,
                mcp_server_names=request.additional_mcp_servers,
                library_mcp_server_names=request.library_mcp_servers,
                provider_name=request.provider_name,
                model_name=request.model_name,
            )
        except ValueError:
            # The only thing it rejects a thread for is that the conversation is archived.
            details = (
                f"Attempted to start voice chat on thread {request.thread_id}. "
                "Failed because the conversation is archived. Unarchive it, then try again."
            )
            return StartVoiceSessionResultFailure(result_details=details)
        if setup is None:
            details = (
                f"Attempted to start voice chat on thread {request.thread_id}. "
                "Failed because the agent is already replying or talking on this conversation. "
                "Wait for it to finish, or stop it, and try again."
            )
            return StartVoiceSessionResultFailure(result_details=details)
        return setup

    def _build_model(self, provider: RealtimeProviderID, sensitivity: str) -> Any:
        """Build the realtime model for ``provider`` from the saved settings and secrets.

        Raises ``_VoiceStartError`` with a reason the user can act on when the provider cannot be set up.
        """
        label = _PROVIDER_LABELS[provider]
        secret_name = _PROVIDER_SECRET_NAMES.get(provider)
        config = self.engine.config_manager
        model_name = config.get_config_value(f"{VOICE_MODELS_CONFIG_KEY}.{provider.value}", default="") or None
        voice = config.get_config_value(f"{VOICE_NAMES_CONFIG_KEY}.{provider.value}", default="").strip() or None

        if secret_name is None:
            project = config.get_config_value(VOICE_GOOGLE_PROJECT_CONFIG_KEY, default="").strip() or None
            location = config.get_config_value(VOICE_GOOGLE_LOCATION_CONFIG_KEY, default="").strip() or None
            try:
                return build_google_cloud_realtime_model(model_name, voice, sensitivity, project, location)
            except (ValueError, DefaultCredentialsError) as e:
                raise _VoiceStartError(self._explain_failure(e, label, secret_name)) from e

        api_key = self.engine.secrets_manager.get_secret(secret_name, should_error_on_not_found=False)
        if not api_key:
            msg = (
                f"no {label} API key was found. Add your {label} API key as a secret named "
                f"{secret_name} in Settings, then try again."
            )
            raise _VoiceStartError(msg)
        return build_realtime_model(provider, api_key, model_name, voice, sensitivity)

    async def _run_session(self, live: _LiveVoiceSession, model: Any) -> None:
        """Hold the provider connection open until the user hangs up or the connection fails."""
        setup = live.setup
        failure: str | None = None
        connected = False
        try:
            live.granted = setup.deps.granted

            async def resolve_deferred(_ctx: RunContext[Any], requests: DeferredToolRequests) -> DeferredToolResults:
                return await self._resolve_deferred(live, requests)

            realtime = setup.agent.realtime(
                model,
                deps=setup.deps,
                toolsets=setup.toolsets,
                capabilities=[HandleDeferredToolCalls(handler=resolve_deferred)],
                message_history=setup.message_history,
            )
            try:
                async with realtime.session() as session:
                    live.session = session
                    live.ready.set_result(
                        _SessionRates(session.audio_input_sample_rate, session.audio_output_sample_rate)
                    )
                    connected = True
                    logger.info(
                        "Voice session %s: connected to %s, model %s",
                        live.session_id,
                        _PROVIDER_LABELS[live.provider],
                        getattr(model, "model_name", "unknown"),
                    )
                    self._emit_state(live, "listening")
                    failure = await self._relay(live, session)
            finally:
                # A call that dies, at its length limit or on a dropped connection, still keeps what was said.
                # It is saved after the session closes, so a request the chat agent was working on has been
                # cancelled and its paused tool calls closed first. Saved earlier, the spoken turns would land
                # after those unanswered calls.
                save_failure = self._keep_conversation(live)
                if save_failure is not None and failure is None:
                    failure = save_failure
        except Exception as e:
            if not connected:
                live.ready.set_exception(e)
                return
            failure = self._explain_session_failure(e)
            logger.exception("Voice session %s failed.", live.session_id)
        finally:
            for pending in live.pending_approvals:
                pending.answer.cancel()
            # Off the list before the slow part, so no audio or stop request reaches a session that is closing.
            self._sessions.pop(live.session_id, None)
            try:
                await setup.release()
            finally:
                # The editor must hear the call is over even when giving the tools back failed.
                if connected and failure is not None:
                    self._emit_state(live, "error", failure)
                elif connected:
                    self._emit_state(live, "ended")

    async def _resolve_deferred(self, live: _LiveVoiceSession, requests: DeferredToolRequests) -> DeferredToolResults:
        """Answer the voice agent's own calls that need approval: grants cover some, the user's card answers the rest.

        The voice agent's deps keep the grants from when the call started, so grants given since are applied
        here. Like the gate's own check, they count only while the calls act on the chat's workflow.
        """
        approvals: dict[str, bool | ToolApproved | ToolDenied] = {}
        waiting: list[ToolCallPart] = []
        in_chat_workflow = live.setup.deps.in_chat_workflow()
        for call in requests.approvals:
            grant_keys = grant_keys_for_call(call.tool_name, call.args_as_dict())
            if in_chat_workflow and grant_keys and live.granted.issuperset(grant_keys):
                approvals[call.tool_call_id] = ToolApproved()
            else:
                waiting.append(call)

        if waiting:
            answered = await self._ask_for_approval(live, waiting)
            approvals.update(answered.approvals)

        return DeferredToolResults(approvals=approvals)

    async def _ask_for_approval(self, live: _LiveVoiceSession, calls: list[ToolCallPart]) -> DeferredToolResults:
        """Show the user an approval card for ``calls`` and wait for the answer."""
        pending = _PendingApproval(calls=calls, answer=asyncio.get_running_loop().create_future())
        live.pending_approvals.append(pending)
        logger.info(
            "Voice session %s: waiting for the user to answer an approval card for %s",
            live.session_id,
            ", ".join(call.tool_name for call in calls),
        )
        workflow_name = live.setup.other_workflow_name()
        live.emit(
            VoiceToolApprovalEvent(
                session_id=live.session_id,
                thread_id=live.setup.thread_id,
                approvals=[
                    asdict(dataclasses.replace(approval, workflow_name=workflow_name))
                    for approval in pending_approvals_for(calls)
                ],
            )
        )
        try:
            answered = await pending.answer
        finally:
            live.pending_approvals.remove(pending)
        logger.info("Voice session %s: the user answered the approval card", live.session_id)
        return answered

    async def _relay(self, live: _LiveVoiceSession, session: RealtimeSession) -> str | None:
        """Pass audio, transcripts and tool activity to the editor until the session ends.

        Returns why the session ended when the user did not ask for it, otherwise ``None``.
        """
        stop = asyncio.create_task(self._wait_for_stop(live))
        editor_gone = asyncio.create_task(self._wait_for_editor_to_leave(live))
        streams = [
            asyncio.create_task(self._relay_audio(live, session)),
            asyncio.create_task(self._relay_transcripts(live, session)),
            asyncio.create_task(self._relay_events(live, session)),
        ]
        tasks = [stop, editor_gone, *streams]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            # Also on cancellation, which `asyncio.wait` does not pass on to the tasks it waits for.
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        if stop in done:
            return None
        if editor_gone in done:
            # Nobody is there to hear a reason, so this ends like a hang-up and the conversation is saved.
            logger.info(
                "Voice session %s: the editor sent no audio for a while, so the call was ended", live.session_id
            )
            return None
        for task in done:
            error = task.exception()
            if error is not None:
                raise error
        return "The voice connection closed."

    async def _wait_for_stop(self, live: _LiveVoiceSession) -> None:
        await live.stop_requested.wait()

    async def _wait_for_editor_to_leave(self, live: _LiveVoiceSession) -> None:
        while True:
            live.audio_seen.clear()
            try:
                await asyncio.wait_for(live.audio_seen.wait(), timeout=_EDITOR_SILENCE_SECONDS)
            except TimeoutError:
                return

    async def _relay_audio(self, live: _LiveVoiceSession, session: RealtimeSession) -> None:
        async for chunk in session.stream_audio():
            if not live.reply_generating:
                logger.info("Voice session %s: the agent started a reply", live.session_id)
            live.reply_generating = True
            live.emit(
                VoiceAudioEvent(
                    session_id=live.session_id,
                    thread_id=live.setup.thread_id,
                    audio=base64.b64encode(chunk).decode("ascii"),
                )
            )

    async def _relay_transcripts(self, live: _LiveVoiceSession, session: RealtimeSession) -> None:
        async for update in session.stream_transcripts(delta=True):
            live.emit(
                VoiceTranscriptEvent(
                    session_id=live.session_id,
                    thread_id=live.setup.thread_id,
                    turn_id=str(update.index),
                    speaker=update.speaker,
                    transcript=update.transcript,
                    is_final=False,
                )
            )

    async def _relay_events(self, live: _LiveVoiceSession, session: RealtimeSession) -> None:
        thread_id = live.setup.thread_id
        async for event in session:
            if isinstance(event, RealtimeInputSpeechStartEvent):
                logger.info("Voice session %s: the user started speaking", live.session_id)
                live.setup.repeated_calls.clear()
                if live.gate.required_ms == 0:
                    await self._interrupt_reply(live, session)
                else:
                    live.gate.candidate = True
            elif isinstance(event, RealtimeInputSpeechEndEvent):
                logger.info("Voice session %s: the user stopped speaking", live.session_id)
                live.gate.candidate = False
            elif isinstance(event, RealtimeResponseInterruptedEvent):
                logger.info("Voice session %s: the reply was interrupted", live.session_id)
                live.reply_generating = False
                live.emit(VoiceInterruptedEvent(session_id=live.session_id, thread_id=thread_id))
            elif isinstance(event, RealtimeTurnCompleteEvent):
                logger.info("Voice session %s: the agent finished its turn", live.session_id)
                live.reply_generating = False
            elif isinstance(event, FunctionToolCallEvent):
                logger.info("Voice session %s: the agent called tool %s", live.session_id, event.part.tool_name)
                logger.debug(
                    "Voice session %s: arguments %s", live.session_id, event.part.args_as_json_str()[:_TOOL_LOG_LIMIT]
                )
                live.emit(
                    AgentToolCallEvent(
                        thread_id=thread_id,
                        tool_call_id=event.part.tool_call_id,
                        tool_name=event.part.tool_name,
                        args=event.part.args_as_json_str(),
                    )
                )
            elif isinstance(event, FunctionToolResultEvent):
                self._relay_tool_result(live, event)
            elif isinstance(event, RealtimeSessionErrorEvent):
                logger.warning("Voice session %s reported a provider error: %s", live.session_id, event)

    async def _interrupt_reply(self, live: _LiveVoiceSession, session: RealtimeSession) -> None:
        """The user started talking: stop the reply, including audio the editor has buffered but not played.

        The model generates speech much faster than it plays, so a reply is often fully generated while
        the editor is still playing it. The editor is told to drop its queue every time, and the provider
        is only asked to stop when it is still generating.
        """
        live.emit(VoiceInterruptedEvent(session_id=live.session_id, thread_id=live.setup.thread_id))
        if not live.reply_generating:
            return
        live.reply_generating = False
        try:
            await session.interrupt()
        except (UserError, RealtimeError) as e:
            logger.debug("Voice session %s could not cancel the reply it was interrupting: %s", live.session_id, e)

    def _relay_tool_result(self, live: _LiveVoiceSession, event: FunctionToolResultEvent) -> None:
        result_event = self._tool_result_event(live.setup.thread_id, event)
        # What a tool takes and returns can be private, and the log goes into diagnostics bundles, so the content
        # is only logged at debug level.
        logger.info(
            "Voice session %s: tool %s answered with %d characters",
            live.session_id,
            result_event.tool_name,
            len(result_event.content),
        )
        logger.debug("Voice session %s: result %s", live.session_id, result_event.content[:_TOOL_LOG_LIMIT])
        if result_event.is_error:
            logger.warning(
                "Voice session %s: tool %s failed. Its answer is in the debug log.",
                live.session_id,
                result_event.tool_name,
            )
        live.emit(result_event)

    def _tool_result_event(self, thread_id: str, event: FunctionToolResultEvent) -> AgentToolResultEvent:
        part = event.part
        if isinstance(part, ToolReturnPart):
            content = part.model_response_str()
            tool_name = part.tool_name
        elif isinstance(part, RetryPromptPart):
            content = part.model_response()
            tool_name = part.tool_name or "?"
        else:
            content = str(part)
            tool_name = "?"
        return AgentToolResultEvent(
            thread_id=thread_id,
            tool_call_id=event.tool_call_id,
            tool_name=tool_name,
            content=content[:_TOOL_RESULT_LIMIT],
            is_error=isinstance(part, RetryPromptPart),
        )

    def _keep_conversation(self, live: _LiveVoiceSession) -> str | None:
        """Save what was said, and return why it could not be saved, or ``None`` when it was."""
        session = live.session
        if session is None:
            return None
        try:
            self._save_conversation(live, session)
        except OSError as e:
            logger.exception("Voice session %s could not save its conversation.", live.session_id)
            return (
                f"Attempted to save the voice conversation to thread {live.setup.thread_id}. "
                f"Failed because the conversation could not be written to disk. What was said is not in the chat. ({e})"
            )
        return None

    def _save_conversation(self, live: _LiveVoiceSession, session: RealtimeSession) -> None:
        """Append what was said to the thread as ordinary text messages, so it reloads like any chat."""
        new_messages = _as_text_messages(session.new_messages())
        if not new_messages:
            return
        storage = live.setup.thread_storage
        thread_id = live.setup.thread_id
        history = storage.load_history(thread_id)
        storage.save_history(thread_id, [*history, *new_messages])
        if storage.get_thread_metadata(thread_id).title:
            return
        title = _first_user_text(new_messages)
        if title:
            storage.update_thread_metadata(
                thread_id, title=textwrap.shorten(title, _THREAD_TITLE_WIDTH, placeholder="...")
            )

    def _emit_state(self, live: _LiveVoiceSession, state: Any, message: str | None = None) -> None:
        live.emit(
            VoiceSessionStateEvent(
                session_id=live.session_id, thread_id=live.setup.thread_id, state=state, message=message
            )
        )

    def _emitter(self, workflow: WorkflowRuntime | None) -> Callable[[Any], None]:
        """Return a function that broadcasts a payload, naming ``workflow`` when the chat belongs to one."""
        event_manager = self.engine.event_manager

        def emit(payload: Any) -> None:
            if workflow is not None:
                event_manager.put_event(workflow.execution_event(payload))
                return
            event_manager.put_event(
                ExecutionGriptapeNodeEvent(wrapped_event=ExecutionEvent(payload=payload, open_workflow_id=None))
            )

        return emit

    @staticmethod
    def _explain_session_failure(error: Exception) -> str:
        text = str(error)
        if "max call duration" in text.lower():
            minutes = ELEVENLABS_MAX_CALL_SECONDS // 60
            return (
                f"ElevenLabs ended the call because it reached the longest length allowed, {minutes} minutes. "
                "Press the microphone to start another call."
            )
        if "maximum duration" in text.lower() or "max_duration" in text.lower():
            return (
                "The voice provider ended the call because it reached its time limit. "
                "Press the microphone to start another call. What was said is saved to the conversation."
            )
        if "goaway" in text.lower():
            return (
                "Google ended the call because a Gemini Live connection lasts about 10 minutes at most. "
                "Press the microphone to start another call. What was said is saved to the conversation."
            )
        return (
            "The voice connection dropped. Press the microphone to start another call. "
            f"({text or type(error).__name__})"
        )

    @staticmethod
    def _explain_failure(error: Exception, provider_label: str, secret_name: str | None) -> str:
        text = str(error) or type(error).__name__
        if secret_name is None:
            return _explain_google_cloud_failure(error, text)
        if _AUTH_FAILURE.search(text):
            return (
                f"{provider_label} refused the API key. Check that your configured {provider_label} key is valid "
                f"and allowed to use realtime voice."
            )
        if isinstance(error, OSError):
            return f"{provider_label} could not be reached. Check your internet connection and try again."
        return f"{provider_label} could not start the call."


def _fixed_voice_names(provider: RealtimeProviderID) -> list[str] | None:
    """The voices of a provider that has a fixed list, or ``None`` when its voices are fetched from its API."""
    if provider == RealtimeProviderID.OPENAI:
        return sorted(typing.get_args(KnownOpenAIRealtimeVoiceName.__value__))
    if provider == RealtimeProviderID.XAI:
        return list(_XAI_VOICES)
    if provider == RealtimeProviderID.GOOGLE_CLOUD:
        return list(_GOOGLE_VOICES)
    return None


def _explain_google_cloud_failure(error: Exception, text: str) -> str:
    """Say why a call through Google Cloud did not start, in steps a user can follow."""
    lowered = text.lower()
    login_command = "gcloud auth application-default login"
    # Checked first: its text also says "application default credentials".
    if "could not resolve project" in lowered:
        reason = (
            "Google Cloud does not know which project to use. "
            "Enter your Google Cloud project ID in the Google Cloud project setting in the chat settings."
        )
    elif isinstance(error, DefaultCredentialsError) or "default credentials" in lowered:
        reason = f"Google Cloud could not find a Google login on this computer. Run '{login_command}' in a terminal."
    elif isinstance(error, RefreshError) or "reauthentication" in lowered or "invalid_grant" in lowered:
        reason = f"Google Cloud no longer accepts the saved Google login. Run '{login_command}' in a terminal."
    elif "permission_denied" in lowered or re.search(r"\b403\b", lowered):
        reason = (
            "Google Cloud refused the call. Check that the Vertex AI API is turned on for your project, "
            "that your Google login may use it, and that billing is enabled."
        )
    elif "not_found" in lowered or "was not found" in lowered or re.search(r"\b404\b", lowered):
        reason = (
            "Google Cloud does not offer this voice model in this region. Enter a region that has Gemini Live, "
            "such as us-central1, in the Google Cloud region setting in the chat settings."
        )
    elif isinstance(error, OSError):
        reason = "Google Cloud could not be reached. Check your internet connection and try again."
    else:
        return f"Google Cloud could not start the call. ({text})"
    return f"{reason} ({text})"


async def _fetch_elevenlabs_voices(api_key: str) -> list[dict[str, str]]:
    """Every voice the key can use, sorted by name, read a page at a time from the ElevenLabs API."""
    raw_voices: list[dict[str, Any]] = []
    page_token: str | None = None
    async with httpx2.AsyncClient(timeout=_LIST_VOICES_TIMEOUT_SECONDS) as client:
        for _ in range(_MAX_VOICE_PAGES):
            params: dict[str, str | int] = {"page_size": _VOICES_PAGE_SIZE}
            if page_token:
                params["next_page_token"] = page_token
            response = await client.get(
                f"{_ELEVENLABS_API_URL}/v2/voices", params=params, headers={"xi-api-key": api_key}
            )
            response.raise_for_status()
            body = response.json()
            raw_voices.extend(body.get("voices", []))
            page_token = body.get("next_page_token")
            if not body.get("has_more") or not page_token:
                break

    voices = [
        {
            "id": str(voice.get("voice_id") or ""),
            "name": str(voice.get("name") or ""),
            "category": str(voice.get("category") or ""),
            "description": str(voice.get("description") or ""),
            "preview_url": str(voice.get("preview_url") or ""),
        }
        for voice in raw_voices
        if voice.get("voice_id")
    ]
    return sorted(voices, key=lambda voice: voice["name"].lower())


def _explain_voices_status(error: httpx2.HTTPStatusError, secret_name: str) -> str:
    status = error.response.status_code
    if status in (httpx2.codes.UNAUTHORIZED, httpx2.codes.FORBIDDEN):
        return (
            f"ElevenLabs refused the API key. Check that the secret {secret_name} holds a valid key that is "
            "allowed to read voices."
        )
    return f"ElevenLabs answered with an error (status {status})."


def _rms(samples: Sequence[int]) -> float:
    return math.sqrt(sum(sample * sample for sample in samples) / len(samples))


def _as_text_messages(messages: Sequence[ModelMessage]) -> list[ModelMessage]:
    """Turn spoken turns into the plain text messages the chat and text models already understand."""
    converted: list[ModelMessage] = []
    for message in messages:
        if isinstance(message, ModelRequest):
            parts = _spoken_to_prompt_parts(message.parts)
        elif isinstance(message, ModelResponse):
            parts = _spoken_to_text_parts(message.parts)
        else:
            continue
        if parts:
            converted.append(dataclasses.replace(message, parts=parts))
    return _without_unfinished_tail(converted)


def _without_unfinished_tail(messages: list[ModelMessage]) -> list[ModelMessage]:
    """Drop what follows the last complete reply, so the thread can carry on as a text conversation.

    A call usually ends on something the agent has not answered: the last thing the user said, or a tool
    result it had not yet spoken about. A text reply refuses a thread that ends that way.
    """
    kept = list(messages)
    while kept:
        last = kept[-1]
        if isinstance(last, ModelResponse) and not any(isinstance(part, ToolCallPart) for part in last.parts):
            break
        kept.pop()
    return kept


def _spoken_to_prompt_parts(parts: Sequence[ModelRequestPart]) -> list[ModelRequestPart]:
    converted: list[ModelRequestPart] = []
    for part in parts:
        if not isinstance(part, SpeechPart):
            converted.append(part)
        elif part.transcript:
            converted.append(UserPromptPart(content=part.transcript))
    return converted


def _spoken_to_text_parts(parts: Sequence[ModelResponsePart]) -> list[ModelResponsePart]:
    converted: list[ModelResponsePart] = []
    for part in parts:
        if not isinstance(part, SpeechPart):
            converted.append(part)
        elif part.transcript:
            converted.append(TextPart(content=part.transcript))
    return converted


def _first_user_text(messages: Sequence[ModelMessage]) -> str | None:
    for message in messages:
        if not isinstance(message, ModelRequest):
            continue
        for part in message.parts:
            if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                return part.content
    return None
