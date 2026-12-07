"""A loop's end node is announced as a current data node when its loop starts (#6545).

The editor clears a node's previous error when it hears ``CurrentDataNodeEvent`` for it. The engine
runs a loop start node as its end node, so without its own event the end node keeps the error from
an earlier failed run.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from griptape_nodes.exe_types.base_iterative_nodes import BaseIterativeStartNode
from griptape_nodes.retained_mode.events.connection_events import (
    CreateConnectionRequest,
    CreateConnectionResultSuccess,
)
from griptape_nodes.retained_mode.events.execution_events import CurrentDataNodeEvent, StartFlowRequest
from griptape_nodes.retained_mode.events.flow_events import CreateFlowRequest, CreateFlowResultSuccess
from griptape_nodes.retained_mode.events.library_events import (
    RegisterLibraryFromFileRequest,
    RegisterLibraryFromFileResultSuccess,
)
from griptape_nodes.retained_mode.events.node_events import CreateNodeRequest, CreateNodeResultSuccess
from griptape_nodes.retained_mode.events.parameter_events import (
    SetParameterValueRequest,
    SetParameterValueResultSuccess,
)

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


def _create_node(engine: Engine, node_type: str, node_name: str) -> str:
    # An iterative start node auto-creates its paired end node beside it, which needs a position
    # to offset from.
    result = engine.handle_request(
        CreateNodeRequest(
            node_type=node_type,
            specific_library_name=LIBRARY_NAME,
            node_name=node_name,
            metadata={"position": {"x": 0, "y": 0}},
        )
    )
    assert isinstance(result, CreateNodeResultSuccess), result
    return result.node_name


def _connect(engine: Engine, source: str, source_param: str, target: str, target_param: str) -> None:
    result = engine.handle_request(
        CreateConnectionRequest(
            source_node_name=source,
            source_parameter_name=source_param,
            target_node_name=target,
            target_parameter_name=target_param,
        )
    )
    assert isinstance(result, CreateConnectionResultSuccess), result


@pytest.mark.asyncio
@pytest.mark.parametrize("run_in_order", [True, False])
async def test_end_node_announced_as_current_data_node(
    engine: Engine,
    materialize_library: Callable[..., Path],
    tmp_path: Path,
    *,
    run_in_order: bool,
) -> None:
    """The end node hears ``CurrentDataNodeEvent`` under its own name, in either run order."""
    library_json = materialize_library(
        tmp_path / "loop_library",
        template=FIXTURE_LIBRARY_JSON_TEMPLATE,
        node_file=FIXTURE_NODE_FILE,
        name=LIBRARY_NAME,
    )
    register_result = engine.handle_request(RegisterLibraryFromFileRequest(file_path=str(library_json)))
    assert isinstance(register_result, RegisterLibraryFromFileResultSuccess), register_result

    engine.context_manager.push_workflow(workflow_name="loop_end_current_data_e2e_workflow")
    flow_result = engine.handle_request(
        CreateFlowRequest(parent_flow_name=None, flow_name="LoopFlow", set_as_new_context=False)
    )
    assert isinstance(flow_result, CreateFlowResultSuccess), flow_result
    flow_name = flow_result.flow_name

    announced: list[str] = []

    def record(payload: CurrentDataNodeEvent) -> None:
        announced.append(payload.node_name)

    # Listeners only hear events that reach a queue, as they do in a running engine.
    engine.event_manager.initialize_queue(asyncio.Queue())
    engine.event_manager.add_listener_to_execution_event(CurrentDataNodeEvent, record)
    try:
        with engine.context_manager.flow(flow_name):
            start_name = _create_node(engine, "LoopStartNode", "Loop Start")
            body_name = _create_node(engine, "LoopBodyNode", "Body Node")

            start_node = engine.node_manager.get_node_by_name(start_name)
            assert isinstance(start_node, BaseIterativeStartNode), start_node
            end_node = start_node.end_node
            assert end_node is not None, "The start node did not tether an end node."

            set_result = engine.handle_request(
                SetParameterValueRequest(node_name=start_name, parameter_name="run_in_order", value=run_in_order)
            )
            assert isinstance(set_result, SetParameterValueResultSuccess), set_result

            _connect(engine, start_name, "current_item", body_name, "text")
            _connect(engine, start_name, "exec_out", body_name, "exec_in")
            _connect(engine, body_name, "exec_out", end_node.name, "add_item")
            _connect(engine, body_name, "result", end_node.name, "new_item_to_add")

            await engine.ahandle_request(StartFlowRequest(flow_name=flow_name))
    finally:
        engine.event_manager.remove_listener_for_execution_event(CurrentDataNodeEvent, record)

    assert end_node.name in announced, f"The end node was never announced; announced: {announced!r}."
