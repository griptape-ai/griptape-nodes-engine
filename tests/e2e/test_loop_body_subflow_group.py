"""A Subflow group beside another node in a Start/End loop body.

The body is found by walking control wires, which stops at the group's boundary. The group's
members have to be packaged with it, including the members of a group inside the group.
"""

from __future__ import annotations

import itertools
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from griptape_nodes.exe_types.base_iterative_nodes import BaseIterativeStartNode
from griptape_nodes.retained_mode.events.execution_events import StartFlowRequest, StartFlowResultSuccess
from griptape_nodes.retained_mode.events.flow_events import CreateFlowRequest, CreateFlowResultSuccess
from griptape_nodes.retained_mode.events.library_events import (
    RegisterLibraryFromFileRequest,
    RegisterLibraryFromFileResultSuccess,
)
from griptape_nodes.retained_mode.events.node_events import CreateNodeRequest, CreateNodeResultSuccess
from griptape_nodes.retained_mode.events.parameter_events import SetParameterValueRequest

if TYPE_CHECKING:
    from collections.abc import Callable

    from griptape_nodes.retained_mode.engine import Engine

# Timeout with thread dump.
pytestmark = pytest.mark.timeout(300, method="thread")

FIXTURE_LIBRARY_DIR = Path(__file__).parent / "fixtures" / "loop_library"
FIXTURE_LIBRARY_JSON_TEMPLATE = FIXTURE_LIBRARY_DIR / "griptape_nodes_library.json"
FIXTURE_NODE_FILE = FIXTURE_LIBRARY_DIR / "loop_nodes.py"
# The packager asks for its StartFlow/EndFlow endpoints from this library by name.
LIBRARY_NAME = "Griptape Nodes Library"


@pytest.mark.asyncio
@pytest.mark.parametrize("group_depth", [1, 2])
async def test_group_beside_a_node_runs_its_members(
    engine: Engine,
    materialize_library: Callable[..., Path],
    connect: Callable[..., None],
    tmp_path: Path,
    group_depth: int,
) -> None:
    """Each pass runs the first step, then the grouped step, and collects the grouped step's result."""
    library_json = materialize_library(
        tmp_path / "loop_library",
        template=FIXTURE_LIBRARY_JSON_TEMPLATE,
        node_file=FIXTURE_NODE_FILE,
        name=LIBRARY_NAME,
    )
    register_result = engine.handle_request(RegisterLibraryFromFileRequest(file_path=str(library_json)))
    assert isinstance(register_result, RegisterLibraryFromFileResultSuccess), register_result

    engine.context_manager.push_workflow(workflow_name="loop_body_group_wf")
    flow_result = engine.handle_request(
        CreateFlowRequest(parent_flow_name=None, flow_name="LoopFlow", set_as_new_context=False)
    )
    assert isinstance(flow_result, CreateFlowResultSuccess), flow_result
    flow_name = flow_result.flow_name

    group_names = [f"Group {depth}" for depth in range(1, group_depth + 1)]
    nodes: list[tuple[str, str, str | None]] = [("LoopStartNode", "Loop Start", None), ("LoopStepNode", "Prep", None)]
    parent_group_name = None
    for group_name in group_names:
        nodes.append(("LoopSubflowGroupNode", group_name, parent_group_name))
        parent_group_name = group_name
    nodes.append(("LoopStepNode", "Grouped", parent_group_name))

    with engine.context_manager.flow(flow_name):
        for node_type, node_name, parent in nodes:
            create_result = engine.handle_request(
                CreateNodeRequest(
                    node_type=node_type,
                    specific_library_name=LIBRARY_NAME,
                    node_name=node_name,
                    parent_group_name=parent,
                )
            )
            assert isinstance(create_result, CreateNodeResultSuccess), create_result

    start_node = engine.node_manager.get_node_by_name("Loop Start")
    assert isinstance(start_node, BaseIterativeStartNode), start_node
    end_node = start_node.end_node
    assert end_node is not None, "The start node did not tether an end node."

    engine.handle_request(SetParameterValueRequest(parameter_name="suffix", node_name="Prep", value="-prep"))
    engine.handle_request(SetParameterValueRequest(parameter_name="suffix", node_name="Grouped", value="-grouped"))

    connect("Loop Start", "current_item", "Prep", "text")
    connect("Prep", "result", "Grouped", "text")
    connect("Grouped", "result", end_node.name, "new_item_to_add")
    connect("Loop Start", "exec_out", "Prep", "exec_in")
    connect("Prep", "exec_out", group_names[0], "group_exec_in")
    for outer_name, inner_name in itertools.pairwise(group_names):
        connect(outer_name, "on_start", inner_name, "group_exec_in")
        connect(inner_name, "group_exec_out", outer_name, "group_complete")
    connect(group_names[-1], "on_start", "Grouped", "exec_in")
    connect("Grouped", "exec_out", group_names[-1], "group_complete")
    connect(group_names[0], "group_exec_out", end_node.name, "add_item")

    with engine.context_manager.flow(flow_name):
        run_result = await engine.ahandle_request(StartFlowRequest(flow_name=flow_name))
    assert isinstance(run_result, StartFlowResultSuccess), run_result

    assert end_node.parameter_output_values["results"] == [
        "first-prep-grouped",
        "second-prep-grouped",
        "third-prep-grouped",
    ]
