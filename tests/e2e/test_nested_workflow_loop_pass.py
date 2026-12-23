"""A node asks `GetLoopPassForNodeRequest` for its loop pass and the workflows it runs inside (#6584).

`loop_probe_workflow.py` is a for-each loop group whose body node records what the engine reports for it. It
runs inside another for-each loop on the canvas, through a Workflow node or through a node that imports and runs
it the way the standard library's `SubflowWorkflowNode` does. `countdown_probe_workflow.py` records what the
engine reports and then runs itself through a Workflow node while text is left, one level per character.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from griptape_nodes.common.loop_body_scope import LoopPass
from griptape_nodes.common.workflow_nesting import NodeNesting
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
from griptape_nodes.retained_mode.events.node_events import AddNodesToNodeGroupRequest
from griptape_nodes.retained_mode.events.parameter_events import SetParameterValueRequest
from tests.e2e.node_failure_support import create_node_in_flow, new_flow
from tests.e2e.workflow_node_support import expected_level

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
COUNTDOWN_PROBE_STEM = "countdown_probe_workflow"
COUNTDOWN_PROBE_NODE_TYPE = "CountdownProbeWorkflow"
# The name `countdown_probe_workflow.py` gives the Workflow node that runs it again.
COUNTDOWN_PROBE_INNER_NAME = "Countdown Workflow"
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
        extra_files=[
            WORKFLOW_LIBRARY_DIR / "shout_workflow.py",
            WORKFLOW_LIBRARY_DIR / f"{LOOP_PROBE_STEM}.py",
            WORKFLOW_LIBRARY_DIR / f"{COUNTDOWN_PROBE_STEM}.py",
        ],
    )
    schema = json.loads(library_json.read_text())
    schema["workflow_nodes"].extend(
        [
            {
                "node_type": LOOP_PROBE_NODE_TYPE,
                "workflow_path": f"{LOOP_PROBE_STEM}.py",
                "metadata": {"category": "test", "description": "loop probe", "display_name": "Loop Probe Workflow"},
            },
            {
                "node_type": COUNTDOWN_PROBE_NODE_TYPE,
                "workflow_path": f"{COUNTDOWN_PROBE_STEM}.py",
                "metadata": {
                    "category": "test",
                    "description": "countdown probe",
                    "display_name": "Countdown Probe Workflow",
                },
            },
        ]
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


async def _run_in_outer_loop(engine: Engine, library_dir: Path, runner_kind: str) -> None:
    """Run the probe workflow as the body of a for-each loop on the canvas."""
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


@pytest.mark.parametrize("runner_kind", ["workflow_node", "subflow_workflow_node"])
@pytest.mark.asyncio
async def test_a_loop_inside_an_imported_workflow_in_a_loop_names_the_inner_placed_node(
    engine: Engine, library_dir: Path, probe_class: type[BaseNode], runner_kind: str
) -> None:
    """Each pass of the inner loop names the probe placed in that import, and only the inner loop's pass."""
    await _run_in_outer_loop(engine, library_dir, runner_kind)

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


@pytest.mark.parametrize("runner_kind", ["workflow_node", "subflow_workflow_node"])
@pytest.mark.asyncio
async def test_the_node_running_a_workflow_in_a_loop_holds_the_outer_pass_and_the_file_names_the_rest(
    engine: Engine, library_dir: Path, probe_class: type[BaseNode], runner_kind: str
) -> None:
    """The outer loop's pass sits on the runner's level; the probe and the inner loop keep the file's names."""
    await _run_in_outer_loop(engine, library_dir, runner_kind)

    workflow_path = library_dir / f"{LOOP_PROBE_STEM}.py"
    expected = [
        NodeNesting(
            node_name=PROBE_NAME,
            workflow_nodes=(
                expected_level(
                    engine,
                    workflow_path,
                    RUNNER_NAME,
                    1,
                    (
                        LoopPass(
                            loop_node_name=OUTER_LOOP_NAME, index=outer_index, count=len(LOOP_ITEMS), item=outer_item
                        ),
                    ),
                ),
            ),
            loop_passes=(LoopPass(loop_node_name=INNER_LOOP_NAME, index=index, count=len(LOOP_ITEMS), item=item),),
        )
        for outer_index, outer_item in enumerate(LOOP_ITEMS)
        for index, item in enumerate(LOOP_ITEMS)
    ]
    assert [answer.nesting for answer in probe_class.found] == expected  # pyright: ignore[reportAttributeAccessIssue]


@pytest.mark.asyncio
async def test_each_level_of_a_workflow_that_runs_itself_names_its_node_file_and_depth(
    engine: Engine, library_dir: Path, probe_class: type[BaseNode]
) -> None:
    """Text "abc" runs the workflow four times; the probe at each level names every Workflow node above it.

    Every level imports the same file into the workflow, so the import renames its nodes, and each level still
    names the Workflow node as the file does.
    """
    flow_name = new_flow(engine, "recursive_nesting")
    runner = create_node_in_flow(engine, COUNTDOWN_PROBE_NODE_TYPE, RUNNER_NAME, flow_name, library_name=LIBRARY_NAME)
    set_result = engine.handle_request(SetParameterValueRequest(node_name=runner, parameter_name="text", value="abc"))
    assert set_result.succeeded(), set_result

    result = await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name=runner))
    assert isinstance(result, StartFlowResultSuccess), result

    workflow_path = library_dir / f"{COUNTDOWN_PROBE_STEM}.py"
    level_names = [RUNNER_NAME, *[COUNTDOWN_PROBE_INNER_NAME] * len("abc")]
    expected = [
        NodeNesting(
            node_name=PROBE_NAME,
            workflow_nodes=tuple(
                expected_level(engine, workflow_path, level_names[index], index + 1) for index in range(depth)
            ),
            loop_passes=(),
        )
        for depth in range(1, len(level_names) + 1)
    ]
    found = probe_class.found  # pyright: ignore[reportAttributeAccessIssue]
    assert [answer.nesting for answer in found] == expected
    assert [answer.loop_pass for answer in found] == [None] * len(expected)


@pytest.mark.asyncio
async def test_a_workflow_node_grouped_after_a_run_keeps_its_level(
    engine: Engine, library_dir: Path, probe_class: type[BaseNode]
) -> None:
    """A Workflow node keeps its import when moved into a group, and the probe inside still names it."""
    flow_name = new_flow(engine, "grouped_runner_nesting")
    runner = create_node_in_flow(engine, COUNTDOWN_PROBE_NODE_TYPE, RUNNER_NAME, flow_name, library_name=LIBRARY_NAME)
    first = await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name=runner))
    assert isinstance(first, StartFlowResultSuccess), first
    group = create_node_in_flow(engine, "FixtureGroupNode", "Group", flow_name, library_name=LIBRARY_NAME)
    grouped = engine.handle_request(AddNodesToNodeGroupRequest(node_names=[runner], node_group_name=group))
    assert grouped.succeeded(), grouped
    probe_class.found.clear()  # pyright: ignore[reportAttributeAccessIssue]

    second = await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name=group))

    assert isinstance(second, StartFlowResultSuccess), second
    expected = NodeNesting(
        node_name=PROBE_NAME,
        workflow_nodes=(expected_level(engine, library_dir / f"{COUNTDOWN_PROBE_STEM}.py", RUNNER_NAME, 1),),
        loop_passes=(),
    )
    found = probe_class.found  # pyright: ignore[reportAttributeAccessIssue]
    assert [answer.nesting for answer in found] == [expected]


@pytest.mark.asyncio
async def test_a_node_on_the_canvas_outside_any_loop_has_no_nesting(
    engine: Engine, probe_class: type[BaseNode]
) -> None:
    """A node in neither a loop nor a nested workflow gets neither a pass nor a nesting."""
    flow_name = new_flow(engine, "canvas_nesting")
    probe = create_node_in_flow(engine, "NestingProbeNode", PROBE_NAME, flow_name, library_name=LIBRARY_NAME)

    result = await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name=probe))
    assert isinstance(result, StartFlowResultSuccess), result

    found = probe_class.found  # pyright: ignore[reportAttributeAccessIssue]
    assert [(answer.loop_pass, answer.nesting) for answer in found] == [(None, None)]


@pytest.mark.asyncio
async def test_a_node_in_a_canvas_loop_has_its_passes_and_no_levels(
    engine: Engine, probe_class: type[BaseNode]
) -> None:
    """A canvas loop's body node gets the same passes in its nesting as in its loop pass, and no levels."""
    flow_name = new_flow(engine, "canvas_loop_nesting")
    loop = create_node_in_flow(
        engine,
        "ProbeForEachGroupNode",
        OUTER_LOOP_NAME,
        flow_name,
        library_name=LOOP_LIBRARY_NAME,
        metadata={"position": {"x": 0, "y": 0}},
    )
    probe = create_node_in_flow(
        engine, "NestingProbeNode", PROBE_NAME, flow_name, library_name=LIBRARY_NAME, parent_group_name=loop
    )
    _connect(engine, loop, "on_each", probe, "exec_in")
    _connect(engine, probe, "exec_out", loop, "loop_complete")

    with engine.context_manager.flow(flow_name):
        result = await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name=loop))
    assert isinstance(result, StartFlowResultSuccess), result

    found = probe_class.found  # pyright: ignore[reportAttributeAccessIssue]
    assert len(found) == len(LOOP_ITEMS)
    for answer in found:
        assert answer.loop_pass is not None, answer
        assert answer.nesting == NodeNesting(
            node_name=PROBE_NAME, workflow_nodes=(), loop_passes=answer.loop_pass.passes
        )
    assert [answer.loop_pass.passes for answer in found] == [
        (LoopPass(loop_node_name=OUTER_LOOP_NAME, index=index, count=len(LOOP_ITEMS), item=item),)
        for index, item in enumerate(LOOP_ITEMS)
    ]
