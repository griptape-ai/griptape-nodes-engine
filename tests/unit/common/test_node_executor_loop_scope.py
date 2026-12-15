"""The loop body scope NodeExecutor builds for each pass, and the while-group path that enters it.

The one-at-a-time and all-at-once loop paths are covered end to end in
tests/e2e/test_node_process_events.py and tests/e2e/test_loop_pass_request.py. While groups have no
end-to-end fixture, so this checks that each while iteration runs inside its own pass's scope.
"""

from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from griptape_nodes.common.loop_body_scope import (
    LoopBodyScope,
    LoopPass,
    LoopPassForNode,
    LoopPassRegistry,
    current_loop_body_scope,
    entered_loop_body_scope,
    loop_body_scope_for,
)
from griptape_nodes.common.node_executor import NodeExecutor
from griptape_nodes.exe_types.base_iterative_nodes import BaseIterativeEndNode, BaseIterativeStartNode
from griptape_nodes.exe_types.node_groups import BaseIterativeNodeGroup, BaseWhileNodeGroup
from griptape_nodes.exe_types.node_types import LOCAL_EXECUTION
from griptape_nodes.retained_mode.events.execution_events import (
    StartLocalSubflowRequest,
    StartLocalSubflowResultSuccess,
)
from griptape_nodes.retained_mode.events.flow_events import PackagedNodeParameterMapping
from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime


def _make_package_result() -> MagicMock:
    package_result = MagicMock()
    package_result.parameter_name_mappings = [
        PackagedNodeParameterMapping(node_name="Start_Package_MultiNode", parameter_mappings={}),
        PackagedNodeParameterMapping(node_name="End_Multi_Package", parameter_mappings={}),
    ]
    package_result.packaged_node_names = ["Body"]
    return package_result


def _make_while_node() -> MagicMock:
    node = MagicMock(spec=BaseWhileNodeGroup)
    node.name = "RetryGroup"
    node._get_max_iterations.return_value = 2
    node._current_iteration = 0
    node.execution_environment = MagicMock()
    node.execution_environment.name = "execution_environment"
    node.get_parameter_value = MagicMock(return_value=LOCAL_EXECUTION)
    return node


def test_a_nested_loop_body_scope_resolves_through_the_enclosing_iteration() -> None:
    """A loop run inside another loop's pass names its copies, and its loop, by the outer loop's canvas nodes."""
    executor = NodeExecutor(engine=MagicMock())
    outer = loop_body_scope_for(
        {"Body": "Body_1", "InnerGroup": "InnerGroup_1"},
        engine_made_node_names=(),
        loop_pass=LoopPass(loop_node_name="OuterGroup", index=1, count=2, item=200),
        enclosing_scope=None,
    )
    inner_loop = MagicMock(spec=BaseIterativeNodeGroup)
    inner_loop.name = "InnerGroup_1"

    with entered_loop_body_scope(outer, registry=LoopPassRegistry(), workflow_id="wf"):
        inner = executor._loop_body_scope(
            _make_package_result(),
            {"Body_1": "Body_2", "Start_Package_MultiNode": "S_2"},
            loop=cast("BaseIterativeNodeGroup", inner_loop),
            pass_index=2,
            pass_items=[30, 140, 250],
        )

    assert inner.canvas_name_for("Body_2") == "Body"
    assert inner.is_engine_node("S_2")
    assert inner.passes == (
        LoopPass(loop_node_name="OuterGroup", index=1, count=2, item=200),
        LoopPass(loop_node_name="InnerGroup", index=2, count=3, item=250),
    )


def test_a_start_end_loop_pass_is_recorded_under_its_start_node() -> None:
    """A Start/End loop runs from its End node, but the artist knows it by its Start node."""
    executor = NodeExecutor(engine=MagicMock())
    start_node = MagicMock(spec=BaseIterativeStartNode)
    start_node.name = "For Each Start"
    end_node = MagicMock(spec=BaseIterativeEndNode)
    end_node.name = "For Each End"
    end_node.start_node = start_node

    scope = executor._loop_body_scope(
        _make_package_result(),
        {"Body": "Body_1"},
        loop=cast("BaseIterativeEndNode", end_node),
        pass_index=0,
        pass_items=["cat.png"],
    )

    assert scope.passes == (LoopPass(loop_node_name="For Each Start", index=0, count=1, item="cat.png"),)


def test_a_start_end_loop_without_a_start_node_fails_the_pass() -> None:
    """An End node with no Start node has no loop to record the pass under."""
    executor = NodeExecutor(engine=MagicMock())
    end_node = MagicMock(spec=BaseIterativeEndNode)
    end_node.name = "For Each End"
    end_node.start_node = None

    with pytest.raises(ValueError, match="Attempted to run the loop ending at 'For Each End'"):
        executor._loop_body_scope(
            _make_package_result(),
            {"Body": "Body_1"},
            loop=cast("BaseIterativeEndNode", end_node),
            pass_index=0,
            pass_items=[],
        )


def test_a_for_each_loop_passes_work_on_its_items() -> None:
    """A For Each loop's passes work on its items, which is what each pass gets as its current item."""
    executor = NodeExecutor(engine=MagicMock())
    loop = MagicMock(spec=BaseIterativeNodeGroup)
    loop._get_iteration_items.return_value = ["cat.png", "dog.png"]

    assert executor._pass_items(cast("BaseIterativeNodeGroup", loop)) == ["cat.png", "dog.png"]


def test_a_for_loop_passes_work_on_the_numbers_it_counts_through() -> None:
    """A For loop has no items, so its passes work on the numbers each pass gets as its index."""
    executor = NodeExecutor(engine=MagicMock())
    start_node = MagicMock(spec=BaseIterativeStartNode)
    start_node._get_iteration_items.return_value = []
    start_node.get_all_iteration_values.return_value = [0, 5, 10]
    end_node = MagicMock(spec=BaseIterativeEndNode)
    end_node.start_node = start_node

    assert executor._pass_items(cast("BaseIterativeEndNode", end_node)) == [0, 5, 10]


def test_a_while_loop_has_no_pass_items() -> None:
    """A While loop runs until a condition holds, so it has no items and no count."""
    executor = NodeExecutor(engine=MagicMock())

    assert executor._pass_items(cast("BaseWhileNodeGroup", _make_while_node())) is None


@pytest.mark.asyncio
async def test_each_while_iteration_runs_inside_its_own_pass() -> None:
    """Each iteration starts its subflow inside its own pass's scope, registered while it runs, then leaves it."""
    engine = MagicMock()
    executor = NodeExecutor(engine=engine)
    seen_scopes: list[LoopBodyScope] = []
    seen_passes: list[LoopPassForNode] = []

    async def handle_request(request: Any) -> StartLocalSubflowResultSuccess:
        assert isinstance(request, StartLocalSubflowRequest)
        scope = current_loop_body_scope.get()
        found = executor.loop_pass_registry.loop_pass_for("wf", "Body_1")
        assert scope is not None, "the iteration ran outside a loop body scope"
        assert found is not None, "the iteration's copy wasn't registered"
        seen_scopes.append(scope)
        seen_passes.append(found)
        return StartLocalSubflowResultSuccess(result_details="ran")

    engine.ahandle_request = AsyncMock(side_effect=handle_request)
    while_node = _make_while_node()
    while_node._require_workflow.return_value = WorkflowRuntime("wf", engine)

    with (
        patch.object(NodeExecutor, "_set_while_iteration_parameters", new_callable=AsyncMock),
        patch.object(NodeExecutor, "_evaluate_while_iteration_result", return_value=None),
    ):
        await executor._run_while_loop_iterations(
            node=cast("BaseWhileNodeGroup", while_node),
            flow_name="BodyFlow_1",
            node_name_mappings={"Start_Package_MultiNode": "S_1", "End_Multi_Package": "E_1", "Body": "Body_1"},
            packaged_start_node_name="S_1",
            end_node_mapping=PackagedNodeParameterMapping(node_name="E", parameter_mappings={}),
            resolved_upstream_values={},
            iteration_startflow_params=[],
            reverse_node_mapping={"Body_1": "Body"},
            package_result=_make_package_result(),
            event_manager=engine.event_manager,
            max_iterations=3,
            total_iterations=3,
        )

    assert [scope.passes for scope in seen_scopes] == [
        (LoopPass(loop_node_name="RetryGroup", index=0, count=None, item=None),),
        (LoopPass(loop_node_name="RetryGroup", index=1, count=None, item=None),),
        (LoopPass(loop_node_name="RetryGroup", index=2, count=None, item=None),),
    ]
    assert all(scope.is_engine_node("S_1") for scope in seen_scopes)
    assert [found.passes[-1].index for found in seen_passes] == [0, 1, 2]
    assert current_loop_body_scope.get() is None
    assert executor.loop_pass_registry.loop_pass_for("wf", "Body_1") is None
