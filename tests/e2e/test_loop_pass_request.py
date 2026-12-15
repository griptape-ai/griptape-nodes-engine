"""A node running in a loop can ask which pass it is running with `GetLoopPassForNodeRequest` (#6581).

Each test runs a real loop whose body node, while it runs, sends the request for its own name, once
from the thread it runs on and once from a thread it starts itself, the way a library's save code
might. Covers loop groups in both execution modes, Start/End loops, a loop inside a loop of each kind
(with the two loops in every pairing of modes), a loop whose body is in a Subflow Node Group, plus a
pass that fails.
"""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from griptape_nodes.common.loop_body_scope import LoopPass, LoopPassForNode
from griptape_nodes.exe_types.base_iterative_nodes import BaseIterativeStartNode
from griptape_nodes.node_library.library_registry import LibraryRegistry
from griptape_nodes.retained_mode.events.connection_events import (
    CreateConnectionRequest,
    CreateConnectionResultSuccess,
)
from griptape_nodes.retained_mode.events.execution_events import (
    GetLoopPassForNodeRequest,
    GetLoopPassForNodeResultFailure,
    GetLoopPassForNodeResultSuccess,
    StartFlowRequest,
)
from griptape_nodes.retained_mode.events.flow_events import CreateFlowRequest, CreateFlowResultSuccess
from griptape_nodes.retained_mode.events.library_events import (
    RegisterLibraryFromFileRequest,
    RegisterLibraryFromFileResultSuccess,
)
from griptape_nodes.retained_mode.events.node_events import CreateNodeRequest, CreateNodeResultSuccess
from griptape_nodes.retained_mode.events.parameter_events import SetParameterValueRequest

if TYPE_CHECKING:
    from collections.abc import Callable

    from griptape_nodes.exe_types.node_types import BaseNode
    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

# Timeout with thread dump.
pytestmark = pytest.mark.timeout(300, method="thread")

FIXTURES_DIR = Path(__file__).parent / "fixtures"
GROUP_LIBRARY_DIR = FIXTURES_DIR / "iterative_group_library"
GROUP_NODE_FILE = GROUP_LIBRARY_DIR / "iterative_group_nodes.py"
START_END_LIBRARY_DIR = FIXTURES_DIR / "loop_library"
START_END_NODE_FILE = START_END_LIBRARY_DIR / "loop_nodes.py"
SUBFLOW_LIBRARY_DIR = FIXTURES_DIR / "subflow_library"
SUBFLOW_NODE_FILE = SUBFLOW_LIBRARY_DIR / "subflow_echo_node.py"
SUBFLOW_LIBRARY_NAME = "Loop Pass Subflow Library"
# The packager asks for its StartFlow/EndFlow endpoints from a library with this name.
LIBRARY_NAME = "Griptape Nodes Library"

OUTER_GROUP_NAME = "ForEachGroup"
INNER_GROUP_NAME = "InnerGroup"
BODY_NODE_NAME = "Body"
SUBFLOW_GROUP_NAME = "Subflow Group"
START_NODE_NAME = "Loop Start"
OUTER_START_NODE_NAME = "Outer Loop Start"
# Both fixture loops iterate a fixed three-item list.
ITEMS_PER_LOOP = 3
ONE_AT_A_TIME = "Run Group Items One at a Time"
ALL_AT_ONCE = "Run Group Items All at Once"


@dataclass
class PassLookup:
    """What one run of a body node learned about its pass."""

    node_name: str
    on_node_thread: GetLoopPassForNodeResultSuccess | GetLoopPassForNodeResultFailure
    on_library_thread: GetLoopPassForNodeResultSuccess | GetLoopPassForNodeResultFailure


class PassLookups:
    """Makes a node class ask for its pass each time one of its nodes runs, and keeps the answers."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.lookups: list[PassLookup] = []
        self.workflow: WorkflowRuntime | None = None
        self._monkeypatch = monkeypatch

    @property
    def found(self) -> list[LoopPassForNode]:
        """The pass each run found from its own thread, in the order the runs started."""
        found = []
        for lookup in self.lookups:
            assert isinstance(lookup.on_node_thread, GetLoopPassForNodeResultSuccess), lookup
            assert lookup.on_node_thread.loop_pass is not None, f"'{lookup.node_name}' found no pass"
            found.append(lookup.on_node_thread.loop_pass)
        return found

    def watch(self, node_type: str) -> None:
        node_class = LibraryRegistry.get_library(LIBRARY_NAME).get_node_class(node_type)
        original_process = node_class.process
        lookups = self

        def process(node: BaseNode) -> Any:
            lookups.record(node)
            return original_process(node)

        self._monkeypatch.setattr(node_class, "process", process)

    def record(self, node: BaseNode) -> None:
        workflow = node.workflow
        assert workflow is not None, f"'{node.name}' ran outside a workflow"
        self.workflow = workflow
        request = GetLoopPassForNodeRequest(node_name=node.name)
        on_node_thread = workflow.handle_request(request)
        with ThreadPoolExecutor(max_workers=1) as pool:
            on_library_thread = pool.submit(workflow.handle_request, request).result()
        assert isinstance(on_node_thread, GetLoopPassForNodeResultSuccess | GetLoopPassForNodeResultFailure)
        assert isinstance(on_library_thread, GetLoopPassForNodeResultSuccess | GetLoopPassForNodeResultFailure)
        self.lookups.append(PassLookup(node.name, on_node_thread, on_library_thread))

    def assert_threads_agree(self) -> None:
        for lookup in self.lookups:
            assert lookup.on_library_thread == lookup.on_node_thread, (
                f"'{lookup.node_name}' found a different pass from a thread it started"
            )

    def assert_none_still_registered(self, engine: Engine) -> None:
        assert self.workflow is not None
        registry = engine.flow_manager._node_executor.loop_pass_registry
        for lookup in self.lookups:
            assert registry.loop_pass_for(self.workflow.workflow_id, lookup.node_name) is None, (
                f"'{lookup.node_name}' is still registered after the loop finished"
            )


@pytest.fixture
def pass_lookups(monkeypatch: pytest.MonkeyPatch) -> PassLookups:
    """Record what the body nodes of the test's loop find about their passes."""
    return PassLookups(monkeypatch)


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


def _register_subflow_library(engine: Engine, materialize_library: Callable[..., Path], tmp_path: Path) -> None:
    library_json = materialize_library(
        tmp_path / "subflow_library",
        template=SUBFLOW_LIBRARY_DIR / "griptape_nodes_library.json",
        node_file=SUBFLOW_NODE_FILE,
        name=SUBFLOW_LIBRARY_NAME,
    )
    register_result = engine.handle_request(RegisterLibraryFromFileRequest(file_path=str(library_json)))
    assert isinstance(register_result, RegisterLibraryFromFileResultSuccess), register_result


def _create_flow(engine: Engine, workflow_name: str) -> str:
    engine.context_manager.push_workflow(workflow_name=workflow_name)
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


def _create_subflow_group(engine: Engine, member_names: list[str], parent_group_name: str | None = None) -> str:
    """Put the members in a Subflow Node Group that runs locally."""
    result = engine.handle_request(
        CreateNodeRequest(
            node_type="SubflowGroupNode",
            specific_library_name=SUBFLOW_LIBRARY_NAME,
            node_name=SUBFLOW_GROUP_NAME,
            node_names_to_add=member_names,
            parent_group_name=parent_group_name,
            metadata={"position": {"x": 0, "y": 0}},
        )
    )
    assert isinstance(result, CreateNodeResultSuccess), result
    return result.node_name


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


def _create_group_loop(
    engine: Engine, group_name: str, execution_mode: str, parent_group_name: str | None = None
) -> str:
    name = _create_node(engine, "ProbeForEachGroupNode", group_name, parent_group_name=parent_group_name)
    engine.handle_request(
        SetParameterValueRequest(parameter_name="execution_mode", node_name=name, value=execution_mode)
    )
    return name


def _wire_loop_body(engine: Engine, group_name: str, body_name: str) -> None:
    """Wire the body so every pass runs it again, as a real graph does."""
    _connect(engine, group_name, "on_each", body_name, "exec_in")
    _connect(engine, body_name, "exec_out", group_name, "loop_complete")


@pytest.mark.parametrize("execution_mode", [ONE_AT_A_TIME, ALL_AT_ONCE])
@pytest.mark.asyncio
async def test_each_pass_of_a_loop_group_is_found_by_its_copy(
    tmp_path: Path,
    engine: Engine,
    materialize_library: Callable[..., Path],
    pass_lookups: PassLookups,
    execution_mode: str,
) -> None:
    """Every pass of a loop group is found by the copy running it, from its thread and one it starts."""
    _register_library(engine, materialize_library, GROUP_NODE_FILE, tmp_path)
    pass_lookups.watch("LoopBodyControlNode")
    flow_name = _create_flow(engine, "loop_pass_group_wf")
    with engine.context_manager.flow(flow_name):
        group_name = _create_group_loop(engine, OUTER_GROUP_NAME, execution_mode)
        body_name = _create_node(engine, "LoopBodyControlNode", BODY_NODE_NAME, parent_group_name=group_name)
        _wire_loop_body(engine, group_name, body_name)

        await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name=group_name))

    found = pass_lookups.found
    assert {loop_pass.placed_node_name for loop_pass in found} == {BODY_NODE_NAME}
    assert Counter(loop_pass.passes for loop_pass in found) == Counter(
        [(LoopPass(loop_node_name=OUTER_GROUP_NAME, index=index),) for index in range(ITEMS_PER_LOOP)]
    )
    for lookup, loop_pass in zip(pass_lookups.lookups, found, strict=True):
        assert loop_pass.body_node_names == {lookup.node_name: BODY_NODE_NAME}
    copy_names = [lookup.node_name for lookup in pass_lookups.lookups]
    if execution_mode == ONE_AT_A_TIME:
        # One copy of the body runs every pass, so the passes follow one another under one name.
        assert len(set(copy_names)) == 1, copy_names
        assert [loop_pass.passes[-1].index for loop_pass in found] == list(range(ITEMS_PER_LOOP))
    else:
        assert len(set(copy_names)) == ITEMS_PER_LOOP, copy_names
    pass_lookups.assert_threads_agree()
    pass_lookups.assert_none_still_registered(engine)


@pytest.mark.parametrize("outer_mode", [ONE_AT_A_TIME, ALL_AT_ONCE])
@pytest.mark.parametrize("inner_mode", [ONE_AT_A_TIME, ALL_AT_ONCE])
@pytest.mark.asyncio
async def test_a_nested_loop_names_the_outer_pass_then_the_inner_by_placed_names(  # noqa: PLR0913 (fixtures plus both loops' modes)
    tmp_path: Path,
    engine: Engine,
    materialize_library: Callable[..., Path],
    pass_lookups: PassLookups,
    *,
    outer_mode: str,
    inner_mode: str,
) -> None:
    """A body two loops deep finds the outer loop's pass, then the inner loop's, as the artist named them."""
    _register_library(engine, materialize_library, GROUP_NODE_FILE, tmp_path)
    pass_lookups.watch("LoopBodyControlNode")
    flow_name = _create_flow(engine, "loop_pass_nested_wf")
    with engine.context_manager.flow(flow_name):
        outer_name = _create_group_loop(engine, OUTER_GROUP_NAME, outer_mode)
        inner_name = _create_group_loop(engine, INNER_GROUP_NAME, inner_mode, parent_group_name=outer_name)
        body_name = _create_node(engine, "LoopBodyControlNode", BODY_NODE_NAME, parent_group_name=inner_name)
        _wire_loop_body(engine, inner_name, body_name)
        _wire_loop_body(engine, outer_name, inner_name)

        await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name=outer_name))

    found = pass_lookups.found
    assert {loop_pass.placed_node_name for loop_pass in found} == {BODY_NODE_NAME}
    assert Counter(loop_pass.passes for loop_pass in found) == Counter(
        [
            (
                LoopPass(loop_node_name=OUTER_GROUP_NAME, index=outer),
                LoopPass(loop_node_name=INNER_GROUP_NAME, index=inner),
            )
            for outer in range(ITEMS_PER_LOOP)
            for inner in range(ITEMS_PER_LOOP)
        ]
    )
    pass_lookups.assert_threads_agree()
    pass_lookups.assert_none_still_registered(engine)


async def _run_start_end_loop(  # noqa: PLR0913 (fixtures plus the knobs that shape the loop)
    engine: Engine,
    materialize_library: Callable[..., Path],
    tmp_path: Path,
    pass_lookups: PassLookups,
    *,
    body_node_type: str,
    run_in_order: bool,
    body_in_subflow_group: bool = False,
) -> None:
    _register_library(engine, materialize_library, START_END_NODE_FILE, tmp_path)
    if body_in_subflow_group:
        _register_subflow_library(engine, materialize_library, tmp_path)
    pass_lookups.watch(body_node_type)
    flow_name = _create_flow(engine, "loop_pass_start_end_wf")
    with engine.context_manager.flow(flow_name):
        start_name = _create_node(engine, "LoopStartNode", START_NODE_NAME)
        body_name = _create_node(engine, body_node_type, BODY_NODE_NAME)
        start_node = engine.node_manager.get_node_by_name(start_name)
        assert isinstance(start_node, BaseIterativeStartNode), start_node
        end_node = start_node.end_node
        assert end_node is not None, "The Start node did not create its End node."
        engine.handle_request(
            SetParameterValueRequest(node_name=start_name, parameter_name="run_in_order", value=run_in_order)
        )
        _connect(engine, start_name, "current_item", body_name, "text")
        _connect(engine, start_name, "exec_out", body_name, "exec_in")
        _connect(engine, body_name, "exec_out", end_node.name, "add_item")
        _connect(engine, body_name, "result", end_node.name, "new_item_to_add")
        if body_in_subflow_group:
            _create_subflow_group(engine, [body_name])

        await engine.ahandle_request(StartFlowRequest(flow_name=flow_name))


@pytest.mark.parametrize("run_in_order", [True, False])
@pytest.mark.asyncio
async def test_a_start_end_loop_pass_is_named_by_its_start_node(
    tmp_path: Path,
    engine: Engine,
    materialize_library: Callable[..., Path],
    pass_lookups: PassLookups,
    *,
    run_in_order: bool,
) -> None:
    """A Start/End loop's passes are recorded under its Start node."""
    await _run_start_end_loop(
        engine, materialize_library, tmp_path, pass_lookups, body_node_type="LoopBodyNode", run_in_order=run_in_order
    )

    found = pass_lookups.found
    assert {loop_pass.placed_node_name for loop_pass in found} == {BODY_NODE_NAME}
    assert Counter(loop_pass.passes for loop_pass in found) == Counter(
        [(LoopPass(loop_node_name=START_NODE_NAME, index=index),) for index in range(ITEMS_PER_LOOP)]
    )
    pass_lookups.assert_threads_agree()
    pass_lookups.assert_none_still_registered(engine)


def _create_start_end_pair(engine: Engine, start_name: str, *, run_in_order: bool) -> BaseIterativeStartNode:
    name = _create_node(engine, "LoopStartNode", start_name)
    start_node = engine.node_manager.get_node_by_name(name)
    assert isinstance(start_node, BaseIterativeStartNode), start_node
    assert start_node.end_node is not None, "The Start node did not create its End node."
    engine.handle_request(SetParameterValueRequest(node_name=name, parameter_name="run_in_order", value=run_in_order))
    return start_node


@pytest.mark.parametrize("outer_in_order", [True, False])
@pytest.mark.parametrize("inner_in_order", [True, False])
@pytest.mark.asyncio
async def test_a_start_end_loop_inside_a_start_end_loop_names_both_start_nodes(  # noqa: PLR0913 (fixtures plus both loops' order)
    tmp_path: Path,
    engine: Engine,
    materialize_library: Callable[..., Path],
    pass_lookups: PassLookups,
    *,
    outer_in_order: bool,
    inner_in_order: bool,
) -> None:
    """A body inside two Start/End loops finds the outer Start node's pass, then the inner one's."""
    _register_library(engine, materialize_library, START_END_NODE_FILE, tmp_path)
    pass_lookups.watch("LoopBodyNode")
    flow_name = _create_flow(engine, "loop_pass_nested_start_end_wf")
    with engine.context_manager.flow(flow_name):
        outer = _create_start_end_pair(engine, OUTER_START_NODE_NAME, run_in_order=outer_in_order)
        inner = _create_start_end_pair(engine, START_NODE_NAME, run_in_order=inner_in_order)
        assert outer.end_node is not None
        assert inner.end_node is not None
        body_name = _create_node(engine, "LoopBodyNode", BODY_NODE_NAME)
        _connect(engine, outer.name, "exec_out", inner.name, "exec_in")
        _connect(engine, inner.name, "current_item", body_name, "text")
        _connect(engine, inner.name, "exec_out", body_name, "exec_in")
        _connect(engine, body_name, "exec_out", inner.end_node.name, "add_item")
        _connect(engine, body_name, "result", inner.end_node.name, "new_item_to_add")
        _connect(engine, inner.end_node.name, "exec_out", outer.end_node.name, "add_item")
        _connect(engine, inner.end_node.name, "results", outer.end_node.name, "new_item_to_add")

        await engine.ahandle_request(StartFlowRequest(flow_name=flow_name))

    found = pass_lookups.found
    assert {loop_pass.placed_node_name for loop_pass in found} == {BODY_NODE_NAME}
    assert Counter(loop_pass.passes for loop_pass in found) == Counter(
        [
            (
                LoopPass(loop_node_name=OUTER_START_NODE_NAME, index=outer_index),
                LoopPass(loop_node_name=START_NODE_NAME, index=inner_index),
            )
            for outer_index in range(ITEMS_PER_LOOP)
            for inner_index in range(ITEMS_PER_LOOP)
        ]
    )
    pass_lookups.assert_threads_agree()
    pass_lookups.assert_none_still_registered(engine)


@pytest.mark.parametrize("run_in_order", [True, False])
@pytest.mark.asyncio
async def test_a_start_end_loop_whose_body_is_a_subflow_group_names_the_placed_child(
    tmp_path: Path,
    engine: Engine,
    materialize_library: Callable[..., Path],
    pass_lookups: PassLookups,
    *,
    run_in_order: bool,
) -> None:
    """A loop whose whole body is one Subflow Node Group copies the group's children, which find the placed child."""
    await _run_start_end_loop(
        engine,
        materialize_library,
        tmp_path,
        pass_lookups,
        body_node_type="LoopBodyNode",
        run_in_order=run_in_order,
        body_in_subflow_group=True,
    )

    found = pass_lookups.found
    assert {loop_pass.placed_node_name for loop_pass in found} == {BODY_NODE_NAME}
    assert Counter(loop_pass.passes for loop_pass in found) == Counter(
        [(LoopPass(loop_node_name=START_NODE_NAME, index=index),) for index in range(ITEMS_PER_LOOP)]
    )
    pass_lookups.assert_threads_agree()
    pass_lookups.assert_none_still_registered(engine)


@pytest.mark.parametrize("execution_mode", [ONE_AT_A_TIME, ALL_AT_ONCE])
@pytest.mark.asyncio
async def test_a_subflow_group_in_a_loop_group_names_the_placed_child(
    tmp_path: Path,
    engine: Engine,
    materialize_library: Callable[..., Path],
    pass_lookups: PassLookups,
    execution_mode: str,
) -> None:
    """A node in a Subflow Node Group inside a loop group finds the placed child, and the group maps back too."""
    _register_library(engine, materialize_library, GROUP_NODE_FILE, tmp_path)
    _register_subflow_library(engine, materialize_library, tmp_path)
    pass_lookups.watch("LoopBodyControlNode")
    flow_name = _create_flow(engine, "loop_pass_subflow_in_group_wf")
    with engine.context_manager.flow(flow_name):
        loop_name = _create_group_loop(engine, OUTER_GROUP_NAME, execution_mode)
        body_name = _create_node(engine, "LoopBodyControlNode", BODY_NODE_NAME)
        subflow_name = _create_subflow_group(engine, [body_name], parent_group_name=loop_name)
        _connect(engine, subflow_name, "on_start", body_name, "exec_in")
        _connect(engine, body_name, "exec_out", subflow_name, "group_complete")
        _connect(engine, loop_name, "on_each", subflow_name, "group_exec_in")
        _connect(engine, subflow_name, "group_exec_out", loop_name, "loop_complete")

        await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name=loop_name))

    found = pass_lookups.found
    assert {loop_pass.placed_node_name for loop_pass in found} == {BODY_NODE_NAME}
    assert Counter(loop_pass.passes for loop_pass in found) == Counter(
        [(LoopPass(loop_node_name=OUTER_GROUP_NAME, index=index),) for index in range(ITEMS_PER_LOOP)]
    )
    for loop_pass in found:
        assert set(loop_pass.body_node_names.values()) == {BODY_NODE_NAME, SUBFLOW_GROUP_NAME}
    pass_lookups.assert_threads_agree()
    pass_lookups.assert_none_still_registered(engine)


@pytest.mark.parametrize("run_in_order", [True, False])
@pytest.mark.asyncio
async def test_a_failed_pass_is_no_longer_registered(
    tmp_path: Path,
    engine: Engine,
    materialize_library: Callable[..., Path],
    pass_lookups: PassLookups,
    *,
    run_in_order: bool,
) -> None:
    """The body raises on the second item; its pass found itself while running and is gone afterward."""
    await _run_start_end_loop(
        engine,
        materialize_library,
        tmp_path,
        pass_lookups,
        body_node_type="FailOnSecondNode",
        run_in_order=run_in_order,
    )

    found = pass_lookups.found
    assert LoopPass(loop_node_name=START_NODE_NAME, index=1) in {loop_pass.passes[-1] for loop_pass in found}
    pass_lookups.assert_none_still_registered(engine)


@pytest.mark.asyncio
async def test_a_node_outside_a_loop_is_in_no_pass_and_an_unknown_node_fails(
    tmp_path: Path, engine: Engine, materialize_library: Callable[..., Path]
) -> None:
    """A node not in a loop is in no pass; a name no node has fails rather than reading as no pass."""
    _register_library(engine, materialize_library, START_END_NODE_FILE, tmp_path)
    flow_name = _create_flow(engine, "loop_pass_outside_wf")
    with engine.context_manager.flow(flow_name):
        body_name = _create_node(engine, "LoopBodyNode", BODY_NODE_NAME)
        body_node = engine.node_manager.get_node_by_name(body_name)
        workflow = body_node.workflow
        assert workflow is not None

        outside = workflow.handle_request(GetLoopPassForNodeRequest(node_name=body_name))
        unknown = workflow.handle_request(GetLoopPassForNodeRequest(node_name="No Such Node"))

    assert isinstance(outside, GetLoopPassForNodeResultSuccess), outside
    assert outside.loop_pass is None
    assert isinstance(unknown, GetLoopPassForNodeResultFailure), unknown
    assert "No Such Node" in str(unknown.result_details)
