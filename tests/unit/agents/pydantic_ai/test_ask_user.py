"""Tests that the sidebar agent is built with the question tool.

The pause and answer round trip is covered in `test_agent_tool_approval.py`.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from pydantic_ai.models.function import FunctionModel

from griptape_nodes.agents.pydantic_ai.ask_user import ASK_USER_TOOL_NAME
from griptape_nodes.agents.pydantic_ai.runner import PydanticAgentRunner, RunEvent, ToolCall
from griptape_nodes.drivers.thread_storage.local_thread_storage_driver import LocalThreadStorageDriver
from tests.unit.agents.pydantic_ai.test_tool_approval import ScriptedModel, runner_with

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.asyncio
async def test_the_runner_offers_the_question_tool(tmp_path: Path) -> None:
    """The other tests swap in their own agent, so this one checks the agent the runner builds."""
    storage = LocalThreadStorageDriver(tmp_path / "threads", config_manager=None, secrets_manager=None)  # type: ignore[arg-type]
    runner = PydanticAgentRunner(model_name="test", api_key="dummy", workspace_root=tmp_path, storage=storage)
    model = ScriptedModel("Hello.")

    with runner.agent.override(model=FunctionModel(stream_function=model.stream)):
        await runner.run("Hi.")

    assert ASK_USER_TOOL_NAME in {tool.name for tool in model.infos[0].function_tools}


@pytest.mark.asyncio
@pytest.mark.parametrize(("question_length", "sent_whole"), [(500, True), (5000, False)])
async def test_only_a_valid_question_is_streamed_whole(
    tmp_path: Path, question_length: int, *, sent_whole: bool
) -> None:
    """A question over the tool's limits goes back to the model, so the UI gets the usual preview of it."""
    options = [{"label": "Oil"}, {"label": "Ink"}]
    args = {
        "questions": [
            {"header": f"Style {n}", "question": "x" * question_length, "options": options} for n in range(10)
        ]
    }
    model = ScriptedModel([(ASK_USER_TOOL_NAME, args, "q1")], "Never mind.")
    events: list[RunEvent] = []

    await runner_with(tmp_path, model, []).run("Hi.", event_sink=events.append)

    (call,) = [event for event in events if isinstance(event, ToolCall)]
    assert call.args.endswith("...") is not sent_whole
    if sent_whole:
        assert json.loads(call.args) == args
