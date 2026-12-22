"""Tests for the voice chat manager's start-up checks and for how a spoken conversation is saved."""

from __future__ import annotations

import array
import asyncio
import base64
import functools
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Self

import httpx2
import pytest
from google.auth.exceptions import DefaultCredentialsError, RefreshError
from pydantic_ai.exceptions import UserError
from pydantic_ai.messages import (
    ImageUrl,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    SpeechPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.realtime import RealtimeError
from pydantic_ai.realtime.elevenlabs import ElevenLabsRealtimeModel
from pydantic_ai.realtime.google import GoogleRealtimeModel
from pydantic_ai.realtime.openai import OpenAIRealtimeModel
from pydantic_ai.realtime.xai import XaiRealtimeModel
from pydantic_ai.tools import DeferredToolRequests, ToolApproved, ToolDenied

from griptape_nodes.agents.pydantic_ai.realtime import (
    RealtimeProviderID,
    build_google_cloud_realtime_model,
    build_realtime_model,
)
from griptape_nodes.agents.pydantic_ai.tool_approval import ToolApprovalDeps
from griptape_nodes.agents.pydantic_ai.voice_preview import NoSampleAudioError
from griptape_nodes.retained_mode.events.agent_events import ToolApprovalDecision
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
    StopVoiceSessionRequest,
    StopVoiceSessionResultFailure,
    VoiceToolApprovalEvent,
)
from griptape_nodes.retained_mode.managers import voice_manager
from griptape_nodes.retained_mode.managers.agent_manager import _text_only_history
from griptape_nodes.retained_mode.managers.voice_manager import (
    VoiceManager,
    _as_text_messages,
    _LiveVoiceSession,
    _PendingApproval,
    _SpeechGate,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

_TWO_COMPLETE_MESSAGES = 2
_HALF_AN_HOUR = 1800


class _FakeConfig:
    def __init__(self, values: dict[str, Any]) -> None:
        self._values = values

    def get_config_value(self, key: str, *, default: Any = None, **_: Any) -> Any:
        return self._values.get(key, default)


class _FakeSecrets:
    def __init__(self, values: dict[str, str]) -> None:
        self._values = values

    def get_secret(self, name: str, *, should_error_on_not_found: bool) -> str | None:  # noqa: ARG002
        return self._values.get(name)


class _BusyAgentManager:
    def __init__(self) -> None:
        self.requested: dict[str, object] = {}

    async def prepare_voice_agent(self, thread_id: str, workflow: object, **kwargs: object) -> None:  # noqa: ARG002
        self.requested = kwargs


def _manager(config: dict[str, Any], secrets: dict[str, str]) -> VoiceManager:
    manager = VoiceManager.__new__(VoiceManager)
    manager._engine = SimpleNamespace(  # type: ignore[assignment]
        config_manager=_FakeConfig(config),
        secrets_manager=_FakeSecrets(secrets),
        agent_manager=_BusyAgentManager(),
    )
    manager._sessions = {}
    return manager


async def _start(manager: VoiceManager) -> StartVoiceSessionResultFailure:
    result = await manager.on_handle_start_voice_session_request(StartVoiceSessionRequest(thread_id="t1"))
    assert isinstance(result, StartVoiceSessionResultFailure)
    return result


class TestStartChecks:
    @pytest.mark.asyncio
    async def test_refuses_when_the_beta_feature_is_off(self) -> None:
        result = await _start(_manager({}, {"ELEVEN_LABS_API_KEY": "k"}))

        assert "Voice chat beta feature is turned off" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_names_the_secret_to_add_when_the_key_is_missing(self) -> None:
        result = await _start(_manager({"beta_features.realtime_voice": True}, {}))

        assert "ElevenLabs API key" in str(result.result_details)
        assert "ELEVEN_LABS_API_KEY" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_asks_for_the_openai_key_when_openai_is_chosen(self) -> None:
        config = {"beta_features.realtime_voice": True, "agent.voice_provider": "openai"}

        result = await _start(_manager(config, {"ELEVEN_LABS_API_KEY": "k"}))

        assert "OPENAI_API_KEY" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_asks_for_the_grok_key_when_xai_is_chosen(self) -> None:
        config = {"beta_features.realtime_voice": True, "agent.voice_provider": "xai"}

        result = await _start(_manager(config, {"OPENAI_API_KEY": "k"}))

        assert "xAI API key" in str(result.result_details)
        assert "GROK_API_KEY" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_google_cloud_asks_for_no_key(self) -> None:
        config = {
            "beta_features.realtime_voice": True,
            "agent.voice_provider": "google_cloud",
            "agent.voice_google_project": "my-project",
        }

        result = await _start(_manager(config, {}))

        assert "API key" not in str(result.result_details)
        assert "already replying or talking" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_google_cloud_says_when_no_project_can_be_found(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def no_project(*_: Any) -> object:
            msg = "Could not resolve project using application default credentials."
            raise ValueError(msg)

        monkeypatch.setattr(voice_manager, "build_google_cloud_realtime_model", no_project)
        config = {"beta_features.realtime_voice": True, "agent.voice_provider": "google_cloud"}

        result = await _start(_manager(config, {}))

        assert "Google Cloud project setting" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_google_cloud_says_when_there_is_no_google_login(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def no_login(*_: Any) -> object:
            msg = "Your default credentials were not found."
            raise DefaultCredentialsError(msg)

        monkeypatch.setattr(voice_manager, "build_google_cloud_realtime_model", no_login)
        config = {"beta_features.realtime_voice": True, "agent.voice_provider": "google_cloud"}

        result = await _start(_manager(config, {}))

        assert "gcloud auth application-default login" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_rejects_an_unknown_provider(self) -> None:
        config = {"beta_features.realtime_voice": True, "agent.voice_provider": "nope"}

        result = await _start(_manager(config, {}))

        assert "'nope' is not supported" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_refuses_when_the_thread_is_busy(self) -> None:
        config = {"beta_features.realtime_voice": True}

        result = await _start(_manager(config, {"ELEVEN_LABS_API_KEY": "k"}))

        assert "already replying or talking" in str(result.result_details)


class TestVoiceAndModelPerProvider:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("provider", "expected_model", "expected_voice"),
        [
            ("elevenlabs", "eleven_realtime_v1_max", "JBFqnCBsd6RMkjVDRZzb"),
            ("openai", "gpt-realtime-mini", "alloy"),
            ("xai", "grok-voice-think-fast-2.0", "eve"),
        ],
    )
    async def test_each_provider_gets_only_its_own_voice_and_model(
        self,
        monkeypatch: pytest.MonkeyPatch,
        provider: str,
        expected_model: str,
        expected_voice: str,
    ) -> None:
        built: dict[str, Any] = {}

        def fake_build(*args: Any) -> object:
            built["args"] = args
            return object()

        monkeypatch.setattr(voice_manager, "build_realtime_model", fake_build)
        config = {
            "beta_features.realtime_voice": True,
            "agent.voice_provider": provider,
            "agent.voice_names.elevenlabs": "JBFqnCBsd6RMkjVDRZzb",
            "agent.voice_names.openai": "alloy",
            "agent.voice_names.xai": "eve",
            "agent.voice_models.elevenlabs": "eleven_realtime_v1_max",
            "agent.voice_models.openai": "gpt-realtime-mini",
            "agent.voice_models.xai": "grok-voice-think-fast-2.0",
        }

        await _start(_manager(config, {"ELEVEN_LABS_API_KEY": "k", "OPENAI_API_KEY": "k", "GROK_API_KEY": "k"}))

        _, _, model_name, voice_name, _ = built["args"]
        assert model_name == expected_model
        assert voice_name == expected_voice

    @pytest.mark.asyncio
    async def test_google_cloud_gets_its_voice_model_project_and_location(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        built: dict[str, Any] = {}

        def fake_build(*args: Any) -> object:
            built["args"] = args
            return object()

        monkeypatch.setattr(voice_manager, "build_google_cloud_realtime_model", fake_build)
        config = {
            "beta_features.realtime_voice": True,
            "agent.voice_provider": "google_cloud",
            "agent.voice_names.google_cloud": "Puck",
            "agent.voice_models.google_cloud": "gemini-3.8-live",
            "agent.voice_google_project": " my-project ",
            "agent.voice_google_location": "europe-west4",
            "agent.voice_names.openai": "alloy",
        }

        await _start(_manager(config, {}))

        model_name, voice_name, _, project, location = built["args"]
        assert (model_name, voice_name, project, location) == ("gemini-3.8-live", "Puck", "my-project", "europe-west4")

    @pytest.mark.asyncio
    async def test_a_provider_with_no_entry_uses_its_defaults(self, monkeypatch: pytest.MonkeyPatch) -> None:
        built: dict[str, Any] = {}

        def fake_build(*args: Any) -> object:
            built["args"] = args
            return object()

        monkeypatch.setattr(voice_manager, "build_realtime_model", fake_build)
        config = {
            "beta_features.realtime_voice": True,
            "agent.voice_provider": "openai",
            "agent.voice_names.elevenlabs": "JBFqnCBsd6RMkjVDRZzb",
        }

        await _start(_manager(config, {"OPENAI_API_KEY": "k"}))

        _, _, model_name, voice_name, _ = built["args"]
        assert model_name is None
        assert voice_name is None


class TestExplainFailure:
    def test_points_to_the_key_when_the_provider_refuses_it(self) -> None:
        text = VoiceManager._explain_failure(RuntimeError("received 4001 Authentication required"), "ElevenLabs", "K")

        assert "refused the API key" in text
        assert "K" in text

    def test_points_to_the_key_when_xai_calls_it_incorrect_with_a_400(self) -> None:
        error = RuntimeError('status_code: 400, body: {"error":"Incorrect API key provided."}')

        text = VoiceManager._explain_failure(error, "xAI", "GROK_API_KEY")

        assert "xAI refused the API key" in text
        assert "GROK_API_KEY" in text

    def test_keeps_the_detail_for_other_errors_without_blaming_the_connection(self) -> None:
        text = VoiceManager._explain_failure(RuntimeError("socket closed"), "ElevenLabs", "K")

        assert "could not start the call" in text
        assert "(socket closed)" in text
        assert "internet" not in text

    def test_suggests_checking_the_connection_when_the_provider_could_not_be_reached(self) -> None:
        text = VoiceManager._explain_failure(ConnectionRefusedError("refused"), "ElevenLabs", "K")

        assert "Check your internet connection" in text

    def test_a_status_number_inside_other_text_is_not_an_auth_failure(self) -> None:
        text = VoiceManager._explain_failure(RuntimeError("could not reach port 14015"), "ElevenLabs", "K")

        assert "refused the API key" not in text


class TestExplainGoogleCloudFailure:
    @staticmethod
    def _explain(error: Exception) -> str:
        return VoiceManager._explain_failure(error, "Google Cloud", None)

    def test_tells_the_user_to_sign_in_when_there_is_no_google_login(self) -> None:
        text = self._explain(DefaultCredentialsError("Your default credentials were not found."))

        assert "gcloud auth application-default login" in text
        assert "API key" not in text

    def test_tells_the_user_to_sign_in_again_when_the_login_expired(self) -> None:
        text = self._explain(RefreshError("Reauthentication is needed."))

        assert "no longer accepts" in text
        assert "gcloud auth application-default login" in text

    def test_points_to_the_project_setting_when_no_project_is_found(self) -> None:
        text = self._explain(ValueError("Could not resolve project using application default credentials."))

        assert "Google Cloud project setting" in text

    def test_points_to_the_vertex_ai_api_when_google_denies_permission(self) -> None:
        text = self._explain(RuntimeError("received 1008 (policy violation) PERMISSION_DENIED"))

        assert "Vertex AI API" in text

    def test_points_to_the_location_setting_when_the_model_is_not_found(self) -> None:
        text = self._explain(RuntimeError("404 NOT_FOUND model not available"))

        assert "Google Cloud region setting" in text

    def test_points_to_the_location_setting_when_google_says_the_model_was_not_found(self) -> None:
        error = RuntimeError(
            "Gemini Live connection closed: 1008 None. Publisher model "
            "`projects/p/locations/global/publishers/google/models/gemini-3.8-live` was not found or you"
        )

        assert "Google Cloud region setting" in self._explain(error)

    def test_a_status_number_inside_other_text_is_not_a_permission_failure(self) -> None:
        text = self._explain(RuntimeError("could not reach port 14030"))

        assert "refused the call" not in text

    def test_keeps_the_detail_for_other_errors(self) -> None:
        text = self._explain(RuntimeError("socket closed"))

        assert "could not start the call" in text
        assert "(socket closed)" in text


class TestPreviewVoice:
    @pytest.mark.asyncio
    async def test_returns_a_playable_sample_made_in_the_configured_project(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asked: dict[str, Any] = {}

        async def fake_synthesize(voice: str, project: str | None, location: str | None, _cache_dir: Path) -> bytes:
            asked.update(voice=voice, project=project, location=location)
            return b"RIFF-bytes"

        monkeypatch.setattr(voice_manager, "cached_gemini_voice_sample", fake_synthesize)
        config = {"agent.voice_google_project": " my-project ", "agent.voice_google_location": ""}

        result = await _manager(config, {}).on_handle_preview_voice_request(
            PreviewVoiceRequest(provider="google_cloud", voice=" Puck ")
        )

        assert isinstance(result, PreviewVoiceResultSuccess)
        assert result.audio_url == "data:audio/wav;base64," + base64.b64encode(b"RIFF-bytes").decode()
        assert asked == {"voice": "Puck", "project": "my-project", "location": None}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("provider", "voice"), [("openai", "alloy"), ("google_cloud", "  ")])
    async def test_refuses_what_has_no_sample_to_generate(self, provider: str, voice: str) -> None:
        result = await _manager({}, {}).on_handle_preview_voice_request(
            PreviewVoiceRequest(provider=provider, voice=voice)
        )

        assert isinstance(result, PreviewVoiceResultFailure)

    @pytest.mark.asyncio
    async def test_explains_a_missing_google_login(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def no_login(*_: Any) -> bytes:
            msg = "Your default credentials were not found."
            raise DefaultCredentialsError(msg)

        monkeypatch.setattr(voice_manager, "cached_gemini_voice_sample", no_login)

        result = await _manager({}, {}).on_handle_preview_voice_request(
            PreviewVoiceRequest(provider="google_cloud", voice="Puck")
        )

        assert isinstance(result, PreviewVoiceResultFailure)
        assert "gcloud auth application-default login" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_says_when_google_sends_no_audio(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def silent(*_: Any) -> bytes:
            msg = "Google Cloud returned no audio for the voice Puck."
            raise NoSampleAudioError(msg)

        monkeypatch.setattr(voice_manager, "cached_gemini_voice_sample", silent)

        result = await _manager({}, {}).on_handle_preview_voice_request(
            PreviewVoiceRequest(provider="google_cloud", voice="Puck")
        )

        assert isinstance(result, PreviewVoiceResultFailure)
        assert "returned no audio" in str(result.result_details)


class TestErrorWithoutAMessage:
    def test_a_start_failure_with_no_message_names_its_kind(self) -> None:
        assert "(TimeoutError)" in VoiceManager._explain_failure(TimeoutError(), "ElevenLabs", "K")


class _FakeRealtimeSession:
    audio_input_sample_rate = 24000
    audio_output_sample_rate = 24000

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> bool:
        return False


def _session_to_run(release: Any, fake_session: Any = None) -> tuple[_LiveVoiceSession, list[Any]]:
    emitted: list[Any] = []
    fake_session = fake_session or _FakeRealtimeSession()
    setup = SimpleNamespace(
        deps=SimpleNamespace(granted=frozenset()),
        agent=SimpleNamespace(realtime=lambda *_, **__: SimpleNamespace(session=lambda: fake_session)),
        toolsets=[],
        message_history=[],
        release=release,
        thread_id="t1",
    )
    live = _LiveVoiceSession(
        session_id="s1",
        provider=RealtimeProviderID.ELEVENLABS,
        setup=setup,  # type: ignore[arg-type]
        emit=emitted.append,
        ready=asyncio.get_running_loop().create_future(),
    )
    return live, emitted


class TestACallThatDies:
    @pytest.mark.asyncio
    async def test_still_saves_the_conversation_and_says_why_it_ended(self) -> None:
        released: list[bool] = []

        async def release() -> None:
            released.append(True)

        live, emitted = _session_to_run(release)
        saved: list[Any] = []

        async def dying_relay(*_: object) -> None:
            msg = "ElevenLabs Realtime connection closed: received 1000 Max call duration exceeded"
            raise RuntimeError(msg)

        manager = _manager({}, {})
        manager._relay = dying_relay  # type: ignore[method-assign]
        manager._save_conversation = lambda *args: saved.append(args)  # type: ignore[method-assign]

        await manager._run_session(live, object())

        assert len(saved) == 1
        assert released == [True]
        state = emitted[-1]
        assert state.state == "error"
        assert "30 minutes" in state.message


class TestSavingAfterTheSessionCloses:
    @pytest.mark.asyncio
    async def test_the_conversation_is_saved_once_the_session_has_closed(self) -> None:
        order: list[str] = []

        class _Session(_FakeRealtimeSession):
            async def __aexit__(self, *_: object) -> bool:
                order.append("closed")
                return False

        async def release() -> None:
            order.append("released")

        live, _ = _session_to_run(release, _Session())

        async def calm_relay(*_: object) -> None:
            return None

        manager = _manager_with(live)
        manager._relay = calm_relay  # type: ignore[method-assign]
        manager._save_conversation = lambda *_: order.append("saved")  # type: ignore[method-assign]

        await manager._run_session(live, object())

        assert order == ["closed", "saved", "released"]

    @pytest.mark.asyncio
    async def test_a_conversation_that_cannot_be_written_is_reported_as_that_and_the_call_still_ends(self) -> None:
        released: list[bool] = []

        async def release() -> None:
            released.append(True)

        live, emitted = _session_to_run(release)

        async def calm_relay(*_: object) -> None:
            return None

        def disk_full(*_: object) -> None:
            msg = "No space left on device"
            raise OSError(msg)

        manager = _manager_with(live)
        manager._relay = calm_relay  # type: ignore[method-assign]
        manager._save_conversation = disk_full  # type: ignore[method-assign]

        await manager._run_session(live, object())

        assert released == [True]
        assert emitted[-1].state == "error"
        assert "could not be written to disk" in emitted[-1].message
        assert "What was said is not in the chat" in emitted[-1].message


class _IdleRealtimeSession(_FakeRealtimeSession):
    """A connected session that never says or hears anything, as one whose editor has gone away."""

    async def stream_audio(self) -> AsyncIterator[bytes]:
        await asyncio.Event().wait()
        yield b""

    async def stream_transcripts(self, *, delta: bool = False) -> AsyncIterator[Any]:  # noqa: ARG002
        await asyncio.Event().wait()
        yield None

    def __aiter__(self) -> AsyncIterator[Any]:
        return self._never()

    async def _never(self) -> AsyncIterator[Any]:
        await asyncio.Event().wait()
        yield None


class TestAnEditorThatLeaves:
    @pytest.mark.asyncio
    async def test_a_call_with_no_microphone_audio_ends_and_is_saved(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(voice_manager, "_EDITOR_SILENCE_SECONDS", 0.05)
        released: list[bool] = []
        saved: list[Any] = []

        async def release() -> None:
            released.append(True)

        live, emitted = _session_to_run(release, _IdleRealtimeSession())
        manager = _manager_with(live)
        manager._save_conversation = lambda *args: saved.append(args)  # type: ignore[method-assign]

        await asyncio.wait_for(manager._run_session(live, object()), timeout=5)

        assert len(saved) == 1
        assert released == [True]
        assert manager._sessions == {}
        assert emitted[-1].state == "ended"

    @pytest.mark.asyncio
    async def test_audio_keeps_the_call_open(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(voice_manager, "_EDITOR_SILENCE_SECONDS", 0.2)
        live, _ = _session_to_run(lambda: None)
        manager = _manager_with(live)

        watching = asyncio.create_task(manager._wait_for_editor_to_leave(live))
        for _ in range(8):
            await asyncio.sleep(0.05)
            live.audio_seen.set()

        assert not watching.done()
        watching.cancel()

    @pytest.mark.asyncio
    async def test_receiving_audio_counts_as_the_editor_being_there(self) -> None:
        sent: list[bytes] = []

        class _Session(_FakeRealtimeSession):
            async def send_audio(self, audio: bytes) -> None:
                sent.append(audio)

        live, _ = _session_to_run(lambda: None)
        live.session = _Session()  # type: ignore[assignment]
        manager = _manager_with(live)

        result = await manager.on_handle_send_voice_audio_request(
            SendVoiceAudioRequest(session_id="s1", audio=base64.b64encode(_pcm(0, 100)).decode())
        )

        assert isinstance(result, SendVoiceAudioResultSuccess)
        assert live.audio_seen.is_set()
        assert len(sent) == 1

    @pytest.mark.asyncio
    async def test_audio_for_a_session_that_already_failed_gets_a_failure_not_a_traceback(self) -> None:
        class _FailedSession(_FakeRealtimeSession):
            async def send_audio(self, _audio: bytes) -> None:
                msg = "This realtime session is closed."
                raise UserError(msg)

        live, _ = _session_to_run(lambda: None)
        live.session = _FailedSession()  # type: ignore[assignment]
        manager = _manager_with(live)

        result = await manager.on_handle_send_voice_audio_request(
            SendVoiceAudioRequest(session_id="s1", audio=base64.b64encode(_pcm(0, 100)).decode())
        )

        assert isinstance(result, SendVoiceAudioResultFailure)
        assert "closed the connection" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_audio_for_a_connection_the_provider_closed_gets_a_failure_not_a_traceback(self) -> None:
        class _ClosedSession(_FakeRealtimeSession):
            async def send_audio(self, _audio: bytes) -> None:
                raise RealtimeError(
                    model_name="gemini", message="Realtime connection failed while sending: GoAway deadline exceeded"
                )

        live, _ = _session_to_run(lambda: None)
        live.session = _ClosedSession()  # type: ignore[assignment]
        manager = _manager_with(live)

        result = await manager.on_handle_send_voice_audio_request(
            SendVoiceAudioRequest(session_id="s1", audio=base64.b64encode(_pcm(0, 100)).decode())
        )

        assert isinstance(result, SendVoiceAudioResultFailure)
        assert "closed the connection" in str(result.result_details)


class TestATeardownThatFails:
    @pytest.mark.asyncio
    async def test_the_session_is_off_the_list_and_the_editor_hears_the_call_ended(self) -> None:
        listed_while_releasing: list[bool] = []

        async def release() -> None:
            listed_while_releasing.append("s1" in manager._sessions)
            msg = "could not close the tool servers"
            raise RuntimeError(msg)

        live, emitted = _session_to_run(release)

        async def calm_relay(*_: object) -> None:
            return None

        manager = _manager_with(live)
        manager._relay = calm_relay  # type: ignore[method-assign]
        manager._save_conversation = lambda *_: None  # type: ignore[method-assign]

        with pytest.raises(RuntimeError, match="could not close"):
            await manager._run_session(live, object())

        assert listed_while_releasing == [False]
        assert manager._sessions == {}
        assert emitted[-1].state == "ended"


class TestAStopThatNeverFinishes:
    @pytest.mark.asyncio
    async def test_drops_the_connection_instead_of_leaving_the_call_open(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def refuses_to_close() -> None:
            await asyncio.sleep(3600)

        live, _ = _session_to_run(lambda: None)
        live.task = asyncio.create_task(refuses_to_close())
        manager = _manager_with(live)
        monkeypatch.setattr(voice_manager, "_STOP_TIMEOUT_SECONDS", 0.05)

        result = await manager.on_handle_stop_voice_session_request(StopVoiceSessionRequest(session_id="s1"))
        await asyncio.sleep(0)

        assert isinstance(result, StopVoiceSessionResultFailure)
        assert "connection was dropped" in str(result.result_details)
        assert live.task.cancelled()


class TestExplainSessionFailure:
    def test_says_when_elevenlabs_ended_the_call_for_its_length(self) -> None:
        error = RuntimeError("ElevenLabs Realtime connection closed: received 1000 Max call duration exceeded")

        text = VoiceManager._explain_session_failure(error)

        assert "reached the longest length allowed, 30 minutes" in text

    def test_says_when_google_ended_the_call_for_its_length(self) -> None:
        error = RuntimeError("Gemini Live connection closed: 1000 None. GoAway deadline exceeded")

        text = VoiceManager._explain_session_failure(error)

        assert "about 10 minutes" in text
        assert "saved to the conversation" in text

    @pytest.mark.parametrize(
        "message",
        ["1001 Your session hit the maximum duration of 60 minutes.", "xAI session error: max_duration"],
    )
    def test_says_when_a_provider_ended_the_call_at_its_time_limit(self, message: str) -> None:
        text = VoiceManager._explain_session_failure(RuntimeError(message))

        assert "reached its time limit" in text
        assert "saved to the conversation" in text

    def test_says_the_call_dropped_and_keeps_the_detail_or_names_the_kind(self) -> None:
        text = VoiceManager._explain_session_failure(RuntimeError("socket closed"))

        assert "The voice connection dropped" in text
        assert "(socket closed)" in text
        assert "(TimeoutError)" in VoiceManager._explain_session_failure(TimeoutError())


class TestSavedConversation:
    def test_spoken_turns_become_plain_text_messages(self) -> None:
        messages = [
            ModelRequest(parts=[SpeechPart(speaker="user", transcript="what time is it")]),
            ModelResponse(parts=[SpeechPart(speaker="assistant", transcript="It is noon.")]),
        ]

        saved = _as_text_messages(messages)

        assert [part.content for part in saved[0].parts if isinstance(part, UserPromptPart)] == ["what time is it"]
        assert [part.content for part in saved[1].parts if isinstance(part, TextPart)] == ["It is noon."]

    def test_a_call_that_ends_on_something_unanswered_is_saved_up_to_the_last_reply(self) -> None:
        messages = [
            ModelRequest(parts=[SpeechPart(speaker="user", transcript="hello")]),
            ModelResponse(parts=[SpeechPart(speaker="assistant", transcript="Hi there.")]),
            ModelRequest(parts=[SpeechPart(speaker="user", transcript="No.")]),
        ]

        saved = _as_text_messages(messages)

        assert len(saved) == _TWO_COMPLETE_MESSAGES
        assert isinstance(saved[-1], ModelResponse)

    def test_a_reply_that_stopped_at_a_tool_call_is_not_saved(self) -> None:
        messages = [
            ModelRequest(parts=[SpeechPart(speaker="user", transcript="hello")]),
            ModelResponse(parts=[SpeechPart(speaker="assistant", transcript="Hi.")]),
            ModelRequest(parts=[SpeechPart(speaker="user", transcript="list libraries")]),
            ModelResponse(parts=[ToolCallPart(tool_name="t", args={}, tool_call_id="c1")]),
            ModelRequest(parts=[ToolReturnPart(tool_name="t", content="done", tool_call_id="c1")]),
        ]

        saved = _as_text_messages(messages)

        assert len(saved) == _TWO_COMPLETE_MESSAGES

    def test_a_call_with_nothing_answered_saves_nothing(self) -> None:
        messages = [ModelRequest(parts=[SpeechPart(speaker="user", transcript="hello")])]

        assert _as_text_messages(messages) == []

    def test_a_turn_without_a_transcript_is_dropped(self) -> None:
        messages = [ModelRequest(parts=[SpeechPart(speaker="user", transcript=None)])]

        assert _as_text_messages(messages) == []


class TestBuildRealtimeModel:
    def test_builds_an_elevenlabs_model(self) -> None:
        assert isinstance(build_realtime_model(RealtimeProviderID.ELEVENLABS, "k"), ElevenLabsRealtimeModel)

    def test_builds_an_openai_model(self) -> None:
        assert isinstance(build_realtime_model(RealtimeProviderID.OPENAI, "k"), OpenAIRealtimeModel)

    def test_builds_an_xai_model(self) -> None:
        assert isinstance(build_realtime_model(RealtimeProviderID.XAI, "k"), XaiRealtimeModel)

    def test_builds_a_google_cloud_model(self) -> None:
        model = build_google_cloud_realtime_model(project="p", location="us-central1")

        assert isinstance(model, GoogleRealtimeModel)
        assert model.model_name == "gemini-3.8-live"

    @pytest.mark.parametrize(
        ("provider", "expected"),
        [
            (RealtimeProviderID.ELEVENLABS, "eleven_realtime_v1_mini"),
            (RealtimeProviderID.OPENAI, "gpt-realtime"),
            (RealtimeProviderID.XAI, "grok-voice-latest"),
        ],
    )
    def test_uses_the_providers_default_model(self, provider: RealtimeProviderID, expected: str) -> None:
        assert build_realtime_model(provider, "k").model_name == expected

    def test_passes_the_chosen_elevenlabs_voice_to_the_session(self) -> None:
        model = build_realtime_model(RealtimeProviderID.ELEVENLABS, "k", voice="JBFqnCBsd6RMkjVDRZzb")

        assert model.settings is not None
        assert model.settings["elevenlabs_voice"] == "JBFqnCBsd6RMkjVDRZzb"  # type: ignore[typeddict-item]

    def test_passes_the_chosen_openai_voice_to_the_session(self) -> None:
        model = build_realtime_model(RealtimeProviderID.OPENAI, "k", voice="alloy")

        assert model.settings is not None
        assert model.settings["openai_voice"] == "alloy"  # type: ignore[typeddict-item]

    def test_lets_an_elevenlabs_call_run_for_half_an_hour(self) -> None:
        model = build_realtime_model(RealtimeProviderID.ELEVENLABS, "k")

        assert model.settings is not None
        assert model.settings["elevenlabs_max_duration_seconds"] == _HALF_AN_HOUR  # type: ignore[typeddict-item]

    def test_sets_no_voice_when_none_is_chosen(self) -> None:
        model = build_realtime_model(RealtimeProviderID.ELEVENLABS, "k", voice="")

        assert not model.settings or "elevenlabs_voice" not in model.settings


class TestXaiModel:
    def test_passes_the_chosen_voice_to_the_session(self) -> None:
        model = build_realtime_model(RealtimeProviderID.XAI, "k", voice="eve")

        assert isinstance(model, XaiRealtimeModel)
        assert model.settings is not None
        assert model.settings["xai_voice"] == "eve"  # type: ignore[typeddict-item]

    def test_sets_no_voice_when_none_is_chosen(self) -> None:
        model = build_realtime_model(RealtimeProviderID.XAI, "k", voice="")

        assert not model.settings or "xai_voice" not in model.settings

    def test_passes_the_interruption_sensitivity_to_the_session(self) -> None:
        model = build_realtime_model(RealtimeProviderID.XAI, "k", sensitivity="low")

        assert model.settings is not None
        assert "turn_detection" in model.settings


class TestGoogleCloudModel:
    def test_passes_the_chosen_voice_to_the_session(self) -> None:
        model = build_google_cloud_realtime_model(voice="Puck", project="p")

        assert model.settings is not None
        assert model.settings["google_voice"] == "Puck"  # type: ignore[typeddict-item]

    def test_sets_no_voice_when_none_is_chosen(self) -> None:
        model = build_google_cloud_realtime_model(voice="", project="p")

        assert not model.settings or "google_voice" not in model.settings

    def test_passes_the_interruption_sensitivity_to_the_session(self) -> None:
        model = build_google_cloud_realtime_model(sensitivity="low", project="p")

        assert model.settings is not None
        assert "turn_detection" in model.settings

    def test_uses_the_chosen_model(self) -> None:
        model = build_google_cloud_realtime_model("gemini-3.1-flash-live-preview", project="p")

        assert model.model_name == "gemini-3.1-flash-live-preview"

    def test_reads_the_location_from_the_environment_when_none_is_given(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "europe-west4")

        model = build_google_cloud_realtime_model(project="p")

        assert model._provider.client._api_client.location == "europe-west4"  # type: ignore[attr-defined]

    def test_reports_a_missing_project_instead_of_guessing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
        monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
        monkeypatch.setattr("google.auth.default", lambda *_, **__: (None, None))

        with pytest.raises(ValueError, match="project"):
            build_google_cloud_realtime_model()


class TestOpenAIModel:
    def test_passes_the_chosen_voice_to_the_session(self) -> None:
        model = build_realtime_model(RealtimeProviderID.OPENAI, "k", voice="alloy")

        assert isinstance(model, OpenAIRealtimeModel)
        assert model.settings is not None
        assert model.settings["openai_voice"] == "alloy"  # type: ignore[typeddict-item]


def _serve_voices(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    transport = httpx2.MockTransport(handler)
    monkeypatch.setattr(httpx2, "AsyncClient", functools.partial(httpx2.AsyncClient, transport=transport))


class TestListVoices:
    @pytest.mark.asyncio
    async def test_lists_openai_voices_without_a_key(self) -> None:
        manager = _manager({"agent.voice_provider": "openai"}, {})

        result = await manager.on_handle_list_voices_request(ListVoicesRequest())

        assert isinstance(result, ListVoicesResultSuccess)
        assert "alloy" in [voice["id"] for voice in result.voices]

    @pytest.mark.asyncio
    async def test_lists_the_xai_default_voice_without_a_key(self) -> None:
        manager = _manager({"agent.voice_provider": "xai"}, {})

        result = await manager.on_handle_list_voices_request(ListVoicesRequest())

        assert isinstance(result, ListVoicesResultSuccess)
        assert [voice["id"] for voice in result.voices] == ["eve"]

    @pytest.mark.asyncio
    async def test_lists_the_google_voices_without_a_key(self) -> None:
        manager = _manager({"agent.voice_provider": "google_cloud"}, {})

        result = await manager.on_handle_list_voices_request(ListVoicesRequest())

        assert isinstance(result, ListVoicesResultSuccess)
        assert "Puck" in [voice["id"] for voice in result.voices]

    @pytest.mark.asyncio
    async def test_asks_for_the_elevenlabs_key_when_it_is_missing(self) -> None:
        result = await _manager({}, {}).on_handle_list_voices_request(ListVoicesRequest())

        assert isinstance(result, ListVoicesResultFailure)
        assert "ELEVEN_LABS_API_KEY" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_reads_every_page_of_elevenlabs_voices_sorted_by_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen_tokens: list[str | None] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.headers["xi-api-key"] == "k"
            token = request.url.params.get("next_page_token")
            seen_tokens.append(token)
            if token is None:
                body = {
                    "voices": [{"voice_id": "b1", "name": "Zed", "category": "premade"}],
                    "has_more": True,
                    "next_page_token": "p2",
                }
            else:
                body = {
                    "voices": [
                        {"voice_id": "a1", "name": "adam", "description": "Deep", "preview_url": "https://x/a.mp3"}
                    ],
                    "has_more": False,
                }
            return httpx2.Response(200, json=body)

        _serve_voices(monkeypatch, handler)

        result = await _manager({}, {"ELEVEN_LABS_API_KEY": "k"}).on_handle_list_voices_request(ListVoicesRequest())

        assert isinstance(result, ListVoicesResultSuccess)
        assert seen_tokens == [None, "p2"]
        assert [voice["name"] for voice in result.voices] == ["adam", "Zed"]
        assert result.voices[0]["preview_url"] == "https://x/a.mp3"

    @pytest.mark.asyncio
    async def test_points_to_the_key_when_elevenlabs_refuses_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _serve_voices(monkeypatch, lambda _request: httpx2.Response(401, json={"detail": "no"}))

        result = await _manager({}, {"ELEVEN_LABS_API_KEY": "k"}).on_handle_list_voices_request(ListVoicesRequest())

        assert isinstance(result, ListVoicesResultFailure)
        assert "refused the API key" in str(result.result_details)


class TestChoicesForTheSession:
    @pytest.mark.asyncio
    async def test_asks_for_the_mcp_servers_provider_and_model_chosen_in_the_chat(self) -> None:
        manager = _manager({"beta_features.realtime_voice": True}, {"ELEVEN_LABS_API_KEY": "k"})
        request = StartVoiceSessionRequest(
            thread_id="t1",
            additional_mcp_servers=["notes"],
            library_mcp_servers=["standard"],
            provider_name="anthropic",
            model_name="claude",
        )

        await manager.on_handle_start_voice_session_request(request)

        assert manager.engine.agent_manager.requested == {  # type: ignore[attr-defined]
            "mcp_server_names": ["notes"],
            "library_mcp_server_names": ["standard"],
            "provider_name": "anthropic",
            "model_name": "claude",
        }


class _FakeStorage:
    def __init__(self) -> None:
        self.metadata: dict[str, Any] = {}

    def update_thread_metadata(self, thread_id: str, **updates: Any) -> None:  # noqa: ARG002
        self.metadata.update(updates)


def _live_session(granted: frozenset[str] = frozenset()) -> tuple[_LiveVoiceSession, list[Any], _FakeStorage]:
    emitted: list[Any] = []
    storage = _FakeStorage()
    live = _LiveVoiceSession(
        session_id="s1",
        provider=RealtimeProviderID.ELEVENLABS,
        setup=SimpleNamespace(
            thread_id="t1", thread_storage=storage, deps=ToolApprovalDeps(), other_workflow_name=lambda: None
        ),  # type: ignore[arg-type]
        emit=emitted.append,
        ready=asyncio.get_running_loop().create_future(),
    )
    live.granted = granted
    return live, emitted, storage


def _manager_with(live: _LiveVoiceSession) -> VoiceManager:
    manager = _manager({}, {})
    manager._sessions[live.session_id] = live
    return manager


def _call(tool_call_id: str, tool_name: str = "mcp_tool") -> ToolCallPart:
    return ToolCallPart(tool_name=tool_name, args={}, tool_call_id=tool_call_id)


class TestToolApprovals:
    @pytest.mark.asyncio
    async def test_a_call_covered_by_a_grant_runs_without_asking(self) -> None:
        live, emitted, _ = _live_session(granted=frozenset({"mcp_tool"}))
        manager = _manager_with(live)

        results = await manager._resolve_deferred(live, DeferredToolRequests(approvals=[_call("c1")]))

        assert isinstance(results.approvals["c1"], ToolApproved)
        assert emitted == []

    @pytest.mark.asyncio
    async def test_in_another_workflow_a_granted_call_asks_names_it_and_saves_no_grant(self) -> None:
        live, emitted, storage = _live_session(granted=frozenset({"mcp_tool"}))
        live.setup.deps = ToolApprovalDeps(granted=live.granted, in_chat_workflow=lambda: False)
        live.setup.other_workflow_name = lambda: "Other"
        manager = _manager_with(live)
        calls = [_call("c1"), _call("c2", "other_tool")]

        waiting = asyncio.create_task(manager._resolve_deferred(live, DeferredToolRequests(approvals=calls)))
        await asyncio.sleep(0)
        assert [approval["workflow_name"] for approval in emitted[0].approvals] == ["Other", "Other"]
        answer = await manager.on_handle_resolve_voice_tool_approvals_request(
            ResolveVoiceToolApprovalsRequest(
                session_id="s1",
                decisions=[
                    ToolApprovalDecision(tool_call_id="c1", decision="approve_once"),
                    ToolApprovalDecision(tool_call_id="c2", decision="approve_for_conversation"),
                ],
            )
        )

        assert isinstance(answer, ResolveVoiceToolApprovalsResultSuccess)
        assert isinstance((await waiting).approvals["c2"], ToolApproved)
        assert live.granted == frozenset({"mcp_tool"})
        assert storage.metadata == {}

    @pytest.mark.asyncio
    async def test_an_uncovered_call_waits_for_the_users_answer(self) -> None:
        live, emitted, _ = _live_session()
        manager = _manager_with(live)

        waiting = asyncio.create_task(manager._resolve_deferred(live, DeferredToolRequests(approvals=[_call("c1")])))
        await asyncio.sleep(0)
        assert [type(event) for event in emitted] == [VoiceToolApprovalEvent]
        assert emitted[0].approvals[0]["tool_call_id"] == "c1"
        assert not waiting.done()

        answer = await manager.on_handle_resolve_voice_tool_approvals_request(
            ResolveVoiceToolApprovalsRequest(
                session_id="s1", decisions=[ToolApprovalDecision(tool_call_id="c1", decision="approve_once")]
            )
        )
        results = await waiting

        assert isinstance(answer, ResolveVoiceToolApprovalsResultSuccess)
        assert isinstance(results.approvals["c1"], ToolApproved)
        assert live.pending_approvals == []

    @pytest.mark.asyncio
    async def test_a_denied_call_is_reported_to_the_agent(self) -> None:
        live, _, _ = _live_session()
        manager = _manager_with(live)

        waiting = asyncio.create_task(manager._resolve_deferred(live, DeferredToolRequests(approvals=[_call("c1")])))
        await asyncio.sleep(0)
        await manager.on_handle_resolve_voice_tool_approvals_request(
            ResolveVoiceToolApprovalsRequest(
                session_id="s1", decisions=[ToolApprovalDecision(tool_call_id="c1", decision="deny")]
            )
        )

        assert isinstance((await waiting).approvals["c1"], ToolDenied)

    @pytest.mark.asyncio
    async def test_approving_for_the_conversation_is_saved_and_covers_later_calls(self) -> None:
        live, emitted, storage = _live_session()
        manager = _manager_with(live)

        first = asyncio.create_task(manager._resolve_deferred(live, DeferredToolRequests(approvals=[_call("c1")])))
        await asyncio.sleep(0)
        await manager.on_handle_resolve_voice_tool_approvals_request(
            ResolveVoiceToolApprovalsRequest(
                session_id="s1",
                decisions=[ToolApprovalDecision(tool_call_id="c1", decision="approve_for_conversation")],
            )
        )
        await first
        emitted.clear()
        later = await manager._resolve_deferred(live, DeferredToolRequests(approvals=[_call("c2")]))

        assert storage.metadata["tool_grants"] == ["mcp_tool"]
        assert isinstance(later.approvals["c2"], ToolApproved)
        assert emitted == []

    @pytest.mark.asyncio
    async def test_an_answer_for_a_call_nobody_asked_about_is_refused(self) -> None:
        live, _, _ = _live_session()
        manager = _manager_with(live)

        answer = await manager.on_handle_resolve_voice_tool_approvals_request(
            ResolveVoiceToolApprovalsRequest(
                session_id="s1", decisions=[ToolApprovalDecision(tool_call_id="nope", decision="approve_once")]
            )
        )

        assert isinstance(answer, ResolveVoiceToolApprovalsResultFailure)


class TestAnAnswerThatArrivesTooLate:
    @pytest.mark.asyncio
    async def test_is_refused_instead_of_crashing_when_the_agent_stopped_waiting(self) -> None:
        live, _, _ = _live_session()
        gone: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        gone.cancel()
        live.pending_approvals.append(_PendingApproval(calls=[_call("c1")], answer=gone))
        manager = _manager_with(live)

        answer = await manager.on_handle_resolve_voice_tool_approvals_request(
            ResolveVoiceToolApprovalsRequest(
                session_id="s1", decisions=[ToolApprovalDecision(tool_call_id="c1", decision="approve_once")]
            )
        )

        assert isinstance(answer, ResolveVoiceToolApprovalsResultFailure)


class _ReadyAgentManager:
    def __init__(self, release: Any) -> None:
        self._release = release

    async def prepare_voice_agent(self, thread_id: str, workflow: object, **_: object) -> object:  # noqa: ARG002
        return SimpleNamespace(thread_id=thread_id, release=self._release)


class TestAStartThatNeverConnects:
    @staticmethod
    def _manager_that_never_connects(monkeypatch: pytest.MonkeyPatch) -> tuple[VoiceManager, list[bool]]:
        cancelled: list[bool] = []

        async def release() -> None:
            return None

        async def never_connects(*_: object) -> None:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

        manager = _manager({"beta_features.realtime_voice": True}, {"ELEVEN_LABS_API_KEY": "k"})
        manager._engine.agent_manager = _ReadyAgentManager(release)  # type: ignore[attr-defined]
        manager._engine.event_manager = SimpleNamespace(put_event=lambda _event: None)  # type: ignore[attr-defined]
        manager._run_session = never_connects  # type: ignore[method-assign]
        monkeypatch.setattr(voice_manager, "_CONNECT_TIMEOUT_SECONDS", 0.05)
        return manager, cancelled

    @pytest.mark.asyncio
    async def test_gives_up_and_stops_the_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        manager, cancelled = self._manager_that_never_connects(monkeypatch)

        result = await _start(manager)
        await asyncio.sleep(0)

        assert "did not answer" in str(result.result_details)
        assert cancelled == [True]
        assert manager._sessions == {}

    @pytest.mark.asyncio
    async def test_stops_the_session_when_the_start_request_is_cancelled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        manager, cancelled = self._manager_that_never_connects(monkeypatch)
        monkeypatch.setattr(voice_manager, "_CONNECT_TIMEOUT_SECONDS", 3600)

        start = asyncio.create_task(
            manager.on_handle_start_voice_session_request(StartVoiceSessionRequest(thread_id="t1"))
        )
        await asyncio.sleep(0.01)
        start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start
        await asyncio.sleep(0)

        assert cancelled == [True]


def _pcm(level: int, samples: int = 1600) -> bytes:
    return array.array("h", [level] * samples).tobytes()


def _click() -> bytes:
    """A key click: one loud sample burst in an otherwise quiet 100 ms."""
    pcm = array.array("h", [0] * 1600)
    for index in range(20):
        pcm[index] = 20000
    return pcm.tobytes()


class TestSpeechGate:
    def test_speech_that_lasts_long_enough_passes(self) -> None:
        gate = _SpeechGate(required_ms=300, candidate=True)

        for _ in range(3):
            gate.hear(_pcm(3000), 16000)

        assert gate.passed()

    def test_speech_that_is_too_short_does_not_pass(self) -> None:
        gate = _SpeechGate(required_ms=300, candidate=True)

        gate.hear(_pcm(3000), 16000)
        gate.hear(_pcm(3000), 16000)

        assert not gate.passed()

    def test_a_key_click_does_not_count_as_speech(self) -> None:
        gate = _SpeechGate(required_ms=300, candidate=True)

        for _ in range(10):
            gate.hear(_click(), 16000)

        assert not gate.passed()

    def test_silence_takes_away_what_speech_added(self) -> None:
        gate = _SpeechGate(required_ms=300, candidate=True)

        gate.hear(_pcm(3000), 16000)
        gate.hear(_pcm(0), 16000)
        gate.hear(_pcm(0), 16000)

        assert gate.voiced_ms == 0

    def test_nothing_passes_until_the_provider_has_heard_speech(self) -> None:
        gate = _SpeechGate(required_ms=300)

        for _ in range(5):
            gate.hear(_pcm(3000), 16000)

        assert not gate.passed()


class TestSensitivity:
    def test_low_sensitivity_is_passed_to_the_provider(self) -> None:
        model = build_realtime_model(RealtimeProviderID.OPENAI, "k", sensitivity="low")

        assert model.settings is not None
        assert model.settings["turn_detection"]["sensitivity"] == "low"  # type: ignore[typeddict-item]

    def test_medium_leaves_the_providers_own_setting_alone(self) -> None:
        model = build_realtime_model(RealtimeProviderID.ELEVENLABS, "k", sensitivity="medium")

        assert not model.settings or "turn_detection" not in model.settings


def _said(message: ModelMessage) -> str:
    part = message.parts[0]
    assert isinstance(part, UserPromptPart | TextPart)
    assert isinstance(part.content, str)
    return part.content


class TestVoiceHistory:
    def test_keeps_what_was_said_and_drops_tool_calls_but_notes_images(self) -> None:
        history = [
            ModelRequest(parts=[UserPromptPart(content=["look at this", ImageUrl(url="https://example.com/a.png")])]),
            ModelResponse(parts=[ToolCallPart(tool_name="t", args={}, tool_call_id="c1")]),
            ModelRequest(parts=[ToolReturnPart(tool_name="t", content="done", tool_call_id="c1")]),
            ModelResponse(parts=[TextPart(content="Here you go.")]),
        ]

        saved = [_said(message) for message in _text_only_history(history, 40)]

        assert saved[0].startswith("look at this\n")
        assert "attached an image" in saved[0]
        assert "https://example.com/a.png" not in saved[0]
        assert saved[1:] == ["Here you go."]

    def test_keeps_a_message_that_was_only_an_image(self) -> None:
        history = [ModelRequest(parts=[UserPromptPart(content=[ImageUrl(url="https://example.com/a.png")])])]

        saved = [_said(message) for message in _text_only_history(history, 40)]

        assert len(saved) == 1
        assert "attached an image" in saved[0]

    def test_keeps_only_the_latest_messages(self) -> None:
        history = [ModelRequest(parts=[UserPromptPart(content=f"m{index}")]) for index in range(10)]

        saved = _text_only_history(history, 3)

        assert [message.parts[0].content for message in saved] == ["m7", "m8", "m9"]  # type: ignore[union-attr]


class _ArchivedAgentManager:
    async def prepare_voice_agent(self, thread_id: str, workflow: object, **_: object) -> None:  # noqa: ARG002
        msg = f"Cannot run agent on archived thread {thread_id}. Unarchive it first."
        raise ValueError(msg)


class TestAnArchivedConversation:
    @pytest.mark.asyncio
    async def test_the_call_is_refused_with_a_reason_the_user_can_act_on(self) -> None:
        manager = _manager({"beta_features.realtime_voice": True}, {"ELEVEN_LABS_API_KEY": "k"})
        manager._engine.agent_manager = _ArchivedAgentManager()  # type: ignore[attr-defined]

        result = await _start(manager)

        assert "the conversation is archived" in str(result.result_details)
        assert "Unarchive it" in str(result.result_details)


class _ThreadStorage:
    def __init__(self, history: list[Any], title: str | None) -> None:
        self.history = history
        self.title = title
        self.new_title: str | None = None

    def load_history(self, _thread_id: str) -> list[Any]:
        return self.history

    def save_history(self, _thread_id: str, history: list[Any]) -> None:
        self.history = history

    def get_thread_metadata(self, _thread_id: str) -> SimpleNamespace:
        return SimpleNamespace(title=self.title)

    def update_thread_metadata(self, _thread_id: str, **updates: Any) -> None:
        self.new_title = updates["title"]


class TestTitlingTheThread:
    @staticmethod
    def _save(storage: _ThreadStorage) -> None:
        spoken = [
            ModelRequest(parts=[SpeechPart(speaker="user", transcript="build me a flow")]),
            ModelResponse(parts=[SpeechPart(speaker="assistant", transcript="Sure.")]),
        ]
        live = SimpleNamespace(setup=SimpleNamespace(thread_storage=storage, thread_id="t1"))
        session = SimpleNamespace(new_messages=lambda: spoken)
        VoiceManager.__new__(VoiceManager)._save_conversation(live, session)  # type: ignore[arg-type]

    def test_a_thread_without_a_title_gets_one_even_when_the_chat_agent_already_wrote_to_it(self) -> None:
        storage = _ThreadStorage(history=[ModelRequest(parts=[UserPromptPart(content="earlier")])], title=None)

        self._save(storage)

        assert storage.new_title == "build me a flow"

    def test_a_thread_that_has_a_title_keeps_it(self) -> None:
        storage = _ThreadStorage(history=[], title="My flow")

        self._save(storage)

        assert storage.new_title is None


class TestAudioForAFinishedCall:
    def test_a_rejected_chunk_is_logged_at_debug_level(self) -> None:
        request = SendVoiceAudioRequest(session_id="s1", audio="")

        assert request.failure_log_level == logging.DEBUG


class TestTheRelayBeingCancelled:
    @pytest.mark.asyncio
    async def test_cancelling_it_cancels_the_streams_it_started(self) -> None:
        live, _, _ = _live_session()
        cancelled: list[str] = []

        def forever(name: str) -> Any:
            async def stream(*_: object) -> None:
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    cancelled.append(name)
                    raise

            return stream

        manager = _manager_with(live)
        manager._relay_audio = forever("audio")  # type: ignore[method-assign]
        manager._relay_transcripts = forever("transcripts")  # type: ignore[method-assign]
        manager._relay_events = forever("events")  # type: ignore[method-assign]
        relay = asyncio.create_task(manager._relay(live, SimpleNamespace()))  # type: ignore[arg-type]
        await asyncio.sleep(0.01)

        relay.cancel()
        with pytest.raises(asyncio.CancelledError):
            await relay

        assert sorted(cancelled) == ["audio", "events", "transcripts"]
