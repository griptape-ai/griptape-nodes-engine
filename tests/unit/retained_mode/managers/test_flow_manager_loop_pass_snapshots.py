"""`GetLoopPassSnapshotsRequest` answers from the node that runs the loop, whichever loop node it names."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from griptape_nodes.common.loop_body_scope import LoopPass, LoopPassSnapshot, LoopPassSnapshots
from griptape_nodes.exe_types.base_iterative_nodes import BaseIterativeEndNode, BaseIterativeStartNode
from griptape_nodes.exe_types.node_groups.base_iterative_node_group import BaseIterativeNodeGroup
from griptape_nodes.exe_types.node_groups.base_while_node_group import BaseWhileNodeGroup
from griptape_nodes.exe_types.node_types import BaseNode
from griptape_nodes.retained_mode.events.execution_events import (
    GetLoopPassSnapshotsRequest,
    GetLoopPassSnapshotsResultFailure,
    GetLoopPassSnapshotsResultSuccess,
)

if TYPE_CHECKING:
    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.events.base_events import ResultPayload


def _snapshot(index: int) -> LoopPassSnapshot:
    return LoopPassSnapshot(loop_pass=LoopPass(loop_node_name="Loop", index=index, count=2, item=index), nodes=())


def _loop_node(spec: type[BaseNode], *passes: LoopPassSnapshot) -> MagicMock:
    node = MagicMock(spec=spec)
    node.pass_snapshots = LoopPassSnapshots()
    for snapshot in passes:
        node.pass_snapshots.keep(snapshot)
    return node


def _ask(engine: Engine, node: BaseNode | None) -> ResultPayload:
    workflow = MagicMock()
    workflow.objects.get_as_type.return_value = node
    return engine.flow_manager.on_get_loop_pass_snapshots_request(
        GetLoopPassSnapshotsRequest(node_name="Loop"), workflow
    )


class TestGetLoopPassSnapshots:
    @pytest.mark.parametrize("loop_type", [BaseIterativeNodeGroup, BaseWhileNodeGroup, BaseIterativeEndNode])
    def test_a_loop_node_returns_its_passes_in_order(self, engine: Engine, loop_type: type[BaseNode]) -> None:
        result = _ask(engine, _loop_node(loop_type, _snapshot(1), _snapshot(0)))

        assert isinstance(result, GetLoopPassSnapshotsResultSuccess)
        assert result.passes == [_snapshot(0), _snapshot(1)]

    def test_a_start_node_answers_from_its_end_node(self, engine: Engine) -> None:
        start = MagicMock(spec=BaseIterativeStartNode)
        start.end_node = _loop_node(BaseIterativeEndNode, _snapshot(0))

        result = _ask(engine, start)

        assert isinstance(result, GetLoopPassSnapshotsResultSuccess)
        assert result.passes == [_snapshot(0)]

    def test_a_start_node_with_no_end_node_fails(self, engine: Engine) -> None:
        start = MagicMock(spec=BaseIterativeStartNode)
        start.end_node = None

        result = _ask(engine, start)

        assert isinstance(result, GetLoopPassSnapshotsResultFailure)
        assert "no End node" in str(result.result_details)

    def test_passes_run_in_another_process_are_none(self, engine: Engine) -> None:
        group = _loop_node(BaseIterativeNodeGroup, _snapshot(0))
        group.pass_snapshots.mark_ran_in_another_process()

        result = _ask(engine, group)

        assert isinstance(result, GetLoopPassSnapshotsResultSuccess)
        assert result.passes is None

    def test_a_node_that_isnt_a_loop_fails(self, engine: Engine) -> None:
        result = _ask(engine, MagicMock(spec=BaseNode))

        assert isinstance(result, GetLoopPassSnapshotsResultFailure)
        assert "isn't a loop" in str(result.result_details)

    def test_a_missing_node_fails(self, engine: Engine) -> None:
        result = _ask(engine, None)

        assert isinstance(result, GetLoopPassSnapshotsResultFailure)
        assert "no node with that name" in str(result.result_details)
