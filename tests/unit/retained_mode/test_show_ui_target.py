from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from griptape_nodes.retained_mode import ui_asks
from griptape_nodes.retained_mode.events.app_events import (
    HideUITargetEvent,
    HideUITargetRequest,
    HideUITargetResultFailure,
    HideUITargetResultSuccess,
    ListUITargetsEvent,
    ListUITargetsRequest,
    ListUITargetsResultFailure,
    ListUITargetsResultSuccess,
    ReportUITargetAnswerRequest,
    ReportUITargetAnswerResultSuccess,
    ShowUITargetEvent,
    ShowUITargetRequest,
    ShowUITargetResultFailure,
    ShowUITargetResultSuccess,
    UITargetInfo,
)
from griptape_nodes.retained_mode.events.base_events import AppEvent
from griptape_nodes.retained_mode.managers.event_manager import ResultContext
from griptape_nodes.retained_mode.request_handlers import RequestScope
from griptape_nodes.servers.mcp import ENGINE_TOOLS, READ_ONLY_ENGINE_REQUESTS

if TYPE_CHECKING:
    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.events.base_events import RequestPayload, ResultPayload
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime


@pytest.fixture
def queue(engine: Engine) -> asyncio.Queue:
    """The engine's outgoing events, so a test can read what it sent to the editors."""
    queue: asyncio.Queue = asyncio.Queue()
    engine.event_manager.initialize_queue(queue)
    return queue


@pytest.fixture
def nobody_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shorten the wait for an answer, so a test of a question nobody answers is quick."""
    monkeypatch.setattr(ui_asks, "UI_ASK_TIMEOUT_S", 0.05)


@pytest.fixture(autouse=True)
def quick_unsettled_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shorten the wait for a second editor after a failure, so a test of a lone failure is quick."""
    monkeypatch.setattr(ui_asks, "UI_ASK_UNSETTLED_GRACE_S", 0.05)


async def _send(engine: Engine, request: RequestPayload) -> ResultPayload:
    return (await engine.event_manager.ahandle_request(request)).result


async def _next_event(queue: asyncio.Queue, event_type: type) -> Any:
    """The payload of the next event of `event_type` the engine sent the editors."""
    return (await _next_app_event(queue, event_type)).payload


async def _next_app_event(queue: asyncio.Queue, event_type: type) -> AppEvent:
    """The next app event carrying an `event_type` payload the engine sent the editors."""
    while True:
        event = await asyncio.wait_for(queue.get(), timeout=2)
        if isinstance(event, AppEvent) and isinstance(event.payload, event_type):
            return event


def _open(engine: Engine, display_name: str) -> WorkflowRuntime:
    """Open a new unsaved workflow next to whatever is open, as an editor tab would."""
    workflow = engine.workflow_registry.register_unsaved(display_name, listed=False)
    return engine.open_workflow(workflow.workflow_id)


def _no_event_was_sent(queue: asyncio.Queue) -> bool:
    return all(not isinstance(event.payload, (ShowUITargetEvent, ListUITargetsEvent)) for event in _drain(queue))


def _drain(queue: asyncio.Queue) -> list[Any]:
    events: list[Any] = []
    while not queue.empty():
        event = queue.get_nowait()
        if isinstance(event, AppEvent):
            events.append(event)
    return events


class TestShowUITarget:
    @pytest.mark.asyncio
    async def test_it_reports_that_an_editor_showed_the_target(self, engine: Engine, queue: asyncio.Queue) -> None:
        asked = asyncio.create_task(
            _send(
                engine, ShowUITargetRequest(target="editor.parameter", args={"node": "Text One", "parameter": "text"})
            )
        )

        event = await _next_event(queue, ShowUITargetEvent)
        answered = await _send(engine, ReportUITargetAnswerRequest(ask_id=event.ask_id, shown=True))
        result = await asked

        assert (event.target, event.args) == ("editor.parameter", {"node": "Text One", "parameter": "text"})
        assert isinstance(answered, ReportUITargetAnswerResultSuccess)
        assert isinstance(result, ShowUITargetResultSuccess)

    @pytest.mark.asyncio
    async def test_a_missing_part_fails_with_the_ids_near_it(self, engine: Engine, queue: asyncio.Queue) -> None:
        nearby = [
            UITargetInfo(id="editor.menu.file.new", label="New"),
            UITargetInfo(id="editor.menu.file.open", label="Open..."),
        ]
        asked = asyncio.create_task(_send(engine, ShowUITargetRequest(target="editor.menu.file.nope")))

        event = await _next_event(queue, ShowUITargetEvent)
        await _send(engine, ReportUITargetAnswerRequest(ask_id=event.ask_id, shown=False, targets=nearby))
        result = await asked

        assert isinstance(result, ShowUITargetResultFailure)
        assert result.alternatives == nearby
        details = str(result.result_details)
        assert "editor.menu.file.nope" in details
        assert "editor.menu.file.new (New)" in details
        assert "editor.menu.file.open (Open...)" in details

    @pytest.mark.asyncio
    async def test_a_failure_with_no_ids_near_it_points_at_the_list(self, engine: Engine, queue: asyncio.Queue) -> None:
        asked = asyncio.create_task(_send(engine, ShowUITargetRequest(target="somewhere.not.real")))

        event = await _next_event(queue, ShowUITargetEvent)
        await _send(engine, ReportUITargetAnswerRequest(ask_id=event.ask_id, shown=False))
        result = await asked

        assert isinstance(result, ShowUITargetResultFailure)
        assert result.alternatives == []
        assert "ListUITargetsRequest" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_it_fails_when_no_editor_answers(
        self,
        engine: Engine,
        queue: asyncio.Queue,
        nobody_answers: None,  # noqa: ARG002
    ) -> None:
        result = await _send(engine, ShowUITargetRequest(target="editor.panel.chat"))

        assert isinstance(result, ShowUITargetResultFailure)
        assert result.alternatives == []
        assert "in words" in str(result.result_details)
        event = await _next_event(queue, ShowUITargetEvent)
        late = await _send(engine, ReportUITargetAnswerRequest(ask_id=event.ask_id, shown=True))
        assert isinstance(late, ReportUITargetAnswerResultSuccess)
        assert "ignored" in str(late.result_details)

    @pytest.mark.asyncio
    async def test_the_target_is_trimmed(self, engine: Engine, queue: asyncio.Queue) -> None:
        asked = asyncio.create_task(_send(engine, ShowUITargetRequest(target="  editor.panel.chat\n")))

        event = await _next_event(queue, ShowUITargetEvent)
        await _send(engine, ReportUITargetAnswerRequest(ask_id=event.ask_id, shown=True))
        await asked

        assert event.target == "editor.panel.chat"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("target", ["", "   "])
    async def test_a_blank_target_fails_without_asking(self, engine: Engine, queue: asyncio.Queue, target: str) -> None:
        result = await _send(engine, ShowUITargetRequest(target=target))

        assert isinstance(result, ShowUITargetResultFailure)
        assert "no target" in str(result.result_details)
        assert _no_event_was_sent(queue)

    @pytest.mark.asyncio
    async def test_questions_asked_together_are_answered_separately(self, engine: Engine, queue: asyncio.Queue) -> None:
        first = asyncio.create_task(_send(engine, ShowUITargetRequest(target="editor.panel.chat")))
        first_event = await _next_event(queue, ShowUITargetEvent)
        second = asyncio.create_task(_send(engine, ShowUITargetRequest(target="editor.panel.logs")))
        second_event = await _next_event(queue, ShowUITargetEvent)

        await _send(engine, ReportUITargetAnswerRequest(ask_id=second_event.ask_id, shown=False))
        await _send(engine, ReportUITargetAnswerRequest(ask_id=first_event.ask_id, shown=True))

        assert isinstance(await first, ShowUITargetResultSuccess)
        assert isinstance(await second, ShowUITargetResultFailure)

    @pytest.mark.asyncio
    async def test_the_first_answer_stands(self, engine: Engine, queue: asyncio.Queue) -> None:
        asked = asyncio.create_task(_send(engine, ShowUITargetRequest(target="editor.panel.chat")))
        event = await _next_event(queue, ShowUITargetEvent)

        first = await _send(engine, ReportUITargetAnswerRequest(ask_id=event.ask_id, shown=True))
        result = await asked
        second = await _send(engine, ReportUITargetAnswerRequest(ask_id=event.ask_id, shown=False))

        assert isinstance(first, ReportUITargetAnswerResultSuccess)
        assert isinstance(result, ShowUITargetResultSuccess)
        assert isinstance(second, ReportUITargetAnswerResultSuccess)
        assert "ignored" in str(second.result_details)

    @pytest.mark.asyncio
    async def test_an_editor_that_showed_it_wins_over_one_that_could_not(
        self, engine: Engine, queue: asyncio.Queue, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Two windows own the id, and the one without the target's workflow answers first. A long grace makes
        # this fail by timing out, not by luck, if the engine settled on that first answer.
        monkeypatch.setattr(ui_asks, "UI_ASK_UNSETTLED_GRACE_S", 5.0)
        asked = asyncio.create_task(_send(engine, ShowUITargetRequest(target="editor.canvas.node")))
        event = await _next_event(queue, ShowUITargetEvent)

        await _send(engine, ReportUITargetAnswerRequest(ask_id=event.ask_id, shown=False))
        await _send(engine, ReportUITargetAnswerRequest(ask_id=event.ask_id, shown=True))
        result = await asyncio.wait_for(asked, timeout=2)
        late = await _send(engine, ReportUITargetAnswerRequest(ask_id=event.ask_id, shown=False))

        assert isinstance(result, ShowUITargetResultSuccess)
        assert "ignored" in str(late.result_details)

    @pytest.mark.asyncio
    async def test_a_failure_stands_when_no_other_editor_shows_it(self, engine: Engine, queue: asyncio.Queue) -> None:
        nearby = [UITargetInfo(id="editor.panel.chat", label="Chat")]
        asked = asyncio.create_task(_send(engine, ShowUITargetRequest(target="editor.panel.nope")))
        event = await _next_event(queue, ShowUITargetEvent)

        await _send(engine, ReportUITargetAnswerRequest(ask_id=event.ask_id, shown=False, targets=nearby))
        await _send(engine, ReportUITargetAnswerRequest(ask_id=event.ask_id, shown=False))
        result = await asked

        assert isinstance(result, ShowUITargetResultFailure)
        assert result.alternatives == nearby

    @pytest.mark.asyncio
    async def test_an_answer_that_does_not_say_whether_it_showed_is_a_fault_in_the_editor(
        self, engine: Engine, queue: asyncio.Queue
    ) -> None:
        asked = asyncio.create_task(_send(engine, ShowUITargetRequest(target="editor.panel.chat")))

        event = await _next_event(queue, ShowUITargetEvent)
        await _send(engine, ReportUITargetAnswerRequest(ask_id=event.ask_id))
        result = await asked

        assert isinstance(result, ShowUITargetResultFailure)
        assert result.alternatives == []
        assert "did not say whether it showed it" in str(result.result_details)
        assert "no such part" not in str(result.result_details)


class TestHideUITarget:
    @pytest.mark.asyncio
    async def test_it_reports_what_the_editor_closed(self, engine: Engine, queue: asyncio.Queue) -> None:
        asked = asyncio.create_task(_send(engine, HideUITargetRequest(target="  editor.settings ")))

        event = await _next_event(queue, HideUITargetEvent)
        await _send(engine, ReportUITargetAnswerRequest(ask_id=event.ask_id, closed=["editor.settings"]))
        result = await asked

        assert event.target == "editor.settings"
        assert isinstance(result, HideUITargetResultSuccess)
        assert result.closed == ["editor.settings"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("target", [None, "", "   "])
    async def test_no_target_closes_everything_the_agent_opened(
        self, engine: Engine, queue: asyncio.Queue, target: str | None
    ) -> None:
        asked = asyncio.create_task(_send(engine, HideUITargetRequest(target=target)))

        event = await _next_event(queue, HideUITargetEvent)
        closed = ["editor.menu.file", "editor.settings"]
        await _send(engine, ReportUITargetAnswerRequest(ask_id=event.ask_id, closed=closed))
        result = await asked

        assert event.target is None
        assert isinstance(result, HideUITargetResultSuccess)
        assert result.closed == closed

    @pytest.mark.asyncio
    async def test_a_part_that_was_not_open_is_a_success_that_closed_nothing(
        self, engine: Engine, queue: asyncio.Queue
    ) -> None:
        asked = asyncio.create_task(_send(engine, HideUITargetRequest(target="editor.settings")))

        event = await _next_event(queue, HideUITargetEvent)
        await _send(engine, ReportUITargetAnswerRequest(ask_id=event.ask_id, closed=[]))
        result = await asked

        assert isinstance(result, HideUITargetResultSuccess)
        assert result.closed == []
        assert "was not open" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_a_part_the_editor_cannot_close_fails_with_the_ids_near_it(
        self, engine: Engine, queue: asyncio.Queue
    ) -> None:
        nearby = [UITargetInfo(id="editor.settings", label="Settings")]
        asked = asyncio.create_task(_send(engine, HideUITargetRequest(target="editor.settings.nope")))

        event = await _next_event(queue, HideUITargetEvent)
        await _send(engine, ReportUITargetAnswerRequest(ask_id=event.ask_id, targets=nearby))
        result = await asked

        assert isinstance(result, HideUITargetResultFailure)
        assert result.alternatives == nearby
        assert "editor.settings (Settings)" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_it_fails_when_no_editor_answers(self, engine: Engine, nobody_answers: None) -> None:  # noqa: ARG002
        result = await _send(engine, HideUITargetRequest(target="editor.settings"))

        assert isinstance(result, HideUITargetResultFailure)
        assert "no editor answered" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_an_editor_that_closed_something_wins_over_one_that_had_nothing_open(
        self, engine: Engine, queue: asyncio.Queue, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A long grace makes this fail by timing out, not by luck, if the engine settled on the first answer.
        monkeypatch.setattr(ui_asks, "UI_ASK_UNSETTLED_GRACE_S", 5.0)
        asked = asyncio.create_task(_send(engine, HideUITargetRequest()))
        event = await _next_event(queue, HideUITargetEvent)

        await _send(engine, ReportUITargetAnswerRequest(ask_id=event.ask_id, closed=[]))
        await _send(engine, ReportUITargetAnswerRequest(ask_id=event.ask_id, closed=["editor.menu.file"]))
        result = await asyncio.wait_for(asked, timeout=2)

        assert isinstance(result, HideUITargetResultSuccess)
        assert result.closed == ["editor.menu.file"]


class TestListUITargets:
    @pytest.mark.asyncio
    async def test_it_returns_what_the_editor_says_it_can_show(self, engine: Engine, queue: asyncio.Queue) -> None:
        listed = [
            UITargetInfo(id="editor.menu.file", label="File"),
            UITargetInfo(id="editor.menu.file.new", label="New"),
        ]
        asked = asyncio.create_task(_send(engine, ListUITargetsRequest(under=" editor.menu ")))

        event = await _next_event(queue, ListUITargetsEvent)
        await _send(engine, ReportUITargetAnswerRequest(ask_id=event.ask_id, targets=listed))
        result = await asked

        assert event.under == "editor.menu"
        assert isinstance(result, ListUITargetsResultSuccess)
        assert result.targets == listed

    @pytest.mark.asyncio
    async def test_no_prefix_asks_for_everything(self, engine: Engine, queue: asyncio.Queue) -> None:
        asked = asyncio.create_task(_send(engine, ListUITargetsRequest()))

        event = await _next_event(queue, ListUITargetsEvent)
        await _send(engine, ReportUITargetAnswerRequest(ask_id=event.ask_id))
        result = await asked

        assert event.under is None
        assert isinstance(result, ListUITargetsResultSuccess)
        assert result.targets == []

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("queue")
    async def test_it_fails_when_no_editor_answers(self, engine: Engine, nobody_answers: None) -> None:  # noqa: ARG002
        result = await _send(engine, ListUITargetsRequest())

        assert isinstance(result, ListUITargetsResultFailure)


class TestAnswers:
    @pytest.mark.asyncio
    async def test_an_answer_nothing_is_waiting_for_is_ignored_and_not_a_failure(self, engine: Engine) -> None:
        # A failure result is shown to the editor's user as an error, and a second window always answers late.
        result = await _send(engine, ReportUITargetAnswerRequest(ask_id="not-a-question", shown=True))

        assert isinstance(result, ReportUITargetAnswerResultSuccess)
        assert result.succeeded()
        assert "not-a-question" in str(result.result_details)
        assert "ignored" in str(result.result_details)


class TestWorkflowScope:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("request_payload", "event_type"),
        [
            (ShowUITargetRequest(target="editor.canvas.node", args={"node": "Text One"}), ShowUITargetEvent),
            (ListUITargetsRequest(under="editor.canvas"), ListUITargetsEvent),
        ],
    )
    async def test_the_payload_names_the_workflow_the_request_ran_in(
        self, engine: Engine, queue: asyncio.Queue, request_payload: RequestPayload, event_type: type
    ) -> None:
        first = _open(engine, "A")
        _open(engine, "B")
        asked = asyncio.create_task(
            engine.event_manager.ahandle_request(
                request_payload, result_context=ResultContext(open_workflow_id=first.workflow_id)
            )
        )

        event = await _next_app_event(queue, event_type)
        await _send(engine, ReportUITargetAnswerRequest(ask_id=event.payload.ask_id, shown=True))
        await asked

        assert event.payload.workflow_id == first.workflow_id
        assert event.open_workflow_id is None

    @pytest.mark.asyncio
    async def test_with_no_workflow_the_payload_names_none(self, engine: Engine, queue: asyncio.Queue) -> None:
        asked = asyncio.create_task(_send(engine, ShowUITargetRequest(target="editor.panel.chat")))

        event = await _next_app_event(queue, ShowUITargetEvent)
        await _send(engine, ReportUITargetAnswerRequest(ask_id=event.payload.ask_id, shown=True))
        await asked

        assert event.payload.workflow_id is None


class TestAskedForOneClient:
    """A question asked for one client goes to that client's topic alone."""

    @pytest.mark.asyncio
    async def test_a_question_for_one_client_goes_to_its_topic(self, engine: Engine, queue: asyncio.Queue) -> None:
        topic = "sessions/s1/clients/window-2/response"
        with ui_asks.asking_for_client(topic):
            task = asyncio.create_task(_send(engine, ShowUITargetRequest(target="editor.settings")))
        event = await _next_app_event(queue, ShowUITargetEvent)
        engine._ui_asks.answer(ReportUITargetAnswerRequest(ask_id=event.payload.ask_id, shown=True))
        await task

        assert event.response_topic == topic

    @pytest.mark.asyncio
    async def test_a_question_for_no_client_goes_to_everyone(self, engine: Engine, queue: asyncio.Queue) -> None:
        task = asyncio.create_task(_send(engine, ListUITargetsRequest()))
        event = await _next_app_event(queue, ListUITargetsEvent)
        engine._ui_asks.answer(ReportUITargetAnswerRequest(ask_id=event.payload.ask_id, targets=[]))
        await task

        assert event.response_topic is None


class TestWiring:
    @pytest.mark.parametrize("request_type", [ShowUITargetRequest, ListUITargetsRequest])
    def test_show_and_list_run_in_the_callers_workflow(
        self, engine: Engine, request_type: type[RequestPayload]
    ) -> None:
        assert engine.event_manager.get_scope_for_request_type(request_type) is RequestScope.OPTIONAL_WORKFLOW

    @pytest.mark.parametrize("request_type", [ReportUITargetAnswerRequest, HideUITargetRequest])
    def test_the_editors_answer_and_closing_need_no_workflow(
        self, engine: Engine, request_type: type[RequestPayload]
    ) -> None:
        assert engine.event_manager.get_scope_for_request_type(request_type) is RequestScope.HOST

    def test_the_mcp_server_offers_show_and_list_but_not_the_editors_answer(self) -> None:
        assert ENGINE_TOOLS["ShowUITargetRequest"].request_type is ShowUITargetRequest
        assert ENGINE_TOOLS["ListUITargetsRequest"].request_type is ListUITargetsRequest
        assert ENGINE_TOOLS["HideUITargetRequest"].request_type is HideUITargetRequest
        assert "ReportUITargetAnswerRequest" not in ENGINE_TOOLS

    def test_listing_is_read_only_and_showing_is_not(self) -> None:
        assert "ListUITargetsRequest" in READ_ONLY_ENGINE_REQUESTS
        assert "ShowUITargetRequest" not in READ_ONLY_ENGINE_REQUESTS
        assert "HideUITargetRequest" not in READ_ONLY_ENGINE_REQUESTS
