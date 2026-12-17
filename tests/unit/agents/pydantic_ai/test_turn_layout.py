"""Tests for the chat agent's turn layout: snapshots by identity, and arranging the nodes a turn adds."""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from griptape_nodes.agents.pydantic_ai.turn_layout import (
    Endpoint,
    FlowSnapshot,
    TurnLayout,
    created_nodes,
    removed_nodes,
    take_snapshot,
)
from griptape_nodes.exe_types.connections import Connections
from griptape_nodes.exe_types.core_types import Parameter, ParameterMode
from griptape_nodes.exe_types.node_groups import BaseNodeGroup
from griptape_nodes.exe_types.node_types import DataNode
from griptape_nodes.retained_mode.events.connection_events import (
    CreateConnectionRequest,
    CreateConnectionResultSuccess,
)
from griptape_nodes.retained_mode.events.flow_events import (
    AutoLayoutFlowRequest,
    CreateFlowRequest,
    CreateFlowResultSuccess,
)
from griptape_nodes.retained_mode.events.object_events import ClearAllObjectStateRequest
from griptape_nodes.retained_mode.managers.flow_layout import (
    GROUP_HEADER_HEIGHT,
    GROUP_PADDING_X,
    GROUP_PADDING_Y,
    BoxSize,
    CanvasPoint,
    PlacedBox,
)

if TYPE_CHECKING:
    from collections.abc import Generator

    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.events.base_events import RequestPayload
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime


def _begin(engine: Engine, workflow: WorkflowRuntime) -> TurnLayout:
    layout = TurnLayout.begin(engine, workflow)
    assert layout is not None
    return layout


class _WiredNode(DataNode):
    """A node with one data input and one output, so a test can wire a chain."""

    def __init__(self, name: str, metadata: dict | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            Parameter(name="first", type="str", default_value="", tooltip="", allowed_modes={ParameterMode.INPUT})
        )
        self.add_parameter(
            Parameter(name="out", type="str", default_value="", tooltip="", allowed_modes={ParameterMode.OUTPUT})
        )

    def process(self) -> None: ...


_AGENT_FLOW = "agent_flow"


class _LayoutGroup(BaseNodeGroup):
    """A plain group; its members keep positions relative to it."""

    def process(self) -> None:
        return None


def _pure_flow(*nodes: DataNode) -> SimpleNamespace:
    return SimpleNamespace(name="pure_flow", nodes={node.name: node for node in nodes})


def _wire(connections: Connections, source: DataNode, target: DataNode) -> None:
    source_parameter = source.get_parameter_by_name("out")
    target_parameter = target.get_parameter_by_name("first")
    assert source_parameter is not None
    assert target_parameter is not None
    connections.add_connection(source, source_parameter, target, target_parameter)


class TestTakeSnapshot:
    """A snapshot keeps each node by identity, with its place, size, group and wires."""

    def test_records_position_size_group_and_wires(self) -> None:
        feeder = _WiredNode("Feeder", metadata={"position": {"x": 10.0, "y": 20.0}})
        member = _WiredNode(
            "Member", metadata={"position": {"x": 5.0, "y": 6.0}, "size": {"width": 400, "height": 200}}
        )
        group = _LayoutGroup("Group", metadata={"position": {"x": 100.0, "y": 200.0}})
        group.add_nodes_to_group([member])
        connections = Connections()
        _wire(connections, feeder, member)

        snapshot = take_snapshot(_pure_flow(feeder, group), connections)  # type: ignore[arg-type]

        by_name = {state.node.name: state for state in snapshot.nodes}
        assert set(by_name) == {"Feeder", "Group", "Member"}
        state = by_name["Member"]
        assert state.node is member
        assert state.position == CanvasPoint(x=5.0, y=6.0)
        assert state.absolute == CanvasPoint(x=105.0, y=206.0)
        assert state.size == BoxSize(width=400, height=200)
        assert state.parent_group is group
        assert state.incoming == frozenset({Endpoint(feeder, "out")})
        assert by_name["Feeder"].outgoing == frozenset({Endpoint(member, "first")})
        assert by_name["Feeder"].parent_group is None

    def test_node_recreated_under_the_same_name_is_new(self) -> None:
        kept = _WiredNode("Kept")
        original = _WiredNode("Swapped")
        before = take_snapshot(_pure_flow(kept, original), Connections())  # type: ignore[arg-type]

        recreated = _WiredNode("Swapped")
        after = take_snapshot(_pure_flow(kept, recreated), Connections())  # type: ignore[arg-type]

        assert [state.node for state in created_nodes(before, after)] == [recreated]
        assert [state.node for state in removed_nodes(before, after)] == [original]

    def test_wires_to_nodes_outside_the_flow_are_left_out(self) -> None:
        inside = _WiredNode("Inside")
        elsewhere = _WiredNode("Elsewhere")
        connections = Connections()
        _wire(connections, elsewhere, inside)

        snapshot = take_snapshot(_pure_flow(inside), connections)  # type: ignore[arg-type]

        assert snapshot.nodes[0].incoming == frozenset()


class TestArrangeNewNodes:
    """After the agent works the agent's new nodes are arranged and every other node stays where it was."""

    @pytest.fixture
    def workflow(self, engine: Engine) -> Generator[WorkflowRuntime, None, None]:
        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
        engine.context_manager.push_workflow("agent_layout_wf")
        try:
            yield engine.current_workflow()
        finally:
            engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))

    @staticmethod
    def _create_flow(engine: Engine) -> None:
        result = engine.handle_request(CreateFlowRequest(parent_flow_name=None, flow_name=_AGENT_FLOW))
        assert isinstance(result, CreateFlowResultSuccess)
        assert result.flow_name == _AGENT_FLOW

    @staticmethod
    def _add_node(engine: Engine, workflow: WorkflowRuntime, name: str) -> None:
        node = _WiredNode(name, metadata={"size": {"width": 400, "height": 200}})
        engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW).add_node(node)
        engine.object_manager.add_object_by_name_in(workflow, name, node)
        workflow.nodes.name_to_parent_flow_name[name] = _AGENT_FLOW

    @staticmethod
    def _add_group(engine: Engine, workflow: WorkflowRuntime, name: str, members: list[str]) -> _LayoutGroup:
        flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
        group = _LayoutGroup(name, metadata={"size": {"width": 600, "height": 500}})
        flow.add_node(group)
        engine.object_manager.add_object_by_name_in(workflow, name, group)
        workflow.nodes.name_to_parent_flow_name[name] = _AGENT_FLOW
        group.add_nodes_to_group([flow.nodes[member] for member in members])
        return group

    @staticmethod
    def _connect(engine: Engine, source: str, target: str) -> None:
        result = engine.handle_request(
            CreateConnectionRequest(
                source_node_name=source,
                source_parameter_name="out",
                target_node_name=target,
                target_parameter_name="first",
            )
        )
        assert isinstance(result, CreateConnectionResultSuccess), result.result_details

    @staticmethod
    def _metadata(engine: Engine, workflow: WorkflowRuntime, names: list[str]) -> dict[str, dict]:
        flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
        return {name: copy.deepcopy(flow.nodes[name].metadata) for name in names}

    @staticmethod
    def _record_requests(monkeypatch: pytest.MonkeyPatch, workflow: WorkflowRuntime) -> list[RequestPayload]:
        sent: list[RequestPayload] = []
        original = workflow.ahandle_request

        async def recording(request: RequestPayload) -> Any:
            sent.append(request)
            return await original(request)

        monkeypatch.setattr(workflow, "ahandle_request", recording)
        return sent

    @pytest.mark.asyncio
    async def test_only_new_nodes_move(
        self, monkeypatch: pytest.MonkeyPatch, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        self._create_flow(engine)
        self._add_node(engine, workflow, "Placed_A")
        self._add_node(engine, workflow, "Placed_B")
        flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
        # Hand-placed where no layout would put them.
        flow.nodes["Placed_A"].metadata["position"] = {"x": -333.5, "y": 77.25}
        flow.nodes["Placed_B"].metadata["position"] = {"x": 1200.0, "y": -40.0}
        self._connect(engine, "Placed_A", "Placed_B")
        before = self._metadata(engine, workflow, ["Placed_A", "Placed_B"])
        layout = _begin(engine, workflow)

        self._add_node(engine, workflow, "New")
        self._connect(engine, "Placed_B", "New")
        sent = self._record_requests(monkeypatch, workflow)
        await layout.arrange_new_nodes()

        layouts = [request for request in sent if isinstance(request, AutoLayoutFlowRequest)]
        assert [(request.flow_name, request.node_names) for request in layouts] == [(_AGENT_FLOW, ["New"])]
        assert self._metadata(engine, workflow, ["Placed_A", "Placed_B"]) == before
        new_position = flow.nodes["New"].metadata["position"]
        # Beside what feeds it, not at the origin.
        assert new_position["x"] > before["Placed_B"]["position"]["x"]

    @pytest.mark.asyncio
    async def test_new_group_moves_as_one_box_and_its_members_stay_relative(
        self, monkeypatch: pytest.MonkeyPatch, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        self._create_flow(engine)
        self._add_node(engine, workflow, "Placed")
        flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
        flow.nodes["Placed"].metadata["position"] = {"x": 0.0, "y": 0.0}
        before = self._metadata(engine, workflow, ["Placed"])
        layout = _begin(engine, workflow)

        self._add_node(engine, workflow, "Member")
        flow.nodes["Member"].metadata["position"] = {"x": 3000.0, "y": 3000.0}
        group = self._add_group(engine, workflow, "Group", ["Member"])
        # On top of the existing node, where the agent left it.
        group.metadata["position"] = {"x": 10.0, "y": 10.0}
        sent = self._record_requests(monkeypatch, workflow)

        await layout.arrange_new_nodes()

        layouts = [(r.flow_name, r.node_names) for r in sent if isinstance(r, AutoLayoutFlowRequest)]
        assert layouts == [(_AGENT_FLOW, ["Member"]), (_AGENT_FLOW, ["Group"])]
        assert self._metadata(engine, workflow, ["Placed"]) == before
        # The member sits just inside the group's padding, relative to the group, and the group was fitted to it.
        assert flow.nodes["Member"].metadata["position"] == {
            "x": GROUP_PADDING_X,
            "y": GROUP_PADDING_Y + GROUP_HEADER_HEIGHT,
        }
        assert group.metadata["size"] == {
            "width": 400 + 2 * GROUP_PADDING_X,
            "height": 200 + 2 * GROUP_PADDING_Y + GROUP_HEADER_HEIGHT,
        }
        # The group moved as one box, clear of the existing node.
        group_box = PlacedBox(
            name="Group",
            x=group.metadata["position"]["x"],
            y=group.metadata["position"]["y"],
            width=group.metadata["size"]["width"],
            height=group.metadata["size"]["height"],
        )
        assert not group_box.overlaps(PlacedBox(name="Placed", x=0.0, y=0.0, width=400.0, height=200.0))

    @pytest.mark.asyncio
    async def test_existing_nodes_put_in_a_new_group_are_packed_inside_it(
        self, monkeypatch: pytest.MonkeyPatch, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        self._create_flow(engine)
        self._add_node(engine, workflow, "First")
        self._add_node(engine, workflow, "Second")
        flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
        # Spread out by the old whole-flow layout, with other nodes' columns between them.
        flow.nodes["First"].metadata["position"] = {"x": 0.0, "y": 0.0}
        flow.nodes["Second"].metadata["position"] = {"x": 5000.0, "y": 900.0}
        self._connect(engine, "First", "Second")
        layout = _begin(engine, workflow)

        group = self._add_group(engine, workflow, "Group", ["First", "Second"])
        sent = self._record_requests(monkeypatch, workflow)

        await layout.arrange_new_nodes()

        layouts = [(r.flow_name, r.node_names) for r in sent if isinstance(r, AutoLayoutFlowRequest)]
        assert layouts == [(_AGENT_FLOW, ["First", "Second"]), (_AGENT_FLOW, ["Group"])]
        first = flow.nodes["First"].metadata["position"]
        second = flow.nodes["Second"].metadata["position"]
        assert first == {"x": GROUP_PADDING_X, "y": GROUP_PADDING_Y + GROUP_HEADER_HEIGHT}
        # One gap to the right of what feeds it, on the same row; not 5000 px away.
        assert second["y"] == first["y"]
        assert second["x"] == first["x"] + 400 + 250  # AutoLayoutFlowRequest.layer_spacing default
        # The group was fitted to the packed members, not grown around their old spread.
        assert group.metadata["size"]["width"] == second["x"] + 400 + GROUP_PADDING_X

    @pytest.mark.asyncio
    async def test_new_node_in_an_existing_group_is_arranged_inside_it(
        self, monkeypatch: pytest.MonkeyPatch, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        inside_origin = {"x": GROUP_PADDING_X, "y": GROUP_PADDING_Y + GROUP_HEADER_HEIGHT}
        self._create_flow(engine)
        self._add_node(engine, workflow, "Old")
        flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
        flow.nodes["Old"].metadata["position"] = dict(inside_origin)
        group = self._add_group(engine, workflow, "Group", ["Old"])
        group_position = {"x": 1000.0, "y": 1000.0}
        group.metadata["position"] = dict(group_position)
        layout = _begin(engine, workflow)

        self._add_node(engine, workflow, "New")
        group.add_nodes_to_group([flow.nodes["New"]])
        self._connect(engine, "Old", "New")
        sent = self._record_requests(monkeypatch, workflow)

        await layout.arrange_new_nodes()

        layouts = [(r.flow_name, r.node_names) for r in sent if isinstance(r, AutoLayoutFlowRequest)]
        assert layouts == [(_AGENT_FLOW, ["New"])]
        assert flow.nodes["Old"].metadata["position"] == inside_origin
        assert group.metadata["position"] == group_position
        new_position = flow.nodes["New"].metadata["position"]
        # Relative to the group (not on the canvas), to the right of what feeds it.
        assert GROUP_PADDING_X + 400 < new_position["x"] < group_position["x"]
        # The group grew to hold it.
        assert group.metadata["size"]["width"] == new_position["x"] + 400 + GROUP_PADDING_X

    @pytest.mark.asyncio
    async def test_nothing_new_sends_no_layout(
        self, monkeypatch: pytest.MonkeyPatch, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        self._create_flow(engine)
        self._add_node(engine, workflow, "Placed_A")
        self._add_node(engine, workflow, "Placed_B")
        flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
        flow.nodes["Placed_A"].metadata["position"] = {"x": -333.5, "y": 77.25}
        flow.nodes["Placed_B"].metadata["position"] = {"x": -333.5, "y": 77.25}
        before = self._metadata(engine, workflow, ["Placed_A", "Placed_B"])
        sent = self._record_requests(monkeypatch, workflow)

        await _begin(engine, workflow).arrange_new_nodes()

        assert sent == []
        assert self._metadata(engine, workflow, ["Placed_A", "Placed_B"]) == before

    @pytest.mark.asyncio
    async def test_run_that_made_the_flow_arranges_all_its_nodes(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        layout = TurnLayout.begin(engine, workflow)
        assert layout is not None
        assert layout.start == FlowSnapshot(flow_name=None, nodes=())

        self._create_flow(engine)
        self._add_node(engine, workflow, "First")
        self._add_node(engine, workflow, "Second")
        self._connect(engine, "First", "Second")
        await layout.arrange_new_nodes()

        placed = self._metadata(engine, workflow, ["First", "Second"])
        assert placed["First"]["position"]["x"] < placed["Second"]["position"]["x"]

    @pytest.mark.asyncio
    async def test_gone_flow_is_not_swapped_for_the_current_one(
        self, monkeypatch: pytest.MonkeyPatch, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        self._create_flow(engine)
        self._add_node(engine, workflow, "Placed_A")
        sent = self._record_requests(monkeypatch, workflow)

        await TurnLayout(engine, workflow, FlowSnapshot(flow_name="deleted_flow", nodes=())).arrange_new_nodes()

        assert sent == []
        assert "position" not in self._metadata(engine, workflow, ["Placed_A"])["Placed_A"]

    def test_no_workflow_is_skipped(self, engine: Engine) -> None:
        assert TurnLayout.begin(engine, None) is None
