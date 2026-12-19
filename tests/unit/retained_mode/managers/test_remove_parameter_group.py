"""Removing a group a user added to a node through RemoveParameterGroupFromNodeRequest.

A parameter added to a node can take a name a group already uses. Deleting the group must not take
that parameter, or its connections and value, with it, and deleting the parameter must not take the
group. With keep_children, the group's children move to the group's container instead of going with it.
"""

import pytest

from griptape_nodes.exe_types.core_types import (
    Parameter,
    ParameterGroup,
    ParameterList,
    ParameterMessage,
    ParameterMode,
)
from griptape_nodes.exe_types.node_types import BaseNode, ErrorProxyNode
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.base_events import RequestPayload, ResultPayload
from griptape_nodes.retained_mode.events.connection_events import (
    CreateConnectionRequest,
    CreateConnectionResultSuccess,
    DeleteConnectionRequest,
    DeleteConnectionResultFailure,
    ListConnectionsForNodeRequest,
    ListConnectionsForNodeResultSuccess,
)
from griptape_nodes.retained_mode.events.flow_events import CreateFlowRequest, CreateFlowResultSuccess
from griptape_nodes.retained_mode.events.parameter_events import (
    AddParameterGroupToNodeRequest,
    AddParameterToNodeRequest,
    AddParameterToNodeResultSuccess,
    RemoveParameterFromNodeRequest,
    RemoveParameterFromNodeResultFailure,
    RemoveParameterFromNodeResultSuccess,
    RemoveParameterGroupFromNodeRequest,
    RemoveParameterGroupFromNodeResultFailure,
    RemoveParameterGroupFromNodeResultSuccess,
)
from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime


class _Node(BaseNode):
    def __init__(self, name: str) -> None:
        super().__init__(name=name)
        with ParameterGroup(name="built_in_group") as group:
            Parameter(name="built_in_child", type="str", tooltip="", allowed_modes={ParameterMode.PROPERTY})
        self.add_node_element(group)

    def process(self) -> None:
        return None


class _Source(BaseNode):
    def __init__(self, name: str) -> None:
        super().__init__(name=name)
        self.add_parameter(Parameter(name="out", output_type="str", tooltip="", allowed_modes={ParameterMode.OUTPUT}))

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


def _add_group(engine: Engine, group_name: str, parent_element_name: str | None = None) -> None:
    result = engine.handle_request(
        AddParameterGroupToNodeRequest(node_name="Node", group_name=group_name, parent_element_name=parent_element_name)
    )
    assert result.succeeded(), result.result_details


def _add_parameter(engine: Engine, parameter_name: str, parent_element_name: str) -> None:
    """Add a parameter the way a saved workflow replays it, the one way left to share a name with a group."""
    result = engine.handle_request(
        AddParameterToNodeRequest(
            node_name="Node",
            parameter_name=parameter_name,
            type="str",
            tooltip="",
            parent_element_name=parent_element_name,
            is_user_defined=True,
            initial_setup=True,
        )
    )
    assert isinstance(result, AddParameterToNodeResultSuccess), result.result_details
    assert result.parameter_name == parameter_name


def _connect(engine: Engine, target_parameter_name: str) -> None:
    result = engine.handle_request(
        CreateConnectionRequest(
            source_node_name="Source",
            source_parameter_name="out",
            target_node_name="Node",
            target_parameter_name=target_parameter_name,
        )
    )
    assert isinstance(result, CreateConnectionResultSuccess), result.result_details


def _connected_targets(engine: Engine) -> list[str]:
    result = engine.handle_request(ListConnectionsForNodeRequest(node_name="Node"))
    assert isinstance(result, ListConnectionsForNodeResultSuccess), result.result_details
    return [connection.target_parameter_name for connection in result.incoming_connections]


@pytest.fixture
def failing_connection_deletes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every DeleteConnectionRequest fail, passing other requests through."""
    handle_request = WorkflowRuntime.handle_request

    def fail_deletes(self: WorkflowRuntime, request: RequestPayload) -> ResultPayload:
        if isinstance(request, DeleteConnectionRequest):
            return DeleteConnectionResultFailure(result_details="delete failed")
        return handle_request(self, request)

    monkeypatch.setattr(WorkflowRuntime, "handle_request", fail_deletes)


@pytest.fixture
def node(engine: Engine, flow_name: str) -> BaseNode:
    """A node with a parameter `shared` in group `first`, and a group `shared` nested in `outer` after it."""
    node = _add(engine, _Node("Node"), flow_name)
    _add(engine, _Source("Source"), flow_name)
    _add_group(engine, "first")
    _add_group(engine, "outer")
    _add_group(engine, "shared", parent_element_name="outer")
    _add_parameter(engine, "inner", parent_element_name="shared")
    _add_parameter(engine, "shared", parent_element_name="first")
    _connect(engine, "shared")
    _connect(engine, "inner")
    node.set_parameter_value("shared", "kept")
    return node


class TestRemoveParameterGroupFromNode:
    def test_removes_the_group_and_leaves_a_parameter_with_the_same_name(self, engine: Engine, node: BaseNode) -> None:
        result = engine.handle_request(RemoveParameterGroupFromNodeRequest(node_name="Node", group_name="shared"))

        assert isinstance(result, RemoveParameterGroupFromNodeResultSuccess), result.result_details
        assert node.get_element_by_name_and_type("shared", ParameterGroup) is None
        assert node.get_parameter_by_name("inner") is None
        assert node.get_parameter_by_name("shared") is not None
        assert node.get_parameter_value("shared") == "kept"
        assert _connected_targets(engine) == ["shared"]

    def test_removing_an_enclosing_group_leaves_a_parameter_sharing_a_nested_group_name(
        self, engine: Engine, node: BaseNode
    ) -> None:
        result = engine.handle_request(RemoveParameterGroupFromNodeRequest(node_name="Node", group_name="outer"))

        assert isinstance(result, RemoveParameterGroupFromNodeResultSuccess), result.result_details
        assert node.get_element_by_name_and_type("outer") is None
        assert node.get_parameter_by_name("inner") is None
        assert node.get_parameter_by_name("shared") is not None
        assert _connected_targets(engine) == ["shared"]

    def test_fails_when_only_a_parameter_has_the_name(self, engine: Engine, node: BaseNode) -> None:
        engine.handle_request(RemoveParameterGroupFromNodeRequest(node_name="Node", group_name="shared"))

        result = engine.handle_request(RemoveParameterGroupFromNodeRequest(node_name="Node", group_name="shared"))

        assert isinstance(result, RemoveParameterGroupFromNodeResultFailure)
        assert "no such ParameterGroup" in str(result.result_details)
        assert node.get_parameter_by_name("shared") is not None

    def test_refuses_a_group_the_node_built(self, engine: Engine, node: BaseNode) -> None:
        result = engine.handle_request(
            RemoveParameterGroupFromNodeRequest(node_name="Node", group_name="built_in_group")
        )

        assert isinstance(result, RemoveParameterGroupFromNodeResultFailure)
        assert "not added by the user" in str(result.result_details)
        assert node.get_parameter_by_name("built_in_child") is not None

    def test_refuses_a_group_holding_a_parameter_the_user_did_not_add(self, engine: Engine, node: BaseNode) -> None:
        group = node.get_element_by_name_and_type("shared", ParameterGroup)
        assert isinstance(group, ParameterGroup)
        group.add_child(Parameter(name="built_in", type="str", tooltip="", allowed_modes={ParameterMode.PROPERTY}))

        result = engine.handle_request(RemoveParameterGroupFromNodeRequest(node_name="Node", group_name="shared"))

        assert isinstance(result, RemoveParameterGroupFromNodeResultFailure)
        assert "built_in" in str(result.result_details)
        assert node.get_parameter_by_name("inner") is not None
        assert _connected_targets(engine) == ["shared", "inner"]

    def test_removes_a_list_and_its_items(self, engine: Engine, node: BaseNode) -> None:
        group = node.get_element_by_name_and_type("shared", ParameterGroup)
        assert isinstance(group, ParameterGroup)
        group.add_child(
            ParameterList(
                name="items", input_types=["str"], tooltip="", allowed_modes={ParameterMode.INPUT}, user_defined=True
            )
        )
        added = engine.handle_request(AddParameterToNodeRequest(node_name="Node", parent_container_name="items"))
        assert isinstance(added, AddParameterToNodeResultSuccess), added.result_details

        result = engine.handle_request(RemoveParameterGroupFromNodeRequest(node_name="Node", group_name="shared"))

        assert isinstance(result, RemoveParameterGroupFromNodeResultSuccess), result.result_details
        assert node.get_parameter_by_name("items") is None
        assert node.get_parameter_by_name(added.parameter_name) is None

    def test_refuses_a_locked_node(self, engine: Engine, node: BaseNode) -> None:
        node.lock = True

        result = engine.handle_request(RemoveParameterGroupFromNodeRequest(node_name="Node", group_name="shared"))

        assert isinstance(result, RemoveParameterGroupFromNodeResultFailure)
        assert node.get_element_by_name_and_type("shared", ParameterGroup) is not None

    @pytest.mark.usefixtures("failing_connection_deletes")
    def test_fails_and_keeps_the_group_when_a_connection_cannot_be_deleted(
        self, engine: Engine, node: BaseNode
    ) -> None:
        result = engine.handle_request(RemoveParameterGroupFromNodeRequest(node_name="Node", group_name="shared"))

        assert isinstance(result, RemoveParameterGroupFromNodeResultFailure)
        assert "unable to delete a Connection" in str(result.result_details)
        assert node.get_element_by_name_and_type("shared", ParameterGroup) is not None
        assert node.get_parameter_by_name("inner") is not None


class TestRemoveParameterWithConnections:
    @pytest.mark.usefixtures("failing_connection_deletes")
    def test_fails_and_keeps_the_parameter_when_a_connection_cannot_be_deleted(
        self, engine: Engine, node: BaseNode
    ) -> None:
        result = engine.handle_request(RemoveParameterFromNodeRequest(node_name="Node", parameter_name="inner"))

        assert isinstance(result, RemoveParameterFromNodeResultFailure)
        assert node.get_parameter_by_name("inner") is not None


class TestRemoveParameterGroupKeepingChildren:
    def test_moves_children_into_the_enclosing_group(self, engine: Engine, node: BaseNode) -> None:
        node.set_parameter_value("inner", "inner value")

        result = engine.handle_request(
            RemoveParameterGroupFromNodeRequest(node_name="Node", group_name="shared", keep_children=True)
        )

        assert isinstance(result, RemoveParameterGroupFromNodeResultSuccess), result.result_details
        assert node.get_element_by_name_and_type("shared", ParameterGroup) is None
        outer = node.get_element_by_name_and_type("outer", ParameterGroup)
        assert isinstance(outer, ParameterGroup)
        assert [child.name for child in outer.children] == ["inner"]
        assert node.get_parameter_value("inner") == "inner value"
        assert node.get_parameter_by_name("shared") is not None
        assert _connected_targets(engine) == ["shared", "inner"]

    def test_moves_children_of_a_top_level_group_to_its_place_at_the_top_level(
        self, engine: Engine, node: BaseNode
    ) -> None:
        _add_group(engine, "last")
        _add_parameter(engine, "after_shared", parent_element_name="outer")
        root_names_before = [child.name for child in node.root_ui_element.children]

        result = engine.handle_request(
            RemoveParameterGroupFromNodeRequest(node_name="Node", group_name="outer", keep_children=True)
        )

        assert isinstance(result, RemoveParameterGroupFromNodeResultSuccess), result.result_details
        position = root_names_before.index("outer")
        expected = [*root_names_before[:position], "shared", "after_shared", *root_names_before[position + 1 :]]
        assert [child.name for child in node.root_ui_element.children] == expected
        shared = node.get_element_by_name_and_type("shared", ParameterGroup)
        assert isinstance(shared, ParameterGroup)
        assert [child.name for child in shared.children] == ["inner"]
        assert _connected_targets(engine) == ["shared", "inner"]

    def test_keeps_a_parameter_the_user_did_not_add(self, engine: Engine, node: BaseNode) -> None:
        group = node.get_element_by_name_and_type("shared", ParameterGroup)
        assert isinstance(group, ParameterGroup)
        group.add_child(Parameter(name="built_in", type="str", tooltip="", allowed_modes={ParameterMode.PROPERTY}))

        result = engine.handle_request(
            RemoveParameterGroupFromNodeRequest(node_name="Node", group_name="shared", keep_children=True)
        )

        assert isinstance(result, RemoveParameterGroupFromNodeResultSuccess), result.result_details
        outer = node.get_element_by_name_and_type("outer", ParameterGroup)
        assert isinstance(outer, ParameterGroup)
        assert [child.name for child in outer.children] == ["inner", "built_in"]

    def test_moved_parameter_records_its_new_group(self, engine: Engine, node: BaseNode) -> None:
        engine.handle_request(
            RemoveParameterGroupFromNodeRequest(node_name="Node", group_name="shared", keep_children=True)
        )

        inner = node.get_parameter_by_name("inner")
        assert inner is not None
        assert inner.parent_group_name == "outer"
        assert inner.parent_element_name == "outer"

    def test_moves_a_list_with_its_items_and_a_message(self, engine: Engine, node: BaseNode) -> None:
        group = node.get_element_by_name_and_type("shared", ParameterGroup)
        assert isinstance(group, ParameterGroup)
        group.add_child(
            ParameterList(
                name="items", input_types=["str"], tooltip="", allowed_modes={ParameterMode.INPUT}, user_defined=True
            )
        )
        added = engine.handle_request(AddParameterToNodeRequest(node_name="Node", parent_container_name="items"))
        assert isinstance(added, AddParameterToNodeResultSuccess), added.result_details
        group.add_child(ParameterMessage(name="note", variant="info", value="hello"))

        result = engine.handle_request(
            RemoveParameterGroupFromNodeRequest(node_name="Node", group_name="shared", keep_children=True)
        )

        assert isinstance(result, RemoveParameterGroupFromNodeResultSuccess), result.result_details
        outer = node.get_element_by_name_and_type("outer", ParameterGroup)
        assert isinstance(outer, ParameterGroup)
        assert [child.name for child in outer.children] == ["inner", "items", "note"]
        items = node.get_parameter_by_name("items")
        assert isinstance(items, ParameterList)
        assert [item.name for item in items.get_child_parameters()] == [added.parameter_name]

    def test_refuses_a_node_whose_library_did_not_load(self, engine: Engine, flow_name: str) -> None:
        proxy = _add(
            engine,
            ErrorProxyNode(
                name="Node", original_node_type="Missing", original_library_name="Missing Library", failure_reason=""
            ),
            flow_name,
        )
        with ParameterGroup(name="grp", user_defined=True) as group:
            Parameter(name="kept", type="str", tooltip="", allowed_modes={ParameterMode.PROPERTY}, user_defined=True)
        proxy.add_node_element(group)

        result = engine.handle_request(
            RemoveParameterGroupFromNodeRequest(node_name="Node", group_name="grp", keep_children=True)
        )

        assert isinstance(result, RemoveParameterGroupFromNodeResultFailure)
        assert "Missing Library" in str(result.result_details)
        assert proxy.get_element_by_name_and_type("grp", ParameterGroup) is not None

    def test_still_refuses_a_group_the_node_built(self, engine: Engine, node: BaseNode) -> None:
        result = engine.handle_request(
            RemoveParameterGroupFromNodeRequest(node_name="Node", group_name="built_in_group", keep_children=True)
        )

        assert isinstance(result, RemoveParameterGroupFromNodeResultFailure)
        assert node.get_element_by_name_and_type("built_in_group", ParameterGroup) is not None


class TestRemoveParameterFromNodeWithGroup:
    def test_removing_a_group_removes_its_children_by_identity(self, engine: Engine, node: BaseNode) -> None:
        """A child of the removed group goes with its connections, and a group elsewhere sharing its name stays."""
        _add_group(engine, "dup", parent_element_name="first")
        _add_parameter(engine, "dup", parent_element_name="outer")
        _connect(engine, "dup")

        result = engine.handle_request(RemoveParameterFromNodeRequest(node_name="Node", parameter_name="outer"))

        assert isinstance(result, RemoveParameterFromNodeResultSuccess), result.result_details
        assert node.get_parameter_by_name("dup") is None
        assert node.get_parameter_by_name("inner") is None
        assert node.get_element_by_name_and_type("dup", ParameterGroup) is not None
        assert node.get_parameter_by_name("shared") is not None
        assert _connected_targets(engine) == ["shared"]

    def test_refuses_a_group_holding_a_parameter_the_user_did_not_add_before_removing_anything(
        self, engine: Engine, node: BaseNode
    ) -> None:
        group = node.get_element_by_name_and_type("shared", ParameterGroup)
        assert isinstance(group, ParameterGroup)
        group.add_child(Parameter(name="built_in", type="str", tooltip="", allowed_modes={ParameterMode.PROPERTY}))

        result = engine.handle_request(RemoveParameterFromNodeRequest(node_name="Node", parameter_name="outer"))

        assert isinstance(result, RemoveParameterFromNodeResultFailure)
        assert "built_in" in str(result.result_details)
        assert node.get_parameter_by_name("inner") is not None
        assert _connected_targets(engine) == ["shared", "inner"]

    def test_refuses_a_group_the_node_built(self, engine: Engine, node: BaseNode) -> None:
        result = engine.handle_request(
            RemoveParameterFromNodeRequest(node_name="Node", parameter_name="built_in_group")
        )

        assert isinstance(result, RemoveParameterFromNodeResultFailure)
        assert "not added by the user" in str(result.result_details)
        assert node.get_element_by_name_and_type("built_in_group", ParameterGroup) is not None
        assert node.get_parameter_by_name("built_in_child") is not None

    def test_removing_a_parameter_leaves_an_earlier_group_with_the_same_name(
        self, engine: Engine, node: BaseNode
    ) -> None:
        _add_group(engine, "dup", parent_element_name="first")
        _add_parameter(engine, "dup", parent_element_name="outer")

        result = engine.handle_request(RemoveParameterFromNodeRequest(node_name="Node", parameter_name="dup"))

        assert isinstance(result, RemoveParameterFromNodeResultSuccess), result.result_details
        assert node.get_parameter_by_name("dup") is None
        assert node.get_element_by_name_and_type("dup", ParameterGroup) is not None
