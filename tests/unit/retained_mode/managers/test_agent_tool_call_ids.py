"""Voice call tool handling: ids a typed chat accepts, and the tools a voice model is offered."""

from __future__ import annotations

from collections import Counter
from types import SimpleNamespace
from typing import Any, ClassVar, Self

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import (
    BinaryContent,
    BinaryImage,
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
from pydantic_ai.toolsets import FunctionToolset

from griptape_nodes.retained_mode.managers.agent_manager import (
    _IMAGE_RESULT_NOTE,
    _MAX_IDENTICAL_VOICE_CALLS,
    _REPEATED_CALL_NOTE,
    _VOICE_INSTRUCTIONS,
    AgentManager,
    _compact_tool_schema,
    _CompactToolSchemas,
    _rehydrate_history,
    _VoiceToolResults,
    _with_accepted_tool_call_ids,
    _without_batch_tool,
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


class TestVoiceToolset:
    @pytest.mark.asyncio
    async def test_a_voice_model_is_not_offered_the_batch_tool(self) -> None:
        toolset = FunctionToolset()
        toolset.add_function(lambda: "ok", name="GriptapeNodes_EventRequestBatch")
        toolset.add_function(lambda: "ok", name="GriptapeNodes_CreateNodeRequest")
        model = TestModel(call_tools=[])
        agent = Agent(model, toolsets=[_without_batch_tool(toolset)])

        await agent.run("hi")

        assert model.last_model_request_parameters is not None
        offered = [tool.name for tool in model.last_model_request_parameters.function_tools]
        assert offered == ["GriptapeNodes_CreateNodeRequest"]

    def test_the_voice_instructions_say_there_is_no_batch_tool(self) -> None:
        assert "GriptapeNodes_EventRequestBatch" in _VOICE_INSTRUCTIONS
        assert "no GriptapeNodes_EventRequestBatch tool" in _VOICE_INSTRUCTIONS

    def test_the_voice_instructions_say_to_call_the_tool_in_the_turn_that_announces_it(self) -> None:
        assert "make the tool call in that same turn" in _VOICE_INSTRUCTIONS


class TestVoiceToolResults:
    @pytest.mark.asyncio
    async def test_an_image_in_a_tool_result_reaches_the_voice_model_as_text(self) -> None:
        toolset = FunctionToolset()

        @toolset.tool_plain
        def screenshot() -> BinaryContent:
            return BinaryImage(data=b"\x89PNG", media_type="image/png")

        @toolset.tool_plain
        def screenshot_and_text() -> list[str | BinaryContent]:
            return ["viewport", BinaryImage(data=b"\x89PNG", media_type="image/png")]

        @toolset.tool_plain
        def words() -> str:
            return "just words"

        agent = Agent(TestModel(), toolsets=[_VoiceToolResults(toolset, repeats=Counter())])

        result = await agent.run("go")

        returned = {
            part.tool_name: part.content
            for message in result.all_messages()
            for part in message.parts
            if isinstance(part, ToolReturnPart)
        }
        assert returned["screenshot"] == _IMAGE_RESULT_NOTE
        assert returned["screenshot_and_text"] == ["viewport", _IMAGE_RESULT_NOTE]
        assert returned["words"] == "just words"


class TestVoiceToolLoop:
    @pytest.mark.asyncio
    async def test_a_call_the_model_keeps_repeating_stops_running(self) -> None:
        runs: list[str] = []
        toolset = FunctionToolset()

        @toolset.tool_plain
        def look() -> str:
            runs.append("ran")
            return "same answer"

        repeats: Counter[str] = Counter()
        wrapped = _VoiceToolResults(toolset, repeats=repeats)
        agent = Agent(TestModel(call_tools=["look"]), toolsets=[wrapped])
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
    async def test_the_call_runs_again_once_the_count_is_cleared(self) -> None:
        runs: list[str] = []
        toolset = FunctionToolset()

        @toolset.tool_plain
        def look() -> str:
            runs.append("ran")
            return "same answer"

        repeats: Counter[str] = Counter()
        agent = Agent(TestModel(call_tools=["look"]), toolsets=[_VoiceToolResults(toolset, repeats=repeats)])
        for _ in range(_MAX_IDENTICAL_VOICE_CALLS + 1):
            await agent.run("go")
        repeats.clear()

        await agent.run("go")

        assert len(runs) == _MAX_IDENTICAL_VOICE_CALLS + 1


class _FakeLease:
    def __init__(self) -> None:
        self.toolsets: list[Any] = []
        self.entered = 0
        self.exited = 0

    async def __aenter__(self) -> Self:
        self.entered += 1
        return self

    async def __aexit__(self, *_: object) -> None:
        self.exited += 1


class TestAVoiceSetupThatFails:
    @pytest.mark.asyncio
    async def test_gives_back_the_thread_and_the_lease_when_it_fails_after_taking_them(self) -> None:
        lease = _FakeLease()

        async def workflow_context(_workflow: object) -> str:
            return ""

        async def skills() -> SimpleNamespace:
            return SimpleNamespace(names=[], descriptions={}, instructions={})

        async def acquire(_names: list[str]) -> SimpleNamespace:
            return SimpleNamespace(lease=lease, instructions="")

        def image_config() -> None:
            msg = "no image settings"
            raise RuntimeError(msg)

        manager = AgentManager.__new__(AgentManager)
        manager._active_runs = {}
        manager._system_prompt_extra = ""
        manager._thread_storage = SimpleNamespace(  # type: ignore[assignment]
            get_thread_metadata=lambda _thread_id: SimpleNamespace(tool_grants=[]), load_history=lambda _thread_id: []
        )
        manager._validate_thread_for_run = lambda thread_id: thread_id  # type: ignore[method-assign]
        manager._workflow_context = workflow_context  # type: ignore[method-assign]
        manager._library_toolsets = lambda *_: []  # type: ignore[method-assign]
        manager._voice_skills = skills  # type: ignore[method-assign]
        manager._acquire_mcp_toolsets = acquire  # type: ignore[method-assign]
        manager._voice_image_config = image_config  # type: ignore[method-assign]

        with pytest.raises(RuntimeError, match="no image settings"):
            await manager.prepare_voice_agent("t1", None, mcp_server_names=[], library_mcp_server_names=[])

        assert manager._active_runs == {}
        assert (lease.entered, lease.exited) == (1, 1)


class TestCompactToolSchemas:
    _SCHEMA: ClassVar[dict[str, Any]] = {
        "type": "object",
        "title": "Args",
        "properties": {
            "node": {"type": "string", "description": "Name of the node.", "title": "Node"},
            "options": {"$ref": "#/$defs/Options", "description": "How to place it."},
            "description": {"type": "object", "properties": {"text": {"type": "string", "description": "Words."}}},
        },
        "required": ["node"],
        "$defs": {
            "Options": {
                "type": "object",
                "description": "Placement choices.",
                "properties": {
                    "x": {"type": "number", "description": "Left edge.", "default": 0, "examples": [1]},
                    "mode": {"enum": ["a", "b"], "title": "Mode", "description": "Which way."},
                },
            }
        },
    }

    def test_keeps_the_shape_and_the_top_level_descriptions(self) -> None:
        compact = _compact_tool_schema(self._SCHEMA)

        assert compact["required"] == ["node"]
        assert compact["properties"]["node"] == {"type": "string", "description": "Name of the node."}
        assert compact["properties"]["options"] == {"$ref": "#/$defs/Options", "description": "How to place it."}
        assert compact["$defs"]["Options"]["properties"]["mode"] == {"enum": ["a", "b"]}

    def test_drops_the_prose_below_the_top_level(self) -> None:
        compact = _compact_tool_schema(self._SCHEMA)

        assert "title" not in compact
        assert compact["$defs"]["Options"] == {
            "type": "object",
            "properties": {"x": {"type": "number"}, "mode": {"enum": ["a", "b"]}},
        }

    def test_keeps_a_parameter_that_is_itself_called_description(self) -> None:
        compact = _compact_tool_schema(self._SCHEMA)

        assert compact["properties"]["description"] == {
            "type": "object",
            "properties": {"text": {"type": "string"}},
        }

    def test_leaves_the_original_schema_alone(self) -> None:
        before = repr(self._SCHEMA)

        _compact_tool_schema(self._SCHEMA)

        assert repr(self._SCHEMA) == before

    @pytest.mark.asyncio
    async def test_the_model_sees_the_compact_schema_and_the_tool_still_runs(self) -> None:
        toolset = FunctionToolset()

        @toolset.tool_plain
        def place(node: str, x: float = 0) -> str:
            """Put a node somewhere.

            Args:
                node: Name of the node.
                x: Left edge.
            """
            return f"{node}@{x}"

        model = TestModel(call_tools=["place"])
        agent = Agent(model, toolsets=[_CompactToolSchemas(toolset)])

        result = await agent.run("go")

        parameters = model.last_model_request_parameters
        assert parameters is not None
        seen = parameters.function_tools[0].parameters_json_schema["properties"]["x"]
        assert "title" not in seen
        assert seen["description"] == "Left edge."
        assert "place" in str(result.all_messages())
