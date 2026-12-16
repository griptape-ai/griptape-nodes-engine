"""A thread that holds a voice call's tool calls must still run as a typed conversation."""

from __future__ import annotations

import pytest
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

from griptape_nodes.retained_mode.managers.agent_manager import _rehydrate_history, _with_accepted_tool_call_ids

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
