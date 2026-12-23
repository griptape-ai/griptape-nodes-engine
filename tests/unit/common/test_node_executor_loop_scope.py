"""The while-group path names its body copies by the canvas nodes they stand for, and records each pass.

The one-at-a-time and all-at-once loop paths are covered end to end in
tests/e2e/test_node_process_events.py and tests/e2e/test_loop_pass_request.py. While groups have no
end-to-end fixture, so this checks that handle_while_group_execution builds the loop body scope,
and that each iteration records its pass and runs its subflow inside the scope.
"""

from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from griptape_nodes.common.loop_body_scope import (
    IterationPass,
    LoopBodyScope,
    LoopPass,
    LoopPassSnapshots,
    current_loop_body_scope,
    entered_loop_body_scope,
    loop_body_scope_for,
)
from griptape_nodes.common.node_executor import NodeExecutor
from griptape_nodes.exe_types.node_groups import BaseWhileNodeGroup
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
    node.pass_snapshots = LoopPassSnapshots()
    node._get_max_iterations.return_value = 2
    node._current_iteration = 0
    node.execution_environment = MagicMock()
    node.execution_environment.name = "execution_environment"
    node.get_parameter_value = MagicMock(return_value=LOCAL_EXECUTION)
    return node


def test_a_nested_loop_body_scope_resolves_through_the_enclosing_iteration() -> None:
    """A loop run inside another loop's iteration names its copies by the outer loop's canvas nodes."""
    executor = NodeExecutor(engine=MagicMock())
    outer = loop_body_scope_for({"Body": "Body_1"}, engine_made_node_names=(), enclosing_scope=None)

    with entered_loop_body_scope(outer):
        inner = executor._loop_body_scope(
            _make_package_result(), {"Body_1": "Body_2", "Start_Package_MultiNode": "S_2"}
        )

    assert inner.canvas_name_for("Body_2") == "Body"
    assert inner.is_engine_node("S_2")


@pytest.mark.asyncio
async def test_while_group_builds_the_loop_body_scope() -> None:
    """The scope maps each copy back to its canvas node and marks the engine's own nodes."""
    executor = NodeExecutor(engine=MagicMock())
    node_name_mappings = {"Start_Package_MultiNode": "S_1", "End_Multi_Package": "E_1", "Body": "Body_1"}
    run_iterations = AsyncMock(return_value=True)

    with (
        patch.object(
            NodeExecutor, "_package_subflow_group_body", new_callable=AsyncMock, return_value=_make_package_result()
        ),
        patch.object(NodeExecutor, "get_resolved_upstream_values", return_value={}),
        patch.object(NodeExecutor, "_get_while_iteration_param_mappings", return_value=[]),
        patch.object(NodeExecutor, "_deserialize_while_flow", return_value=("BodyFlow_1", node_name_mappings, "S_1")),
        patch.object(NodeExecutor, "_run_while_loop_iterations", run_iterations),
        patch.object(NodeExecutor, "get_last_iteration_values_for_packaged_nodes", return_value={}),
        patch.object(NodeExecutor, "_apply_last_iteration_to_packaged_nodes"),
    ):
        await executor.handle_while_group_execution(cast("BaseWhileNodeGroup", _make_while_node()))

    assert run_iterations.await_args is not None
    scope = run_iterations.await_args.kwargs["loop_body_scope"]
    assert scope.canvas_name_for("Body_1") == "Body"
    assert scope.is_engine_node("S_1")
    assert scope.is_engine_node("E_1")


@pytest.mark.asyncio
async def test_while_iteration_subflow_runs_inside_the_loop_body_scope() -> None:
    """Each iteration starts its subflow inside the scope, and leaves it afterward."""
    engine = MagicMock()
    executor = NodeExecutor(engine=engine)
    scope = loop_body_scope_for({"Body": "Body_1"}, engine_made_node_names=(), enclosing_scope=None)
    seen_scopes: list[LoopBodyScope | None] = []
    recorded_before_running: list[int] = []
    forgotten_before_running: list[int] = []

    async def handle_request(request: Any) -> StartLocalSubflowResultSuccess:
        assert isinstance(request, StartLocalSubflowRequest)
        seen_scopes.append(current_loop_body_scope.get())
        recorded_before_running.append(engine.flow_manager.record_iteration_flow_pass.call_count)
        forgotten_before_running.append(engine.flow_manager.forget_iteration_flow_pass.call_count)
        return StartLocalSubflowResultSuccess(result_details="ran")

    engine.ahandle_request = AsyncMock(side_effect=handle_request)
    while_node = _make_while_node()
    while_node._require_workflow.return_value = WorkflowRuntime("wf", engine)

    with (
        patch.object(NodeExecutor, "_set_while_iteration_parameters", new_callable=AsyncMock),
        patch.object(NodeExecutor, "_evaluate_while_iteration_result", return_value=True),
    ):
        await executor._run_while_loop_iterations(
            node=cast("BaseWhileNodeGroup", while_node),
            flow_name="BodyFlow_1",
            node_name_mappings={"Body": "Body_1"},
            packaged_start_node_name="S_1",
            end_node_mapping=PackagedNodeParameterMapping(node_name="E", parameter_mappings={}),
            resolved_upstream_values={},
            iteration_startflow_params=[],
            reverse_node_mapping={"Body_1": "Body"},
            loop_body_scope=scope,
            event_manager=engine.event_manager,
            max_iterations=2,
            total_iterations=3,
        )

    assert seen_scopes == [scope]
    assert current_loop_body_scope.get() is None
    assert recorded_before_running == [1]
    assert forgotten_before_running == [0]
    engine.flow_manager.record_iteration_flow_pass.assert_called_once_with(
        while_node._require_workflow.return_value,
        "BodyFlow_1",
        IterationPass(
            loop_pass=LoopPass(loop_node_name="RetryGroup", index=0, count=None, item=None),
            body_node_names={"Body_1": "Body"},
            copied_from={"Body_1": "Body"},
            engine_node_names=frozenset(),
        ),
    )
    engine.flow_manager.forget_iteration_flow_pass.assert_called_once_with(
        while_node._require_workflow.return_value, "BodyFlow_1"
    )


def test_a_nested_loops_pass_is_recorded_under_the_loop_node_the_artist_placed() -> None:
    """A nested loop node runs as the outer pass's copy, so its pass is recorded under the placed name."""
    engine = MagicMock()
    executor = NodeExecutor(engine=engine)
    workflow = MagicMock(spec=WorkflowRuntime)
    outer = loop_body_scope_for(
        {"Body": "Body_1", "InnerGroup": "InnerGroup_1"}, engine_made_node_names=(), enclosing_scope=None
    )
    loop_pass = LoopPass(loop_node_name="InnerGroup_1", index=2, count=3, item=250)

    with entered_loop_body_scope(outer):
        inner = loop_body_scope_for({"Body_1": "Body_2"}, engine_made_node_names=(), enclosing_scope=outer)
        with executor._recorded_loop_pass(workflow, "InnerFlow_2", inner, loop_pass):
            pass

    engine.flow_manager.record_iteration_flow_pass.assert_called_once_with(
        workflow,
        "InnerFlow_2",
        IterationPass(
            loop_pass=LoopPass(loop_node_name="InnerGroup", index=2, count=3, item=250),
            body_node_names={"Body_2": "Body"},
            copied_from={"Body_2": "Body_1"},
            engine_node_names=frozenset(),
        ),
    )


def test_a_loop_node_the_enclosing_pass_cannot_trace_keeps_its_own_name() -> None:
    """With no placed name to use, the pass is recorded under the loop node's running name."""
    engine = MagicMock()
    executor = NodeExecutor(engine=engine)
    outer = loop_body_scope_for({"Body": "Body_1"}, engine_made_node_names=(), enclosing_scope=None)
    loop_pass = LoopPass(loop_node_name="Untraced", index=0, count=1, item=None)

    with (
        entered_loop_body_scope(outer),
        executor._recorded_loop_pass(MagicMock(spec=WorkflowRuntime), "Flow", outer, loop_pass),
    ):
        pass

    recorded = engine.flow_manager.record_iteration_flow_pass.call_args.args[2]
    assert recorded.loop_pass == loop_pass


def test_a_pass_that_fails_is_no_longer_recorded() -> None:
    """The record lasts while the pass runs, so a pass that raises leaves no record behind."""
    engine = MagicMock()
    executor = NodeExecutor(engine=engine)
    workflow = MagicMock(spec=WorkflowRuntime)
    scope = loop_body_scope_for({"Body": "Body_1"}, engine_made_node_names=(), enclosing_scope=None)
    loop_pass = LoopPass(loop_node_name="ForEach", index=0, count=1, item="cat.png")

    def run_failing_pass() -> None:
        with executor._recorded_loop_pass(workflow, "BodyFlow_1", scope, loop_pass):
            engine.flow_manager.forget_iteration_flow_pass.assert_not_called()
            msg = "pass failed"
            raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="pass failed"):
        run_failing_pass()

    engine.flow_manager.forget_iteration_flow_pass.assert_called_once_with(workflow, "BodyFlow_1")


@pytest.mark.parametrize(("index", "item"), [(1, "dog.png"), (2, None)])
def test_a_pass_works_on_the_item_at_its_index_or_none_past_the_end(index: int, item: str | None) -> None:
    """A loop with fewer items than passes gives the passes past its items no item."""
    assert NodeExecutor._pass_item(["cat.png", "dog.png"], index) == item
