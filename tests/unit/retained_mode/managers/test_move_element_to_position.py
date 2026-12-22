"""Moving a parameter or group to a new position on a node through MoveElementToPositionRequest.

The editor reorders a node's parameters, such as the ones added to Start Flow, by asking the
engine to move one. The parameter has to keep its connections and value, or reordering costs the
artist the wiring they built.
"""

import pytest

from griptape_nodes.exe_types.core_types import Parameter, ParameterGroup, ParameterList, ParameterMode
from griptape_nodes.exe_types.node_types import BaseNode, ErrorProxyNode
from griptape_nodes.exe_types.saved_structure import replaying_saved_structure
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.base_events import ExecutionGriptapeNodeEvent, ResultPayload
from griptape_nodes.retained_mode.events.connection_events import (
    CreateConnectionRequest,
    CreateConnectionResultSuccess,
)
from griptape_nodes.retained_mode.events.flow_events import CreateFlowRequest, CreateFlowResultSuccess
from griptape_nodes.retained_mode.events.parameter_events import (
    AddParameterGroupToNodeRequest,
    AddParameterGroupToNodeResultFailure,
    AddParameterGroupToNodeResultSuccess,
    AddParameterToNodeRequest,
    AddParameterToNodeResultFailure,
    AddParameterToNodeResultSuccess,
    AlterElementEvent,
    MoveElementToPositionRequest,
    MoveElementToPositionResultFailure,
    MoveElementToPositionResultSuccess,
    RemoveElementEvent,
    RenameParameterGroupRequest,
    RenameParameterGroupResultFailure,
    RenameParameterGroupResultSuccess,
    RenameParameterRequest,
    RenameParameterResultFailure,
    RenameParameterResultSuccess,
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
                    user_defined=True,
                )
            )
        with ParameterGroup(name="settings", user_defined=True) as group:
            Parameter(name="x", type="str", tooltip="", allowed_modes={ParameterMode.PROPERTY}, user_defined=True)
            Parameter(name="y", type="str", tooltip="", allowed_modes={ParameterMode.PROPERTY}, user_defined=True)
        self.add_node_element(group)
        self.add_parameter(
            ParameterList(
                name="items", input_types=["str"], tooltip="", allowed_modes={ParameterMode.INPUT}, user_defined=True
            )
        )

    def process(self) -> None:
        return None


class _MixedNode(BaseNode):
    """Elements the node builds itself come first, then ones a user added."""

    def __init__(self, name: str) -> None:
        super().__init__(name=name)
        for parameter_name in ("built_in_1", "built_in_2"):
            self.add_parameter(
                Parameter(name=parameter_name, type="str", tooltip="", allowed_modes={ParameterMode.PROPERTY})
            )
        with ParameterGroup(name="built_in_group") as group:
            Parameter(name="built_in_child", type="str", tooltip="", allowed_modes={ParameterMode.PROPERTY})
        self.add_node_element(group)
        for parameter_name in ("mine_1", "mine_2"):
            self.add_parameter(
                Parameter(
                    name=parameter_name,
                    type="str",
                    tooltip="",
                    allowed_modes={ParameterMode.PROPERTY},
                    user_defined=True,
                )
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


def _move(  # noqa: PLR0913
    engine: Engine,
    element_name: str,
    position: int | None = None,
    node_name: str = "Node",
    *,
    destination_group_name: str | None = None,
    to_top_level: bool = False,
    before: str | None = None,
    after: str | None = None,
) -> ResultPayload:
    return engine.handle_request(
        MoveElementToPositionRequest(
            node_name=node_name,
            element_name=element_name,
            position=position,
            before_element_name=before,
            after_element_name=after,
            destination_group_name=destination_group_name,
            to_top_level=to_top_level,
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
    def test_a_top_level_move_reports_the_roots_new_children_and_sends_no_add_or_remove_events(
        self, engine: Engine, flow_name: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)
        events: list[object] = []
        monkeypatch.setattr(engine.event_manager, "put_event", events.append)

        _move(engine, "c", 0)

        element_events = _element_events(events)
        assert len(element_events) == 1
        alter = element_events[0]
        assert isinstance(alter, AlterElementEvent)
        assert alter.element_details["element_id"] == node.root_ui_element.element_id
        assert [child["name"] for child in alter.element_details["children"]] == _top_level_names(node)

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


class TestMovingToAnotherContainer:
    def test_a_top_level_parameter_moves_into_a_group(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "a", 1, destination_group_name="settings")

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        assert result.element_names == ["x", "a", "y"]
        assert "a" not in _top_level_names(node)
        moved = node.get_parameter_by_name("a")
        assert moved is not None
        assert moved.parent_group_name == "settings"
        assert moved.parent_element_name == "settings"

    def test_a_grouped_parameter_moves_to_the_top_level(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "x", 0, to_top_level=True)

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        assert result.element_names[0] == "x"
        moved = node.get_parameter_by_name("x")
        assert moved is not None
        assert moved.parent_group_name is None
        assert moved.parent_element_name is None
        group = node.root_ui_element.find_element_by_name("settings")
        assert group is not None
        assert [child.name for child in group.children] == ["y"]

    def test_the_end_of_the_destination_is_a_valid_position(self, engine: Engine, flow_name: str) -> None:
        _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "a", 2, destination_group_name="settings")

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        assert result.element_names == ["x", "y", "a"]

    def test_a_moved_parameter_keeps_its_connection(self, engine: Engine, flow_name: str) -> None:
        _add(engine, _Node(name="Node"), flow_name)
        _add(engine, _Node(name="Other"), flow_name)
        connect_result = engine.handle_request(
            CreateConnectionRequest(
                source_node_name="Other",
                source_parameter_name="a",
                target_node_name="Node",
                target_parameter_name="a",
            )
        )
        assert isinstance(connect_result, CreateConnectionResultSuccess), connect_result.result_details

        result = _move(engine, "a", 0, destination_group_name="settings")

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        connections = engine.current_workflow().flows.connections
        assert connections.incoming_index["Node"]["a"]

    def test_a_move_touching_the_top_level_sends_one_event_for_it(
        self, engine: Engine, flow_name: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)
        events: list[object] = []
        monkeypatch.setattr(engine.event_manager, "put_event", events.append)

        _move(engine, "a", 0, destination_group_name="settings")
        _move(engine, "x", 0, to_top_level=True)

        element_events = _element_events(events)
        assert [event.element_details["name"] for event in element_events if isinstance(event, AlterElementEvent)] == [
            node.root_ui_element.name,
            node.root_ui_element.name,
        ]
        assert not [event for event in element_events if isinstance(event, RemoveElementEvent)]

    def test_a_move_between_two_groups_reports_both(
        self, engine: Engine, flow_name: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _add(engine, _Node(name="Node"), flow_name)
        group_result = engine.handle_request(AddParameterGroupToNodeRequest(node_name="Node", group_name="other"))
        assert group_result.succeeded(), group_result.result_details
        events: list[object] = []
        monkeypatch.setattr(engine.event_manager, "put_event", events.append)

        result = _move(engine, "x", 0, destination_group_name="other")

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        names = [
            event.element_details["name"] for event in _element_events(events) if isinstance(event, AlterElementEvent)
        ]
        assert names == ["settings", "other"]

    def test_an_empty_destination_group_name_means_stay_in_the_container(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "y", 0, destination_group_name="")

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        assert result.element_names == ["y", "x"]
        group = node.root_ui_element.find_element_by_name("settings")
        assert group is not None
        assert [child.name for child in group.children] == ["y", "x"]

    def test_naming_a_group_and_the_top_level_is_refused(self, engine: Engine, flow_name: str) -> None:
        _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "a", 0, destination_group_name="settings", to_top_level=True)

        assert isinstance(result, MoveElementToPositionResultFailure)

    def test_a_destination_that_is_not_a_group_is_refused(self, engine: Engine, flow_name: str) -> None:
        _add(engine, _Node(name="Node"), flow_name)

        for destination in ("b", "missing", "items"):
            result = _move(engine, "a", 0, destination_group_name=destination)
            assert isinstance(result, MoveElementToPositionResultFailure), destination

    def test_a_group_cannot_move_into_itself(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "settings", 0, destination_group_name="settings")

        assert isinstance(result, MoveElementToPositionResultFailure)
        assert "settings" in _top_level_names(node)

    def test_a_position_past_the_end_of_the_destination_means_the_last_place(
        self, engine: Engine, flow_name: str
    ) -> None:
        _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "a", 99, destination_group_name="settings")

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        assert result.element_names == ["x", "y", "a"]


class TestOnlyUserAddedElementsMove:
    def test_a_built_in_parameter_is_refused(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _MixedNode(name="Node"), flow_name)
        before = _top_level_names(node)

        result = _move(engine, "built_in_1", 2)

        assert isinstance(result, MoveElementToPositionResultFailure)
        assert "built in" in str(result.result_details)
        assert _top_level_names(node) == before

    def test_a_built_in_group_and_its_parameters_are_refused(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _MixedNode(name="Node"), flow_name)
        before = _top_level_names(node)

        group_result = _move(engine, "built_in_group", 0)
        child_result = _move(engine, "built_in_child", 0, to_top_level=True)

        assert isinstance(group_result, MoveElementToPositionResultFailure)
        assert isinstance(child_result, MoveElementToPositionResultFailure)
        assert _top_level_names(node) == before

    def test_an_added_parameter_cannot_go_ahead_of_a_built_in_one(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _MixedNode(name="Node"), flow_name)
        before = _top_level_names(node)

        result = _move(engine, "mine_2", 0)

        assert isinstance(result, MoveElementToPositionResultFailure)
        assert "built_in_1" in str(result.result_details)
        assert _top_level_names(node) == before

    def test_an_added_parameter_cannot_go_ahead_of_a_built_in_one_in_another_container(
        self, engine: Engine, flow_name: str
    ) -> None:
        _add(engine, _MixedNode(name="Node"), flow_name)

        result = _move(engine, "mine_1", 0, destination_group_name="built_in_group")

        assert isinstance(result, MoveElementToPositionResultFailure)
        assert "built_in_child" in str(result.result_details)

    def test_an_added_parameter_moves_among_the_added_ones_and_to_the_end(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _MixedNode(name="Node"), flow_name)
        first_added = [child.name for child in node.root_ui_element.children].index("mine_1")

        in_front = _move(engine, "mine_2", first_added)

        assert isinstance(in_front, MoveElementToPositionResultSuccess), in_front.result_details
        assert [child.name for child in node.root_ui_element.children][first_added] == "mine_2"

        to_the_end = _move(engine, "mine_2", 99, destination_group_name="built_in_group")

        assert isinstance(to_the_end, MoveElementToPositionResultSuccess), to_the_end.result_details
        assert to_the_end.element_names == ["built_in_child", "mine_2"]


class TestPlacingNextToANeighbor:
    def test_an_element_goes_before_a_named_neighbor(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "c", before="a")

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        assert _top_level_names(node) == ["c", "a", "b", "settings", "items"]

    def test_an_element_goes_after_a_named_neighbor(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "a", after="b")

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        assert _top_level_names(node) == ["b", "a", "c", "settings", "items"]

    def test_an_element_goes_after_the_last_neighbor(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "a", after="items")

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        assert _top_level_names(node) == ["b", "c", "settings", "items", "a"]

    def test_a_neighbor_leaves_the_elements_between_in_place(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        _move(engine, "c", after="a")

        # `b` stands in for an element the editor hides: it keeps its place relative to what it sat beside.
        assert _top_level_names(node) == ["a", "c", "b", "settings", "items"]

    def test_the_neighbors_container_decides_where_it_goes(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "a", before="y")

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        assert result.element_names == ["x", "a", "y"]
        moved = node.get_parameter_by_name("a")
        assert moved is not None
        assert moved.parent_group_name == "settings"

    def test_a_neighbor_in_another_container_than_the_destination_is_refused(
        self, engine: Engine, flow_name: str
    ) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "a", before="y", to_top_level=True)

        assert isinstance(result, MoveElementToPositionResultFailure)
        assert "a" in _top_level_names(node)

    def test_a_missing_neighbor_or_the_element_itself_is_refused(self, engine: Engine, flow_name: str) -> None:
        _add(engine, _Node(name="Node"), flow_name)

        assert isinstance(_move(engine, "a", before="missing"), MoveElementToPositionResultFailure)
        assert isinstance(_move(engine, "a", after="a"), MoveElementToPositionResultFailure)

    def test_a_neighbor_inside_a_list_is_refused(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)
        items = node.get_parameter_by_name("items")
        assert isinstance(items, ParameterList)
        items.add_child_parameter()
        row = items.get_child_parameters()[0]

        result = _move(engine, "a", before=row.name)

        assert isinstance(result, MoveElementToPositionResultFailure)

    def test_more_than_one_way_to_say_where_is_refused(self, engine: Engine, flow_name: str) -> None:
        _add(engine, _Node(name="Node"), flow_name)

        assert isinstance(_move(engine, "a", 1, before="c"), MoveElementToPositionResultFailure)
        assert isinstance(_move(engine, "a", before="b", after="c"), MoveElementToPositionResultFailure)

    def test_an_added_parameter_cannot_go_before_a_built_in_neighbor(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _MixedNode(name="Node"), flow_name)
        before = _top_level_names(node)

        result = _move(engine, "mine_2", before="built_in_2")

        assert isinstance(result, MoveElementToPositionResultFailure)
        assert _top_level_names(node) == before


class TestNoPlaceGiven:
    def test_an_element_with_no_position_or_neighbor_goes_last(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "a")

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        assert _top_level_names(node) == ["b", "c", "settings", "items", "a"]

    def test_an_element_with_no_place_goes_last_in_its_group(self, engine: Engine, flow_name: str) -> None:
        _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "x")

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        assert result.element_names == ["y", "x"]

    def test_an_element_with_no_place_goes_last_in_the_destination(self, engine: Engine, flow_name: str) -> None:
        _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "a", destination_group_name="settings")

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        assert result.element_names == ["x", "y", "a"]


class TestRefusedMoves:
    def test_a_negative_position_is_refused(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "a", -1)

        assert isinstance(result, MoveElementToPositionResultFailure)
        assert "out of range" in str(result.result_details)
        assert _top_level_names(node) == ["a", "b", "c", "settings", "items"]

    def test_a_negative_position_into_another_container_is_refused(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "a", -1, destination_group_name="settings")

        assert isinstance(result, MoveElementToPositionResultFailure)
        assert "a" in _top_level_names(node)

    def test_a_position_past_the_end_means_the_last_place(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = _move(engine, "a", 99)

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        assert _top_level_names(node) == ["b", "c", "settings", "items", "a"]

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


class _SharedNameNode(BaseNode):
    """A hidden parameter and a group, both added by the user, share the name `shared`."""

    def __init__(self, name: str) -> None:
        super().__init__(name=name)
        # A pair a node can no longer make, standing in for one a saved workflow or an older library holds.
        with replaying_saved_structure(active=True):
            self.add_parameter(
                Parameter(
                    name="shared",
                    type="str",
                    tooltip="",
                    allowed_modes={ParameterMode.PROPERTY},
                    private=True,
                    user_defined=True,
                )
            )
            for parameter_name in ("p", "q"):
                self.add_parameter(
                    Parameter(
                        name=parameter_name,
                        type="str",
                        tooltip="",
                        allowed_modes={ParameterMode.PROPERTY},
                        user_defined=True,
                    )
                )
            with ParameterGroup(name="shared", user_defined=True) as group:
                Parameter(name="z", type="str", tooltip="", allowed_modes={ParameterMode.PROPERTY}, user_defined=True)
            self.add_node_element(group)

    def process(self) -> None:
        return None


class _BuiltInSharedNameNode(BaseNode):
    """A library declares a hidden parameter and a group with the same name, so neither can be renamed."""

    def __init__(self, name: str) -> None:
        super().__init__(name=name)
        # A pair a node can no longer make, standing in for one a saved workflow or an older library holds.
        with replaying_saved_structure(active=True):
            self.add_parameter(
                Parameter(name="shared", type="str", tooltip="", allowed_modes={ParameterMode.PROPERTY}, private=True)
            )
            self.add_parameter(
                Parameter(name="p", type="str", tooltip="", allowed_modes={ParameterMode.PROPERTY}, user_defined=True)
            )
            with ParameterGroup(name="shared") as group:
                Parameter(name="z", type="str", tooltip="", allowed_modes={ParameterMode.PROPERTY})
            self.add_node_element(group)

    def process(self) -> None:
        return None


class TestSharedNames:
    """The editor doesn't show hidden elements, so it can't tell when a name it sends is shared with one."""

    def test_a_move_into_a_shared_name_is_refused(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _SharedNameNode(name="Node"), flow_name)

        result = _move(engine, "p", destination_group_name="shared")

        assert isinstance(result, MoveElementToPositionResultFailure)
        assert "'shared'" in str(result.result_details)
        assert "Rename" in str(result.result_details)
        assert _top_level_names(node) == ["shared", "p", "q", "shared"]

    def test_moving_an_element_with_a_shared_name_is_refused(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _SharedNameNode(name="Node"), flow_name)

        result = _move(engine, "shared", before="p")

        assert isinstance(result, MoveElementToPositionResultFailure)
        assert _top_level_names(node) == ["shared", "p", "q", "shared"]

    def test_a_neighbor_with_a_shared_name_is_refused(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _SharedNameNode(name="Node"), flow_name)

        assert isinstance(_move(engine, "p", before="shared"), MoveElementToPositionResultFailure)
        assert isinstance(_move(engine, "p", after="shared"), MoveElementToPositionResultFailure)
        assert _top_level_names(node) == ["shared", "p", "q", "shared"]

    def test_names_used_once_still_move(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _SharedNameNode(name="Node"), flow_name)

        result = _move(engine, "q", before="p")

        assert isinstance(result, MoveElementToPositionResultSuccess), result.result_details
        assert _top_level_names(node) == ["shared", "q", "p", "shared"]

    def test_adding_into_a_shared_name_is_refused(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _SharedNameNode(name="Node"), flow_name)

        group = engine.handle_request(
            AddParameterGroupToNodeRequest(node_name="Node", group_name="inner", parent_element_name="shared")
        )
        parameter = engine.handle_request(
            AddParameterToNodeRequest(
                node_name="Node", parameter_name="new", type="str", tooltip="", parent_element_name="shared"
            )
        )

        assert isinstance(group, AddParameterGroupToNodeResultFailure)
        assert isinstance(parameter, AddParameterToNodeResultFailure)
        assert node.get_element_by_name_and_type("inner") is None
        assert node.get_parameter_by_name("new") is None

    def test_a_shared_name_the_user_cannot_rename_says_so(self, engine: Engine, flow_name: str) -> None:
        _add(engine, _BuiltInSharedNameNode(name="Node"), flow_name)

        move = _move(engine, "p", before="shared")
        add = engine.handle_request(
            AddParameterToNodeRequest(
                node_name="Node", parameter_name="new", type="str", tooltip="", parent_element_name="shared"
            )
        )

        assert isinstance(move, MoveElementToPositionResultFailure)
        assert "built in to the node" in str(move.result_details)
        assert isinstance(add, AddParameterToNodeResultFailure)
        assert "built in to the node" in str(add.result_details)


class TestAddingIntoAParent:
    def test_a_parent_that_is_a_parameter_is_refused(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        group = engine.handle_request(
            AddParameterGroupToNodeRequest(node_name="Node", group_name="inner", parent_element_name="a")
        )
        parameter = engine.handle_request(
            AddParameterToNodeRequest(
                node_name="Node", parameter_name="new", type="str", tooltip="", parent_element_name="a"
            )
        )

        assert isinstance(group, AddParameterGroupToNodeResultFailure)
        assert "not a group" in str(group.result_details)
        assert isinstance(parameter, AddParameterToNodeResultFailure)
        assert "not a group" in str(parameter.result_details)
        assert _top_level_names(node) == ["a", "b", "c", "settings", "items"]

    def test_a_parent_group_still_takes_the_new_element(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        group = engine.handle_request(
            AddParameterGroupToNodeRequest(node_name="Node", group_name="inner", parent_element_name="settings")
        )
        parameter = engine.handle_request(
            AddParameterToNodeRequest(
                node_name="Node", parameter_name="new", type="str", tooltip="", parent_element_name="settings"
            )
        )

        assert isinstance(group, AddParameterGroupToNodeResultSuccess), group.result_details
        assert isinstance(parameter, AddParameterToNodeResultSuccess), parameter.result_details
        assert _group_names(node) == ["x", "y", "inner", "new"]

    def test_loading_a_saved_workflow_keeps_the_old_fallback(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        parameter = engine.handle_request(
            AddParameterToNodeRequest(
                node_name="Node",
                parameter_name="new",
                type="str",
                tooltip="",
                parent_element_name="a",
                initial_setup=True,
            )
        )

        assert isinstance(parameter, AddParameterToNodeResultSuccess), parameter.result_details
        assert "new" in _top_level_names(node)


class TestNotCreatingSharedNames:
    """A name the editor can't aim a request at is one the engine shouldn't hand out in the first place."""

    def test_a_parameter_named_like_a_group_is_refused(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = engine.handle_request(
            AddParameterToNodeRequest(node_name="Node", parameter_name="settings", type="str", tooltip="")
        )

        assert isinstance(result, AddParameterToNodeResultFailure)
        assert "'settings'" in str(result.result_details)
        assert "Choose a different name" in str(result.result_details)
        assert _top_level_names(node) == ["a", "b", "c", "settings", "items"]

    def test_a_parameter_named_like_a_parameter_still_gets_a_numbered_name(
        self, engine: Engine, flow_name: str
    ) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = engine.handle_request(
            AddParameterToNodeRequest(node_name="Node", parameter_name="a", type="str", tooltip="")
        )

        assert isinstance(result, AddParameterToNodeResultSuccess), result.result_details
        assert result.parameter_name == "a_1"
        assert _top_level_names(node) == ["a", "b", "c", "settings", "items", "a_1"]

    def test_loading_a_saved_workflow_keeps_the_name_it_saved(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = engine.handle_request(
            AddParameterToNodeRequest(
                node_name="Node", parameter_name="settings", type="str", tooltip="", initial_setup=True
            )
        )

        assert isinstance(result, AddParameterToNodeResultSuccess), result.result_details
        assert result.parameter_name == "settings"
        assert _top_level_names(node) == ["a", "b", "c", "settings", "items", "settings"]

    def test_renaming_a_parameter_to_a_group_name_is_refused(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = engine.handle_request(
            RenameParameterRequest(node_name="Node", parameter_name="a", new_parameter_name="settings")
        )

        assert isinstance(result, RenameParameterResultFailure)
        assert "'settings'" in str(result.result_details)
        assert _top_level_names(node) == ["a", "b", "c", "settings", "items"]

    def test_renaming_a_parameter_to_a_free_name_still_works(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node(name="Node"), flow_name)

        result = engine.handle_request(
            RenameParameterRequest(node_name="Node", parameter_name="a", new_parameter_name="renamed")
        )

        assert isinstance(result, RenameParameterResultSuccess), result.result_details
        assert _top_level_names(node) == ["renamed", "b", "c", "settings", "items"]


class TestNodeWhoseLibraryDidNotLoad:
    def test_the_move_is_refused(self, engine: Engine, flow_name: str) -> None:
        _add(
            engine,
            ErrorProxyNode(
                name="Node", original_node_type="Missing", original_library_name="Missing Library", failure_reason=""
            ),
            flow_name,
        )

        result = _move(engine, "a", 0)

        assert isinstance(result, MoveElementToPositionResultFailure)
        assert "Missing Library" in str(result.result_details)


class TestRenameParameterGroup:
    def test_renames_group_and_children(self, engine: Engine, flow_name: str) -> None:
        node = _add(engine, _Node("Node"), flow_name)

        result = engine.handle_request(
            RenameParameterGroupRequest(node_name="Node", group_name="settings", new_group_name="options")
        )

        assert isinstance(result, RenameParameterGroupResultSuccess)
        assert node.get_group_by_name_or_element_id("settings") is None
        group = node.get_group_by_name_or_element_id("options")
        assert group is not None
        for child in group.children:
            assert child.parent_group_name == "options"
            assert isinstance(child, Parameter)
            assert child.parent_element_name == "options"

    def test_refuses_name_in_use(self, engine: Engine, flow_name: str) -> None:
        _add(engine, _Node("Node"), flow_name)

        result = engine.handle_request(
            RenameParameterGroupRequest(node_name="Node", group_name="settings", new_group_name="a")
        )

        assert isinstance(result, RenameParameterGroupResultFailure)

    def test_refuses_group_not_added_by_user(self, engine: Engine, flow_name: str) -> None:
        _add(engine, _MixedNode("Node"), flow_name)

        result = engine.handle_request(
            RenameParameterGroupRequest(node_name="Node", group_name="built_in_group", new_group_name="other")
        )

        assert isinstance(result, RenameParameterGroupResultFailure)
