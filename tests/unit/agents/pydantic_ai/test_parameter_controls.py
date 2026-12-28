"""Tests for the tool that puts node parameters in the chat as live controls.

How the manager hands the tool its workflow is covered in `test_agent_tool_approval.py`.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from pydantic_ai.exceptions import ModelRetry

from griptape_nodes.agents.pydantic_ai.parameter_controls import (
    MAX_NAME_LENGTH,
    MAX_PARAMETERS,
    NO_WORKFLOW_MESSAGE,
    PARAMETER_CONTROLS_TOOL_NAME,
    ParameterControlsToolset,
    ShownParameter,
)
from griptape_nodes.agents.pydantic_ai.runner import RunEvent, ToolCall, ToolResult
from griptape_nodes.exe_types.core_types import Parameter
from griptape_nodes.exe_types.node_types import DataNode
from griptape_nodes.node_library.library_registry import LibraryMetadata, LibraryRegistry, LibrarySchema, NodeMetadata
from griptape_nodes.retained_mode.events.flow_events import CreateFlowRequest, CreateFlowResultSuccess
from griptape_nodes.retained_mode.events.node_events import CreateNodeRequest, CreateNodeResultSuccess
from tests.unit.agents.pydantic_ai.test_tool_approval import ScriptedModel, runner_with

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime


class _AdjustNode(DataNode):
    def __init__(self, name: str, metadata: dict | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(Parameter(name="gamma", type="float", default_value=1.0, tooltip="gamma"))
        self.add_parameter(Parameter(name="preview", type="dict", default_value={}, tooltip="preview"))

    def process(self) -> None:
        pass


@pytest.fixture
def workflow(engine: Engine) -> Iterator[WorkflowRuntime]:
    """An open workflow holding one `_AdjustNode` named 'eq'. LibraryRegistry is process-global, so it is cleared around the test."""
    LibraryRegistry._clear()
    schema = LibrarySchema(
        name="Parameter Controls Library",
        library_schema_version=LibrarySchema.LATEST_SCHEMA_VERSION,
        metadata=LibraryMetadata(
            author="test", description="test", library_version="0.1.0", engine_version="0.0.0", tags=[]
        ),
        categories=[],
        nodes=[],
    )
    library = LibraryRegistry.generate_new_library(schema)
    library.register_new_node_type(_AdjustNode, NodeMetadata(category="image", description="d", display_name="Adjust"))
    opened = engine.open_workflow(engine.workflow_registry.register_unsaved("adjust", listed=False).workflow_id)
    flow = opened.handle_request(CreateFlowRequest(parent_flow_name=None, flow_name="canvas", set_as_new_context=True))
    assert isinstance(flow, CreateFlowResultSuccess), flow.result_details
    node = opened.handle_request(CreateNodeRequest(node_type="_AdjustNode", node_name="eq"))
    assert isinstance(node, CreateNodeResultSuccess), node.result_details
    try:
        yield opened
    finally:
        LibraryRegistry._clear()


def _shown(node_name: str = "eq", parameter_name: str = "gamma") -> ShownParameter:
    return ShownParameter(node_name=node_name, parameter_name=parameter_name)


@pytest.mark.asyncio
class TestShowParameterControls:
    async def test_names_the_workflow_the_parameters_are_in(self, workflow: WorkflowRuntime) -> None:
        toolset = ParameterControlsToolset(lambda: workflow)

        result = await toolset.show_parameter_controls([_shown(), _shown(parameter_name="preview")])

        assert result["workflow_id"] == workflow.workflow_id

    async def test_a_parameter_the_node_lacks_is_sent_back_with_the_ones_it_has(
        self, workflow: WorkflowRuntime
    ) -> None:
        toolset = ParameterControlsToolset(lambda: workflow)

        with pytest.raises(ModelRetry) as retry:
            await toolset.show_parameter_controls([_shown(), _shown(parameter_name="gama")])

        assert retry.value.message.splitlines()[1:] == [
            "- The node 'eq' has no parameter 'gama'. Its parameters are 'exec_in', 'exec_out', 'gamma', 'preview'."
        ]

    async def test_a_node_the_workflow_lacks_is_sent_back_with_the_ones_it_has(self, workflow: WorkflowRuntime) -> None:
        toolset = ParameterControlsToolset(lambda: workflow)

        with pytest.raises(ModelRetry) as retry:
            await toolset.show_parameter_controls([_shown(parameter_name="gama"), _shown(node_name="Adjust EQ")])

        assert retry.value.message.splitlines()[1:] == [
            "- The workflow has no node 'Adjust EQ'. Its nodes are 'eq'.",
            "- The node 'eq' has no parameter 'gama'. Its parameters are 'exec_in', 'exec_out', 'gamma', 'preview'.",
        ]

    async def test_with_no_workflow_it_says_so(self) -> None:
        toolset = ParameterControlsToolset(lambda: None)

        with pytest.raises(ModelRetry) as retry:
            await toolset.show_parameter_controls([_shown()])

        assert retry.value.message == NO_WORKFLOW_MESSAGE

    async def test_the_ui_reads_the_workflow_from_the_result_and_nothing_waits_for_approval(
        self, tmp_path: Path, workflow: WorkflowRuntime
    ) -> None:
        shown = {"parameters": [{"node_name": "eq", "parameter_name": "gamma", "min": 0.5, "max": 2, "step": 0.1}]}
        model = ScriptedModel([(PARAMETER_CONTROLS_TOOL_NAME, shown, "p1")], "Drag it.")
        events: list[RunEvent] = []

        result = await runner_with(tmp_path, model, []).run(
            "Change the gamma.", event_sink=events.append, extra_toolsets=[ParameterControlsToolset(lambda: workflow)]
        )

        (returned,) = [event for event in events if isinstance(event, ToolResult)]
        assert not returned.is_error
        assert json.loads(returned.content)["workflow_id"] == workflow.workflow_id
        assert result.pending_approvals == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("name_length", "sent_whole"), [(MAX_NAME_LENGTH, True), (MAX_NAME_LENGTH + 1, False)])
async def test_only_a_valid_call_is_streamed_whole(tmp_path: Path, name_length: int, *, sent_whole: bool) -> None:
    """A call over the tool's limits goes back to the model, so the UI gets the usual preview of it."""
    shown = {"node_name": "n" * name_length, "parameter_name": "gamma", "min": 0.1, "max": 10, "step": 0.1}
    args = {"parameters": [shown] * MAX_PARAMETERS}
    model = ScriptedModel([(PARAMETER_CONTROLS_TOOL_NAME, args, "p1")], "Never mind.")
    events: list[RunEvent] = []

    await runner_with(tmp_path, model, []).run(
        "Hi.", event_sink=events.append, extra_toolsets=[ParameterControlsToolset(lambda: None)]
    )

    (call,) = [event for event in events if isinstance(event, ToolCall)]
    assert call.args.endswith("...") is not sent_whole
    if sent_whole:
        assert json.loads(call.args) == args
