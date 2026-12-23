"""A node running in a loop pass can ask what fed its inputs with `GetParameterSourcesRequest`.

Each test runs a real loop. While a body copy runs, it asks for the sources of its own input and gets
the node outside the pass that fed it, not the pass's engine-made Start node. Covers loop groups in
both execution modes, an input wired from outside the group through its proxy, one wired from the
group's own `index`, a group inside the loop body, a loop inside a loop, and a Start/End loop.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from griptape_nodes.exe_types.base_iterative_nodes import BaseIterativeStartNode
from griptape_nodes.node_library.library_registry import LibraryRegistry
from griptape_nodes.retained_mode.events.connection_events import (
    CreateConnectionRequest,
    CreateConnectionResultSuccess,
    GetParameterSourcesRequest,
    GetParameterSourcesResultFailure,
    GetParameterSourcesResultSuccess,
    ParameterSource,
)
from griptape_nodes.retained_mode.events.execution_events import StartFlowRequest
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

# Timeout with thread dump.
pytestmark = pytest.mark.timeout(300, method="thread")

FIXTURES_DIR = Path(__file__).parent / "fixtures"
GROUP_NODE_FILE = FIXTURES_DIR / "iterative_group_library" / "iterative_group_nodes.py"
START_END_NODE_FILE = FIXTURES_DIR / "loop_library" / "loop_nodes.py"
# The packager asks for its StartFlow/EndFlow endpoints from a library with this name.
LIBRARY_NAME = "Griptape Nodes Library"

GROUP_NAME = "ForEachGroup"
INNER_GROUP_NAME = "InnerGroup"
FRAME_NAME = "Frame"
START_NAME = "Loop Start"
JOIN_NAME = "Join"
BODY_NAME = "Body"
DOUBLER_NAME = "Doubler"
OUTSIDE_NAME = "Outside"
ITEMS_PER_LOOP = 3
ONE_AT_A_TIME = "Run Group Items One at a Time"
ALL_AT_ONCE = "Run Group Items All at Once"


class SourceLookups:
    """Makes a node class ask for the sources of one of its inputs each time one of its nodes runs."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.found: dict[str, list[GetParameterSourcesResultSuccess | GetParameterSourcesResultFailure]] = {}
        self._monkeypatch = monkeypatch

    def watch(self, node_type: str, parameter_name: str | None) -> None:
        node_class = LibraryRegistry.get_library(LIBRARY_NAME).get_node_class(node_type)
        original_process = node_class.process
        lookups = self

        def process(node: BaseNode) -> Any:
            lookups.record(node, parameter_name)
            return original_process(node)

        self._monkeypatch.setattr(node_class, "process", process)

    def record(self, node: BaseNode, parameter_name: str | None) -> None:
        workflow = node.workflow
        assert workflow is not None, f"'{node.name}' ran outside a workflow"
        result = workflow.handle_request(GetParameterSourcesRequest(node_name=node.name, parameter_name=parameter_name))
        assert isinstance(result, GetParameterSourcesResultSuccess | GetParameterSourcesResultFailure)
        self.found.setdefault(node.name, []).append(result)

    def sources(self) -> list[list[ParameterSource]]:
        """What each run found, in no particular order of copies."""
        runs = []
        for node_name, results in self.found.items():
            for result in results:
                assert isinstance(result, GetParameterSourcesResultSuccess), (node_name, result)
                runs.append(result.sources)
        return runs


@pytest.fixture
def source_lookups(monkeypatch: pytest.MonkeyPatch) -> SourceLookups:
    """Record what the test loop's body nodes find about their inputs' sources."""
    return SourceLookups(monkeypatch)


def _register_library(
    engine: Engine, materialize_library: Callable[..., Path], tmp_path: Path, node_file: Path = GROUP_NODE_FILE
) -> None:
    library_json = materialize_library(
        tmp_path / "library",
        template=node_file.parent / "griptape_nodes_library.json",
        node_file=node_file,
        name=LIBRARY_NAME,
    )
    register_result = engine.handle_request(RegisterLibraryFromFileRequest(file_path=str(library_json)))
    assert isinstance(register_result, RegisterLibraryFromFileResultSuccess), register_result


def _create_node(engine: Engine, node_type: str, node_name: str, parent_group_name: str | None = None) -> str:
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


def _create_flow(engine: Engine) -> str:
    engine.context_manager.push_workflow(workflow_name="parameter_sources_wf")
    flow_result = engine.handle_request(
        CreateFlowRequest(parent_flow_name=None, flow_name="LoopFlow", set_as_new_context=False)
    )
    assert isinstance(flow_result, CreateFlowResultSuccess), flow_result
    return flow_result.flow_name


def _create_group_loop(
    engine: Engine, group_name: str, execution_mode: str, parent_group_name: str | None = None
) -> None:
    _create_node(engine, "ProbeForEachGroupNode", group_name, parent_group_name=parent_group_name)
    engine.handle_request(
        SetParameterValueRequest(parameter_name="execution_mode", node_name=group_name, value=execution_mode)
    )


def _wire_loop_body(engine: Engine, group_name: str, body_name: str) -> None:
    """Wire the body so every pass runs it again, as a real graph does."""
    _connect(engine, group_name, "on_each", body_name, "exec_in")
    _connect(engine, body_name, "exec_out", group_name, "loop_complete")


def _assert_each_run_found_outside(source_lookups: SourceLookups, runs_expected: int) -> list[list[str | None]]:
    """Check every run found Outside's `value` for its `text`, and return each run's hops as placed group names."""
    runs = source_lookups.sources()
    assert len(runs) == runs_expected
    placed_hops = []
    for sources in runs:
        (found,) = sources
        assert found.target_parameter_name == "text"
        assert found.source_node_name == OUTSIDE_NAME
        assert found.source_parameter_name == "value"
        assert found.placed_source_node_name is None
        assert found.value_set_on_proxy is False
        placed_hops.append([hop.placed_group_node_name or hop.group_node_name for hop in found.via_proxies])
    return placed_hops


def _build_loop(engine: Engine, execution_mode: str) -> str:
    """A loop group whose body's `text` comes from outside the group, and whose doubler reads the group's index."""
    flow_name = _create_flow(engine)
    with engine.context_manager.flow(flow_name):
        _create_node(engine, "OutsideCounterDataNode", OUTSIDE_NAME)
        _create_group_loop(engine, GROUP_NAME, execution_mode)
        _create_node(engine, "LoopBodyControlNode", BODY_NAME, parent_group_name=GROUP_NAME)
        _create_node(engine, "DoublerDataNode", DOUBLER_NAME, parent_group_name=GROUP_NAME)
        _wire_loop_body(engine, GROUP_NAME, BODY_NAME)
        # Crosses the group's boundary, so the engine routes it through a proxy on the group.
        _connect(engine, OUTSIDE_NAME, "value", BODY_NAME, "text")
        _connect(engine, GROUP_NAME, "index", DOUBLER_NAME, "value")
        _connect(engine, DOUBLER_NAME, "doubled", GROUP_NAME, "new_item_to_add")
    return flow_name


@pytest.mark.parametrize("execution_mode", [ONE_AT_A_TIME, ALL_AT_ONCE])
@pytest.mark.asyncio
async def test_a_body_copy_finds_the_node_outside_the_loop_that_fed_it(
    tmp_path: Path,
    engine: Engine,
    materialize_library: Callable[..., Path],
    source_lookups: SourceLookups,
    execution_mode: str,
) -> None:
    """Every pass's copy of the body finds Outside, through the group's proxy, not the pass's Start node."""
    _register_library(engine, materialize_library, tmp_path)
    source_lookups.watch("LoopBodyControlNode", "text")
    flow_name = _build_loop(engine, execution_mode)

    with engine.context_manager.flow(flow_name):
        await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name=GROUP_NAME))

    placed_hops = _assert_each_run_found_outside(source_lookups, ITEMS_PER_LOOP)
    assert placed_hops == [[GROUP_NAME]] * ITEMS_PER_LOOP
    assert all(name != BODY_NAME for name in source_lookups.found), "the canvas body ran instead of its copies"


@pytest.mark.parametrize("execution_mode", [ONE_AT_A_TIME, ALL_AT_ONCE])
@pytest.mark.asyncio
async def test_a_copy_fed_by_the_loops_index_finds_the_loop_group(
    tmp_path: Path,
    engine: Engine,
    materialize_library: Callable[..., Path],
    source_lookups: SourceLookups,
    execution_mode: str,
) -> None:
    """The group's own `index` is the group's, not a proxy, so the loop group is the source."""
    _register_library(engine, materialize_library, tmp_path)
    source_lookups.watch("DoublerDataNode", "value")
    flow_name = _build_loop(engine, execution_mode)

    with engine.context_manager.flow(flow_name):
        await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name=GROUP_NAME))

    runs = source_lookups.sources()
    assert len(runs) == ITEMS_PER_LOOP
    for sources in runs:
        (found,) = sources
        assert found.source_node_name == GROUP_NAME
        assert found.source_parameter_name == "index"
        assert found.via_proxies == []


@pytest.mark.parametrize("execution_mode", [ONE_AT_A_TIME, ALL_AT_ONCE])
@pytest.mark.asyncio
async def test_a_group_in_the_loop_body_is_named_as_placed_among_the_proxies(
    tmp_path: Path,
    engine: Engine,
    materialize_library: Callable[..., Path],
    source_lookups: SourceLookups,
    execution_mode: str,
) -> None:
    """A wire into a group in the body crosses the pass's copy of that group, which names the placed group."""
    _register_library(engine, materialize_library, tmp_path)
    source_lookups.watch("LoopBodyControlNode", "text")
    flow_name = _create_flow(engine)
    with engine.context_manager.flow(flow_name):
        _create_node(engine, "OutsideCounterDataNode", OUTSIDE_NAME)
        _create_group_loop(engine, GROUP_NAME, execution_mode)
        _create_node(engine, "FrameGroupNode", FRAME_NAME, parent_group_name=GROUP_NAME)
        _create_node(engine, "LoopBodyControlNode", BODY_NAME, parent_group_name=FRAME_NAME)
        _connect(engine, GROUP_NAME, "on_each", FRAME_NAME, "group_exec_in")
        _connect(engine, FRAME_NAME, "on_start", BODY_NAME, "exec_in")
        _connect(engine, BODY_NAME, "exec_out", FRAME_NAME, "group_complete")
        _connect(engine, FRAME_NAME, "group_exec_out", GROUP_NAME, "loop_complete")
        _connect(engine, OUTSIDE_NAME, "value", BODY_NAME, "text")

        await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name=GROUP_NAME))

    placed_hops = _assert_each_run_found_outside(source_lookups, ITEMS_PER_LOOP)
    assert placed_hops == [[FRAME_NAME, GROUP_NAME]] * ITEMS_PER_LOOP
    for sources in source_lookups.sources():
        frame_hop = sources[0].via_proxies[0]
        assert frame_hop.group_node_name != FRAME_NAME, "the pass's own copy of the group runs, not the placed one"


@pytest.mark.parametrize("outer_mode", [ONE_AT_A_TIME, ALL_AT_ONCE])
@pytest.mark.parametrize("inner_mode", [ONE_AT_A_TIME, ALL_AT_ONCE])
@pytest.mark.asyncio
async def test_a_copy_two_loops_deep_resolves_out_through_both_passes(  # noqa: PLR0913 (fixtures plus both loops' modes)
    tmp_path: Path,
    engine: Engine,
    materialize_library: Callable[..., Path],
    source_lookups: SourceLookups,
    *,
    outer_mode: str,
    inner_mode: str,
) -> None:
    """Each inner pass's copy finds Outside through the inner loop's copy and the outer loop, both as placed."""
    _register_library(engine, materialize_library, tmp_path)
    source_lookups.watch("LoopBodyControlNode", "text")
    flow_name = _create_flow(engine)
    with engine.context_manager.flow(flow_name):
        _create_node(engine, "OutsideCounterDataNode", OUTSIDE_NAME)
        _create_group_loop(engine, GROUP_NAME, outer_mode)
        _create_group_loop(engine, INNER_GROUP_NAME, inner_mode, parent_group_name=GROUP_NAME)
        _create_node(engine, "LoopBodyControlNode", BODY_NAME, parent_group_name=INNER_GROUP_NAME)
        _wire_loop_body(engine, INNER_GROUP_NAME, BODY_NAME)
        _wire_loop_body(engine, GROUP_NAME, INNER_GROUP_NAME)
        _connect(engine, OUTSIDE_NAME, "value", BODY_NAME, "text")

        await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name=GROUP_NAME))

    placed_hops = _assert_each_run_found_outside(source_lookups, ITEMS_PER_LOOP * ITEMS_PER_LOOP)
    assert placed_hops == [[INNER_GROUP_NAME, GROUP_NAME]] * (ITEMS_PER_LOOP * ITEMS_PER_LOOP)


@pytest.mark.parametrize("run_in_order", [True, False])
@pytest.mark.asyncio
async def test_a_start_end_loop_body_finds_the_outside_node_and_the_start_node(
    tmp_path: Path,
    engine: Engine,
    materialize_library: Callable[..., Path],
    source_lookups: SourceLookups,
    *,
    run_in_order: bool,
) -> None:
    """A Start/End loop body's copy finds the Outside node and the Start node's current item."""
    _register_library(engine, materialize_library, tmp_path, node_file=START_END_NODE_FILE)
    source_lookups.watch("LoopJoinNode", None)
    flow_name = _create_flow(engine)
    with engine.context_manager.flow(flow_name):
        _create_node(engine, "OutsideCounterDataNode", OUTSIDE_NAME)
        _create_node(engine, "LoopStartNode", START_NAME)
        start_node = engine.node_manager.get_node_by_name(START_NAME)
        assert isinstance(start_node, BaseIterativeStartNode), start_node
        assert start_node.end_node is not None, "The Start node did not create its End node."
        end_name = start_node.end_node.name
        engine.handle_request(
            SetParameterValueRequest(node_name=START_NAME, parameter_name="run_in_order", value=run_in_order)
        )
        _create_node(engine, "LoopJoinNode", JOIN_NAME)
        _connect(engine, START_NAME, "exec_out", JOIN_NAME, "exec_in")
        _connect(engine, JOIN_NAME, "exec_out", end_name, "add_item")
        _connect(engine, JOIN_NAME, "result", end_name, "new_item_to_add")
        _connect(engine, OUTSIDE_NAME, "value", JOIN_NAME, "prefix")
        _connect(engine, START_NAME, "current_item", JOIN_NAME, "item")

        await engine.ahandle_request(StartFlowRequest(flow_name=flow_name))

    runs = source_lookups.sources()
    assert len(runs) == ITEMS_PER_LOOP
    for sources in runs:
        # The engine runs a copy of Outside in each pass, as an input the pass's body needs, so the copy is the
        # source and names Outside as placed.
        assert [
            (
                found.target_parameter_name,
                found.placed_source_node_name or found.source_node_name,
                found.source_parameter_name,
            )
            for found in sources
        ] == [
            ("prefix", OUTSIDE_NAME, "value"),
            ("item", START_NAME, "current_item"),
        ]
