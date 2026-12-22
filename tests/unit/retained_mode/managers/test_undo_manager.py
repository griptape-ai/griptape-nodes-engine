"""Undo and redo of workflow edits, driven the way a client drives them: requests naming an undo group."""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import itertools
import logging
from typing import TYPE_CHECKING, Any

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule, run_state_machine_as_test

from griptape_nodes.exe_types.core_types import BaseNodeElement, Parameter, ParameterMode
from griptape_nodes.exe_types.node_groups.subflow_node_group import SubflowNodeGroup
from griptape_nodes.exe_types.node_types import BaseNode, DataNode, NodeResolutionState
from griptape_nodes.node_library.library_registry import LibraryMetadata, LibraryRegistry, LibrarySchema, NodeMetadata
from griptape_nodes.retained_mode.events.agent_events import (
    ResolveToolApprovalsRequest,
    ResolveToolApprovalsResultSuccess,
)
from griptape_nodes.retained_mode.events.app_events import WorkflowStateChangedEvent
from griptape_nodes.retained_mode.events.base_events import AppEvent, RequestPayload, ResultDetails
from griptape_nodes.retained_mode.events.connection_events import CreateConnectionRequest
from griptape_nodes.retained_mode.events.context_events import (
    EnsureWorkflowAndFlowRequest,
    EnsureWorkflowAndFlowResultSuccess,
)
from griptape_nodes.retained_mode.events.execution_events import ResolveNodeRequest
from griptape_nodes.retained_mode.events.flow_events import (
    SerializeFlowToCommandsRequest,
    SerializeFlowToCommandsResultSuccess,
    SetFlowMetadataRequest,
)
from griptape_nodes.retained_mode.events.node_events import (
    CreateNodeRequest,
    DeleteNodeRequest,
    GetNodeMetadataRequest,
    SetLockNodeStateRequest,
    SetNodeMetadataRequest,
)
from griptape_nodes.retained_mode.events.object_events import ClearAllObjectStateRequest
from griptape_nodes.retained_mode.events.parameter_events import (
    AddParameterToNodeRequest,
    AlterParameterDetailsRequest,
    MoveElementToPositionRequest,
    SetParameterValueRequest,
)
from griptape_nodes.retained_mode.events.undo_events import (
    RedoRequest,
    RedoResultFailure,
    RedoResultSuccess,
    UndoRequest,
    UndoResultFailure,
    UndoResultSuccess,
)
from griptape_nodes.retained_mode.events.variable_events import (
    CreateVariableRequest,
    GetVariableValueRequest,
    SetVariableValueRequest,
)
from griptape_nodes.retained_mode.managers.event_manager import ResultContext
from griptape_nodes.retained_mode.managers.undo import manager as manager_module
from griptape_nodes.retained_mode.managers.undo.plan import RestorePlan, commands_to_build
from griptape_nodes.serialization.commands import encode_commands
from griptape_nodes.serialization.values import dump_json
from griptape_nodes.traits.slider import Slider

if TYPE_CHECKING:
    from collections.abc import Iterator

    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.events.flow_events import SerializedFlowCommands
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

_LIBRARY = "undo-test-library"


class _PassThrough(DataNode):
    """Copies its input to its output when it runs."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata=metadata)
        self.add_parameter(
            Parameter(
                name="value",
                type="str",
                default_value="",
                tooltip="",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        )
        self.add_parameter(
            Parameter(name="result", type="str", default_value=None, tooltip="", allowed_modes={ParameterMode.OUTPUT})
        )
        self.add_parameter(
            Parameter(name="volume", type="int", default_value=0, tooltip="", traits={Slider(min_val=0, max_val=10)})
        )

    def process(self) -> None:
        self.parameter_output_values["result"] = self.get_parameter_value("value")


class _HoldsAnObject(_PassThrough):
    """Outputs an object a save can't write down, as a node holding a loaded model does."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata=metadata)
        self.add_parameter(
            Parameter(
                name="model",
                type="any",
                default_value=None,
                tooltip="",
                allowed_modes={ParameterMode.OUTPUT},
                serializable=False,
            )
        )


class _ForgetsOnDisconnect(_PassThrough):
    """Resets its volume when an input is disconnected, and doesn't put it back on reconnect."""

    def after_incoming_connection_removed(
        self, source_node: BaseNode, source_parameter: Parameter, target_parameter: Parameter
    ) -> None:
        super().after_incoming_connection_removed(source_node, source_parameter, target_parameter)
        self.set_parameter_value("volume", 0)


class _GrowsOnConnect(_PassThrough):
    """Adds a parameter while its input is connected, and removes it again on disconnect."""

    def after_incoming_connection(
        self,
        source_node: BaseNode,  # noqa: ARG002
        source_parameter: Parameter,  # noqa: ARG002
        target_parameter: Parameter,  # noqa: ARG002
    ) -> None:
        if self.get_parameter_by_name("extra") is None:
            self.add_parameter(Parameter(name="extra", type="str", default_value="", tooltip=""))

    def after_incoming_connection_removed(
        self, source_node: BaseNode, source_parameter: Parameter, target_parameter: Parameter
    ) -> None:
        super().after_incoming_connection_removed(source_node, source_parameter, target_parameter)
        self.remove_parameter_element_by_name("extra")


class _RollsASeed(_PassThrough):
    """Rolls a new seed into its own parameter each time it runs, as a generation node does."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata=metadata)
        self.add_parameter(
            Parameter(
                name="seed",
                type="int",
                default_value=0,
                tooltip="",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        )

    def process(self) -> None:
        super().process()
        self.set_parameter_value("seed", self.get_parameter_value("seed") + 1)


class _GeneratesAnImage(_RollsASeed):
    """Outputs what it made from the seed it rolled, so each run sends on something different."""

    def process(self) -> None:
        super().process()
        self.parameter_output_values["result"] = f"image {self.get_parameter_value('seed')}"


class _Previews(_PassThrough):
    """Shows a preview of its input, which it works out whenever the input is set, as an image node does."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata=metadata)
        self.add_parameter(
            Parameter(
                name="preview",
                type="str",
                default_value="",
                tooltip="",
                allowed_modes={ParameterMode.PROPERTY},
            )
        )

    def after_value_set(self, parameter: Parameter, value: Any) -> None:
        if parameter.name == "value":
            self.set_parameter_value("preview", f"preview of {value}")
        return super().after_value_set(parameter, value)


class _Group(SubflowNodeGroup):
    """A group that keeps its members in a flow of their own."""

    async def aprocess(self) -> None:
        return None


@pytest.fixture(autouse=True)
def _library() -> Iterator[None]:
    LibraryRegistry._clear()
    schema = LibrarySchema(
        name=_LIBRARY,
        library_schema_version=LibrarySchema.LATEST_SCHEMA_VERSION,
        metadata=LibraryMetadata(author="t", description="d", library_version="1.0.0", engine_version="1.0.0", tags=[]),
        categories=[],
        nodes=[],
    )
    library = LibraryRegistry.generate_new_library(library_data=schema)
    library.register_new_node_type(_PassThrough, NodeMetadata(category="t", description="d", display_name="Pass"))
    library.register_new_node_type(_Group, NodeMetadata(category="t", description="d", display_name="Group"))
    for node_type in (_HoldsAnObject, _ForgetsOnDisconnect, _GrowsOnConnect, _RollsASeed, _GeneratesAnImage, _Previews):
        library.register_new_node_type(node_type, NodeMetadata(category="t", description="d", display_name="t"))
    yield
    LibraryRegistry._clear()


@pytest.fixture
def workflow(engine: Engine) -> Iterator[WorkflowRuntime]:
    """A fresh open workflow with an empty flow, closed after the test."""
    engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
    result = engine.handle_request(EnsureWorkflowAndFlowRequest(display_name="undo"))
    assert isinstance(result, EnsureWorkflowAndFlowResultSuccess), result.result_details
    assert result.workflow_id is not None
    yield engine.open_workflows.get(result.workflow_id)
    engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))


def _send(engine: Engine, workflow: WorkflowRuntime, request: RequestPayload, group: str | None = None) -> Any:
    """Dispatch ``request`` as a client would, in undo group ``group``, and return its result."""
    request.undo_group = group
    context = ResultContext(open_workflow_id=workflow.workflow_id)
    return engine.event_manager.handle_request(request, result_context=context).result


def _ok(engine: Engine, workflow: WorkflowRuntime, request: RequestPayload, group: str | None = None) -> Any:
    result = _send(engine, workflow, request, group)
    assert result.succeeded(), result.result_details
    return result


def _undo(engine: Engine, workflow: WorkflowRuntime) -> UndoResultSuccess:
    result = _send(engine, workflow, UndoRequest())
    assert isinstance(result, UndoResultSuccess), result.result_details
    return result


def _redo(engine: Engine, workflow: WorkflowRuntime) -> RedoResultSuccess:
    result = _send(engine, workflow, RedoRequest())
    assert isinstance(result, RedoResultSuccess), result.result_details
    return result


def _add(
    engine: Engine, workflow: WorkflowRuntime, name: str, group: str | None = None, node_type: str = "_PassThrough"
) -> None:
    _ok(
        engine,
        workflow,
        CreateNodeRequest(node_type=node_type, specific_library_name=_LIBRARY, node_name=name),
        group,
    )


def _connect(engine: Engine, workflow: WorkflowRuntime, source: str, target: str, group: str | None = None) -> None:
    _ok(
        engine,
        workflow,
        CreateConnectionRequest(
            source_node_name=source,
            source_parameter_name="result",
            target_node_name=target,
            target_parameter_name="value",
        ),
        group,
    )


def _set(engine: Engine, workflow: WorkflowRuntime, name: str, value: str, group: str | None = None) -> None:
    _ok(engine, workflow, SetParameterValueRequest(node_name=name, parameter_name="value", value=value), group)


def _node(workflow: WorkflowRuntime, name: str) -> BaseNode | None:
    return workflow.objects.get_as_type(name, BaseNode)


def _element_ids(node: BaseNode) -> list[str]:
    """The ids of a node's elements, its parameters' traits among them, in the order the node holds them."""
    return [element.element_id for element in node.root_ui_element.find_elements_by_type(BaseNodeElement)]


def _node_metadata(workflow: WorkflowRuntime, name: str) -> dict[Any, Any]:
    node = _node(workflow, name)
    assert node is not None, f"'{name}' is gone"
    return node.metadata


def _value(workflow: WorkflowRuntime, name: str) -> Any:
    node = _node(workflow, name)
    assert node is not None, f"'{name}' is gone"
    return node.get_parameter_value("value")


def _ran(workflow: WorkflowRuntime, *names: str) -> None:
    """Leave each node as a run would: resolved, with its output."""
    for name in names:
        node = _node(workflow, name)
        assert node is not None
        node.parameter_output_values["result"] = f"{name} ran"
        node.state = NodeResolutionState.RESOLVED


class TestUndoAndRedo:
    def test_undo_takes_back_a_change_and_redo_puts_it_back(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "first", group="type")

        undone = _undo(engine, workflow)

        assert undone.label == "Set Parameter Value"
        assert _value(workflow, "a") == ""

        redone = _redo(engine, workflow)

        assert redone.label == "Set Parameter Value"
        assert _value(workflow, "a") == "first"

    def test_a_move_undoes_as_its_own_step(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        for parameter_name in ("p1", "p2", "p3"):
            _ok(
                engine,
                workflow,
                AddParameterToNodeRequest(
                    node_name="a",
                    parameter_name=parameter_name,
                    type="str",
                    default_value="",
                    tooltip=parameter_name,
                    is_user_defined=True,
                ),
            )
        node = _node(workflow, "a")
        assert node is not None
        first_added = [element.name for element in node.root_ui_element.children].index("p1")
        _ok(
            engine,
            workflow,
            MoveElementToPositionRequest(node_name="a", element_name="p3", position=first_added),
            "move",
        )
        _set(engine, workflow, "a", "first", group="type")

        def added_order() -> list[str]:
            node = _node(workflow, "a")
            assert node is not None
            return [element.name for element in node.root_ui_element.children if element.name.startswith("p")]

        assert added_order() == ["p3", "p1", "p2"]

        _undo(engine, workflow)
        assert added_order() == ["p3", "p1", "p2"]

        _undo(engine, workflow)
        assert added_order() == ["p1", "p2", "p3"]

        _redo(engine, workflow)
        assert added_order() == ["p3", "p1", "p2"]

    def test_requests_in_one_group_undo_as_one_step(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "first", group="type")
        _set(engine, workflow, "a", "second", group="type")
        _set(engine, workflow, "a", "third", group="type")

        _undo(engine, workflow)

        assert _value(workflow, "a") == ""
        assert workflow.undo.undo_label is None

    def test_steps_undo_one_at_a_time(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "first", group="one")
        _set(engine, workflow, "a", "second", group="two")

        _undo(engine, workflow)
        assert _value(workflow, "a") == "first"
        _undo(engine, workflow)
        assert _value(workflow, "a") == ""

    def test_undoing_a_step_that_put_back_what_it_changed_changes_nothing(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        """Rather than taking back the step before it, which the button did not name."""
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "first", group="one")
        _set(engine, workflow, "a", "second", group="two")
        _set(engine, workflow, "a", "first", group="two")

        _undo(engine, workflow)

        assert _value(workflow, "a") == "first"
        _undo(engine, workflow)
        assert _value(workflow, "a") == ""

    def test_a_deleted_node_comes_back_with_its_connections(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _add(engine, workflow, "b")
        _set(engine, workflow, "a", "kept")
        _ok(
            engine,
            workflow,
            CreateConnectionRequest(
                source_node_name="a",
                source_parameter_name="result",
                target_node_name="b",
                target_parameter_name="value",
            ),
        )
        _ok(engine, workflow, DeleteNodeRequest(node_name="a"), group="delete")

        _undo(engine, workflow)

        assert _value(workflow, "a") == "kept"
        assert len(workflow.flows.connections.connections) == 1

    def test_undoing_a_new_node_removes_it(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a", group="add")

        _undo(engine, workflow)

        assert _node(workflow, "a") is None

    def test_the_workflow_matches_its_checkpoint_after_an_undo(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        """So the next step starts without checkpointing again."""
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "first", group="type")

        _undo(engine, workflow)

        assert not workflow.undo.needs_checkpoint

    def test_the_flow_keeps_its_name(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        flow = workflow.top_level_flow()
        assert flow is not None
        _add(engine, workflow, "a", group="add")

        _undo(engine, workflow)

        rebuilt = workflow.top_level_flow()
        assert rebuilt is not None
        assert rebuilt.name == flow.name

    def test_elements_keep_their_ids(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        before = _node(workflow, "a")
        assert before is not None
        _set(engine, workflow, "a", "x", group="set")

        _undo(engine, workflow)

        after = _node(workflow, "a")
        assert after is not None
        assert after is not before
        assert _element_ids(after) == _element_ids(before)

    def test_locking_a_node_is_undone(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _ok(engine, workflow, SetLockNodeStateRequest(node_name="a", lock=True), group="lock")

        _undo(engine, workflow)

        a = _node(workflow, "a")
        assert a is not None
        assert not a.lock

    def test_a_label_the_client_sends_names_the_step(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        request = SetNodeMetadataRequest(node_name="a", metadata={"position": {"x": 1, "y": 1}}, undo_label="Move a")

        _ok(engine, workflow, request, group="drag")

        assert workflow.undo.undo_label == "Move a"
        assert _undo(engine, workflow).label == "Move a"


class TestGroups:
    def _group(self, engine: Engine, workflow: WorkflowRuntime, *members: str, group: str | None = None) -> None:
        request = CreateNodeRequest(
            node_type="_Group", specific_library_name=_LIBRARY, node_name="group", node_names_to_add=list(members)
        )
        _ok(engine, workflow, request, group)

    def test_undoing_a_group_puts_its_members_back(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "kept")
        self._group(engine, workflow, "a", group="group")
        a = _node(workflow, "a")
        assert a is not None
        assert a.parent_group is not None

        _undo(engine, workflow)

        a = _node(workflow, "a")
        assert a is not None
        assert a.parent_group is None
        assert _node(workflow, "group") is None
        assert _value(workflow, "a") == "kept"

        _redo(engine, workflow)

        a = _node(workflow, "a")
        assert a is not None
        assert a.parent_group is _node(workflow, "group")

    def test_undoing_a_delete_restores_an_unsized_group_as_it_was(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        # A group with no size keeps its members where they are; undo rebuilds it the same way.
        _ok(
            engine,
            workflow,
            CreateNodeRequest(
                node_type="_PassThrough",
                specific_library_name=_LIBRARY,
                node_name="a",
                metadata={"position": {"x": 150.0, "y": 194.0}},
            ),
        )
        _ok(
            engine,
            workflow,
            CreateNodeRequest(
                node_type="_Group",
                specific_library_name=_LIBRARY,
                node_name="group",
                node_names_to_add=["a"],
                members_positioned=True,
                metadata={"position": {"x": 3000.0, "y": 3000.0}},
            ),
        )
        group = _node(workflow, "group")
        assert group is not None
        assert "size" not in group.metadata

        _ok(engine, workflow, DeleteNodeRequest(node_name="group"), group="delete")
        _undo(engine, workflow)

        group = _node(workflow, "group")
        a = _node(workflow, "a")
        assert group is not None
        assert a is not None
        assert a.parent_group is group
        assert group.metadata["position"] == {"x": 3000.0, "y": 3000.0}
        assert "size" not in group.metadata
        assert a.metadata["position"] == {"x": 150.0, "y": 194.0}

    def test_a_change_inside_a_group_is_undone(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        self._group(engine, workflow, "a")
        _set(engine, workflow, "a", "inside", group="type")

        _undo(engine, workflow)

        a = _node(workflow, "a")
        assert a is not None
        assert a.parent_group is _node(workflow, "group")
        assert _value(workflow, "a") == ""

    def test_a_member_the_step_did_not_touch_keeps_its_results(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _add(engine, workflow, "b")
        self._group(engine, workflow, "a")
        _set(engine, workflow, "b", "outside", group="type")
        _ran(workflow, "a")

        _undo(engine, workflow)

        a = _node(workflow, "a")
        assert a is not None
        assert a.state is NodeResolutionState.RESOLVED
        assert a.parameter_output_values["result"] == "a ran"


class TestWhatAnUndoLeavesAlone:
    def test_a_node_the_step_did_not_touch_is_left_in_place(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _add(engine, workflow, "b")
        before = _node(workflow, "b")
        _set(engine, workflow, "a", "first", group="type")

        _undo(engine, workflow)

        assert _node(workflow, "b") is before

    def test_an_object_a_save_cannot_hold_survives(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        """A loaded model would otherwise be freed, and loaded again on the next run."""
        _add(engine, workflow, "loader", node_type="_HoldsAnObject")
        _add(engine, workflow, "other")
        model = object()
        loader = _node(workflow, "loader")
        assert loader is not None
        loader.parameter_output_values["model"] = model
        loader.state = NodeResolutionState.RESOLVED
        _set(engine, workflow, "other", "edited", group="type")

        _undo(engine, workflow)

        loader = _node(workflow, "loader")
        assert loader is not None
        assert loader.parameter_output_values["model"] is model
        assert loader.state is NodeResolutionState.RESOLVED

    def test_moving_a_node_back_moves_the_same_node(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        before = _node(workflow, "a")
        _ok(engine, workflow, SetNodeMetadataRequest(node_name="a", metadata={"position": {"x": 9, "y": 9}}), "drag")

        _undo(engine, workflow)

        assert _node(workflow, "a") is before

    def test_the_size_the_editor_first_records_is_kept(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        """Recording it is no change, so a checkpoint taken before it has no say on it."""
        _add(engine, workflow, "a")
        _add(engine, workflow, "b")
        before = _node(workflow, "a")
        _set(engine, workflow, "b", "first", group="one")
        _set(engine, workflow, "b", "second", group="two")
        size = {"width": 600, "height": 236}
        _ok(engine, workflow, SetNodeMetadataRequest(node_name="a", metadata={"size": size}))

        _undo(engine, workflow)
        _undo(engine, workflow)

        assert _node(workflow, "a") is before
        assert _node_metadata(workflow, "a")["size"] == size

    def test_a_metadata_key_the_step_added_is_removed(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _ok(engine, workflow, SetNodeMetadataRequest(node_name="a", metadata={"note": "hi"}), "annotate")

        _undo(engine, workflow)

        a = _node(workflow, "a")
        assert a is not None
        assert "note" not in a.metadata

    def test_a_flow_metadata_key_the_step_added_is_removed(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _ok(engine, workflow, SetFlowMetadataRequest(metadata={"note": 1}), "annotate")

        _undo(engine, workflow)

        flow = workflow.top_level_flow()
        assert flow is not None
        assert "note" not in flow.metadata

    def test_unlocking_keeps_the_node(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        before = _node(workflow, "a")
        _ok(engine, workflow, SetLockNodeStateRequest(node_name="a", lock=True), group="lock")

        _undo(engine, workflow)

        assert _node(workflow, "a") is before
        assert before is not None
        assert not before.lock

    def test_a_node_downstream_of_a_rebuilt_one_is_kept_and_runs_again(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        _add(engine, workflow, "a")
        _add(engine, workflow, "b")
        _connect(engine, workflow, "a", "b")
        before = _node(workflow, "b")
        _set(engine, workflow, "a", "first", group="type")
        _ran(workflow, "a", "b")

        _undo(engine, workflow)

        b = _node(workflow, "b")
        assert b is before
        assert b is not None
        assert b.state is NodeResolutionState.UNRESOLVED
        assert len(workflow.flows.connections.connections) == 1

    def test_a_kept_node_a_rebuilt_neighbor_changes_is_rebuilt_too(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        _add(engine, workflow, "a")
        _add(engine, workflow, "b", node_type="_ForgetsOnDisconnect")
        volume = 5
        _ok(engine, workflow, SetParameterValueRequest(node_name="b", parameter_name="volume", value=volume))
        _connect(engine, workflow, "a", "b")
        before = _node(workflow, "b")
        _set(engine, workflow, "a", "first", group="type")

        _undo(engine, workflow)

        b = _node(workflow, "b")
        assert b is not None
        assert b is not before
        assert b.get_parameter_value("volume") == volume
        assert len(workflow.flows.connections.connections) == 1
        assert not workflow.undo.needs_checkpoint

    def test_a_node_that_changes_back_on_reconnect_is_kept(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _add(engine, workflow, "b", node_type="_GrowsOnConnect")
        _connect(engine, workflow, "a", "b")
        before = _node(workflow, "b")
        assert before is not None
        assert before.get_parameter_by_name("extra") is not None
        _set(engine, workflow, "a", "first", group="type")

        _undo(engine, workflow)

        assert _node(workflow, "b") is before
        assert before.get_parameter_by_name("extra") is not None

    def test_a_group_the_step_did_not_touch_is_left_in_place(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _add(engine, workflow, "b")
        _ok(
            engine,
            workflow,
            CreateNodeRequest(
                node_type="_Group", specific_library_name=_LIBRARY, node_name="group", node_names_to_add=["a"]
            ),
        )
        group = _node(workflow, "group")
        member = _node(workflow, "a")
        _set(engine, workflow, "b", "outside", group="type")

        _undo(engine, workflow)

        assert _node(workflow, "group") is group
        assert _node(workflow, "a") is member

    def test_a_change_inside_a_group_rebuilds_the_group(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _add(engine, workflow, "b")
        _ok(
            engine,
            workflow,
            CreateNodeRequest(
                node_type="_Group", specific_library_name=_LIBRARY, node_name="group", node_names_to_add=["a"]
            ),
        )
        outside = _node(workflow, "b")
        _set(engine, workflow, "a", "inside", group="type")

        _undo(engine, workflow)

        a = _node(workflow, "a")
        assert a is not None
        assert a.parent_group is _node(workflow, "group")
        assert _value(workflow, "a") == ""
        assert _node(workflow, "b") is outside

    def test_a_node_connected_into_a_group_is_rebuilt_and_reconnected(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        _add(engine, workflow, "a")
        _add(engine, workflow, "b")
        _connect(engine, workflow, "a", "b")
        _ok(
            engine,
            workflow,
            CreateNodeRequest(
                node_type="_Group", specific_library_name=_LIBRARY, node_name="group", node_names_to_add=["b"]
            ),
        )
        connections_before = sorted(
            (c.source_node.name, c.source_parameter.name, c.target_node.name, c.target_parameter.name)
            for c in workflow.flows.connections.connections.values()
        )
        _set(engine, workflow, "a", "first", group="type")

        _undo(engine, workflow)

        assert _value(workflow, "a") == ""
        connections_after = sorted(
            (c.source_node.name, c.source_parameter.name, c.target_node.name, c.target_parameter.name)
            for c in workflow.flows.connections.connections.values()
        )
        assert connections_after == connections_before
        assert not workflow.undo.needs_checkpoint
        _redo(engine, workflow)
        assert _value(workflow, "a") == "first"


class TestTwoClientsAtOnce:
    def test_a_step_waits_for_the_step_before_to_finish(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        """An agent's request can be partway through when the user's next input arrives."""
        _add(engine, workflow, "a")
        _add(engine, workflow, "b")
        original = engine.event_manager.get_manager_for_request_type(SetParameterValueRequest)
        assert callable(original)

        async def scenario() -> None:
            gate = asyncio.Event()
            halfway = asyncio.Event()

            async def pauses_partway(request: SetParameterValueRequest, workflow: WorkflowRuntime) -> Any:
                if request.value == "slow":
                    await workflow.ahandle_request(
                        SetParameterValueRequest(node_name=request.node_name, parameter_name="value", value="half")
                    )
                    halfway.set()
                    await gate.wait()
                    request.value = "whole"
                result = original(request, workflow=workflow)
                if inspect.isawaitable(result):
                    result = await result
                return result

            engine.event_manager.replace_manager_for_request_type(SetParameterValueRequest, pauses_partway)
            try:
                agent = asyncio.create_task(_send_async(engine, workflow, _setting("a", "slow"), "agent"))
                await halfway.wait()
                user = asyncio.create_task(_send_async(engine, workflow, _setting("b", "typed"), "user"))
                await asyncio.sleep(0.01)
                assert not user.done()
                gate.set()
                await agent
                await user
            finally:
                engine.event_manager.replace_manager_for_request_type(SetParameterValueRequest, original)

        asyncio.run(scenario())

        _undo(engine, workflow)
        assert _value(workflow, "b") == ""
        assert _value(workflow, "a") == "whole"
        _undo(engine, workflow)
        assert _value(workflow, "a") == ""

    def test_an_edit_a_continued_agent_turn_sends_does_not_wait_for_the_approval(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        """Answering an approval continues the turn inside its handler, until the turn ends.

        The turn's edits leave through the engine's MCP server and come back as requests of their own,
        each in an undo group of its own and with nothing of the approval's context. Were answering an
        approval an undo step, each edit would wait for that step, which is waiting for the edit.
        """
        _add(engine, workflow, "a")
        open_workflow = workflow
        original = engine.event_manager.get_manager_for_request_type(ResolveToolApprovalsRequest)
        assert callable(original)

        async def continues_the_turn(
            request: ResolveToolApprovalsRequest,
            workflow: WorkflowRuntime | None = None,  # noqa: ARG001
        ) -> ResolveToolApprovalsResultSuccess:
            edit = _send_async(engine, open_workflow, _setting("a", "by the agent"), "agent")
            await asyncio.wait_for(asyncio.create_task(edit, context=contextvars.Context()), timeout=1)
            return ResolveToolApprovalsResultSuccess(
                output={}, thread_id=request.thread_id, result_details="Continued."
            )

        engine.event_manager.replace_manager_for_request_type(ResolveToolApprovalsRequest, continues_the_turn)
        try:
            approval = ResolveToolApprovalsRequest(thread_id="t", decisions=[])
            asyncio.run(_send_async(engine, workflow, approval, "approve"))
        finally:
            engine.event_manager.replace_manager_for_request_type(ResolveToolApprovalsRequest, original)

        assert _value(workflow, "a") == "by the agent"

    def test_a_synchronous_request_that_cannot_wait_is_refused(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "first", group="agent")
        step = workflow.undo.open_step
        assert step is not None
        step.request_started()
        try:
            result = _send(engine, workflow, _setting("a", "second"), "user")
        finally:
            step.request_finished()

        assert result.failed()
        assert _value(workflow, "a") == "first"

    def test_a_read_between_two_requests_of_a_step_leaves_it_whole(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        """Such as an agent reading the workflow while the editor groups nodes."""
        _add(engine, workflow, "a")
        _add(engine, workflow, "b")
        _set(engine, workflow, "a", "first", group="user")
        _ok(engine, workflow, GetNodeMetadataRequest(node_name="a"), "agent")
        _set(engine, workflow, "b", "second", group="user")

        _undo(engine, workflow)

        assert _value(workflow, "a") == ""
        assert _value(workflow, "b") == ""

    def test_a_read_is_not_held_up_by_a_step_still_running(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "first", group="agent")
        step = workflow.undo.open_step
        assert step is not None
        step.request_started()
        try:
            result = _send(engine, workflow, GetNodeMetadataRequest(node_name="a"), "user")
        finally:
            step.request_finished()

        assert result.succeeded(), result.result_details


class TestATaskARequestStarted:
    def test_is_not_part_of_the_step_once_the_request_finished(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        """Such as a node that fills in a dropdown a few seconds after it is created."""
        _add(engine, workflow, "a", group="setup")
        _add(engine, workflow, "b", group="setup")
        original = engine.event_manager.get_manager_for_request_type(SetParameterValueRequest)
        assert callable(original)

        async def scenario() -> None:
            undone = asyncio.Event()
            tasks: list[asyncio.Task] = []

            async def fills_in_later() -> None:
                await undone.wait()
                await workflow.ahandle_request(_setting("b", "filled in"))

            async def starts_a_task(request: SetParameterValueRequest, workflow: WorkflowRuntime) -> Any:
                if request.value == "typed":
                    tasks.append(asyncio.create_task(fills_in_later()))
                result = original(request, workflow=workflow)
                if inspect.isawaitable(result):
                    result = await result
                return result

            engine.event_manager.replace_manager_for_request_type(SetParameterValueRequest, starts_a_task)
            try:
                await _send_async(engine, workflow, _setting("a", "typed"), "user")
                await _send_async(engine, workflow, UndoRequest(), "user")
                undone.set()
                await asyncio.gather(*tasks)
            finally:
                engine.event_manager.replace_manager_for_request_type(SetParameterValueRequest, original)

        asyncio.run(scenario())

        # Not a step named after the request that started it, which would drop what could be redone.
        assert workflow.undo.undo_label == "Create Node"
        assert workflow.undo.redo_label == "Set Parameter Value"


def _setting(name: str, value: str) -> SetParameterValueRequest:
    return SetParameterValueRequest(node_name=name, parameter_name="value", value=value)


async def _send_async(engine: Engine, workflow: WorkflowRuntime, request: RequestPayload, group: str) -> Any:
    request.undo_group = group
    context = ResultContext(open_workflow_id=workflow.workflow_id)
    result = (await engine.event_manager.ahandle_request(request, result_context=context)).result
    assert result.succeeded(), result.result_details
    return result


class TestValuesACheckpointCannotHold:
    def test_are_reported_by_a_serialization_of_the_flow(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        """So that a save can warn of them."""
        _add(engine, workflow, "a")
        a = _node(workflow, "a")
        assert a is not None
        a.parameter_values["value"] = object()
        flow = workflow.top_level_flow()
        assert flow is not None

        result = workflow.handle_request(SerializeFlowToCommandsRequest(flow_name=flow.name))

        assert isinstance(result, SerializeFlowToCommandsResultSuccess)
        assert [(left_out.node_name, left_out.parameter_name) for left_out in result.values_left_out] == [
            ("a", "value")
        ]

    def test_are_not_warned_of_on_each_step(
        self, engine: Engine, workflow: WorkflowRuntime, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The warning is about reopening a saved workflow, which a checkpoint is not."""
        _add(engine, workflow, "a")
        _add(engine, workflow, "b")
        a = _node(workflow, "a")
        assert a is not None
        a.parameter_values["value"] = object()
        caplog.set_level(logging.WARNING, logger="griptape_nodes")

        _set(engine, workflow, "b", "one", group="one")
        _set(engine, workflow, "b", "two", group="two")
        _undo(engine, workflow)

        assert not [record for record in caplog.records if "plain-data form" in record.message]


class TestAStepThatChangesNothing:
    def test_is_left_out(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        """A client can resend a value unchanged, such as when a field loses focus."""
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "first", group="type")
        _set(engine, workflow, "a", "first", group="leave the field")
        _set(engine, workflow, "a", "first", group="next input")

        _undo(engine, workflow)

        assert _value(workflow, "a") == ""

    def test_does_not_name_the_next_undo(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _ok(
            engine,
            workflow,
            SetNodeMetadataRequest(node_name="a", metadata={"position": {"x": 1, "y": 1}}, undo_label="Move a"),
            "drag",
        )

        _set(engine, workflow, "a", "", group="leave the field")

        assert workflow.undo.undo_label == "Move a"

    def test_the_same_workflow_checkpoints_the_same(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _add(engine, workflow, "b")
        _ok(
            engine,
            workflow,
            CreateConnectionRequest(
                source_node_name="a",
                source_parameter_name="result",
                target_node_name="b",
                target_parameter_name="value",
            ),
        )
        first = engine.undo_manager._serialize(workflow)
        second = engine.undo_manager._serialize(workflow)
        assert first is not None
        assert second is not None

        assert _checkpoint_text(first) == _checkpoint_text(second)


def _checkpoint_text(commands: SerializedFlowCommands) -> str:
    return dump_json(encode_commands(commands))


class TestWhatIsNotAStep:
    def test_a_request_without_a_group_is_undone_with_the_step_before(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "first", group="type")
        _set(engine, workflow, "a", "outside")

        _undo(engine, workflow)

        assert _value(workflow, "a") == ""

    def test_a_run_is_not_a_step(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        """Clicking Run is an input like any other, but a run changes results, not what the user edited."""
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "first", group="type")
        ran = _send(engine, workflow, ResolveNodeRequest(node_name="a"), group="click run")
        assert ran.succeeded(), ran.result_details
        a = _node(workflow, "a")
        assert a is not None
        assert a.parameter_output_values.get("result") == "first"

        assert workflow.undo.undo_label == "Set Parameter Value"
        _undo(engine, workflow)

        assert _value(workflow, "a") == ""

    def test_a_change_that_does_not_mark_the_workflow_unsaved_is_kept(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        """A load keeps the workflow from looking unsaved, but undo still has to know of it."""
        _add(engine, workflow, "a")
        _add(engine, workflow, "b")
        _set(engine, workflow, "a", "first", group="one")
        # A request of a new group checkpoints the step before, even when it changes nothing.
        _send(engine, workflow, SetParameterValueRequest(node_name="missing", parameter_name="value", value=""), "two")
        with engine.workflow_manager.squelch_workflow_altered():
            _set(engine, workflow, "b", "loaded")
        _set(engine, workflow, "a", "second", group="three")

        _undo(engine, workflow)

        assert _value(workflow, "a") == "first"
        assert _value(workflow, "b") == "loaded"

    def test_changes_before_the_first_step_are_kept(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "first", group="type")

        _undo(engine, workflow)

        assert _node(workflow, "a") is not None
        assert _send(engine, workflow, UndoRequest()).failed()

    def test_workflow_variables_are_left_as_they_are(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        """They belong to the workflow, not to its flow, so rebuilding the flow does not touch them."""
        _add(engine, workflow, "a")
        _ok(engine, workflow, CreateVariableRequest(name="count", type="str", value="one"))
        _set(engine, workflow, "a", "first", group="type")
        _ok(engine, workflow, SetVariableValueRequest(name="count", value="two"))

        _undo(engine, workflow)

        assert _value(workflow, "a") == ""
        assert _ok(engine, workflow, GetVariableValueRequest(name="count")).value == "two"


class TestAClientCatchingUpAfterAnUndo:
    def test_a_change_that_leaves_the_workflow_as_it_was_keeps_what_could_be_redone(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        """An editor that writes back what it shows after an undo sends it without a group."""
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "first", group="type")
        _undo(engine, workflow)

        written_back = _ok(
            engine, workflow, AlterParameterDetailsRequest(node_name="a", parameter_name="value", tooltip="")
        )

        # Reported as a change, so it is the checkpoint that tells it changed nothing.
        assert written_back.altered_workflow_state
        assert workflow.undo.redo_label == "Set Parameter Value"
        _redo(engine, workflow)
        assert _value(workflow, "a") == "first"

    def test_a_write_back_keeps_what_could_be_redone_when_the_undo_rebuilt_a_node(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        """A rebuilt node comes back after the others, which the checkpoint has to know of."""
        _add(engine, workflow, "a")
        _add(engine, workflow, "b")
        _set(engine, workflow, "a", "first", group="type")
        _undo(engine, workflow)

        _ok(engine, workflow, AlterParameterDetailsRequest(node_name="a", parameter_name="value", tooltip=""))

        assert workflow.undo.redo_label == "Set Parameter Value"
        _redo(engine, workflow)
        assert _value(workflow, "a") == "first"

    def test_writing_back_metadata_the_workflow_has_is_not_a_change(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        _ok(engine, workflow, SetFlowMetadataRequest(metadata={"note": 1}), "annotate")
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "first", group="type")
        _undo(engine, workflow)

        node_written_back = _ok(
            engine, workflow, SetNodeMetadataRequest(node_name="a", metadata=dict(_node_metadata(workflow, "a")))
        )
        flow_written_back = _ok(engine, workflow, SetFlowMetadataRequest(metadata={"note": 1}))

        assert not node_written_back.altered_workflow_state
        assert not flow_written_back.altered_workflow_state
        assert workflow.undo.redo_label == "Set Parameter Value"

    def test_a_run_since_the_undo_is_not_a_change(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        """A rebuild carries over the latest results, so a redo loses nothing a run changed."""
        _ok(engine, workflow, SetFlowMetadataRequest(metadata={"note": 1}), "annotate")
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "first", group="type")
        _undo(engine, workflow)
        _ran(workflow, "a")

        _ok(engine, workflow, SetFlowMetadataRequest(metadata={"note": 1}))

        assert workflow.undo.redo_label == "Set Parameter Value"

    def test_a_change_drops_what_could_be_redone(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        """A redo would rebuild the workflow without the change, so it is the redo that goes."""
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "first", group="type")
        _undo(engine, workflow)

        _ok(engine, workflow, SetNodeMetadataRequest(node_name="a", metadata={"size": 1}))
        _add(engine, workflow, "b")

        assert workflow.undo.redo_label is None
        assert isinstance(_send(engine, workflow, RedoRequest()), RedoResultFailure)
        a = _node(workflow, "a")
        assert a is not None
        assert a.metadata["size"] == 1
        assert _node(workflow, "b") is not None

    def test_the_next_input_is_a_step_again(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "first", group="type")
        _send(engine, workflow, UndoRequest(), group="press undo")

        _set(engine, workflow, "a", "second", group="type again")

        assert workflow.undo.undo_label == "Set Parameter Value"
        assert workflow.undo.redo_label is None


class TestNewStepsAfterAnUndo:
    def test_a_new_step_drops_what_could_be_redone(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "first", group="one")
        _undo(engine, workflow)

        _set(engine, workflow, "a", "other", group="two")

        result = _send(engine, workflow, RedoRequest())
        assert isinstance(result, RedoResultFailure)

    def test_the_group_of_the_undone_step_starts_a_new_step(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "first", group="one")
        _undo(engine, workflow)

        _set(engine, workflow, "a", "again", group="one")
        _undo(engine, workflow)

        assert _value(workflow, "a") == ""


class TestRunResults:
    def test_nodes_the_step_did_not_touch_keep_their_results(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _add(engine, workflow, "b")
        _set(engine, workflow, "a", "first", group="type")
        _ran(workflow, "a", "b")
        _set(engine, workflow, "b", "edited", group="edit b")

        _undo(engine, workflow)

        a = _node(workflow, "a")
        assert a is not None
        assert a.state is NodeResolutionState.RESOLVED
        assert a.parameter_output_values["result"] == "a ran"

    def test_a_changed_node_and_its_downstream_run_again(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _add(engine, workflow, "b")
        _add(engine, workflow, "c")
        _ok(
            engine,
            workflow,
            CreateConnectionRequest(
                source_node_name="a",
                source_parameter_name="result",
                target_node_name="b",
                target_parameter_name="value",
            ),
        )
        _set(engine, workflow, "a", "first", group="type")
        _ran(workflow, "a", "b", "c")

        _undo(engine, workflow)

        for name, state in (
            ("a", NodeResolutionState.UNRESOLVED),
            ("b", NodeResolutionState.UNRESOLVED),
            ("c", NodeResolutionState.RESOLVED),
        ):
            node = _node(workflow, name)
            assert node is not None
            assert node.state is state, name

    def test_a_node_keeps_the_values_its_run_set_when_the_undo_did_not_touch_it(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        _add(engine, workflow, "generator", node_type="_RollsASeed")
        _add(engine, workflow, "other")
        _ok(engine, workflow, SetParameterValueRequest(node_name="generator", parameter_name="seed", value=7), "type")
        _set(engine, workflow, "other", "edited", group="edit other")
        rolled = 8
        _ok(engine, workflow, ResolveNodeRequest(node_name="generator"), "click run")

        _undo(engine, workflow)

        generator = _node(workflow, "generator")
        assert generator is not None
        assert generator.state is NodeResolutionState.RESOLVED
        assert generator.get_parameter_value("seed") == rolled
        assert _value(workflow, "other") == ""

    def test_a_node_keeps_what_it_derived_from_a_value_a_run_fed_it(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        _add(engine, workflow, "source")
        _add(engine, workflow, "viewer", node_type="_Previews")
        _connect(engine, workflow, "source", "viewer")
        _set(engine, workflow, "source", "picture", group="type")
        _ok(
            engine,
            workflow,
            SetNodeMetadataRequest(node_name="viewer", metadata={"position": {"x": 9, "y": 9}}),
            "drag",
        )
        _ok(engine, workflow, ResolveNodeRequest(node_name="viewer"), "click run")

        _undo(engine, workflow)

        viewer = _node(workflow, "viewer")
        assert viewer is not None
        assert viewer.state is NodeResolutionState.RESOLVED
        assert viewer.get_parameter_value("preview") == "preview of picture"

    def test_a_node_keeps_a_value_a_run_fed_it_since_the_checkpoint(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        _add(engine, workflow, "generator", node_type="_GeneratesAnImage")
        _add(engine, workflow, "viewer", node_type="_Previews")
        _connect(engine, workflow, "generator", "viewer")
        _ok(engine, workflow, ResolveNodeRequest(node_name="viewer"), "click run")
        _ok(
            engine,
            workflow,
            SetNodeMetadataRequest(node_name="viewer", metadata={"position": {"x": 9, "y": 9}}),
            "drag",
        )
        _ok(engine, workflow, ResolveNodeRequest(node_name="generator"), "run the generator again")
        _ok(engine, workflow, ResolveNodeRequest(node_name="viewer"), "run the viewer again")

        _undo(engine, workflow)

        viewer = _node(workflow, "viewer")
        assert viewer is not None
        assert viewer.metadata.get("position") != {"x": 9, "y": 9}
        assert viewer.get_parameter_value("value") == "image 2"
        assert viewer.get_parameter_value("preview") == "preview of image 2"

    def test_a_value_its_run_set_is_undone_like_any_other_once_edited(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        _add(engine, workflow, "generator", node_type="_RollsASeed")
        _ok(engine, workflow, ResolveNodeRequest(node_name="generator"), "click run")
        rolled = 1
        _ok(engine, workflow, SetParameterValueRequest(node_name="generator", parameter_name="seed", value=5), "type")

        _undo(engine, workflow)

        generator = _node(workflow, "generator")
        assert generator is not None
        assert generator.get_parameter_value("seed") == rolled

    def test_moving_a_node_back_keeps_its_results(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _add(engine, workflow, "a")
        _ran(workflow, "a")
        _ok(engine, workflow, SetNodeMetadataRequest(node_name="a", metadata={"position": {"x": 9, "y": 9}}), "drag")

        _undo(engine, workflow)

        a = _node(workflow, "a")
        assert a is not None
        assert a.metadata.get("position") != {"x": 9, "y": 9}
        assert a.state is NodeResolutionState.RESOLVED


class TestWhenUndoIsUnavailable:
    def test_with_nothing_to_undo_it_says_so_quietly(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        result = _send(engine, workflow, UndoRequest())

        assert isinstance(result, UndoResultFailure)
        assert not result.workflow_rebuilt
        assert isinstance(result.result_details, ResultDetails)
        assert result.result_details.result_details[0].level == logging.INFO

    def test_while_the_workflow_runs(
        self, engine: Engine, workflow: WorkflowRuntime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "first", group="type")
        monkeypatch.setattr(workflow.flows, "run_in_progress", object())

        result = _send(engine, workflow, UndoRequest())

        assert isinstance(result, UndoResultFailure)
        assert "running" in str(result.result_details)
        assert _value(workflow, "a") == "first"


class TestAFailedRebuild:
    def test_puts_the_workflow_back_and_forgets_the_history(
        self, engine: Engine, workflow: WorkflowRuntime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "first", group="type")

        def unbuildable(target: SerializedFlowCommands, plan: RestorePlan) -> SerializedFlowCommands:
            commands = commands_to_build(target, plan)
            create_command = commands.serialized_node_commands[0].create_node_command
            create_command.node_type = "NoSuchNode"
            create_command.create_error_proxy_on_failure = False
            return commands

        monkeypatch.setattr(manager_module, "commands_to_build", unbuildable)

        result = _send(engine, workflow, UndoRequest())

        assert isinstance(result, UndoResultFailure)
        assert result.workflow_rebuilt
        assert _value(workflow, "a") == "first"
        assert workflow.undo.undo_label is None

    def test_tells_clients_the_history_is_gone(
        self, engine: Engine, workflow: WorkflowRuntime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """So they stop offering an undo there is no history for, even when the rebuild changed nothing."""
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "first", group="type")

        async def failing_restore(
            _self: Any, _workflow: WorkflowRuntime, _target: SerializedFlowCommands, _live: SerializedFlowCommands
        ) -> str:
            return "it broke"

        monkeypatch.setattr(manager_module.UndoManager, "_bring_to", failing_restore)

        result = _send(engine, workflow, UndoRequest())

        assert isinstance(result, UndoResultFailure)
        assert workflow.reported_state is not None
        assert workflow.reported_state.undo_label is None


class TestClientsAreTold:
    def test_nothing_of_the_rebuild(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        """They read the workflow again after the undo, rather than follow every node coming back."""
        _add(engine, workflow, "a")
        _add(engine, workflow, "b")
        _set(engine, workflow, "a", "first", group="type")
        events: asyncio.Queue = asyncio.Queue()
        engine.event_manager.initialize_queue(events)

        _undo(engine, workflow)

        broadcast = []
        while not events.empty():
            event = events.get_nowait()
            result = getattr(getattr(event, "wrapped_event", None), "result", None)
            if result is not None:
                broadcast.append(type(result).__name__)
        assert broadcast == []

    def test_only_the_workflow_after_the_undo(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        """Not the workflow partway through the rebuild, such as marked unsaved but not yet undone."""
        _add(engine, workflow, "a")
        _set(engine, workflow, "a", "first", group="type")
        workflow.has_unsaved_changes = False
        engine.report_workflow_state(workflow)
        events: asyncio.Queue = asyncio.Queue()
        engine.event_manager.initialize_queue(events)

        _undo(engine, workflow)

        states = []
        while not events.empty():
            event = events.get_nowait()
            if isinstance(event, AppEvent) and isinstance(event.payload, WorkflowStateChangedEvent):
                states.append((event.payload.state.undo_label, event.payload.state.redo_label))
        assert states == [(None, "Set Parameter Value")]

    def test_what_undo_and_redo_would_do(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        events: asyncio.Queue = asyncio.Queue()
        engine.event_manager.initialize_queue(events)
        _add(engine, workflow, "a")

        _set(engine, workflow, "a", "first", group="type")
        _undo(engine, workflow)

        states = []
        while not events.empty():
            event = events.get_nowait()
            if isinstance(event, AppEvent) and isinstance(event.payload, WorkflowStateChangedEvent):
                states.append((event.payload.state.undo_label, event.payload.state.redo_label))
        assert ("Set Parameter Value", None) in states
        assert states[-1] == (None, "Set Parameter Value")


_NODES = ("a", "b")
_VALUES = ("", "x", "y")
# What changed since the model's current checkpoint, in the order `UndoHistory.note` ranks them.
_CLEAN, _OUTSIDE_EDIT, _STEP_PENDING = 0, 1, 2


class _AnyOrderOfChanges(RuleBasedStateMachine):
    """Steps, a client's changes outside any step, runs, undos and redos in any order, against a model.

    The model is the history's rules applied to the nodes' values. A checkpoint is taken when a step
    starts, before an undo or redo, and after a change outside any step while there is something to
    redo. It adds one for a step that changed something, dropping what could be redone, and is
    otherwise taken in by the current one, which a change outside any step that changed something
    makes drop what could be redone. A run changes nothing a checkpoint holds, though each node rolls
    a seed into its own parameter when it runs, so an undo or redo keeps the run of every node whose
    value it leaves as it was.
    """

    def __init__(self, engine: Engine) -> None:
        super().__init__()
        self.engine = engine
        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
        result = engine.handle_request(EnsureWorkflowAndFlowRequest(display_name="undo"))
        assert isinstance(result, EnsureWorkflowAndFlowResultSuccess), result.result_details
        assert result.workflow_id is not None
        self.workflow = engine.open_workflows.get(result.workflow_id)
        for name in _NODES:
            _add(engine, self.workflow, name, node_type="_RollsASeed")
        self.live: dict[str, str] = dict.fromkeys(_NODES, "")
        self.checkpoints: list[dict[str, str]] = []
        self.current = -1
        self.drift = _OUTSIDE_EDIT
        self.groups = itertools.count()
        self.open_group: str | None = None

    @property
    def can_undo(self) -> bool:
        return self.drift == _STEP_PENDING or self.current > 0

    @property
    def can_redo(self) -> bool:
        return self.drift != _STEP_PENDING and self.current + 1 < len(self.checkpoints)

    def teardown(self) -> None:
        self.engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))

    @rule(name=st.sampled_from(_NODES), value=st.sampled_from(_VALUES))
    def step(self, name: str, value: str) -> None:
        self._checkpoint()
        self.open_group = f"step {next(self.groups)}"
        self.continue_step(name, value)

    @precondition(lambda machine: machine.open_group is not None)
    @rule(name=st.sampled_from(_NODES), value=st.sampled_from(_VALUES))
    def continue_step(self, name: str, value: str) -> None:
        _set(self.engine, self.workflow, name, value, group=self.open_group)
        self._change(name, value, _STEP_PENDING)

    @rule(name=st.sampled_from(_NODES), value=st.sampled_from(_VALUES))
    def change_outside_any_step(self, name: str, value: str) -> None:
        _set(self.engine, self.workflow, name, value)
        self._change(name, value, _OUTSIDE_EDIT)
        if self.can_redo:
            self._checkpoint()

    @rule(name=st.sampled_from(_NODES))
    def run(self, name: str) -> None:
        _ok(self.engine, self.workflow, ResolveNodeRequest(node_name=name), f"run {next(self.groups)}")

    @rule()
    def undo(self) -> None:
        before = self._before_a_restore()
        result = _send(self.engine, self.workflow, UndoRequest())
        if not self.can_undo:
            assert isinstance(result, UndoResultFailure), result.result_details
            return
        assert isinstance(result, UndoResultSuccess), result.result_details
        added = self._checkpoint()
        self.open_group = None
        if added is not False:
            # Unless the step put back what it changed, so taking it back changes nothing.
            self.current -= 1
            self.live = dict(self.checkpoints[self.current])
        self._assert_untouched_nodes_kept_their_runs(before)

    @rule()
    def redo(self) -> None:
        before = self._before_a_restore()
        result = _send(self.engine, self.workflow, RedoRequest())
        if not self.can_redo:
            assert isinstance(result, RedoResultFailure), result.result_details
            return
        self._checkpoint()
        if self.current + 1 >= len(self.checkpoints):
            assert isinstance(result, RedoResultFailure), result.result_details
            return
        assert isinstance(result, RedoResultSuccess), result.result_details
        self.current += 1
        self.live = dict(self.checkpoints[self.current])
        self.open_group = None
        self._assert_untouched_nodes_kept_their_runs(before)

    @invariant()
    def the_workflow_has_the_values_the_model_has(self) -> None:
        assert {name: _value(self.workflow, name) for name in _NODES} == self.live

    @invariant()
    def undo_and_redo_are_offered_as_the_model_offers_them(self) -> None:
        assert (self.workflow.undo.undo_label is not None) == self.can_undo
        assert (self.workflow.undo.redo_label is not None) == self.can_redo

    def _before_a_restore(self) -> dict[str, tuple[str, NodeResolutionState]]:
        """Each node's value and run state."""
        states = {}
        for name in _NODES:
            node = _node(self.workflow, name)
            assert node is not None
            states[name] = (self.live[name], node.state)
        return states

    def _assert_untouched_nodes_kept_their_runs(self, before: dict[str, tuple[str, NodeResolutionState]]) -> None:
        for name, (value, state) in before.items():
            if self.live[name] != value:
                continue
            node = _node(self.workflow, name)
            assert node is not None
            assert node.state is state, f"'{name}' lost its run, though its value stayed '{value}'"

    def _change(self, name: str, value: str, kind: int) -> None:
        if self.live[name] == value:
            return
        self.live[name] = value
        self.drift = max(self.drift, kind)

    def _checkpoint(self) -> bool | None:
        """Take a checkpoint. Return whether it added one for a pending step, or None when no step was pending."""
        added = None
        if self.current < 0:
            self.checkpoints = [dict(self.live)]
            self.current = 0
        elif self.drift == _STEP_PENDING:
            added = self.live != self.checkpoints[self.current]
            if added:
                del self.checkpoints[self.current + 1 :]
                self.checkpoints.append(dict(self.live))
                self.current += 1
        else:
            if self.drift == _OUTSIDE_EDIT and self.live != self.checkpoints[self.current]:
                del self.checkpoints[self.current + 1 :]
            self.checkpoints[self.current] = dict(self.live)
        self.drift = _CLEAN
        return added


class TestAnyOrderOfChanges:
    def test_keeps_to_the_model_of_the_history(self, engine: Engine) -> None:
        class _OnThisEngine(_AnyOrderOfChanges):
            def __init__(self) -> None:
                super().__init__(engine)

        run_state_machine_as_test(
            _OnThisEngine,
            settings=settings(max_examples=40, stateful_step_count=30, deadline=None, database=None),
        )
