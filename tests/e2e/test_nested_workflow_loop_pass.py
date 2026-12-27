"""A node inside an imported workflow asks for its loop pass with `GetLoopPassForNodeRequest` (#6584).

The imported workflow is `loop_probe_workflow.py`: a for-each loop group whose body node records what the
engine reports for it. It runs inside another for-each loop on the canvas, through a Workflow node or through a
node that imports and runs it the way the standard library's `SubflowWorkflowNode` does.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from griptape_nodes.common.loop_body_scope import LoopPass
from griptape_nodes.node_library.library_registry import LibraryRegistry
from griptape_nodes.retained_mode.events.connection_events import (
    CreateConnectionRequest,
    CreateConnectionResultSuccess,
)
from griptape_nodes.retained_mode.events.execution_events import StartFlowRequest, StartFlowResultSuccess
from griptape_nodes.retained_mode.events.library_events import (
    RegisterLibraryFromFileRequest,
    RegisterLibraryFromFileResultSuccess,
)
from griptape_nodes.retained_mode.events.parameter_events import SetParameterValueRequest
from tests.e2e.node_failure_support import create_node_in_flow, new_flow

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from griptape_nodes.exe_types.node_types import BaseNode
    from griptape_nodes.retained_mode.engine import Engine

pytestmark = pytest.mark.timeout(300, method="thread")

FIXTURES_DIR = Path(__file__).parent / "fixtures"
WORKFLOW_LIBRARY_DIR = FIXTURES_DIR / "workflow_node_library"
LOOP_LIBRARY_DIR = FIXTURES_DIR / "iterative_group_library"
LIBRARY_NAME = "Workflow Node Library"
# The loop executor packages a loop body with the Start and End Flow nodes of a library with this name.
LOOP_LIBRARY_NAME = "Griptape Nodes Library"
LOOP_PROBE_STEM = "loop_probe_workflow"
LOOP_PROBE_NODE_TYPE = "LoopProbeWorkflow"
# Both fixture loops iterate this fixed list.
LOOP_ITEMS = ("first", "second", "third")
OUTER_LOOP_NAME = "Outer Loop"
RUNNER_NAME = "Runner"
PROBE_NAME = "Probe"
INNER_LOOP_NAME = "Loop"


@pytest.fixture
def library_dir(tmp_path: Path, engine: Engine, materialize_library: Callable[..., Path]) -> Path:
    """Register the loop library and the workflow node library, with a Workflow node type for the probe workflow."""
    loop_json = materialize_library(
        tmp_path / "loop_library",
        template=LOOP_LIBRARY_DIR / "griptape_nodes_library.json",
        node_file=LOOP_LIBRARY_DIR / "iterative_group_nodes.py",
        name=LOOP_LIBRARY_NAME,
    )
    loop_result = engine.handle_request(RegisterLibraryFromFileRequest(file_path=str(loop_json)))
    assert isinstance(loop_result, RegisterLibraryFromFileResultSuccess), loop_result

    library_json = materialize_library(
        tmp_path / "library",
        template=WORKFLOW_LIBRARY_DIR / "griptape_nodes_library.json",
        node_file=WORKFLOW_LIBRARY_DIR / "workflow_node_nodes.py",
        extra_files=[WORKFLOW_LIBRARY_DIR / "shout_workflow.py", WORKFLOW_LIBRARY_DIR / f"{LOOP_PROBE_STEM}.py"],
    )
    schema = json.loads(library_json.read_text())
    schema["workflow_nodes"].append(
        {
            "node_type": LOOP_PROBE_NODE_TYPE,
            "workflow_path": f"{LOOP_PROBE_STEM}.py",
            "metadata": {"category": "test", "description": "loop probe", "display_name": "Loop Probe Workflow"},
        }
    )
    library_json.write_text(json.dumps(schema, indent=2))
    register_result = engine.handle_request(RegisterLibraryFromFileRequest(file_path=str(library_json)))
    assert isinstance(register_result, RegisterLibraryFromFileResultSuccess), register_result
    return library_json.parent


@pytest.fixture
def probe_class(library_dir: Path) -> Iterator[type[BaseNode]]:  # noqa: ARG001 - registers the fixture library
    """The probe node class, with its record of answers emptied before and after the test."""
    probe = LibraryRegistry.get_library(LIBRARY_NAME).get_node_class("NestingProbeNode")
    probe.found.clear()  # pyright: ignore[reportAttributeAccessIssue]
    yield probe
    probe.found.clear()  # pyright: ignore[reportAttributeAccessIssue]


def _connect(engine: Engine, source_node: str, source_param: str, target_node: str, target_param: str) -> None:
    result = engine.handle_request(
        CreateConnectionRequest(
            source_node_name=source_node,
            source_parameter_name=source_param,
            target_node_name=target_node,
            target_parameter_name=target_param,
        )
    )
    assert isinstance(result, CreateConnectionResultSuccess), result


def _create_runner(engine: Engine, flow_name: str, outer_loop: str, runner_kind: str, library_dir: Path) -> str:
    """Create the node that runs the probe workflow, as the body of `outer_loop`."""
    if runner_kind == "workflow_node":
        return create_node_in_flow(
            engine,
            LOOP_PROBE_NODE_TYPE,
            RUNNER_NAME,
            flow_name,
            library_name=LIBRARY_NAME,
            parent_group_name=outer_loop,
        )
    runner = create_node_in_flow(
        engine,
        "ImportAndRunWorkflowNode",
        RUNNER_NAME,
        flow_name,
        library_name=LIBRARY_NAME,
        parent_group_name=outer_loop,
    )
    set_result = engine.handle_request(
        SetParameterValueRequest(
            node_name=runner, parameter_name="workflow_name", value=(library_dir / LOOP_PROBE_STEM).as_posix()
        )
    )
    assert set_result.succeeded(), set_result
    return runner


@pytest.mark.parametrize("runner_kind", ["workflow_node", "subflow_workflow_node"])
@pytest.mark.asyncio
async def test_a_loop_inside_an_imported_workflow_in_a_loop_names_the_inner_placed_node(
    engine: Engine, library_dir: Path, probe_class: type[BaseNode], runner_kind: str
) -> None:
    """Each pass of the inner loop names the probe placed in that import, and only the inner loop's pass."""
    flow_name = new_flow(engine, "nested_loop_pass")
    outer_loop = create_node_in_flow(
        engine,
        "ProbeForEachGroupNode",
        OUTER_LOOP_NAME,
        flow_name,
        library_name=LOOP_LIBRARY_NAME,
        metadata={"position": {"x": 0, "y": 0}},
    )
    runner = _create_runner(engine, flow_name, outer_loop, runner_kind, library_dir)
    _connect(engine, outer_loop, "on_each", runner, "exec_in")
    _connect(engine, runner, "exec_out", outer_loop, "loop_complete")

    # Packaging a loop body needs a current flow, which the editor always has.
    with engine.context_manager.flow(flow_name):
        result = await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name=outer_loop))
    assert isinstance(result, StartFlowResultSuccess), result

    found = probe_class.found  # pyright: ignore[reportAttributeAccessIssue]
    expected = []
    for outer_index in range(len(LOOP_ITEMS)):
        placed_probe = _name_in_import(PROBE_NAME, outer_index, runner_kind)
        placed_loop = _name_in_import(INNER_LOOP_NAME, outer_index, runner_kind)
        expected.extend(
            (placed_probe, LoopPass(loop_node_name=placed_loop, index=index, count=len(LOOP_ITEMS), item=item))
            for index, item in enumerate(LOOP_ITEMS)
        )
    actual = []
    for answer in found:
        loop_pass = answer.loop_pass
        assert loop_pass is not None, answer
        # The outer loop's pass is not visible inside the imported workflow, so each answer holds one pass.
        actual.append((loop_pass.placed_node_name, *loop_pass.passes))
    assert actual == expected


def _name_in_import(name: str, outer_index: int, runner_kind: str) -> str:
    """The name the import made for the outer loop's pass `outer_index` gives the node the file calls `name`.

    A Workflow node's copy discards its import when the pass ends, so the next pass's import gets the file's
    names again. The Subflow Workflow stand-in keeps its imports, so each later one is suffixed.
    """
    if runner_kind == "workflow_node" or outer_index == 0:
        return name
    return f"{name}_{outer_index}"
