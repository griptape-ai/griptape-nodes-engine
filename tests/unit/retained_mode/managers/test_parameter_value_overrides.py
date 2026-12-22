"""Serializing a node or flow with values in place of a node's own, as a provenance record of another run does."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from griptape_nodes.exe_types.core_types import Parameter
from griptape_nodes.exe_types.node_types import DataNode
from griptape_nodes.node_library.library_registry import (
    LibraryMetadata,
    LibraryRegistry,
    LibrarySchema,
    NodeMetadata,
)
from griptape_nodes.retained_mode.events.flow_events import (
    CreateFlowRequest,
    CreateFlowResultSuccess,
    SerializedFlowCommands,
    SerializeFlowToCommandsRequest,
    SerializeFlowToCommandsResultSuccess,
)
from griptape_nodes.retained_mode.events.node_events import (
    CreateNodeRequest,
    CreateNodeResultSuccess,
    SerializedNodeCommands,
    SerializeNodeToCommandsRequest,
    SerializeNodeToCommandsResultSuccess,
)
from griptape_nodes.retained_mode.events.object_events import ClearAllObjectStateRequest
from griptape_nodes.retained_mode.events.parameter_events import (
    SetParameterValueRequest,
    SetParameterValueResultSuccess,
)
from griptape_nodes.serialization.values import decode_value

if TYPE_CHECKING:
    from collections.abc import Generator

    from griptape_nodes.retained_mode.engine import Engine


_LIBRARY_NAME = "parameter-value-overrides-test-library"


class _ExtraNode(DataNode):
    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name=name, metadata=metadata)
        self.add_parameter(Parameter(name="extra", type="any", input_types=["any"], tooltip="t"))

    def process(self) -> None:
        pass


@pytest.fixture(autouse=True)
def workflow_with_library(engine: Engine) -> Generator[None, None, None]:
    """An open workflow, and a library that can create `_ExtraNode`."""
    engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
    LibraryRegistry._clear()
    schema = LibrarySchema(
        name=_LIBRARY_NAME,
        library_schema_version=LibrarySchema.LATEST_SCHEMA_VERSION,
        metadata=LibraryMetadata(author="t", description="t", library_version="0.1.0", engine_version="0.0.0", tags=[]),
        categories=[],
        nodes=[],
    )
    library = LibraryRegistry.generate_new_library(schema)
    library.register_new_node_type(_ExtraNode, NodeMetadata(category="t", description="d", display_name="Extra"))
    engine.context_manager.push_workflow(workflow_name="wf_parameter_value_overrides")
    try:
        yield
    finally:
        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
        LibraryRegistry._clear()


def _flow(engine: Engine, flow_name: str, parent_flow_name: str | None = None) -> None:
    result = engine.handle_request(
        CreateFlowRequest(parent_flow_name=parent_flow_name, flow_name=flow_name, set_as_new_context=False)
    )
    assert isinstance(result, CreateFlowResultSuccess), result


def _node(engine: Engine, node_name: str, flow_name: str, value: Any) -> None:
    """A node in `flow_name` whose `extra` parameter holds `value`."""
    created = engine.handle_request(
        CreateNodeRequest(
            node_type="_ExtraNode",
            specific_library_name=_LIBRARY_NAME,
            node_name=node_name,
            override_parent_flow_name=flow_name,
        )
    )
    assert isinstance(created, CreateNodeResultSuccess), created
    set_result = engine.handle_request(
        SetParameterValueRequest(node_name=node_name, parameter_name="extra", value=value)
    )
    assert isinstance(set_result, SetParameterValueResultSuccess), set_result


def _extra_set_values(
    commands: list[SerializedNodeCommands.IndirectSetParameterValueCommand], pool: dict[Any, Any]
) -> list[Any]:
    return [
        decode_value(pool[command.unique_value_uuid])
        for command in commands
        if command.set_parameter_value_command.parameter_name == "extra"
        and not command.set_parameter_value_command.is_output
    ]


def _flow_set_values(flow_commands: SerializedFlowCommands, node_name: str, pool: dict[Any, Any]) -> list[Any]:
    """The `extra` set values for `node_name` anywhere in `flow_commands`, sub-flows included."""
    values = _extra_set_values(
        flow_commands.set_parameter_value_commands.get(SerializedNodeCommands.NodeUUID(node_name), []), pool
    )
    for sub_flow_commands in flow_commands.sub_flows_commands:
        values.extend(_flow_set_values(sub_flow_commands, node_name, pool))
    return values


def _pooled_values(pool: dict[Any, Any]) -> list[Any]:
    return [decode_value(encoded) for encoded in pool.values()]


class TestSerializeNode:
    def test_an_override_is_saved_in_place_of_the_nodes_value_and_the_node_keeps_its_own(self, engine: Engine) -> None:
        _flow(engine, "flow_a")
        _node(engine, "node_a", "flow_a", "mine")
        pool: dict[Any, Any] = {}

        result = engine.handle_request(
            SerializeNodeToCommandsRequest(
                node_name="node_a", unique_parameter_uuid_to_values=pool, parameter_value_overrides={"extra": "theirs"}
            )
        )

        assert isinstance(result, SerializeNodeToCommandsResultSuccess), result
        assert _extra_set_values(result.set_parameter_value_commands, pool) == ["theirs"]
        assert "mine" not in _pooled_values(pool)
        assert engine.node_manager.get_node_by_name("node_a").get_parameter_value("extra") == "mine"

    def test_an_override_of_none_leaves_the_parameter_with_no_set_value(self, engine: Engine) -> None:
        _flow(engine, "flow_a")
        _node(engine, "node_a", "flow_a", "mine")
        pool: dict[Any, Any] = {}

        result = engine.handle_request(
            SerializeNodeToCommandsRequest(
                node_name="node_a", unique_parameter_uuid_to_values=pool, parameter_value_overrides={"extra": None}
            )
        )

        assert isinstance(result, SerializeNodeToCommandsResultSuccess), result
        assert _extra_set_values(result.set_parameter_value_commands, pool) == []

    def test_without_overrides_the_nodes_own_value_is_saved(self, engine: Engine) -> None:
        _flow(engine, "flow_a")
        _node(engine, "node_a", "flow_a", "mine")
        pool: dict[Any, Any] = {}

        result = engine.handle_request(
            SerializeNodeToCommandsRequest(node_name="node_a", unique_parameter_uuid_to_values=pool)
        )

        assert isinstance(result, SerializeNodeToCommandsResultSuccess), result
        assert _extra_set_values(result.set_parameter_value_commands, pool) == ["mine"]


class TestSerializeFlow:
    def test_overrides_reach_the_node_they_name_and_no_other(self, engine: Engine) -> None:
        _flow(engine, "flow_a")
        _node(engine, "node_a", "flow_a", "mine")
        _node(engine, "node_b", "flow_a", "untouched")

        result = engine.handle_request(
            SerializeFlowToCommandsRequest(
                flow_name="flow_a", parameter_value_overrides={"node_a": {"extra": "theirs"}}
            )
        )

        assert isinstance(result, SerializeFlowToCommandsResultSuccess), result
        flow_commands = result.serialized_flow_commands
        pool = flow_commands.unique_parameter_uuid_to_values
        assert _flow_set_values(flow_commands, "node_a", pool) == ["theirs"]
        assert _flow_set_values(flow_commands, "node_b", pool) == ["untouched"]
        assert "mine" not in _pooled_values(pool)
        assert engine.node_manager.get_node_by_name("node_a").get_parameter_value("extra") == "mine"

    def test_overrides_reach_a_node_in_a_sub_flow(self, engine: Engine) -> None:
        _flow(engine, "flow_a")
        _flow(engine, "flow_child", parent_flow_name="flow_a")
        _node(engine, "node_c", "flow_child", "mine")

        result = engine.handle_request(
            SerializeFlowToCommandsRequest(
                flow_name="flow_a", parameter_value_overrides={"node_c": {"extra": "theirs"}}
            )
        )

        assert isinstance(result, SerializeFlowToCommandsResultSuccess), result
        flow_commands = result.serialized_flow_commands
        assert _flow_set_values(flow_commands, "node_c", flow_commands.unique_parameter_uuid_to_values) == ["theirs"]
