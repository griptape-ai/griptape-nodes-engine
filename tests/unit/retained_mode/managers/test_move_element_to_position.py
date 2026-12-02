"""Moving a parameter or group to a new position on a node through MoveElementToPositionRequest.

The editor reorders a node's parameters, such as the ones added to Start Flow, by asking the
engine to move one. The parameter has to keep its connections and value, or reordering costs the
artist the wiring they built.
"""

import pytest

from griptape_nodes.exe_types.core_types import Parameter, ParameterGroup, ParameterList, ParameterMode
from griptape_nodes.exe_types.node_types import BaseNode, ErrorProxyNode
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.base_events import ExecutionGriptapeNodeEvent, ResultPayload
from griptape_nodes.retained_mode.events.connection_events import (
    CreateConnectionRequest,
    CreateConnectionResultSuccess,
)
from griptape_nodes.retained_mode.events.flow_events import CreateFlowRequest, CreateFlowResultSuccess
from griptape_nodes.retained_mode.events.parameter_events import (
    AddParameterToNodeRequest,
    AddParameterToNodeResultSuccess,
    AlterElementEvent,
    MoveElementToPositionRequest,
    MoveElementToPositionResultFailure,
    MoveElementToPositionResultSuccess,
    RemoveElementEvent,
)


class _Node(BaseNode):
    def __init__(self, name: str) -> None:
        super().__init__(name=name)
        for parameter_name in ("a", "b", "c"):
            self.add_parameter(
                Parameter(
                    name=parameter_name,
                    type="str",
                    tooltip="",
                    allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY, ParameterMode.OUTPUT},
                )
            )
        with ParameterGroup(name="settings") as group:
            Parameter(name="x", type="str", tooltip="", allowed_modes={ParameterMode.PROPERTY})
            Parameter(name="y", type="str", tooltip="", allowed_modes={ParameterMode.PROPERTY})
        self.add_node_element(group)
        self.add_parameter(
            ParameterList(name="items", input_types=["str"], tooltip="", allowed_modes={ParameterMode.INPUT})
        )

    def process(self) -> None:
        return None


@pytest.fixture
def flow_name(engine: Engine) -> str:
    """A flow to hang the nodes off, inside an active workflow."""
    engine.context_manager.push_workflow("wf")
    result = engine.handle_request(CreateFlowRequest(parent_flow_name=None))
    assert isinstance(result, CreateFlowResultSuccess)
    return result.flow_name


def _add[NodeT: BaseNode](engine: Engine, node: NodeT, flow_name: str) -> NodeT:
    """Register a hand-built node the way CreateNodeRequest does, with no library to create it from."""
    engine.flow_manager.get_flow_by_name(flow_name).add_node(node)
    engine.object_manager.add_object_by_name_in(engine.current_workflow(), node.name, node)
    engine.current_workflow().nodes.name_to_parent_flow_name[node.name] = flow_name
    return node


def _move(
    engine: Engine, element_name: str, position: int, node_name: str = "Node", *, initial_setup: bool = False
) -> ResultPayload:
    return engine.handle_request(
        MoveElementToPositionRequest(
            node_name=node_name, element_name=element_name, position=position, initial_setup=initial_setup
        )
    )


def _top_level_names(node: BaseNode) -> list[str]:
    return [element.name for element in node.root_ui_element.children]


def _element_events(events: list[object]) -> list[AlterElementEvent | RemoveElementEvent]:
    payloads = [event.wrapped_event.payload for event in events if isinstance(event, ExecutionGriptapeNodeEvent)]
    return [payload for payload in payloads if isinstance(payload, AlterElementEvent | RemoveElementEvent)]


def _group_names(node: BaseNode) -> list[str]:
    group = node.get_group_by_name_or_element_id("settings")
    assert group is not None
    return [element.name for element in group.children]


class TestMovingAnElement:
    def test_a_parameter_moves_and_the_result_carries_the_new_order(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "c", 0)

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        assert result.element_names == ["c", "a", "b", "settings", "items"]
        assert _top_level_names(node) == ["c", "a", "b", "settings", "items"]

    def test_a_group_moves_with_its_parameters(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "settings", 0)

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        assert _top_level_names(node) == ["settings", "a", "b", "c", "items"]
        assert _group_names(node) == ["x", "y"]

    def test_a_parameter_in_a_group_moves_within_the_group(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "y", 0)

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        assert result.element_names == ["y", "x"]
        assert _group_names(node) == ["y", "x"]
        assert _top_level_names(node) == ["a", "b", "c", "settings", "items"]

    def test_a_user_added_parameter_moves(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)
        added = engine.handle_request(
            AddParameterToNodeRequest(
                node_name="Node", parameter_name="extra", type="str", tooltip="", is_user_defined=True
            )
        )
        assert isinstance(added, AddParameterToNodeResultSuccess), added.result_details

        result = _move(engine, "extra", 1)

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        assert _top_level_names(node) == ["a", "extra", "b", "c", "settings", "items"]

    def test_the_moved_parameter_keeps_its_value_and_connections(self, engine: Engine, flow_name: str) -> None:
        upstream = _add(engine, _Node(name="Upstream"), flow_name)
        node = _add(engine, _Node(name="Node"), flow_name)
        connected = engine.handle_request(
            CreateConnectionRequest(
                source_node_name=upstream.name,
                source_parameter_name="a",
                target_node_name=node.name,
                target_parameter_name="c",
            )
        )
        assert isinstance(connected, CreateConnectionResultSuccess), connected.result_details
        node.set_parameter_value("b", "kept")

        _move(engine, "c", 0)
        _move(engine, "b", 2)

        assert node.get_parameter_value("b") == "kept"
        moved = node.get_parameter_by_name("c")
        assert moved is not None
        assert engine.current_workflow().flows.connections.get_connected_node(node, moved)

    def test_moving_to_where_it_already_is_succeeds_and_changes_nothing(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "b", 1)

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        assert result.altered_workflow_state is False
        assert _top_level_names(node) == ["a", "b", "c", "settings", "items"]


class TestWhatTheEditorIsTold:
    def test_a_top_level_move_sends_no_add_or_remove_events(
        self, engine: Engine, flow_name: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _add(engine, _Node(name="Node"), flow_name)
        events: list[object] = []
        monkeypatch.setattr(engine.event_manager, "put_event", events.append)

        _move(engine, "c", 0)

        assert _element_events(events) == []

    def test_a_move_inside_a_group_reports_the_groups_new_children(
        self, engine: Engine, flow_name: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _add(engine, _Node(name="Node"), flow_name)
        events: list[object] = []
        monkeypatch.setattr(engine.event_manager, "put_event", events.append)

        _move(engine, "y", 0)

        element_events = _element_events(events)
        assert len(element_events) == 1
        alter = element_events[0]
        assert isinstance(alter, AlterElementEvent)
        assert alter.element_details["name"] == "settings"
        assert [child["name"] for child in alter.element_details["children"]] == ["y", "x"]


class TestRefusedMoves:
    @pytest.mark.parametrize("position", [-1, 5])
    def test_a_position_out_of_range_is_refused(self, engine: Engine, flow_name: str, position: int) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "a", position)

        assert isinstance(result, MoveElementToPositionResultFailure)
        assert "out of range" in str(result.result_details)
        assert _top_level_names(node) == ["a", "b", "c", "settings", "items"]

    def test_an_unknown_element_is_refused(self, engine: Engine, flow_name: str) -> None:
        _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "missing", 0)

        assert isinstance(result, MoveElementToPositionResultFailure)
        assert "missing" in str(result.result_details)

    def test_an_unknown_node_is_refused(self, engine: Engine, flow_name: str) -> None:
        _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "a", 0, node_name="Nowhere")

        assert isinstance(result, MoveElementToPositionResultFailure)
        assert "could not be found" in str(result.result_details)

    def test_a_locked_node_is_refused(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)
        node.lock = True

        result = _move(engine, "c", 0)

        assert isinstance(result, MoveElementToPositionResultFailure)
        assert "locked" in str(result.result_details)
        assert _top_level_names(node) == ["a", "b", "c", "settings", "items"]

    def test_a_list_item_is_pointed_at_the_list(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)
        rows = []
        for _ in range(2):
            added = engine.handle_request(AddParameterToNodeRequest(node_name="Node", parent_container_name="items"))
            assert isinstance(added, AddParameterToNodeResultSuccess), added.result_details
            rows.append(added.parameter_name)

        result = _move(engine, rows[1], 0)

        assert isinstance(result, MoveElementToPositionResultFailure)
        assert "reorder it within the list" in str(result.result_details)
        items = node.get_parameter_by_name("items")
        assert isinstance(items, ParameterList)
        assert [row.name for row in items.get_child_parameters()] == rows


class TestRestoringASavedOrder:
    """A saved workflow restores its order with initial_setup moves, which must never fail the load."""

    def test_an_element_the_node_lacks_is_skipped(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "gone", 0, initial_setup=True)

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        assert result.altered_workflow_state is False
        assert _top_level_names(node) == ["a", "b", "c", "settings", "items"]

    def test_a_position_past_the_end_means_the_last_place(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "a", 9, initial_setup=True)

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        assert _top_level_names(node) == ["b", "c", "settings", "items", "a"]

    def test_a_node_whose_library_did_not_load_keeps_the_move_for_the_next_save(
        self, engine: Engine, flow_name: str
    ) -> None:
        proxy = _add(
            engine,
            ErrorProxyNode(
                name="Node", original_node_type="Missing", original_library_name="Missing Library", failure_reason=""
            ),
            flow_name,
        )

        result = _move(engine, "a", 0, initial_setup=True)

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        recorded = proxy.get_recorded_initialization_requests(MoveElementToPositionRequest)
        assert [request.element_name for request in recorded if isinstance(request, MoveElementToPositionRequest)] == [
            "a"
        ]
