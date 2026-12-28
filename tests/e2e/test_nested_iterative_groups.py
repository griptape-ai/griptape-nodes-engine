"""Iterative groups nested three deep.

The outermost group's body is packaged as one flat flow that holds both inner groups. A group
claims its members by name when it is rebuilt, so the innermost group has to be rebuilt before the
group that holds it.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from griptape_nodes.retained_mode.events.execution_events import StartFlowRequest, StartFlowResultSuccess
from griptape_nodes.retained_mode.events.flow_events import CreateFlowRequest, CreateFlowResultSuccess
from griptape_nodes.retained_mode.events.library_events import (
    RegisterLibraryFromFileRequest,
    RegisterLibraryFromFileResultSuccess,
)
from griptape_nodes.retained_mode.events.node_events import CreateNodeRequest, CreateNodeResultSuccess

if TYPE_CHECKING:
    from collections.abc import Callable

    from griptape_nodes.retained_mode.engine import Engine

# Timeout with thread dump.
pytestmark = pytest.mark.timeout(300, method="thread")

FIXTURE_LIBRARY_DIR = Path(__file__).parent / "fixtures" / "iterative_group_library"
FIXTURE_LIBRARY_JSON_TEMPLATE = FIXTURE_LIBRARY_DIR / "griptape_nodes_library.json"
FIXTURE_NODE_FILE = FIXTURE_LIBRARY_DIR / "iterative_group_nodes.py"
# The packager asks for its StartFlow/EndFlow endpoints from this library by name.
LIBRARY_NAME = "Griptape Nodes Library"


@pytest.mark.asyncio
async def test_groups_nested_three_deep_run(
    engine: Engine, materialize_library: Callable[..., Path], connect: Callable[..., None], tmp_path: Path
) -> None:
    """Every pass of all three groups runs, and the results keep their nesting."""
    library_json = materialize_library(
        tmp_path / "library", template=FIXTURE_LIBRARY_JSON_TEMPLATE, node_file=FIXTURE_NODE_FILE, name=LIBRARY_NAME
    )
    register_result = engine.handle_request(RegisterLibraryFromFileRequest(file_path=str(library_json)))
    assert isinstance(register_result, RegisterLibraryFromFileResultSuccess), register_result

    engine.context_manager.push_workflow(workflow_name="nested_groups_wf")
    flow_result = engine.handle_request(
        CreateFlowRequest(parent_flow_name=None, flow_name="ParentFlow", set_as_new_context=False)
    )
    assert isinstance(flow_result, CreateFlowResultSuccess), flow_result
    flow_name = flow_result.flow_name

    with engine.context_manager.flow(flow_name):
        for node_type, node_name, parent_group_name in (
            ("ProbeForEachGroupNode", "Outer", None),
            ("ProbeForEachGroupNode", "Middle", "Outer"),
            ("ProbeForEachGroupNode", "Inner", "Middle"),
            ("LoopBodyControlNode", "Child", "Inner"),
        ):
            create_result = engine.handle_request(
                CreateNodeRequest(
                    node_type=node_type,
                    specific_library_name=LIBRARY_NAME,
                    node_name=node_name,
                    parent_group_name=parent_group_name,
                )
            )
            assert isinstance(create_result, CreateNodeResultSuccess), create_result

    connect("Outer", "on_each", "Middle", "exec_in")
    connect("Middle", "exec_out", "Outer", "loop_complete")
    connect("Middle", "on_each", "Inner", "exec_in")
    connect("Inner", "exec_out", "Middle", "loop_complete")
    connect("Inner", "on_each", "Child", "exec_in")
    connect("Child", "exec_out", "Inner", "loop_complete")
    connect("Inner", "index", "Child", "text")
    connect("Child", "result", "Inner", "new_item_to_add")
    connect("Inner", "results", "Middle", "new_item_to_add")
    connect("Middle", "results", "Outer", "new_item_to_add")

    with engine.context_manager.flow(flow_name):
        run_result = await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name="Outer"))
    assert isinstance(run_result, StartFlowResultSuccess), run_result

    outer = engine.node_manager.get_node_by_name("Outer")
    assert outer.parameter_output_values["results"] == [[["0", "1", "2"]] * 3] * 3
