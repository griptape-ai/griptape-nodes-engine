"""Removing a group a user added to a node through RemoveParameterGroupFromNodeRequest.

A parameter added to a node can take a name a group already uses. Deleting the group must not take
that parameter, or its connections and value, with it, and deleting the parameter must not take the
group.
"""

import pytest

from griptape_nodes.exe_types.core_types import Parameter, ParameterGroup, ParameterList, ParameterMode
from griptape_nodes.exe_types.node_types import BaseNode
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.connection_events import (
    CreateConnectionRequest,
    CreateConnectionResultSuccess,
    ListConnectionsForNodeRequest,
    ListConnectionsForNodeResultSuccess,
)
from griptape_nodes.retained_mode.events.flow_events import CreateFlowRequest, CreateFlowResultSuccess
from griptape_nodes.retained_mode.events.parameter_events import (
    AddParameterGroupToNodeRequest,
    AddParameterToNodeRequest,
    AddParameterToNodeResultSuccess,
    RemoveParameterFromNodeRequest,
    RemoveParameterFromNodeResultSuccess,
    RemoveParameterGroupFromNodeRequest,
    RemoveParameterGroupFromNodeResultFailure,
    RemoveParameterGroupFromNodeResultSuccess,
)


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
    result = engine.handle_request(
        AddParameterToNodeRequest(
            node_name="Node",
            parameter_name=parameter_name,
            type="str",
            tooltip="",
            parent_element_name=parent_element_name,
            is_user_defined=True,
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

    def test_removing_a_parameter_leaves_an_earlier_group_with_the_same_name(
        self, engine: Engine, node: BaseNode
    ) -> None:
        _add_group(engine, "dup", parent_element_name="first")
        _add_parameter(engine, "dup", parent_element_name="outer")

        result = engine.handle_request(RemoveParameterFromNodeRequest(node_name="Node", parameter_name="dup"))

        assert isinstance(result, RemoveParameterFromNodeResultSuccess), result.result_details
        assert node.get_parameter_by_name("dup") is None
        assert node.get_element_by_name_and_type("dup", ParameterGroup) is not None
