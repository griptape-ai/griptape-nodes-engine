"""Voice calls: ids a typed chat accepts, the engine tools a voice model calls itself, and ask_agent."""

from __future__ import annotations

import asyncio
from collections import Counter
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.test import TestModel
from pydantic_ai.tools import DeferredToolRequests, DeferredToolResults, ToolApproved, ToolDenied
from pydantic_ai.toolsets import FunctionToolset

from griptape_nodes.agents.pydantic_ai.ask_user import ASK_USER_TOOL_NAME
from griptape_nodes.agents.pydantic_ai.skills import WorkspaceSkills
from griptape_nodes.agents.pydantic_ai.tool_approval import (
    QUESTION_ANSWERED_BY_NEW_MESSAGE,
    TOOL_HELD_FOR_QUESTION_MESSAGE,
)
from griptape_nodes.retained_mode.managers.agent_manager import (
    _MAX_IDENTICAL_VOICE_CALLS,
    _NODE_PLACEMENT_INSTRUCTIONS,
    _REPEATED_CALL_NOTE,
    _VOICE_ASK_IN_REPLY,
    _VOICE_CALL_ENDED,
    _VOICE_DIRECT_REQUESTS,
    _VOICE_INSTRUCTIONS,
    _VOICE_REQUEST_CANCELLED,
    _VOICE_REQUEST_HISTORY_LIMIT,
    _VOICE_TOOL_RETRIES,
    AgentManager,
    VoiceAgentSetup,
    _ActiveRun,
    _direct_voice_tools,
    _recent_history,
    _rehydrate_history,
    _StopRepeatedCalls,
    _VoiceChat,
    _with_accepted_tool_call_ids,
    _WorkflowContext,
)

_LONG_ID = "call_" + "x" * 80
_BEDROCK_LIMIT = 64


def _tool_round(call_id: str) -> list[ModelMessage]:
    return [
        ModelResponse(parts=[ToolCallPart(tool_name="t", args={}, tool_call_id=call_id)]),
        ModelRequest(parts=[ToolReturnPart(tool_name="t", content="done", tool_call_id=call_id)]),
    ]


class TestAcceptedToolCallIds:
    def test_replaces_an_id_that_is_too_long_in_both_the_call_and_its_result(self) -> None:
        messages = [ModelRequest(parts=[UserPromptPart(content="hi")]), *_tool_round(_LONG_ID)]

        fixed = _with_accepted_tool_call_ids(messages)

        call = fixed[1].parts[0]
        result = fixed[2].parts[0]
        assert isinstance(call, ToolCallPart)
        assert isinstance(result, ToolReturnPart)
        assert call.tool_call_id == result.tool_call_id
        assert call.tool_call_id != _LONG_ID
        assert len(call.tool_call_id) <= _BEDROCK_LIMIT

    def test_replaces_the_id_of_a_retry_too(self) -> None:
        messages: list[ModelMessage] = [
            ModelRequest(parts=[RetryPromptPart(content="bad args", tool_name="t", tool_call_id=_LONG_ID)])
        ]

        part = _with_accepted_tool_call_ids(messages)[0].parts[0]

        assert isinstance(part, RetryPromptPart)
        assert len(part.tool_call_id) <= _BEDROCK_LIMIT

    def test_replaces_an_id_with_characters_a_provider_refuses(self) -> None:
        part = _with_accepted_tool_call_ids(_tool_round("call:1/2"))[0].parts[0]

        assert isinstance(part, ToolCallPart)
        assert part.tool_call_id.replace("_", "").isalnum()

    def test_gives_two_different_long_ids_two_different_new_ones(self) -> None:
        messages = [*_tool_round(_LONG_ID), *_tool_round(_LONG_ID + "y")]

        fixed = _with_accepted_tool_call_ids(messages)

        first = fixed[0].parts[0]
        second = fixed[2].parts[0]
        assert isinstance(first, ToolCallPart)
        assert isinstance(second, ToolCallPart)
        assert first.tool_call_id != second.tool_call_id

    def test_leaves_acceptable_ids_and_other_messages_alone(self) -> None:
        messages = [
            ModelRequest(parts=[UserPromptPart(content="hi")]),
            *_tool_round("toolu_01A09q90qw90lq917835lq9"),
            ModelResponse(parts=[TextPart(content="done")]),
        ]

        assert _with_accepted_tool_call_ids(messages) is messages

    def test_keeps_the_id_of_a_call_still_waiting_for_an_answer(self) -> None:
        waiting = ToolCallPart(tool_name="t", args={}, tool_call_id="call:1/2")
        messages: list[ModelMessage] = [
            ModelRequest(parts=[UserPromptPart(content="hi")]),
            ModelResponse(parts=[waiting]),
        ]

        fixed = _with_accepted_tool_call_ids(messages)

        assert fixed[1].parts[0] is waiting

    def test_keeps_the_waiting_id_but_still_replaces_the_id_of_a_call_that_ran(self) -> None:
        ran = ToolCallPart(tool_name="t", args={}, tool_call_id="ran:1")
        waiting = ToolCallPart(tool_name="t", args={}, tool_call_id="wait:2")
        messages: list[ModelMessage] = [
            ModelResponse(parts=[ran, waiting]),
            ModelRequest(parts=[ToolReturnPart(tool_name="t", content="done", tool_call_id="ran:1")]),
        ]

        fixed = _with_accepted_tool_call_ids(messages)

        call_ids = [part.tool_call_id for part in fixed[0].parts if isinstance(part, ToolCallPart)]
        result = fixed[1].parts[0]
        assert isinstance(result, ToolReturnPart)
        assert call_ids[0] == result.tool_call_id
        assert call_ids[0] != "ran:1"
        assert call_ids[1] == "wait:2"

    def test_keeps_untouched_messages_as_the_same_objects(self) -> None:
        untouched = ModelRequest(parts=[UserPromptPart(content="hi")])
        messages = [untouched, *_tool_round(_LONG_ID)]

        assert _with_accepted_tool_call_ids(messages)[0] is untouched

    def test_does_not_change_the_messages_it_was_given(self) -> None:
        messages = _tool_round(_LONG_ID)

        _with_accepted_tool_call_ids(messages)

        call = messages[0].parts[0]
        assert isinstance(call, ToolCallPart)
        assert call.tool_call_id == _LONG_ID

    @pytest.mark.asyncio
    async def test_the_history_sent_to_the_model_has_the_replaced_ids(self) -> None:
        sent = await _rehydrate_history(_tool_round(_LONG_ID))

        call = sent[0].parts[0]
        assert isinstance(call, ToolCallPart)
        assert len(call.tool_call_id) <= _BEDROCK_LIMIT


class TestVoiceInstructions:
    def test_tell_the_voice_agent_to_hand_big_requests_to_ask_agent(self) -> None:
        assert "ask_agent" in _VOICE_INSTRUCTIONS
        assert "matches a skill" in _VOICE_INSTRUCTIONS

    def test_say_to_make_the_call_in_the_turn_that_announces_it(self) -> None:
        assert "make the call in that same turn" in _VOICE_INSTRUCTIONS

    def test_say_to_pass_on_the_rules_the_user_gave_earlier_because_the_chat_agent_reads_few_messages(self) -> None:
        assert "Add any rule or preference the user gave earlier that applies" in _VOICE_INSTRUCTIONS

    def test_say_to_speak_a_sentence_before_every_call_so_the_user_hears_something_while_it_works(self) -> None:
        assert "Before every tool call, say one short sentence out loud" in _VOICE_INSTRUCTIONS

    def test_give_the_voice_agent_the_same_placement_rule_as_the_chat_agent(self) -> None:
        assert _NODE_PLACEMENT_INSTRUCTIONS in _VOICE_INSTRUCTIONS

    def test_say_to_describe_a_node_type_before_using_its_parameters_instead_of_guessing_names(self) -> None:
        assert (
            "Before you set or connect a parameter, call GriptapeNodes_DescribeNodeTypeRequest" in _VOICE_INSTRUCTIONS
        )
        assert "use only the parameter names it returns" in _VOICE_INSTRUCTIONS

    def test_describing_a_node_type_is_one_of_the_quick_tools(self) -> None:
        assert "DescribeNodeTypeRequest" in _VOICE_DIRECT_REQUESTS

    def test_say_to_make_one_ask_agent_call_at_a_time(self) -> None:
        assert "Make one ask_agent call at a time" in _VOICE_INSTRUCTIONS

    def test_say_to_read_the_flow_again_after_nodes_change_during_the_call(self) -> None:
        assert "call GriptapeNodes_GetFlowSummaryRequest again before you place a node" in _VOICE_INSTRUCTIONS

    def test_say_there_is_no_batch_tool(self) -> None:
        assert "no batch tool" in _VOICE_INSTRUCTIONS


class TestDirectVoiceTools:
    @pytest.mark.asyncio
    async def test_a_voice_model_is_offered_only_the_quick_engine_tools(self) -> None:
        toolset = FunctionToolset()
        toolset.add_function(lambda: "ok", name="GriptapeNodes_EventRequestBatch")
        toolset.add_function(lambda: "ok", name="GriptapeNodes_CreateNodeRequest")
        toolset.add_function(lambda: "ok", name="GriptapeNodes_SetParameterValueRequest")
        toolset.add_function(lambda: "ok", name="GriptapeNodes_SaveWorkflowRequest")
        model = TestModel(call_tools=[])
        agent = Agent(model, toolsets=[_direct_voice_tools(toolset)])

        await agent.run("hi")

        assert model.last_model_request_parameters is not None
        offered = {tool.name for tool in model.last_model_request_parameters.function_tools}
        assert offered == {"GriptapeNodes_CreateNodeRequest", "GriptapeNodes_SetParameterValueRequest"}

    def test_the_quick_tools_can_read_and_set_a_nodes_position_and_size(self) -> None:
        assert "GetNodeMetadataRequest" in _VOICE_DIRECT_REQUESTS
        assert "SetNodeMetadataRequest" in _VOICE_DIRECT_REQUESTS

    def test_the_batch_tool_is_not_among_the_quick_tools(self) -> None:
        assert "EventRequestBatch" not in _VOICE_DIRECT_REQUESTS


class TestStopRepeatedCalls:
    @pytest.mark.asyncio
    async def test_a_call_the_model_keeps_repeating_stops_running(self) -> None:
        runs: list[str] = []
        toolset = FunctionToolset()

        @toolset.tool_plain
        def look() -> str:
            runs.append("ran")
            return "same answer"

        agent = Agent(TestModel(call_tools=["look"]), toolsets=[_StopRepeatedCalls(toolset, repeats=Counter())])
        returned: list[str] = []
        for _ in range(_MAX_IDENTICAL_VOICE_CALLS + 2):
            result = await agent.run("go")
            returned.extend(
                str(part.content)
                for message in result.new_messages()
                for part in message.parts
                if isinstance(part, ToolReturnPart)
            )

        assert len(runs) == _MAX_IDENTICAL_VOICE_CALLS
        assert returned[-1] == _REPEATED_CALL_NOTE

    @pytest.mark.asyncio
    async def test_a_different_call_in_between_starts_the_count_over(self) -> None:
        runs: list[str] = []
        toolset = FunctionToolset()

        @toolset.tool_plain
        def look() -> str:
            runs.append("look")
            return "same answer"

        @toolset.tool_plain
        def change() -> str:
            runs.append("change")
            return "changed"

        repeats: Counter[str] = Counter()
        wrapped = _StopRepeatedCalls(toolset, repeats=repeats)
        looks = Agent(TestModel(call_tools=["look"]), toolsets=[wrapped])
        changes = Agent(TestModel(call_tools=["change"]), toolsets=[wrapped])
        for _ in range(_MAX_IDENTICAL_VOICE_CALLS * 2):
            await looks.run("go")
            await changes.run("go")

        assert runs.count("look") == _MAX_IDENTICAL_VOICE_CALLS * 2

    @pytest.mark.asyncio
    async def test_the_call_runs_again_once_the_count_is_cleared(self) -> None:
        runs: list[str] = []
        toolset = FunctionToolset()

        @toolset.tool_plain
        def look() -> str:
            runs.append("ran")
            return "same answer"

        repeats: Counter[str] = Counter()
        agent = Agent(TestModel(call_tools=["look"]), toolsets=[_StopRepeatedCalls(toolset, repeats=repeats)])
        for _ in range(_MAX_IDENTICAL_VOICE_CALLS + 1):
            await agent.run("go")
        repeats.clear()

        await agent.run("go")

        assert len(runs) == _MAX_IDENTICAL_VOICE_CALLS + 1


def _paused_on(call_id: str) -> list[ModelMessage]:
    return [
        ModelRequest(parts=[UserPromptPart(content="delete it")]),
        ModelResponse(parts=[ToolCallPart(tool_name="DeleteNode", args={}, tool_call_id=call_id)]),
    ]


def _finished_turn(output: str = "Added a text node.", *, cancelled: bool = False) -> SimpleNamespace:
    return SimpleNamespace(output=output, cancelled=cancelled)


class _Storage:
    def __init__(self, history: list[ModelMessage] | None = None) -> None:
        self.history = history or []

    def load_history(self, _thread_id: str) -> list[ModelMessage]:
        return self.history

    def get_thread_metadata(self, _thread_id: str) -> SimpleNamespace:
        return SimpleNamespace(tool_grants=[])


class _ChatTurns:
    """Stands in for the chat agent: plays one scripted outcome per turn and records how it was called."""

    def __init__(self, storage: _Storage, outcomes: list[Any]) -> None:
        self.storage = storage
        self.outcomes = outcomes
        self.calls: list[dict[str, Any]] = []

    async def run_turn(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        history, turn = outcome
        self.storage.history = history
        return turn


def _manager_with(turns: _ChatTurns, storage: _Storage) -> AgentManager:
    manager = AgentManager.__new__(AgentManager)
    manager._thread_storage = storage  # type: ignore[assignment]
    manager._run_turn = turns.run_turn  # type: ignore[method-assign]
    manager._finish_turn = lambda *_, **__: None  # type: ignore[method-assign]
    manager._agent_run_failure = lambda exc, _provider: SimpleNamespace(result_details=f"Error running agent: {exc}")  # type: ignore[method-assign]
    return manager


def _chat() -> _VoiceChat:
    active = _ActiveRun(cancel_event=asyncio.Event(), loop=asyncio.get_running_loop())
    return _VoiceChat(
        thread_id="t1",
        active=active,
        workflow=None,
        mcp_server_names=["m"],
        library_mcp_server_names=["l"],
        provider_name="anthropic",
        model_name="claude",
    )


def _setup(resolve: Any = None) -> VoiceAgentSetup:
    setup = VoiceAgentSetup(
        thread_id="t1",
        agent=None,  # type: ignore[arg-type]
        toolsets=[],
        deps=None,  # type: ignore[arg-type]
        thread_storage=None,  # type: ignore[arg-type]
        release=None,  # type: ignore[arg-type]
    )
    if resolve is not None:
        setup.resolve_deferred = resolve
    return setup


def _exchange(index: int) -> list[ModelMessage]:
    """One finished turn: the user asks, the agent calls a tool and answers."""
    call_id = f"call-{index}"
    return [
        ModelRequest(parts=[UserPromptPart(content=f"question {index}")]),
        ModelResponse(parts=[ToolCallPart(tool_name="Look", args={}, tool_call_id=call_id)]),
        ModelRequest(parts=[ToolReturnPart(tool_name="Look", content="a long result", tool_call_id=call_id)]),
        ModelResponse(parts=[TextPart(content=f"answer {index}")]),
    ]


class TestRecentHistory:
    def test_reads_only_the_latest_messages_as_plain_text(self) -> None:
        history = [message for index in range(20) for message in _exchange(index)]

        recent = _recent_history(history)

        assert len(recent) <= _VOICE_REQUEST_HISTORY_LIMIT
        assert isinstance(recent[0], ModelRequest)
        assert not any(isinstance(part, (ToolCallPart, ToolReturnPart)) for message in recent for part in message.parts)
        last = recent[-1]
        assert isinstance(last, ModelResponse)
        assert last.parts[0] == TextPart(content="answer 19")

    def test_keeps_a_turn_waiting_for_approval_whole(self) -> None:
        history = [message for index in range(20) for message in _exchange(index)]
        paused = _paused_on("c1")
        history.extend(paused)

        recent = _recent_history(history)

        assert recent[-2:] == paused
        assert len(recent) <= _VOICE_REQUEST_HISTORY_LIMIT + len(paused)

    def test_does_not_change_the_thread_it_was_given(self) -> None:
        history = [message for index in range(20) for message in _exchange(index)]
        before = list(history)

        _recent_history(history)

        assert history == before

    def test_leaves_a_short_thread_as_it_is_in_substance(self) -> None:
        recent = _recent_history(_exchange(0))

        assert [type(message) for message in recent] == [ModelRequest, ModelResponse]


class TestAskingTheChatAgent:
    @pytest.mark.asyncio
    async def test_runs_the_request_as_a_chat_turn_and_returns_its_answer(self) -> None:
        storage = _Storage()
        turns = _ChatTurns(storage, [([], _finished_turn())])
        manager = _manager_with(turns, storage)

        answer = await manager._ask_chat_agent(_chat(), _setup(), "add a text node")

        assert answer == "Added a text node."
        call = turns.calls[0]
        assert call["prompt"] == "add a text node"
        assert call["thread_id"] == "t1"
        assert call["mcp_server_names"] == ["m"]
        assert call["library_mcp_server_names"] == ["l"]
        assert (call["provider_name"], call["model_name"]) == ("anthropic", "claude")
        assert call["recent_history_only"] is True

    @pytest.mark.asyncio
    async def test_a_cancel_from_an_earlier_request_does_not_stop_the_next_one(self) -> None:
        storage = _Storage()
        turns = _ChatTurns(storage, [([], _finished_turn())])
        manager = _manager_with(turns, storage)
        chat = _chat()
        chat.active.cancel_event.set()

        await manager._ask_chat_agent(chat, _setup(), "go")

        assert not chat.active.cancel_event.is_set()

    @pytest.mark.asyncio
    async def test_says_so_when_the_user_cancelled_the_request(self) -> None:
        storage = _Storage()
        turns = _ChatTurns(storage, [([], _finished_turn("", cancelled=True))])
        manager = _manager_with(turns, storage)

        assert await manager._ask_chat_agent(_chat(), _setup(), "go") == _VOICE_REQUEST_CANCELLED

    @pytest.mark.asyncio
    async def test_a_failed_turn_comes_back_as_text_for_the_voice_agent_to_say(self) -> None:
        storage = _Storage()
        turns = _ChatTurns(storage, [ValueError("the key is missing")])
        manager = _manager_with(turns, storage)

        answer = await manager._ask_chat_agent(_chat(), _setup(), "go")

        assert answer.startswith("The request failed.")
        assert "the key is missing" in answer

    @pytest.mark.asyncio
    async def test_resumes_a_paused_turn_with_the_users_answer(self) -> None:
        storage = _Storage()
        paused = _paused_on("c1")
        turns = _ChatTurns(storage, [(paused, _finished_turn("")), ([], _finished_turn("Deleted."))])
        manager = _manager_with(turns, storage)
        asked: list[DeferredToolRequests] = []

        async def user_says_yes(requests: DeferredToolRequests) -> DeferredToolResults:
            asked.append(requests)
            return DeferredToolResults(approvals={"c1": ToolApproved()})

        answer = await manager._ask_chat_agent(_chat(), _setup(user_says_yes), "delete it")

        assert answer == "Deleted."
        assert [call.tool_call_id for call in asked[0].approvals] == ["c1"]
        resumed = turns.calls[1]
        assert resumed["prompt"] is None
        assert isinstance(resumed["deferred_tool_results"].approvals["c1"], ToolApproved)

    @pytest.mark.asyncio
    async def test_the_call_ending_still_cancels_the_request_when_closing_the_paused_calls_fails(self) -> None:
        storage = _Storage()
        turns = _ChatTurns(storage, [(_paused_on("c1"), _finished_turn("")), RuntimeError("the model is down")])
        manager = _manager_with(turns, storage)

        async def call_ends(_requests: DeferredToolRequests) -> DeferredToolResults:
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await manager._ask_chat_agent(_chat(), _setup(call_ends), "delete it")

    @pytest.mark.asyncio
    async def test_a_question_comes_back_in_writing_instead_of_as_an_approval_card(self) -> None:
        storage = _Storage()
        paused: list[ModelMessage] = [
            ModelRequest(parts=[UserPromptPart(content="add an image node")]),
            ModelResponse(
                parts=[
                    ToolCallPart(tool_name=ASK_USER_TOOL_NAME, args={}, tool_call_id="q1"),
                    ToolCallPart(tool_name="DeleteNode", args={}, tool_call_id="c1"),
                ]
            ),
        ]
        turns = _ChatTurns(storage, [(paused, _finished_turn("")), ([], _finished_turn("Which model, A or B?"))])
        manager = _manager_with(turns, storage)

        async def no_card(_requests: DeferredToolRequests) -> DeferredToolResults:
            pytest.fail("a question must not ask for approval")

        answer = await manager._ask_chat_agent(_chat(), _setup(no_card), "add an image node")

        assert answer == "Which model, A or B?"
        resumed = turns.calls[1]
        assert resumed["prompt"] is None
        assert resumed["deferred_tool_results"].calls == {"q1": _VOICE_ASK_IN_REPLY}
        held = resumed["deferred_tool_results"].approvals["c1"]
        assert isinstance(held, ToolDenied)
        assert held.message == TOOL_HELD_FOR_QUESTION_MESSAGE

    @pytest.mark.asyncio
    async def test_a_request_answers_the_question_a_typed_turn_left_waiting(self) -> None:
        question = ToolCallPart(tool_name=ASK_USER_TOOL_NAME, args={}, tool_call_id="q1")
        storage = _Storage([ModelResponse(parts=[question])])
        turns = _ChatTurns(storage, [([], _finished_turn())])
        manager = _manager_with(turns, storage)

        await manager._ask_chat_agent(_chat(), _setup(), "use model A")

        assert turns.calls[0]["prompt"] == "use model A"
        assert turns.calls[0]["deferred_tool_results"].calls == {"q1": QUESTION_ANSWERED_BY_NEW_MESSAGE}

    @pytest.mark.asyncio
    async def test_denies_a_call_nobody_is_set_up_to_approve(self) -> None:
        storage = _Storage()
        turns = _ChatTurns(storage, [(_paused_on("c1"), _finished_turn("")), ([], _finished_turn("Left it."))])
        manager = _manager_with(turns, storage)

        await manager._ask_chat_agent(_chat(), _setup(), "delete it")

        assert isinstance(turns.calls[1]["deferred_tool_results"].approvals["c1"], ToolDenied)

    @pytest.mark.asyncio
    async def test_closes_the_paused_calls_as_denied_when_the_call_ends_while_waiting(self) -> None:
        storage = _Storage()
        turns = _ChatTurns(storage, [(_paused_on("c1"), _finished_turn("")), ([], _finished_turn("", cancelled=True))])
        manager = _manager_with(turns, storage)
        chat = _chat()

        async def call_ends(_requests: DeferredToolRequests) -> DeferredToolResults:
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await manager._ask_chat_agent(chat, _setup(call_ends), "delete it")

        closing = turns.calls[1]
        denied = closing["deferred_tool_results"].approvals["c1"]
        assert isinstance(denied, ToolDenied)
        assert denied.message == _VOICE_CALL_ENDED
        assert chat.active.cancel_event.is_set()

    @pytest.mark.asyncio
    async def test_a_call_that_ends_mid_request_cancels_the_run_and_lets_it_finish(self) -> None:
        storage = _Storage()
        started = asyncio.Event()
        finished = asyncio.Event()
        chat = _chat()

        async def slow_turn(**_: Any) -> SimpleNamespace:
            started.set()
            await chat.active.cancel_event.wait()
            finished.set()
            return _finished_turn("", cancelled=True)

        manager = _manager_with(_ChatTurns(storage, []), storage)
        manager._run_turn = slow_turn  # type: ignore[method-assign]
        task = asyncio.ensure_future(manager._ask_chat_agent(chat, _setup(), "build it"))
        await started.wait()

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert finished.is_set()

    @pytest.mark.asyncio
    async def test_a_call_that_ends_twice_over_still_lets_the_run_finish(self) -> None:
        # The realtime session cancels a running tool once when it starts closing and again while it drains.
        storage = _Storage()
        started = asyncio.Event()
        finished = asyncio.Event()
        chat = _chat()

        async def slow_turn(**_: Any) -> SimpleNamespace:
            started.set()
            await chat.active.cancel_event.wait()
            await asyncio.sleep(0.05)
            finished.set()
            return _finished_turn("", cancelled=True)

        manager = _manager_with(_ChatTurns(storage, []), storage)
        manager._run_turn = slow_turn  # type: ignore[method-assign]
        task = asyncio.ensure_future(manager._ask_chat_agent(chat, _setup(), "build it"))
        await started.wait()

        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert finished.is_set()


def _manager_that_prepares_a_voice_agent(skills: Any = None) -> AgentManager:
    async def workflow_context(_workflow: object, _chat_workflow: object) -> _WorkflowContext:
        return _WorkflowContext(node_types="## Node types\n- TextInput", flow="")

    async def voice_skills() -> Any:
        return skills or WorkspaceSkills()

    manager = AgentManager.__new__(AgentManager)
    manager._active_runs = {}
    manager._system_prompt = lambda: ""  # type: ignore[method-assign]
    manager._thread_storage = _Storage()  # type: ignore[assignment]
    manager._validate_thread_for_run = lambda thread_id: thread_id  # type: ignore[method-assign]
    manager._acting_workflow = lambda _thread_id, workflow, **_: workflow  # type: ignore[method-assign]
    manager._workflow_context = workflow_context  # type: ignore[method-assign]
    manager._voice_skills = voice_skills  # type: ignore[method-assign]
    manager._engine_mcp_toolset = lambda _workflow, _conversation_id: FunctionToolset()  # type: ignore[method-assign]
    manager._voice_image_config = lambda: None  # type: ignore[method-assign]
    return manager


class TestAVoiceSetupThatFails:
    @pytest.mark.asyncio
    async def test_gives_back_the_thread_when_it_fails_after_taking_it(self) -> None:
        def image_config() -> None:
            msg = "no image settings"
            raise RuntimeError(msg)

        manager = _manager_that_prepares_a_voice_agent()
        manager._voice_image_config = image_config  # type: ignore[method-assign]

        with pytest.raises(RuntimeError, match="no image settings"):
            await manager.prepare_voice_agent("t1", None, mcp_server_names=[], library_mcp_server_names=[])

        assert manager._active_runs == {}


class TestPreparingAVoiceAgent:
    @pytest.mark.asyncio
    async def test_the_voice_agent_has_the_ask_agent_tool(self) -> None:
        manager = _manager_that_prepares_a_voice_agent()

        setup = await manager.prepare_voice_agent("t1", None, mcp_server_names=[], library_mcp_server_names=[])

        assert setup is not None
        assert list(setup.agent._function_toolset.tools) == ["ask_agent"]

    @pytest.mark.asyncio
    async def test_the_ask_agent_tool_may_be_retried_more_than_once_after_bad_arguments(self) -> None:
        manager = _manager_that_prepares_a_voice_agent()

        setup = await manager.prepare_voice_agent("t1", None, mcp_server_names=[], library_mcp_server_names=[])

        assert setup is not None
        assert setup.agent._function_toolset.tools["ask_agent"].max_retries == _VOICE_TOOL_RETRIES

    @pytest.mark.asyncio
    async def test_the_voice_agent_shares_one_repeat_count_with_its_session(self) -> None:
        manager = _manager_that_prepares_a_voice_agent()

        setup = await manager.prepare_voice_agent("t1", None, mcp_server_names=[], library_mcp_server_names=[])

        assert setup is not None
        [toolset] = setup.toolsets
        assert isinstance(toolset, _StopRepeatedCalls)
        assert toolset.repeats is setup.repeated_calls

    @pytest.mark.asyncio
    async def test_the_voice_agent_is_told_about_the_skills_on_disk(self) -> None:
        skills = WorkspaceSkills(names=["blender-rig"], descriptions={"blender-rig": "Rigs a character."})
        manager = _manager_that_prepares_a_voice_agent(skills)

        setup = await manager.prepare_voice_agent("t1", None, mcp_server_names=[], library_mcp_server_names=[])

        assert setup is not None
        run = await setup.agent.run("hi", model=TestModel(call_tools=[]))
        first_request = run.all_messages()[0]
        assert isinstance(first_request, ModelRequest)
        assert "- blender-rig: Rigs a character." in str(first_request.instructions)
        assert "## Node types" in str(first_request.instructions)


class TestRequestsThatOverlap:
    @pytest.mark.asyncio
    async def test_a_second_request_waits_for_the_first_to_finish(self) -> None:
        storage = _Storage()
        running = 0
        most_running = 0

        async def run_turn(**_: Any) -> SimpleNamespace:
            nonlocal running, most_running
            running += 1
            most_running = max(most_running, running)
            await asyncio.sleep(0.01)
            running -= 1
            return _finished_turn()

        manager = _manager_with(_ChatTurns(storage, []), storage)
        manager._run_turn = run_turn  # type: ignore[method-assign]
        chat = _chat()
        setup = _setup()

        await asyncio.gather(
            manager._ask_chat_agent(chat, setup, "first"), manager._ask_chat_agent(chat, setup, "second")
        )

        assert most_running == 1


class TestAVoiceStartThatIsCancelled:
    @pytest.mark.asyncio
    async def test_gives_back_the_thread_when_cancelled_while_reading_the_flow(self) -> None:
        reading = asyncio.Event()

        async def slow_workflow_context(_workflow: object, _chat_workflow: object) -> _WorkflowContext:
            reading.set()
            await asyncio.sleep(3600)
            return _WorkflowContext(node_types="", flow="")

        manager = _manager_that_prepares_a_voice_agent()
        manager._workflow_context = slow_workflow_context  # type: ignore[method-assign]
        start = asyncio.create_task(
            manager.prepare_voice_agent("t1", None, mcp_server_names=[], library_mcp_server_names=[])
        )
        await reading.wait()

        start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start

        assert manager._active_runs == {}
