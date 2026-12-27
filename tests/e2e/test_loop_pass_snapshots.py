"""After a loop runs, `GetLoopPassSnapshotsRequest` returns what every pass ran with (#6581).

Each pass runs copies of the loop's body, and a loop running one pass at a time reuses the same
copies for every pass, so only the last pass's values are left on the canvas. These tests run real
loops of each kind and check every pass that delivered its result is kept with its own values, that
a second run replaces the first, and that a pass that failed or was skipped keeps nothing.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from griptape_nodes.common.loop_body_scope import LoopPass, LoopPassNodeSnapshot, LoopPassSnapshot
from griptape_nodes.exe_types.base_iterative_nodes import BaseIterativeStartNode
from griptape_nodes.node_library.library_registry import LibraryRegistry
from griptape_nodes.retained_mode.events.connection_events import (
    CreateConnectionRequest,
    CreateConnectionResultSuccess,
)
from griptape_nodes.retained_mode.events.execution_events import (
    GetLoopPassSnapshotsRequest,
    GetLoopPassSnapshotsResultFailure,
    GetLoopPassSnapshotsResultSuccess,
    StartFlowRequest,
)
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

FIXTURES_DIR = Path(__file__).parent / "fixtures"
START_END_NODE_FILE = FIXTURES_DIR / "loop_library" / "loop_nodes.py"
GROUP_NODE_FILE = FIXTURES_DIR / "iterative_group_library" / "iterative_group_nodes.py"
WHILE_NODE_FILE = FIXTURES_DIR / "loop_branch_library" / "loop_branch_nodes.py"
# The packager asks for its StartFlow/EndFlow endpoints from a library with this name.
LIBRARY_NAME = "Griptape Nodes Library"

START_NODE_NAME = "Loop Start"
GROUP_NAME = "ForEachGroup"
INNER_GROUP_NAME = "InnerGroup"
WHILE_GROUP_NAME = "WhileGroup"
BODY_NODE_NAME = "Body"
CONST_NODE_NAME = "Const"
FRAME_NODE_NAME = "Frame"
FILTER_NODE_NAME = "Filter"
STEP_NODE_NAME = "Step"
BRANCH_NODE_NAME = "Branch"
# The Start/End and loop group fixtures both iterate this fixed list.
LOOP_ITEMS = ("first", "second", "third")
# A While group runs once, then repeats up to its `max_iterations`.
WHILE_REPEATS = 2
WHILE_PASSES = WHILE_REPEATS + 1
ONE_AT_A_TIME = "Run Group Items One at a Time"
ALL_AT_ONCE = "Run Group Items All at Once"


def _register_library(
    engine: Engine, materialize_library: Callable[..., Path], node_file: Path, tmp_path: Path
) -> None:
    library_json = materialize_library(
        tmp_path / "library",
        template=node_file.parent / "griptape_nodes_library.json",
        node_file=node_file,
        name=LIBRARY_NAME,
    )
    register_result = engine.handle_request(RegisterLibraryFromFileRequest(file_path=str(library_json)))
    assert isinstance(register_result, RegisterLibraryFromFileResultSuccess), register_result


def _create_flow(engine: Engine) -> str:
    engine.context_manager.push_workflow(workflow_name="loop_pass_snapshots_wf")
    flow_result = engine.handle_request(
        CreateFlowRequest(parent_flow_name=None, flow_name="LoopFlow", set_as_new_context=False)
    )
    assert isinstance(flow_result, CreateFlowResultSuccess), flow_result
    return flow_result.flow_name


def _create_node(engine: Engine, node_type: str, node_name: str, parent_group_name: str | None = None) -> str:
    # An iterative Start node creates its End node beside it, which needs a position to offset from.
    result = engine.handle_request(
        CreateNodeRequest(
            node_type=node_type,
            specific_library_name=LIBRARY_NAME,
            node_name=node_name,
            parent_group_name=parent_group_name,
            metadata={"position": {"x": 0, "y": 0}},
        )
    )
    assert isinstance(result, CreateNodeResultSuccess), result
    return result.node_name


def _set(engine: Engine, node_name: str, parameter_name: str, value: object) -> None:
    result = engine.handle_request(
        SetParameterValueRequest(node_name=node_name, parameter_name=parameter_name, value=value)
    )
    assert isinstance(result, SetParameterValueResultSuccess), result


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


def _snapshots(engine: Engine, loop_node_name: str) -> list[LoopPassSnapshot]:
    result = engine.handle_request(GetLoopPassSnapshotsRequest(node_name=loop_node_name))
    assert isinstance(result, GetLoopPassSnapshotsResultSuccess), result
    assert result.passes is not None, "the passes ran in this process, so they should be kept"
    return result.passes


def _body_node(snapshot: LoopPassSnapshot, placed_node_name: str = BODY_NODE_NAME) -> LoopPassNodeSnapshot:
    (node,) = [node for node in snapshot.nodes if node.placed_node_name == placed_node_name]
    return node


def _body_value(
    snapshot: LoopPassSnapshot,
    parameter_name: str,
    *,
    is_output: bool = False,
    placed_node_name: str = BODY_NODE_NAME,
) -> object:
    """The value a node in the pass's body held for a parameter when the pass ended."""
    node = _body_node(snapshot, placed_node_name)
    commands = node.node_commands["commands"]
    assert isinstance(commands, dict)
    set_value_commands = commands["set_parameter_value_commands"]
    assert isinstance(set_value_commands, dict)
    (node_set_value_commands,) = set_value_commands.values()
    assert isinstance(node_set_value_commands, list)
    for entry in node_set_value_commands:
        assert isinstance(entry, dict)
        command = entry["set_parameter_value_command"]
        assert isinstance(command, dict)
        if command["parameter_name"] == parameter_name and command["is_output"] == is_output:
            return node.parameter_values[str(entry["unique_value_uuid"])]
    msg = f"The snapshot holds no value for '{parameter_name}'."
    raise AssertionError(msg)


class StartEndLoop:
    """A Start/End loop over the fixture's items, with one body node copying each item."""

    def __init__(self, engine: Engine, *, body_node_type: str, run_in_order: bool) -> None:
        self.engine = engine
        self.flow_name = _create_flow(engine)
        with engine.context_manager.flow(self.flow_name):
            self.start_name = _create_node(engine, "LoopStartNode", START_NODE_NAME)
            start_node = engine.node_manager.get_node_by_name(self.start_name)
            assert isinstance(start_node, BaseIterativeStartNode), start_node
            assert start_node.end_node is not None, "The Start node did not create its End node."
            self.end_name = start_node.end_node.name
            _set(engine, self.start_name, "run_in_order", run_in_order)
            body_name = _create_node(engine, body_node_type, BODY_NODE_NAME)
            _connect(engine, self.start_name, "current_item", body_name, "text")
            _connect(engine, self.start_name, "exec_out", body_name, "exec_in")
            _connect(engine, body_name, "exec_out", self.end_name, "add_item")
            _connect(engine, body_name, "result", self.end_name, "new_item_to_add")

    async def run(self) -> None:
        with self.engine.context_manager.flow(self.flow_name):
            await self.engine.ahandle_request(StartFlowRequest(flow_name=self.flow_name))


@pytest.mark.parametrize("run_in_order", [True, False])
@pytest.mark.asyncio
async def test_every_pass_of_a_start_end_loop_is_kept_with_its_own_values(
    tmp_path: Path, engine: Engine, materialize_library: Callable[..., Path], *, run_in_order: bool
) -> None:
    """Each pass keeps the item it ran with, asked for by either the End node or the Start node."""
    _register_library(engine, materialize_library, START_END_NODE_FILE, tmp_path)
    loop = StartEndLoop(engine, body_node_type="LoopBodyNode", run_in_order=run_in_order)

    await loop.run()

    passes = _snapshots(engine, loop.end_name)
    assert [snapshot.loop_pass for snapshot in passes] == [
        LoopPass(loop_node_name=START_NODE_NAME, index=index, count=len(LOOP_ITEMS), item=item)
        for index, item in enumerate(LOOP_ITEMS)
    ]
    for snapshot, item in zip(passes, LOOP_ITEMS, strict=True):
        assert _body_value(snapshot, "text") == item
        assert _body_value(snapshot, "result", is_output=True) == item
    assert _snapshots(engine, loop.start_name) == passes


@pytest.mark.asyncio
async def test_a_second_run_replaces_the_first_runs_passes(
    tmp_path: Path, engine: Engine, materialize_library: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A loop's passes are from its latest run only, even when that run has fewer passes."""
    _register_library(engine, materialize_library, START_END_NODE_FILE, tmp_path)
    loop = StartEndLoop(engine, body_node_type="LoopBodyNode", run_in_order=True)
    await loop.run()
    assert len(_snapshots(engine, loop.end_name)) == len(LOOP_ITEMS)

    start_class = LibraryRegistry.get_library(LIBRARY_NAME).get_node_class("LoopStartNode")
    monkeypatch.setattr(start_class, "ITEMS", ("only",))
    await loop.run()

    passes = _snapshots(engine, loop.end_name)
    assert [snapshot.loop_pass.item for snapshot in passes] == ["only"]
    assert _body_value(passes[0], "text") == "only"


@pytest.mark.parametrize("run_in_order", [True, False])
@pytest.mark.asyncio
async def test_a_failed_pass_keeps_nothing_and_the_others_keep_their_indexes(
    tmp_path: Path, engine: Engine, materialize_library: Callable[..., Path], *, run_in_order: bool
) -> None:
    """The pass whose body raised delivered no result, so it keeps nothing; the others keep their indexes."""
    _register_library(engine, materialize_library, START_END_NODE_FILE, tmp_path)
    loop = StartEndLoop(engine, body_node_type="FailOnSecondNode", run_in_order=run_in_order)

    await loop.run()

    passes = _snapshots(engine, loop.end_name)
    assert [(snapshot.loop_pass.index, snapshot.loop_pass.item) for snapshot in passes] == [(0, "first"), (2, "third")]
    assert [_body_value(snapshot, "text") for snapshot in passes] == ["first", "third"]


@pytest.mark.parametrize("execution_mode", [ONE_AT_A_TIME, ALL_AT_ONCE])
@pytest.mark.asyncio
async def test_every_pass_of_a_loop_group_is_kept_with_its_own_values(
    tmp_path: Path, engine: Engine, materialize_library: Callable[..., Path], execution_mode: str
) -> None:
    """Each pass of a loop group keeps the index its body ran with."""
    _register_library(engine, materialize_library, GROUP_NODE_FILE, tmp_path)
    flow_name = _create_flow(engine)
    with engine.context_manager.flow(flow_name):
        group_name = _create_node(engine, "ProbeForEachGroupNode", GROUP_NAME)
        _set(engine, group_name, "execution_mode", execution_mode)
        body_name = _create_node(engine, "LoopBodyControlNode", BODY_NODE_NAME, parent_group_name=group_name)
        _connect(engine, group_name, "on_each", body_name, "exec_in")
        _connect(engine, body_name, "exec_out", group_name, "loop_complete")
        _connect(engine, group_name, "index", body_name, "text")

        await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name=group_name))

    passes = _snapshots(engine, group_name)
    assert [snapshot.loop_pass.index for snapshot in passes] == list(range(len(LOOP_ITEMS)))
    for index, snapshot in enumerate(passes):
        assert snapshot.loop_pass.loop_node_name == GROUP_NAME
        assert _body_value(snapshot, "text") == index
        assert _body_value(snapshot, "result", is_output=True) == str(index)


@pytest.mark.parametrize("execution_mode", [ONE_AT_A_TIME, ALL_AT_ONCE])
@pytest.mark.asyncio
async def test_a_value_with_no_plain_form_is_named_and_the_rest_of_the_copy_is_kept(
    tmp_path: Path,
    engine: Engine,
    materialize_library: Callable[..., Path],
    caplog: pytest.LogCaptureFixture,
    execution_mode: str,
) -> None:
    """A body node holding a lock keeps its other values and names the lock's parameter, warned of once per run."""
    _register_library(engine, materialize_library, GROUP_NODE_FILE, tmp_path)
    flow_name = _create_flow(engine)
    with engine.context_manager.flow(flow_name):
        group_name = _create_node(engine, "ProbeForEachGroupNode", GROUP_NAME)
        _set(engine, group_name, "execution_mode", execution_mode)
        body_name = _create_node(engine, "LockHoldingControlNode", BODY_NODE_NAME, parent_group_name=group_name)
        _connect(engine, group_name, "on_each", body_name, "exec_in")
        _connect(engine, body_name, "exec_out", group_name, "loop_complete")
        _connect(engine, group_name, "index", body_name, "text")

        for _run in range(2):
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="griptape_nodes"):
                await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name=group_name))

            passes = _snapshots(engine, group_name)
            assert [snapshot.loop_pass.index for snapshot in passes] == list(range(len(LOOP_ITEMS)))
            for index, snapshot in enumerate(passes):
                assert _body_node(snapshot).parameters_left_out == ("handle",)
                assert _body_value(snapshot, "result", is_output=True) == str(index)
            assert caplog.text.count("leave out the output value of parameter 'handle'") == 1


@pytest.mark.parametrize("execution_mode", [ONE_AT_A_TIME, ALL_AT_ONCE])
@pytest.mark.asyncio
async def test_a_skipped_pass_keeps_nothing_and_the_others_keep_their_indexes(
    tmp_path: Path, engine: Engine, materialize_library: Callable[..., Path], execution_mode: str
) -> None:
    """A pass that leaves through the skip signal delivers no result, so only the other passes are kept."""
    _register_library(engine, materialize_library, GROUP_NODE_FILE, tmp_path)
    flow_name = _create_flow(engine)
    with engine.context_manager.flow(flow_name):
        group_name = _create_node(engine, "ProbeForEachGroupNode", GROUP_NAME)
        _set(engine, group_name, "execution_mode", execution_mode)
        filter_name = _create_node(engine, "SkipIndexOneControlNode", FILTER_NODE_NAME, parent_group_name=group_name)
        body_name = _create_node(engine, "LoopBodyControlNode", BODY_NODE_NAME, parent_group_name=group_name)
        _connect(engine, group_name, "on_each", filter_name, "exec_in")
        _connect(engine, group_name, "index", filter_name, "index")
        _connect(engine, filter_name, "keep", body_name, "exec_in")
        _connect(engine, filter_name, "drop", group_name, "skip_iteration")
        _connect(engine, body_name, "exec_out", group_name, "loop_complete")
        _connect(engine, group_name, "index", body_name, "text")

        await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name=group_name))

    passes = _snapshots(engine, group_name)
    assert [snapshot.loop_pass.index for snapshot in passes] == [0, 2]
    assert [_body_value(snapshot, "text") for snapshot in passes] == [0, 2]


@pytest.mark.parametrize("execution_mode", [ONE_AT_A_TIME, ALL_AT_ONCE])
@pytest.mark.asyncio
async def test_a_dependency_resolved_once_is_in_every_pass_with_its_value(
    tmp_path: Path, engine: Engine, materialize_library: Callable[..., Path], execution_mode: str
) -> None:
    """A body node that runs once and feeds every pass is kept in each pass with the value it fed."""
    _register_library(engine, materialize_library, GROUP_NODE_FILE, tmp_path)
    flow_name = _create_flow(engine)
    with engine.context_manager.flow(flow_name):
        group_name = _create_node(engine, "ProbeForEachGroupNode", GROUP_NAME)
        _set(engine, group_name, "execution_mode", execution_mode)
        const_name = _create_node(engine, "DoublerDataNode", CONST_NODE_NAME, parent_group_name=group_name)
        _set(engine, const_name, "value", 5)
        body_name = _create_node(engine, "LoopBodyControlNode", BODY_NODE_NAME, parent_group_name=group_name)
        _connect(engine, group_name, "on_each", body_name, "exec_in")
        _connect(engine, body_name, "exec_out", group_name, "loop_complete")
        _connect(engine, const_name, "doubled", body_name, "text")

        await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name=group_name))

    passes = _snapshots(engine, group_name)
    assert [snapshot.loop_pass.index for snapshot in passes] == list(range(len(LOOP_ITEMS)))
    for snapshot in passes:
        assert _body_value(snapshot, "doubled", is_output=True, placed_node_name=CONST_NODE_NAME) == 10  # noqa: PLR2004
        assert _body_value(snapshot, "text") == 10  # noqa: PLR2004


@pytest.mark.parametrize("execution_mode", [ONE_AT_A_TIME, ALL_AT_ONCE])
@pytest.mark.asyncio
async def test_a_node_inside_a_subflow_group_in_the_body_is_in_every_pass(
    tmp_path: Path, engine: Engine, materialize_library: Callable[..., Path], execution_mode: str
) -> None:
    """A node inside a plain subflow group in the loop body is kept with each pass's value."""
    _register_library(engine, materialize_library, GROUP_NODE_FILE, tmp_path)
    flow_name = _create_flow(engine)
    with engine.context_manager.flow(flow_name):
        group_name = _create_node(engine, "ProbeForEachGroupNode", GROUP_NAME)
        _set(engine, group_name, "execution_mode", execution_mode)
        step_name = _create_node(engine, "DoublerDataNode", STEP_NODE_NAME, parent_group_name=group_name)
        frame_name = _create_node(engine, "FrameGroupNode", FRAME_NODE_NAME, parent_group_name=group_name)
        body_name = _create_node(engine, "LoopBodyControlNode", BODY_NODE_NAME, parent_group_name=frame_name)
        _connect(engine, group_name, "on_each", frame_name, "group_exec_in")
        _connect(engine, frame_name, "on_start", body_name, "exec_in")
        _connect(engine, body_name, "exec_out", frame_name, "group_complete")
        _connect(engine, frame_name, "group_exec_out", group_name, "loop_complete")
        _connect(engine, group_name, "index", step_name, "value")
        _connect(engine, step_name, "doubled", body_name, "text")

        await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name=group_name))

    passes = _snapshots(engine, group_name)
    assert [snapshot.loop_pass.index for snapshot in passes] == list(range(len(LOOP_ITEMS)))
    for index, snapshot in enumerate(passes):
        assert {node.placed_node_name for node in snapshot.nodes} >= {FRAME_NODE_NAME, BODY_NODE_NAME}
        assert _body_value(snapshot, "text") == 2 * index
        assert _body_value(snapshot, "result", is_output=True) == str(2 * index)


@pytest.mark.parametrize("outer_mode", [ONE_AT_A_TIME, ALL_AT_ONCE])
@pytest.mark.parametrize("inner_mode", [ONE_AT_A_TIME, ALL_AT_ONCE])
@pytest.mark.asyncio
async def test_a_loop_inside_a_loop_keeps_every_inner_pass_inside_each_outer_pass(
    tmp_path: Path, engine: Engine, materialize_library: Callable[..., Path], outer_mode: str, inner_mode: str
) -> None:
    """Each outer pass holds every pass the inner loop ran in it, not just the inner loop's last."""
    _register_library(engine, materialize_library, GROUP_NODE_FILE, tmp_path)
    flow_name = _create_flow(engine)
    with engine.context_manager.flow(flow_name):
        outer_name = _create_node(engine, "ProbeForEachGroupNode", GROUP_NAME)
        _set(engine, outer_name, "execution_mode", outer_mode)
        inner_name = _create_node(engine, "ProbeForEachGroupNode", INNER_GROUP_NAME, parent_group_name=outer_name)
        _set(engine, inner_name, "execution_mode", inner_mode)
        body_name = _create_node(engine, "LoopBodyControlNode", BODY_NODE_NAME, parent_group_name=inner_name)
        _connect(engine, inner_name, "on_each", body_name, "exec_in")
        _connect(engine, body_name, "exec_out", inner_name, "loop_complete")
        _connect(engine, inner_name, "index", body_name, "text")
        _connect(engine, outer_name, "on_each", inner_name, "exec_in")
        _connect(engine, inner_name, "exec_out", outer_name, "loop_complete")

        await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name=outer_name))

    outer_passes = _snapshots(engine, outer_name)
    assert [snapshot.loop_pass.index for snapshot in outer_passes] == list(range(len(LOOP_ITEMS)))
    for outer_pass in outer_passes:
        inner_copy = _body_node(outer_pass, INNER_GROUP_NAME)
        assert inner_copy.inner_loop_passes is not None
        inner_passes = list(inner_copy.inner_loop_passes)
        assert [inner.loop_pass.loop_node_name for inner in inner_passes] == [INNER_GROUP_NAME] * len(LOOP_ITEMS)
        assert [_body_value(inner, "text") for inner in inner_passes] == list(range(len(LOOP_ITEMS)))
    # The inner loop ran only as copies, so its own name has no passes of its own.
    assert _snapshots(engine, inner_name) == []


@pytest.mark.asyncio
async def test_an_outer_pass_that_goes_around_the_inner_loop_carries_no_inner_passes(
    tmp_path: Path, engine: Engine, materialize_library: Callable[..., Path]
) -> None:
    """An outer pass that never reaches the inner loop carries none of an earlier pass's inner passes.

    Passes run one at a time reuse the inner loop's copy. Pass 1 runs the inner loop and is then
    skipped, so it isn't kept; pass 2 goes around the inner loop.
    """
    _register_library(engine, materialize_library, GROUP_NODE_FILE, tmp_path)
    flow_name = _create_flow(engine)
    with engine.context_manager.flow(flow_name):
        outer_name = _create_node(engine, "ProbeForEachGroupNode", GROUP_NAME)
        _set(engine, outer_name, "execution_mode", ONE_AT_A_TIME)
        around_name = _create_node(engine, "DropIndexTwoControlNode", BRANCH_NODE_NAME, parent_group_name=outer_name)
        inner_name = _create_node(engine, "ProbeForEachGroupNode", INNER_GROUP_NAME, parent_group_name=outer_name)
        body_name = _create_node(engine, "LoopBodyControlNode", BODY_NODE_NAME, parent_group_name=inner_name)
        filter_name = _create_node(engine, "SkipIndexOneControlNode", FILTER_NODE_NAME, parent_group_name=outer_name)
        _connect(engine, inner_name, "on_each", body_name, "exec_in")
        _connect(engine, body_name, "exec_out", inner_name, "loop_complete")
        _connect(engine, inner_name, "index", body_name, "text")
        _connect(engine, outer_name, "on_each", around_name, "exec_in")
        _connect(engine, outer_name, "index", around_name, "index")
        _connect(engine, around_name, "keep", inner_name, "exec_in")
        _connect(engine, around_name, "drop", outer_name, "loop_complete")
        _connect(engine, inner_name, "exec_out", filter_name, "exec_in")
        _connect(engine, outer_name, "index", filter_name, "index")
        _connect(engine, filter_name, "keep", outer_name, "loop_complete")
        _connect(engine, filter_name, "drop", outer_name, "skip_iteration")

        await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name=outer_name))

    outer_passes = _snapshots(engine, outer_name)
    assert [snapshot.loop_pass.index for snapshot in outer_passes] == [0, 2]
    inner_copies = [_body_node(snapshot, INNER_GROUP_NAME) for snapshot in outer_passes]
    assert [len(inner_copy.inner_loop_passes or ()) for inner_copy in inner_copies] == [len(LOOP_ITEMS), 0]


@pytest.mark.asyncio
async def test_every_pass_of_a_while_group_is_kept(
    tmp_path: Path, engine: Engine, materialize_library: Callable[..., Path]
) -> None:
    """A While group's passes are kept with no count, since it doesn't know how many it will run."""
    _register_library(engine, materialize_library, WHILE_NODE_FILE, tmp_path)
    flow_name = _create_flow(engine)
    with engine.context_manager.flow(flow_name):
        group_name = _create_node(engine, "ProbeWhileGroupNode", WHILE_GROUP_NAME)
        _set(engine, group_name, "max_iterations", WHILE_REPEATS)
        branch_name = _create_node(engine, "BranchNode", BRANCH_NODE_NAME, parent_group_name=group_name)
        _set(engine, branch_name, "take", "yes")
        step_name = _create_node(engine, "StepNode", STEP_NODE_NAME, parent_group_name=group_name)
        _connect(engine, branch_name, "yes", step_name, "exec_in")
        _connect(engine, step_name, "exec_out", group_name, "continue_loop")
        _connect(engine, branch_name, "no", group_name, "done")
        type(engine.node_manager.get_node_by_name(branch_name)).runs.clear()  # type: ignore[attr-defined]
        type(engine.node_manager.get_node_by_name(step_name)).runs.clear()  # type: ignore[attr-defined]

        await engine.ahandle_request(StartFlowRequest(flow_name=flow_name))

    passes = _snapshots(engine, group_name)
    assert [(snapshot.loop_pass.index, snapshot.loop_pass.count) for snapshot in passes] == [
        (index, None) for index in range(WHILE_PASSES)
    ]
    for snapshot in passes:
        assert {node.placed_node_name for node in snapshot.nodes} == {BRANCH_NODE_NAME, STEP_NODE_NAME}


@pytest.mark.asyncio
async def test_a_loop_that_has_not_run_has_no_passes_and_other_nodes_fail(
    tmp_path: Path, engine: Engine, materialize_library: Callable[..., Path]
) -> None:
    """A loop yet to run has no passes; a node that isn't a loop, or doesn't exist, is a failure."""
    _register_library(engine, materialize_library, START_END_NODE_FILE, tmp_path)
    loop = StartEndLoop(engine, body_node_type="LoopBodyNode", run_in_order=True)

    assert _snapshots(engine, loop.end_name) == []
    not_a_loop = engine.handle_request(GetLoopPassSnapshotsRequest(node_name=BODY_NODE_NAME))
    assert isinstance(not_a_loop, GetLoopPassSnapshotsResultFailure), not_a_loop
    assert "isn't a loop" in str(not_a_loop.result_details)
    unknown = engine.handle_request(GetLoopPassSnapshotsRequest(node_name="No Such Node"))
    assert isinstance(unknown, GetLoopPassSnapshotsResultFailure), unknown
    assert "no node with that name exists" in str(unknown.result_details)
