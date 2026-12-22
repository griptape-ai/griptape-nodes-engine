"""Tests that the sidebar agent is built with the question tool.

The pause and answer round trip is covered in `test_agent_tool_approval.py`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from pydantic_ai.models.function import FunctionModel

from griptape_nodes.agents.pydantic_ai.ask_user import ASK_USER_TOOL_NAME
from griptape_nodes.agents.pydantic_ai.runner import PydanticAgentRunner
from griptape_nodes.drivers.thread_storage.local_thread_storage_driver import LocalThreadStorageDriver
from tests.unit.agents.pydantic_ai.test_tool_approval import ScriptedModel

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
