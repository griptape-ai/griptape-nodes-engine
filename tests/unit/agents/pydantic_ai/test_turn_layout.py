"""Tests for the chat agent's turn layout: snapshots by identity, and arranging the nodes a turn adds."""

from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, NamedTuple

import pytest
from pydantic_ai.toolsets import AbstractToolset

from griptape_nodes.agents.pydantic_ai.turn_layout import (
    ArrangeAfterCallsToolset,
    Endpoint,
    FlowSnapshot,
    NodeState,
    Replacement,
    TurnLayout,
    created_nodes,
    describe_layout_problems,
    match_replacements,
    old_spot_box,
    old_spot_is_clear,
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
    AutoLayoutFlowResultFailure,
    CreateFlowRequest,
    CreateFlowResultSuccess,
)
from griptape_nodes.retained_mode.events.node_events import (
    DeleteNodeRequest,
    DeleteNodeResultSuccess,
    SetNodeMetadataRequest,
)
from griptape_nodes.retained_mode.events.object_events import (
    ClearAllObjectStateRequest,
    RenameObjectRequest,
    RenameObjectResultSuccess,
)
from griptape_nodes.retained_mode.managers.flow_layout import (
    GROUP_HEADER_HEIGHT,
    GROUP_PADDING_X,
    GROUP_PADDING_Y,
    BoxSize,
    CanvasPoint,
    PlacedBox,
)
from griptape_nodes.retained_mode.runtime.binding import bound_workflow

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from pydantic_ai import RunContext
    from pydantic_ai.toolsets import ToolsetTool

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

    def process(self) -> None:
        pass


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


class _OtherNode(DataNode):
    """A different node type with differently named ports, to stand in for a replacement of another kind."""

    def __init__(self, name: str, metadata: dict | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            Parameter(name="first", type="str", default_value="", tooltip="", allowed_modes={ParameterMode.INPUT})
        )
        self.add_parameter(
            Parameter(name="out", type="str", default_value="", tooltip="", allowed_modes={ParameterMode.OUTPUT})
        )
        self.add_parameter(
            Parameter(name="extra", type="str", default_value="", tooltip="", allowed_modes={ParameterMode.INPUT})
        )

    def process(self) -> None:
        pass


class _TallNode(_WiredNode):
    """A node with so many parameters that its estimated height is the cap, taller than it will draw."""

    def __init__(self, name: str, metadata: dict | None = None) -> None:
        super().__init__(name, metadata)
        for index in range(30):
            self.add_parameter(Parameter(name=f"setting_{index}", type="str", default_value="", tooltip=""))


def _sized(node_type: type[DataNode], name: str, x: float, y: float, height: float = 200) -> DataNode:
    return node_type(name, metadata={"position": {"x": x, "y": y}, "size": {"width": 400, "height": height}})


def _swap(flow_nodes: list[DataNode], wires: list[tuple[DataNode, DataNode]]) -> FlowSnapshot:
    connections = Connections()
    for source, target in wires:
        _wire(connections, source, target)
    return take_snapshot(_pure_flow(*flow_nodes), connections)  # type: ignore[arg-type]


class TestMatchReplacements:
    """A created node that took over a deleted node's wires is its replacement, paired by wires, not order."""

    def test_same_name_recreate_replaces_the_original(self) -> None:
        feeder = _sized(_WiredNode, "Feeder", 0, 0)
        original = _sized(_WiredNode, "Swapped", 650, 0)
        sink = _sized(_WiredNode, "Sink", 1300, 0)
        before = _swap([feeder, original, sink], [(feeder, original), (original, sink)])
        recreated = _WiredNode("Swapped")
        after = _swap([feeder, recreated, sink], [(feeder, recreated), (recreated, sink)])

        pairs = match_replacements(removed_nodes(before, after), created_nodes(before, after), after)

        assert [(pair.removed.node, pair.created.node) for pair in pairs] == [(original, recreated)]

    def test_node_of_another_type_replaces_the_one_it_took_wires_from(self) -> None:
        feeder = _sized(_WiredNode, "Feeder", 0, 0)
        old = _sized(_WiredNode, "Old", 650, 0)
        sink = _sized(_WiredNode, "Sink", 1300, 0)
        before = _swap([feeder, old, sink], [(feeder, old), (old, sink)])
        new = _OtherNode("New")
        after = _swap([feeder, new, sink], [(feeder, new), (new, sink)])

        pairs = match_replacements(removed_nodes(before, after), created_nodes(before, after), after)

        assert [(pair.removed.node, pair.created.node) for pair in pairs] == [(old, new)]

    def test_two_swaps_pair_by_wires_not_by_order(self) -> None:
        feeder_a = _sized(_WiredNode, "Feeder_A", 0, 0)
        feeder_b = _sized(_WiredNode, "Feeder_B", 0, 400)
        old_a = _sized(_WiredNode, "Old_A", 650, 0)
        old_b = _sized(_WiredNode, "Old_B", 650, 400)
        before = _swap([feeder_a, feeder_b, old_a, old_b], [(feeder_a, old_a), (feeder_b, old_b)])
        # Created in the opposite order to the deletes: the first new node takes B's wire.
        takes_b = _OtherNode("Takes_B")
        takes_a = _OtherNode("Takes_A")
        after = _swap([feeder_a, feeder_b, takes_b, takes_a], [(feeder_b, takes_b), (feeder_a, takes_a)])

        pairs = match_replacements(removed_nodes(before, after), created_nodes(before, after), after)

        assert {(pair.removed.node.name, pair.created.node.name) for pair in pairs} == {
            ("Old_A", "Takes_A"),
            ("Old_B", "Takes_B"),
        }

    def test_more_shared_wires_win(self) -> None:
        feeder = _sized(_WiredNode, "Feeder", 0, 0)
        sink = _sized(_WiredNode, "Sink", 1300, 0)
        old = _sized(_WiredNode, "Old", 650, 0)
        before = _swap([feeder, old, sink], [(feeder, old), (old, sink)])
        # Both read from the feeder; only one also feeds the sink, as the old node did.
        partial = _OtherNode("A_Partial")
        full = _OtherNode("Z_Full")
        after = _swap([feeder, partial, full, sink], [(feeder, partial), (feeder, full), (full, sink)])

        pairs = match_replacements(removed_nodes(before, after), created_nodes(before, after), after)

        assert [(pair.removed.node, pair.created.node) for pair in pairs] == [(old, full)]

    def test_new_node_without_shared_wires_replaces_nothing(self) -> None:
        feeder = _sized(_WiredNode, "Feeder", 0, 0)
        old = _sized(_WiredNode, "Old", 650, 0)
        other = _sized(_WiredNode, "Other", 0, 400)
        before = _swap([feeder, old, other], [(feeder, old)])
        new = _OtherNode("New")
        after = _swap([feeder, other, new], [(other, new)])

        assert match_replacements(removed_nodes(before, after), created_nodes(before, after), after) == []

    def test_node_in_another_group_replaces_nothing(self) -> None:
        feeder = _sized(_WiredNode, "Feeder", 0, 0)
        old = _sized(_WiredNode, "Old", 650, 0)
        before = _swap([feeder, old], [(feeder, old)])
        new = _OtherNode("New")
        group = _LayoutGroup("Group")
        group.add_nodes_to_group([new])
        after = _swap([feeder, group], [(feeder, new)])  # type: ignore[list-item]

        assert match_replacements(removed_nodes(before, after), created_nodes(before, after), after) == []


class _ActionToolset(AbstractToolset[Any]):
    """Stands in for the engine's tools: every call runs `action` and returns what it returns."""

    def __init__(self, action: Callable[[], Any]) -> None:
        self._action = action

    @property
    def id(self) -> str | None:
        return "fake"

    async def get_tools(self, ctx: RunContext[Any]) -> dict[str, ToolsetTool[Any]]:  # noqa: ARG002
        return {}

    async def call_tool(
        self,
        name: str,  # noqa: ARG002
        tool_args: dict[str, Any],  # noqa: ARG002
        ctx: RunContext[Any],  # noqa: ARG002
        tool: ToolsetTool[Any],  # noqa: ARG002
    ) -> Any:
        return self._action()


class TestDescribeLayoutProblems:
    def test_names_a_few_nodes_and_counts_the_rest(self) -> None:
        names = [f"Node_{index}" for index in range(7)]

        note = describe_layout_problems(names)

        assert "Node_0, Node_1, Node_2, Node_3, Node_4 and 2 more" in note
        assert "Node_5" not in note


class _Swapped(NamedTuple):
    pair: Replacement
    after: FlowSnapshot
    created: list[NodeState]


class TestOldSpotIsClear:
    """A replacement keeps the old spot only when it covers no neighbour there."""

    @staticmethod
    def _replacement(new_height: float) -> _Swapped:
        feeder = _sized(_WiredNode, "Feeder", 0, 0)
        old = _sized(_WiredNode, "Old", 650, 0)
        below = _sized(_WiredNode, "Below", 650, 300)
        before = _swap([feeder, old, below], [(feeder, old)])
        new = _OtherNode("New", metadata={"size": {"width": 400, "height": new_height}})
        after = _swap([feeder, new, below], [(feeder, new)])
        created = created_nodes(before, after)
        [pair] = match_replacements(removed_nodes(before, after), created, after)
        return _Swapped(pair=pair, after=after, created=created)

    def test_same_size_fits(self) -> None:
        swapped = self._replacement(200)

        assert old_spot_box(swapped.pair) == PlacedBox(name="New", x=650, y=0, width=400, height=200)
        assert old_spot_is_clear(swapped.pair, swapped.after, swapped.created)

    def test_taller_replacement_that_covers_the_node_below_does_not_fit(self) -> None:
        swapped = self._replacement(500)

        assert not old_spot_is_clear(swapped.pair, swapped.after, swapped.created)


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

    def _chain_with_middle(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        """Feeder -> Middle -> Sink in a row, with Below under Middle, all hand-placed."""
        self._create_flow(engine)
        for name in ("Feeder", "Middle", "Sink", "Below"):
            self._add_node(engine, workflow, name)
        flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
        flow.nodes["Feeder"].metadata["position"] = {"x": 0.0, "y": 0.0}
        flow.nodes["Middle"].metadata["position"] = {"x": 650.0, "y": 0.0}
        flow.nodes["Sink"].metadata["position"] = {"x": 1300.0, "y": 0.0}
        flow.nodes["Below"].metadata["position"] = {"x": 650.0, "y": 300.0}
        self._connect(engine, "Feeder", "Middle")
        self._connect(engine, "Middle", "Sink")

    def _replace_middle(self, engine: Engine, workflow: WorkflowRuntime, new_name: str) -> None:
        result = engine.handle_request(DeleteNodeRequest(node_name="Middle"))
        assert isinstance(result, DeleteNodeResultSuccess), result.result_details
        self._add_node(engine, workflow, new_name)
        self._connect(engine, "Feeder", new_name)
        self._connect(engine, new_name, "Sink")

    @pytest.mark.asyncio
    async def test_replacement_takes_the_deleted_nodes_spot(
        self, monkeypatch: pytest.MonkeyPatch, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        self._chain_with_middle(engine, workflow)
        layout = _begin(engine, workflow)
        self._replace_middle(engine, workflow, "Replacement")
        sent = self._record_requests(monkeypatch, workflow)

        await layout.arrange_new_nodes()

        flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
        assert flow.nodes["Replacement"].metadata["position"] == {"x": 650.0, "y": 0.0}
        assert not [r for r in sent if isinstance(r, AutoLayoutFlowRequest)]

    @pytest.mark.asyncio
    async def test_node_recreated_under_the_same_name_keeps_the_spot(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        self._chain_with_middle(engine, workflow)
        layout = _begin(engine, workflow)
        self._replace_middle(engine, workflow, "Middle")
        flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
        # Where a fresh node starts, not where the old one was.
        flow.nodes["Middle"].metadata["position"] = {"x": 0.0, "y": 0.0}

        await layout.arrange_new_nodes()

        assert flow.nodes["Middle"].metadata["position"] == {"x": 650.0, "y": 0.0}

    @pytest.mark.asyncio
    async def test_taller_replacement_that_would_cover_a_neighbour_goes_to_the_nearest_clear_spot(
        self, monkeypatch: pytest.MonkeyPatch, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        self._chain_with_middle(engine, workflow)
        layout = _begin(engine, workflow)
        self._replace_middle(engine, workflow, "Middle")
        flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
        flow.nodes["Middle"].metadata["size"] = {"width": 400, "height": 500}
        before = self._metadata(engine, workflow, ["Feeder", "Sink", "Below"])
        sent = self._record_requests(monkeypatch, workflow)

        await layout.arrange_new_nodes()

        assert not [r for r in sent if isinstance(r, AutoLayoutFlowRequest)]
        assert self._metadata(engine, workflow, ["Feeder", "Sink", "Below"]) == before
        # Straight up, just clear of the node below with the replacement clearance kept.
        assert flow.nodes["Middle"].metadata["position"] == {"x": 650.0, "y": -224.0}
        assert layout.layout_problems_note() is None

    @pytest.mark.asyncio
    async def test_replacement_in_a_group_keeps_its_spot_in_the_group(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        self._create_flow(engine)
        for name in ("Feeder", "Old"):
            self._add_node(engine, workflow, name)
        flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
        flow.nodes["Feeder"].metadata["position"] = {"x": 0.0, "y": 0.0}
        flow.nodes["Old"].metadata["position"] = {"x": 900.0, "y": 300.0}
        self._connect(engine, "Feeder", "Old")
        group = self._add_group(engine, workflow, "Group", ["Old"])
        group.metadata["position"] = {"x": 800.0, "y": 200.0}
        old_relative = dict(flow.nodes["Old"].metadata["position"])
        layout = _begin(engine, workflow)

        result = engine.handle_request(DeleteNodeRequest(node_name="Old"))
        assert isinstance(result, DeleteNodeResultSuccess), result.result_details
        self._add_node(engine, workflow, "New")
        group.add_nodes_to_group([flow.nodes["New"]])
        self._connect(engine, "Feeder", "New")

        await layout.arrange_new_nodes()

        assert flow.nodes["New"].metadata["position"] == old_relative
        assert group.metadata["position"] == {"x": 800.0, "y": 200.0}

    @pytest.mark.asyncio
    async def test_nodes_are_arranged_after_the_call_that_made_them(
        self, monkeypatch: pytest.MonkeyPatch, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        self._create_flow(engine)
        self._add_node(engine, workflow, "Placed")
        flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
        flow.nodes["Placed"].metadata["position"] = {"x": 0.0, "y": 0.0}
        layout = _begin(engine, workflow)
        sent = self._record_requests(monkeypatch, workflow)

        def build() -> str:
            self._add_node(engine, workflow, "New")
            self._connect(engine, "Placed", "New")
            return "built"

        toolset = ArrangeAfterCallsToolset(wrapped=_ActionToolset(build), turn_layout=layout)
        result = await toolset.call_tool("build", {}, None, None)  # type: ignore[arg-type]

        assert result == "built"
        layouts = [(r.flow_name, r.node_names) for r in sent if isinstance(r, AutoLayoutFlowRequest)]
        assert layouts == [(_AGENT_FLOW, ["New"])]
        assert flow.nodes["New"].metadata["position"]["x"] > 0.0

        # The next call adds nothing, so nothing is arranged again, and the turn-end pass has nothing left.
        sent.clear()
        reader = ArrangeAfterCallsToolset(wrapped=_ActionToolset(lambda: "read"), turn_layout=layout)
        await reader.call_tool("read", {}, None, None)  # type: ignore[arg-type]
        await layout.arrange_new_nodes()
        assert sent == []

    @pytest.mark.asyncio
    async def test_call_that_fails_still_has_its_nodes_arranged(
        self, monkeypatch: pytest.MonkeyPatch, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        self._create_flow(engine)
        layout = _begin(engine, workflow)
        sent = self._record_requests(monkeypatch, workflow)

        def half_build() -> str:
            self._add_node(engine, workflow, "Made")
            msg = "the second create failed"
            raise ValueError(msg)

        toolset = ArrangeAfterCallsToolset(wrapped=_ActionToolset(half_build), turn_layout=layout)
        with pytest.raises(ValueError, match="the second create failed"):
            await toolset.call_tool("build", {}, None, None)  # type: ignore[arg-type]

        layouts = [(r.flow_name, r.node_names) for r in sent if isinstance(r, AutoLayoutFlowRequest)]
        assert layouts == [(_AGENT_FLOW, ["Made"])]

    @pytest.mark.asyncio
    async def test_replacement_made_in_a_later_call_still_takes_the_spot(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        self._chain_with_middle(engine, workflow)
        layout = _begin(engine, workflow)
        result = engine.handle_request(DeleteNodeRequest(node_name="Middle"))
        assert isinstance(result, DeleteNodeResultSuccess), result.result_details
        await layout.arrange_new_nodes()

        self._add_node(engine, workflow, "Replacement")
        self._connect(engine, "Feeder", "Replacement")
        self._connect(engine, "Replacement", "Sink")
        await layout.arrange_new_nodes()

        flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
        assert flow.nodes["Replacement"].metadata["position"] == {"x": 650.0, "y": 0.0}

    @pytest.mark.asyncio
    async def test_failed_layout_is_tried_again_on_the_next_pass(
        self, monkeypatch: pytest.MonkeyPatch, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        self._create_flow(engine)
        layout = _begin(engine, workflow)
        self._add_node(engine, workflow, "New")
        sent = self._record_requests(monkeypatch, workflow)
        recording = workflow.ahandle_request
        failures = [AutoLayoutFlowResultFailure(result_details="not now")]

        async def fail_once(request: RequestPayload) -> Any:
            if isinstance(request, AutoLayoutFlowRequest) and failures:
                sent.append(request)
                return failures.pop()
            return await recording(request)

        monkeypatch.setattr(workflow, "ahandle_request", fail_once)

        await layout.arrange_new_nodes()
        await layout.arrange_new_nodes()

        layouts = [(r.flow_name, r.node_names) for r in sent if isinstance(r, AutoLayoutFlowRequest)]
        assert layouts == [(_AGENT_FLOW, ["New"]), (_AGENT_FLOW, ["New"])]

    def test_note_names_new_nodes_that_overlap_others(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        self._create_flow(engine)
        self._add_node(engine, workflow, "Placed")
        self._add_node(engine, workflow, "Also_Placed")
        flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
        # The user's own overlap is not the agent's to report.
        flow.nodes["Placed"].metadata["position"] = {"x": 0.0, "y": 0.0}
        flow.nodes["Also_Placed"].metadata["position"] = {"x": 10.0, "y": 10.0}
        layout = _begin(engine, workflow)
        assert layout.layout_problems_note() is None

        self._add_node(engine, workflow, "New")
        flow.nodes["New"].metadata["position"] = {"x": 2000.0, "y": 0.0}
        assert layout.layout_problems_note() is None

        flow.nodes["New"].metadata["position"] = {"x": 100.0, "y": 100.0}
        note = layout.layout_problems_note()
        assert note is not None
        assert "(New)" in note
        assert "Placed" not in note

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
    async def test_renamed_flow_still_arranges_its_new_nodes(
        self, monkeypatch: pytest.MonkeyPatch, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        self._create_flow(engine)
        self._add_node(engine, workflow, "Placed")
        layout = TurnLayout.begin(engine, workflow)
        assert layout is not None

        self._add_node(engine, workflow, "New")
        self._rename(engine, _AGENT_FLOW, "renamed_flow")
        sent = self._record_requests(monkeypatch, workflow)
        await layout.arrange_new_nodes()

        layouts = [request for request in sent if isinstance(request, AutoLayoutFlowRequest)]
        assert [(request.flow_name, request.node_names) for request in layouts] == [("renamed_flow", ["New"])]
        # The fixture's cleanup looks the flow up by its first name, so put it back.
        self._rename(engine, "renamed_flow", _AGENT_FLOW)

    @staticmethod
    def _rename(engine: Engine, old_name: str, new_name: str) -> None:
        result = engine.handle_request(
            RenameObjectRequest(object_name=old_name, requested_name=new_name, allow_next_closest_name_available=False)
        )
        assert isinstance(result, RenameObjectResultSuccess), result.result_details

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

    def _hand_place(self, engine: Engine, workflow: WorkflowRuntime, boxes: dict[str, tuple[float, ...]]) -> None:
        """Add a node per entry, placed and sized by hand: name -> (x, y, width, height)."""
        flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
        for name, (x, y, width, height) in boxes.items():
            self._add_node(engine, workflow, name)
            flow.nodes[name].metadata["position"] = {"x": x, "y": y}
            flow.nodes[name].metadata["size"] = {"width": width, "height": height}

    @pytest.mark.asyncio
    async def test_new_nodes_that_overlap_once_measured_are_arranged_again_at_turn_end(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        self._create_flow(engine)
        self._hand_place(engine, workflow, {"Feeder": (0.0, 0.0, 400, 200), "Other": (650.0, 400.0, 400, 200)})
        before = self._metadata(engine, workflow, ["Feeder", "Other"])
        layout = _begin(engine, workflow)
        self._add_node(engine, workflow, "Upscale")
        self._add_node(engine, workflow, "Save")
        self._connect(engine, "Feeder", "Upscale")
        self._connect(engine, "Upscale", "Save")
        await layout.arrange_new_nodes()
        assert layout.layout_problems_note() is None

        # The editor measures the new node much taller than the estimate it was placed by.
        flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
        flow.nodes["Upscale"].metadata["size"] = {"width": 400, "height": 1400}
        assert layout.layout_problems_note() is not None

        await layout.rearrange_new_nodes_with_problems()

        assert layout.layout_problems_note() is None
        assert self._metadata(engine, workflow, ["Feeder", "Other"]) == before

    @pytest.mark.asyncio
    async def test_replacement_that_does_not_fit_stays_near_the_old_spot(
        self, monkeypatch: pytest.MonkeyPatch, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        # A hand layout read top to bottom, with less than the placement clearance around the old node.
        self._create_flow(engine)
        self._hand_place(
            engine,
            workflow,
            {
                "Prompt": (989.0, 2640.0, 600, 708),
                "Visual": (1013.0, 3577.0, 600, 652),
                "Output": (1720.0, 3602.0, 600, 348),
                "Describer": (977.0, 4439.0, 600, 624),
                "Brief": (1003.0, 5303.0, 600, 500),
            },
        )
        self._connect(engine, "Prompt", "Visual")
        self._connect(engine, "Visual", "Output")
        self._connect(engine, "Visual", "Describer")
        self._connect(engine, "Describer", "Brief")
        fixed = ["Prompt", "Output", "Describer", "Brief"]
        before = self._metadata(engine, workflow, fixed)
        layout = _begin(engine, workflow)

        # Replaced in one go by a taller node under the same name, with the same wires.
        result = engine.handle_request(DeleteNodeRequest(node_name="Visual"))
        assert isinstance(result, DeleteNodeResultSuccess), result.result_details
        self._add_node(engine, workflow, "Visual")
        flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
        flow.nodes["Visual"].metadata["size"] = {"width": 600, "height": 988}
        self._connect(engine, "Prompt", "Visual")
        self._connect(engine, "Visual", "Output")
        self._connect(engine, "Visual", "Describer")
        sent = self._record_requests(monkeypatch, workflow)

        await layout.arrange_new_nodes()

        assert not [r for r in sent if isinstance(r, AutoLayoutFlowRequest)]
        assert self._metadata(engine, workflow, fixed) == before
        # Up into the gap below its feeder, 24 px clear of the node below: 150 px, not across the canvas.
        assert flow.nodes["Visual"].metadata["position"] == {"x": 1013.0, "y": 3427.0}
        assert layout.layout_problems_note() is None

    @pytest.mark.asyncio
    async def test_nodes_wired_in_a_later_call_are_arranged_again(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        self._create_flow(engine)
        self._hand_place(
            engine,
            workflow,
            {"Feeder": (0.0, 0.0, 400, 200), "Old": (650.0, 0.0, 400, 200), "Sink": (1950.0, 0.0, 400, 200)},
        )
        self._connect(engine, "Feeder", "Old")
        self._connect(engine, "Old", "Sink")
        before = self._metadata(engine, workflow, ["Feeder", "Sink"])
        layout = _begin(engine, workflow)

        # First call: two nodes with no wires, and the old node deleted.
        self._add_node(engine, workflow, "Summary")
        self._add_node(engine, workflow, "Tried")
        result = engine.handle_request(DeleteNodeRequest(node_name="Old"))
        assert isinstance(result, DeleteNodeResultSuccess), result.result_details
        await layout.arrange_new_nodes()
        # Second call: one of them swapped for another node, still with no wires.
        result = engine.handle_request(DeleteNodeRequest(node_name="Tried"))
        assert isinstance(result, DeleteNodeResultSuccess), result.result_details
        self._add_node(engine, workflow, "List")
        await layout.arrange_new_nodes()
        # Third call: everything wired, nothing created.
        self._connect(engine, "Feeder", "List")
        self._connect(engine, "List", "Summary")
        self._connect(engine, "Summary", "Sink")
        await layout.arrange_new_nodes()

        flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
        assert self._metadata(engine, workflow, ["Feeder", "Sink"]) == before
        # List took over the old node's feeder and its spot; Summary sits between it and the sink.
        assert flow.nodes["List"].metadata["position"] == {"x": 650.0, "y": 0.0}
        summary = flow.nodes["Summary"].metadata["position"]
        assert 650.0 + 400 < summary["x"] < 1950.0 - 400
        assert summary["y"] == 0.0

    @pytest.mark.asyncio
    async def test_node_moved_before_it_was_wired_stays_put(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        self._create_flow(engine)
        self._hand_place(engine, workflow, {"Feeder": (0.0, 0.0, 400, 200)})
        layout = _begin(engine, workflow)
        self._add_node(engine, workflow, "New")
        await layout.arrange_new_nodes()

        flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
        flow.nodes["New"].metadata["position"] = {"x": -900.0, "y": 1234.0}
        self._connect(engine, "Feeder", "New")
        await layout.arrange_new_nodes()

        assert flow.nodes["New"].metadata["position"] == {"x": -900.0, "y": 1234.0}

    @staticmethod
    def _signal_after(
        monkeypatch: pytest.MonkeyPatch, workflow: WorkflowRuntime, matches: Callable[[RequestPayload], bool]
    ) -> asyncio.Event:
        """An event set once a request `matches` accepts has been handled."""
        handled = asyncio.Event()
        original = workflow.ahandle_request

        async def signalling(request: RequestPayload) -> Any:
            result = await original(request)
            if matches(request):
                handled.set()
            return result

        monkeypatch.setattr(workflow, "ahandle_request", signalling)
        return handled

    @pytest.mark.asyncio
    async def test_size_measured_after_the_turn_rearranges_the_node_it_makes_overlap(
        self, monkeypatch: pytest.MonkeyPatch, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        # A live engine loop, so post-dispatch hooks run as they do in the app.
        engine.event_manager.initialize_queue(asyncio.Queue())
        self._create_flow(engine)
        self._hand_place(engine, workflow, {"Feeder": (0.0, 0.0, 400, 200), "Other": (650.0, 400.0, 400, 200)})
        before = self._metadata(engine, workflow, ["Feeder", "Other"])
        layout = _begin(engine, workflow)
        layout.start_listening()
        try:
            self._add_node(engine, workflow, "Upscale")
            self._add_node(engine, workflow, "Save")
            flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
            # Not drawn yet, so placed by an estimated size.
            flow.nodes["Upscale"].metadata.pop("size")
            flow.nodes["Save"].metadata.pop("size")
            self._connect(engine, "Feeder", "Upscale")
            self._connect(engine, "Upscale", "Save")
            await layout.arrange_new_nodes()
            layout.end_turn()
            await layout.arrange_new_nodes()
            await layout.rearrange_new_nodes_with_problems()
            assert layout.layout_problems_note() is None
            placed = dict(flow.nodes["Upscale"].metadata["position"])
            arranged = self._signal_after(
                monkeypatch, workflow, lambda request: isinstance(request, AutoLayoutFlowRequest)
            )

            # The editor's first measurement arrives after the turn: much taller than the estimate.
            await workflow.ahandle_request(
                SetNodeMetadataRequest(
                    node_name="Upscale", metadata={"position": placed, "size": {"width": 600, "height": 1400}}
                )
            )
            await asyncio.wait_for(arranged.wait(), 5)

            assert layout.layout_problems_note() is None
            assert self._metadata(engine, workflow, ["Feeder", "Other"]) == before
        finally:
            layout.stop_listening()

    @pytest.mark.asyncio
    async def test_size_write_with_the_position_from_before_the_move_keeps_the_engines_position(
        self, monkeypatch: pytest.MonkeyPatch, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        engine.event_manager.initialize_queue(asyncio.Queue())
        self._create_flow(engine)
        self._hand_place(engine, workflow, {"Feeder": (0.0, 0.0, 400, 200)})
        layout = _begin(engine, workflow)
        layout.start_listening()
        try:
            self._add_node(engine, workflow, "New")
            flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
            flow.nodes["New"].metadata.pop("size")
            flow.nodes["New"].metadata["position"] = {"x": 0.0, "y": 0.0}
            self._connect(engine, "Feeder", "New")
            await layout.arrange_new_nodes()
            placed = dict(flow.nodes["New"].metadata["position"])
            assert placed != {"x": 0.0, "y": 0.0}
            restored = self._signal_after(
                monkeypatch,
                workflow,
                lambda request: isinstance(request, SetNodeMetadataRequest) and "size" not in request.metadata,
            )

            # The editor measured the node before the engine's move reached it, and sends where it drew it.
            await workflow.ahandle_request(
                SetNodeMetadataRequest(
                    node_name="New", metadata={"position": {"x": 0.0, "y": 0.0}, "size": {"width": 600, "height": 200}}
                )
            )
            await asyncio.wait_for(restored.wait(), 5)

            assert flow.nodes["New"].metadata["position"] == placed
            assert flow.nodes["New"].metadata["size"] == {"width": 600, "height": 200}
        finally:
            layout.stop_listening()

    @pytest.mark.asyncio
    async def test_replacement_placed_by_an_estimate_moves_back_near_the_old_spot_once_measured(
        self, monkeypatch: pytest.MonkeyPatch, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        engine.event_manager.initialize_queue(asyncio.Queue())
        self._create_flow(engine)
        self._hand_place(
            engine,
            workflow,
            {
                "Prompt": (989.0, 2640.0, 600, 708),
                "Visual": (1013.0, 3577.0, 600, 652),
                "Output": (1720.0, 3602.0, 600, 348),
                "Describer": (977.0, 4439.0, 600, 624),
                "Brief": (1003.0, 5303.0, 600, 500),
            },
        )
        self._connect(engine, "Prompt", "Visual")
        self._connect(engine, "Visual", "Output")
        self._connect(engine, "Visual", "Describer")
        self._connect(engine, "Describer", "Brief")
        layout = _begin(engine, workflow)
        layout.start_listening()
        try:
            result = engine.handle_request(DeleteNodeRequest(node_name="Visual"))
            assert isinstance(result, DeleteNodeResultSuccess), result.result_details
            # Not drawn yet: estimated taller than the 1091 px gap between Prompt and Describer.
            tall = _TallNode("Visual")
            flow = engine.flow_manager.get_flow_by_name_in(workflow, _AGENT_FLOW)
            flow.add_node(tall)
            engine.object_manager.add_object_by_name_in(workflow, "Visual", tall)
            workflow.nodes.name_to_parent_flow_name["Visual"] = _AGENT_FLOW
            self._connect(engine, "Prompt", "Visual")
            self._connect(engine, "Visual", "Output")
            self._connect(engine, "Visual", "Describer")
            await layout.arrange_new_nodes()
            placed = dict(tall.metadata["position"])
            # Beside the node below, since the estimate fits nowhere in its column.
            assert placed == {"x": 377.0, "y": 3577.0}
            moved = self._signal_after(
                monkeypatch,
                workflow,
                lambda request: isinstance(request, SetNodeMetadataRequest) and "size" not in request.metadata,
            )

            # The editor measures it at 1076, which fits in the column without covering a neighbour.
            await workflow.ahandle_request(
                SetNodeMetadataRequest(
                    node_name="Visual", metadata={"position": placed, "size": {"width": 600, "height": 1076}}
                )
            )
            await asyncio.wait_for(moved.wait(), 5)

            # Back in its column, flush against the node below: 214 px from the old spot.
            assert tall.metadata["position"] == {"x": 1013.0, "y": 3363.0}
            assert layout.layout_problems_note() is None
        finally:
            layout.stop_listening()

    def test_no_workflow_is_skipped(self, engine: Engine) -> None:
        assert TurnLayout.begin(engine, None) is None


class TestSizeWritesFromOtherWorkflows:
    @pytest.fixture
    def workflow(self, engine: Engine) -> Generator[WorkflowRuntime, None, None]:
        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
        engine.context_manager.push_workflow("agent_layout_hook_wf")
        try:
            yield engine.current_workflow()
        finally:
            engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))

    @pytest.mark.asyncio
    async def test_only_this_turns_workflow_counts(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        layout = _begin(engine, workflow)
        queued: list[tuple[Any, ...]] = []
        layout._loop = SimpleNamespace(is_closed=lambda: False, call_soon_threadsafe=lambda *args: queued.append(args))  # type: ignore[assignment]
        request = SetNodeMetadataRequest(node_name="Agent", metadata={"size": {"width": 300, "height": 200}})
        result = SimpleNamespace(failed=lambda: False)

        token = bound_workflow.set(object())  # type: ignore[arg-type]
        try:
            await layout._on_set_node_metadata(request, result)  # type: ignore[arg-type]
        finally:
            bound_workflow.reset(token)
        assert queued == []

        token = bound_workflow.set(workflow)
        try:
            await layout._on_set_node_metadata(request, result)  # type: ignore[arg-type]
        finally:
            bound_workflow.reset(token)
        assert len(queued) == 1
