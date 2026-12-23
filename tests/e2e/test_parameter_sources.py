"""A node running in a loop pass can ask what fed its inputs with `GetParameterSourcesRequest`.

Each test runs a real loop group. While a body copy runs, it asks for the sources of its own input and
gets the node outside the pass that fed it, as the artist placed it, not the pass's engine-made Start
node. Covers both execution modes, an input wired from outside the group through its proxy, and one
wired from the group's own `index`.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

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
# The packager asks for its StartFlow/EndFlow endpoints from a library with this name.
LIBRARY_NAME = "Griptape Nodes Library"

GROUP_NAME = "ForEachGroup"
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

    def watch(self, node_type: str, parameter_name: str) -> None:
        node_class = LibraryRegistry.get_library(LIBRARY_NAME).get_node_class(node_type)
        original_process = node_class.process
        lookups = self

        def process(node: BaseNode) -> Any:
            lookups.record(node, parameter_name)
            return original_process(node)

        self._monkeypatch.setattr(node_class, "process", process)

    def record(self, node: BaseNode, parameter_name: str) -> None:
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


def _register_library(engine: Engine, materialize_library: Callable[..., Path], tmp_path: Path) -> None:
    library_json = materialize_library(
        tmp_path / "library",
        template=GROUP_NODE_FILE.parent / "griptape_nodes_library.json",
        node_file=GROUP_NODE_FILE,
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


def _build_loop(engine: Engine, execution_mode: str) -> str:
    """A loop group whose body's `text` comes from outside the group, and whose doubler reads the group's index."""
    engine.context_manager.push_workflow(workflow_name="parameter_sources_wf")
    flow_result = engine.handle_request(
        CreateFlowRequest(parent_flow_name=None, flow_name="LoopFlow", set_as_new_context=False)
    )
    assert isinstance(flow_result, CreateFlowResultSuccess), flow_result
    flow_name = flow_result.flow_name
    with engine.context_manager.flow(flow_name):
        _create_node(engine, "OutsideCounterDataNode", OUTSIDE_NAME)
        _create_node(engine, "ProbeForEachGroupNode", GROUP_NAME)
        engine.handle_request(
            SetParameterValueRequest(parameter_name="execution_mode", node_name=GROUP_NAME, value=execution_mode)
        )
        _create_node(engine, "LoopBodyControlNode", BODY_NAME, parent_group_name=GROUP_NAME)
        _create_node(engine, "DoublerDataNode", DOUBLER_NAME, parent_group_name=GROUP_NAME)
        _connect(engine, GROUP_NAME, "on_each", BODY_NAME, "exec_in")
        _connect(engine, BODY_NAME, "exec_out", GROUP_NAME, "loop_complete")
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

    runs = source_lookups.sources()
    assert len(runs) == ITEMS_PER_LOOP
    for sources in runs:
        (found,) = sources
        assert found.target_parameter_name == "text"
        assert found.source_node_name == OUTSIDE_NAME
        assert found.source_parameter_name == "value"
        assert found.placed_source_node_name is None
        assert found.value_set_on_proxy is False
        assert [hop.group_node_name for hop in found.via_proxies] == [GROUP_NAME]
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
