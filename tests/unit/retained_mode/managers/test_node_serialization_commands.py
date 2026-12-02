"""Coverage for the node <-> commands round trip.

Covers on_serialize_node_to_commands and its deserialize counterpart, plus the node-group variant
used by copy/paste.

A node's live state is captured as a SerializedNodeCommands: a CreateNodeRequest for the shell,
a list of element-modification commands that recreate user-defined parameters and any changes to
library-declared ones, an optional lock command, and node-group bookkeeping. These tests build
real node types through a small in-process library (mirroring how a real library registers nodes)
so the serializer's library/metadata lookups exercise the real code path instead of a mock.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from griptape_nodes.exe_types.core_types import Parameter, ParameterList, ParameterMode
from griptape_nodes.exe_types.local_objects import cache_outputs_for_egress
from griptape_nodes.exe_types.node_groups.base_node_group import BaseNodeGroup
from griptape_nodes.exe_types.node_groups.subflow_node_group import SubflowNodeGroup
from griptape_nodes.exe_types.node_types import (
    LOCAL_EXECUTION,
    BaseNode,
    DataNode,
    NodeDependencies,
    NodeResolutionState,
    aprocess_scope,
)
from griptape_nodes.node_library.library_registry import (
    LibraryMetadata,
    LibraryRegistry,
    LibrarySchema,
    NodeMetadata,
)
from griptape_nodes.retained_mode.events.connection_events import (
    CreateConnectionRequest,
    CreateConnectionResultSuccess,
    ListConnectionsForNodeRequest,
    ListConnectionsForNodeResultSuccess,
)
from griptape_nodes.retained_mode.events.context_events import (
    EnsureWorkflowAndFlowRequest,
    EnsureWorkflowAndFlowResultSuccess,
)
from griptape_nodes.retained_mode.events.execution_events import ExecuteNodeRequest, ExecuteNodeResultSuccess
from griptape_nodes.retained_mode.events.node_events import (
    CreateNodeRequest,
    CreateNodeResultSuccess,
    DeserializeNodeFromCommandsRequest,
    DeserializeNodeFromCommandsResultFailure,
    DeserializeNodeFromCommandsResultSuccess,
    SerializedNodeCommands,
    SerializeNodeToCommandsRequest,
    SerializeNodeToCommandsResultFailure,
    SerializeNodeToCommandsResultSuccess,
    SetLockNodeStateRequest,
    SetLockNodeStateResultSuccess,
)
from griptape_nodes.retained_mode.events.object_events import ClearAllObjectStateRequest
from griptape_nodes.retained_mode.events.parameter_events import (
    AddParameterGroupToNodeRequest,
    AddParameterGroupToNodeResultSuccess,
    AddParameterToNodeRequest,
    AddParameterToNodeResultFailure,
    AddParameterToNodeResultSuccess,
    AlterParameterDetailsRequest,
    MoveElementOnNodeRequest,
    MoveElementOnNodeResultFailure,
    MoveElementOnNodeResultSuccess,
    RemoveParameterFromNodeRequest,
    RemoveParameterFromNodeResultFailure,
    RemoveParameterFromNodeResultSuccess,
    ReorderParameterListItemRequest,
    ReorderParameterListItemResultFailure,
    SetParameterValueRequest,
    SetParameterValueResultSuccess,
)
from tests.workflow_context import bind, the_open_workflow

if TYPE_CHECKING:
    from collections.abc import Generator

    from griptape_nodes.retained_mode.engine import Engine

_LIBRARY_NAME = "Node Serialization Test Library"


class _TextNode(DataNode):
    """A node with one library-declared string parameter, for round-trip coverage."""

    def __init__(self, name: str, metadata: dict | None = None) -> None:
        super().__init__(name, metadata=metadata)
        self.add_parameter(
            Parameter(
                name="text",
                tooltip="Text value",
                type="str",
                default_value="hello",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY, ParameterMode.OUTPUT},
            )
        )

    def process(self) -> None:
        pass


class _MetadataDrivenNode(DataNode):
    """A node that rebuilds its dynamic parameters in ``__init__`` from its own metadata.

    A node following this pattern already carries those parameters by the time the create command
    replays, so serialization must not also emit an add for them.
    """

    def __init__(self, name: str, metadata: dict | None = None) -> None:
        super().__init__(name, metadata=metadata)
        for dynamic_name in self.metadata.get("dynamic_parameters") or []:
            self.add_parameter(
                Parameter(
                    name=dynamic_name,
                    tooltip="Dynamic value",
                    type="str",
                    default_value="",
                    allowed_modes={ParameterMode.PROPERTY},
                )
            )

    def process(self) -> None:
        pass


class _HookBuiltNode(DataNode):
    """A node that builds parameters from ``after_value_set`` as an input arrives.

    The dynamic-pipeline diffuser nodes follow this pattern. The parameters are not declared by the
    class, so ``__init__`` will not rebuild them, and the value replay will not either because
    ``initial_setup`` suppresses the hooks — serialization has to recreate them itself.
    """

    def __init__(self, name: str, metadata: dict | None = None) -> None:
        super().__init__(name, metadata=metadata)
        self.add_parameter(
            Parameter(
                name="count",
                tooltip="How many slots to build",
                type="int",
                default_value=0,
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        )

    def after_value_set(self, parameter: Parameter, value: Any) -> None:
        if parameter.name != "count":
            return
        for index in range(int(value)):
            slot_name = f"slot_{index}"
            if not self.does_name_exist(slot_name):
                self.add_parameter(
                    Parameter(
                        name=slot_name,
                        tooltip="Slot",
                        type="str",
                        default_value="",
                        allowed_modes={ParameterMode.PROPERTY},
                    )
                )

    def process(self) -> None:
        pass


class _RunGrownParameterNode(DataNode):
    """A node that adds a parameter while it runs and never removes it.

    Strict mode reports mid-run parameter mutation as a warning rather than an error, so a node is
    permitted to do this. A parameter that outlives the run is node shape rather than scratch:
    nothing tears it down, so every save after that run has to carry it.
    """

    def process(self) -> None:
        self.add_parameter(
            Parameter(
                name="grown",
                tooltip="Kept past the run",
                type="str",
                default_value="",
                allowed_modes={ParameterMode.PROPERTY},
            )
        )


class _ComputedValueNode(DataNode):
    """A node whose parameter value is computed rather than stored in parameter_values.

    Used to exercise serialize_all_parameter_values: the value is never "explicitly set" and its
    declared default is None, so the normal save condition never captures it.
    """

    def __init__(self, name: str, metadata: dict | None = None) -> None:
        super().__init__(name, metadata=metadata)
        self.add_parameter(
            Parameter(
                name="computed",
                tooltip="Computed value",
                type="str",
                default_value=None,
                allowed_modes={ParameterMode.PROPERTY},
            )
        )

    def _get_raw_parameter_value(self, param_name: str) -> Any:
        # The raw accessor is where "stored or computed" lives: it is what the engine reads for saving,
        # dispatch and events, and what the translating `get_parameter_value` is built on.
        if param_name == "computed":
            return "computed-value"
        return super()._get_raw_parameter_value(param_name)

    def process(self) -> None:
        pass


class _ListNode(DataNode):
    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            ParameterList(
                name="items",
                input_types=["str"],
                type="str",
                tooltip="",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        )

    def process(self) -> None:
        return None


class _DrivenListsNode(DataNode):
    """`values` follows the rows of `cases`."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        modes = {ParameterMode.INPUT, ParameterMode.PROPERTY}
        self.add_parameter(ParameterList(name="cases", type="str", tooltip="", allowed_modes=modes))
        self.add_parameter(ParameterList(name="values", type="str", tooltip="", allowed_modes=modes, driven_by="cases"))

    def process(self) -> None:
        return None


class _GroupNode(BaseNodeGroup):
    """Minimal concrete BaseNodeGroup (not a SubflowNodeGroup) for group-serialization coverage."""

    def run(self) -> None:
        pass

    def initialize(self) -> None:
        pass

    def process(self) -> None:
        return None


class _MinimalSubflowGroupNode(SubflowNodeGroup):
    """A SubflowNodeGroup that skips the real __init__'s subflow/publish-handler bookkeeping.

    Only isinstance(node, SubflowNodeGroup) matters for the contract under test (is_node_group),
    and the real __init__ reaches into engine-global registration machinery that a bare unit test
    has no reason to stand up. The execution_environment parameter is recreated by hand because
    on_serialize_node_to_commands reads it directly.
    """

    def __init__(self, name: str, metadata: dict | None = None) -> None:
        BaseNodeGroup.__init__(self, name, metadata)
        self.execution_environment = Parameter(
            name="execution_environment",
            tooltip="Environment that the group should execute in",
            type="str",
            default_value=LOCAL_EXECUTION,
            allowed_modes={ParameterMode.PROPERTY},
        )
        self.add_parameter(self.execution_environment)

    async def aprocess(self) -> None:
        return None

    def process(self) -> None:
        return None


@pytest.fixture
def library_name(engine: Engine) -> Generator[str, None, None]:
    """Register a small real library and push a workflow/flow context to create nodes in.

    LibraryRegistry is process-global, so it is cleared before and after in case another test
    (or a leftover default library) left state behind.
    """
    engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
    LibraryRegistry._clear()
    schema = LibrarySchema(
        name=_LIBRARY_NAME,
        library_schema_version=LibrarySchema.LATEST_SCHEMA_VERSION,
        metadata=LibraryMetadata(
            author="test", description="test", library_version="0.1.0", engine_version="0.0.0", tags=[]
        ),
        categories=[],
        nodes=[],
    )
    library = LibraryRegistry.generate_new_library(schema)
    library.register_new_node_type(_TextNode, NodeMetadata(category="test", description="d", display_name="Text"))
    library.register_new_node_type(
        _ComputedValueNode, NodeMetadata(category="test", description="d", display_name="Computed")
    )
    library.register_new_node_type(
        _MetadataDrivenNode, NodeMetadata(category="test", description="d", display_name="Metadata Driven")
    )
    library.register_new_node_type(
        _HookBuiltNode, NodeMetadata(category="test", description="d", display_name="Hook Built")
    )
    library.register_new_node_type(
        _RunGrownParameterNode, NodeMetadata(category="test", description="d", display_name="Run Grown")
    )
    library.register_new_node_type(_GroupNode, NodeMetadata(category="test", description="d", display_name="Group"))
    library.register_new_node_type(_ListNode, NodeMetadata(category="test", description="d", display_name="List"))
    library.register_new_node_type(
        _DrivenListsNode, NodeMetadata(category="test", description="d", display_name="Driven Lists")
    )
    opened = engine.handle_request(
        EnsureWorkflowAndFlowRequest(display_name="serialization_wf", flow_name="serialization_flow")
    )
    assert isinstance(opened, EnsureWorkflowAndFlowResultSuccess), opened
    bind(the_open_workflow(engine))
    try:
        yield _LIBRARY_NAME
    finally:
        LibraryRegistry._clear()


def _create_text_node(engine: Engine, library_name: str, node_name: str, **kwargs: object) -> str:
    result = engine.handle_request(
        CreateNodeRequest(node_type="_TextNode", specific_library_name=library_name, node_name=node_name, **kwargs)  # type: ignore[arg-type]
    )
    assert isinstance(result, CreateNodeResultSuccess), result
    return result.node_name


def _create_metadata_driven_node(engine: Engine, library_name: str, node_name: str, *dynamic_names: str) -> str:
    result = engine.handle_request(
        CreateNodeRequest(
            node_type="_MetadataDrivenNode",
            specific_library_name=library_name,
            node_name=node_name,
            metadata={"dynamic_parameters": list(dynamic_names)},
        )
    )
    assert isinstance(result, CreateNodeResultSuccess), result
    return result.node_name


def _serialize(engine: Engine, node_name: str) -> tuple[SerializeNodeToCommandsResultSuccess, dict]:
    """Serialize a node, returning the commands and the value pool its value commands key into."""
    unique_values: dict = {}
    serialize_result = engine.node_manager.on_serialize_node_to_commands(
        SerializeNodeToCommandsRequest(node_name=node_name, unique_parameter_uuid_to_values=unique_values),
        engine.current_workflow(),
    )
    assert isinstance(serialize_result, SerializeNodeToCommandsResultSuccess), serialize_result
    return serialize_result, unique_values


def _replay(engine: Engine, serialize_result: SerializeNodeToCommandsResultSuccess, unique_values: dict) -> BaseNode:
    """Replay a serialized node's commands and its saved values, and return the resulting node.

    Values travel separately from the element-modification commands, keyed by UUID into a pool the
    caller owns, so restoring them mirrors what FlowManager does on paste and workflow load.
    """
    deserialize_result = engine.handle_request(
        DeserializeNodeFromCommandsRequest(serialized_node_commands=serialize_result.serialized_node_commands)
    )
    assert isinstance(deserialize_result, DeserializeNodeFromCommandsResultSuccess), deserialize_result

    for indirect_command in serialize_result.set_parameter_value_commands:
        set_command = indirect_command.set_parameter_value_command
        set_command.value = unique_values[indirect_command.unique_value_uuid]
        set_command.node_name = deserialize_result.node_name
        set_result = engine.handle_request(set_command)
        assert isinstance(set_result, SetParameterValueResultSuccess), set_result

    new_node = engine.object_manager.get_object_by_name(deserialize_result.node_name)
    assert isinstance(new_node, BaseNode)
    return new_node


def _round_trip(engine: Engine, node_name: str) -> BaseNode:
    """Serialize a node and replay the result, the way duplicate and workflow load do."""
    serialize_result, unique_values = _serialize(engine, node_name)
    return _replay(engine, serialize_result, unique_values)


class TestSerializeNodeToCommandsBasics:
    """create_node_command carries the identity and placement info needed to recreate the node."""

    def test_create_node_command_carries_type_library_and_metadata(self, engine: Engine, library_name: str) -> None:
        node_name = _create_text_node(
            engine, library_name, "N1", metadata={"position": {"x": 100, "y": 200}, "custom_key": "custom_value"}
        )

        result = engine.node_manager.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(node_name=node_name), engine.current_workflow()
        )

        assert isinstance(result, SerializeNodeToCommandsResultSuccess)
        create_command = result.serialized_node_commands.create_node_command
        assert create_command.node_type == "_TextNode"
        assert create_command.specific_library_name == library_name
        assert create_command.metadata is not None
        assert create_command.metadata["position"] == {"x": 100, "y": 200}
        assert create_command.metadata["custom_key"] == "custom_value"

    def test_missing_node_name_with_empty_context_returns_failure(self, engine: Engine, library_name: str) -> None:  # noqa: ARG002
        result = engine.node_manager.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(node_name=None), engine.current_workflow()
        )

        assert isinstance(result, SerializeNodeToCommandsResultFailure)

    def test_unknown_node_name_returns_failure_not_an_exception(self, engine: Engine, library_name: str) -> None:  # noqa: ARG002
        result = engine.node_manager.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(node_name="DoesNotExist"), engine.current_workflow()
        )

        assert isinstance(result, SerializeNodeToCommandsResultFailure)

    def test_reference_node_broadcasts_no_events(
        self, engine: Engine, library_name: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        node_name = _create_text_node(engine, library_name, "N1")
        events: list[object] = []
        monkeypatch.setattr(engine.event_manager, "put_event", events.append)

        _serialize(engine, node_name)

        assert events == []


class TestElementModificationCommands:
    """User-defined parameters replay via AddParameterToNodeRequest; library ones only diff."""

    def test_user_defined_parameter_is_recreated_via_add_parameter_request(
        self, engine: Engine, library_name: str
    ) -> None:
        node_name = _create_text_node(engine, library_name, "N1")
        add_result = engine.handle_request(
            AddParameterToNodeRequest(
                node_name=node_name,
                parameter_name="extra",
                type="str",
                default_value="",
                tooltip="extra",
                is_user_defined=True,
            )
        )
        assert isinstance(add_result, AddParameterToNodeResultSuccess), add_result

        result = engine.node_manager.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(node_name=node_name), engine.current_workflow()
        )

        assert isinstance(result, SerializeNodeToCommandsResultSuccess)
        add_commands = [
            command
            for command in result.serialized_node_commands.element_modification_commands
            if isinstance(command, AddParameterToNodeRequest) and command.parameter_name == "extra"
        ]
        assert len(add_commands) == 1

    def test_user_defined_parameter_keeps_serializable_false_across_a_round_trip(
        self, engine: Engine, library_name: str
    ) -> None:
        node_name = _create_text_node(engine, library_name, "N1")
        add_result = engine.handle_request(
            AddParameterToNodeRequest(node_name=node_name, parameter_name="extra", tooltip="", serializable=False)
        )
        assert isinstance(add_result, AddParameterToNodeResultSuccess), add_result

        restored = _round_trip(engine, node_name)

        parameter = restored.get_parameter_by_name("extra")
        assert parameter is not None
        assert parameter.serializable is False

    def test_unchanged_library_parameter_is_not_re_added(self, engine: Engine, library_name: str) -> None:
        node_name = _create_text_node(engine, library_name, "N1")

        result = engine.node_manager.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(node_name=node_name), engine.current_workflow()
        )

        assert isinstance(result, SerializeNodeToCommandsResultSuccess)
        add_commands_for_text = [
            command
            for command in result.serialized_node_commands.element_modification_commands
            if isinstance(command, AddParameterToNodeRequest) and command.parameter_name == "text"
        ]
        assert add_commands_for_text == []

    def test_altered_library_parameter_details_survive_as_alter_command(
        self, engine: Engine, library_name: str
    ) -> None:
        node_name = _create_text_node(engine, library_name, "N1")
        engine.handle_request(
            AlterParameterDetailsRequest(
                node_name=node_name, parameter_name="text", tooltip="Changed tooltip", default_value="changed default"
            )
        )

        result = engine.node_manager.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(node_name=node_name), engine.current_workflow()
        )

        assert isinstance(result, SerializeNodeToCommandsResultSuccess)
        alter_commands = [
            command
            for command in result.serialized_node_commands.element_modification_commands
            if isinstance(command, AlterParameterDetailsRequest) and command.parameter_name == "text"
        ]
        assert len(alter_commands) == 1
        assert alter_commands[0].tooltip == "Changed tooltip"
        assert alter_commands[0].default_value == "changed default"

    def test_parameter_added_during_execution_is_left_out(self, engine: Engine, library_name: str) -> None:
        """A scratch parameter the node grew mid-run produces no command and no value.

        This is the reported case: resolving a reference image adds a uniquely-named parameter to
        feed the upload helper and removes it in the run's ``finally``. Duplicating while the run is
        in flight used to emit an alter against it, which finds no element on the recreated node and
        fails the whole deserialize. The copy should not carry the parameter at all.

        Serialized inside the scope because that is the only moment the case is reachable: the
        parameter is gone once the run ends, and the marker goes with it.
        """
        node_name = _create_text_node(engine, library_name, "N1")
        node = engine.object_manager.get_object_by_name(node_name)
        assert isinstance(node, BaseNode)
        with aprocess_scope():
            node.add_parameter(
                Parameter(
                    name="_scratch_upload",
                    tooltip="Transient",
                    type="str",
                    allowed_modes={ParameterMode.PROPERTY},
                )
            )
            set_result = engine.handle_request(
                SetParameterValueRequest(node_name=node_name, parameter_name="_scratch_upload", value="scratch")
            )
            assert isinstance(set_result, SetParameterValueResultSuccess), set_result
            serialize_result, unique_values = _serialize(engine, node_name)

        assert not [
            command
            for command in serialize_result.serialized_node_commands.element_modification_commands
            if getattr(command, "parameter_name", None) == "_scratch_upload"
        ]
        assert not [
            command
            for command in serialize_result.set_parameter_value_commands
            if command.set_parameter_value_command.parameter_name == "_scratch_upload"
        ]
        new_node = _replay(engine, serialize_result, unique_values)
        assert new_node.get_parameter_by_name("_scratch_upload") is None

    @pytest.mark.asyncio
    async def test_parameter_that_outlives_its_run_is_kept(self, engine: Engine, library_name: str) -> None:
        """A parameter added mid-run and never removed is node shape once the run ends.

        Driven through ``_hydrate_and_run_node_inner`` because that function owns the aprocess
        scope, and the scope's lifetime is the marker's whole meaning. Without the run-end reset the
        node stays flagged for good, and the parameter plus its value drop out of every later save.
        """
        create_result = engine.handle_request(
            CreateNodeRequest(node_type="_RunGrownParameterNode", specific_library_name=library_name, node_name="R1")
        )
        assert isinstance(create_result, CreateNodeResultSuccess), create_result
        node_name = create_result.node_name
        node = engine.object_manager.get_object_by_name(node_name)
        assert isinstance(node, BaseNode)

        execute_result = await engine.node_manager._hydrate_and_run_node_inner(
            node, ExecuteNodeRequest(node_name=node_name)
        )
        assert isinstance(execute_result, ExecuteNodeResultSuccess), execute_result
        assert node.get_parameter_by_name("grown") is not None
        assert "grown" not in node.parameters_added_during_execution

        set_result = engine.handle_request(
            SetParameterValueRequest(node_name=node_name, parameter_name="grown", value="kept text")
        )
        assert isinstance(set_result, SetParameterValueResultSuccess), set_result

        new_node = _round_trip(engine, node_name)
        assert new_node.get_parameter_by_name("grown") is not None
        assert new_node.get_parameter_value("grown") == "kept text"

    def test_request_driven_parameter_added_mid_run_is_kept(self, engine: Engine, library_name: str) -> None:
        """A parameter added by request mid-run is node shape, not scratch.

        The request path is the sanctioned way to mutate parameters during a run, because it syncs
        the parameter back to the orchestrator; scratch state never does. ``is_user_defined=False``
        is what reaches the markers at all, since a user-defined parameter takes the add branch at
        the top of the serialize chain regardless of them.
        """
        node_name = _create_text_node(engine, library_name, "N1")
        with aprocess_scope():
            add_result = engine.handle_request(
                AddParameterToNodeRequest(
                    node_name=node_name,
                    parameter_name="synced",
                    type="str",
                    default_value="",
                    tooltip="synced",
                    is_user_defined=False,
                )
            )
            assert isinstance(add_result, AddParameterToNodeResultSuccess), add_result
            set_result = engine.handle_request(
                SetParameterValueRequest(node_name=node_name, parameter_name="synced", value="synced text")
            )
            assert isinstance(set_result, SetParameterValueResultSuccess), set_result

        new_node = _round_trip(engine, node_name)
        assert new_node.get_parameter_by_name("synced") is not None
        assert new_node.get_parameter_value("synced") == "synced text"

    def test_metadata_driven_parameters_are_not_added_twice(self, engine: Engine, library_name: str) -> None:
        """A node rebuilding its dynamic parameters in ``__init__`` keeps the same parameter names.

        ``__init__`` recreates them from the metadata the create command carries, so an add would
        collide with the parameter already there and rename it to ``<name>_1``.
        """
        node_name = _create_metadata_driven_node(engine, library_name, "MD1", "prompt_1")
        node = engine.object_manager.get_object_by_name(node_name)
        assert isinstance(node, BaseNode)
        names_before = [parameter.name for parameter in node.parameters]
        assert "prompt_1" in names_before

        result = engine.node_manager.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(node_name=node_name), engine.current_workflow()
        )

        assert isinstance(result, SerializeNodeToCommandsResultSuccess)
        assert not [
            command
            for command in result.serialized_node_commands.element_modification_commands
            if isinstance(command, AddParameterToNodeRequest) and command.parameter_name == "prompt_1"
        ]
        new_node = _round_trip(engine, node_name)
        assert [parameter.name for parameter in new_node.parameters] == names_before

    def test_metadata_driven_parameter_value_survives_the_round_trip(self, engine: Engine, library_name: str) -> None:
        """A value set on a metadata-driven parameter is saved, since the copy has somewhere to put it.

        The reference instance is built with metadata narrowed to library and node_type, so it lacks
        this parameter even though the recreated node has it. Reading that absence as "the copy will
        not have it either" drops the value on every save, not just on paste.
        """
        node_name = _create_metadata_driven_node(engine, library_name, "MD1", "prompt_1")
        set_result = engine.handle_request(
            SetParameterValueRequest(node_name=node_name, parameter_name="prompt_1", value="a typed prompt")
        )
        assert isinstance(set_result, SetParameterValueResultSuccess), set_result

        new_node = _round_trip(engine, node_name)

        assert new_node.get_parameter_value("prompt_1") == "a typed prompt"

    def test_hook_built_parameter_and_its_value_survive_the_round_trip(self, engine: Engine, library_name: str) -> None:
        """A parameter built from a value hook is recreated by an add, carrying its value.

        Neither ``__init__`` nor the value replay rebuilds it — the replay sets values with
        ``initial_setup``, which suppresses the very hook that would have built it — so leaving it
        out would drop both the parameter and whatever the artist typed into it.
        """
        create = engine.handle_request(
            CreateNodeRequest(node_type="_HookBuiltNode", specific_library_name=library_name, node_name="H1")
        )
        assert isinstance(create, CreateNodeResultSuccess), create
        node_name = create.node_name
        for parameter_name, value in (("count", 2), ("slot_0", "typed A")):
            set_result = engine.handle_request(
                SetParameterValueRequest(node_name=node_name, parameter_name=parameter_name, value=value)
            )
            assert isinstance(set_result, SetParameterValueResultSuccess), set_result

        new_node = _round_trip(engine, node_name)

        assert [parameter.name for parameter in new_node.parameters] == [
            "exec_in",
            "exec_out",
            "count",
            "slot_0",
            "slot_1",
        ]
        assert new_node.get_parameter_value("slot_0") == "typed A"

    def test_metadata_driven_parameter_alteration_survives_the_round_trip(
        self, engine: Engine, library_name: str
    ) -> None:
        """An edit to a metadata-driven parameter's details is saved, for the same reason."""
        node_name = _create_metadata_driven_node(engine, library_name, "MD1", "prompt_1")
        engine.handle_request(
            AlterParameterDetailsRequest(node_name=node_name, parameter_name="prompt_1", tooltip="Retitled")
        )

        new_node = _round_trip(engine, node_name)

        altered = new_node.get_parameter_by_name("prompt_1")
        assert altered is not None
        assert altered.tooltip == "Retitled"


class TestMoveElementOnNode:
    """A top-level parameter moves in place, keeps its wiring and value, and stays moved after a reload."""

    @staticmethod
    def _add_parameter(engine: Engine, node_name: str, parameter_name: str) -> None:
        result = engine.handle_request(
            AddParameterToNodeRequest(
                node_name=node_name,
                parameter_name=parameter_name,
                type="str",
                input_types=["str"],
                default_value="",
                tooltip=parameter_name,
                is_user_defined=True,
            )
        )
        assert isinstance(result, AddParameterToNodeResultSuccess), result

    @staticmethod
    def _order(node: BaseNode) -> list[str]:
        return [child.name for child in node.root_ui_element.children]

    def test_moved_parameter_keeps_its_connection_and_value(self, engine: Engine, library_name: str) -> None:
        node_name = _create_text_node(engine, library_name, "N1")
        source = _create_text_node(engine, library_name, "Source")
        self._add_parameter(engine, node_name, "first")
        self._add_parameter(engine, node_name, "second")
        connected = engine.handle_request(
            CreateConnectionRequest(
                source_node_name=source,
                source_parameter_name="text",
                target_node_name=node_name,
                target_parameter_name="second",
            )
        )
        assert isinstance(connected, CreateConnectionResultSuccess), connected
        set_result = engine.handle_request(
            SetParameterValueRequest(parameter_name="first", node_name=node_name, value="kept")
        )
        assert isinstance(set_result, SetParameterValueResultSuccess), set_result

        node = engine.node_manager.get_node_by_name(node_name)
        expected = self._order(node)
        expected.remove("second")
        expected.insert(expected.index("text"), "second")

        moved = engine.handle_request(
            MoveElementOnNodeRequest(element_name="second", to_index=expected.index("second"), node_name=node_name)
        )

        assert isinstance(moved, MoveElementOnNodeResultSuccess), moved
        assert moved.element_order == expected
        assert self._order(node) == expected
        assert node.get_parameter_value("first") == "kept"
        connections = engine.handle_request(ListConnectionsForNodeRequest(node_name=node_name))
        assert isinstance(connections, ListConnectionsForNodeResultSuccess)
        assert [connection.target_parameter_name for connection in connections.incoming_connections] == ["second"]

    @pytest.mark.parametrize(
        ("element_name", "offset_from_end"),
        [("missing", -1), ("text", 0)],
    )
    def test_an_unknown_element_or_out_of_range_position_fails(
        self, engine: Engine, library_name: str, element_name: str, offset_from_end: int
    ) -> None:
        node_name = _create_text_node(engine, library_name, "N1")
        node = engine.node_manager.get_node_by_name(node_name)
        to_index = len(self._order(node)) + offset_from_end

        moved = engine.handle_request(
            MoveElementOnNodeRequest(element_name=element_name, to_index=to_index, node_name=node_name)
        )

        assert isinstance(moved, MoveElementOnNodeResultFailure)

    def test_a_negative_position_fails(self, engine: Engine, library_name: str) -> None:
        node_name = _create_text_node(engine, library_name, "N1")

        moved = engine.handle_request(MoveElementOnNodeRequest(element_name="text", to_index=-1, node_name=node_name))

        assert isinstance(moved, MoveElementOnNodeResultFailure)

    def test_moved_order_survives_a_round_trip(self, engine: Engine, library_name: str) -> None:
        node_name = _create_text_node(engine, library_name, "N1")
        self._add_parameter(engine, node_name, "first")
        self._add_parameter(engine, node_name, "second")
        engine.handle_request(MoveElementOnNodeRequest(element_name="second", to_index=0, node_name=node_name))
        engine.handle_request(MoveElementOnNodeRequest(element_name="first", to_index=1, node_name=node_name))
        saved_order = self._order(engine.node_manager.get_node_by_name(node_name))

        new_node = _round_trip(engine, node_name)

        assert saved_order[:2] == ["second", "first"]
        assert self._order(new_node) == saved_order

    def test_moved_group_order_survives_a_round_trip(self, engine: Engine, library_name: str) -> None:
        node_name = _create_text_node(engine, library_name, "N1")
        grouped = engine.handle_request(AddParameterGroupToNodeRequest(group_name="grp", node_name=node_name))
        assert isinstance(grouped, AddParameterGroupToNodeResultSuccess), grouped
        self._add_parameter(engine, node_name, "first")
        node = engine.node_manager.get_node_by_name(node_name)
        last = len(self._order(node)) - 1
        engine.handle_request(MoveElementOnNodeRequest(element_name="grp", to_index=last, node_name=node_name))
        saved_order = self._order(node)

        new_node = _round_trip(engine, node_name)

        assert saved_order[-2:] == ["first", "grp"]
        assert self._order(new_node) == saved_order

    def test_order_survives_when_the_reference_lacks_a_metadata_parameter(
        self, engine: Engine, library_name: str
    ) -> None:
        node_name = _create_metadata_driven_node(engine, library_name, "N1", "dyn_a", "dyn_b")
        self._add_parameter(engine, node_name, "first")
        engine.handle_request(MoveElementOnNodeRequest(element_name="dyn_b", to_index=0, node_name=node_name))
        engine.handle_request(MoveElementOnNodeRequest(element_name="first", to_index=1, node_name=node_name))
        saved_order = self._order(engine.node_manager.get_node_by_name(node_name))

        new_node = _round_trip(engine, node_name)

        assert saved_order[:2] == ["dyn_b", "first"]
        assert self._order(new_node) == saved_order

    def test_saved_moves_name_no_node(self, engine: Engine, library_name: str) -> None:
        node_name = _create_text_node(engine, library_name, "N1")
        self._add_parameter(engine, node_name, "first")
        engine.handle_request(MoveElementOnNodeRequest(element_name="first", to_index=0, node_name=node_name))

        serialize_result, _ = _serialize(engine, node_name)

        moves = [
            command
            for command in serialize_result.serialized_node_commands.element_modification_commands
            if isinstance(command, MoveElementOnNodeRequest)
        ]
        assert [(move.element_name, move.to_index, move.node_name) for move in moves] == [("first", 0, None)]

    def test_an_element_inside_a_group_fails(self, engine: Engine, library_name: str) -> None:
        node_name = _create_text_node(engine, library_name, "N1")
        engine.handle_request(AddParameterGroupToNodeRequest(group_name="grp", node_name=node_name))
        added = engine.handle_request(
            AddParameterToNodeRequest(
                node_name=node_name, parameter_name="inner", type="str", tooltip="inner", parent_element_name="grp"
            )
        )
        assert isinstance(added, AddParameterToNodeResultSuccess), added

        moved = engine.handle_request(MoveElementOnNodeRequest(element_name="inner", to_index=0, node_name=node_name))

        assert isinstance(moved, MoveElementOnNodeResultFailure)

    def test_a_locked_node_fails(self, engine: Engine, library_name: str) -> None:
        node_name = _create_text_node(engine, library_name, "N1")
        engine.handle_request(SetLockNodeStateRequest(node_name=node_name, lock=True))

        moved = engine.handle_request(MoveElementOnNodeRequest(element_name="text", to_index=0, node_name=node_name))

        assert isinstance(moved, MoveElementOnNodeResultFailure)

    def test_unmoved_node_saves_no_moves(self, engine: Engine, library_name: str) -> None:
        node_name = _create_text_node(engine, library_name, "N1")
        self._add_parameter(engine, node_name, "first")

        serialize_result, _ = _serialize(engine, node_name)

        commands = serialize_result.serialized_node_commands.element_modification_commands
        assert not any(isinstance(command, MoveElementOnNodeRequest) for command in commands)


class TestLockState:
    """lock_node_command is emitted only when the live node is actually locked."""

    def test_locked_node_emits_lock_command(self, engine: Engine, library_name: str) -> None:
        node_name = _create_text_node(engine, library_name, "N1")
        lock_result = engine.handle_request(SetLockNodeStateRequest(node_name=node_name, lock=True))
        assert isinstance(lock_result, SetLockNodeStateResultSuccess), lock_result

        result = engine.node_manager.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(node_name=node_name), engine.current_workflow()
        )

        assert isinstance(result, SerializeNodeToCommandsResultSuccess)
        lock_command = result.serialized_node_commands.lock_node_command
        assert lock_command is not None
        assert lock_command.lock is True

    def test_unlocked_node_emits_no_lock_command(self, engine: Engine, library_name: str) -> None:
        node_name = _create_text_node(engine, library_name, "N1")

        result = engine.node_manager.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(node_name=node_name), engine.current_workflow()
        )

        assert isinstance(result, SerializeNodeToCommandsResultSuccess)
        assert result.serialized_node_commands.lock_node_command is None

    @pytest.mark.parametrize(
        ("resolved_while_locked", "expected_state"),
        [
            pytest.param(True, NodeResolutionState.UNRESOLVED, id="resolved-by-passing-through"),
            pytest.param(False, NodeResolutionState.RESOLVED, id="resolved-by-executing"),
        ],
    )
    def test_locked_resolved_node_saves_resolved_only_if_it_executed(
        self,
        engine: Engine,
        library_name: str,
        *,
        resolved_while_locked: bool,
        expected_state: NodeResolutionState,
    ) -> None:
        node_name = _create_text_node(engine, library_name, "N1")
        engine.handle_request(SetLockNodeStateRequest(node_name=node_name, lock=True))
        node = engine.node_manager.get_node_by_name(node_name)
        node.state = NodeResolutionState.RESOLVED
        node.resolved_while_locked = resolved_while_locked

        result, _ = _serialize(engine, node_name)

        assert result.serialized_node_commands.lock_node_command is not None
        assert result.serialized_node_commands.create_node_command.resolution == expected_state.value


class TestNodeUuid:
    """node_uuid names a node within a serialization, so the same workflow always serializes the same."""

    def test_a_node_is_named_by_its_own_name_every_time(self, engine: Engine, library_name: str) -> None:
        node_name = _create_text_node(engine, library_name, "N1")

        first = engine.node_manager.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(node_name=node_name), engine.current_workflow()
        )
        second = engine.node_manager.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(node_name=node_name), engine.current_workflow()
        )

        assert isinstance(first, SerializeNodeToCommandsResultSuccess)
        assert isinstance(second, SerializeNodeToCommandsResultSuccess)
        assert first.serialized_node_commands.node_uuid == node_name
        assert second.serialized_node_commands.node_uuid == node_name


class TestParameterValueSerializationMode:
    """The value pool holds each value's encoded form, whatever ``use_pickling`` says."""

    @pytest.mark.parametrize("use_pickling", [True, False])
    def test_pool_holds_encoded_values(self, engine: Engine, library_name: str, *, use_pickling: bool) -> None:
        node_name = _create_text_node(engine, library_name, "N1")

        unique_values: dict = {}
        result = engine.node_manager.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(
                node_name=node_name, use_pickling=use_pickling, unique_parameter_uuid_to_values=unique_values
            ),
            engine.current_workflow(),
        )

        assert isinstance(result, SerializeNodeToCommandsResultSuccess)
        assert len(unique_values) >= 1
        assert all(value == "hello" for value in unique_values.values())

    def test_serialize_all_parameter_values_includes_values_not_otherwise_saved(
        self, engine: Engine, library_name: str
    ) -> None:
        """serialize_all_parameter_values=True captures a value the normal save condition would skip.

        _ComputedValueNode's 'computed' parameter is never explicitly set and its declared default
        is None, so the ordinary explicitly-set-or-matches-default rule finds nothing to save. The
        flag forces handle_parameter_value_saving to capture it anyway.
        """
        result_create = engine.handle_request(
            CreateNodeRequest(node_type="_ComputedValueNode", specific_library_name=library_name, node_name="C1")
        )
        assert isinstance(result_create, CreateNodeResultSuccess), result_create

        without_flag = engine.node_manager.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(node_name="C1", serialize_all_parameter_values=False),
            engine.current_workflow(),
        )
        with_flag = engine.node_manager.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(node_name="C1", serialize_all_parameter_values=True),
            engine.current_workflow(),
        )

        assert isinstance(without_flag, SerializeNodeToCommandsResultSuccess)
        assert isinstance(with_flag, SerializeNodeToCommandsResultSuccess)
        assert without_flag.set_parameter_value_commands == []
        assert len(with_flag.set_parameter_value_commands) == 1


class TestDeserializeNodeFromCommands:
    """on_deserialize_node_from_commands replays a SerializedNodeCommands into a live node."""

    def test_deserialize_recreates_node_type_library_and_metadata(self, engine: Engine, library_name: str) -> None:
        node_name = _create_text_node(engine, library_name, "N1", metadata={"position": {"x": 1, "y": 2}})
        serialize_result = engine.node_manager.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(node_name=node_name), engine.current_workflow()
        )
        assert isinstance(serialize_result, SerializeNodeToCommandsResultSuccess)

        result = engine.node_manager.on_deserialize_node_from_commands(
            DeserializeNodeFromCommandsRequest(serialized_node_commands=serialize_result.serialized_node_commands),
            engine.current_workflow(),
        )

        assert isinstance(result, DeserializeNodeFromCommandsResultSuccess)
        new_node = engine.node_manager.get_node_by_name(result.node_name)
        assert type(new_node) is _TextNode
        assert new_node.metadata["position"] == {"x": 1, "y": 2}

    def test_deserialize_assigns_fresh_unique_name_on_collision(self, engine: Engine, library_name: str) -> None:
        node_name = _create_text_node(engine, library_name, "N1")
        serialize_result = engine.node_manager.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(node_name=node_name), engine.current_workflow()
        )
        assert isinstance(serialize_result, SerializeNodeToCommandsResultSuccess)

        result = engine.node_manager.on_deserialize_node_from_commands(
            DeserializeNodeFromCommandsRequest(serialized_node_commands=serialize_result.serialized_node_commands),
            engine.current_workflow(),
        )

        assert isinstance(result, DeserializeNodeFromCommandsResultSuccess)
        assert result.node_name != node_name
        # The original must still exist untouched.
        assert engine.node_manager.get_node_by_name(node_name) is not None

    def test_deserialize_recreates_user_defined_parameter_on_the_new_node(
        self, engine: Engine, library_name: str
    ) -> None:
        node_name = _create_text_node(engine, library_name, "N1")
        engine.handle_request(
            AddParameterToNodeRequest(
                node_name=node_name,
                parameter_name="extra",
                type="str",
                default_value="",
                tooltip="extra",
                is_user_defined=True,
            )
        )
        serialize_result = engine.node_manager.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(node_name=node_name), engine.current_workflow()
        )
        assert isinstance(serialize_result, SerializeNodeToCommandsResultSuccess)

        result = engine.node_manager.on_deserialize_node_from_commands(
            DeserializeNodeFromCommandsRequest(serialized_node_commands=serialize_result.serialized_node_commands),
            engine.current_workflow(),
        )

        assert isinstance(result, DeserializeNodeFromCommandsResultSuccess)
        new_node = engine.node_manager.get_node_by_name(result.node_name)
        assert new_node.get_parameter_by_name("extra") is not None

    def test_deserialize_failure_cleans_up_the_partially_created_node(self, engine: Engine, library_name: str) -> None:
        """A failing element command must not leave a half-built node behind."""
        serialized = SerializedNodeCommands(
            create_node_command=CreateNodeRequest(
                node_type="_TextNode", specific_library_name=library_name, node_name="WillFail"
            ),
            element_modification_commands=[
                # parent_container_name is only checked when initial_setup is False; the real
                # serializer always sets initial_setup=True, so this is a hand-built failure case
                # rather than something the serializer itself would ever emit.
                AddParameterToNodeRequest(
                    node_name="WillFail",
                    parameter_name="extra",
                    type="str",
                    parent_container_name="NoSuchContainer",
                    initial_setup=False,
                )
            ],
            node_dependencies=NodeDependencies(),
        )

        result = engine.node_manager.on_deserialize_node_from_commands(
            DeserializeNodeFromCommandsRequest(serialized_node_commands=serialized),
            engine.current_workflow(),
        )

        assert isinstance(result, DeserializeNodeFromCommandsResultFailure)
        with pytest.raises(ValueError, match="not found"):
            engine.node_manager.get_node_by_name("WillFail")


class TestSerializeGroupWithChildren:
    """_serialize_group_with_children orders the group before its children and links them by UUID."""

    def test_group_and_children_are_both_serialized_with_parent_uuid_embedded(
        self, engine: Engine, library_name: str
    ) -> None:
        group_result = engine.handle_request(
            CreateNodeRequest(node_type="_GroupNode", specific_library_name=library_name, node_name="G1")
        )
        assert isinstance(group_result, CreateNodeResultSuccess), group_result
        _create_text_node(engine, library_name, "Child1", parent_group_name="G1")
        group_node = engine.node_manager.get_node_by_name("G1")
        assert isinstance(group_node, BaseNodeGroup)

        from griptape_nodes.retained_mode.events.node_events import SerializedParameterValueTracker

        group_serialization = engine.node_manager._serialize_group_with_children(
            engine.current_workflow(), group_node, {}, SerializedParameterValueTracker()
        )

        assert len(group_serialization.child_commands) == 1
        child_command = group_serialization.child_commands[0]
        assert child_command.create_node_command.metadata is not None
        assert group_serialization.group_command is not None
        assert (
            child_command.create_node_command.metadata["_parent_group_uuid"]
            == group_serialization.group_command.node_uuid
        )
        assert child_command.node_uuid in group_serialization.child_uuids

    def test_serialize_all_parameter_values_reaches_the_group_and_its_children(
        self, engine: Engine, library_name: str
    ) -> None:
        """The all-values flag must not stop at the group; children are serialized by sub-requests.

        _ComputedValueNode's 'computed' parameter is never explicitly set and its declared default
        is None, so the ordinary save condition records nothing for it. A caller asking for all
        parameter values must get it whether the node is serialized directly or as a group child.
        """
        group_result = engine.handle_request(
            CreateNodeRequest(node_type="_GroupNode", specific_library_name=library_name, node_name="G1")
        )
        assert isinstance(group_result, CreateNodeResultSuccess), group_result
        child_result = engine.handle_request(
            CreateNodeRequest(
                node_type="_ComputedValueNode",
                specific_library_name=library_name,
                node_name="C1",
                parent_group_name="G1",
            )
        )
        assert isinstance(child_result, CreateNodeResultSuccess), child_result
        group_node = engine.node_manager.get_node_by_name("G1")
        assert isinstance(group_node, BaseNodeGroup)

        from griptape_nodes.retained_mode.events.node_events import SerializedParameterValueTracker

        without_flag = engine.node_manager._serialize_group_with_children(
            engine.current_workflow(),
            group_node,
            {},
            SerializedParameterValueTracker(),
            serialize_all_parameter_values=False,
        )
        with_flag = engine.node_manager._serialize_group_with_children(
            engine.current_workflow(),
            group_node,
            {},
            SerializedParameterValueTracker(),
            serialize_all_parameter_values=True,
        )

        child_uuid_without_flag = without_flag.child_commands[0].node_uuid
        child_uuid_with_flag = with_flag.child_commands[0].node_uuid
        assert without_flag.child_parameter_commands[child_uuid_without_flag] == []
        assert len(with_flag.child_parameter_commands[child_uuid_with_flag]) == 1

    def test_subflow_name_is_dropped_for_copy_paste(self, engine: Engine, library_name: str) -> None:
        group_result = engine.handle_request(
            CreateNodeRequest(node_type="_GroupNode", specific_library_name=library_name, node_name="G1")
        )
        assert isinstance(group_result, CreateNodeResultSuccess), group_result
        group_node = engine.node_manager.get_node_by_name("G1")
        assert isinstance(group_node, BaseNodeGroup)
        group_node.metadata["subflow_name"] = "SomeSubflow"

        from griptape_nodes.retained_mode.events.node_events import SerializedParameterValueTracker

        group_serialization = engine.node_manager._serialize_group_with_children(
            engine.current_workflow(), group_node, {}, SerializedParameterValueTracker()
        )

        assert group_serialization.group_command is not None
        assert group_serialization.group_command.create_node_command.metadata is not None
        assert "subflow_name" not in group_serialization.group_command.create_node_command.metadata

    def test_subflow_name_is_kept_when_workflow_save_requests_it(self, engine: Engine, library_name: str) -> None:
        group_result = engine.handle_request(
            CreateNodeRequest(node_type="_GroupNode", specific_library_name=library_name, node_name="G1")
        )
        assert isinstance(group_result, CreateNodeResultSuccess), group_result
        group_node = engine.node_manager.get_node_by_name("G1")
        group_node.metadata["subflow_name"] = "SomeSubflow"

        result = engine.node_manager.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(node_name="G1", include_existing_subflow_in_group=True),
            engine.current_workflow(),
        )

        assert isinstance(result, SerializeNodeToCommandsResultSuccess)
        metadata = result.serialized_node_commands.create_node_command.metadata
        assert metadata is not None
        assert metadata["subflow_name"] == "SomeSubflow"

    def test_is_node_group_false_for_a_plain_base_node_group(self, engine: Engine, library_name: str) -> None:
        """is_node_group is reserved for SubflowNodeGroup; a plain BaseNodeGroup is not one."""
        group_result = engine.handle_request(
            CreateNodeRequest(node_type="_GroupNode", specific_library_name=library_name, node_name="G1")
        )
        assert isinstance(group_result, CreateNodeResultSuccess), group_result

        result = engine.node_manager.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(node_name="G1"), engine.current_workflow()
        )

        assert isinstance(result, SerializeNodeToCommandsResultSuccess)
        assert result.serialized_node_commands.is_node_group is False

    def test_is_node_group_true_for_a_subflow_node_group(self, engine: Engine, library_name: str) -> None:
        node = _MinimalSubflowGroupNode(
            name="SG1", metadata={"library": library_name, "node_type": "_MinimalSubflowGroupNode"}
        )
        engine.object_manager.add_object_by_name_in(engine.current_workflow(), node.name, node)
        engine.flow_manager.get_flow_by_name("serialization_flow").add_node(node)

        result = engine.node_manager.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(node_name="SG1"), engine.current_workflow()
        )

        assert isinstance(result, SerializeNodeToCommandsResultSuccess)
        assert result.serialized_node_commands.is_node_group is True


class TestLocalObjectIdentityIsNeverCopied:
    """Duplicate, paste, and saved files all rebuild nodes from serialized commands.

    A clone carrying the original's `local_object_source` would displace and free the original's
    still-referenced held objects on its first park, so the identity is stripped at serialization and the
    deserialized node mints its own.
    """

    def test_creating_a_node_with_a_supplied_identity_mints_a_fresh_one(
        self, engine: Engine, library_name: str
    ) -> None:
        """A client cannot hand a node someone else's cache identity, because metadata no longer carries it.

        Node metadata is readable over the bus. While the identity lived in it, every write path needed its
        own strip; as an attribute there is nothing for a replayed copy to poison.
        """
        original_name = _create_text_node(engine, library_name, "Original")
        original = engine.node_manager.get_node_by_name(original_name)

        clone_name = _create_text_node(engine, library_name, "Clone", metadata=dict(original.metadata))
        clone = engine.node_manager.get_node_by_name(clone_name)

        assert clone.local_object_source != original.local_object_source

    def test_a_pasted_node_gets_its_own_identity(self, engine: Engine, library_name: str) -> None:
        node_name = _create_text_node(engine, library_name, "Original")
        original = engine.node_manager.get_node_by_name(node_name)

        serialize_result = engine.node_manager.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(node_name=node_name), engine.current_workflow()
        )
        assert isinstance(serialize_result, SerializeNodeToCommandsResultSuccess)
        create_command = serialize_result.serialized_node_commands.create_node_command
        assert create_command.metadata is not None

        paste_result = engine.node_manager.on_deserialize_node_from_commands(
            DeserializeNodeFromCommandsRequest(serialized_node_commands=serialize_result.serialized_node_commands),
            engine.current_workflow(),
        )
        assert isinstance(paste_result, DeserializeNodeFromCommandsResultSuccess)
        clone = engine.node_manager.get_node_by_name(paste_result.node_name)

        assert clone.local_object_source != original.local_object_source

    def test_a_pasted_nodes_first_park_leaves_the_originals_object_alone(
        self, engine: Engine, library_name: str
    ) -> None:
        node_name = _create_text_node(engine, library_name, "Original")
        original = engine.node_manager.get_node_by_name(node_name)

        serialize_result = engine.node_manager.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(node_name=node_name), engine.current_workflow()
        )
        assert isinstance(serialize_result, SerializeNodeToCommandsResultSuccess)
        paste_result = engine.node_manager.on_deserialize_node_from_commands(
            DeserializeNodeFromCommandsRequest(serialized_node_commands=serialize_result.serialized_node_commands),
            engine.current_workflow(),
        )
        assert isinstance(paste_result, DeserializeNodeFromCommandsResultSuccess)
        clone = engine.node_manager.get_node_by_name(paste_result.node_name)

        # The identity was fixed at construction, so the parks can come after the round trip.
        released: list[str] = []
        for node in (original, clone):
            node.add_parameter(
                Parameter(
                    name="pipe",
                    output_type="Pipe",
                    serializable=False,
                    tooltip="",
                    on_local_object_drop=released.append,
                )
            )
        original.parameter_output_values["pipe"] = object()
        key = cache_outputs_for_egress(original.parameter_output_values, node=original)["pipe"]["key"]

        clone.parameter_output_values["pipe"] = object()
        cache_outputs_for_egress(clone.parameter_output_values, node=clone)

        assert released == []
        assert engine.resource_manager.get_local_object(key, owner=original.local_objects.owner) is not None


class TestAListRoundTrip:
    """A list keeps no value of its own, so its rows alone have to carry it through a save."""

    def test_its_items_come_back(self, engine: Engine, library_name: str) -> None:
        result = engine.handle_request(
            CreateNodeRequest(node_type="_ListNode", specific_library_name=library_name, node_name="Lister")
        )
        assert isinstance(result, CreateNodeResultSuccess), result
        set_result = engine.handle_request(
            SetParameterValueRequest(node_name="Lister", parameter_name="items", value=["a", "b"])
        )
        assert isinstance(set_result, SetParameterValueResultSuccess), set_result

        copy = _round_trip(engine, "Lister")

        assert copy.get_parameter_value("items") == ["a", "b"]
        assert "items" not in copy.parameter_values


class TestADrivenListThroughTheEngine:
    """The driven rows have to survive a save and reload, and the requests that would break the pairing are refused."""

    @staticmethod
    def _create(engine: Engine, library_name: str) -> str:
        result = engine.handle_request(
            CreateNodeRequest(node_type="_DrivenListsNode", specific_library_name=library_name, node_name="Driven")
        )
        assert isinstance(result, CreateNodeResultSuccess), result
        set_result = engine.handle_request(
            SetParameterValueRequest(node_name="Driven", parameter_name="cases", value=["a", "b"])
        )
        assert isinstance(set_result, SetParameterValueResultSuccess), set_result
        return result.node_name

    @staticmethod
    def _row_names(node: BaseNode, list_name: str) -> list[str]:
        lst = node.get_parameter_by_name(list_name)
        assert isinstance(lst, ParameterList)
        return [row.name for row in lst.get_child_parameters()]

    def test_a_reload_keeps_the_same_rows_and_values_and_adds_none(self, engine: Engine, library_name: str) -> None:
        node_name = self._create(engine, library_name)
        original = engine.object_manager.get_object_by_name(node_name)
        assert isinstance(original, BaseNode)
        first_value_row, second_value_row = self._row_names(original, "values")
        original.set_parameter_value(first_value_row, "one")
        original.set_parameter_value(second_value_row, "two")

        copy = _round_trip(engine, node_name)

        assert self._row_names(copy, "values") == [first_value_row, second_value_row]
        assert self._row_names(copy, "cases") == self._row_names(original, "cases")
        assert copy.get_parameter_value(first_value_row) == "one"
        assert copy.get_parameter_value(second_value_row) == "two"

    def test_the_requests_that_would_break_the_pairing_are_refused(self, engine: Engine, library_name: str) -> None:
        node_name = self._create(engine, library_name)
        node = engine.object_manager.get_object_by_name(node_name)
        assert isinstance(node, BaseNode)
        row = self._row_names(node, "values")[0]

        added = engine.handle_request(AddParameterToNodeRequest(node_name=node_name, parent_container_name="values"))
        removed = engine.handle_request(RemoveParameterFromNodeRequest(parameter_name=row, node_name=node_name))
        reordered = engine.handle_request(
            ReorderParameterListItemRequest(parameter_list_name="values", from_index=0, to_index=1, node_name=node_name)
        )

        assert isinstance(added, AddParameterToNodeResultFailure)
        assert isinstance(removed, RemoveParameterFromNodeResultFailure)
        assert isinstance(reordered, ReorderParameterListItemResultFailure)
        assert len(self._row_names(node, "values")) == 2  # noqa: PLR2004

    def test_removing_a_driver_row_removes_the_wire_into_its_driven_row(
        self, engine: Engine, library_name: str
    ) -> None:
        node_name = self._create(engine, library_name)
        node = engine.object_manager.get_object_by_name(node_name)
        assert isinstance(node, BaseNode)
        source = _create_text_node(engine, library_name, "Source")
        driver_row = self._row_names(node, "cases")[0]
        driven_row = self._row_names(node, "values")[0]
        connected = engine.handle_request(
            CreateConnectionRequest(
                source_node_name=source,
                source_parameter_name="text",
                target_node_name=node_name,
                target_parameter_name=driven_row,
            )
        )
        assert isinstance(connected, CreateConnectionResultSuccess), connected

        removed = engine.handle_request(RemoveParameterFromNodeRequest(parameter_name=driver_row, node_name=node_name))

        assert isinstance(removed, RemoveParameterFromNodeResultSuccess), removed
        connections = engine.handle_request(ListConnectionsForNodeRequest(node_name=node_name))
        assert isinstance(connections, ListConnectionsForNodeResultSuccess)
        assert connections.incoming_connections == []
        assert driven_row not in self._row_names(node, "values")
