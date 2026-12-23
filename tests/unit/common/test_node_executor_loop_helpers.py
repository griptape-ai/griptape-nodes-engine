"""Contract tests for NodeExecutor loop-control helpers.

These tests cover small, near-pure helpers that decide loop control flow:

* ``get_node_parameter_mappings`` - select the start or end mapping out of a
  PackageNodesAsSerializedFlowResultSuccess.
* ``_get_iteration_control_action`` - determine BREAK/SKIP/ADD for both the
  legacy BaseIterativeEndNode path and the BaseIterativeNodeGroup path.
* ``_get_control_source_that_reached_end`` / ``_forget_control_source_that_reached_end`` -
  read and clear the body exit that handed control to the packaged End node.
* ``_check_control_source_fired`` - decide whether a (source_node, source_param)
  pair is the exit that handed control to the packaged End node.
* ``render_loop_message`` / ``format_iteration_failure_lines`` - compose
  the artist-facing error naming which iterations failed and why.
* ``_silence_packaged_node_creation_broadcasts`` - keep a packaged loop body's node
  creations from reaching editors.
* ``_passthrough_connections_between`` / ``_handle_empty_loop_body`` - an item wired straight
  from the loop's start node into the end node's ``new_item_to_add``.
* ``_extract_iteration_results_from_subprocess`` - a failed isolated or publisher iteration
  keeps its place in the results as None.
* ``_run_iteration_tasks_until_early_termination`` and the loop drivers - a workflow nested too deeply
  stops the loop it happens in, and each iteration flow is recorded as owned by the flow that holds
  its loop.
"""

import asyncio
import logging
from pathlib import Path
from typing import Any, cast
from unittest.mock import ANY, AsyncMock, MagicMock, Mock, patch

import pytest

from griptape_nodes.common import failure_trees
from griptape_nodes.common.failure_trees import IterationFailure, IterationOutcome
from griptape_nodes.common.loop_body_scope import (
    IterationPass,
    LoopBodyScope,
    LoopPass,
    LoopPassSnapshot,
    LoopPassSnapshots,
)
from griptape_nodes.common.node_executor import IterationControlAction, NodeExecutor
from griptape_nodes.exe_types.base_iterative_nodes import BaseIterativeEndNode, BaseIterativeStartNode
from griptape_nodes.exe_types.node_groups.base_iterative_node_group import BaseIterativeNodeGroup
from griptape_nodes.exe_types.node_groups.base_while_node_group import BaseWhileNodeGroup
from griptape_nodes.exe_types.node_types import ISOLATED_EXECUTION, LOCAL_EXECUTION
from griptape_nodes.exe_types.param_components.progress_bar_component import ProgressBarComponent
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.base_events import ResultDetail, ResultDetails
from griptape_nodes.retained_mode.events.execution_events import (
    StartLocalSubflowResultFailure,
    StartLocalSubflowResultSuccess,
)
from griptape_nodes.retained_mode.events.failure_tree import (
    FailureKind,
    FailureLeaf,
    FailureTreeError,
    IterationRange,
    LoopFailure,
    WorkflowNodeFailure,
)
from griptape_nodes.retained_mode.events.flow_events import (
    DeserializeFlowFromCommandsResultSuccess,
    OriginalNodeParameter,
    PackagedNodeParameterMapping,
    PackageNodesAsSerializedFlowResultSuccess,
    PassthroughConnection,
    SerializedFlowCommands,
)
from griptape_nodes.retained_mode.events.node_error_details import NodeErrorDetails
from griptape_nodes.retained_mode.events.node_events import (
    CreateNodeRequest,
    ListConnectionsForNodeResultSuccess,
    NodeDependencies,
    SerializedNodeCommands,
    SerializeNodeToCommandsResultFailure,
    SerializeNodeToCommandsResultSuccess,
)
from griptape_nodes.retained_mode.managers.config_manager import ConfigManager
from griptape_nodes.retained_mode.managers.event_manager import EventManager
from griptape_nodes.retained_mode.managers.flow_manager import FlowManager
from griptape_nodes.retained_mode.managers.node_manager import NodeManager
from griptape_nodes.retained_mode.runtime.context import WorkflowContextStack
from griptape_nodes.retained_mode.runtime.nodes import WorkflowNodes
from griptape_nodes.retained_mode.runtime.objects import WorkflowObjects
from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime
from griptape_nodes.serialization.values import ValueEncodeError

WHILE_TOTAL_ITERATIONS = 5


def _workflow_of(executor: NodeExecutor) -> WorkflowRuntime:
    """A workflow whose requests go to the executor's engine."""
    return WorkflowRuntime("wf", executor.engine)


def _make_executor() -> NodeExecutor:
    return NodeExecutor(engine=MagicMock())


def _make_package_result(
    *,
    start_node_name: str = "StartPkg",
    end_node_name: str = "EndPkg",
    start_param_mappings: dict[str, Any] | None = None,
    end_param_mappings: dict[str, Any] | None = None,
) -> MagicMock:
    """Mock PackageNodesAsSerializedFlowResultSuccess with start/end mappings at indices 0/1."""
    package_result = MagicMock()
    start_mapping = MagicMock()
    start_mapping.node_name = start_node_name
    start_mapping.parameter_mappings = start_param_mappings or {}
    end_mapping = MagicMock()
    end_mapping.node_name = end_node_name
    end_mapping.parameter_mappings = end_param_mappings or {}
    package_result.parameter_name_mappings = [start_mapping, end_mapping]
    return package_result


def _make_end_node_mapping(
    parameter_mappings: dict[str, OriginalNodeParameter] | None = None,
) -> PackagedNodeParameterMapping:
    return PackagedNodeParameterMapping(node_name="EndPkg", parameter_mappings=parameter_mappings or {})


def _make_end_node(*, entered_on: str | None) -> MagicMock:
    """Mock packaged End node whose recorded entry is the named control input, or None."""
    end_node = MagicMock()
    if entered_on is None:
        end_node._entry_control_parameter = None
        return end_node
    entry_parameter = MagicMock()
    entry_parameter.name = entered_on
    end_node._entry_control_parameter = entry_parameter
    return end_node


class TestGetNodeParameterMappings:
    """Returns index 0 for 'start', index 1 for 'end'; raises for anything else."""

    def test_returns_start_mapping_for_start(self) -> None:
        package = _make_package_result(start_node_name="MyStart")
        mapping = _make_executor().get_node_parameter_mappings(package, "start")
        assert mapping.node_name == "MyStart"

    def test_returns_end_mapping_for_end(self) -> None:
        package = _make_package_result(end_node_name="MyEnd")
        mapping = _make_executor().get_node_parameter_mappings(package, "end")
        assert mapping.node_name == "MyEnd"

    def test_is_case_insensitive(self) -> None:
        package = _make_package_result(start_node_name="MyStart", end_node_name="MyEnd")
        executor = _make_executor()
        assert executor.get_node_parameter_mappings(package, "START").node_name == "MyStart"
        assert executor.get_node_parameter_mappings(package, "End").node_name == "MyEnd"

    def test_raises_value_error_for_other_strings(self) -> None:
        package = _make_package_result()
        with pytest.raises(ValueError, match="middle"):
            _make_executor().get_node_parameter_mappings(package, "middle")


class TestGetIterationControlAction:
    """_get_iteration_control_action returns BREAK/SKIP/ADD for both legacy and group end nodes."""

    @staticmethod
    def _make_connections_result(connections: list[Any]) -> MagicMock:
        result = MagicMock(spec=ListConnectionsForNodeResultSuccess)
        result.incoming_connections = connections
        return result

    @staticmethod
    def _make_connection(*, target_param: str, source_node: str, source_param: str) -> MagicMock:
        conn = MagicMock()
        conn.target_parameter_name = target_param
        conn.source_node_name = source_node
        conn.source_parameter_name = source_param
        return conn

    def _run(
        self,
        end_node: Any,
        connections: list[Any],
        check_fired_returns: dict[str, bool],
    ) -> IterationControlAction:
        """Run _get_iteration_control_action with mocked connections and fired results."""
        connections_result = self._make_connections_result(connections)

        # _find_sources_for_control_param returns the direct source for each connection
        # _check_control_source_fired is keyed on the source_node_name returned
        def fake_find_sources(_workflow: WorkflowRuntime, incoming: list, param_name: str) -> list[tuple[str, str]]:
            return [
                (c.source_node_name, c.source_parameter_name) for c in incoming if c.target_parameter_name == param_name
            ]

        def fake_check_fired(source: tuple[str, str] | None, _source_that_reached_end: Any) -> bool:
            if source is None:
                return False
            return check_fired_returns.get(source[0], False)

        executor = _make_executor()
        mock_engine = cast("MagicMock", executor.engine)
        mock_engine.handle_request.return_value = connections_result
        end_node._require_workflow.return_value = _workflow_of(executor)
        with (
            patch.object(NodeExecutor, "_find_sources_for_control_param", side_effect=fake_find_sources),
            patch.object(NodeExecutor, "_get_control_source_that_reached_end", return_value=None),
            patch.object(NodeExecutor, "_check_control_source_fired", side_effect=fake_check_fired),
        ):
            return executor._get_iteration_control_action(end_node, _make_end_node_mapping(), {})

    def test_returns_add_when_no_connections(self) -> None:
        end_node = MagicMock(spec=BaseIterativeEndNode)
        end_node.name = "EndLoop"
        result = self._run(end_node, [], {})
        assert result == IterationControlAction.ADD

    def test_returns_add_when_no_source_fired(self) -> None:
        end_node = MagicMock(spec=BaseIterativeEndNode)
        end_node.name = "EndLoop"
        connections = [
            self._make_connection(target_param="break_loop", source_node="BodyNode", source_param="exec_out"),
        ]
        result = self._run(end_node, connections, {"BodyNode": False})
        assert result == IterationControlAction.ADD

    def test_legacy_end_node_returns_break_when_break_source_fired(self) -> None:
        end_node = MagicMock(spec=BaseIterativeEndNode)
        end_node.name = "EndLoop"
        connections = [
            self._make_connection(target_param="break_loop", source_node="CondNode", source_param="exec_out"),
        ]
        result = self._run(end_node, connections, {"CondNode": True})
        assert result == IterationControlAction.BREAK

    def test_legacy_end_node_returns_skip_when_skip_source_fired(self) -> None:
        end_node = MagicMock(spec=BaseIterativeEndNode)
        end_node.name = "EndLoop"
        connections = [
            self._make_connection(target_param="skip_iteration", source_node="CondNode", source_param="exec_out"),
        ]
        result = self._run(end_node, connections, {"CondNode": True})
        assert result == IterationControlAction.SKIP

    def test_break_takes_priority_over_skip(self) -> None:
        end_node = MagicMock(spec=BaseIterativeEndNode)
        end_node.name = "EndLoop"
        connections = [
            self._make_connection(target_param="break_loop", source_node="BreakNode", source_param="exec_out"),
            self._make_connection(target_param="skip_iteration", source_node="SkipNode", source_param="exec_out"),
        ]
        result = self._run(end_node, connections, {"BreakNode": True, "SkipNode": True})
        assert result == IterationControlAction.BREAK

    def test_group_end_node_returns_break_when_break_source_fired(self) -> None:
        end_node = MagicMock(spec=BaseIterativeNodeGroup)
        end_node.name = "ForEachGroup"
        connections = [
            self._make_connection(target_param="break_loop", source_node="BodyNode", source_param="exec_out"),
        ]
        result = self._run(end_node, connections, {"BodyNode": True})
        assert result == IterationControlAction.BREAK

    def test_returns_add_when_list_connections_fails(self) -> None:
        end_node = MagicMock(spec=BaseIterativeEndNode)
        end_node.name = "EndLoop"
        executor = _make_executor()
        mock_engine = cast("MagicMock", executor.engine)
        # Return a non-success result from handle_request
        mock_engine.handle_request.return_value = MagicMock(spec=object)  # not ListConnectionsForNodeResultSuccess
        result = executor._get_iteration_control_action(end_node, _make_end_node_mapping(), {})
        assert result == IterationControlAction.ADD


class TestCheckControlSourceFired:
    """_check_control_source_fired matches a connection source to the exit that reached End."""

    def test_returns_false_when_source_is_none(self) -> None:
        reached = OriginalNodeParameter(node_name="Src", parameter_name="out")
        assert _make_executor()._check_control_source_fired(None, reached) is False

    def test_returns_false_when_control_never_reached_end(self) -> None:
        assert _make_executor()._check_control_source_fired(("Src", "out"), None) is False

    def test_returns_true_when_source_is_the_exit_that_reached_end(self) -> None:
        reached = OriginalNodeParameter(node_name="Src", parameter_name="out")
        assert _make_executor()._check_control_source_fired(("Src", "out"), reached) is True

    def test_returns_false_for_another_output_of_the_same_node(self) -> None:
        reached = OriginalNodeParameter(node_name="Src", parameter_name="other")
        assert _make_executor()._check_control_source_fired(("Src", "out"), reached) is False

    def test_returns_false_for_the_same_output_name_on_another_node(self) -> None:
        reached = OriginalNodeParameter(node_name="Other", parameter_name="out")
        assert _make_executor()._check_control_source_fired(("Src", "out"), reached) is False


class TestGetControlSourceThatReachedEnd:
    """_get_control_source_that_reached_end reads the packaged End node's recorded entry."""

    def test_returns_none_when_end_node_not_in_mappings(self) -> None:
        mapping = _make_end_node_mapping()
        assert (
            _make_executor()._get_control_source_that_reached_end(WorkflowRuntime("wf", MagicMock()), mapping, {})
            is None
        )

    def test_returns_none_when_node_manager_raises_value_error(self) -> None:
        executor = _make_executor()
        mock_engine = cast("MagicMock", executor.engine)
        mock_engine.node_manager.get_node_by_name_in.side_effect = ValueError("not found")
        result = executor._get_control_source_that_reached_end(
            _workflow_of(executor), _make_end_node_mapping(), {"EndPkg": "EndPkg_inst1"}
        )
        assert result is None

    def test_returns_none_when_control_never_entered_end(self) -> None:
        executor = _make_executor()
        mock_engine = cast("MagicMock", executor.engine)
        mock_engine.node_manager.get_node_by_name_in.return_value = _make_end_node(entered_on=None)
        result = executor._get_control_source_that_reached_end(
            _workflow_of(executor), _make_end_node_mapping(), {"EndPkg": "EndPkg_inst1"}
        )
        assert result is None

    def test_returns_none_when_end_entered_on_an_input_with_no_body_source(self) -> None:
        # The while path wires the Start node straight to End's exec_in, which maps to no body exit.
        executor = _make_executor()
        mock_engine = cast("MagicMock", executor.engine)
        mock_engine.node_manager.get_node_by_name_in.return_value = _make_end_node(entered_on="exec_in")
        result = executor._get_control_source_that_reached_end(
            _workflow_of(executor), _make_end_node_mapping(), {"EndPkg": "EndPkg_inst1"}
        )
        assert result is None

    def test_returns_the_body_exit_the_entry_input_maps_to(self) -> None:
        executor = _make_executor()
        mock_engine = cast("MagicMock", executor.engine)
        mock_engine.node_manager.get_node_by_name_in.return_value = _make_end_node(entered_on="Cond_True")
        mapping = _make_end_node_mapping({"Cond_True": OriginalNodeParameter(node_name="Cond", parameter_name="True")})
        result = executor._get_control_source_that_reached_end(
            _workflow_of(executor), mapping, {"EndPkg": "EndPkg_inst1"}
        )
        assert result == OriginalNodeParameter(node_name="Cond", parameter_name="True")
        mock_engine.node_manager.get_node_by_name_in.assert_called_once_with(ANY, "EndPkg_inst1")


class TestForgetControlSourceThatReachedEnd:
    """_forget_control_source_that_reached_end clears End's recorded entry before a pass."""

    def test_clears_the_end_nodes_entry(self) -> None:
        executor = _make_executor()
        mock_engine = cast("MagicMock", executor.engine)
        end_node = _make_end_node(entered_on="Cond_True")
        mock_engine.node_manager.get_node_by_name_in.return_value = end_node
        executor._forget_control_source_that_reached_end(
            _workflow_of(executor), _make_end_node_mapping(), {"EndPkg": "EndPkg_inst1"}
        )
        end_node.set_entry_control_parameter.assert_called_once_with(None)

    def test_does_nothing_when_end_node_not_in_mappings(self) -> None:
        executor = _make_executor()
        mock_engine = cast("MagicMock", executor.engine)
        executor._forget_control_source_that_reached_end(_workflow_of(executor), _make_end_node_mapping(), {})
        mock_engine.node_manager.get_node_by_name_in.assert_not_called()


class TestGetIterationControlActionEndToEnd:
    """Real name-matching tests for _get_iteration_control_action.

    _find_sources_for_control_param, _get_control_source_that_reached_end and
    _check_control_source_fired are NOT mocked, so a regression in parameter-name
    matching will fail these tests.
    """

    @staticmethod
    def _make_connection(*, target_param: str, source_node: str, source_param: str) -> MagicMock:
        conn = MagicMock()
        conn.target_parameter_name = target_param
        conn.source_node_name = source_node
        conn.source_parameter_name = source_param
        return conn

    @staticmethod
    def _make_connections_result(connections: list[Any]) -> MagicMock:
        result = MagicMock(spec=ListConnectionsForNodeResultSuccess)
        result.incoming_connections = connections
        return result

    def _run_real(
        self,
        end_node: Any,
        connections: list[Any],
        node_name_mappings: dict[str, str],
        entered_on: str | None,
    ) -> IterationControlAction:
        """Run _get_iteration_control_action with only the engine mocked.

        The packaged End node maps its CondNode_orig_exec_out input to CondNode_orig.exec_out
        and records ``entered_on`` as the input control reached it on.
        """
        connections_result = self._make_connections_result(connections)
        executor = _make_executor()
        mock_engine = cast("MagicMock", executor.engine)
        deserialized_nodes = {"EndPkg_inst1": _make_end_node(entered_on=entered_on)}

        # Canvas lookups of the body's source nodes get a plain node; only End's entry matters.
        def fake_get_node(_workflow: WorkflowRuntime, name: str) -> Any:
            return deserialized_nodes.get(name, MagicMock())

        mock_engine.handle_request.return_value = connections_result
        end_node._require_workflow.return_value = _workflow_of(executor)
        mock_engine.node_manager.get_node_by_name_in.side_effect = fake_get_node
        end_node_mapping = _make_end_node_mapping(
            {"CondNode_orig_exec_out": OriginalNodeParameter(node_name="CondNode_orig", parameter_name="exec_out")}
        )
        return executor._get_iteration_control_action(end_node, end_node_mapping, node_name_mappings)

    def test_legacy_break_detected_via_real_name_matching(self) -> None:
        """BREAK is detected through real connection/name resolution for a legacy end node."""
        end_node = MagicMock(spec=BaseIterativeEndNode)
        end_node.name = "EndLoop"
        connections = [
            self._make_connection(target_param="break_loop", source_node="CondNode_orig", source_param="exec_out"),
        ]
        result = self._run_real(end_node, connections, {"EndPkg": "EndPkg_inst1"}, "CondNode_orig_exec_out")
        assert result == IterationControlAction.BREAK

    def test_legacy_skip_detected_via_real_name_matching(self) -> None:
        """SKIP is detected through real connection/name resolution for a legacy end node."""
        end_node = MagicMock(spec=BaseIterativeEndNode)
        end_node.name = "EndLoop"
        connections = [
            self._make_connection(target_param="skip_iteration", source_node="CondNode_orig", source_param="exec_out"),
        ]
        result = self._run_real(end_node, connections, {"EndPkg": "EndPkg_inst1"}, "CondNode_orig_exec_out")
        assert result == IterationControlAction.SKIP

    def test_wrong_parameter_name_does_not_trigger_break(self) -> None:
        """A connection targeting the wrong param name does NOT trigger BREAK."""
        end_node = MagicMock(spec=BaseIterativeEndNode)
        end_node.name = "EndLoop"
        connections = [
            # Misspelled control param — should NOT match break_loop
            self._make_connection(target_param="break_loooop", source_node="CondNode_orig", source_param="exec_out"),
        ]
        result = self._run_real(end_node, connections, {"EndPkg": "EndPkg_inst1"}, "CondNode_orig_exec_out")
        assert result == IterationControlAction.ADD

    def test_break_not_triggered_when_control_never_reached_end(self) -> None:
        """A break source that is wired but was not the exit taken does NOT trigger BREAK."""
        end_node = MagicMock(spec=BaseIterativeEndNode)
        end_node.name = "EndLoop"
        connections = [
            self._make_connection(target_param="break_loop", source_node="CondNode_orig", source_param="exec_out"),
        ]
        result = self._run_real(end_node, connections, {"EndPkg": "EndPkg_inst1"}, None)
        assert result == IterationControlAction.ADD

    def test_end_node_not_in_mappings_does_not_trigger_break(self) -> None:
        """If the packaged End node is missing from node_name_mappings, no BREAK fires."""
        end_node = MagicMock(spec=BaseIterativeEndNode)
        end_node.name = "EndLoop"
        connections = [
            self._make_connection(target_param="break_loop", source_node="CondNode_orig", source_param="exec_out"),
        ]
        result = self._run_real(end_node, connections, {}, "CondNode_orig_exec_out")
        assert result == IterationControlAction.ADD


def _make_iteration_failures(details: list[str]) -> list[IterationFailure]:
    """One IterationFailure per detail, indexed 0..n-1."""
    return [IterationFailure(iteration_index=index, detail=detail) for index, detail in enumerate(details)]


class TestFormatIterationFailureLines:
    """Renders one indented line per distinct reason, collapsing iterations that agree."""

    def test_returns_no_lines_for_no_failures(self) -> None:
        assert failure_trees.format_iteration_failure_lines([]) == []

    def test_renders_one_based_iteration_number(self) -> None:
        """Iteration 0 internally is iteration 1 to the artist who built the loop."""
        lines = failure_trees.format_iteration_failure_lines([IterationFailure(iteration_index=0, detail="boom")])
        assert lines == ["  Iteration 1: boom"]

    def test_collapses_iterations_sharing_a_detail(self) -> None:
        """The common case is every iteration failing identically; say the reason once."""
        failures = [IterationFailure(iteration_index=index, detail="same reason") for index in range(3)]
        lines = failure_trees.format_iteration_failure_lines(failures)
        assert lines == ["  Iterations 1-3: same reason"]

    def test_names_a_wholly_failed_loop_as_such(self) -> None:
        """When nothing survived, saying so beats naming every iteration."""
        failures = [IterationFailure(iteration_index=index, detail="same reason") for index in range(50)]
        lines = failure_trees.format_iteration_failure_lines(failures, total_iterations=50)
        assert lines == ["  Every iteration: same reason"]

    def test_names_the_iteration_when_the_loop_had_only_one(self) -> None:
        """A one-item loop satisfies both "every iteration" and "one iteration"; the number wins."""
        lines = failure_trees.format_iteration_failure_lines(
            [IterationFailure(iteration_index=0, detail="boom")], total_iterations=1
        )
        assert lines == ["  Iteration 1: boom"]

    def test_keeps_the_line_short_for_a_long_collapsed_run(self) -> None:
        """Capping reasons is not enough: the iteration list inside one reason must be bounded too.

        Without this, 500 iterations failing identically push the reason -- the part worth reading --
        kilobytes to the right of where the artist starts reading.
        """
        iteration_count = 500
        failures = [IterationFailure(iteration_index=index, detail="boom") for index in range(iteration_count)]
        # No total_iterations, so the "every iteration" shortcut cannot apply and the run must
        # still be summarised rather than enumerated.
        lines = failure_trees.format_iteration_failure_lines(failures)
        assert lines == ["  Iterations 1-500: boom"]

    def test_truncates_a_scattered_iteration_list(self) -> None:
        """A non-contiguous set has no range to collapse to, so the enumeration itself is capped."""
        scattered = [1, 3, 5, 7, 9, 11, 13, 15, 17]
        failures = [IterationFailure(iteration_index=index, detail="boom") for index in scattered]
        lines = failure_trees.format_iteration_failure_lines(failures)
        assert lines == ["  Iterations 2, 4, 6, 8, 10, 12 (+3 more): boom"]

    def test_names_a_two_iteration_gap_without_a_range(self) -> None:
        failures = [IterationFailure(iteration_index=index, detail="boom") for index in (0, 4)]
        lines = failure_trees.format_iteration_failure_lines(failures)
        assert lines == ["  Iterations 1, 5: boom"]

    def test_keeps_distinct_details_on_separate_lines(self) -> None:
        lines = failure_trees.format_iteration_failure_lines(_make_iteration_failures(["first", "second"]))
        assert lines == ["  Iteration 1: first", "  Iteration 2: second"]

    def test_caps_lines_and_reports_the_remainder(self) -> None:
        reason_count = 8
        max_lines = 3
        failures = _make_iteration_failures([f"reason {index}" for index in range(reason_count)])
        lines = failure_trees.format_iteration_failure_lines(failures, max_lines=max_lines)
        assert len(lines) == max_lines + 1  # the capped reasons, plus the tail line
        assert f"... and {reason_count - max_lines} more reason(s)" in lines[-1]
        assert "engine log" in lines[-1]

    def test_tail_line_counts_the_iterations_behind_the_omitted_reasons(self) -> None:
        """The lines above the tail are phrased in iterations, so the tail has to be too.

        A reason count alone reads as an iteration count: here one omitted reason covers 95 of the
        100 iterations, and "and 1 more reason(s)" undersells the loop's failure by two orders of
        magnitude.
        """
        max_lines = 5
        failures = [IterationFailure(iteration_index=index, detail=f"reason {index}") for index in range(max_lines)]
        failures += [
            IterationFailure(iteration_index=max_lines + index, detail="the reason that got cut") for index in range(95)
        ]

        lines = failure_trees.format_iteration_failure_lines(failures, total_iterations=100, max_lines=max_lines)

        assert len(lines) == max_lines + 1
        assert "1 more reason(s) affecting 95 iteration(s)" in lines[-1]

    def test_does_not_add_a_tail_line_when_everything_fits(self) -> None:
        failures = _make_iteration_failures(["a", "b", "c"])
        lines = failure_trees.format_iteration_failure_lines(failures, max_lines=len(failures) + 2)
        assert len(lines) == len(failures)
        assert not any("more reason" in line for line in lines)

    def test_preserves_multiline_detail_text(self) -> None:
        """ResultDetails.__str__ joins several messages with newlines; keep them verbatim."""
        detail = "Attempted to run node 'Blur'.\nFailed because the input image was empty."
        lines = failure_trees.format_iteration_failure_lines([IterationFailure(iteration_index=4, detail=detail)])
        assert lines == [f"  Iteration 5: {detail}"]


def _loop_message(loop_name: str, total_iterations: int, iteration_failures: list[IterationFailure]) -> str:
    """The message a loop raises when it lost the given iterations."""
    loop_failure = failure_trees.loop_failure_from_iterations(loop_name, total_iterations, iteration_failures)
    return failure_trees.render_loop_message(loop_failure)


class TestRenderLoopMessage:
    """Leads with what was attempted and how much was lost, then names the reasons."""

    def test_includes_loop_name_and_counts(self) -> None:
        msg = _loop_message("Trim Frames End", 4, _make_iteration_failures(["first", "second"]))
        assert "'Trim Frames End'" in msg
        assert "all 4 iterations" in msg
        assert "2 of them did not finish" in msg

    def test_follows_the_attempted_failed_because_form(self) -> None:
        msg = _loop_message("Trim Frames End", 1, _make_iteration_failures(["boom"]))
        assert msg.startswith("Attempted to run all")
        assert ". Failed because " in msg

    def test_appends_one_detail_line_per_reason(self) -> None:
        failures = _make_iteration_failures(["first", "second"])
        msg = _loop_message("Trim Frames End", len(failures), failures)
        # One newline joining the summary to the detail block, then one per extra reason.
        assert msg.count("\n") == len(failures)

    def test_returns_summary_only_when_failures_empty(self) -> None:
        """Guards the branch even though production only calls this with failures."""
        msg = _loop_message("Trim Frames End", 3, [])
        assert "\n" not in msg

    def test_message_survives_str_of_result_details(self) -> None:
        """The collector stores str(result_details); both messages must reach the artist."""
        details = ResultDetails(
            ResultDetail(message="Attempted to run node 'Blur'.", level=logging.ERROR),
            ResultDetail(message="Failed because the input image was empty.", level=logging.ERROR),
        )
        msg = _loop_message("Trim Frames End", 1, [IterationFailure(iteration_index=0, detail=str(details))])
        assert "Attempted to run node 'Blur'." in msg
        assert "Failed because the input image was empty." in msg


def _make_package_result_with_nodes(node_count: int) -> MagicMock:
    """Package result whose serialized_node_commands are real, so flag flips are observable."""
    serialized_nodes = [
        SerializedNodeCommands(
            create_node_command=CreateNodeRequest(node_type="Note", node_name=f"Body Node {index}"),
            element_modification_commands=[],
            node_dependencies=NodeDependencies(),
        )
        for index in range(node_count)
    ]
    package_result = MagicMock()
    package_result.serialized_flow_commands.serialized_node_commands = serialized_nodes
    return package_result


class TestSilencePackagedNodeCreationBroadcasts:
    """A packaged loop body is engine-internal; its node creations must not reach editors."""

    def test_clears_broadcast_on_every_create_command(self) -> None:
        package_result = _make_package_result_with_nodes(3)
        serialized_nodes = package_result.serialized_flow_commands.serialized_node_commands
        assert all(node.create_node_command.broadcast_result for node in serialized_nodes)

        NodeExecutor._silence_packaged_node_creation_broadcasts(package_result)

        assert all(node.create_node_command.broadcast_result is False for node in serialized_nodes)

    def test_is_idempotent(self) -> None:
        """The parallel path deserializes the same commands once per iteration."""
        node_count = 3
        package_result = _make_package_result_with_nodes(node_count)
        NodeExecutor._silence_packaged_node_creation_broadcasts(package_result)
        NodeExecutor._silence_packaged_node_creation_broadcasts(package_result)

        serialized_nodes = package_result.serialized_flow_commands.serialized_node_commands
        assert len(serialized_nodes) == node_count
        assert all(node.create_node_command.broadcast_result is False for node in serialized_nodes)

    def test_does_not_touch_other_create_command_fields(self) -> None:
        """Guards against a future rewrite reaching for replace() and dropping fields."""
        package_result = _make_package_result_with_nodes(2)
        serialized_nodes = package_result.serialized_flow_commands.serialized_node_commands
        before = [(node.create_node_command.node_type, node.create_node_command.node_name) for node in serialized_nodes]

        NodeExecutor._silence_packaged_node_creation_broadcasts(package_result)

        after = [(node.create_node_command.node_type, node.create_node_command.node_name) for node in serialized_nodes]
        assert after == before

    def test_handles_a_flow_with_no_nodes(self) -> None:
        package_result = _make_package_result_with_nodes(0)
        NodeExecutor._silence_packaged_node_creation_broadcasts(package_result)
        assert package_result.serialized_flow_commands.serialized_node_commands == []


def _make_connection(source_node: MagicMock, source_param: str, target_node: MagicMock, target_param: str) -> MagicMock:
    conn = MagicMock()
    conn.source_node = source_node
    conn.source_parameter.name = source_param
    conn.source_parameter.output_type = "str"
    conn.target_node = target_node
    conn.target_parameter.name = target_param
    return conn


def _make_loop_pair() -> tuple[MagicMock, MagicMock]:
    """Mock legacy start/end nodes iterating three items."""
    start_node = MagicMock()
    start_node.name = "LoopStart"
    start_node._get_iteration_items.return_value = ["a", "b", "c"]
    start_node.get_all_iteration_values.return_value = [0, 1, 2]
    start_node._get_total_iterations.return_value = 3
    end_node = MagicMock(spec=BaseIterativeEndNode)
    end_node.name = "LoopEnd"
    end_node.start_node = start_node
    return start_node, end_node


class TestPassthroughConnectionsBetween:
    """Data wires from one unpackaged node to another become packager passthroughs."""

    def test_returns_data_wires_between_the_two_nodes(self) -> None:
        start_node, end_node = _make_loop_pair()
        body = MagicMock()
        body.name = "Body"
        connections = MagicMock()
        connections.get_all_outgoing_connections.return_value = [
            _make_connection(start_node, "current_item", end_node, "new_item_to_add"),
            _make_connection(start_node, "current_item", body, "text"),
        ]

        passthroughs = NodeExecutor._passthrough_connections_between(
            connections, start_node, end_node, "new_item_to_add"
        )

        assert passthroughs == [
            PassthroughConnection(
                source_node_name="LoopStart",
                source_parameter_name="current_item",
                target_node_name="LoopEnd",
                target_parameter_name="new_item_to_add",
            )
        ]

    def test_skips_the_tether_and_control_wires(self) -> None:
        start_node, end_node = _make_loop_pair()
        connections = MagicMock()
        connections.get_all_outgoing_connections.return_value = [
            _make_connection(start_node, "loop", end_node, "from_start"),
            _make_connection(start_node, "exec_out", end_node, "add_item"),
        ]

        assert NodeExecutor._passthrough_connections_between(connections, start_node, end_node, "new_item_to_add") == []

    def test_same_node_returns_its_self_wires(self) -> None:
        group = MagicMock()
        group.name = "Group"
        child = MagicMock()
        connections = MagicMock()
        connections.get_all_outgoing_connections.return_value = [
            _make_connection(group, "current_item", group, "new_item_to_add"),
            _make_connection(group, "current_item", child, "text"),
        ]

        passthroughs = NodeExecutor._passthrough_connections_between(connections, group, group, "new_item_to_add")

        assert [(p.source_parameter_name, p.target_node_name) for p in passthroughs] == [("current_item", "Group")]


class TestHandleEmptyLoopBody:
    """An empty loop body collects only an item wired straight from the start node."""

    @staticmethod
    def _setup(source_param: str | None) -> tuple[NodeExecutor, MagicMock, MagicMock]:
        """Loop pair whose end node's new_item_to_add is wired from the start node's source_param, or from nothing."""
        start_node, end_node = _make_loop_pair()
        start_node._get_current_item_value.side_effect = lambda: ["a", "b", "c"][start_node._current_iteration_count]
        start_node.get_current_index.side_effect = lambda: start_node._current_iteration_count
        executor = _make_executor()
        connections_result = MagicMock(spec=ListConnectionsForNodeResultSuccess)
        connections_result.outgoing_connections = []
        if source_param is not None:
            conn = MagicMock()
            conn.target_node_name = end_node.name
            conn.target_parameter_name = "new_item_to_add"
            conn.source_parameter_name = source_param
            connections_result.outgoing_connections = [conn]
        cast("MagicMock", executor.engine).handle_request.return_value = connections_result
        start_node._require_workflow.return_value = _workflow_of(executor)
        return executor, start_node, end_node

    @pytest.mark.asyncio
    async def test_collects_start_node_item_for_every_iteration(self) -> None:
        executor, start_node, end_node = self._setup("current_item")

        await executor._handle_empty_loop_body(start_node, end_node)

        assert end_node._results_list == ["a", "b", "c"]
        end_node._output_results_list.assert_called_once()

    @pytest.mark.asyncio
    async def test_collects_index_values(self) -> None:
        executor, start_node, end_node = self._setup("index")

        await executor._handle_empty_loop_body(start_node, end_node)

        assert end_node._results_list == [0, 1, 2]

    @pytest.mark.asyncio
    async def test_collects_nothing_when_item_is_not_wired_from_start(self) -> None:
        executor, start_node, end_node = self._setup(None)

        await executor._handle_empty_loop_body(start_node, end_node)

        assert end_node._results_list == []
        end_node._output_results_list.assert_called_once()


class TestExtractIterationResultsFromSubprocess:
    """A failed isolated or publisher iteration keeps its place in the results as None."""

    def test_failed_iterations_become_none(self) -> None:
        _, end_node = _make_loop_pair()
        executor = _make_executor()
        connections_result = MagicMock(spec=ListConnectionsForNodeResultSuccess)
        connections_result.incoming_connections = []
        cast("MagicMock", executor.engine).handle_request.return_value = connections_result
        end_node._require_workflow.return_value = _workflow_of(executor)
        iteration_outputs: list[tuple[int, bool, dict[str, Any] | None]] = [
            (0, True, {}),
            (1, False, None),
            (2, True, {}),
        ]

        with patch.object(NodeExecutor, "_extract_parameter_output_values", return_value={}):
            results, successful, _ = executor._extract_iteration_results_from_subprocess(
                iteration_outputs, cast("Any", _make_package_result()), end_node
            )

        assert successful == [0, 2]
        assert results == {1: None}


def _leaf(node_name: str, message: str = "boom") -> FailureLeaf:
    details = NodeErrorDetails(message=message, exception_type="builtins.ValueError")
    return FailureLeaf(node_name=node_name, kind=FailureKind.RAISED, details=details)


def _early(node_name: str = "Inner Workflow") -> FailureLeaf:
    """The failure of a Workflow node whose workflow was refused for nesting too deeply."""
    return FailureLeaf(
        node_name=node_name, kind=FailureKind.RECURSION_LIMIT, details=NodeErrorDetails(message="too deep")
    )


class TestRunIterationTasksUntilEarlyTermination:
    """Parallel iterations run to the end unless one ends the loop early, which cancels the rest."""

    @pytest.mark.asyncio
    async def test_every_iteration_finishes_when_none_ends_the_loop(self) -> None:
        async def finish(index: int) -> IterationOutcome:
            await asyncio.sleep(0)
            return IterationOutcome(iteration_index=index, succeeded=True, detail="")

        tasks = [asyncio.ensure_future(finish(index)) for index in range(3)]

        results = await NodeExecutor(engine=Mock(spec=Engine))._run_iteration_tasks_until_early_termination(tasks)

        assert [result.iteration_index for result in results if isinstance(result, IterationOutcome)] == [0, 1, 2]

    @pytest.mark.asyncio
    async def test_an_ordinary_failure_does_not_stop_the_others(self) -> None:
        async def fail() -> IterationOutcome:
            return IterationOutcome(iteration_index=0, succeeded=False, detail="x", failure_tree=_leaf("Body"))

        async def finish_later() -> IterationOutcome:
            await asyncio.sleep(0.01)
            return IterationOutcome(iteration_index=1, succeeded=True, detail="")

        tasks = [asyncio.ensure_future(fail()), asyncio.ensure_future(finish_later())]

        results = await NodeExecutor(engine=Mock(spec=Engine))._run_iteration_tasks_until_early_termination(tasks)

        assert isinstance(results[1], IterationOutcome)
        assert results[1].succeeded

    @pytest.mark.asyncio
    async def test_an_early_termination_cancels_the_iterations_still_running(self) -> None:
        async def terminated() -> IterationOutcome:
            return IterationOutcome(iteration_index=0, succeeded=False, detail="x", failure_tree=_early())

        async def run_forever() -> IterationOutcome:
            await asyncio.sleep(3600)
            return IterationOutcome(iteration_index=1, succeeded=True, detail="")

        tasks = [asyncio.ensure_future(terminated()), asyncio.ensure_future(run_forever())]

        results = await asyncio.wait_for(
            NodeExecutor(engine=Mock(spec=Engine))._run_iteration_tasks_until_early_termination(tasks), timeout=5
        )

        assert isinstance(results[0], IterationOutcome)
        assert results[0].failure_tree == _early()
        assert isinstance(results[1], asyncio.CancelledError)
        assert tasks[1].cancelled()


class _StopAfterDeserializingError(RuntimeError):
    """Raised by a test to end a run once the iteration flows have been created."""


def _holding_workflow() -> Mock:
    """A workflow whose loop nodes all sit in the flow `Holding_flow`."""
    workflow = Mock(spec=WorkflowRuntime)
    workflow.nodes = Mock(spec=WorkflowNodes)
    workflow.nodes.parent_flow_name.return_value = "Holding_flow"
    workflow.context = Mock(spec=WorkflowContextStack)
    workflow.context.has_current_flow.return_value = False
    # No copy in these loops runs a nested loop.
    workflow.objects = Mock(spec=WorkflowObjects)
    workflow.objects.get_as_type.return_value = None
    workflow.ahandle_request = AsyncMock(spec=WorkflowRuntime.ahandle_request)
    return workflow


class LoopIterationFixtures:
    """The collaborators every loop-iteration executor test mocks."""

    @pytest.fixture
    def workflow(self) -> Mock:
        workflow = _holding_workflow()
        workflow.handle_request.return_value = DeserializeFlowFromCommandsResultSuccess(
            result_details="ok", flow_name="Iteration_flow", node_name_mappings={"Start": "Start_1"}
        )
        return workflow

    @pytest.fixture
    def engine(self) -> Mock:
        engine = Mock(spec=Engine)
        engine.node_manager = Mock(spec=NodeManager)
        engine.flow_manager = Mock(spec=FlowManager)
        engine.event_manager = Mock(spec=EventManager)
        engine.config_manager = Mock(spec=ConfigManager)
        return engine

    @pytest.fixture
    def executor(self, engine: Mock, monkeypatch: pytest.MonkeyPatch) -> NodeExecutor:
        executor = NodeExecutor(engine=engine)
        monkeypatch.setattr(
            executor,
            "_loop_body_scope",
            Mock(
                spec=executor._loop_body_scope,
                return_value=LoopBodyScope(
                    canvas_node_names={"Body_1": "Body"},
                    engine_node_names=frozenset({"Start_1"}),
                    copied_from={"Body_1": "Body"},
                ),
            ),
        )
        mapping = PackagedNodeParameterMapping(node_name="Start", parameter_mappings={})
        monkeypatch.setattr(
            executor,
            "get_node_parameter_mappings",
            Mock(spec=executor.get_node_parameter_mappings, return_value=mapping),
        )
        monkeypatch.setattr(
            executor,
            "_forget_control_source_that_reached_end",
            Mock(spec=executor._forget_control_source_that_reached_end),
        )
        monkeypatch.setattr(
            executor,
            "_get_iteration_control_action",
            Mock(spec=executor._get_iteration_control_action, return_value=IterationControlAction.ADD),
        )
        monkeypatch.setattr(
            executor,
            "get_parameter_values_from_iterations",
            Mock(spec=executor.get_parameter_values_from_iterations, return_value={}),
        )
        monkeypatch.setattr(
            executor,
            "get_last_iteration_values_for_packaged_nodes",
            Mock(spec=executor.get_last_iteration_values_for_packaged_nodes, return_value={}),
        )
        monkeypatch.setattr(executor, "_delete_iteration_flows", AsyncMock(spec=executor._delete_iteration_flows))
        monkeypatch.setattr(
            NodeExecutor,
            "_silence_packaged_node_creation_broadcasts",
            Mock(spec=NodeExecutor._silence_packaged_node_creation_broadcasts),
        )
        return executor

    @pytest.fixture
    def package_result(self) -> Mock:
        package_result = Mock(spec=PackageNodesAsSerializedFlowResultSuccess)
        package_result.serialized_flow_commands = Mock(spec=SerializedFlowCommands)
        return package_result


class TestIterationFlowOwner(LoopIterationFixtures):
    """Each iteration flow is recorded as owned by the flow that holds the loop, at every site that makes one."""

    PARALLEL_ITERATIONS = 2

    @pytest.fixture(autouse=True)
    def unlimited_parallelism(self, engine: Mock) -> None:
        engine.config_manager.get_config_value.return_value = 0

    def test_while_group_flow_is_owned_by_the_flow_holding_the_group(
        self, executor: NodeExecutor, engine: Mock, workflow: Mock, package_result: Mock
    ) -> None:
        workflow.handle_request.return_value = DeserializeFlowFromCommandsResultSuccess(
            result_details="ok", flow_name="While_subflow_1", node_name_mappings={"Start": "Start_1"}
        )

        executor._deserialize_while_flow(workflow, package_result, "Start", "While")

        workflow.nodes.parent_flow_name.assert_called_once_with("While")
        engine.flow_manager.record_iteration_flow_owner.assert_called_once_with(
            workflow, "While_subflow_1", "Holding_flow"
        )

    @pytest.mark.asyncio
    async def test_parallel_iteration_flows_are_owned_by_the_flow_holding_the_loop(
        self,
        executor: NodeExecutor,
        engine: Mock,
        workflow: Mock,
        package_result: Mock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            executor,
            "get_node_parameter_mappings",
            Mock(spec=NodeExecutor.get_node_parameter_mappings, side_effect=_StopAfterDeserializingError),
        )
        end_node = Mock(spec=BaseIterativeNodeGroup)
        end_node.name = "Loop"
        end_node._require_workflow.return_value = workflow
        end_node.get_pass_items.return_value = []
        end_node.pass_snapshots = LoopPassSnapshots()

        with pytest.raises(_StopAfterDeserializingError):
            await executor._execute_loop_iterations_locally(
                package_result=package_result,
                total_iterations=self.PARALLEL_ITERATIONS,
                parameter_values_per_iteration={},
                end_loop_node=end_node,
                loop_node=end_node,
            )

        workflow.nodes.parent_flow_name.assert_called_with("Loop")
        engine.flow_manager.record_iteration_flow_owner.assert_called_with(workflow, "Iteration_flow", "Holding_flow")
        assert engine.flow_manager.record_iteration_flow_owner.call_count == self.PARALLEL_ITERATIONS


class TestExecuteLoopIterationsSequentially(LoopIterationFixtures):
    """A sequential loop reuses one iteration flow, names failures as the artist sees them, and stops once one ends it early."""

    SEQUENTIAL_ITERATIONS = 3

    async def _run(self, executor: NodeExecutor, workflow: Mock, package_result: Mock) -> Any:
        end_node = Mock(spec=BaseIterativeNodeGroup)
        end_node.name = "Loop"
        end_node._require_workflow.return_value = workflow
        end_node.get_pass_items.return_value = []
        end_node.pass_snapshots = LoopPassSnapshots()
        return await executor._execute_loop_iterations_sequentially(
            package_result=package_result,
            total_iterations=self.SEQUENTIAL_ITERATIONS,
            parameter_values_per_iteration={index: {} for index in range(self.SEQUENTIAL_ITERATIONS)},
            end_loop_node=end_node,
            loop_node=end_node,
        )

    @pytest.mark.asyncio
    async def test_a_failing_iteration_names_the_original_node_not_its_own_iteration_copy(
        self, executor: NodeExecutor, workflow: Mock, package_result: Mock
    ) -> None:
        copy_failure = _leaf("Body_1")
        workflow.ahandle_request.return_value = StartLocalSubflowResultFailure(
            result_details="failed"
        ).attach_failure_tree(copy_failure)

        _results, _successful, _last, _skipped, _broke, failures = await self._run(executor, workflow, package_result)

        assert len(failures) == self.SEQUENTIAL_ITERATIONS
        for failure in failures:
            assert failure.failure_tree == _leaf("Body")

    @pytest.mark.asyncio
    async def test_a_failing_workflow_node_is_described_by_its_nested_message_and_named_as_the_artist_sees_it(
        self, executor: NodeExecutor, workflow: Mock, package_result: Mock
    ) -> None:
        workflow_node_failure = WorkflowNodeFailure(node_name="Body_1", inner=_leaf("Deeper", "boom"))
        workflow.ahandle_request.return_value = StartLocalSubflowResultFailure(
            result_details="failed"
        ).attach_failure_tree(workflow_node_failure)

        _results, _successful, _last, _skipped, _broke, failures = await self._run(executor, workflow, package_result)

        assert {failure.detail for failure in failures} == {
            "Attempted to run the workflow behind node 'Body'. Failed because node 'Deeper' inside it failed: boom"
        }
        for failure in failures:
            assert failure.failure_tree == WorkflowNodeFailure(node_name="Body", inner=_leaf("Deeper", "boom"))

    @pytest.mark.asyncio
    async def test_an_ordinary_failure_is_recorded_and_the_loop_carries_on(
        self, executor: NodeExecutor, workflow: Mock, package_result: Mock
    ) -> None:
        workflow.ahandle_request.return_value = StartLocalSubflowResultFailure(
            result_details="failed"
        ).attach_failure_tree(_leaf("Body_1"))

        _results, successful_iterations, _last, _skipped, _broke, failures = await self._run(
            executor, workflow, package_result
        )

        assert workflow.ahandle_request.await_count == self.SEQUENTIAL_ITERATIONS
        assert successful_iterations == []
        assert [failure.iteration_index for failure in failures] == [0, 1, 2]

    @pytest.mark.asyncio
    async def test_the_reused_flow_is_owned_by_the_flow_holding_the_loop(
        self, executor: NodeExecutor, engine: Mock, workflow: Mock, package_result: Mock
    ) -> None:
        workflow.ahandle_request.return_value = StartLocalSubflowResultSuccess(result_details="ok")

        _results, successful_iterations, _last, _skipped, _broke, failures = await self._run(
            executor, workflow, package_result
        )

        engine.flow_manager.record_iteration_flow_owner.assert_called_once_with(
            workflow, "Iteration_flow", "Holding_flow"
        )
        assert successful_iterations == [0, 1, 2]
        assert failures == []

    @pytest.mark.asyncio
    async def test_an_early_termination_stops_the_loop_and_is_logged(
        self, executor: NodeExecutor, workflow: Mock, package_result: Mock, caplog: pytest.LogCaptureFixture
    ) -> None:
        workflow.ahandle_request.return_value = StartLocalSubflowResultFailure(
            result_details="failed"
        ).attach_failure_tree(_early("Body_1"))

        with caplog.at_level(logging.WARNING):
            _results, successful_iterations, _last, _skipped, _broke, failures = await self._run(
                executor, workflow, package_result
            )

        assert workflow.ahandle_request.await_count == 1
        assert successful_iterations == []
        assert [failure.iteration_index for failure in failures] == [0]
        assert failures[0].failure_tree == _early("Body")
        assert "Stopping loop ending at 'Loop' after iteration 0" in caplog.text

    @pytest.mark.asyncio
    async def test_an_early_termination_after_an_ordinary_failure_stops_the_loop_there(
        self, executor: NodeExecutor, workflow: Mock, package_result: Mock
    ) -> None:
        workflow.ahandle_request.side_effect = [
            StartLocalSubflowResultFailure(result_details="failed").attach_failure_tree(_leaf("Body_1")),
            StartLocalSubflowResultFailure(result_details="failed").attach_failure_tree(_early("Body_1")),
            StartLocalSubflowResultSuccess(result_details="ok"),
        ]

        _results, _successful, _last, _skipped, _broke, failures = await self._run(executor, workflow, package_result)

        assert workflow.ahandle_request.await_count == 2  # noqa: PLR2004
        assert [failure.iteration_index for failure in failures] == [0, 1]

    @pytest.mark.asyncio
    async def test_an_early_termination_inside_a_workflow_node_stops_the_loop(
        self, executor: NodeExecutor, workflow: Mock, package_result: Mock
    ) -> None:
        workflow.ahandle_request.return_value = StartLocalSubflowResultFailure(
            result_details="failed"
        ).attach_failure_tree(WorkflowNodeFailure(node_name="Body_1", inner=_early("Deeper")))

        _results, _successful, _last, _skipped, _broke, failures = await self._run(executor, workflow, package_result)

        assert workflow.ahandle_request.await_count == 1
        assert [failure.iteration_index for failure in failures] == [0]


class TestExecuteLoopIterationsLocally(LoopIterationFixtures):
    """A parallel loop names the failures its iterations report, and raises when one ended the loop early."""

    PARALLEL_ITERATIONS = 2

    async def _run(self, executor: NodeExecutor, workflow: Mock, package_result: Mock) -> Any:
        end_node = Mock(spec=BaseIterativeNodeGroup)
        end_node.name = "Loop"
        end_node._require_workflow.return_value = workflow
        end_node.get_pass_items.return_value = []
        end_node.pass_snapshots = LoopPassSnapshots()
        return await executor._execute_loop_iterations_locally(
            package_result=package_result,
            total_iterations=self.PARALLEL_ITERATIONS,
            parameter_values_per_iteration={index: {} for index in range(self.PARALLEL_ITERATIONS)},
            end_loop_node=end_node,
            loop_node=end_node,
        )

    @pytest.fixture
    def failure_lines(self, monkeypatch: pytest.MonkeyPatch) -> Mock:
        lines = Mock(spec=failure_trees.format_iteration_failure_lines, return_value=[])
        monkeypatch.setattr(failure_trees, "format_iteration_failure_lines", lines)
        return lines

    @pytest.fixture(autouse=True)
    def unlimited_parallelism(self, engine: Mock) -> None:
        engine.config_manager.get_config_value.return_value = 0

    @pytest.mark.asyncio
    async def test_a_failing_iteration_names_the_original_node_not_its_own_iteration_copy(
        self, executor: NodeExecutor, workflow: Mock, package_result: Mock, failure_lines: Mock
    ) -> None:
        workflow.ahandle_request.return_value = StartLocalSubflowResultFailure(
            result_details="failed"
        ).attach_failure_tree(_leaf("Body_1"))
        end_node = Mock(spec=BaseIterativeNodeGroup)
        end_node.name = "Loop"
        end_node._require_workflow.return_value = workflow
        end_node.get_pass_items.return_value = []
        end_node.pass_snapshots = LoopPassSnapshots()

        await executor._execute_loop_iterations_locally(
            package_result=package_result,
            total_iterations=self.PARALLEL_ITERATIONS,
            parameter_values_per_iteration={index: {} for index in range(self.PARALLEL_ITERATIONS)},
            end_loop_node=end_node,
            loop_node=end_node,
        )

        iteration_failures = failure_lines.call_args.args[0]
        assert [failure.failure_tree for failure in iteration_failures] == [_leaf("Body")] * self.PARALLEL_ITERATIONS

    @pytest.mark.asyncio
    async def test_an_iteration_that_ended_the_loop_early_raises_a_loop_failure_holding_it(
        self, executor: NodeExecutor, workflow: Mock, package_result: Mock
    ) -> None:
        workflow.ahandle_request.return_value = StartLocalSubflowResultFailure(
            result_details="failed"
        ).attach_failure_tree(_early("Body_1"))

        with pytest.raises(FailureTreeError, match="Attempted to run all 2 iterations of loop 'Loop'") as raised:
            await self._run(executor, workflow, package_result)

        loop = raised.value.failure_tree
        assert isinstance(loop, LoopFailure)
        assert loop.node_name == "Loop"
        assert loop.reasons == ()
        assert loop.early_termination is not None
        assert loop.early_termination.failure_tree == _early("Body")
        assert loop.cancelled is None
        assert loop.iterations_run is None
        assert "not run" not in str(raised.value)
        cast("AsyncMock", executor._delete_iteration_flows).assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_raised_text_is_the_loops_message_for_the_iterations(
        self, executor: NodeExecutor, workflow: Mock, package_result: Mock
    ) -> None:
        workflow.ahandle_request.return_value = StartLocalSubflowResultFailure(
            result_details="failed"
        ).attach_failure_tree(_early("Body_1"))

        with pytest.raises(FailureTreeError) as raised:
            await self._run(executor, workflow, package_result)

        assert str(raised.value) == (
            "Attempted to run all 2 iterations of loop 'Loop'. Failed because 2 of them did not finish.\n"
            "  Every iteration: failed"
        )

    @pytest.mark.asyncio
    async def test_siblings_cancelled_by_an_early_termination_are_cancelled_leaves_in_their_own_field(
        self, executor: NodeExecutor, workflow: Mock, package_result: Mock
    ) -> None:
        async def terminate_first_and_hang_second(_request: object) -> StartLocalSubflowResultFailure:
            if workflow.ahandle_request.await_count == 1:
                return StartLocalSubflowResultFailure(result_details="failed").attach_failure_tree(_early("Body_1"))
            await asyncio.sleep(3600)
            msg = "unreachable"
            raise AssertionError(msg)

        workflow.ahandle_request.side_effect = terminate_first_and_hang_second

        with pytest.raises(FailureTreeError, match="Attempted to run all 2 iterations of loop 'Loop'") as raised:
            await self._run(executor, workflow, package_result)

        loop = raised.value.failure_tree
        assert isinstance(loop, LoopFailure)
        assert loop.reasons == ()
        assert loop.early_termination is not None
        assert loop.early_termination.iterations == (IterationRange(first=1, last=1),)
        assert loop.cancelled is not None
        assert loop.cancelled.iterations == (IterationRange(first=2, last=2),)
        assert isinstance(loop.cancelled.failure_tree, FailureLeaf)
        assert loop.cancelled.failure_tree.kind is FailureKind.CANCELLED
        assert str(raised.value) == (
            "Attempted to run all 2 iterations of loop 'Loop'. Failed because 2 of them did not finish.\n"
            "  Iteration 1: failed\n"
            "  Iteration 2: Stopped because another iteration ran a workflow nested deeper than "
            "`max_workflow_recursion_depth` allows."
        )

    @pytest.mark.asyncio
    async def test_an_ordinary_failure_still_returns_partial_results(
        self, executor: NodeExecutor, workflow: Mock, package_result: Mock
    ) -> None:
        workflow.ahandle_request.return_value = StartLocalSubflowResultFailure(
            result_details="failed"
        ).attach_failure_tree(_leaf("Body_1"))

        _results, successful_iterations, _last = await self._run(executor, workflow, package_result)

        assert successful_iterations == []
        cast("AsyncMock", executor._delete_iteration_flows).assert_awaited_once()


class TestHandleSequentialIterativeGroupExecutionEarlyTermination:
    """A sequential group stopped early says how many iterations were never run."""

    @pytest.mark.asyncio
    async def test_the_error_reports_the_iterations_that_were_not_run(self, monkeypatch: pytest.MonkeyPatch) -> None:
        executor = NodeExecutor(engine=Mock(spec=Engine))
        monkeypatch.setattr(
            executor,
            "_package_subflow_group_body",
            AsyncMock(
                spec=executor._package_subflow_group_body,
                return_value=Mock(spec=PackageNodesAsSerializedFlowResultSuccess),
            ),
        )
        monkeypatch.setattr(
            executor,
            "_get_merged_parameter_values_for_iterative_group",
            Mock(spec=executor._get_merged_parameter_values_for_iterative_group, return_value={}),
        )
        terminated = IterationFailure(iteration_index=0, detail="too deep", failure_tree=_early())
        monkeypatch.setattr(
            executor,
            "_execute_loop_iterations_sequentially",
            AsyncMock(
                spec=executor._execute_loop_iterations_sequentially,
                return_value=({}, [], {}, 0, False, [terminated]),
            ),
        )
        group = Mock(spec=BaseIterativeNodeGroup)
        group.name = "Group"
        group._get_total_iterations.return_value = 3

        with pytest.raises(FailureTreeError, match="The remaining 2 iterations were not run") as raised:
            await executor._handle_sequential_iterative_group_execution(group, LOCAL_EXECUTION)

        assert isinstance(raised.value.failure_tree, LoopFailure)
        assert raised.value.failure_tree.iterations_run == 1
        assert str(raised.value) == (
            "Attempted to run all 3 iterations of loop 'Group'. Failed because 1 of them did not finish. "
            "The remaining 2 iterations were not run.\n"
            "  Iteration 1: too deep"
        )


class TestHandleSequentialLoopExecutionEarlyTermination:
    """A sequential loop stopped early says how many iterations were never run."""

    @pytest.mark.asyncio
    async def test_the_error_reports_the_iterations_that_were_not_run(self, monkeypatch: pytest.MonkeyPatch) -> None:
        executor = NodeExecutor(engine=Mock(spec=Engine))
        package_result = Mock(spec=PackageNodesAsSerializedFlowResultSuccess)
        package_result.packaged_node_names = []
        monkeypatch.setattr(
            executor,
            "_package_loop_body",
            AsyncMock(spec=executor._package_loop_body, return_value=(package_result, LOCAL_EXECUTION)),
        )
        monkeypatch.setattr(
            executor,
            "get_parameter_values_per_iteration",
            Mock(spec=executor.get_parameter_values_per_iteration, return_value={}),
        )
        monkeypatch.setattr(
            executor,
            "get_resolved_upstream_values",
            Mock(spec=executor.get_resolved_upstream_values, return_value={}),
        )
        terminated = IterationFailure(iteration_index=0, detail="too deep", failure_tree=_early())
        monkeypatch.setattr(
            executor,
            "_execute_loop_iterations_sequentially",
            AsyncMock(
                spec=executor._execute_loop_iterations_sequentially,
                return_value=({}, [], {}, 0, False, [terminated]),
            ),
        )
        start_node = Mock(spec=BaseIterativeStartNode)
        start_node.name = "Start"
        start_node._get_total_iterations.return_value = 3
        start_node._progress_bar = Mock(spec=ProgressBarComponent)
        end_node = Mock(spec=BaseIterativeEndNode)
        end_node.name = "End"

        with pytest.raises(FailureTreeError, match="The remaining 2 iterations were not run") as raised:
            await executor._handle_sequential_loop_execution(start_node, end_node)

        assert isinstance(raised.value.failure_tree, LoopFailure)
        assert raised.value.failure_tree.iterations_run == 1


class TestRunWhileLoopIterations:
    """A while group keeps retrying a failed iteration, except one that ended it early."""

    @pytest.fixture
    def executor(self, monkeypatch: pytest.MonkeyPatch) -> NodeExecutor:
        executor = NodeExecutor(engine=Mock(spec=Engine))
        monkeypatch.setattr(
            executor, "_set_while_iteration_parameters", AsyncMock(spec=executor._set_while_iteration_parameters)
        )
        return executor

    @pytest.fixture
    def workflow(self) -> Mock:
        return _holding_workflow()

    async def _run(self, executor: NodeExecutor, workflow: Mock) -> bool:
        node = Mock(spec=BaseWhileNodeGroup)
        node.name = "While"
        node._require_workflow.return_value = workflow
        node.pass_snapshots = LoopPassSnapshots()
        return await executor._run_while_loop_iterations(
            node=node,
            flow_name="flow",
            node_name_mappings={},
            end_node_mapping=_make_end_node_mapping(),
            packaged_start_node_name="Start_1",
            resolved_upstream_values={},
            iteration_startflow_params=[],
            reverse_node_mapping={"Inner Workflow_1": "Inner Workflow"},
            loop_body_scope=LoopBodyScope(
                canvas_node_names={"Inner Workflow_1": "Inner Workflow"},
                engine_node_names=frozenset(),
                copied_from={"Inner Workflow_1": "Inner Workflow"},
            ),
            event_manager=Mock(spec=EventManager),
            max_iterations=WHILE_TOTAL_ITERATIONS - 1,
            total_iterations=WHILE_TOTAL_ITERATIONS,
        )

    @pytest.mark.asyncio
    async def test_an_early_termination_ends_the_loop_with_a_loop_failure_holding_it(
        self, executor: NodeExecutor, workflow: Mock
    ) -> None:
        workflow.ahandle_request.return_value = StartLocalSubflowResultFailure(
            result_details="failed"
        ).attach_failure_tree(_early("Inner Workflow_1"))

        with pytest.raises(
            FailureTreeError, match=r"Attempted to run iteration 1 of while group 'While'\. Failed because failed"
        ) as raised:
            await self._run(executor, workflow)

        loop = raised.value.failure_tree
        assert isinstance(loop, LoopFailure)
        assert loop.node_name == "While"
        assert loop.reasons == ()
        assert loop.early_termination is not None
        assert loop.early_termination.failure_tree == _early("Inner Workflow")
        assert loop.iterations_run == 1
        assert loop.total_iterations is None
        assert loop.failed_iterations is None
        assert workflow.ahandle_request.await_count == 1

    @pytest.mark.asyncio
    async def test_an_ordinary_failure_is_retried_until_iterations_run_out(
        self, executor: NodeExecutor, workflow: Mock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workflow.ahandle_request.return_value = StartLocalSubflowResultFailure(
            result_details="failed"
        ).attach_failure_tree(_leaf("Inner Workflow_1"))
        monkeypatch.setattr(
            executor,
            "_evaluate_while_iteration_result",
            Mock(spec=executor._evaluate_while_iteration_result, side_effect=[None, None, None, None, False]),
        )

        assert await self._run(executor, workflow) is False

        assert workflow.ahandle_request.await_count == WHILE_TOTAL_ITERATIONS

    @pytest.mark.asyncio
    async def test_a_failure_that_names_no_node_is_retried(
        self, executor: NodeExecutor, workflow: Mock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workflow.ahandle_request.return_value = StartLocalSubflowResultFailure(result_details="failed")
        monkeypatch.setattr(
            executor,
            "_evaluate_while_iteration_result",
            Mock(spec=executor._evaluate_while_iteration_result, side_effect=[None, False]),
        )

        assert await self._run(executor, workflow) is False

        assert workflow.ahandle_request.await_count == 2  # noqa: PLR2004


class TestPassSnapshotsOfALoopRunElsewhere(LoopIterationFixtures):
    """A loop whose passes run in another process has none of their copies here to keep."""

    @pytest.mark.asyncio
    async def test_a_loop_run_in_another_process_keeps_no_passes(
        self, executor: NodeExecutor, package_result: Mock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(
            executor,
            "get_node_parameter_mappings",
            Mock(spec=NodeExecutor.get_node_parameter_mappings, side_effect=_StopAfterDeserializingError),
        )
        end_node = Mock(spec=BaseIterativeEndNode)
        end_node.name = "Loop End"
        end_node.pass_snapshots = LoopPassSnapshots()
        # A pass from an earlier run in this process, which must not pass for this run's.
        end_node.pass_snapshots.keep(
            LoopPassSnapshot(loop_pass=LoopPass(loop_node_name="Loop Start", index=0, count=1, item="old"), nodes=())
        )

        with pytest.raises(_StopAfterDeserializingError):
            await executor._execute_loop_iterations_via_subprocess(
                package_result=package_result,
                total_iterations=1,
                parameter_values_per_iteration={0: {}},
                end_loop_node=end_node,
                workflow_path=tmp_path / "loop.py",
                workflow_result=None,
                file_name_prefix="loop",
                execution_type=ISOLATED_EXECUTION,
                run_sequentially=True,
            )

        assert end_node.pass_snapshots.passes() is None


class TestACopyLeftOutOfItsPass:
    """A copy that can't be kept is left out with a warning, and the pass is kept without it."""

    _PASS = IterationPass(
        loop_pass=LoopPass(loop_node_name="For Each", index=0, count=1, item="a"),
        scope=LoopBodyScope(
            canvas_node_names={"Bad_1": "Bad"}, engine_node_names=frozenset(), copied_from={"Bad_1": "Bad"}
        ),
    )

    def _keep(self, executor: NodeExecutor, workflow: Mock) -> list[LoopPassSnapshot]:
        pass_snapshots = LoopPassSnapshots()
        executor._keep_pass_snapshot(workflow, pass_snapshots, self._PASS)
        passes = pass_snapshots.passes()
        assert passes is not None
        return passes

    def test_a_copy_that_fails_to_serialize_is_left_out(self, caplog: pytest.LogCaptureFixture) -> None:
        workflow = Mock()
        workflow.handle_request.return_value = SerializeNodeToCommandsResultFailure(result_details="no such node")

        with caplog.at_level(logging.WARNING, logger="griptape_nodes"):
            passes = self._keep(_make_executor(), workflow)

        assert [(kept.loop_pass.index, kept.nodes) for kept in passes] == [(0, ())]
        assert "'Bad_1' (a copy of 'Bad')" in caplog.text

    def test_a_copy_whose_commands_have_no_plain_form_is_left_out(self, caplog: pytest.LogCaptureFixture) -> None:
        workflow = Mock()
        workflow.handle_request.return_value = Mock(
            spec=SerializeNodeToCommandsResultSuccess,
            serialized_node_commands=Mock(spec=SerializedNodeCommands, node_uuid="uuid", lock_node_command=None),
            set_parameter_value_commands=[],
        )

        with (
            patch("griptape_nodes.common.node_executor.encode_commands", side_effect=ValueEncodeError("a socket")),
            caplog.at_level(logging.WARNING, logger="griptape_nodes"),
        ):
            passes = self._keep(_make_executor(), workflow)

        assert [(kept.loop_pass.index, kept.nodes) for kept in passes] == [(0, ())]
        assert "'Bad_1' (a copy of 'Bad')" in caplog.text


class TestInnerLoopPassesOfACopy:
    """A loop nested in a pass gives that pass its passes, and the next pass starts it empty."""

    def _inner_group_with_a_pass(self) -> tuple[Mock, LoopPassSnapshot]:
        inner_group = Mock(spec=BaseIterativeNodeGroup)
        inner_group.pass_snapshots = LoopPassSnapshots()
        inner_pass = LoopPassSnapshot(loop_pass=LoopPass(loop_node_name="Inner", index=0, count=1, item="a"), nodes=())
        inner_group.pass_snapshots.keep(inner_pass)
        return inner_group, inner_pass

    def test_reading_the_passes_of_a_copy_leaves_them_in_place(self) -> None:
        executor = _make_executor()
        inner_group, inner_pass = self._inner_group_with_a_pass()
        workflow = Mock()
        workflow.objects.get_as_type.return_value = inner_group

        assert executor._inner_loop_passes(workflow, "Inner_1") == (inner_pass,)
        assert executor._inner_loop_passes(workflow, "Inner_1") == (inner_pass,)

    def test_a_new_pass_empties_each_loop_copy_it_reuses(self) -> None:
        executor = _make_executor()
        inner_group, _ = self._inner_group_with_a_pass()
        body = Mock()
        workflow = Mock()
        workflow.objects.get_as_type.side_effect = lambda name, _type: {"Inner_1": inner_group, "Body_1": body}[name]
        scope = LoopBodyScope(
            canvas_node_names={"Inner_1": "Inner", "Body_1": "Body"},
            engine_node_names=frozenset(),
            copied_from={"Inner_1": "Inner", "Body_1": "Body"},
        )

        executor._forget_inner_loop_passes(workflow, scope)

        assert executor._inner_loop_passes(workflow, "Inner_1") == ()
