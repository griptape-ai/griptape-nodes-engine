from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import logging
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol, cast
from uuid import uuid4

from griptape_nodes.common import failure_trees
from griptape_nodes.common.node_executor import current_executing_node_name
from griptape_nodes.common.parameter_hydration import hydrate_parameter_values
from griptape_nodes.common.strict_mode import (
    STRICT_MODE,
    StrictModeScope,
    StrictModeScopeKind,
    StrictModeSeverity,
)
from griptape_nodes.exe_types.local_objects import cache_outputs_for_egress

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence

    from griptape_nodes.node_library.library_declarations import LibraryDeclaration, NodeDeclaration
    from griptape_nodes.node_library.library_registry import LibrarySchema
    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.events.execution_events import NodeMetadata
    from griptape_nodes.retained_mode.managers.event_manager import EventManager
    from griptape_nodes.retained_mode.managers.worker_manager import WorkerManager
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime
from griptape_nodes.common.isolated_execution_scope import IsolatedExecutionScope, current_isolated_execution_scope
from griptape_nodes.drivers.cloud_credentials import resolve_cloud_host
from griptape_nodes.exe_types.base_iterative_nodes import (
    BaseIterativeEndNode,
    BaseIterativeStartNode,
)
from griptape_nodes.exe_types.connections import Direction, value_on_connection
from griptape_nodes.exe_types.core_types import (
    BaseNodeElement,
    InvalidParameterValueError,
    Parameter,
    ParameterContainer,
    ParameterGroup,
    ParameterList,
    ParameterMessage,
    ParameterMode,
    ParameterType,
    ParameterTypeBuiltin,
    Trait,
)
from griptape_nodes.exe_types.flow import ControlFlow
from griptape_nodes.exe_types.node_groups import NodeGroupMembershipError, SubflowNodeGroup
from griptape_nodes.exe_types.node_groups.base_node_group import BaseNodeGroup
from griptape_nodes.exe_types.node_loading import loading_node_name, node_loading
from griptape_nodes.exe_types.node_metadata import without_first_size
from griptape_nodes.exe_types.node_types import (
    ISOLATED_EXECUTION,
    LOCAL_EXECUTION,
    BaseNode,
    ConfigurationNode,
    ErrorProxyNode,
    NodeDependencies,
    NodeResolutionState,
    TransformedParameterValue,
    _values_differ,
    aprocess_scope,
    connection_feed_scope,
)
from griptape_nodes.exe_types.parameter_mutation import sanctioned_parameter_mutation
from griptape_nodes.exe_types.trait_state import TraitStateEntry
from griptape_nodes.files.directory import DirectoryDestinationProvider
from griptape_nodes.files.file import FileDestinationProvider
from griptape_nodes.files.file_sequence import FileSequenceDestinationProvider
from griptape_nodes.machines.dag_builder import NodeState
from griptape_nodes.node_library.library_declarations import (
    ArbitraryPythonExecutionNodeProperty,
    LifecycleStageLibraryProperty,
    LifecycleStageNodeProperty,
    ModelProviderUsageNodeProperty,
    ModelUsageNodeProperty,
    find_model_catalog,
    resolve_node_models,
)
from griptape_nodes.node_library.library_registry import LibraryNameAndVersion, LibraryRegistry
from griptape_nodes.retained_mode.engine import EngineScoped
from griptape_nodes.retained_mode.events import converters
from griptape_nodes.retained_mode.events.base_events import (
    EventRequest,
    RequestPayload,
    ResultDetails,
    ResultPayload,
    ResultPayloadFailure,
)
from griptape_nodes.retained_mode.events.connection_events import (
    CreateConnectionRequest,
    CreateConnectionResultSuccess,
    DeleteConnectionRequest,
    DeleteConnectionResultSuccess,
    IncomingConnection,
    ListConnectionsForNodeRequest,
    ListConnectionsForNodeResultFailure,
    ListConnectionsForNodeResultSuccess,
    OutgoingConnection,
)
from griptape_nodes.retained_mode.events.destination_events import (
    GetConnectedDirectoryDestinationRequest,
    GetConnectedDirectoryDestinationResultFailure,
    GetConnectedDirectoryDestinationResultSuccess,
    GetConnectedFileDestinationRequest,
    GetConnectedFileDestinationResultFailure,
    GetConnectedFileDestinationResultSuccess,
    GetConnectedFileSequenceDestinationRequest,
    GetConnectedFileSequenceDestinationResultFailure,
    GetConnectedFileSequenceDestinationResultSuccess,
)
from griptape_nodes.retained_mode.events.execution_events import (
    CancelExecuteNodeRequest,
    CancelExecuteNodeResultSuccess,
    CancelFlowRequest,
    ExecuteNodeRequest,
    ExecuteNodeResultFailure,
    ExecuteNodeResultSuccess,
    ResolveNodeRequest,
    ResolveNodeResultFailure,
    ResolveNodeResultSuccess,
    StartFlowResultFailure,
)
from griptape_nodes.retained_mode.events.flow_events import (
    PACKAGED_FLOW_BOUNDARY_KEY,
    CreateFlowRequest,
    CreateFlowResultSuccess,
    ListNodesInFlowRequest,
    ListNodesInFlowResultSuccess,
)
from griptape_nodes.retained_mode.events.library_events import (
    GetLibraryMetadataRequest,
    GetLibraryMetadataResultSuccess,
)
from griptape_nodes.retained_mode.events.node_events import (
    AddNodesToNodeGroupRequest,
    AddNodesToNodeGroupResultFailure,
    AddNodesToNodeGroupResultSuccess,
    BatchSetNodeLockStateRequest,
    BatchSetNodeLockStateResultFailure,
    BatchSetNodeLockStateResultSuccess,
    BatchSetNodeMetadataRequest,
    BatchSetNodeMetadataResultFailure,
    BatchSetNodeMetadataResultSuccess,
    CanResetNodeToDefaultsRequest,
    CanResetNodeToDefaultsResultFailure,
    CanResetNodeToDefaultsResultSuccess,
    CreateNodeRequest,
    CreateNodeResultFailure,
    CreateNodeResultSuccess,
    DeleteNodeRequest,
    DeleteNodeResultFailure,
    DeleteNodeResultSuccess,
    DeserializeNodeFromCommandsRequest,
    DeserializeNodeFromCommandsResultFailure,
    DeserializeNodeFromCommandsResultSuccess,
    DeserializeSelectedNodesFromCommandsRequest,
    DeserializeSelectedNodesFromCommandsResultFailure,
    DeserializeSelectedNodesFromCommandsResultSuccess,
    DuplicateSelectedNodesRequest,
    DuplicateSelectedNodesResultFailure,
    DuplicateSelectedNodesResultSuccess,
    GetAllNodeInfoRequest,
    GetAllNodeInfoResultFailure,
    GetAllNodeInfoResultSuccess,
    GetFlowForNodeRequest,
    GetFlowForNodeResultFailure,
    GetFlowForNodeResultSuccess,
    GetNodeMetadataRequest,
    GetNodeMetadataResultFailure,
    GetNodeMetadataResultSuccess,
    GetNodeResolutionStateRequest,
    GetNodeResolutionStateResultFailure,
    GetNodeResolutionStateResultSuccess,
    ListParametersOnNodeRequest,
    ListParametersOnNodeResultFailure,
    ListParametersOnNodeResultSuccess,
    MoveNodeToNewFlowRequest,
    RemoveNodeFromNodeGroupRequest,
    RemoveNodeFromNodeGroupResultFailure,
    RemoveNodeFromNodeGroupResultSuccess,
    ResetNodeToDefaultsRequest,
    ResetNodeToDefaultsResultFailure,
    ResetNodeToDefaultsResultSuccess,
    SendNodeMessageRequest,
    SendNodeMessageResultFailure,
    SendNodeMessageResultSuccess,
    SerializedNodeCommands,
    SerializedParameterValueTracker,
    SerializedSelectedNodesCommands,
    SerializeNodeToCommandsRequest,
    SerializeNodeToCommandsResultFailure,
    SerializeNodeToCommandsResultSuccess,
    SerializeSelectedNodesToCommandsRequest,
    SerializeSelectedNodesToCommandsResultFailure,
    SerializeSelectedNodesToCommandsResultSuccess,
    SetLockNodeStateRequest,
    SetLockNodeStateResultFailure,
    SetLockNodeStateResultSuccess,
    SetNodeMetadataRequest,
    SetNodeMetadataResultFailure,
    SetNodeMetadataResultSuccess,
    UnresolveNodeRequest,
    UnresolveNodeResultFailure,
    UnresolveNodeResultSuccess,
    ValueLeftOut,
)
from griptape_nodes.retained_mode.events.object_events import (
    RenameObjectRequest,
    RenameObjectResultSuccess,
)
from griptape_nodes.retained_mode.events.parameter_events import (
    AddParameterGroupToNodeRequest,
    AddParameterGroupToNodeResultFailure,
    AddParameterGroupToNodeResultSuccess,
    AddParameterToNodeRequest,
    AddParameterToNodeResultFailure,
    AddParameterToNodeResultSuccess,
    AlterParameterDetailsRequest,
    AlterParameterDetailsResultFailure,
    AlterParameterDetailsResultSuccess,
    AlterParameterGroupDetailsRequest,
    AlterParameterGroupDetailsResultFailure,
    AlterParameterGroupDetailsResultSuccess,
    ConversionConfig,
    GetCompatibleParametersRequest,
    GetCompatibleParametersResultFailure,
    GetCompatibleParametersResultSuccess,
    GetConnectionsForParameterRequest,
    GetConnectionsForParameterResultFailure,
    GetConnectionsForParameterResultSuccess,
    GetNodeElementDetailsRequest,
    GetNodeElementDetailsResultFailure,
    GetNodeElementDetailsResultSuccess,
    GetParameterDetailsRequest,
    GetParameterDetailsResultFailure,
    GetParameterDetailsResultSuccess,
    GetParameterValueRequest,
    GetParameterValueResultFailure,
    GetParameterValueResultSuccess,
    MigrateParameterRequest,
    MigrateParameterResultFailure,
    MigrateParameterResultSuccess,
    MoveElementToPositionRequest,
    MoveElementToPositionResultFailure,
    MoveElementToPositionResultSuccess,
    ParameterAndMode,
    RemoveParameterFromNodeRequest,
    RemoveParameterFromNodeResultFailure,
    RemoveParameterFromNodeResultSuccess,
    RemoveParameterGroupFromNodeRequest,
    RemoveParameterGroupFromNodeResultFailure,
    RemoveParameterGroupFromNodeResultSuccess,
    RenameParameterGroupRequest,
    RenameParameterGroupResultFailure,
    RenameParameterGroupResultSuccess,
    RenameParameterRequest,
    RenameParameterResultFailure,
    RenameParameterResultSuccess,
    ReorderParameterListItemRequest,
    ReorderParameterListItemResultFailure,
    ReorderParameterListItemResultSuccess,
    SetParameterValueRequest,
    SetParameterValueResultFailure,
    SetParameterValueResultSuccess,
)
from griptape_nodes.retained_mode.events.validation_events import (
    ValidateNodeDependenciesRequest,
    ValidateNodeDependenciesResultFailure,
    ValidateNodeDependenciesResultSuccess,
)
from griptape_nodes.retained_mode.events.worker_events import WorkerGoneError
from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
    AuthorizationCheckpoint,
    CheckpointAction,
    CheckpointAttribute,
    CheckpointDenial,
    CheckpointSubjectType,
)
from griptape_nodes.retained_mode.managers.context_manager import ContextManager
from griptape_nodes.retained_mode.managers.flow_layout import (
    NO_GROUP_LIMITS,
    CanvasPoint,
    GroupContent,
    GroupGrowth,
    GroupInsets,
    NodeBox,
    PlacedBox,
    fit_group_box,
    group_content,
    group_content_origin,
    group_size_from_metadata,
    grow_group_box,
    keep_clear_of_neighbors,
    place_beside_feeders,
    stack_below,
    to_absolute,
    to_relative,
)
from griptape_nodes.retained_mode.managers.group_geometry import (
    group_insets,
    node_absolute_position,
    node_canvas_size,
    node_position,
)
from griptape_nodes.retained_mode.managers.library_manager import LibraryManager
from griptape_nodes.retained_mode.managers.run_queue import RunSpec
from griptape_nodes.retained_mode.managers.workflow.loading import is_loading_workflow
from griptape_nodes.retained_mode.request_handlers import handles
from griptape_nodes.retained_mode.retained_mode import OffsetSide, calculate_relative_position
from griptape_nodes.serialization.commands import (
    ALLOWED_ELEMENT_MODIFICATION_COMMAND_TYPES,
    CommandsFormatError,
    decode_commands,
    encode_commands,
)
from griptape_nodes.serialization.legacy_pickle import (
    LegacyPickleError,
    read_legacy_clipboard_commands,
    read_legacy_clipboard_value,
)
from griptape_nodes.serialization.values import (
    JsonValue,
    UndecodedValue,
    Unencodable,
    ValueEncodeError,
    decode_value,
    dump_json,
    encodable_default,
    try_encode,
    value_key,
)
from griptape_nodes.traits.trait_resolver import resolve_trait
from griptape_nodes.utils.budget_refusal import BudgetExceededError, BudgetRefusal, refusal_from_exception
from griptape_nodes.utils.budget_refusal import describe as describe_budget_refusal
from griptape_nodes.utils.budget_refusal import log_line as budget_log_line
from griptape_nodes.utils.exception_utils import readable_exception_message

logger = logging.getLogger("griptape_nodes")

# Sentinel for "key not present in node.parameter_values". Distinct from None
# so a legitimately-stored None does not collide with "missing".
_PARAM_MISSING = object()

# A worker's own top-level flow, under which each execution's copy of a node gets a flow of its own.
# Nodes and flows share one namespace, so the name is one no node is given.
_WORKER_COPIES_FLOW_NAME = "__worker_node_copies__"

# A node in one of these states owes the running flow nothing further, so deleting it takes
# nothing away from the run.
_SETTLED_NODE_STATES = frozenset({NodeState.DONE, NodeState.CANCELED, NodeState.ERRORED})

# A node in one of these states has not been dispatched yet. Dispatch is when a node collects
# values from its upstream nodes (see ExecuteDagState.collect_values_from_upstream_nodes), so a
# node still in one of these states has NOT received its inputs and would fall back to its
# parameter defaults if an upstream disappeared first.
_UNCOLLECTED_NODE_STATES = frozenset({NodeState.WAITING, NodeState.QUEUED})


# Reference copies shared by a batch of serializations, keyed by node class, library, and node type.
_ReferenceNodes = dict[tuple[type, Any, Any], BaseNode]

_shared_reference_nodes: ContextVar[_ReferenceNodes | None] = ContextVar("shared_reference_nodes", default=None)


@dataclass
class _FlowCancelOutcome:
    """What deleting a node did to the workflow that was running, if any.

    Both halves are worth reporting: a delete that could not stop the run has to fail, and a delete
    that did stop it has to say so, or the run appears to stop for no stated reason.
    """

    failure: ResultPayload | None = None
    cancelled_for_node_name: str | None = None


@dataclass
class _StackedMembers:
    """Members of a group the engine stacked below the others because they joined with no position and no feeder.

    A caller often wires a node only after creating it in a group, so the engine stacks it first and has
    to place it again once its feeder is known. These records let it: while the group's box is still
    `box_after` and a member is still where it was stacked, the engine may take that growth back and
    place the member again. Kept in memory only; nothing here is saved.

    Attributes:
        group: The group, to tell it apart from a later group with the same name.
        box_before: The group's canvas box before the engine stacked the first of these members.
        box_after: The group's canvas box the engine last wrote.
        positions: Each stacked member's position relative to the group, by name.
    """

    group: BaseNodeGroup
    box_before: PlacedBox
    box_after: PlacedBox
    positions: dict[str, CanvasPoint]


@dataclass(frozen=True)
class _MemberPlacementInputs:
    """What placing a group's members needs besides the group.

    Attributes:
        group_origin: The group's top-left on the canvas.
        joined_at: Canvas positions of members that just joined, read before they joined.
        insets: The space the group leaves around its members.
        content: Where placed members may go; no limits when the group is fitted from scratch.
        reposition: Members to place again as if they had no position.
        growth: The boxes beside the group that its growth should keep clear of; None when the group is
            fitted from scratch.
    """

    group_origin: CanvasPoint
    joined_at: Mapping[str, CanvasPoint]
    insets: GroupInsets
    content: GroupContent
    reposition: frozenset[str]
    growth: GroupGrowth | None = None


@dataclass(frozen=True)
class _MemberPlacement:
    """Every member's canvas box, and which members were stacked below the others for want of a feeder."""

    boxes: list[PlacedBox]
    stacked: list[str]


class _ConvertsToSpec[SpecT](Protocol):
    def to_spec(self) -> SpecT: ...


@dataclass
class _ConnectedDestination[SpecT]:
    """The destination a settings node connected to a parameter supplies; ``spec`` is None when none is connected."""

    spec: SpecT | None
    details: str


class _ConnectedDestinationError(Exception):
    """A connected destination could not be read; the message is the request's failure details."""


@dataclass
class _NodeStructureCommands:
    """The commands that rebuild a node's structure beyond its ``__init__`` shape.

    Attributes:
        commands: Group and parameter adds and alters, in the order they must run.
        omitted_parameter_names: Parameters left out of the commands, whose values must be left out too.
    """

    commands: list[RequestPayload]
    omitted_parameter_names: set[str]


class CanResetResult(NamedTuple):
    """Result of checking if a node can be reset to defaults.

    Attributes:
        can_reset: True if the node can be reset to defaults, False otherwise
        editor_tooltip_reason: Optional explanation if node cannot be reset
    """

    can_reset: bool
    editor_tooltip_reason: str | None


@dataclass
class SerializedGroupResult:
    """Result of serializing a group node with its children.

    This dataclass is used when serializing group nodes for copy/paste operations.
    It contains the serialized group node itself, along with all implicitly selected
    child nodes and their UUIDs for deserialization remapping.

    Attributes:
        group_command: The serialized group node command (None if serialization failed)
        group_parameter_commands: Parameter value commands for the group
        child_commands: List of serialized child node commands (excluding already-selected ones)
        child_parameter_commands: Dict mapping child UUIDs to their parameter value commands
        child_uuids: List of child node UUIDs for UUID-to-name remapping during deserialization
    """

    group_command: SerializedNodeCommands | None
    group_parameter_commands: list[SerializedNodeCommands.IndirectSetParameterValueCommand]
    child_commands: list[SerializedNodeCommands]
    child_parameter_commands: dict[
        SerializedNodeCommands.NodeUUID, list[SerializedNodeCommands.IndirectSetParameterValueCommand]
    ]
    child_uuids: list[SerializedNodeCommands.NodeUUID]


class CopiedNodesError(Exception):
    """Copied nodes could not be read for pasting. The message completes 'Failed because ...'."""


class _NodeInstantiationDeniedError(Exception):
    """Raised inside node creation when the license policy denies the node type.

    Caught by the same handler path that substitutes an Error Proxy for a node
    whose library failed to load, so a denied node surfaces identically: a proxy
    carrying the missing-permission detail, or a failure result when the caller
    opted out of proxy substitution. It keeps the structured `denial` and the resolved
    library name so the proxy can show every violated rule and name the real library.
    """

    def __init__(self, denial: CheckpointDenial, library_name: str) -> None:
        super().__init__(denial.reason(separator="\n"))
        self.denial = denial
        self.library_name = library_name


@dataclass(frozen=True)
class ResolveNodeSpec(RunSpec):
    """A run of one node, from a `ResolveNodeRequest`."""

    request: ResolveNodeRequest
    workflow: WorkflowRuntime
    flow_name: str
    node_name: str

    async def execute(self, engine: Engine) -> ResultPayload:
        try:
            node = engine.node_manager.get_node_by_name_in(self.workflow, self.node_name)
        except ValueError as e:
            return ResolveNodeResultFailure(
                validation_exceptions=[e], result_details=f'Resolve failure. "{self.node_name}" does not exist. {e}'
            )
        flow = self.workflow.objects.get_as_type(self.flow_name, ControlFlow)
        if flow is None:
            return self.failure(f'Failed to fetch parent flow for "{self.node_name}"')
        return await engine.node_manager.execute_resolve_node(
            self.workflow, node, flow, debug_mode=self.request.debug_mode
        )

    def failure(self, details: str) -> ResultPayload:
        return ResolveNodeResultFailure(validation_exceptions=[], result_details=details)


def _feeders_first(boxes: Sequence[NodeBox], feeder_names_of: Mapping[str, set[str]]) -> list[NodeBox]:
    """`boxes` with each one after those of them that feed it, otherwise in their given order.

    When the rest all feed each other in a loop, the first of them goes next.
    """
    pending = list(boxes)
    pending_names = {box.name for box in pending}
    ordered: list[NodeBox] = []
    while pending:
        ready = next(
            (box for box in pending if not (feeder_names_of.get(box.name, set()) & pending_names) - {box.name}),
            pending[0],
        )
        ordered.append(ready)
        pending.remove(ready)
        pending_names.discard(ready.name)
    return ordered


class NodeManager(EngineScoped):
    """Creates, moves, and runs a workflow's nodes.

    The node bookkeeping (each node's parent flow, the nodes running on a worker) belongs to a workflow
    and lives on its runtime. Handlers and engine code act on the workflow they are handed, through
    methods that take it first (`get_node_by_name_in(workflow, name)`). The methods without a workflow
    are edge methods for code that is not handed one; they act on the open workflow, and their lookups
    find nothing when no workflow is open.
    """

    def __init__(self, event_manager: EventManager, *, engine: Engine | None = None) -> None:
        super().__init__(engine)

        # Worker-side: request_id → (asyncio.Task, BaseNode) for the aprocess
        # task currently handling an ExecuteNodeRequest. Populated in
        # _hydrate_and_run_node (which captures asyncio.current_task), cleared
        # in its finally. Used by on_cancel_execute_node_request to locate the
        # task to cancel.
        self._worker_inflight_aprocesses: dict[str, tuple[asyncio.Task, BaseNode]] = {}

        # Held while a list's `over_limit` is worked out and written, so two threads refreshing the same
        # list can't finish in the opposite order to the one they read in.
        self._over_limit_lock = threading.Lock()

        # Group members the engine stacked for want of a feeder, by group name, so they can be placed beside
        # their feeder when it is wired to them. See `place_beside_new_feeder`.
        self._stacked_members: dict[str, _StackedMembers] = {}

        event_manager.register_request_handlers(self)

    def handle_node_rename(self, workflow: WorkflowRuntime, old_name: str, new_name: str) -> None:
        # Get the node itself
        node = self.get_node_by_name_in(workflow, old_name)
        # Get all connections for this node and update them.
        flow_name = workflow.nodes.parent_flow_name(old_name)
        flow = self.engine.flow_manager.get_flow_by_name_in(workflow, flow_name)
        connections = workflow.flows.connections
        # Get all incoming and outgoing connections and update them.
        if old_name in connections.incoming_index:
            incoming_connections = connections.incoming_index[old_name]
            for connection_ids in incoming_connections.values():
                for connection_id in connection_ids:
                    connection = connections.connections[connection_id]
                    connection.target_node.name = new_name
            temp = connections.incoming_index.pop(old_name)
            connections.incoming_index[new_name] = temp
        if old_name in connections.outgoing_index:
            outgoing_connections = connections.outgoing_index[old_name]
            for connection_ids in outgoing_connections.values():
                for connection_id in connection_ids:
                    connection = connections.connections[connection_id]
                    connection.source_node.name = new_name
            temp = connections.outgoing_index.pop(old_name)
            connections.outgoing_index[new_name] = temp

        # Update parent group membership if node belongs to a group
        parent_group = node.parent_group
        if parent_group is not None and isinstance(parent_group, BaseNodeGroup):
            parent_group.handle_child_node_rename(old_name, new_name)

        # update the node in the flow!
        flow.remove_node(old_name)
        node.name = new_name
        flow.add_node(node)
        # Replace the old node name and its parent.
        workflow.nodes.rename_node(old_name, new_name)

    def handle_flow_rename(self, workflow: WorkflowRuntime, old_name: str, new_name: str) -> None:
        # Find all instances where a node had the old parent and update it to the new one.
        workflow.nodes.rename_flow(old_name, new_name)

    def _cleanup_node_on_failed_deserialization(self, workflow: WorkflowRuntime, node_name: str) -> None:
        """Clean up a node that failed during deserialization.

        This method deletes the node (which cascades to delete all connections).

        Args:
            workflow: The workflow the node was deserialized into
            node_name: The name of the node to delete
        """
        delete_node_request = DeleteNodeRequest(node_name=node_name)
        delete_result = workflow.handle_request(delete_node_request)
        if delete_result.failed():
            logger.warning(
                "Failed to clean up node '%s' after deserialization failure: %s",
                node_name,
                delete_result.result_details,
            )

    def _cleanup_created_nodes(self, workflow: WorkflowRuntime, node_names: list[str]) -> None:
        """Clean up multiple nodes that were created during a failed deserialization.

        This method deletes all nodes (which cascades to delete all connections).

        Args:
            workflow: The workflow the nodes were deserialized into
            node_names: The list of node names to delete
        """
        for node_name in node_names:
            self._cleanup_node_on_failed_deserialization(workflow, node_name)

    @staticmethod
    def _node_checkpoint_attributes(
        *,
        node_type: str,
        node_declarations: Sequence[NodeDeclaration],
        library_declarations: Sequence[LibraryDeclaration],
    ) -> dict[str, Any]:
        """Resolve the facts a hook may gate node instantiation on.

        `id` is the node type (so a policy can match a specific node type).
        `lifecycle_stage` is the node's effective stage: its own override when
        declared, else the library stage it inherits, omitted when neither states
        one. `executes_arbitrary_code` is the node's declared flag (absent means
        False). `model_ids` / `provider_ids` / `model_families` are the catalog
        handles a node binds to (see `_node_model_checkpoint_facts`), present only
        when the node declares model usage. The engine supplies what it resolved; a
        policy reads what it wants.

        Takes declaration lists rather than a registered `Library` so the identical
        gate runs from a loaded library (node instantiation) and from a library
        schema (library-load fitness preview), before any module is imported.
        """
        attributes: dict[str, Any] = {CheckpointAttribute.ID: node_type}
        node_stage = next(
            (
                declaration.stage
                for declaration in node_declarations
                if isinstance(declaration, LifecycleStageNodeProperty)
            ),
            None,
        )
        if node_stage is not None:
            attributes[CheckpointAttribute.LIFECYCLE_STAGE] = node_stage.value
        else:
            library_stage = next(
                (
                    declaration.stage
                    for declaration in library_declarations
                    if isinstance(declaration, LifecycleStageLibraryProperty)
                ),
                None,
            )
            if library_stage is not None:
                attributes[CheckpointAttribute.LIFECYCLE_STAGE] = library_stage.value
        arbitrary = next(
            (
                declaration
                for declaration in node_declarations
                if isinstance(declaration, ArbitraryPythonExecutionNodeProperty)
            ),
            None,
        )
        attributes[CheckpointAttribute.EXECUTES_ARBITRARY_CODE] = (
            bool(arbitrary.executes_arbitrary_python) if arbitrary else False
        )
        attributes.update(
            NodeManager._node_model_checkpoint_facts(
                node_declarations=node_declarations, library_declarations=library_declarations
            )
        )
        return attributes

    @staticmethod
    def _node_model_checkpoint_facts(
        *,
        node_declarations: Sequence[NodeDeclaration],
        library_declarations: Sequence[LibraryDeclaration],
    ) -> dict[str, Any]:
        """The model facts a node binds to, resolved against the library's model catalog.

        A node declares its models via `model_usage` (specific catalog ids) or
        `model_provider_usage` (whole providers). Resolving those against the
        library's `model_catalog` yields the concrete provider/model/family handles
        a policy gates on, so a provider/family/model-specific node is denied by the
        same `InstantiateNode` checkpoint that gates lifecycle and arbitrary code
        (and its reasons join the same denial). Returns `model_ids`, `provider_ids`,
        and `model_families`, each omitted when empty. A node that declares no model
        usage contributes nothing, so non-model nodes skip catalog resolution.
        """
        declared_provider_ids = [
            provider_id
            for declaration in node_declarations
            if isinstance(declaration, ModelProviderUsageNodeProperty)
            for provider_id in declaration.provider_ids
        ]
        declared_model_ids = [
            model_id
            for declaration in node_declarations
            if isinstance(declaration, ModelUsageNodeProperty)
            for model_id in declaration.model_ids
        ]
        if not declared_provider_ids and not declared_model_ids:
            return {}

        # Directly declared handles match a policy even when the catalog is absent
        # or a provider declares no concrete models. The catalog enriches them with
        # the provider a `model_usage` id belongs to and each model's family.
        model_ids = list(declared_model_ids)
        provider_ids = list(declared_provider_ids)
        families: list[str] = []
        catalog = find_model_catalog(library_declarations)
        if catalog is not None:
            for resolved in resolve_node_models(catalog, node_declarations):
                model_ids.append(resolved.model_id)
                provider_ids.append(resolved.provider_id)
                if resolved.model.family:
                    families.append(resolved.model.family)

        facts: dict[str, Any] = {}
        if model_ids:
            facts[CheckpointAttribute.MODEL_IDS] = list(dict.fromkeys(model_ids))
        if provider_ids:
            facts[CheckpointAttribute.PROVIDER_IDS] = list(dict.fromkeys(provider_ids))
        if families:
            facts[CheckpointAttribute.MODEL_FAMILIES] = list(dict.fromkeys(families))
        return facts

    @staticmethod
    def _evaluate_node_instantiation_checkpoint(
        *,
        node_type: str,
        node_declarations: Sequence[NodeDeclaration],
        library_declarations: Sequence[LibraryDeclaration],
        event_manager: EventManager,
    ) -> CheckpointDenial | None:
        """Ask any registered authorization hook whether this node type may be instantiated.

        Single source for the `InstantiateNode` checkpoint, shared by the
        instantiation path (CreateNode) and the library-load fitness preview so both
        resolve the same action and facts from whatever declarations they hold.
        """
        return event_manager.evaluate_authorization_checkpoint(
            AuthorizationCheckpoint(
                action=CheckpointAction.INSTANTIATE_NODE,
                subject_type=CheckpointSubjectType.NODE_TYPE,
                subject_id=node_type,
                attributes=NodeManager._node_checkpoint_attributes(
                    node_type=node_type,
                    node_declarations=node_declarations,
                    library_declarations=library_declarations,
                ),
            )
        )

    @staticmethod
    def _enforce_instantiation_checkpoint(
        *, node_type: str, specific_library_name: str | None, event_manager: EventManager
    ) -> None:
        """Raise `_NodeInstantiationDeniedError` when the policy denies this node type.

        Raised rather than returned so a denial joins the Error Proxy substitution
        path in `on_create_node_request`, identical to a node whose library failed
        to load. The error carries the whole denial, so every missing permission
        survives, along with the name of the library the node type resolved to.
        """
        library = LibraryRegistry.get_library_for_node_type(node_type, specific_library_name)
        denial = NodeManager._evaluate_node_instantiation_checkpoint(
            node_type=node_type,
            node_declarations=library.get_node_metadata(node_type).declarations,
            library_declarations=library.get_metadata().declarations,
            event_manager=event_manager,
        )
        if denial is not None:
            raise _NodeInstantiationDeniedError(denial, library.get_library_data().name)

    @staticmethod
    def evaluate_schema_node_instantiation_denials(
        schema: LibrarySchema, *, event_manager: EventManager
    ) -> dict[str, CheckpointDenial]:
        """Denials that would block instantiating each node type a library schema declares.

        Lets library-load fitness preview the node-instantiation gate without
        importing the library's modules: a denied node type becomes a library
        problem now and, when later instantiated, an Error Proxy. Returns one entry
        per denied node type (class name -> denial); permitted node types are
        omitted. With no authorization hook installed every node is permitted, so
        the result is empty.
        """
        denials: dict[str, CheckpointDenial] = {}
        for node in schema.nodes:
            denial = NodeManager._evaluate_node_instantiation_checkpoint(
                node_type=node.class_name,
                node_declarations=node.metadata.declarations,
                library_declarations=schema.metadata.declarations,
                event_manager=event_manager,
            )
            if denial is not None:
                denials[node.class_name] = denial
        return denials

    def _describe_node_creation_failure(self, err: Exception, *, node_type: str, library_name: str | None) -> str:
        """Explain why a node could not be created, in terms the artist can act on.

        A library that loaded with problems still registers, so the raw exception is usually just
        "node type not found" and says nothing about the real cause. The library's recorded problems
        and any pending restart name what actually went wrong.

        Args:
            err: The exception raised while creating the node
            node_type: Node type that was being created, used to find the library when unnamed
            library_name: Library the node type was requested from, if the caller named one
        """
        message = readable_exception_message(err)

        resolved_library_name = library_name
        if resolved_library_name is None:
            resolved_library_name = self.engine.library_manager.catalog.get_library_name_for_node_type(node_type)
        if resolved_library_name is None:
            return message

        library_manager = self.engine.library_manager
        parts = [message]

        problems = library_manager.catalog.get_collated_problems_for_library(resolved_library_name)
        if problems is not None:
            parts.append(f"Library '{resolved_library_name}' reported problems when it loaded:\n{problems}")

        stale_module_explanation = library_manager.catalog.explain_stale_module_failure(resolved_library_name)
        if stale_module_explanation is not None:
            parts.append(stale_module_explanation)

        return "\n\n".join(parts)

    @contextmanager
    def _loading(self, node_name: str, library_name: str | None) -> Iterator[StrictModeScope]:
        """Mark `node_name` as loading while its library's code creates it or applies its saved state.

        Opens a strict-mode load scope that ``graph-access-while-loading`` reports against. Its findings
        also reach an execution that encloses it, as a node's execution in a worker encloses loading
        the copy it runs.
        """
        with (
            node_loading(node_name),
            STRICT_MODE.open_scope(
                kind=StrictModeScopeKind.LOAD,
                subject=node_name,
                library_name=library_name,
                is_worker=self.engine.library_manager.is_worker,
                hand_to_enclosing=True,
            ) as scope,
        ):
            yield scope

    @handles(CreateNodeRequest)
    def on_create_node_request(self, request: CreateNodeRequest, workflow: WorkflowRuntime) -> ResultPayload:  # noqa: C901, PLR0911, PLR0912, PLR0915
        # Validate as much as possible before we actually create one.
        parent_flow_name = request.override_parent_flow_name
        parent_flow = None
        if parent_flow_name is None:
            # Try to get the current context flow
            if not workflow.context.has_current_flow():
                details = (
                    "Attempted to create Node in the Current Context. Failed because the Current Context was empty."
                )
                return CreateNodeResultFailure(result_details=details)
            parent_flow = workflow.context.get_current_flow()
            parent_flow_name = parent_flow.name

        # Does this flow actually exist?
        if parent_flow is None:
            flow_mgr = self.engine.flow_manager
            try:
                parent_flow = flow_mgr.get_flow_by_name_in(workflow, parent_flow_name)
            except KeyError as err:
                details = f"Attempted to create Node of type '{request.node_type}'. Failed when attempting to find the parent Flow. Error: {err}"
                return CreateNodeResultFailure(result_details=details)

        # Now ensure that we're giving a valid name.
        requested_node_name = request.node_name
        if requested_node_name is None:
            # The ask is to use the node's DISPLAY name if no name was specified. If that's blank, we'll use the node type.
            try:
                dest_library = LibraryRegistry.get_library_for_node_type(
                    node_type=request.node_type, specific_library_name=request.specific_library_name
                )
            except KeyError as err:
                details = f"Attempted to create Node of type '{request.node_type}'. Failed when attempting to find the library this node type was in. Error: {err}"
                return CreateNodeResultFailure(result_details=details)

            node_metadata = dest_library.get_node_metadata(request.node_type)
            requested_node_name = node_metadata.display_name
            if not requested_node_name:
                # Fall back to the class name
                requested_node_name = request.node_type

        final_node_name = workflow.objects.generate_name(
            type_name=request.node_type, requested_name=requested_node_name
        )
        remapped_requested_node_name = (request.node_name is not None) and (request.node_name != final_node_name)

        # OK, let's try and create the Node.
        node = None
        try:
            # License-policy checkpoint: gate instantiating this node type on its
            # effective lifecycle stage and arbitrary-code flag. A denial raises
            # (from inside the helper) so it flows into the Error Proxy
            # substitution below -- the same surface a node whose library failed
            # to load uses -- and the proxy carries every missing permission.
            self._enforce_instantiation_checkpoint(
                node_type=request.node_type,
                specific_library_name=request.specific_library_name,
                event_manager=self.engine.event_manager,
            )
            # Not marked as loading: during __init__ a node is in no flow on any path, so whatever it asks
            # about the graph gets the same answer however it is being created.
            node = LibraryRegistry.create_node(
                name=final_node_name,
                node_type=request.node_type,
                specific_library_name=request.specific_library_name,
                metadata=request.metadata,
            )
        # modifying to exception to try to catch all possible issues with node creation.
        except Exception as err:
            # A node's __init__ comes from a separately versioned library, so this renders whatever
            # it raised rather than only exceptions the engine controls.
            details = (
                f"Could not create Node '{final_node_name}' of type '{request.node_type}': "
                f"{readable_exception_message(err)}"
            )
            logger.error(details)

            # Check if we should create an Error Proxy node instead of failing
            if request.create_error_proxy_on_failure:
                try:
                    # A policy denial is a recoverable restriction rather than a broken
                    # node, so the proxy carries the denial reason and renders as a warning
                    # instead of surfacing library-load diagnostics as a hard error.
                    if isinstance(err, _NodeInstantiationDeniedError):
                        node = ErrorProxyNode(
                            name=final_node_name,
                            original_node_type=request.node_type,
                            original_library_name=err.library_name,
                            failure_reason=str(err),
                            metadata=request.metadata,
                            denial=err.denial,
                        )
                    else:
                        failure_reason = self._describe_node_creation_failure(
                            err, node_type=request.node_type, library_name=request.specific_library_name
                        )
                        # Create ErrorProxyNode directly since it needs special initialization
                        node = ErrorProxyNode(
                            name=final_node_name,
                            original_node_type=request.node_type,
                            original_library_name=request.specific_library_name or "Unknown",
                            failure_reason=failure_reason,
                            metadata=request.metadata,
                        )

                    logger.warning(
                        "Created Error Proxy (placeholder) node '%s' to substitute for failed '%s'",
                        final_node_name,
                        request.node_type,
                    )
                except Exception as proxy_err:
                    details = f"Failed to create Error Proxy (placeholder) node: {proxy_err}"
                    return CreateNodeResultFailure(result_details=details)
            else:
                return CreateNodeResultFailure(result_details=details)
        # Add it to the Flow.
        parent_flow.add_node(node)

        # Record keeping.
        self.engine.object_manager.add_object_by_name_in(workflow, node.name, node)
        workflow.nodes.name_to_parent_flow_name[node.name] = parent_flow_name

        # We don't want to start in a resolving state, bump it back to unresolved.
        state = request.resolution
        if state == NodeResolutionState.RESOLVING:
            state = NodeResolutionState.UNRESOLVED
            logger.warning(
                "Node '%s' was created in a RESOLVING state. This is not allowed. Setting to UNRESOLVED.", node.name
            )
        # A library may react to its node's state while it is being created, so this is part of creating it.
        with self._loading(node.name, request.specific_library_name) as state_scope:
            node.state = NodeResolutionState(state)

        if request.set_as_new_context:
            logger.warning(
                "CreateNodeRequest for Node '%s' set set_as_new_context, which is deprecated and ignored. "
                "Name the node on later requests, or send them inside a ContextManager().node() block.",
                final_node_name,
            )

        # Success message based on whether we used Current Context or explicit flow
        if request.override_parent_flow_name is None:
            details = (
                f"Successfully created Node '{final_node_name}' in the Current Context (Flow '{parent_flow_name}')"
            )
        else:
            details = f"Successfully created Node '{final_node_name}' in Flow '{parent_flow_name}'"

        log_level = logging.DEBUG
        if remapped_requested_node_name:
            details = f"{details}. Had to rename from original node name requested '{request.node_name}' as an object with this name already existed."

        # Handle parent_group_name: add this node to an existing group.
        # This must happen before the paired-node handling below so the auto-created
        # End node can inherit the same group as its Start node.
        if request.parent_group_name:
            try:
                # get_node_by_name_in raises ValueError for a missing node, not KeyError.
                parent_group = self.get_node_by_name_in(workflow, request.parent_group_name)
            except ValueError:
                parent_group = None
                logger.warning(
                    "Attempted to add node '%s' to parent group '%s'. Failed because group was not found.",
                    node.name,
                    request.parent_group_name,
                )

            if parent_group is not None and not isinstance(parent_group, BaseNodeGroup):
                logger.warning(
                    "Attempted to add node '%s' to '%s'. Failed because it is not a BaseNodeGroup.",
                    node.name,
                    request.parent_group_name,
                )
            elif isinstance(parent_group, BaseNodeGroup):
                # add_nodes_to_group can fail mid-way (a SubflowNodeGroup raises RuntimeError when the
                # per-node MoveNodeToNewFlowRequest fails). Keep node creation recoverable rather than
                # letting that escape after the node is already registered, matching node_names_to_add below.
                # Snapshot membership so a failure can release whatever the call actually joined: an add
                # may take in more than it was handed (tethered companions, nodes detached from a
                # previous owner), and the raise denies us its return value.
                members_before_add = set(parent_group.nodes)
                try:
                    parent_group.add_nodes_to_group([node])
                except Exception as err:
                    group_failure = (
                        f"Created the node, but could not add it to group '{request.parent_group_name}': {err}"
                    )
                    logger.warning(
                        "Attempted to add node '%s' to parent group '%s'. Failed with error: %s",
                        node.name,
                        request.parent_group_name,
                        err,
                    )
                    # A failed add leaves nodes listed as members without having been moved into the
                    # group's subflow. Release them so they end up plainly ungrouped instead of
                    # half-joined, and so the reported parent_group_name below matches reality.
                    nodes_to_release = [n for name, n in parent_group.nodes.items() if name not in members_before_add]
                    try:
                        parent_group.remove_nodes_from_group(nodes_to_release)
                    except Exception as cleanup_err:
                        logger.error(
                            "Attempted to release nodes '%s' from group '%s' after a failed add. Failed with error: %s. They may still be listed as members of the group.",
                            [n.name for n in nodes_to_release],
                            request.parent_group_name,
                            cleanup_err,
                        )
                    details = f"{details}. {group_failure}"
                    log_level = logging.WARNING
                else:
                    # A saved workflow already holds the group's geometry; only live additions are fitted.
                    # The node's own position is already relative to the group; one without a position
                    # goes below the other members.
                    if not request.initial_setup and not is_loading_workflow():
                        self.fit_group(workflow, parent_group, refit=not members_before_add)

        # Special handling for paired classes (e.g., create a Start node and it automatically creates a corresponding End node already connected).
        paired_node_name = None
        if isinstance(node, BaseIterativeStartNode) and not request.initial_setup:
            # If it's StartLoop, create an EndLoop and connect it to the StartLoop.
            # Get the class name of the node
            node_class_name = node.__class__.__name__

            # Get the opposing EndNode
            # TODO: (griptape) Get paired classes implemented so we dont need to do name stuff. https://github.com/griptape-ai/griptape-nodes-engine/issues/1549
            end_class_name = node_class_name.replace("Start", "End")

            # Check and see if the class exists
            libraries_with_node_type = LibraryRegistry.get_libraries_with_node_type(end_class_name)
            if not libraries_with_node_type:
                msg = f"Attempted to create a paired set of nodes for Node '{final_node_name}'. Failed because paired class '{end_class_name}' does not exist for start class '{node_class_name}'. The corresponding node will have to be created by hand and attached manually."
                logger.error(msg)  # while this is bad, it's not unsalvageable, so we'll consider this a success.
            else:
                # Place the paired End node in the same group as the Start node (if any).
                paired_parent_group_name = node.parent_group.name if node.parent_group else None
                # Place the End node to the right of the Start node. A Start node created without a
                # position (e.g. over the API) leaves the End node's placement to the client as well.
                end_metadata = {}
                start_position = node.metadata.get("position")
                if start_position is not None:
                    end_metadata["position"] = {"x": start_position["x"] + 650, "y": start_position["y"]}
                # Create the EndNode
                end_loop = workflow.handle_request(
                    CreateNodeRequest(
                        node_type=end_class_name,
                        metadata=end_metadata,
                        override_parent_flow_name=parent_flow_name,
                        parent_group_name=paired_parent_group_name,
                    )
                )
                if not isinstance(end_loop, CreateNodeResultSuccess):
                    msg = f"Attempted to create a paried set of nodes for Node '{final_node_name}'. Failed because paired class '{end_class_name}' failed to get created. The corresponding node will have to be created by hand and attached manually."
                    logger.error(msg)  # while this is bad, it's not unsalvageable, so we'll consider this a success.
                else:
                    # Create Loop between output and input to the start node.
                    loop_connection = workflow.handle_request(
                        CreateConnectionRequest(
                            source_node_name=node.name,
                            source_parameter_name="loop",
                            target_node_name=end_loop.node_name,
                            target_parameter_name="from_start",
                        )
                    )
                    end_node = self.get_node_by_name_in(workflow, end_loop.node_name)
                    if not isinstance(end_node, BaseIterativeEndNode):
                        msg = f"Attempted to create a paried set of nodes for Node '{final_node_name}'. Failed because paired node '{end_loop.node_name}' was not a proper EndLoop instance. The corresponding node will have to be created by hand and attached manually."
                        logger.error(
                            msg
                        )  # while this is bad, it's not unsalvageable, so we'll consider this a success.
                    else:
                        # create the connection - only when we've confirmed correct types
                        node.end_node = end_node
                        end_node.start_node = node
                        # Name the End node so clients use it instead of creating their own.
                        paired_node_name = end_node.name
                        if loop_connection.failed():
                            details = f"{details}. Also created its End node '{paired_node_name}', but failed to connect '{node.name}.loop' to '{paired_node_name}.from_start'. Connect them by hand"
                            log_level = logging.WARNING
                        else:
                            details = f"{details}. Also created its End node '{paired_node_name}' and connected it"

        # Handle subflow_name for BaseNodeGroup nodes
        if request.subflow_name:
            if isinstance(node, BaseNodeGroup):
                # Set the subflow_name in metadata - the group will use this when creating/referencing its subflow
                if node.metadata is None:
                    node.metadata = {}
                node.metadata["subflow_name"] = request.subflow_name
            else:
                warning_details = (
                    f"Attempted to set subflow_name '{request.subflow_name}' on Node '{node.name}'. "
                    f"Failed because node is not a BaseNodeGroup."
                )
                return CreateNodeResultFailure(result_details=warning_details)

        # Handle node_names_to_add for BaseNodeGroup nodes
        positions_converted = False
        if request.node_names_to_add:
            if isinstance(node, BaseNodeGroup):
                nodes_to_add = []
                for node_name in request.node_names_to_add:
                    try:
                        existing_node = self.get_node_by_name_in(workflow, node_name)
                        nodes_to_add.append(existing_node)
                    except ValueError:
                        warning_details = (
                            f"Attempted to add node '{node_name}' to NodeGroup '{node.name}'. "
                            f"Failed because node was not found."
                        )
                        logger.warning(warning_details)
                if nodes_to_add and self._create_keeps_member_positions(request):
                    # The caller placed the members: a saved workflow being loaded, whose members already hold
                    # positions relative to the group, or a client such as the editor that placed them itself.
                    # Add them as they are; fitting would read relative positions as canvas positions.
                    try:
                        node.add_nodes_to_group(nodes_to_add)
                    except Exception as err:
                        warning_msg = f"Failed to add nodes to NodeGroup '{node.name}': {err}"
                        logger.warning(warning_msg)
                elif nodes_to_add:
                    # Live: go through AddNodesToNodeGroupRequest so the group is fitted around its members and
                    # the editor hears AddNodesToNodeGroupResultSuccess, the event it reparents members on.
                    add_result = workflow.handle_request(
                        AddNodesToNodeGroupRequest(
                            node_names=[member.name for member in nodes_to_add],
                            node_group_name=node.name,
                            flow_name=parent_flow_name,
                        )
                    )
                    if isinstance(add_result, AddNodesToNodeGroupResultSuccess):
                        positions_converted = add_result.positions_converted
                    else:
                        logger.warning(
                            "Failed to add nodes to NodeGroup '%s': %s", node.name, add_result.result_details
                        )
            else:
                warning_details = (
                    f"Attempted to add nodes '{request.node_names_to_add}' to Node '{node.name}'. "
                    f"Failed because node is not a BaseNodeGroup."
                )
                logger.warning(warning_details)

        result = CreateNodeResultSuccess(
            node_name=node.name,
            node_type=node.__class__.__name__,
            specific_library_name=request.specific_library_name,
            parent_flow_name=parent_flow_name,
            parent_group_name=node.parent_group.name if node.parent_group else None,
            paired_node_name=paired_node_name,
            positions_converted=positions_converted,
            result_details=ResultDetails(message=details, level=log_level),
        )
        STRICT_MODE.attach_violations_to_result(result, state_scope)
        return result

    def _get_flow_for_node_group_operation(
        self, workflow: WorkflowRuntime, flow_name: str | None
    ) -> AddNodesToNodeGroupResultFailure | None:
        """Get the flow for a node group operation."""
        if flow_name is None:
            if not workflow.context.has_current_flow():
                details = "Attempted to add node to NodeGroup in the Current Context. Failed because the Current Context was empty."
                return AddNodesToNodeGroupResultFailure(result_details=details)
        else:
            try:
                self.engine.flow_manager.get_flow_by_name_in(workflow, flow_name)
            except KeyError as err:
                details = (
                    f"Attempted to add node to NodeGroup. Failed when attempting to find the parent Flow. Error: {err}"
                )
                return AddNodesToNodeGroupResultFailure(result_details=details)
        return None

    def _get_nodes_for_group_operation(
        self, workflow: WorkflowRuntime, node_names: list[str], node_group_name: str
    ) -> list[BaseNode] | AddNodesToNodeGroupResultFailure:
        """Get the list of nodes to add to a group.

        Collects all errors and returns them together if multiple nodes fail.
        """
        nodes = []
        errors = []

        for node_name in node_names:
            node = workflow.objects.get(node_name)
            if node is None:
                errors.append(f"Node '{node_name}' was not found")
                continue

            if not isinstance(node, BaseNode):
                errors.append(f"'{node_name}' is not a node")
                continue

            nodes.append(node)

        if errors:
            details = f"Attempted to add nodes to NodeGroup '{node_group_name}'. Failed for the following nodes: {'; '.join(errors)}"
            return AddNodesToNodeGroupResultFailure(result_details=details)

        return nodes

    def _get_node_group(
        self, workflow: WorkflowRuntime, node_group_name: str, node_names: list[str]
    ) -> BaseNodeGroup | AddNodesToNodeGroupResultFailure:
        """Get the NodeGroup node."""
        node_group = workflow.objects.get(node_group_name)
        if node_group is None:
            details = f"Attempted to add nodes '{node_names}' to NodeGroup '{node_group_name}'. Failed because NodeGroup was not found."
            return AddNodesToNodeGroupResultFailure(result_details=details)

        if not isinstance(node_group, BaseNodeGroup):
            details = f"Attempted to add nodes '{node_names}' to '{node_group_name}'. Failed because '{node_group_name}' is not a NodeGroup."
            return AddNodesToNodeGroupResultFailure(result_details=details)

        return node_group

    @handles(AddNodesToNodeGroupRequest)
    def on_add_nodes_to_node_group_request(
        self, request: AddNodesToNodeGroupRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        """Handle AddNodeToNodeGroupRequest to add a node to an existing NodeGroup.

        In a SubflowNodeGroup, tethered nodes travel together: adding an iterative Start node also
        adds its paired End node (and vice versa), so the pair is never split across the subflow
        boundary. The GUI sends only the node the user selected, so the group layer enforces this
        rather than the caller. A plain BaseNodeGroup has no flow of its own and groups exactly what
        it was asked for. Either way `node_names_added` reports what actually happened, which may be
        more than was requested. Removal mirrors this — see on_remove_node_from_node_group_request.
        """
        flow_result = self._get_flow_for_node_group_operation(workflow, request.flow_name)
        if isinstance(flow_result, AddNodesToNodeGroupResultFailure):
            return flow_result

        nodes_result = self._get_nodes_for_group_operation(workflow, request.node_names, request.node_group_name)
        if isinstance(nodes_result, AddNodesToNodeGroupResultFailure):
            return nodes_result
        nodes = nodes_result

        node_group_result = self._get_node_group(workflow, request.node_group_name, request.node_names)
        if isinstance(node_group_result, AddNodesToNodeGroupResultFailure):
            return node_group_result
        node_group = node_group_result

        # Canvas positions from before the add: a joining node's stored position is absolute, or relative to
        # the group it is leaving, and the add can also pull in tethered companions or nodes a previous
        # owner releases, so every node's position is read now.
        members_before_add = set(node_group.nodes)
        canvas_positions = self._canvas_positions(self._all_nodes(workflow))
        try:
            nodes_added = node_group.add_nodes_to_group(nodes)
        except Exception as err:
            details = f"Attempted to add nodes '{request.node_names}' to NodeGroup '{request.node_group_name}'. Failed with error: {err}"
            return AddNodesToNodeGroupResultFailure(result_details=details)

        # The editor re-sends every member after creating a group or loading a workflow. Those confirm
        # membership and change nothing, so the group is only fitted when a node actually joined. A saved
        # workflow being loaded already holds the group's box and its members' relative positions.
        joined_names = [n.name for n in nodes_added if n.name not in members_before_add]
        positions_converted = False
        if joined_names and not is_loading_workflow():
            joined_at = {name: canvas_positions[name] for name in joined_names if name in canvas_positions}
            # An empty group's box surrounds nothing, so it is fitted to its first nodes rather than grown.
            positions_converted = self.fit_group(workflow, node_group, joined_at, refit=not members_before_add)

        node_names_added = [n.name for n in nodes_added]
        details = f"Successfully added nodes '{node_names_added}' to NodeGroup '{request.node_group_name}'"
        return AddNodesToNodeGroupResultSuccess(
            result_details=ResultDetails(message=details, level=logging.DEBUG),
            node_names_added=node_names_added,
            node_group_name=request.node_group_name,
            positions_converted=positions_converted,
        )

    def _get_flow_for_remove_operation(
        self, workflow: WorkflowRuntime, flow_name: str | None
    ) -> RemoveNodeFromNodeGroupResultFailure | None:
        """Get the flow for a remove node from group operation."""
        if flow_name is None:
            if not workflow.context.has_current_flow():
                details = "Attempted to remove nodes from NodeGroup in the Current Context. Failed because the Current Context was empty."
                return RemoveNodeFromNodeGroupResultFailure(result_details=details)
        else:
            try:
                self.engine.flow_manager.get_flow_by_name_in(workflow, flow_name)
            except KeyError as err:
                details = f"Attempted to remove nodes from NodeGroup. Failed when attempting to find the parent Flow. Error: {err}"
                return RemoveNodeFromNodeGroupResultFailure(result_details=details)
        return None

    def _get_nodes_for_remove_operation(
        self, workflow: WorkflowRuntime, node_names: list[str], node_group_name: str
    ) -> list[BaseNode] | RemoveNodeFromNodeGroupResultFailure:
        """Get the list of nodes to remove from a group.

        Collects all errors and returns them together if multiple nodes fail.
        """
        nodes = []
        errors = []

        for node_name in node_names:
            node = workflow.objects.get(node_name)
            if node is None:
                errors.append(f"Node '{node_name}' was not found")
                continue

            if not isinstance(node, BaseNode):
                errors.append(f"'{node_name}' is not a node")
                continue

            nodes.append(node)

        if errors:
            details = f"Attempted to remove nodes from NodeGroup '{node_group_name}'. Failed for the following nodes: {'; '.join(errors)}"
            return RemoveNodeFromNodeGroupResultFailure(result_details=details)

        return nodes

    def _get_node_group_for_remove(
        self, workflow: WorkflowRuntime, node_group_name: str, node_names: list[str]
    ) -> BaseNodeGroup | RemoveNodeFromNodeGroupResultFailure:
        """Get the NodeGroup node for remove operation."""
        node_group = workflow.objects.get(node_group_name)
        if node_group is None:
            details = f"Attempted to remove nodes '{node_names}' from NodeGroup '{node_group_name}'. Failed because NodeGroup was not found."
            return RemoveNodeFromNodeGroupResultFailure(result_details=details)

        if not isinstance(node_group, BaseNodeGroup):
            details = f"Attempted to remove nodes '{node_names}' from '{node_group_name}'. Failed because '{node_group_name}' is not a NodeGroup."
            return RemoveNodeFromNodeGroupResultFailure(result_details=details)

        return node_group

    @handles(RemoveNodeFromNodeGroupRequest)
    def on_remove_node_from_node_group_request(
        self, request: RemoveNodeFromNodeGroupRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        """Handle RemoveNodeFromNodeGroupRequest to remove nodes from an existing NodeGroup.

        Mirrors the add path. In a SubflowNodeGroup, removing an iterative Start node also removes
        its paired End node (and vice versa), so the pair never ends up split with one half still in
        the group. A plain BaseNodeGroup removes exactly what it was asked for, skipping any node
        that is not a member. `node_names_removed` reports what actually left the group.
        """
        flow_result = self._get_flow_for_remove_operation(workflow, request.flow_name)
        if isinstance(flow_result, RemoveNodeFromNodeGroupResultFailure):
            return flow_result

        nodes_result = self._get_nodes_for_remove_operation(workflow, request.node_names, request.node_group_name)
        if isinstance(nodes_result, RemoveNodeFromNodeGroupResultFailure):
            return nodes_result
        nodes = nodes_result

        node_group_result = self._get_node_group_for_remove(workflow, request.node_group_name, request.node_names)
        if isinstance(node_group_result, RemoveNodeFromNodeGroupResultFailure):
            return node_group_result
        node_group = node_group_result

        # Removal can take tethered companions along, so every node's canvas position is read first.
        canvas_positions = self._canvas_positions(self._all_nodes(workflow))
        try:
            nodes_removed = node_group.remove_nodes_from_group(nodes)
        except (ValueError, RuntimeError, NodeGroupMembershipError) as err:
            # ValueError: a requested node is not a member. NodeGroupMembershipError: a
            # SubflowNodeGroup could not move a node back to the parent flow, which tether expansion
            # makes likelier by doubling the moves per request. RuntimeError: raised by group code
            # predating that specific type.
            details = f"Attempted to remove nodes '{request.node_names}' from NodeGroup '{request.node_group_name}'. Failed with error: {err}"
            return RemoveNodeFromNodeGroupResultFailure(result_details=details)

        # A removed node keeps its place on the canvas. The group keeps its box: groups never shrink.
        self._keep_canvas_positions(workflow, nodes_removed, canvas_positions)

        node_names_removed = [n.name for n in nodes_removed]
        details = f"Successfully removed nodes '{node_names_removed}' from NodeGroup '{request.node_group_name}'"
        return RemoveNodeFromNodeGroupResultSuccess(
            result_details=ResultDetails(message=details, level=logging.DEBUG),
            node_names_removed=node_names_removed,
            node_group_name=request.node_group_name,
        )

    def fit_group(
        self,
        workflow: WorkflowRuntime,
        group: BaseNodeGroup,
        joined_at: Mapping[str, CanvasPoint] | None = None,
        *,
        refit: bool = False,
    ) -> bool:
        """Size `group` around its members and store each member's position relative to the group.

        A group with no size is fitted around its members. A group with a size only grows, right and down,
        so a group the user sized is never shrunk and its top-left never moves; `refit` fits it anyway, for
        a group that was empty before these nodes joined or whose members were all just re-arranged.
        Members with no position go beside the member that feeds them, or in a column below the others
        when no member does. When the group's box changes, the group it sits in grows to hold it.

        The group's position, size and expanded dimensions are broadcast so the editor redraws the box.
        Member positions are stored without broadcasting: the editor works them out itself when it
        reparents the members on AddNodesToNodeGroupResultSuccess, and they make a reload correct.

        Args:
            workflow: The workflow holding the group.
            group: The group to fit.
            joined_at: Canvas positions of members that just joined, read before they joined. Their stored
                positions are still absolute, or relative to the group they left.
            refit: Fit the box to the members even when the group already has a size.

        Returns:
            True when the members' positions were stored relative to the group; False when there was nothing
            to fit.
        """
        return self._fit_group(workflow, group, joined_at or {}, refit=refit)

    def place_beside_new_feeder(self, workflow: WorkflowRuntime, source: BaseNode, target: BaseNode) -> None:
        """Place `target` beside `source` after they were wired, when the engine stacked `target` for want of a feeder.

        Does nothing unless both are members of the same group, the engine stacked `target` there, and
        neither `target` nor the group's box has changed since. Then the group's growth for the stacked
        members is taken back and they are placed again: `target` beside `source`, the others beside their
        own feeders or stacked as before. The moved members' positions are broadcast, since the editor
        already drew them.
        """
        group = target.parent_group
        if not isinstance(group, BaseNodeGroup) or source.parent_group is not group:
            return
        stacked = self._valid_stacked_members(group)
        if stacked is None or target.name not in stacked.positions:
            return
        self._fit_group(
            workflow,
            group,
            {},
            refit=False,
            reposition=frozenset(stacked.positions),
            grow_from=stacked.box_before,
        )

    def group_neighbor_boxes(self, workflow: WorkflowRuntime, group: BaseNodeGroup) -> list[PlacedBox]:
        """The canvas boxes of the nodes, groups and notes at `group`'s own level, which its growth must keep clear of.

        Those are the other nodes in the same flow with the same enclosing group, or none. Nodes with no
        stored position are left out: the editor has not put them anywhere yet.
        """
        flow_names = workflow.nodes.name_to_parent_flow_name
        flow_name = flow_names.get(group.name)
        boxes: list[PlacedBox] = []
        for node in self._all_nodes(workflow):
            if node is group or node.parent_group is not group.parent_group:
                continue
            if flow_names.get(node.name) != flow_name or node_position(node) is None:
                continue
            position = node_absolute_position(node)
            size = node_canvas_size(node)
            boxes.append(PlacedBox(name=node.name, x=position.x, y=position.y, width=size.width, height=size.height))
        return boxes

    def _fit_group(  # noqa: PLR0913
        self,
        workflow: WorkflowRuntime,
        group: BaseNodeGroup,
        joined_at: Mapping[str, CanvasPoint],
        *,
        refit: bool,
        reposition: frozenset[str] = frozenset(),
        grow_from: PlacedBox | None = None,
    ) -> bool:
        """`fit_group`, plus placing the `reposition` members again as if they had no position, growing from `grow_from`.

        `grow_from` stands in for the group's current box as the box to grow; it is only used when growing.
        Returns whether the members' positions were stored, as `fit_group` does.
        """
        if not group.nodes:
            return False

        group_origin = node_absolute_position(group)
        insets = group_insets(group)
        current_box = self._group_canvas_box(group)
        previous_stacked = self._valid_stacked_members(group)

        # The box to grow; None when the group is fitted from scratch.
        base_box = None
        if current_box is not None and not refit:
            base_box = current_box
            if grow_from is not None:
                base_box = grow_from
        content = NO_GROUP_LIMITS
        growth = None
        if base_box is not None:
            content = group_content(base_box, insets)
            growth = GroupGrowth(box=base_box, insets=insets, neighbors=self.group_neighbor_boxes(workflow, group))

        placement = self._member_canvas_boxes(
            workflow,
            group,
            _MemberPlacementInputs(
                group_origin=group_origin,
                joined_at=joined_at,
                insets=insets,
                content=content,
                reposition=reposition,
                growth=growth,
            ),
        )
        member_boxes = placement.boxes

        if base_box is None:
            new_box = fit_group_box(group.name, member_boxes, insets)
        else:
            new_box = grow_group_box(base_box, member_boxes, insets)
        if new_box is None:
            return False

        box_changed = new_box != current_box
        if box_changed:
            self._write_group_box(workflow, group, new_box)

        new_positions = self._store_member_positions(workflow, group, new_box, member_boxes, reposition)

        if base_box is None:
            self._stacked_members.pop(group.name, None)
        else:
            self._remember_stacked_members(
                group,
                previous=previous_stacked,
                base_box=base_box,
                new_box=new_box,
                stacked_names=placement.stacked,
                positions=new_positions,
            )

        if box_changed and isinstance(group.parent_group, BaseNodeGroup):
            self.fit_group(workflow, group.parent_group)
        return True

    def _store_member_positions(
        self,
        workflow: WorkflowRuntime,
        group: BaseNodeGroup,
        group_box: PlacedBox,
        member_boxes: Sequence[PlacedBox],
        broadcast: frozenset[str],
    ) -> dict[str, CanvasPoint]:
        """Store each member's position relative to `group_box`; return them by name.

        Only the `broadcast` members' changes are broadcast; see `fit_group` for why the rest are not.
        """
        origin = CanvasPoint(x=group_box.x, y=group_box.y)
        positions: dict[str, CanvasPoint] = {}
        for box in member_boxes:
            member = group.nodes[box.name]
            relative = to_relative(CanvasPoint(x=box.x, y=box.y), origin)
            positions[box.name] = relative
            if node_position(member) == relative:
                continue
            workflow.handle_request(
                SetNodeMetadataRequest(
                    node_name=member.name,
                    metadata={"position": {"x": relative.x, "y": relative.y}},
                    broadcast_result=member.name in broadcast,
                )
            )
        return positions

    def _member_canvas_boxes(
        self, workflow: WorkflowRuntime, group: BaseNodeGroup, inputs: _MemberPlacementInputs
    ) -> _MemberPlacement:
        """Each member's box on the canvas, placing members that have no position.

        A member that just joined keeps its canvas position, moved right and down into the content area
        when it is above or left of it; one that would then overlap a member is placed like a member with
        no position. Those go beside the member feeding them, or below the others when none does, unless
        the group's growth for that spot would run into a box beside the group and another spot avoids it.
        """
        placed: list[PlacedBox] = []
        clamped: list[PlacedBox] = []
        unplaced: list[NodeBox] = []
        for member in group.nodes.values():
            size = node_canvas_size(member)
            if member.name in inputs.reposition:
                unplaced.append(NodeBox(name=member.name, width=size.width, height=size.height))
                continue
            absolute = inputs.joined_at.get(member.name)
            if absolute is not None:
                inside = inputs.content.clamp(absolute)
                box = PlacedBox(name=member.name, x=inside.x, y=inside.y, width=size.width, height=size.height)
                if inside == absolute:
                    placed.append(box)
                else:
                    clamped.append(box)
                continue
            relative = node_position(member)
            if relative is None:
                unplaced.append(NodeBox(name=member.name, width=size.width, height=size.height))
                continue
            absolute = to_absolute(relative, inputs.group_origin)
            placed.append(PlacedBox(name=member.name, x=absolute.x, y=absolute.y, width=size.width, height=size.height))

        for box in clamped:
            if any(box.overlaps(other) for other in placed):
                unplaced.append(NodeBox(name=box.name, width=box.width, height=box.height))
                continue
            placed.append(box)

        default_origin = to_absolute(group_content_origin(inputs.insets), inputs.group_origin)
        feeder_names_of = {box.name: self._feeder_names(workflow, box.name) for box in unplaced}
        stacked: list[str] = []
        for box in _feeders_first(unplaced, feeder_names_of):
            feeder_names = feeder_names_of[box.name]
            feeders = [other for other in placed if other.name in feeder_names]
            if feeders:
                beside = place_beside_feeders(box, feeders, placed, inputs.content)
                earliest_left = max(feeder.right for feeder in feeders)
                placed.append(keep_clear_of_neighbors(beside, placed, inputs.growth, earliest_left=earliest_left))
                continue
            below = stack_below(placed, [box], default_origin, inputs.content)[0]
            placed.append(keep_clear_of_neighbors(below, placed, inputs.growth))
            stacked.append(box.name)
        return _MemberPlacement(boxes=placed, stacked=stacked)

    def _feeder_names(self, workflow: WorkflowRuntime, node_name: str) -> set[str]:
        """Names of the nodes wired into `node_name`'s inputs."""
        connections = workflow.flows.connections
        names: set[str] = set()
        for connection_ids in connections.incoming_index.get(node_name, {}).values():
            for connection_id in connection_ids:
                connection = connections.connections.get(connection_id)
                if connection is not None:
                    names.add(connection.source_node.name)
        return names

    def _valid_stacked_members(self, group: BaseNodeGroup) -> _StackedMembers | None:
        """The record of `group`'s stacked members, with members that moved dropped; None when it no longer holds.

        A record stops holding when the group's box is not the one the engine last wrote, which means
        someone resized or moved it, or when every member it lists has moved or left.
        """
        stacked = self._stacked_members.get(group.name)
        if stacked is None:
            return None
        if stacked.group is not group or self._group_canvas_box(group) != stacked.box_after:
            del self._stacked_members[group.name]
            return None
        stacked.positions = {
            name: position
            for name, position in stacked.positions.items()
            if name in group.nodes and node_position(group.nodes[name]) == position
        }
        if not stacked.positions:
            del self._stacked_members[group.name]
            return None
        return stacked

    def _remember_stacked_members(  # noqa: PLR0913
        self,
        group: BaseNodeGroup,
        *,
        previous: _StackedMembers | None,
        base_box: PlacedBox,
        new_box: PlacedBox,
        stacked_names: Sequence[str],
        positions: Mapping[str, CanvasPoint],
    ) -> None:
        """Record the members this fit stacked, keeping earlier ones that are still where they were stacked.

        The record keeps the box from before the first of them was stacked, so placing them again can take
        back all of their growth.
        """
        remembered: dict[str, CanvasPoint] = {}
        box_before = base_box
        if previous is not None:
            remembered = {
                name: position for name, position in previous.positions.items() if positions.get(name) == position
            }
            box_before = previous.box_before
        for name in stacked_names:
            remembered[name] = positions[name]
        if not remembered:
            self._stacked_members.pop(group.name, None)
            return
        self._stacked_members[group.name] = _StackedMembers(
            group=group, box_before=box_before, box_after=new_box, positions=remembered
        )

    def _group_canvas_box(self, group: BaseNodeGroup) -> PlacedBox | None:
        """The group's box on the canvas, from its stored position and size; None when it has no size."""
        size = group_size_from_metadata(group.metadata.get("expanded_dimensions"), group.metadata.get("size"))
        if size is None:
            return None
        origin = node_absolute_position(group)
        return PlacedBox(name=group.name, x=origin.x, y=origin.y, width=size.width, height=size.height)

    def _write_group_box(self, workflow: WorkflowRuntime, group: BaseNodeGroup, box: PlacedBox) -> None:
        """Store the group's canvas box, with its position relative to the group it sits in, if any."""
        parent_origin = CanvasPoint(x=0.0, y=0.0)
        if group.parent_group is not None:
            parent_origin = node_absolute_position(group.parent_group)
        position = to_relative(CanvasPoint(x=box.x, y=box.y), parent_origin)
        size = {"width": box.width, "height": box.height}
        metadata: dict[str, Any] = {"position": {"x": position.x, "y": position.y}, "size": size}
        # Like the editor, leave a collapsed group's expanded size for when it is expanded again.
        if group.metadata.get("collapsed") is not True:
            metadata["expanded_dimensions"] = dict(size)
        result = workflow.handle_request(SetNodeMetadataRequest(node_name=group.name, metadata=metadata))
        if result.failed():
            logger.warning(
                "Attempted to resize group '%s' around its nodes. Failed because: %s",
                group.name,
                result.result_details,
            )

    def _keep_canvas_positions(
        self, workflow: WorkflowRuntime, nodes: Sequence[BaseNode], canvas_positions: Mapping[str, CanvasPoint]
    ) -> None:
        """Store each node's position so it stays at its canvas position from `canvas_positions` in its new parent."""
        for node in nodes:
            absolute = canvas_positions.get(node.name)
            if absolute is None:
                continue
            parent_origin = CanvasPoint(x=0.0, y=0.0)
            if node.parent_group is not None:
                parent_origin = node_absolute_position(node.parent_group)
            position = to_relative(absolute, parent_origin)
            workflow.handle_request(
                SetNodeMetadataRequest(
                    node_name=node.name,
                    metadata={"position": {"x": position.x, "y": position.y}},
                    broadcast_result=False,
                )
            )

    def _create_keeps_member_positions(self, request: CreateNodeRequest) -> bool:
        """Whether a group's CreateNodeRequest adds its node_names_to_add members as they are, without fitting.

        `members_positioned` decides when the caller sets it. Otherwise a create made while a saved workflow
        is being loaded, or marked initial_setup, keeps the members' stored positions, which are already
        relative to the group. Saved files do not mark a group's create with initial_setup, so the load is
        what covers them. Failing all of those, a size in the metadata is read as a group the caller drew
        around members it placed, which is what clients did before `members_positioned` existed.
        """
        if request.members_positioned is not None:
            return request.members_positioned
        if request.initial_setup or is_loading_workflow():
            return True
        metadata = request.metadata or {}
        size = group_size_from_metadata(metadata.get("expanded_dimensions"), metadata.get("size"))
        return size is not None

    def _all_nodes(self, workflow: WorkflowRuntime) -> list[BaseNode]:
        return list(workflow.objects.get_filtered_subset(type=BaseNode).values())

    def _canvas_positions(self, nodes: Sequence[BaseNode]) -> dict[str, CanvasPoint]:
        """Where each node with a stored position is on the canvas, by name. Nodes without one are left out."""
        return {node.name: node_absolute_position(node) for node in nodes if node_position(node) is not None}

    async def cancel_conditionally(
        self, workflow: WorkflowRuntime, parent_flow: ControlFlow, parent_flow_name: str, node: BaseNode
    ) -> _FlowCancelOutcome:
        """Cancel the running flow if deleting this node would take unfinished work away from it.

        Only genuine entanglement cancels. Sharing a connected component with something live is not
        enough: a node the run has already finished with, or one the run was never going to reach,
        can be deleted while the run carries on.

        The cancel is awaited rather than dispatched synchronously. `on_cancel_flow_request` is an async
        handler that gathers the running node tasks, and those tasks belong to the engine's event loop.
        Dispatching it from sync code bridges it onto a side loop instead, where the gather cannot bind to
        the tasks it is waiting on -- so the cancel raised "attached to a different loop" and every delete
        during a run was refused.

        Args:
            workflow: The workflow whose run may need to be cancelled.
            parent_flow: The control flow object that may need to be cancelled.
            parent_flow_name: The name of the parent flow for use in cancellation requests.
            node: The base node that is trying to be deleted.

        Returns:
            An outcome carrying a DeleteNodeResultFailure if cancellation was attempted but failed,
            and the name of the live node the cancellation was for if one happened. Both are empty
            when the delete took nothing away from the run.

        Note:
            This method also clears the flow queue regardless of whether cancellation occurred,
            to ensure the specified node is not processed in the future.
        """
        if not self.engine.flow_manager.check_for_existing_running_flow_in(workflow):
            return _FlowCancelOutcome()

        entangled_node_name = self._find_entangled_live_node(workflow, node)
        if entangled_node_name is not None:
            result = await workflow.ahandle_request(CancelFlowRequest(flow_name=parent_flow_name))
            if result.failed():
                details = f"Attempted to delete a Node '{node.name}'. Failed because running flow could not cancel."
                return _FlowCancelOutcome(failure=DeleteNodeResultFailure(result_details=details))

        # Clear the execution queue, because we don't want to hit this node eventually.
        self.engine.flow_manager.clear_execution_queue_in(workflow, parent_flow)
        return _FlowCancelOutcome(cancelled_for_node_name=entangled_node_name)

    def _find_entangled_live_node(self, workflow: WorkflowRuntime, node: BaseNode) -> str | None:
        """Name the live node that deleting `node` would damage, or None if nothing would be.

        Three ways a delete can damage a run, and only these three:

        1. The node is part of the live run and has not settled, so the run is still counting on it
           to produce something.
        2. A node in the live run has not been dispatched yet and is fed by this node -- directly, or
           through data nodes in between that will be pulled in along with it. Dispatch is when a node
           collects its inputs from upstream, so a consumer that has not been dispatched has not
           received this node's outputs and would fall back to its parameter defaults -- finishing the
           run with the wrong answer and no indication anything went wrong.
        3. The run is gated on this node: a data node is registered as reachable only once this node
           finishes, and would otherwise wait forever for something that is never coming.

        A consumer that is already processing or done has its values, so it is not damaged. Control
        connections count the same as data connections here: deleting a settled node whose control
        output feeds a node that has not started truncates the chain and can strand it.

        Absence from the DAG does not mean the run will never reach the node, for two separate
        reasons. The DAG grows along the control chain as it executes: only control *entry* nodes are
        seeded up front, and a chain member is added when its predecessor completes, so a consumer one
        step further down the chain is legitimately absent while its predecessor runs. And a pure data
        node is absent until the run reaches whatever consumes it, at which point it is pulled in as a
        dependency. Case 2 asks `_run_will_reach` about both rather than reading absence as safety.

        Scope: this reads the *global* DAG. A node executing inside an isolated subflow (a group body,
        a ForEach iteration) runs on that subflow's own `DagBuilder` and never appears here, so
        deleting one of those does not cancel. See `FlowManager._is_node_executing`, which has the
        same blind spot.
        """
        dag_builder = workflow.flows.global_dag_builder
        dag_nodes = dag_builder.node_to_reference

        own_dag_node = dag_nodes.get(node.name)
        if own_dag_node is not None and own_dag_node.node_state not in _SETTLED_NODE_STATES:
            return node.name

        connections = workflow.flows.connections
        for connection in connections.get_all_outgoing_connections(node):
            target_node = connection.target_node
            target_dag_node = dag_nodes.get(target_node.name)
            if target_dag_node is not None and target_dag_node.node_state in _UNCOLLECTED_NODE_STATES:
                return target_node.name
            if target_dag_node is None and self._run_will_reach(workflow, target_node):
                return target_node.name

        for gated_node_name, boundary_nodes_by_graph in dag_builder.start_node_candidates.items():
            for boundary_node_names in boundary_nodes_by_graph.values():
                if node.name in boundary_node_names:
                    return gated_node_name

        return None

    def _run_will_reach(self, workflow: WorkflowRuntime, node: BaseNode, visited: set[str] | None = None) -> bool:
        """Whether the live run is still going to arrive at a node that is not in the DAG yet.

        A run arrives at a node in one of two ways, and both have to be asked about.

        It walks into it along the control chain. That is answered by walking control connections
        forward from the nodes the run has live right now. Anchoring on live nodes rather than on the
        graphs' start nodes matters in both directions: a node further down the chain is correctly
        reported as coming, while one the run has already gone past is not, because nothing live
        leads back to it.

        Or it pulls the node in as a *data dependency* of whatever consumes it, when it arrives at
        that consumer. A node reached only by data connections has no control connections of its own,
        so the walk above can never find it -- it is not on the control graph at all. For those, the
        run arriving is a fact about their consumers rather than about the node, which is why this
        recurses, asking each consumer the same pair of questions `_find_entangled_live_node` asks of
        a direct target: already in the DAG and uncollected, or absent but still coming. Control
        connections are excluded from that recursion on purpose: control reachability was already
        answered exhaustively above, over every branch including untaken ones, so following a control
        edge again could only add a false positive.

        The recursion stops at any consumer the run has already placed in the DAG. Such a node is not
        going to be pulled in again as somebody's dependency, and if it is not uncollected then it
        took its inputs at its own dispatch -- so anything past it is reached through a value that was
        never wrong.

        One way to be here is conservative rather than necessary: an intermediate node absent because
        it is already RESOLVED will not be rebuilt into this DAG, so the consumer would collect its
        last-good value rather than a parameter default. Cancelling in the safe direction is the
        policy, so that case cancels too.
        """
        if visited is None:
            visited = set()
        if node.name in visited:
            return False
        visited.add(node.name)

        dag_builder = workflow.flows.global_dag_builder
        connections = workflow.flows.connections

        for dag_node in dag_builder.node_to_reference.values():
            if dag_node.node_state in _SETTLED_NODE_STATES:
                continue
            if connections.is_node_in_forward_control_path(dag_node.node_reference, node):
                return True

        for connection in connections.get_all_outgoing_connections(node):
            if connection.source_parameter.output_type == ParameterTypeBuiltin.CONTROL_TYPE.value:
                continue
            consumer = connection.target_node
            consumer_dag_node = dag_builder.node_to_reference.get(consumer.name)
            if consumer_dag_node is not None and consumer_dag_node.node_state in _UNCOLLECTED_NODE_STATES:
                return True
            if consumer_dag_node is None and self._run_will_reach(workflow, consumer, visited):
                return True

        return False

    @handles(DeleteNodeRequest)
    async def on_delete_node_request(self, request: DeleteNodeRequest, workflow: WorkflowRuntime) -> ResultPayload:  # noqa: C901, PLR0911, PLR0912, PLR0915 (Complex logic, lots of edge cases)
        node_name = request.node_name
        node = None
        if node_name is None:
            # Get from the current context.
            if not workflow.context.has_current_node():
                details = (
                    "Attempted to delete a Node from the Current Context. Failed because the Current Context is empty."
                )
                return DeleteNodeResultFailure(result_details=details)

            node = workflow.context.get_current_node()
            node_name = node.name
        if node is None:
            node = workflow.objects.get_as_type(node_name, BaseNode)
        if node is None:
            details = f"Attempted to delete a Node '{node_name}', but no such Node was found."
            return DeleteNodeResultFailure(result_details=details)

        # What this node owns, collected before the connections come down so a mid-teardown state cannot
        # affect it.
        releasable_handle_keys = self._cached_objects_owned_by(node)

        parent_flow_name = workflow.nodes.name_to_parent_flow_name[node_name]
        try:
            parent_flow = self.engine.flow_manager.get_flow_by_name_in(workflow, parent_flow_name)
        except KeyError as err:
            details = f"Attempted to delete a Node '{node_name}'. Error: {err}"
            return DeleteNodeResultFailure(result_details=details)

        cancel_outcome = await self.cancel_conditionally(workflow, parent_flow, parent_flow_name, node)
        if cancel_outcome.failure is not None:
            return cancel_outcome.failure

        with workflow.context.node(node):
            # The node is leaving, so the live DAG has to stop naming it: it is published to the
            # editor as an involved node, iterated on cancel, and checked before a node is allowed
            # to start. Harmless when the run was cancelled above, since teardown clears it anyway.
            workflow.flows.global_dag_builder.remove_node(node_name)

            # Call after_node_deleted hook for cleanup of a node, implemented by node author.
            try:
                node.after_node_deleted()
            except ValueError as err:
                msg = f"Failed to delete node {node_name}, after_node_deleted method failed to run with error: {err}"
                return DeleteNodeResultFailure(result_details=msg)
            # Remove all connections from this Node using a loop to handle cascading deletions
            any_connections_remain = True
            while any_connections_remain:
                # Assume we're done
                any_connections_remain = False

                list_node_connections_request = ListConnectionsForNodeRequest(node_name=node_name)
                list_connections_result = workflow.handle_request(list_node_connections_request)
                if not isinstance(list_connections_result, ListConnectionsForNodeResultSuccess):
                    details = f"Attempted to delete a Node '{node_name}'. Failed because it could not gather Connections to the Node."
                    return DeleteNodeResultFailure(result_details=details)

                # Check incoming connections
                if list_connections_result.incoming_connections:
                    any_connections_remain = True
                    connection = list_connections_result.incoming_connections[0]
                    delete_request = DeleteConnectionRequest(
                        source_node_name=connection.source_node_name,
                        source_parameter_name=connection.source_parameter_name,
                        target_node_name=node_name,
                        target_parameter_name=connection.target_parameter_name,
                    )
                    delete_result = workflow.handle_request(delete_request)
                    if isinstance(delete_result, ResultPayloadFailure):
                        details = (
                            f"Attempted to delete a Node '{node_name}'. Failed when attempting to delete Connection."
                        )
                        return DeleteNodeResultFailure(result_details=details)
                    continue  # Refresh connection list after cascading deletions

                # Check outgoing connections
                if list_connections_result.outgoing_connections:
                    any_connections_remain = True
                    connection = list_connections_result.outgoing_connections[0]
                    delete_request = DeleteConnectionRequest(
                        source_node_name=node_name,
                        source_parameter_name=connection.source_parameter_name,
                        target_node_name=connection.target_node_name,
                        target_parameter_name=connection.target_parameter_name,
                    )
                    delete_result = workflow.handle_request(delete_request)
                    if isinstance(delete_result, ResultPayloadFailure):
                        details = (
                            f"Attempted to delete a Node '{node_name}'. Failed when attempting to delete Connection."
                        )
                        return DeleteNodeResultFailure(result_details=details)

        for key in releasable_handle_keys:
            node.local_objects.release_parked(key)

        # Now remove the record keeping
        self._forget_node(workflow, node, parent_flow)

        details = f"Successfully deleted Node '{node_name}'."
        # Stopping a run the artist started is not something to do silently. Say it happened, and say
        # which node still needed the deleted one, so the reason is not left to guesswork.
        if cancel_outcome.cancelled_for_node_name == node_name:
            details += " Cancelled the running workflow, because this Node was still running."
        elif cancel_outcome.cancelled_for_node_name is not None:
            details += (
                f" Cancelled the running workflow, because Node '{cancel_outcome.cancelled_for_node_name}' "
                f"was still waiting on it."
            )
        return DeleteNodeResultSuccess(result_details=details)

    def _forget_node(self, workflow: WorkflowRuntime, node: BaseNode, parent_flow: ControlFlow) -> None:
        """Remove `node` from its group, its flow and the workflow's records.

        The part of deleting a node that discarding a worker's copy shares.
        """
        # Every kind of group has to give up a node being deleted, not just a SubflowNodeGroup:
        # a group that keeps naming a deleted child reports it as involved in the next run.
        if isinstance(node.parent_group, BaseNodeGroup):
            node.parent_group.delete_nodes_from_group([node])

        parent_flow.remove_node(node.name)

        self.engine.object_manager.del_obj_by_name_in(workflow, node.name)
        del workflow.nodes.name_to_parent_flow_name[node.name]

    @handles(MoveNodeToNewFlowRequest)
    def on_move_node_to_new_flow_request(  # noqa: PLR0911
        self, request: MoveNodeToNewFlowRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        """Move a node from one flow to another flow.

        Args:
            request: MoveNodeToNewFlowRequest containing node_name, target_flow_name, source_flow_name
            workflow: The workflow the node and both flows are in

        Returns:
            MoveNodeToNewFlowResultSuccess or MoveNodeToNewFlowResultFailure
        """
        from griptape_nodes.retained_mode.events.node_events import (
            MoveNodeToNewFlowResultFailure,
            MoveNodeToNewFlowResultSuccess,
        )

        node_name = request.node_name
        if node_name is None:
            if not workflow.context.has_current_node():
                details = (
                    "Attempted to move a Node from the Current Context. Failed because the Current Context is empty."
                )
                return MoveNodeToNewFlowResultFailure(result_details=details)
            node = workflow.context.get_current_node()
            node_name = node.name

        node = workflow.objects.get_as_type(node_name, BaseNode)
        if node is None:
            details = f"Attempted to move Node '{node_name}', but no such Node was found."
            return MoveNodeToNewFlowResultFailure(result_details=details)

        if not request.target_flow_name:
            details = f"Attempted to move Node '{node_name}'. Failed because target_flow_name is required."
            return MoveNodeToNewFlowResultFailure(result_details=details)

        source_flow_name = request.source_flow_name
        if source_flow_name is None:
            name_to_parent_flow_name = workflow.nodes.name_to_parent_flow_name
            if node_name not in name_to_parent_flow_name:
                details = f"Attempted to move Node '{node_name}'. Failed because Node has no parent flow."
                return MoveNodeToNewFlowResultFailure(result_details=details)
            source_flow_name = name_to_parent_flow_name[node_name]

        try:
            source_flow = self.engine.flow_manager.get_flow_by_name_in(workflow, source_flow_name)
        except KeyError:
            details = f"Attempted to move Node '{node_name}' from Flow '{source_flow_name}'. Failed because source flow was not found."
            return MoveNodeToNewFlowResultFailure(result_details=details)

        try:
            target_flow = self.engine.flow_manager.get_flow_by_name_in(workflow, request.target_flow_name)
        except KeyError:
            details = f"Attempted to move Node '{node_name}' to Flow '{request.target_flow_name}'. Failed because target flow was not found."
            return MoveNodeToNewFlowResultFailure(result_details=details)

        if node_name not in source_flow.nodes:
            details = f"Attempted to move Node '{node_name}' from Flow '{source_flow_name}'. Failed because Node is not in source flow."
            return MoveNodeToNewFlowResultFailure(result_details=details)

        source_flow.remove_node(node_name)
        target_flow.add_node(node)
        workflow.nodes.name_to_parent_flow_name[node_name] = request.target_flow_name

        details = f"Successfully moved Node '{node_name}' from Flow '{source_flow_name}' to Flow '{request.target_flow_name}'."
        return MoveNodeToNewFlowResultSuccess(
            node_name=node_name,
            source_flow_name=source_flow_name,
            target_flow_name=request.target_flow_name,
            result_details=details,
        )

    @handles(GetNodeResolutionStateRequest)
    def on_get_node_resolution_state_request(
        self, request: GetNodeResolutionStateRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        node_name = request.node_name
        node = None
        if node_name is None:
            # Get from the current context.
            if not workflow.context.has_current_node():
                details = "Attempted to get resolution state for a Node from the Current Context. Failed because the Current Context is empty."
                return GetNodeResolutionStateResultFailure(result_details=details)

            node = workflow.context.get_current_node()
            node_name = node.name

        if node is None:
            # Does this node exist?
            node = workflow.objects.get_as_type(node_name, BaseNode)
            if node is None:
                details = f"Attempted to get resolution state for a Node '{node_name}', but no such Node was found."
                result = GetNodeResolutionStateResultFailure(result_details=details)
                return result

        node_state = node.state

        details = f"Successfully got resolution state for Node '{node_name}'."
        result = GetNodeResolutionStateResultSuccess(state=node_state.name, result_details=details)
        return result

    @handles(GetNodeMetadataRequest)
    def on_get_node_metadata_request(self, request: GetNodeMetadataRequest, workflow: WorkflowRuntime) -> ResultPayload:
        node_name = request.node_name
        node = None
        if node_name is None:
            # Get from the current context.
            if not workflow.context.has_current_node():
                details = "Attempted to get metadata for a Node from the Current Context. Failed because the Current Context is empty."
                return GetNodeMetadataResultFailure(result_details=details)

            node = workflow.context.get_current_node()
            node_name = node.name

        # Does this node exist?
        if node is None:
            node = workflow.objects.get_as_type(node_name, BaseNode)
            if node is None:
                details = f"Attempted to get metadata for a Node '{node_name}', but no such Node was found."

                result = GetNodeMetadataResultFailure(result_details=details)
                return result

        metadata = node.metadata
        details = f"Successfully retrieved metadata for a Node '{node_name}'."
        result = GetNodeMetadataResultSuccess(metadata=metadata, result_details=details)
        return result

    @handles(SetNodeMetadataRequest)
    def on_set_node_metadata_request(self, request: SetNodeMetadataRequest, workflow: WorkflowRuntime) -> ResultPayload:
        node_name = request.node_name
        node = None
        if node_name is None:
            # Get from the current context.
            if not workflow.context.has_current_node():
                details = "Attempted to set metadata for a Node from the Current Context. Failed because the Current Context is empty."
                return SetNodeMetadataResultFailure(result_details=details)

            node = workflow.context.get_current_node()
            node_name = node.name

        # Does this node exist?
        if node is None:
            node = workflow.objects.get_as_type(node_name, BaseNode)
            if node is None:
                details = f"Attempted to set metadata for a Node '{node_name}', but no such Node was found."

                result = SetNodeMetadataResultFailure(result_details=details)
                return result

        before = dict(node.metadata)
        # We can't completely overwrite metadata.
        for key, value in request.metadata.items():
            node.metadata[key] = value
        for key in request.remove_keys:
            node.metadata.pop(key, None)
        altered = without_first_size(before, node.metadata) != before
        details = f"Successfully set metadata for a Node '{node_name}'."
        result = SetNodeMetadataResultSuccess(result_details=details, altered_workflow_state=altered)
        return result

    @handles(BatchSetNodeMetadataRequest)
    def on_batch_set_node_metadata_request(
        self, request: BatchSetNodeMetadataRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        updated_nodes = []
        failed_nodes = {}
        altered = False

        for node_name, metadata_update in request.node_metadata_updates.items():
            # Resolve node name and get node object
            node = None
            if node_name is None:
                # Get from current context
                if not workflow.context.has_current_node():
                    failed_nodes["current_context"] = "No current context node available"
                    continue
                node = workflow.context.get_current_node()
                actual_node_name = node.name
            else:
                actual_node_name = node_name

            # Look up node if we don't have it yet
            if node is None:
                node = workflow.objects.get_as_type(actual_node_name, BaseNode)
                if node is None:
                    failed_nodes[actual_node_name] = f"Node '{actual_node_name}' not found"
                    continue

            single_request = SetNodeMetadataRequest(node_name=actual_node_name, metadata=metadata_update)
            result = self.on_set_node_metadata_request(single_request, workflow)

            if isinstance(result, SetNodeMetadataResultSuccess):
                updated_nodes.append(actual_node_name)
                altered = altered or result.altered_workflow_state
            else:
                failed_nodes[actual_node_name] = result.result_details

        if failed_nodes:
            return BatchSetNodeMetadataResultFailure(
                result_details=f"Failed to update any nodes. Failed nodes: {failed_nodes}"
            )

        return BatchSetNodeMetadataResultSuccess(
            updated_nodes=updated_nodes,
            failed_nodes=failed_nodes,
            result_details=f"Successfully updated metadata for {len(updated_nodes)} nodes.",
            altered_workflow_state=altered,
        )

    @handles(ListConnectionsForNodeRequest)
    def on_list_connections_for_node_request(  # noqa: C901, PLR0912 Removed list comprehension
        self, request: ListConnectionsForNodeRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        node_name = request.node_name
        node = None
        if node_name is None:
            # Get from the current context.
            if not workflow.context.has_current_node():
                details = "Attempted to list Connections for a Node from the Current Context. Failed because the Current Context is empty."
                return ListConnectionsForNodeResultFailure(result_details=details)

            node = workflow.context.get_current_node()
            node_name = node.name

        # Does this node exist?
        if node is None:
            node = workflow.objects.get_as_type(node_name, BaseNode)
            if node is None:
                details = f"Attempted to list Connections for a Node '{node_name}', but no such Node was found."

                result = ListConnectionsForNodeResultFailure(result_details=details)
                return result

        parent_flow_name = workflow.nodes.name_to_parent_flow_name[node_name]
        try:
            self.engine.flow_manager.get_flow_by_name_in(workflow, parent_flow_name)
        except KeyError as err:
            details = f"Attempted to list Connections for a Node '{node_name}'. Error: {err}"

            result = ListConnectionsForNodeResultFailure(result_details=details)
            return result

        # Kinda gross, but let's do it
        connection_mgr = workflow.flows.connections
        # get outgoing connections
        outgoing_connections_list = []
        if node_name in connection_mgr.outgoing_index:
            for connection_lists in connection_mgr.outgoing_index[node_name].values():
                for connection_id in connection_lists:
                    connection = connection_mgr.connections[connection_id]
                    if request.include_internal or not connection.is_node_group_internal:
                        outgoing_connections_list.append(
                            OutgoingConnection(
                                source_parameter_name=connection.source_parameter.name,
                                target_node_name=connection.target_node.name,
                                target_parameter_name=connection.target_parameter.name,
                            )
                        )

        # get incoming connections
        incoming_connections_list = []
        if node_name in connection_mgr.incoming_index:
            for connection_lists in connection_mgr.incoming_index[node_name].values():
                for connection_id in connection_lists:
                    connection = connection_mgr.connections[connection_id]
                    if request.include_internal or not connection.is_node_group_internal:
                        incoming_connections_list.append(
                            IncomingConnection(
                                source_node_name=connection.source_node.name,
                                source_parameter_name=connection.source_parameter.name,
                                target_parameter_name=connection.target_parameter.name,
                            )
                        )

        details = f"Successfully listed all Connections to and from Node '{node_name}'."
        result = ListConnectionsForNodeResultSuccess(
            incoming_connections=incoming_connections_list,
            outgoing_connections=outgoing_connections_list,
            result_details=details,
        )
        return result

    @handles(GetConnectionsForParameterRequest)
    def on_get_connections_for_parameter_request(
        self, request: GetConnectionsForParameterRequest, workflow: WorkflowRuntime
    ) -> GetConnectionsForParameterResultFailure | GetConnectionsForParameterResultSuccess:
        parameter_name = request.parameter_name
        node_name = request.node_name
        node = None

        if node_name is None:
            # Get from the current context.
            if not workflow.context.has_current_node():
                details = "Attempted to get connections for a parameter from the Current Context. Failed because the Current Context is empty."
                return GetConnectionsForParameterResultFailure(result_details=details)

            node = workflow.context.get_current_node()
            node_name = node.name

        # Does this node exist?
        if node is None:
            node = workflow.objects.get_as_type(node_name, BaseNode)
            if node is None:
                details = f"Attempted to get connections for parameter '{parameter_name}' on node '{node_name}', but no such node was found."
                return GetConnectionsForParameterResultFailure(result_details=details)

        # Does this parameter exist on the node?
        parameter = node.get_parameter_by_name(parameter_name)
        if parameter is None:
            details = f"Attempted to get connections for parameter '{parameter_name}' on node '{node_name}', but no such parameter was found."
            return GetConnectionsForParameterResultFailure(result_details=details)

        parent_flow_name = workflow.nodes.name_to_parent_flow_name[node_name]
        try:
            self.engine.flow_manager.get_flow_by_name_in(workflow, parent_flow_name)
        except KeyError as err:
            details = (
                f"Attempted to get connections for parameter '{parameter_name}' on node '{node_name}'. Error: {err}"
            )
            return GetConnectionsForParameterResultFailure(result_details=details)

        # Get connections for this specific parameter
        connection_mgr = workflow.flows.connections

        # Get outgoing connections for this parameter
        outgoing_connections_list = []
        if node_name in connection_mgr.outgoing_index and parameter_name in connection_mgr.outgoing_index[node_name]:
            outgoing_connections_list = [
                OutgoingConnection(
                    source_parameter_name=connection.source_parameter.name,
                    target_node_name=connection.target_node.name,
                    target_parameter_name=connection.target_parameter.name,
                )
                for connection_id in connection_mgr.outgoing_index[node_name][parameter_name]
                for connection in [connection_mgr.connections[connection_id]]
            ]

        # Get incoming connections for this parameter
        incoming_connections_list = []
        if node_name in connection_mgr.incoming_index and parameter_name in connection_mgr.incoming_index[node_name]:
            incoming_connections_list = [
                IncomingConnection(
                    source_node_name=connection.source_node.name,
                    source_parameter_name=connection.source_parameter.name,
                    target_parameter_name=connection.target_parameter.name,
                )
                for connection_id in connection_mgr.incoming_index[node_name][parameter_name]
                for connection in [connection_mgr.connections[connection_id]]
            ]

        details = f"Successfully retrieved connections for parameter '{parameter_name}' on node '{node_name}'."
        result = GetConnectionsForParameterResultSuccess(
            parameter_name=parameter_name,
            node_name=node_name,
            incoming_connections=incoming_connections_list,
            outgoing_connections=outgoing_connections_list,
            result_details=details,
        )
        return result

    @handles(GetConnectedFileDestinationRequest)
    def on_get_connected_file_destination_request(
        self, request: GetConnectedFileDestinationRequest, workflow: WorkflowRuntime
    ) -> GetConnectedFileDestinationResultSuccess | GetConnectedFileDestinationResultFailure:
        try:
            found = self._read_connected_destination(
                workflow,
                request.node_name,
                request.parameter_name,
                FileDestinationProvider,
                lambda provider: provider.file_destination,
            )
        except _ConnectedDestinationError as err:
            return GetConnectedFileDestinationResultFailure(result_details=str(err))
        return GetConnectedFileDestinationResultSuccess(destination=found.spec, result_details=found.details)

    @handles(GetConnectedDirectoryDestinationRequest)
    def on_get_connected_directory_destination_request(
        self, request: GetConnectedDirectoryDestinationRequest, workflow: WorkflowRuntime
    ) -> GetConnectedDirectoryDestinationResultSuccess | GetConnectedDirectoryDestinationResultFailure:
        try:
            found = self._read_connected_destination(
                workflow,
                request.node_name,
                request.parameter_name,
                DirectoryDestinationProvider,
                lambda provider: provider.directory_destination,
            )
        except _ConnectedDestinationError as err:
            return GetConnectedDirectoryDestinationResultFailure(result_details=str(err))
        return GetConnectedDirectoryDestinationResultSuccess(destination=found.spec, result_details=found.details)

    @handles(GetConnectedFileSequenceDestinationRequest)
    def on_get_connected_file_sequence_destination_request(
        self, request: GetConnectedFileSequenceDestinationRequest, workflow: WorkflowRuntime
    ) -> GetConnectedFileSequenceDestinationResultSuccess | GetConnectedFileSequenceDestinationResultFailure:
        try:
            found = self._read_connected_destination(
                workflow,
                request.node_name,
                request.parameter_name,
                FileSequenceDestinationProvider,
                lambda provider: provider.file_sequence_destination,
            )
        except _ConnectedDestinationError as err:
            return GetConnectedFileSequenceDestinationResultFailure(result_details=str(err))
        return GetConnectedFileSequenceDestinationResultSuccess(destination=found.spec, result_details=found.details)

    def _read_connected_destination[ProviderT, SpecT](
        self,
        workflow: WorkflowRuntime,
        node_name: str,
        parameter_name: str,
        provider_type: type[ProviderT],
        read_destination: Callable[[ProviderT], _ConvertsToSpec[SpecT] | None],
    ) -> _ConnectedDestination[SpecT]:
        """Read the destination the first node connected to ``node_name.parameter_name`` implementing ``provider_type`` supplies.

        Raises:
            _ConnectedDestinationError: If the node or parameter doesn't exist, or the connected
                settings node has no destination set.
        """
        target = f"'{node_name}.{parameter_name}'"
        node = workflow.objects.get_as_type(node_name, BaseNode)
        if node is None:
            msg = (
                f"Attempted to read the output settings connected to {target}. "
                f"Failed because no node named '{node_name}' exists."
            )
            raise _ConnectedDestinationError(msg)
        parameter = node.get_parameter_by_name(parameter_name)
        if parameter is None:
            msg = (
                f"Attempted to read the output settings connected to {target}. "
                f"Failed because '{node_name}' has no parameter named '{parameter_name}'."
            )
            raise _ConnectedDestinationError(msg)

        sources = self._sources_through_group_proxies(workflow, node, parameter)
        provider = next((source for source in sources if isinstance(source, provider_type)), None)
        if provider is None:
            return _ConnectedDestination(spec=None, details=f"No output settings are connected to {target}.")
        provider_name = cast("BaseNode", provider).name
        destination = read_destination(provider)
        if destination is None:
            msg = (
                f"Attempted to read the output settings connected to {target}. "
                f"Failed because '{provider_name}' has no destination set (likely missing a filename or path)."
            )
            raise _ConnectedDestinationError(msg)
        return _ConnectedDestination(
            spec=destination.to_spec(), details=f"Read the destination '{provider_name}' supplies to {target}."
        )

    def _sources_through_group_proxies(
        self, workflow: WorkflowRuntime, node: BaseNode, parameter: Parameter
    ) -> list[BaseNode]:
        """The nodes feeding ``node.parameter``, looking through group proxy parameters.

        A wire that crosses a group's boundary, into it or out of it, runs through a proxy parameter on the
        group, so the source a node sees can be the group. Following what feeds that proxy finds the node
        at the other end.
        """
        sources: list[BaseNode] = []
        for connection in workflow.flows.connections.get_incoming_connections_to_parameter(node, parameter):
            if isinstance(connection.source_node, SubflowNodeGroup):
                sources.extend(
                    self._sources_through_group_proxies(workflow, connection.source_node, connection.source_parameter)
                )
            else:
                sources.append(connection.source_node)
        return sources

    @handles(ListParametersOnNodeRequest)
    def on_list_parameters_on_node_request(
        self, request: ListParametersOnNodeRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        node_name = request.node_name
        node = None

        if node_name is None:
            # Get from the current context.
            if not workflow.context.has_current_node():
                details = "Attempted to list Parameters for a Node from the Current Context. Failed because the Current Context is empty."
                return ListParametersOnNodeResultFailure(result_details=details)

            node = workflow.context.get_current_node()
            node_name = node.name

        # Does this node exist?
        if node is None:
            node = workflow.objects.get_as_type(node_name, BaseNode)
            if node is None:
                details = f"Attempted to list Parameters for a Node '{node_name}', but no such Node was found."

                result = ListParametersOnNodeResultFailure(result_details=details)
                return result

        ret_list = [param.name for param in node.parameters]

        details = f"Successfully listed Parameters for Node '{node_name}'."
        result = ListParametersOnNodeResultSuccess(parameter_names=ret_list, result_details=details)
        return result

    def generate_unique_parameter_name(self, node: BaseNode, base_name: str) -> str:
        """Generate a unique parameter name for a node by appending a number if needed.

        Args:
            node: The node to check for existing parameter names
            base_name: The desired base name for the parameter

        Returns:
            A unique parameter name that doesn't conflict with existing parameters
        """
        if node.get_parameter_by_name(base_name) is None:
            return base_name

        counter = 1
        while node.get_parameter_by_name(f"{base_name}_{counter}") is not None:
            counter += 1
        return f"{base_name}_{counter}"

    @handles(AddParameterToNodeRequest)
    def on_add_parameter_to_node_request(  # noqa: C901, PLR0911, PLR0912, PLR0915
        self, request: AddParameterToNodeRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        node_name = request.node_name
        node = None
        parent_group: ParameterGroup | None = None

        if node_name is None:
            # Get from the current context.
            if not workflow.context.has_current_node():
                details = "Attempted to add Parameter to a Node from the Current Context. Failed because the Current Context is empty."
                return AddParameterToNodeResultFailure(result_details=details)

            node = workflow.context.get_current_node()
            node_name = node.name

        # Does this node exist?
        if node is None:
            node = workflow.objects.get_as_type(node_name, BaseNode)
            if node is None:
                details = f"Attempted to add Parameter '{request.parameter_name}' to a Node '{node_name}', but no such Node was found."

                result = AddParameterToNodeResultFailure(result_details=details)
                return result

        # Check if node is locked
        if node.lock:
            details = f"Attempted to add Parameter '{request.parameter_name}' to Node '{node_name}'. Failed because the Node was locked."
            result = AddParameterToNodeResultFailure(result_details=details)
            return result

        if request.parent_container_name and not request.initial_setup:
            parameter = node.get_parameter_by_name(request.parent_container_name)
            if parameter is None:
                details = f"Attempted to add Parameter to Container Parameter '{request.parent_container_name}' in node '{node_name}'. Failed because parameter didn't exist."
                result = AddParameterToNodeResultFailure(result_details=details)
                return result
            if not isinstance(parameter, ParameterContainer):
                details = f"Attempted to add Parameter to Container Parameter '{request.parent_container_name}' in node '{node_name}'. Failed because parameter wasn't a container."
                result = AddParameterToNodeResultFailure(result_details=details)
                return result
            if isinstance(parameter, ParameterList) and parameter.driven_by is not None:
                details = f"Attempted to add an item to list '{request.parent_container_name}' in node '{node_name}'. Failed because the list follows the items of '{parameter.driven_by}', so add the item there."
                return AddParameterToNodeResultFailure(result_details=details)
            # A list already holding `max_items` items has no use for another item.
            if isinstance(parameter, ParameterList):
                full_reason = node._list_rows.full_reason(parameter)
                if full_reason is not None:
                    details = (
                        f"Attempted to add an item to list '{node_name}.{parameter.name}'. Failed because {full_reason}"
                    )
                    return AddParameterToNodeResultFailure(result_details=details)
            try:
                new_param = parameter.add_child_parameter()
            except Exception as e:
                details = f"Attempted to add Parameter to Container Parameter '{request.parent_container_name}' in node '{node_name}'. Failed: {e}."
                logger.exception(details)
                result = AddParameterToNodeResultFailure(result_details=details)
                return result

            return AddParameterToNodeResultSuccess(
                parameter_name=new_param.name,
                type=new_param.type,
                node_name=node_name,
                result_details=f"Successfully added parameter '{new_param.name}' to container parameter '{request.parent_container_name}' in node '{node_name}'.",
            )
        if request.parent_element_name is not None:
            parent_element = node.get_element_by_name_and_type(request.parent_element_name)
            if parent_element is None:
                details = f"Attempted to add Parameter to Parent Element '{request.parent_element_name}' in node '{node_name}'. Failed because element didn't exist."
                result = AddParameterToNodeResultFailure(result_details=details)
                return result
            # Handle ParameterGroup parentage with potential to expand in future to other element types.
            if isinstance(parent_element, ParameterGroup):
                parent_group = parent_element
        if request.parameter_name is None or request.tooltip is None:
            details = f"Attempted to add Parameter to node '{node_name}'. Failed because default_value, tooltip, or parameter_name was not defined."
            result = AddParameterToNodeResultFailure(result_details=details)
            return result

        # Generate a unique parameter name if needed
        requested_parameter_name = request.parameter_name
        if requested_parameter_name is None:
            # Not allowed to have a parameter with no name, so we'll give it a default name
            requested_parameter_name = "parameter"

        final_param_name = self.generate_unique_parameter_name(node, requested_parameter_name)

        # Let's see if the Parameter is properly formed.
        # If a Parameter is intended for Control, it needs to have that be the exclusive type.
        # The 'type', 'types', and 'output_type' are a little weird to handle (see Parameter definition for details)
        has_control_type = False
        has_non_control_types = False
        if request.type is not None:
            if request.type.lower() == ParameterTypeBuiltin.CONTROL_TYPE.value.lower():
                has_control_type = True
            else:
                has_non_control_types = True
        if request.input_types is not None:
            for test_type in request.input_types:
                if test_type.lower() == ParameterTypeBuiltin.CONTROL_TYPE.value.lower():
                    has_control_type = True
                else:
                    has_non_control_types = True
        if request.output_type is not None:
            if request.output_type.lower() == ParameterTypeBuiltin.CONTROL_TYPE.value.lower():
                has_control_type = True
            else:
                has_non_control_types = True

        if has_control_type and has_non_control_types:
            details = f"Attempted to add Parameter '{request.parameter_name}' to Node '{node_name}'. Failed because it had 'ParameterControlType' AND at least one other non-control type. If a Parameter is intended for control, it must only accept that type."

            result = AddParameterToNodeResultFailure(result_details=details)
            return result

        allowed_modes = set()
        if request.mode_allowed_input:
            allowed_modes.add(ParameterMode.INPUT)
        if request.mode_allowed_property:
            allowed_modes.add(ParameterMode.PROPERTY)
        if request.mode_allowed_output:
            allowed_modes.add(ParameterMode.OUTPUT)

        # Let's roll, I guess.
        new_param = Parameter(
            name=final_param_name,
            type=request.type,
            input_types=request.input_types,
            output_type=request.output_type,
            default_value=request.default_value,
            user_defined=request.is_user_defined,
            tooltip=request.tooltip,
            tooltip_as_input=request.tooltip_as_input,
            tooltip_as_property=request.tooltip_as_property,
            tooltip_as_output=request.tooltip_as_output,
            allowed_modes=allowed_modes,
            ui_options=request.ui_options,
            parent_container_name=request.parent_container_name,
            parent_element_name=parent_group.name if parent_group is not None else None,
            settable=request.settable,
            allow_variable_substitution=request.allow_variable_substitution,
            serializable=request.serializable,
        )
        # Hand saved state to the traits so their converters, validators, and rendered
        # options match what was saved.
        if request.traits:
            NodeManager._apply_trait_states(new_param, request.traits)
        try:
            with sanctioned_parameter_mutation():
                if request.parent_container_name and request.initial_setup:
                    parameter_parent = node.get_parameter_by_name(request.parent_container_name)
                    if parameter_parent is not None:
                        # A saved row arrives with its driven rows saved beside it, so none are made for it.
                        with node_loading(node_name):
                            parameter_parent.add_child(new_param)
                elif parent_group is not None:
                    parent_group.add_child(new_param)
                else:
                    node.add_parameter(new_param)
        except Exception as e:
            details = f"Couldn't add parameter with name {request.parameter_name} to Node '{node_name}'. Error: {e}"
            return AddParameterToNodeResultFailure(result_details=details)

        details = f"Successfully added Parameter '{final_param_name}' to Node '{node_name}'."
        log_level = logging.DEBUG
        if final_param_name != requested_parameter_name:
            log_level = logging.WARNING
            details = f"{details} WARNING: Had to rename from original parameter name '{requested_parameter_name}' as a parameter with this name already existed in node '{node_name}'."

        logger.log(level=log_level, msg=details)

        result = AddParameterToNodeResultSuccess(
            parameter_name=new_param.name, type=new_param.type, node_name=node_name, result_details=details
        )
        return result

    @handles(AddParameterGroupToNodeRequest)
    def on_add_parameter_group_to_node_request(  # noqa: C901, PLR0911
        self, request: AddParameterGroupToNodeRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        """Handle request to add a ParameterGroup to a node."""
        node_name = request.node_name
        node = None
        parent_group: ParameterGroup | None = None

        if node_name is None:
            if not workflow.context.has_current_node():
                details = "Attempted to add ParameterGroup to a Node from the Current Context. Failed because the Current Context is empty."
                return AddParameterGroupToNodeResultFailure(result_details=details)

            node = workflow.context.get_current_node()
            node_name = node.name

        if node is None:
            node = workflow.objects.get_as_type(node_name, BaseNode)
            if node is None:
                details = f"Attempted to add ParameterGroup '{request.group_name}' to a Node '{node_name}', but no such Node was found."
                return AddParameterGroupToNodeResultFailure(result_details=details)

        if node.lock:
            details = f"Attempted to add ParameterGroup '{request.group_name}' to Node '{node_name}'. Failed because the Node was locked."
            return AddParameterGroupToNodeResultFailure(result_details=details)

        if not request.group_name:
            details = (
                f"Attempted to add ParameterGroup to node '{node_name}'. Failed because group_name was not defined."
            )
            return AddParameterGroupToNodeResultFailure(result_details=details)

        existing_element = node.get_element_by_name_and_type(request.group_name)
        if existing_element is not None:
            details = f"Attempted to add ParameterGroup '{request.group_name}' to node '{node_name}'. Failed because an element with that name already exists."
            return AddParameterGroupToNodeResultFailure(result_details=details)

        if request.parent_element_name is not None:
            parent_element = node.get_element_by_name_and_type(request.parent_element_name)
            if parent_element is None:
                details = f"Attempted to add ParameterGroup '{request.group_name}' to Parent Element '{request.parent_element_name}' in node '{node_name}'. Failed because parent element didn't exist."
                return AddParameterGroupToNodeResultFailure(result_details=details)

            if isinstance(parent_element, ParameterGroup):
                parent_group = parent_element

        new_group = ParameterGroup(
            name=request.group_name,
            ui_options=request.ui_options or {},
            parent_group_name=parent_group.name if parent_group is not None else None,
            user_defined=request.is_user_defined,
        )

        if parent_group is not None:
            parent_group.add_child(new_group)
        else:
            node.add_node_element(new_group)

        details = f"Successfully added ParameterGroup '{request.group_name}' to Node '{node_name}'."
        logger.debug(details)

        return AddParameterGroupToNodeResultSuccess(
            group_name=new_group.name, node_name=node_name, result_details=details
        )

    @handles(RemoveParameterFromNodeRequest)
    def on_remove_parameter_from_node_request(
        self, request: RemoveParameterFromNodeRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        node_name = request.node_name
        node = None

        if node_name is None:
            # Get the Current Context
            if not workflow.context.has_current_node():
                details = f"Attempted to remove Parameter '{request.parameter_name}' from a Node, but no Current Context was found."

                result = RemoveParameterFromNodeResultFailure(result_details=details)
                return result

            node = workflow.context.get_current_node()
            node_name = node.name

        # Does this node exist?
        if node is None:
            node = workflow.objects.get_as_type(node_name, BaseNode)
            if node is None:
                details = f"Attempted to remove Parameter '{request.parameter_name}' from a Node '{node_name}', but no such Node was found."

                result = RemoveParameterFromNodeResultFailure(result_details=details)
                return result
        # Check if the node is locked
        if node.lock:
            details = f"Attempted to remove Element '{request.parameter_name}' from Node '{node_name}'. Failed because the Node was locked."

            result = RemoveParameterFromNodeResultFailure(result_details=details)
            return result
        # Does the Element actually exist on the Node? A Parameter wins over another element with the same name.
        element = node.get_parameter_by_name(request.parameter_name)
        if element is None:
            element = node.get_element_by_name_and_type(request.parameter_name)
        if element is None:
            details = f"Attempted to remove Element '{request.parameter_name}' from Node '{node_name}'. Failed because it didn't have an Element with that name on it."

            result = RemoveParameterFromNodeResultFailure(result_details=details)
            return result

        return self._remove_element_from_node(workflow, node, node_name, element)

    @handles(RemoveParameterGroupFromNodeRequest)
    def on_remove_parameter_group_from_node_request(  # noqa: PLR0911
        self, request: RemoveParameterGroupFromNodeRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        node_name = request.node_name
        if node_name is None:
            if not workflow.context.has_current_node():
                details = f"Attempted to remove ParameterGroup '{request.group_name}' from the Current Context. Failed because the Current Context was empty."
                return RemoveParameterGroupFromNodeResultFailure(result_details=details)
            node = workflow.context.get_current_node()
            node_name = node.name
        else:
            try:
                node = self.get_node_by_name_in(workflow, node_name)
            except ValueError as err:
                details = f"Attempted to remove ParameterGroup '{request.group_name}' from Node '{node_name}'. Failed because the Node could not be found. Error: {err}"
                return RemoveParameterGroupFromNodeResultFailure(result_details=details)

        if node.lock:
            details = f"Attempted to remove ParameterGroup '{request.group_name}' from Node '{node_name}'. Failed because the Node is locked."
            return RemoveParameterGroupFromNodeResultFailure(result_details=details)

        group = node.get_element_by_name_and_type(request.group_name, ParameterGroup)
        if not isinstance(group, ParameterGroup):
            details = f"Attempted to remove ParameterGroup '{request.group_name}' from Node '{node_name}'. Failed because no such ParameterGroup was found."
            return RemoveParameterGroupFromNodeResultFailure(result_details=details)

        if request.keep_children:
            return self._remove_group_keeping_children(node, node_name, group)

        failure = self._remove_group_from_node(workflow, node, node_name, group)
        if failure is not None:
            return RemoveParameterGroupFromNodeResultFailure(result_details=failure.result_details)

        return RemoveParameterGroupFromNodeResultSuccess(
            result_details=f"Successfully removed ParameterGroup '{request.group_name}' and all its children from Node '{node_name}'."
        )

    def _remove_element_from_node(  # noqa: C901, PLR0911, PLR0912
        self, workflow: WorkflowRuntime, node: BaseNode, node_name: str, element: BaseNodeElement
    ) -> ResultPayload:
        # If it's a ParameterGroup, we need to remove all the Parameters inside it.
        if isinstance(element, ParameterGroup):
            failure = self._remove_group_from_node(workflow, node, node_name, element)
            if failure is not None:
                return RemoveParameterFromNodeResultFailure(result_details=failure.result_details)

            return RemoveParameterFromNodeResultSuccess(
                result_details=f"Successfully removed parameter group '{element.name}' and all its children from node '{node_name}'."
            )

        if isinstance(element, ParameterMessage):
            node.remove_node_element(element)

            return RemoveParameterFromNodeResultSuccess(
                result_details=f"Successfully removed parameter message '{element.name}' from node '{node_name}'."
            )

        # No tricky stuff, users!
        # if user_defined doesn't exist, or is false, then it's not user-defined
        if not getattr(element, "user_defined", False):
            details = f"Attempted to remove Element '{element.name}' from Node '{node_name}'. Failed because the Element was not user-defined (i.e., critical to the Node implementation). Only user-defined Elements can be removed from a Node."

            result = RemoveParameterFromNodeResultFailure(result_details=details)
            return result

        if isinstance(element, Parameter) and element.parent_container_name is not None:
            container = node.get_parameter_by_name(element.parent_container_name)
            if isinstance(container, ParameterList) and container.driven_by is not None:
                details = f"Attempted to remove item '{element.name}' from list '{container.name}' in node '{node_name}'. Failed because the list follows the items of '{container.driven_by}', so remove the item there."
                return RemoveParameterFromNodeResultFailure(result_details=details)

        # Get all the connections to/from this Parameter.
        if isinstance(element, Parameter):
            list_node_connections_request = ListConnectionsForNodeRequest(node_name=node_name)
            list_connections_result = workflow.handle_request(list_node_connections_request)
            if not isinstance(list_connections_result, ListConnectionsForNodeResultSuccess):
                details = f"Attempted to remove Parameter '{element.name}' from Node '{node_name}'. Failed because we were unable to get a list of Connections for the Parameter's Node."

                result = RemoveParameterFromNodeResultFailure(result_details=details)
                return result

            # We have a list of all connections to the NODE. Sift down to just those that are about this PARAMETER.

            # Destroy all the incoming Connections to this PARAMETER
            for incoming_connection in list_connections_result.incoming_connections:
                if incoming_connection.target_parameter_name == element.name:
                    delete_request = DeleteConnectionRequest(
                        source_node_name=incoming_connection.source_node_name,
                        source_parameter_name=incoming_connection.source_parameter_name,
                        target_node_name=node_name,
                        target_parameter_name=incoming_connection.target_parameter_name,
                    )
                    delete_result = workflow.handle_request(delete_request)
                    if delete_result.failed():
                        details = f"Attempted to remove Parameter '{element.name}' from Node '{node_name}'. Failed because we were unable to delete a Connection for that Parameter."

                        return RemoveParameterFromNodeResultFailure(result_details=details)

            # Destroy all the outgoing Connections from this PARAMETER
            for outgoing_connection in list_connections_result.outgoing_connections:
                if outgoing_connection.source_parameter_name == element.name:
                    delete_request = DeleteConnectionRequest(
                        source_node_name=node_name,
                        source_parameter_name=outgoing_connection.source_parameter_name,
                        target_node_name=outgoing_connection.target_node_name,
                        target_parameter_name=outgoing_connection.target_parameter_name,
                    )
                    delete_result = workflow.handle_request(delete_request)
                    if delete_result.failed():
                        details = f"Attempted to remove Parameter '{element.name}' from Node '{node_name}'. Failed because we were unable to delete a Connection for that Parameter."

                        return RemoveParameterFromNodeResultFailure(result_details=details)

        # Delete the Element itself.
        output_snapshot = dict(node.parameter_output_values)
        with sanctioned_parameter_mutation():
            node.remove_parameter_element(element)
        if isinstance(element, Parameter) and element.parent_container_name is not None:
            # The list lost an item, so what reads it has to run again.
            workflow.flows.connections.unresolve_future_nodes(node)
            self.refresh_over_limit(workflow, node, element)
            # The node may rebuild its outputs from the shorter list. Send them on, so a node they
            # feed holds them, and counts them, before it runs.
            self._propagate_changed_outputs(workflow, node, output_snapshot)
            self.refresh_over_limits_fed_by(workflow, node)

        details = f"Successfully removed Element '{element.name}' from Node '{node_name}'."
        result = RemoveParameterFromNodeResultSuccess(result_details=details)
        return result

    def _remove_group_keeping_children(self, node: BaseNode, node_name: str, group: ParameterGroup) -> ResultPayload:
        """Remove ``group`` and move its children into the container holding it, in their order, where the group sat.

        Children move by identity, so one sharing a name with another element on the node is still the one moved.
        """
        # A node whose library did not load saves its parameters from the requests that built them, which
        # still name the group, so the move would not survive a save.
        if isinstance(node, ErrorProxyNode):
            details = f"Attempted to remove ParameterGroup '{group.name}' from Node '{node_name}' and keep its children. Failed because the Node's library '{node.original_library_name}' did not load."
            return RemoveParameterGroupFromNodeResultFailure(result_details=details)

        if not group.user_defined:
            details = f"Attempted to remove ParameterGroup '{group.name}' from Node '{node_name}'. Failed because the ParameterGroup was not added by the user."
            return RemoveParameterGroupFromNodeResultFailure(result_details=details)

        # A group found from the node's root always has a container.
        container = group.parent
        if container is None:
            msg = f"ParameterGroup '{group.name}' on Node '{node_name}' has no container."
            raise RuntimeError(msg)

        position = container.children.index(group)
        for offset, child in enumerate(list(group.children)):
            group.move_child_to_container(child, container, position + offset)
        node.remove_node_element(group)

        destination = "the top level"
        if container is not node.root_ui_element:
            destination = f"ParameterGroup '{container.name}'"
        return RemoveParameterGroupFromNodeResultSuccess(
            result_details=f"Successfully removed ParameterGroup '{group.name}' from Node '{node_name}' and moved its children to {destination}."
        )

    def _remove_group_from_node(
        self, workflow: WorkflowRuntime, node: BaseNode, node_name: str, group: ParameterGroup
    ) -> ResultPayload | None:
        """Remove ``group`` and the Parameters inside it, passing each child by identity rather than name.

        A child that shares its name with another element on the node is still the one removed. A list's
        items leave with the list, so an item already detached from the node is skipped. Stops at the first
        child that fails to be removed and returns that failure, leaving the group and its remaining children.
        A group the user did not add, or one holding a Parameter the user did not add, fails before anything
        is removed.
        """
        if not group.user_defined:
            details = f"Attempted to remove ParameterGroup '{group.name}' from Node '{node_name}'. Failed because the ParameterGroup was not added by the user."
            return RemoveParameterGroupFromNodeResultFailure(result_details=details)

        built_in_names = [
            child.name
            for child in group.find_elements_by_type(Parameter)
            if child.parent_container_name is None and not child.user_defined
        ]
        if built_in_names:
            details = f"Attempted to remove ParameterGroup '{group.name}' from Node '{node_name}'. Failed because it holds parameters that were not added by the user: {', '.join(built_in_names)}."
            return RemoveParameterFromNodeResultFailure(result_details=details)

        for child in group.find_elements_by_type(Parameter):
            if node.root_ui_element.find_element_by_id(child.element_id) is not child:
                continue
            result = self._remove_element_from_node(workflow, node, node_name, child)
            if result.failed():
                return result
        node.remove_node_element(group)
        return None

    @handles(GetParameterDetailsRequest)
    def on_get_parameter_details_request(
        self, request: GetParameterDetailsRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        node_name = request.node_name
        node = None

        if node_name is None:
            if not workflow.context.has_current_node():
                details = f"Attempted to get details for Parameter '{request.parameter_name}' from a Node, but no Current Context was found."

                result = GetParameterDetailsResultFailure(result_details=details)
                return result
            node = workflow.context.get_current_node()
            node_name = node.name

        # Does this node exist?
        if node is None:
            node = workflow.objects.get_as_type(node_name, BaseNode)
            if node is None:
                details = f"Attempted to get details for Parameter '{request.parameter_name}' from a Node '{node_name}', but no such Node was found."

                result = GetParameterDetailsResultFailure(result_details=details)
                return result

        # Does the Element actually exist on the Node?
        element = node.get_element_by_name_and_type(request.parameter_name)

        if element is None:
            details = f"Attempted to get details for Element '{request.parameter_name}' from Node '{node_name}'. Failed because it didn't have an Element with that name on it."
            return GetParameterDetailsResultFailure(result_details=details)

        # Let's bundle up the details.
        allows_input = False
        allows_property = False
        allows_output = False

        if isinstance(element, Parameter):
            modes_allowed = element.allowed_modes
            allows_input = ParameterMode.INPUT in modes_allowed
            allows_property = ParameterMode.PROPERTY in modes_allowed
            allows_output = ParameterMode.OUTPUT in modes_allowed

        details = f"Successfully got details for Element '{request.parameter_name}' from Node '{node_name}'."
        result = GetParameterDetailsResultSuccess(
            element_id=element.element_id,
            type=getattr(element, "type", ""),
            input_types=getattr(element, "input_types", []),
            output_type=getattr(element, "output_type", ""),
            default_value=getattr(element, "default_value", None),
            tooltip=getattr(element, "tooltip", ""),
            tooltip_as_input=getattr(element, "tooltip_as_input", None),
            tooltip_as_property=getattr(element, "tooltip_as_property", None),
            tooltip_as_output=getattr(element, "tooltip_as_output", None),
            mode_allowed_input=allows_input,
            mode_allowed_property=allows_property,
            mode_allowed_output=allows_output,
            is_user_defined=getattr(element, "user_defined", False),
            settable=getattr(element, "settable", None),
            private=getattr(element, "private", False),
            allow_variable_substitution=getattr(element, "allow_variable_substitution", True),
            ui_options=getattr(element, "ui_options", None),
            result_details=details,
        )
        return result

    @handles(GetNodeElementDetailsRequest)
    def on_get_node_element_details_request(
        self, request: GetNodeElementDetailsRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        node_name = request.node_name
        node = None

        if node_name is None:
            if not workflow.context.has_current_node():
                details = f"Attempted to get element details for element '{request.specific_element_id}` from a Node, but no Current Context was found."

                return GetNodeElementDetailsResultFailure(result_details=details)
            node = workflow.context.get_current_node()
            node_name = node.name

        # Does this node exist?
        if node is None:
            node = workflow.objects.get_as_type(node_name, BaseNode)
            if node is None:
                details = f"Attempted to get element details for Node '{node_name}', but no such Node was found."

                return GetNodeElementDetailsResultFailure(result_details=details)

        # Did they ask for a specific element ID?
        if request.specific_element_id is None:
            # No? Use the node's root element to search from.
            element = node.root_ui_element
        else:
            element = node.root_ui_element.find_element_by_id(request.specific_element_id)
            if element is None:
                details = f"Attempted to get element details for element '{request.specific_element_id}' from Node '{node_name}'. Failed because it didn't have an element with that ID on it."

                return GetNodeElementDetailsResultFailure(result_details=details)

        element_details = element.to_dict()
        # We need to get element values from here
        param_to_value = {}
        self._set_param_to_value(node, element, param_to_value)
        if param_to_value:
            element_details["element_id_to_value"] = param_to_value
        details = f"Successfully got element details for Node '{node_name}'."
        result = GetNodeElementDetailsResultSuccess(element_details=element_details, result_details=details)
        return result

    def _set_param_to_value(self, node: BaseNode, element: BaseNodeElement, param_to_value: dict) -> None:
        """This method builds our element_id_to_value mapping to eventually return in the Element Details Request."""
        # Get all parameters
        for parameter in element.find_elements_by_type(Parameter):
            # Check if they have an output value, that takes priority
            if parameter.name in node.parameter_output_values:
                raw_value = node.parameter_output_values[parameter.name]
                # Apply display suppression: for PROPERTY parameters whose stored
                # template (e.g. "{SHOT}") contains a variable macro, return the
                # template rather than the resolved value (e.g. "25").  This path
                # is hit on browser refresh and workflow reload, so without this
                # the reconnect would show the substituted value instead of the
                # user-editable template.
                value = node.get_display_value_for_output(parameter.name, raw_value)
            else:
                # Otherwise grab the set value or default value
                value = node._get_raw_parameter_value(parameter.name)
            if value is not None:
                # Encoded where the result is sent; see ElementDocument.
                param_to_value[parameter.element_id] = value

    def modify_alterable_fields(self, request: AlterParameterDetailsRequest, parameter: BaseNodeElement) -> None:
        if isinstance(parameter, Parameter):
            if request.tooltip:
                parameter.tooltip = request.tooltip
            if request.tooltip_as_input is not None:
                parameter.tooltip_as_input = request.tooltip_as_input
            if request.tooltip_as_property is not None:
                parameter.tooltip_as_property = request.tooltip_as_property
            if request.tooltip_as_output is not None:
                parameter.tooltip_as_output = request.tooltip_as_output
            if request.traits is not None:
                NodeManager._apply_trait_states(parameter, request.traits)
        if request.ui_options is not None and hasattr(parameter, "ui_options"):
            parameter.ui_options = request.ui_options  # type: ignore[attr-defined]

    def modify_key_parameter_fields(self, request: AlterParameterDetailsRequest, parameter: Parameter) -> None:  # noqa: C901, PLR0912
        if request.type is not None:
            parameter.type = request.type
        if request.input_types is not None:
            parameter.input_types = request.input_types
        if request.output_type is not None:
            parameter.output_type = request.output_type
        if request.clear_default_value:
            if request.default_value is not None:
                node_label = request.node_name if request.node_name is not None else "current context"
                logger.warning(
                    "Conflicting options: clear_default_value and default_value were both provided for parameter '%s' on node '%s'. "
                    "clear_default_value takes precedence, so the default value will be cleared and default_value will be ignored.",
                    parameter.name,
                    node_label,
                )
            parameter.default_value = None
        elif request.default_value is not None:
            parameter.default_value = request.default_value
        if request.mode_allowed_input is not None:
            # TODO: https://github.com/griptape-ai/griptape-nodes-engine/issues/828
            if request.mode_allowed_input is True:
                parameter.allowed_modes.add(ParameterMode.INPUT)
            else:
                parameter.allowed_modes.discard(ParameterMode.INPUT)
        if request.mode_allowed_property is not None:
            # TODO: https://github.com/griptape-ai/griptape-nodes-engine/issues/828
            if request.mode_allowed_property is True:
                parameter.allowed_modes.add(ParameterMode.PROPERTY)
            else:
                parameter.allowed_modes.discard(ParameterMode.PROPERTY)
        if request.mode_allowed_output is not None:
            # TODO: https://github.com/griptape-ai/griptape-nodes-engine/issues/828
            if request.mode_allowed_output is True:
                parameter.allowed_modes.add(ParameterMode.OUTPUT)
            else:
                parameter.allowed_modes.discard(ParameterMode.OUTPUT)
        if request.settable is not None:
            parameter.settable = request.settable
        if request.allow_variable_substitution is not None:
            parameter.allow_variable_substitution = request.allow_variable_substitution

    def _validate_and_break_invalid_connections(
        self, workflow: WorkflowRuntime, node_name: str, parameter: Parameter, request: AlterParameterDetailsRequest
    ) -> ResultPayload | None:
        """Validate and break any connections that are no longer valid after a parameter type change.

        This method checks both incoming and outgoing connections for a parameter and removes
        any that are no longer type-compatible after the parameter's type has been changed.

        Returns:
            ResultPayload | None: Returns AlterParameterDetailsResultFailure if any connection deletion fails,
                                 None otherwise.
        """
        # Get all connections for this node
        list_connections_request = ListConnectionsForNodeRequest(node_name=node_name)
        list_connections_result = self.on_list_connections_for_node_request(list_connections_request, workflow)

        if not isinstance(list_connections_result, ListConnectionsForNodeResultSuccess):
            # No connections exist for this node, which is not a failure - just nothing to validate
            return None

        # Check and break invalid incoming connections
        for conn in list_connections_result.incoming_connections:
            if conn.target_parameter_name == request.parameter_name:
                source_node = self.get_node_by_name_in(workflow, conn.source_node_name)
                source_param = source_node.get_parameter_by_name(conn.source_parameter_name)
                if source_param and not parameter.is_incoming_type_allowed(source_param.output_type):
                    delete_result = self.engine.flow_manager.on_delete_connection_request(
                        DeleteConnectionRequest(
                            source_node_name=conn.source_node_name,
                            source_parameter_name=conn.source_parameter_name,
                            target_node_name=node_name,
                            target_parameter_name=request.parameter_name,
                        ),
                        workflow,
                    )
                    if isinstance(delete_result, ResultPayloadFailure):
                        details = f"Failed to delete incompatible incoming connection from {conn.source_node_name}.{conn.source_parameter_name} to {node_name}.{request.parameter_name}: {delete_result}"
                        return AlterParameterDetailsResultFailure(result_details=details)

        # Check and break invalid outgoing connections
        for conn in list_connections_result.outgoing_connections:
            if conn.source_parameter_name == request.parameter_name:
                target_node = self.get_node_by_name_in(workflow, conn.target_node_name)
                target_param = target_node.get_parameter_by_name(conn.target_parameter_name)
                if target_param and not target_param.is_incoming_type_allowed(parameter.output_type):
                    delete_result = self.engine.flow_manager.on_delete_connection_request(
                        DeleteConnectionRequest(
                            source_node_name=node_name,
                            source_parameter_name=request.parameter_name,
                            target_node_name=conn.target_node_name,
                            target_parameter_name=conn.target_parameter_name,
                        ),
                        workflow,
                    )
                    if isinstance(delete_result, ResultPayloadFailure):
                        details = f"Failed to delete incompatible outgoing connection from {node_name}.{request.parameter_name} to {conn.target_node_name}.{conn.target_parameter_name}: {delete_result}"
                        return AlterParameterDetailsResultFailure(result_details=details)

        return None

    @handles(AlterParameterDetailsRequest)
    def on_alter_parameter_details_request(  # noqa: C901, PLR0911, PLR0912
        self, request: AlterParameterDetailsRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        node_name = request.node_name
        node = None

        if node_name is None:
            if not workflow.context.has_current_node():
                details = f"Attempted to alter details for Parameter '{request.parameter_name}' from node in the Current Context. Failed because there was no such Node."

                return AlterParameterDetailsResultFailure(result_details=details)
            node = workflow.context.get_current_node()
            node_name = node.name

        # Does this node exist?
        if node is None:
            node = workflow.objects.get_as_type(node_name, BaseNode)
            if node is None:
                details = f"Attempted to alter details for Parameter '{request.parameter_name}' from Node '{node_name}', but no such Node was found."

                return AlterParameterDetailsResultFailure(result_details=details)

        # Is the node locked?
        if node.lock:
            details = f"Attempted to alter details for Parameter '{request.parameter_name}' from Node '{node_name}'. Failed because the Node was locked."
            return AlterParameterDetailsResultFailure(result_details=details)

        # Handle ErrorProxyNode parameter alteration requests
        if isinstance(node, ErrorProxyNode):
            if request.initial_setup:
                # Record the alteration request for serialization replay
                node.record_initialization_request(request)

                # Early return with warning - we're just preserving the original changes
                details = f"Parameter '{request.parameter_name}' alteration recorded for ErrorProxyNode '{node_name}'. Original node '{node.original_node_type}' had loading errors - preserving changes for correct recreation when dependency '{node.original_library_name}' is resolved."

                result_details = ResultDetails(message=details, level=logging.DEBUG)
                return AlterParameterDetailsResultSuccess(result_details=result_details)

            # Reject runtime parameter alterations on ErrorProxy
            details = f"Cannot modify parameter '{request.parameter_name}' on placeholder node '{node_name}'. This placeholder preserves your workflow structure but doesn't allow parameter modifications, as they could cause issues when the original node is restored."
            return AlterParameterDetailsResultFailure(result_details=details)

        # Does the Element actually exist on the Node?
        element = node.get_element_by_name_and_type(request.parameter_name)
        if element is None:
            details = f"Attempted to alter details for Element '{request.parameter_name}' from Node '{node_name}'. Failed because it didn't have an Element with that name on it."
            return AlterParameterDetailsResultFailure(result_details=details)
        if request.ui_options is not None:
            element.ui_options = request.ui_options  # type: ignore[attr-defined]

        # Check and handle connections if type was changed
        if isinstance(element, Parameter) and (
            request.type is not None or request.input_types is not None or request.output_type is not None
        ):
            result = self._validate_and_break_invalid_connections(workflow, node_name, element, request)
            if isinstance(result, AlterParameterDetailsResultFailure):
                return result

        # TODO: https://github.com/griptape-ai/griptape-nodes-engine/issues/827
        # Now change all the values on the Element.
        self.modify_alterable_fields(request, element)

        # The rest of these are not alterable
        if isinstance(element, Parameter):
            if hasattr(element, "user_defined") and element.user_defined is False and request.request_id:  # type: ignore[attr-defined]
                # TODO: https://github.com/griptape-ai/griptape-nodes-engine/issues/826
                details = f"Attempted to alter details for Element '{request.parameter_name}' from Node '{node_name}'. Could only alter some values because the Element was not user-defined (i.e., critical to the Node implementation). Only user-defined Elements can be totally modified from a Node."
                return AlterParameterDetailsResultSuccess(
                    result_details=ResultDetails(message=details, level=logging.WARNING)
                )
            self.modify_key_parameter_fields(request, element)

        # This field requires the node as well
        if request.default_value is not None:
            # TODO: https://github.com/griptape-ai/griptape-nodes-engine/issues/825
            node.parameter_values[request.parameter_name] = request.default_value

        details = f"Successfully altered details for Element '{request.parameter_name}' from Node '{node_name}'."
        result = AlterParameterDetailsResultSuccess(result_details=details)
        return result

    @handles(AlterParameterGroupDetailsRequest)
    def on_alter_parameter_group_details_request(  # noqa: PLR0911
        self, request: AlterParameterGroupDetailsRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        """Handle requests to alter ParameterGroup details (primarily ui_options)."""
        node_name = request.node_name
        node = None

        if node_name is None:
            if not workflow.context.has_current_node():
                details = f"Attempted to alter details for ParameterGroup '{request.group_name}' from node in the Current Context. Failed because there was no such Node."
                return AlterParameterGroupDetailsResultFailure(result_details=details)
            node = workflow.context.get_current_node()
            node_name = node.name

        if node is None:
            node = workflow.objects.get_as_type(node_name, BaseNode)
            if node is None:
                details = f"Attempted to alter details for ParameterGroup '{request.group_name}' from Node '{node_name}', but no such Node was found."
                return AlterParameterGroupDetailsResultFailure(result_details=details)

        if node.lock:
            details = f"Attempted to alter details for ParameterGroup '{request.group_name}' from Node '{node_name}'. Failed because the Node was locked."
            return AlterParameterGroupDetailsResultFailure(result_details=details)

        # Handle ErrorProxyNode parameter group alteration requests
        if isinstance(node, ErrorProxyNode):
            if request.initial_setup:
                node.record_initialization_request(request)
                details = f"ParameterGroup '{request.group_name}' alteration recorded for ErrorProxyNode '{node_name}'. Original node '{node.original_node_type}' had loading errors - preserving changes for correct recreation when dependency '{node.original_library_name}' is resolved."
                result_details = ResultDetails(message=details, level=logging.DEBUG)
                return AlterParameterGroupDetailsResultSuccess(result_details=result_details)

            details = f"Cannot modify ParameterGroup '{request.group_name}' on placeholder node '{node_name}'. This placeholder preserves your workflow structure but doesn't allow modifications."
            return AlterParameterGroupDetailsResultFailure(result_details=details)

        # Find the ParameterGroup
        group = node.get_element_by_name_and_type(request.group_name, ParameterGroup)
        if group is None or not isinstance(group, ParameterGroup):
            details = f"Attempted to alter details for ParameterGroup '{request.group_name}' from Node '{node_name}'. Failed because no such ParameterGroup was found."
            return AlterParameterGroupDetailsResultFailure(result_details=details)

        # Update ui_options if provided
        if request.ui_options is not None:
            group.ui_options = request.ui_options

        details = f"Successfully altered details for ParameterGroup '{request.group_name}' from Node '{node_name}'."
        return AlterParameterGroupDetailsResultSuccess(result_details=details)

    # For C901 (too complex): Need to give customers explicit reasons for failure on each case.
    @handles(GetParameterValueRequest)
    def on_get_parameter_value_request(
        self, request: GetParameterValueRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        node_name = request.node_name
        node = None

        if node_name is None:
            if not workflow.context.has_current_node():
                details = f"Attempted to get value for Parameter '{request.parameter_name}' from node in the Current Context. Failed because there was no such Node."

                return GetParameterValueResultFailure(result_details=details)
            node = workflow.context.get_current_node()
            node_name = node.name

        # Parse the parameter name to check for list indexing
        param_name = request.parameter_name

        # Does this node exist?
        if node is None:
            node = workflow.objects.get_as_type(node_name, BaseNode)
            if node is None:
                details = f'"{node_name}" not found'
                return GetParameterValueResultFailure(result_details=details)

        # Does the Parameter actually exist on the Node?
        parameter = node.get_parameter_by_name(param_name)
        if parameter is None:
            details = f'"{node_name}.{param_name}" not found'
            return GetParameterValueResultFailure(result_details=details)

        # Output values take priority (they represent the result of execution).
        if param_name in node.parameter_output_values:
            data_value = node.parameter_output_values[param_name]
        elif isinstance(parameter, ParameterContainer):
            # A list is read from its rows, unless a connection handed it a whole list.
            data_value = node._get_raw_parameter_value(param_name)
        elif param_name in node.parameter_values:
            data_value = node.parameter_values[param_name]
        else:
            data_value = parameter.default_value

        # Cool.
        details = f"{node_name}.{request.parameter_name} = {data_value}"
        result = GetParameterValueResultSuccess(
            input_types=parameter.input_types,
            type=parameter.type,
            output_type=parameter.output_type,
            value=data_value,
            result_details=details,
        )
        return result

    class ModifiedReturnValue(NamedTuple):
        """Wrapper for a value and a boolean indicating if it was modified."""

        value: Any
        modified: bool

    # added ignoring C901 since this method is overly long because of granular error checking, not actual complexity.
    @handles(SetParameterValueRequest)
    def on_set_parameter_value_request(
        self, request: SetParameterValueRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        if not request.initial_setup:
            return self._set_parameter_value(request, workflow)
        # A value set with initial_setup is part of loading its node, and runs that node's library code.
        node_name = request.node_name
        if node_name is None and workflow.context.has_current_node():
            node_name = workflow.context.get_current_node().name
        if node_name is None:
            return self._set_parameter_value(request, workflow)
        node = workflow.objects.get_as_type(node_name, BaseNode)
        library_name = node.metadata.get("library") if node is not None else None
        with self._loading(node_name, library_name) as scope:
            result = self._set_parameter_value(request, workflow)
        STRICT_MODE.attach_violations_to_result(result, scope)
        return result

    def _set_parameter_value(  # noqa: C901, PLR0911, PLR0912, PLR0915
        self, request: SetParameterValueRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        node_name = request.node_name
        node = None

        if node_name is None:
            if not workflow.context.has_current_node():
                details = f"Attempted to set parameter '{request.parameter_name}' value. Failed because no Node was found in the Current Context."
                return SetParameterValueResultFailure(result_details=details)
            node = workflow.context.get_current_node()
            node_name = node.name

        # Parse the parameter name to check for list indexing
        param_name = request.parameter_name

        # Does this node exist?
        if node is None:
            node = workflow.objects.get_as_type(node_name, BaseNode)
            if node is None:
                details = f"Attempted to set parameter '{param_name}' value on node '{node_name}'. Failed because no such Node could be found."
                return SetParameterValueResultFailure(result_details=details)

        # Is the node locked?
        if node.lock:
            details = f"Attempted to set parameter '{param_name}' value on node '{node_name}'. Failed because the Node was locked."
            return SetParameterValueResultFailure(result_details=details)

        # Let versioning system potentially squelch removed parameters.
        # This check must run BEFORE we validate parameter existence, since removed parameters won't exist.
        version_compat_result = self.engine.version_compatibility_manager.check_set_parameter_version_compatibility(
            node, param_name, request.value
        )
        if version_compat_result is not None:
            return version_compat_result

        # Handle ErrorProxyNode parameter value requests
        if isinstance(node, ErrorProxyNode):
            if request.initial_setup:
                # For initial_setup, actually create the parameter and set the value
                # This allows normal serialization to handle it, rather than recording the command
                node.on_attempt_set_parameter_value(param_name)
                # Continue with normal parameter value setting logic below
                logger.debug(
                    "Created parameter '%s' on ErrorProxyNode '%s' during initial setup", param_name, node_name
                )
            else:
                # Reject runtime parameter value changes on ErrorProxy
                details = f"Cannot set parameter '{param_name}' on placeholder node '{node_name}'. This placeholder preserves your workflow structure but doesn't allow parameter changes, as they could cause issues when the original node is restored."
                return SetParameterValueResultFailure(result_details=details)

        # Does the Parameter actually exist on the Node?
        parameter = node.get_parameter_by_name(param_name)

        if parameter is None:
            details = f"Attempted to set parameter value for '{node_name}.{param_name}'. Failed because no parameter with that name could be found."

            result = SetParameterValueResultFailure(result_details=details)
            return result

        # Validate incoming connection source fields consistency
        incoming_node_set = request.incoming_connection_source_node_name is not None
        incoming_param_set = request.incoming_connection_source_parameter_name is not None
        if incoming_node_set != incoming_param_set:
            details = f"Attempted to set parameter value for '{node_name}.{request.parameter_name}'. Failed because incoming connection source fields must both be None or both be set. Got incoming_connection_source_node_name={request.incoming_connection_source_node_name}, incoming_connection_source_parameter_name={request.incoming_connection_source_parameter_name}."
            result = SetParameterValueResultFailure(result_details=details)
            return result

        # Prevent manual property setting on parameters that have both INPUT and PROPERTY modes when they have incoming connections
        # When a parameter can accept both input connections AND manual property values, having an active connection should
        # make the parameter non-settable as a property to avoid conflicts between connected values and manual values
        # Skip this check if: initial_setup (workflow loading), or incoming_connection_source fields are set (system passing upstream values)
        if (
            not request.initial_setup
            and not incoming_node_set  # If incoming connection source fields are set, this is a legitimate upstream value pass
            and ParameterMode.INPUT in parameter.allowed_modes
            and ParameterMode.PROPERTY in parameter.allowed_modes
        ):
            # Check if this parameter has any incoming connections
            connections = workflow.flows.connections
            target_connections = connections.incoming_index.get(node_name)
            if target_connections is not None:
                param_connections = target_connections.get(request.parameter_name)
                if param_connections:  # Has incoming connections
                    details = f"Attempted to set parameter value for '{node_name}.{request.parameter_name}'. Failed because this parameter has incoming connections and cannot be set as a property while connected."
                    result = SetParameterValueResultFailure(result_details=details)
                    return result

        # Store original values in temp vars before calling before_value_set
        parameter_value = request.value
        parameter_value_type = request.data_type

        # Call before_value_set hook (allows nodes to modify values and temporarily control settable state)
        try:
            with node._list_rows.hooks_running(parameter.parent_container_name):
                modified_value = node.before_value_set(parameter, parameter_value)
            if modified_value is not None:
                # Check if it's a TransformedParameterValue (value + type)
                if isinstance(modified_value, TransformedParameterValue):
                    parameter_value = modified_value.value
                    parameter_value_type = modified_value.parameter_type
                else:
                    # Just a value, no type change
                    parameter_value = modified_value
        except Exception as err:
            details = f"Attempted to set parameter value for '{node_name}.{request.parameter_name}'. Failed because before_value_set hook raised exception: {err}"
            result = SetParameterValueResultFailure(result_details=details)
            return result

        # Update request with potentially transformed values
        request.value = parameter_value
        if parameter_value_type is not None:
            request.data_type = parameter_value_type

        # Validate that parameters can be set at all (note: we want the value to be set during initial setup, but not after)
        # We skip this if it's a passthru from a connection or if we're on initial setup; those always trump settable.
        # This check comes *AFTER* before_value_set() to allow nodes to temporarily modify settable state
        if not parameter.settable and not incoming_node_set and not request.initial_setup:
            details = f"Attempted to set parameter value for '{node_name}.{request.parameter_name}'. Failed because that Parameter was flagged as not settable."
            result = SetParameterValueResultFailure(result_details=details)
            return result
        object_type = parameter_value_type or parameter.type
        # If the parameter is control type, we shouldn't check the value being set, since it's just a marker for which path to take, not a real value, and will likely be a string, which doesn't match ControlType.
        if parameter.type != ParameterTypeBuiltin.CONTROL_TYPE.value and not parameter.is_incoming_type_allowed(
            object_type
        ):
            details = f"Attempted to set parameter value for '{node_name}.{request.parameter_name}'. Failed because the value's type of '{object_type}' was not in the Parameter's list of allowed types: {parameter.input_types}."

            result = SetParameterValueResultFailure(result_details=details)
            return result

        try:
            parent_flow_name = workflow.nodes.parent_flow_name(node.name)
        except KeyError:
            details = f"Attempted to set parameter value for '{node_name}.{request.parameter_name}'. Failed because the node's parent flow does not exist. Could not unresolve future nodes."
            return SetParameterValueResultFailure(result_details=details)

        parent_flow = workflow.objects.get_as_type(parent_flow_name, ControlFlow)
        if not parent_flow:
            details = f"Attempted to set parameter value for '{node_name}.{request.parameter_name}'. Failed because the node's parent flow does not exist. Could not unresolve future nodes."
            return SetParameterValueResultFailure(result_details=details)
        # Snapshot output values to detect side-effect changes from after_value_set.
        # Some nodes recompute their output in after_value_set when an input changes.
        # We need to detect those changes and propagate them downstream.
        should_check_output_side_effects = not request.initial_setup and not request.is_output
        output_snapshot = dict(node.parameter_output_values) if should_check_output_side_effects else None

        try:
            if incoming_node_set:
                with connection_feed_scope(node):
                    finalized_value, modified = self._set_and_pass_through_values(request, node)
            else:
                finalized_value, modified = self._set_and_pass_through_values(request, node)
        except InvalidParameterValueError as err:
            details = f"Couldn't set '{node_name}.{request.parameter_name}'.\n\n{err}"
            return SetParameterValueResultFailure(result_details=details)
        except Exception as err:
            self.refresh_over_limit(workflow, node, parameter)
            details = (
                f"Attempted to set parameter value for '{node_name}.{parameter.connection_label}'. Failed because {err}"
            )
            return SetParameterValueResultFailure(result_details=details)
        self.refresh_over_limit(workflow, node, parameter)
        # A saved workflow connects first and sets values after, so a list fed by this node is only
        # right once this value is in.
        self.refresh_over_limits_fed_by(workflow, node)
        if not request.initial_setup and modified:
            try:
                workflow.flows.connections.unresolve_future_nodes(node)
            except Exception as err:
                details = f"Attempted to set parameter value for '{node_name}.{parameter.connection_label}'. Failed because {err}"
                return SetParameterValueResultFailure(result_details=details)
        if request.initial_setup is False and not request.is_output and modified:
            # Mark node as unresolved, broadcast an event
            node.make_node_unresolved(current_states_to_trigger_change_event=set({NodeResolutionState.RESOLVED}))
            if output_snapshot is not None:
                self._discard_stale_output_value(node, request.parameter_name, output_snapshot)
            # Get the flow
            # Pass the value through to connected downstream parameters!
            # Set incoming_connection_source fields to identify this as legitimate upstream value propagation
            # (not manual property setting) so it bypasses the INPUT+PROPERTY connection blocking logic
            conn_output_nodes = self.engine.flow_manager.get_connected_output_parameters_in(workflow, node, parameter)
            for target_node, target_parameter in conn_output_nodes:
                # Skip propagation for:
                # 1. Control Parameters as they should not receive values
                # 2. Locked nodes
                is_control_parameter = (
                    ParameterType.attempt_get_builtin(parameter.output_type) == ParameterTypeBuiltin.CONTROL_TYPE
                )
                is_dest_node_locked = target_node.lock
                if (not is_control_parameter) and (not is_dest_node_locked):
                    workflow.handle_request(
                        SetParameterValueRequest(
                            parameter_name=target_parameter.name,
                            node_name=target_node.name,
                            value=finalized_value,
                            data_type=object_type,  # Do type instead of output type, because it hasn't been processed.
                            incoming_connection_source_node_name=node.name,
                            incoming_connection_source_parameter_name=parameter.name,
                        )
                    )

        # Propagate side-effect output changes to downstream nodes.
        # When after_value_set modifies output parameters, those
        # changes must reach downstream nodes.
        if output_snapshot is not None and modified:
            self._propagate_changed_outputs(workflow, node, output_snapshot)

        # Cool.
        details = f"Successfully set value on Node '{node_name}' Parameter '{request.parameter_name}'."
        result = SetParameterValueResultSuccess(
            finalized_value=finalized_value,
            data_type=parameter.type,
            result_details=details,
            altered_workflow_state=modified,
        )
        return result

    def refresh_over_limit(self, workflow: WorkflowRuntime, node: BaseNode, parameter: Parameter) -> None:
        """Set `over_limit` on the list `parameter` belongs to, from what its connections offer now.

        The list is over its limit when the values its sources offer, delivered together with its rows,
        add up to more than `max_items`. That is the case right after a source's new value is refused,
        and stops being the case once the source shrinks, the connection goes, or rows are removed.
        Recomputed from the current state on every call. Runs on the event loop (requests), on worker
        threads (node code setting values) and on run threads (a node finishing), so the read and the
        write happen under one lock: whichever call writes last also read last.
        """
        parameter_list = node._list_rows.list_of(parameter)
        if parameter_list is None or parameter_list.max_items is None:
            return
        with self._over_limit_lock:
            self._refresh_over_limit_locked(workflow, node, parameter_list)

    def _refresh_over_limit_locked(
        self, workflow: WorkflowRuntime, node: BaseNode, parameter_list: ParameterList
    ) -> None:
        max_items = parameter_list.max_items
        if max_items is None:
            return
        offered = {}
        if not node.lock:
            offered = self._values_offered_to_list(workflow, node, parameter_list)
        item_count = node._list_rows.offered_item_count(parameter_list, offered)
        if item_count <= max_items:
            parameter_list.over_limit = None
            return
        parameter_list.over_limit = {"item_count": item_count, "max_items": max_items}

    def refresh_over_limits_fed_by(self, workflow: WorkflowRuntime, source_node: BaseNode) -> None:
        """Refresh `over_limit` on every list `source_node` is connected to, after its values changed.

        Not while `source_node` loads: the refresh reads the downstream nodes, which a loading node must
        leave alone. Their lists are refreshed on the next change instead.
        """
        if loading_node_name() == source_node.name:
            return
        for connection in workflow.flows.connections.get_all_outgoing_connections(source_node):
            self.refresh_over_limit(workflow, connection.target_node, connection.target_parameter)

    def refresh_over_limits_of(self, workflow: WorkflowRuntime, node: BaseNode) -> None:
        """Refresh `over_limit` on every list of `node` that has `max_items`."""
        for parameter_list in node.root_ui_element.find_elements_by_type(ParameterList):
            self.refresh_over_limit(workflow, node, parameter_list)

    @staticmethod
    def _values_offered_to_list(
        workflow: WorkflowRuntime, node: BaseNode, parameter_list: ParameterList
    ) -> dict[str, Any]:
        """The value each source connected to the list, or to one of its rows, offers now, by target name."""
        connections = workflow.flows.connections
        offered = {}
        for target in [parameter_list, *parameter_list.get_child_parameters()]:
            upstream = connections.get_connected_node(node, target, direction=Direction.UPSTREAM)
            if upstream is None:
                continue
            source_node, source_parameter = upstream
            source_value = value_on_connection(source_node, source_parameter)
            if source_value.found:
                offered[target.name] = source_value.value
        return offered

    def _propagate_changed_outputs(
        self, workflow: WorkflowRuntime, node: BaseNode, output_snapshot: dict[str, Any]
    ) -> None:
        """Send every output that changed since `output_snapshot` to the parameters connected to it."""
        for output_param_name, new_value in node.parameter_output_values.items():
            old_value = output_snapshot.get(output_param_name)
            if old_value is new_value or old_value == new_value:
                continue
            output_param = node.get_parameter_by_name(output_param_name)
            if output_param is None:
                continue
            if ParameterMode.OUTPUT not in output_param.allowed_modes:
                continue
            is_control = (
                ParameterType.attempt_get_builtin(output_param.output_type) == ParameterTypeBuiltin.CONTROL_TYPE
            )
            if is_control:
                continue
            conn_targets = self.engine.flow_manager.get_connected_output_parameters_in(workflow, node, output_param)
            for target_node, target_parameter in conn_targets:
                if target_node.lock:
                    continue
                workflow.handle_request(
                    SetParameterValueRequest(
                        parameter_name=target_parameter.name,
                        node_name=target_node.name,
                        value=new_value,
                        data_type=output_param.output_type,
                        incoming_connection_source_node_name=node.name,
                        incoming_connection_source_parameter_name=output_param.name,
                    )
                )

    def _discard_stale_output_value(self, node: BaseNode, parameter_name: str, output_snapshot: dict[str, Any]) -> None:
        """Discard the output value that the set we just applied has invalidated.

        A PROPERTY+OUTPUT parameter stores the typed value and the produced value under one name, and
        reads prefer the produced one, so a leftover output would mask the new value. Only that
        parameter's own output value is discarded; the rest still reflect the last run.

        This covers upstream propagation as well as manual edits -- an arriving connection value is a
        set like any other, and the output recorded under that name predates it either way.

        A value that changed since `output_snapshot` was taken was recomputed in `after_value_set`,
        making it newer than the set, so it stays. A recompute landing on an equal value is not
        detected; see `test_equal_value_recompute_is_not_yet_detected`.
        """
        if parameter_name not in node.parameter_output_values:
            return
        if parameter_name not in output_snapshot:
            # Nothing was recorded here before the set, so whatever is here now was written during it.
            return
        recomputed_during_set = _values_differ(
            output_snapshot[parameter_name], node.parameter_output_values[parameter_name]
        )
        if recomputed_during_set:
            return
        del node.parameter_output_values[parameter_name]

    def _set_and_pass_through_values(self, request: SetParameterValueRequest, node: BaseNode) -> ModifiedReturnValue:
        """Set the parameter value on the node according to the specifications."""
        modified = False
        object_created = request.value
        # If the value should be set on the output dictionary:
        if request.is_output:
            # set it to output values
            if (
                request.parameter_name in node.parameter_output_values
                and node.parameter_output_values[request.parameter_name] != object_created
            ):
                modified = True
            node.parameter_output_values[request.parameter_name] = object_created
            return NodeManager.ModifiedReturnValue(object_created, modified)
        # Otherwise use set_parameter_value. This calls our converters and validators.
        # Skip before_value_set since we already called it earlier in the flow
        old_value = node._get_raw_parameter_value(request.parameter_name)
        if not self._set_whole_list_as_rows(request, node):
            node.set_parameter_value(
                request.parameter_name, object_created, initial_setup=request.initial_setup, skip_before_value_set=True
            )
        # Get the "converted" value here.
        finalized_value = node._get_raw_parameter_value(request.parameter_name)
        if old_value != finalized_value:
            modified = True
        # If any parameters were dependent on that value, we're calling this details request to emit the result to the editor.
        return NodeManager.ModifiedReturnValue(finalized_value, modified)

    def _set_whole_list_as_rows(self, request: SetParameterValueRequest, node: BaseNode) -> bool:
        """Turn a caller's whole list for an unconnected list into rows. Returns whether it did.

        Loading leaves the rows to the saved file, which sets each row next. A whole list saved for
        an unconnected list is dropped, and its items don't become rows.
        """
        if request.initial_setup or request.incoming_connection_source_node_name is not None:
            return False
        parameter = node.get_parameter_by_name(request.parameter_name)
        if parameter is None:
            return False
        return node._list_rows.set_as_rows_if_unconnected(parameter, request.value)

    # For C901 (too complex): Need to give customers explicit reasons for failure on each case.
    # For PLR0911 (too many return statements): don't want to do a ton of nested chains of success,
    # want to give clear reasoning for each failure.
    # For PLR0915 (too many statements): very little reusable code here, want to be explicit and
    # make debugger use friendly.
    @handles(GetAllNodeInfoRequest)
    def on_get_all_node_info_request(self, request: GetAllNodeInfoRequest, workflow: WorkflowRuntime) -> ResultPayload:  # noqa: C901, PLR0911
        node_name = request.node_name
        node = None

        # Get from the current context.
        if node_name is None:
            if not workflow.context.has_current_node():
                details = "Attempted to get all info for a Node from the Current Context. Failed because the Current Context is empty."
                return GetAllNodeInfoResultFailure(result_details=details)

            node = workflow.context.get_current_node()
            node_name = node.name

        # Does this node exist?
        if node is None:
            node = workflow.objects.get_as_type(node_name, BaseNode)
            if node is None:
                # Logged at DEBUG: this is usually a benign race where the GUI requests info
                # about a node that has just been deleted (e.g. during batch deletes). The
                # caller still receives a failure result and can react as needed.
                details = f"Attempted to get all info for Node named '{node_name}', but no such Node was found."
                return GetAllNodeInfoResultFailure(result_details=ResultDetails(message=details, level=logging.DEBUG))

        get_metadata_request = GetNodeMetadataRequest(node_name=node_name)
        get_metadata_result = self.on_get_node_metadata_request(get_metadata_request, workflow)
        if not get_metadata_result.succeeded():
            details = f"Attempted to get all info for Node named '{node_name}', but failed getting the metadata."
            return GetAllNodeInfoResultFailure(result_details=details)

        get_resolution_state_request = GetNodeResolutionStateRequest(node_name=node_name)
        get_resolution_state_result = self.on_get_node_resolution_state_request(get_resolution_state_request, workflow)
        if not get_resolution_state_result.succeeded():
            details = (
                f"Attempted to get all info for Node named '{node_name}', but failed getting the resolution state."
            )
            return GetAllNodeInfoResultFailure(result_details=details)

        list_connections_request = ListConnectionsForNodeRequest(node_name=node_name)
        list_connections_result = self.on_list_connections_for_node_request(list_connections_request, workflow)
        if not list_connections_result.succeeded():
            details = (
                f"Attempted to get all info for Node named '{node_name}', but failed listing all connections for it."
            )

            return GetAllNodeInfoResultFailure(result_details=details)
        # Cast everything to get the linter off our back.
        try:
            get_metadata_success = cast("GetNodeMetadataResultSuccess", get_metadata_result)
            get_resolution_state_success = cast("GetNodeResolutionStateResultSuccess", get_resolution_state_result)
            list_connections_success = cast("ListConnectionsForNodeResultSuccess", list_connections_result)
        except Exception as err:
            details = f"Attempted to get all info for Node named '{node_name}'. Failed due to error: {err}."

            return GetAllNodeInfoResultFailure(result_details=details)
        get_node_elements_request = GetNodeElementDetailsRequest(node_name=node_name)
        get_node_elements_result = self.on_get_node_element_details_request(get_node_elements_request, workflow)
        if not get_node_elements_result.succeeded():
            details = (
                f"Attempted to get all info for Node named '{node_name}', but failed getting details for elements."
            )
            return GetAllNodeInfoResultFailure(result_details=details)
        try:
            get_element_details_success = cast("GetNodeElementDetailsResultSuccess", get_node_elements_result)
        except Exception as err:
            details = f"Attempted to get all info for Node named '{node_name}'. Failed due to error: {err}."
            return GetAllNodeInfoResultFailure(result_details=details)

        # this will return the node element and the value
        element_details = get_element_details_success.element_details
        if "element_id_to_value" in element_details:
            element_id_to_value = element_details["element_id_to_value"].copy()
            del element_details["element_id_to_value"]
        else:
            element_id_to_value = {}
        details = f"Successfully got all node info for node '{node_name}'."
        result = GetAllNodeInfoResultSuccess(
            metadata=get_metadata_success.metadata,
            node_resolution_state=get_resolution_state_success.state,
            locked=node.lock,
            connections=list_connections_success,
            element_id_to_value=element_id_to_value,
            root_node_element=element_details,
            result_details=details,
        )
        return result

    @handles(GetCompatibleParametersRequest)
    def on_get_compatible_parameters_request(  # noqa: C901, PLR0911, PLR0912, PLR0915
        self, request: GetCompatibleParametersRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        node_name = request.node_name
        node = None

        if node_name is None:
            if not workflow.context.has_current_node():
                details = "Attempted to get compatible parameters for node, but no current node was found."
                return GetCompatibleParametersResultFailure(result_details=details)
            node = workflow.context.get_current_node()
            node_name = node.name

        # Vet the node
        if node is None:
            node = workflow.objects.get_as_type(node_name, BaseNode)
            if node is None:
                details = (
                    f"Attempted to get compatible parameters for node '{node_name}', but that node does not exist."
                )
                return GetCompatibleParametersResultFailure(result_details=details)

        # Vet the parameter.
        request_param = node.get_parameter_by_name(request.parameter_name)
        if request_param is None:
            details = f"Attempted to get compatible parameters for '{node_name}.{request.parameter_name}', but that no Parameter with that name could not be found."
            return GetCompatibleParametersResultFailure(result_details=details)

        # Figure out the mode we're going for, and if this parameter supports the mode.
        request_mode = ParameterMode.OUTPUT if request.is_output else ParameterMode.INPUT
        # Does this parameter support that?
        if request_mode not in request_param.allowed_modes:
            details = f"Attempted to get compatible parameters for '{node_name}.{request.parameter_name}' as '{request_mode}', but the Parameter didn't support that type of input/output."
            return GetCompatibleParametersResultFailure(result_details=details)

        # Get the parent flows.
        try:
            flow_name = workflow.nodes.parent_flow_name(node_name)
        except KeyError as err:
            details = f"Attempted to get compatible parameters for '{node_name}.{request.parameter_name}', but the node's parent flow could not be found: {err}"
            return GetCompatibleParametersResultFailure(result_details=details)

        # Iterate through all nodes in this Flow (yes, this restriction still sucks)
        list_nodes_in_flow_request = ListNodesInFlowRequest(flow_name=flow_name)
        list_nodes_in_flow_result = self.engine.flow_manager.on_list_nodes_in_flow_request(
            list_nodes_in_flow_request, workflow
        )
        if not list_nodes_in_flow_result.succeeded():
            details = f"Attempted to get compatible parameters for '{node_name}.{request.parameter_name}'. Failed due to inability to list nodes in parent flow '{flow_name}'."
            return GetCompatibleParametersResultFailure(result_details=details)

        try:
            list_nodes_in_flow_success = cast("ListNodesInFlowResultSuccess", list_nodes_in_flow_result)
        except Exception as err:
            details = f"Attempted to get compatible parameters for '{node_name}.{request.parameter_name}'. Failed due to {err}"
            return GetCompatibleParametersResultFailure(result_details=details)

        # Walk through all nodes that are NOT us to find compatible Parameters.
        valid_parameters_by_node = {}
        for test_node_name in list_nodes_in_flow_success.node_names:
            if test_node_name != request.node_name:
                # Get node by name
                try:
                    test_node = self.get_node_by_name_in(workflow, test_node_name)
                except ValueError as err:
                    details = f"Attempted to get compatible parameters for node '{node_name}', and sought to test against {test_node_name}, but that node does not exist. Error: {err}."
                    return GetCompatibleParametersResultFailure(result_details=details)

                # Get Parameters from Node
                for test_param in test_node.parameters:
                    # Are we compatible from an input/output perspective?
                    fits_mode = False
                    if request_mode == ParameterMode.INPUT:
                        fits_mode = ParameterMode.OUTPUT in test_param.allowed_modes
                    else:
                        fits_mode = ParameterMode.INPUT in test_param.allowed_modes

                    if fits_mode:
                        # Compare types for compatibility
                        types_compatible = False
                        if request_mode == ParameterMode.INPUT:
                            # See if MY inputs would accept THEIR output
                            types_compatible = request_param.is_incoming_type_allowed(test_param.output_type)
                        else:
                            # See if THEIR inputs would accept MY output
                            types_compatible = test_param.is_incoming_type_allowed(request_param.output_type)

                        if types_compatible:
                            param_and_mode = ParameterAndMode(
                                parameter_name=test_param.name, is_output=not request.is_output
                            )
                            # Add the test param to our dictionary.
                            if test_node_name in valid_parameters_by_node:
                                # Append this parameter to the list
                                compatible_list = valid_parameters_by_node[test_node_name]
                                compatible_list.append(param_and_mode)
                            else:
                                # Create new
                                compatible_list = [param_and_mode]
                                valid_parameters_by_node[test_node_name] = compatible_list

        details = f"Successfully got compatible parameters for '{node_name}.{request.parameter_name}'."
        return GetCompatibleParametersResultSuccess(
            valid_parameters_by_node=valid_parameters_by_node, result_details=details
        )

    def _cached_objects_owned_by(self, node: BaseNode) -> list[str]:
        """The cache references for objects this node owns, which are the ones it produced.

        A cached object belongs to the output parameter that produced it. A consumer holds a reference and
        borrows the object; it never owns it and is never responsible for its life. So deleting a node
        releases what that node made and nothing else, and a consumer left holding a reference to it finds
        it stale and is told to re-run the producer -- which is the same answer it already gets when the
        producer re-runs and displaces what it made.
        """
        owned: set[str] = set()
        # Its own outputs, and of those only the references it produced itself -- not a reference a
        # pass-through merely copied into its own outputs, which EndNode and the subflow boundary nodes do
        # for every parameter they carry.
        #
        # Read from the values rather than from this process's store, because the object is cached in the
        # worker that ran the node while deletion happens on the orchestrator -- so the orchestrator holds
        # no entry for it and has only the reference to go on. Snapshot: node bodies write outputs from
        # worker threads.
        for value in list(node.parameter_output_values.values()):
            owned |= node.local_objects.keys_this_node_produced(value)
        # Plus anything this process does hold for the node, which covers an in-process library and an entry
        # whose parameter was renamed or removed after it was cached.
        owned.update(
            self.engine.resource_manager.parked_keys_for(
                owner=node.local_objects.owner, source=node.local_object_source
            )
        )
        return sorted(owned)

    def get_node_by_name(self, name: str) -> BaseNode:
        """The node named `name` in the workflow the caller is bound to.

        Edge method for code not handed a workflow; engine code calls `get_node_by_name_in`.

        Raises:
            ValueError: No node of that name is in the bound workflow, or the caller is bound to none.
        """
        workflow = self.engine.current_workflow_or_none()
        if workflow is None:
            msg = f"Node '{name}' not found."
            raise ValueError(msg)
        return self.get_node_by_name_in(workflow, name)

    def get_node_by_name_in(self, workflow: WorkflowRuntime, name: str) -> BaseNode:
        """The workflow's node named `name`.

        Raises:
            ValueError: No node of that name is in the workflow.
        """
        node = workflow.objects.get_as_type(name, BaseNode)
        if node is None:
            msg = f"Node '{name}' not found."
            raise ValueError(msg)

        return node

    def get_node_parent_flow_by_name(self, node_name: str) -> str:
        """The name of the flow the bound workflow's node belongs to.

        Edge method for `VariableResolver`, which node code calls with no workflow to pass; engine code
        reads `workflow.nodes.parent_flow_name`.

        Raises:
            KeyError: No node of that name is in the bound workflow, or the caller is bound to none.
        """
        workflow = self.engine.current_workflow_or_none()
        if workflow is None:
            msg = f"Node '{node_name}' could not be found."
            raise KeyError(msg)
        return workflow.nodes.parent_flow_name(node_name)

    @handles(ResolveNodeRequest)
    async def on_resolve_from_node_request(  # noqa: PLR0911
        self, request: ResolveNodeRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        node_name = request.node_name

        if node_name is None:
            details = "No Node name was provided. Failed to resolve node."

            return ResolveNodeResultFailure(validation_exceptions=[], result_details=details)
        try:
            node = self.get_node_by_name_in(workflow, node_name)
        except ValueError as e:
            details = f'Resolve failure. "{node_name}" does not exist. {e}'

            return ResolveNodeResultFailure(validation_exceptions=[e], result_details=details)
        # try to get the flow parent of this node
        try:
            flow_name = workflow.nodes.name_to_parent_flow_name[node_name]
        except KeyError as e:
            details = f'Failed to fetch parent flow for "{node_name}": {e}'

            return ResolveNodeResultFailure(validation_exceptions=[e], result_details=details)
        try:
            flow = workflow.objects.get_as_type(flow_name, ControlFlow)
        except KeyError as e:
            details = f'Failed to fetch parent flow for "{node_name}": {e}'

            return ResolveNodeResultFailure(validation_exceptions=[e], result_details=details)

        if flow is None:
            details = f'Failed to fetch parent flow for "{node_name}"'
            return ResolveNodeResultFailure(validation_exceptions=[], result_details=details)

        flow_mgr = self.engine.flow_manager
        spec = ResolveNodeSpec(request=request, workflow=workflow, flow_name=flow.name, node_name=node.name)
        # A node run while another node's run is in progress joins that run, so the two run side by side.
        if flow_mgr.check_for_existing_running_flow_in(workflow) and workflow.flows.global_single_node_resolution:
            return await flow_mgr.join_run_in_progress(workflow, spec)
        return await flow_mgr.start_run(workflow, spec)

    async def execute_resolve_node(  # noqa: C901, PLR0911
        self, workflow: WorkflowRuntime, node: BaseNode, flow: ControlFlow, *, debug_mode: bool
    ) -> ResultPayload:
        node_name = node.name
        flow_name = flow.name
        # Check for existing running flow
        flow_mgr = self.engine.flow_manager
        if flow_mgr.check_for_existing_running_flow_in(workflow) and not workflow.flows.global_single_node_resolution:
            # Behavior should also match if the flow running is a Control Flow, and not a singular node resolution.
            errormsg = f"This workflow is already in progress. Please wait for the current control process to finish before starting {node.name} again."
            return ResolveNodeResultFailure(validation_exceptions=[RuntimeError(errormsg)], result_details=errormsg)

        # Checked before anything below unresolves the node, so a rejected request leaves it as it was.
        if flow_mgr.running_flow_is_stopping_after_failure(workflow):
            errormsg = f"Attempted to run {node.name}. Failed because a node in the current run failed, and the run is waiting for its other nodes to finish. Try again once the run ends."
            return ResolveNodeResultFailure(validation_exceptions=[RuntimeError(errormsg)], result_details=errormsg)

        # Check if the node is already in the DAG - if so, skip this resolution. It's already queued or has been resolved.
        if node.name in workflow.flows.global_dag_builder.node_to_reference:
            return ResolveNodeResultFailure(
                validation_exceptions=[],
                result_details=f"Node {node.name} is already executing. Cannot start execution.",
            )
        try:
            workflow.flows.connections.unresolve_future_nodes(node)
        except Exception as e:
            details = f'Failed to mark future nodes dirty. Unable to kick off flow from "{node_name}": {e}'
            return ResolveNodeResultFailure(validation_exceptions=[e], result_details=details)
        # Validate here.
        result = self.on_validate_node_dependencies_request(
            ValidateNodeDependenciesRequest(node_name=node_name), workflow
        )
        try:
            if result.failed():
                details = f"Failed to resolve node '{node_name}'. Flow Validation Failed"
                return StartFlowResultFailure(validation_exceptions=[], result_details=details)
            result = cast("ValidateNodeDependenciesResultSuccess", result)

            if not result.validation_succeeded:
                details = f"Failed to resolve node '{node_name}'. Flow Validation Failed."
                if len(result.exceptions) > 0:
                    for exception in result.exceptions:
                        details = f"{details}\n\t{exception}"
                return StartFlowResultFailure(validation_exceptions=result.exceptions, result_details=details)
        except Exception as e:
            details = f"Failed to resolve node '{node_name}'. Flow Validation Failed. Error: {e}"
            return StartFlowResultFailure(validation_exceptions=[e], result_details=details)
        try:
            await self.engine.flow_manager.resolve_singular_node(workflow, flow, node, debug_mode=debug_mode)
        except Exception as e:
            details = f'Failed to resolve "{node_name}".  Error: {e}'
            return ResolveNodeResultFailure(validation_exceptions=[e], result_details=details)
        details = f'Starting to resolve "{node_name}" in "{flow_name}"'
        return ResolveNodeResultSuccess(result_details=details)

    @handles(ExecuteNodeRequest)
    async def on_execute_node_request(
        self, request: ExecuteNodeRequest, workflow: WorkflowRuntime | None = None
    ) -> ResultPayload:
        """Execute a node. Orchestrator path is lookup-only; worker path is a pure RPC.

        On the orchestrator the node must already live in `workflow` (created by
        prior CreateNodeRequest). A miss is a hard failure -- we never fabricate
        a fresh node from metadata on the orchestrator, because that would mask a
        real "node dropped from the live map" bug with a stub that has no
        connections and no flow parentage.

        On the worker (is_worker=True) a copy of the node is loaded into the
        worker's own graph, from the structure and values the orchestrator sent,
        the way a saved workflow loads; it is executed and then discarded.
        Nothing persists between ExecuteNodeRequests on the worker side -- the
        orchestrator is the single source of truth for node identity and
        parameter values. A worker opens no workflow, so it is handed none: it loads
        the copy into the runtime it keeps for the orchestrator's workflow.

        If the orchestrator's lookup succeeds and the node's library is owned by
        a worker, the request is forwarded over the wire to that worker.
        """
        library_manager = self.engine.library_manager
        is_worker = library_manager.is_worker

        node = None
        if is_worker:
            library_name = (request.node_metadata or {}).get("library")
        else:
            if workflow is not None:
                node = workflow.objects.get_as_type(request.node_name, BaseNode)
            if node is None:
                return ExecuteNodeResultFailure(result_details=self._orchestrator_node_missing(request, workflow))
            library_name = node.metadata.get("library")

        # Forwarding to a worker exits the orchestrator's local code path before
        # the node runs, so strict-mode attribution belongs to the worker's
        # scope, not ours. Decide forwarding first; only open a local scope when
        # this process is actually going to execute the node. The orchestrator found
        # its node in `workflow` above.
        if node is not None and workflow is not None:
            # "This library cannot run right now" is expected and recoverable -- an evicted worker,
            # or one that never started -- and get_worker_for_library reports it by raising. Caught
            # here so it reads as the node failure it is, rather than an unhandled engine error that
            # buries a message written for an artist.
            #
            # The wait comes first: a worker is routable the moment it registers but loads its
            # library after, and forwarding into that window fails node creation over there.
            wm = self.engine.worker_manager
            in_library_worker = await self._execute_node_in_library_worker(workflow, request, node, wm, library_name)
            if in_library_worker is not None:
                return in_library_worker
            # A library's own worker comes first: that is where its dependencies are installed. Only a
            # node that would otherwise run here moves to the worker its Isolated Execution names.
            #
            # The StartFlow and EndFlow the packager adds around a packaged body stay here. They are the
            # flow's boundary and only pass values in and out.
            # The packager flags them; a Start/End node a user placed carries no flag and goes.
            isolated_scope = current_isolated_execution_scope.get()
            is_flow_boundary = bool(node.metadata.get(PACKAGED_FLOW_BOUNDARY_KEY))
            if wm is not None and isolated_scope is not None and not is_flow_boundary:
                preparation_failure = self._prepare_for_worker(node, request)
                if preparation_failure is not None:
                    return preparation_failure
                return await self._execute_node_in_isolated_execution_worker(workflow, request, wm, isolated_scope)

        async with STRICT_MODE.scoped_execution(
            kind=StrictModeScopeKind.RUNTIME_EXECUTE,
            subject=request.node_name,
            library_name=library_name,
            is_worker=is_worker,
        ) as (ctx, scope):
            if node is None:
                ctx.result = await self._run_worker_copy(request)
            else:
                ctx.result = await self._hydrate_and_run_node(node, request)
            # Worker-side correctness policy: an ExecuteNodeResultSuccess that
            # carries an ERROR-severity violation must be promoted to a
            # failure. Worker output gets shipped back to the orchestrator,
            # so a "success" that violated correctness would silently corrupt
            # downstream state. The orchestrator already has the violation
            # log; the elevated failure forces the editor to surface it.
            errors = [v for v in scope.violations if v.severity is StrictModeSeverity.ERROR]
            if is_worker and errors and isinstance(ctx.result, ExecuteNodeResultSuccess):
                rules = ", ".join(sorted({v.rule_id for v in errors}))
                ctx.result = ExecuteNodeResultFailure(
                    result_details=f"Node '{request.node_name}' violated strict-mode rule(s) [{rules}].",
                )
        return ctx.result

    def _prepare_for_worker(self, node: BaseNode, request: ExecuteNodeRequest) -> ExecuteNodeResultFailure | None:
        """Fill `request` with what a worker loads its copy of `node` from. Returns a failure or None.

        Values the request carried are set on `node` first, as they are when the node runs here, so the
        worker's copy is built from the node as it is about to run.
        """
        failure = self._apply_hydrated_values(node, node.name, hydrate_parameter_values(request.parameter_values))
        if failure is not None:
            return failure
        structure = self._serialize_node_structure(node, node.name)
        request.element_modification_commands = structure.commands
        # In the order the node declares its parameters, as a save writes them: the order values were first
        # stored can put a value ahead of the one that decides its choices.
        request.parameter_values = {
            parameter.name: node.parameter_values[parameter.name]
            for parameter in node.parameters
            if parameter.name in node.parameter_values and parameter.name not in structure.omitted_parameter_names
        }
        return None

    async def _run_worker_copy(self, request: ExecuteNodeRequest) -> ResultPayload:
        """Load a copy of the node from `request`, run it, and discard it. Worker side only.

        The copy lives in a flow of its own in the runtime this worker keeps for the orchestrator's
        workflow. Loading and discarding run in a rebuild scope, so every request either makes, its
        node's code included, is answered here and none reaches the orchestrator. Running it is
        ordinary execution, whose requests go to the orchestrator.
        """
        # Run in the orchestrator's workflow before anything resolves a path. Loading resolves paths
        # too, so this comes first.
        try:
            workflow = self.engine.context_manager.adopt_orchestrator_workflow(
                request.orchestrator_workflow_id,
                request.workflow_name,
                request.workflow_file_path,
                request.workflow_working_directory,
            )
        except ContextManager.OrchestratorWorkflowError as err:
            # The workflow could not be adopted here, so the node never ran. It is reported as this node's own failure.
            adoption_failure_tree = failure_trees.failure_tree_from_exception(request.node_name, err)
            return ExecuteNodeResultFailure(
                result_details=str(err),
                exception=err,
                error=failure_trees.render_error_details(
                    adoption_failure_tree, text=str(err), node_name=request.node_name
                ),
            ).attach_failure_tree(adoption_failure_tree)
        with self.engine.run_in_worker_workflow(workflow):
            return await self._run_worker_copy_in_workflow(workflow, request)

    async def _run_worker_copy_in_workflow(
        self, workflow: WorkflowRuntime, request: ExecuteNodeRequest
    ) -> ResultPayload:
        """Load, run and discard the copy in `workflow`, the worker runtime bound for it."""
        event_manager = self.engine.event_manager
        with event_manager.rebuild_scope(request.node_name):
            flow_name = self._create_worker_copy_flow(workflow, request.node_name)
        if isinstance(flow_name, ExecuteNodeResultFailure):
            return flow_name
        try:
            with event_manager.rebuild_scope(request.node_name):
                copy = self._load_worker_copy(workflow, request, flow_name)
            if isinstance(copy, ExecuteNodeResultFailure):
                return copy
            # Names the node on what it logs, as the orchestrator's NodeExecutor does for a node it runs itself.
            token = current_executing_node_name.set(request.node_name)
            try:
                return await self._hydrate_and_run_node(copy, request)
            finally:
                current_executing_node_name.reset(token)
        finally:
            with event_manager.rebuild_scope(request.node_name):
                self._discard_worker_copy(workflow, flow_name)

    def _create_worker_copy_flow(self, workflow: WorkflowRuntime, node_name: str) -> str | ExecuteNodeResultFailure:
        """Make a flow for one execution's copy, under the worker's own top-level flow. Returns its name."""
        if workflow.objects.get_as_type(_WORKER_COPIES_FLOW_NAME, ControlFlow) is None:
            top_result = workflow.handle_request(
                CreateFlowRequest(parent_flow_name=None, flow_name=_WORKER_COPIES_FLOW_NAME)
            )
            if not isinstance(top_result, CreateFlowResultSuccess):
                details = f"Attempted to prepare node '{node_name}' to run in this process. Failed because {top_result.result_details}"
                return ExecuteNodeResultFailure(result_details=details)
        flow_result = workflow.handle_request(
            CreateFlowRequest(
                parent_flow_name=_WORKER_COPIES_FLOW_NAME,
                flow_name=f"{_WORKER_COPIES_FLOW_NAME}_{uuid4().hex}",
            )
        )
        if not isinstance(flow_result, CreateFlowResultSuccess):
            details = f"Attempted to prepare node '{node_name}' to run in this process. Failed because {flow_result.result_details}"
            return ExecuteNodeResultFailure(result_details=details)
        return flow_result.flow_name

    def _load_worker_copy(  # noqa: PLR0911
        self, workflow: WorkflowRuntime, request: ExecuteNodeRequest, flow_name: str
    ) -> BaseNode | ExecuteNodeResultFailure:
        """Load the node `request` describes into `flow_name`, the way a saved workflow loads it.

        Created from request.node_metadata, then given request.element_modification_commands, then
        request.parameter_values, each with initial_setup.
        """
        node_name = request.node_name
        refusal = self._refuse_worker_copy_request(request)
        if refusal is not None:
            return refusal
        node_metadata = cast("NodeMetadata", request.node_metadata)
        node_type = node_metadata["node_type"]
        library_name = node_metadata.get("library")

        create_result = workflow.handle_request(
            CreateNodeRequest(
                node_type=node_type,
                specific_library_name=library_name,
                node_name=node_name,
                override_parent_flow_name=flow_name,
                metadata=dict(node_metadata),
                initial_setup=True,
                create_error_proxy_on_failure=False,
            )
        )
        if not isinstance(create_result, CreateNodeResultSuccess):
            return self._worker_copy_creation_failure(node_name, node_type, library_name, create_result)
        if create_result.node_name != node_name:
            details = (
                f"Attempted to prepare node '{node_name}' to run in this process. Failed because it was "
                f"created as '{create_result.node_name}', and requests about it name '{node_name}'."
            )
            return ExecuteNodeResultFailure(result_details=details)
        node = self.get_node_by_name_in(workflow, node_name)
        if isinstance(node, BaseNodeGroup):
            details = f"Attempted to prepare node '{node_name}' to run in this process. Failed because a node group runs where its workflow is open."
            return ExecuteNodeResultFailure(result_details=details)
        if request.local_object_source is not None:
            # Adopt the orchestrator's identity. A copy is made for every execution, so without this each
            # run would cache under a new identity and nothing would ever displace anything.
            node.local_object_source = request.local_object_source

        for command in request.element_modification_commands:
            element_result = workflow.handle_request(dataclasses.replace(command, node_name=node_name))
            if element_result.failed():
                details = f"Attempted to prepare node '{node_name}' to run in this process. Failed because {element_result.result_details}"
                return ExecuteNodeResultFailure(result_details=details)

        value_failure = self._set_worker_copy_values(workflow, node, request)
        if value_failure is not None:
            return value_failure
        return node

    @staticmethod
    def _refuse_worker_copy_request(request: ExecuteNodeRequest) -> ExecuteNodeResultFailure | None:
        """Refuse a request a worker cannot load a copy from, before anything is created."""
        node_name = request.node_name
        if not request.node_metadata:
            return ExecuteNodeResultFailure(
                result_details=f"Node '{node_name}' requires node_metadata on worker path.",
            )
        if not request.node_metadata.get("node_type"):
            return ExecuteNodeResultFailure(
                result_details=f"Node '{node_name}' node_metadata is missing 'node_type'.",
            )
        for command in request.element_modification_commands:
            if type(command) not in ALLOWED_ELEMENT_MODIFICATION_COMMAND_TYPES:
                details = (
                    f"Attempted to prepare node '{node_name}' to run in this process. Failed because its "
                    f"structure held a '{type(command).__name__}', and only parameter and group changes belong there."
                )
                return ExecuteNodeResultFailure(result_details=details)
        return None

    def _set_worker_copy_values(
        self, workflow: WorkflowRuntime, node: BaseNode, request: ExecuteNodeRequest
    ) -> ExecuteNodeResultFailure | None:
        """Set the values `request` carried on a worker's copy, as a saved workflow sets them. Returns a failure or None."""
        node_name = request.node_name
        for parameter_name, value in hydrate_parameter_values(request.parameter_values).items():
            if not self._can_receive_value(node, parameter_name, value):
                continue
            value_result = workflow.handle_request(
                SetParameterValueRequest(
                    parameter_name=parameter_name, node_name=node_name, value=value, initial_setup=True
                )
            )
            if value_result.failed():
                details = f"Attempted to set parameter '{parameter_name}' on node '{node_name}'. Failed because {value_result.result_details}"
                return ExecuteNodeResultFailure(result_details=details)
        return None

    def _worker_copy_creation_failure(
        self, node_name: str, node_type: str, library_name: str | None, result: ResultPayload
    ) -> ExecuteNodeResultFailure:
        """Explain a copy that could not be created, as plainly as this process can."""
        # In a worker, this almost always means the process could not load the one library
        # it exists to run -- most often because an execution dependency would not install.
        # The orchestrator holds that library perfectly well and is drawing its nodes on the
        # canvas, so "Library not found" sends whoever reads it hunting for a missing library
        # that is right in front of them. When this process knows better, say that instead.
        reason = self._local_library_load_failure(library_name)
        if reason is None:
            return ExecuteNodeResultFailure(
                result_details=f"Failed to create node '{node_name}' of type '{node_type}': {result.result_details}"
            )

        # The library's own account of why -- resolver output, environment paths, version
        # solving -- is for whoever maintains the library, and an artist cannot act on any of
        # it. It goes to the log, the way a model-policy failure's diagnostic does, while the
        # surfaced message stays about what happened and what still works.
        logger.error(
            "The worker for library '%s' could not load it, so node '%s' (%s) cannot run: %s (%s)",
            library_name,
            node_name,
            node_type,
            reason,
            result.result_details,
        )
        return ExecuteNodeResultFailure(
            result_details=(
                f"Attempted to run '{node_name}' ({node_type}). Failed because the separate process "
                f"that runs '{library_name}' could not start it up. Editing the node still works and "
                f"your workflow keeps it. Ask whoever maintains '{library_name}' to check its "
                f"installation; the details are in the engine log."
            )
        )

    def _discard_worker_copy(self, workflow: WorkflowRuntime, flow_name: str) -> None:
        """Remove a copy and its flow from this process's graph, without deleting the node.

        Deleting would release every cached object the node produced, and those are what the
        orchestrator's outputs refer to; it would also run the library's after_node_deleted. Only the
        bookkeeping is removed.
        """
        flow = workflow.objects.get_as_type(flow_name, ControlFlow)
        if flow is None:
            return
        for node in list(flow.nodes.values()):
            self._forget_node(workflow, node, flow)
        self.engine.flow_manager.forget_empty_flow(workflow, flow)

    def _local_library_load_failure(self, library_name: str | None) -> str | None:
        """What THIS process recorded about failing to load ``library_name``, if anything.

        Worker-only: on the orchestrator a library that failed to load has no nodes to execute
        in the first place, so there is nothing to explain here.
        """
        library_manager = self.engine.library_manager
        if not library_name or not library_manager.is_worker:
            return None
        library_info = library_manager.get_library_info_by_library_name(library_name)
        if library_info is None:
            return None
        # Whether the library LOADED, not whether it has any problem. A library can be LOADED and
        # FLAWED -- one node module of twenty failed to import, a duplicate node name -- and be
        # running everything else perfectly well. Treating that as "the process could not start"
        # would misattribute a single broken node type to the whole library. Note the state after
        # a failed dependency install is EVALUATED, not FAILURE, so this cannot test for FAILURE.
        if library_info.lifecycle_state is LibraryManager.LibraryLifecycleState.LOADED:
            return None
        return library_manager.catalog.get_collated_problems_for_library(library_name)

    async def _execute_node_in_library_worker(
        self,
        workflow: WorkflowRuntime,
        request: ExecuteNodeRequest,
        node: BaseNode,
        wm: WorkerManager,
        library_name: str | None,
    ) -> ResultPayload | None:
        """Run the node in its library's worker, here or on another engine, or None if the library has none.

        A worker on another engine also waits for a lease on that engine, and is picked only after: that
        engine may stop the worker while the lease waits, and the second wait starts it again.
        """
        library_manager = self.engine.library_manager
        lease = None
        try:
            try:
                if library_name:
                    # A worker that engine stopped starts again only once the lease holds it.
                    await wm.wait_until_executable(library_name, start_stopped=False)
                    # A worker that could not be started there leaves nothing to lease, and an engine
                    # that never answered the start would never answer the lease either. One refused for
                    # a reason that may pass, such as capacity, is leased and started again.
                    if wm.may_start_worker(library_name):
                        lease = await wm.acquire_lease(workflow, library_name, request.node_name)
                        await wm.wait_until_executable(library_name)
                worker_engine_id = (
                    library_manager.workers.get_worker_for_library(library_name) if library_name else None
                )
            except RuntimeError as err:
                return ExecuteNodeResultFailure(result_details=str(err), exception=err)
            if worker_engine_id is None:
                return None
            preparation_failure = self._prepare_for_worker(node, request)
            if preparation_failure is not None:
                return preparation_failure
            lease_id = None
            if lease is not None:
                lease_id = lease.lease_id
            return await self._execute_node_via_worker(workflow, request, wm, worker_engine_id, lease_id=lease_id)
        finally:
            wm.release_after_node(lease)

    async def _execute_node_in_isolated_execution_worker(
        self, workflow: WorkflowRuntime, request: ExecuteNodeRequest, wm: WorkerManager, scope: IsolatedExecutionScope
    ) -> ResultPayload:
        """Run the node on the worker its Isolated Execution scope names.

        The scope is set by NodeExecutor, which decided this run uses Isolated Execution, so nothing
        here infers it from where the node sits in the graph.
        """
        try:
            await wm.wait_until_executable(scope.worker_key)
        except RuntimeError as err:
            return ExecuteNodeResultFailure(result_details=str(err), exception=err)
        unavailable = wm.worker_unavailable_reason(scope.worker_key)
        if unavailable is not None:
            details = (
                f"Attempted to run '{request.node_name}' with the Isolated Execution set on '{scope.owner_name}'. "
                f"Failed because {unavailable} Reload your libraries, or restart Griptape Nodes, to start it again."
            )
            return ExecuteNodeResultFailure(result_details=details)
        worker_engine_id = wm.get_worker_for_key(scope.worker_key)
        if worker_engine_id is None:
            details = (
                f"Attempted to run '{request.node_name}' with the Isolated Execution set on '{scope.owner_name}'. "
                "Failed because the background process that runs Isolated Execution is not running. Reload your "
                "libraries, or restart Griptape Nodes, to start it again."
            )
            return ExecuteNodeResultFailure(result_details=details)
        return await self._execute_node_via_worker(workflow, request, wm, worker_engine_id)

    async def _execute_node_via_worker(
        self,
        workflow: WorkflowRuntime,
        request: ExecuteNodeRequest,
        wm: WorkerManager,
        worker_engine_id: str,
        *,
        lease_id: str | None = None,
    ) -> ResultPayload:
        """Dispatch ExecuteNodeRequest to a worker, under `lease_id` for one another engine runs, and return its result.

        The worker loads a copy of the node from the request on every call and
        discards it after aprocess returns; ExecuteNodeRequest is a pure RPC
        from the orchestrator's perspective.
        Output copy-back onto the orchestrator's live node happens in the caller
        (NodeExecutor.execute) so the write path is identical for local and
        worker routes.
        """
        unsendable = self._unencodable_value_names(request.parameter_values)
        if unsendable:
            details = (
                f"Attempted to run node '{request.node_name}' in a separate process. Failed because "
                f"its input {', '.join(unsendable)} cannot be sent there."
            )
            return ExecuteNodeResultFailure(result_details=details)
        # Assign the request_id on the payload itself so the worker handler can
        # read it from request.request_id. WorkerManager.route_to_worker will
        # re-use this id on the outer EventRequest and on its pending-future
        # registration, keeping both sides in sync. The id is what
        # cancel_worker_execution_in dispatches as CancelExecuteNodeRequest.target_request_id.
        if not request.request_id:
            request.request_id = str(uuid4())
        target_request_id = request.request_id
        # The same dict is cleared below even if the workflow closes while the node runs.
        orch_worker_requests = workflow.nodes.orch_worker_requests
        orch_worker_requests[request.node_name] = (target_request_id, worker_engine_id)
        try:
            event_request = EventRequest(request=request)
            event_request.request_id = target_request_id
            execute_raw = await wm.route_to_worker(event_request, worker_engine_id, lease_id=lease_id)
        except WorkerGoneError as err:
            # A failure, not a cancellation: the resolution machine reaps cancellations as CANCELED,
            # emitting no NodeErrorEvent and logging one unnamed line, so the node would come back
            # UNRESOLVED with nothing anywhere saying why. The reason comes from whoever retired the
            # worker, and rides on `exception` so it reaches the node-failure formatting.
            details = (
                f"Attempted to run node '{request.node_name}' in a separate process. Failed because "
                f"{err} Editing the node still works and your workflow keeps it."
            )
            return ExecuteNodeResultFailure(result_details=details, exception=err)
        finally:
            # Drop the tracking entry regardless of success, failure, or cancellation
            # so a subsequent execute on the same node doesn't see a stale record.
            orch_worker_requests.pop(request.node_name, None)
        result_type_name = execute_raw.get("result_type", "")
        result_data = execute_raw.get("result", {})
        # Route through cattrs structure (not ``**result_data`` spread) so the registered exception hook
        # rebuilds ``self.exception`` into a ``ForwardedException`` carrying the worker-side type name and
        # traceback. A bare spread would leave ``exception`` as the raw {type, message, traceback} dict,
        # breaking the worker-frame surfacing in ``format_node_failure_message``.
        if result_type_name == ExecuteNodeResultSuccess.__name__:
            return cast("ExecuteNodeResultSuccess", converters.engine.structure(result_data, ExecuteNodeResultSuccess))
        return cast("ExecuteNodeResultFailure", converters.engine.structure(result_data, ExecuteNodeResultFailure))

    async def cancel_worker_execution_in(self, workflow: WorkflowRuntime, node_name: str) -> None:
        """Dispatch CancelExecuteNodeRequest to the worker running `workflow`'s node `node_name`.

        No-op when the node is not currently routed to a worker (either because
        it runs locally or because no ExecuteNodeRequest is in flight). The
        cancel is fire-and-forget: the worker's handler runs under SkipTheLine
        and returns quickly, but the orchestrator does not await the ack --
        cooperative cancellation is signalled via task.cancel() on the
        orchestrator's own route_to_worker await, which unblocks here as soon
        as the cancel event has been put on the wire.
        """
        entry = workflow.nodes.orch_worker_requests.get(node_name)
        if entry is None:
            return
        target_request_id, worker_engine_id = entry
        wm = self.engine.worker_manager
        cancel_request = CancelExecuteNodeRequest(target_request_id=target_request_id)
        await wm.forward_event_to_worker(EventRequest(request=cancel_request), worker_engine_id=worker_engine_id)

    @staticmethod
    def _orchestrator_node_missing(request: ExecuteNodeRequest, workflow: WorkflowRuntime | None) -> str:
        """Why the orchestrator could not find the node `request` executes."""
        if workflow is None:
            return (
                f"Attempted to execute node '{request.node_name}'. Failed because the request named no "
                "workflow to find it in. Send it from the workflow the node belongs to."
            )
        return (
            f"Node '{request.node_name}' not found in ObjectManager on orchestrator. "
            "Refusing to fabricate a fresh node from metadata; the node was dropped "
            "from the live map and must be re-created via CreateNodeRequest."
        )

    @handles(CancelExecuteNodeRequest)
    async def on_cancel_execute_node_request(self, request: CancelExecuteNodeRequest) -> ResultPayload:
        """Worker-side handler: cancel an in-flight aprocess task by request_id.

        Host scope: the tasks it cancels belong to this process, whichever workflow sent them.

        Sets the node's cooperative cancellation flag (so aprocess that checks
        is_cancellation_requested can exit cleanly) and cancels the asyncio task
        running aprocess (matches parallel_resolution.cancel_all_nodes semantics
        for local execution). Returns success even when the target request is
        not in flight so the cancel path is idempotent.
        """
        entry = self._worker_inflight_aprocesses.get(request.target_request_id)
        if entry is None:
            return CancelExecuteNodeResultSuccess(
                result_details=f"No in-flight ExecuteNodeRequest for request_id '{request.target_request_id}'.",
            )
        task, node = entry
        node.request_cancellation()
        if not task.done():
            task.cancel()
        return CancelExecuteNodeResultSuccess(
            result_details=f"Cancellation delivered for request_id '{request.target_request_id}'.",
        )

    async def _hydrate_and_run_node(self, node: BaseNode, request: ExecuteNodeRequest) -> ResultPayload:
        """Apply a node's input values and execute it.

        On the orchestrator the values the request carried are set first. A worker's copy already has
        them, from being loaded (see _run_worker_copy).

        node.aprocess() runs inside node_execution_scope. On a worker that is what makes any
        handle_request call from node code forward to the orchestrator, which owns the graph the node
        asks about. Everywhere it also marks the window in which a held object must not be freed, which
        is why it is opened on the orchestrator too.
        """
        # Register this aprocess task under its request_id so
        # CancelExecuteNodeRequest can locate it. Only populated when the caller
        # supplied a request_id (set by _execute_node_via_worker on the
        # orchestrator; absent on the orchestrator-local path where the
        # resolution machine already owns the task).
        current_task = asyncio.current_task()
        tracked_request_id = request.request_id if current_task is not None else None
        if tracked_request_id and current_task is not None:
            self._worker_inflight_aprocesses[tracked_request_id] = (current_task, node)
        try:
            return await self._hydrate_and_run_node_inner(node, request)
        finally:
            if tracked_request_id:
                self._worker_inflight_aprocesses.pop(tracked_request_id, None)
            # Release hooks held back while nodes ran. A no-op while any node is still executing, which
            # parallel resolution makes routine -- the drain enforces that itself.
            dropped = self.engine.resource_manager.drain_deferred_releases()
            if dropped:
                logger.debug("Released %d held object(s) deferred while nodes were running.", dropped)

    @staticmethod
    def _resolve_cached_inputs_in_place(node: BaseNode) -> None:
        """Swap each reference in the node's input values for the object it stands for, where held here.

        So a node body reading `self.parameter_values[name]` directly gets what `get_parameter_value` would
        give it. Authors do read that dict -- hydration already materialises defaults into it for the same
        reason -- and a reference sitting there hands them something that is not their object.

        Written straight into the dict rather than through `set_parameter_value`: nothing changed as far as
        the graph is concerned, and the setter would emit a lifecycle event carrying the live object where
        the reference is what the editor should see.

        Worker-side only. In-process a node's dict already holds the object it was handed, so there is
        nothing to swap -- except a reference a library made itself through `reference_for`, and replacing
        that one would blind the save and metadata guards, which look for a reference and would find an
        object they cannot write out.
        """
        for param_name, stored in list(node.parameter_values.items()):
            resolved = node.local_objects.resolve_what_is_here(stored)
            if resolved is not stored:
                node.parameter_values[param_name] = resolved

    async def _hydrate_and_run_node_inner(self, node: BaseNode, request: ExecuteNodeRequest) -> ResultPayload:  # noqa: C901
        node_name = request.node_name
        with self.engine.event_manager.node_execution_scope():
            # A worker's copy was loaded with its values (see _load_worker_copy).
            if not self.engine.library_manager.is_worker:
                hydrated_values = hydrate_parameter_values(request.parameter_values)
                hydration_failure = self._apply_hydrated_values(node, node_name, hydrated_values)
                if hydration_failure is not None:
                    return hydration_failure
            # Materialize parameter defaults into parameter_values so that user
            # process() code reading self.parameter_values[name] directly (rather
            # than via get_parameter_value) sees the default. Newly-dropped nodes
            # never receive a SetParameterValueRequest for still-default values,
            # so without this pass those params are absent from the dict on the
            # worker-side fresh node.
            for param in node.parameters:
                if param.name in node.parameter_values:
                    continue
                # A list is read from its rows, and a stored default would hide them.
                if param.default_value is None or isinstance(param, ParameterContainer):
                    continue
                node.parameter_values[param.name] = param.default_value
            if self.engine.library_manager.is_worker:
                self._resolve_cached_inputs_in_place(node)

            # After hydration and after cached inputs have become objects again, so a check here reads
            # what `aprocess` will read. Before `aprocess`, so a node that cannot run does not half-run.
            try:
                validation_exceptions = node.validate_in_execution_environment()
            except Exception as e:
                # The check is a library's own code, and it runs where the execution dependencies are, so
                # an ImportError out of it says the same thing as a returned exception: this node cannot
                # run here. Letting it escape would report a node that declined as an engine crash.
                validation_exceptions = [e]
            if validation_exceptions:
                declined_failure_tree = failure_trees.failure_leaf_from_validation(node_name, validation_exceptions)
                return ExecuteNodeResultFailure(
                    result_details=(
                        f"Attempted to execute node '{node_name}'. It declined to run: "
                        f"{'; '.join(str(exception) for exception in validation_exceptions)}"
                    ),
                    validation_exceptions=validation_exceptions,
                    error=failure_trees.render_error_details(
                        declined_failure_tree, text=str(validation_exceptions), node_name=node_name
                    ),
                ).attach_failure_tree(declined_failure_tree)

            try:
                with aprocess_scope(request.variables, node):
                    await node.aprocess()
            except Exception as e:
                return self.execution_failure(e, node_name)
            finally:
                # The scratch marker only means anything while the run is in flight. A parameter
                # the node still holds here was never torn down, so serialization must treat it
                # as structure rather than dropping it from every later save.
                node.forget_parameters_added_during_execution()
        # Only a worker's result leaves the process. In-process this is handed straight back to
        # NodeExecutor, which copies it onto this very node, so caching here would put a reference in the
        # dict the node just wrote its object into.
        if self.engine.library_manager.is_worker:
            return self._worker_execution_result(node)
        return ExecuteNodeResultSuccess(
            parameter_output_values=dict(node.parameter_output_values),
            routing_state=node.routing_state_for_sync(),
            result_details=f"Node '{node_name}' executed successfully.",
        )

    def _worker_execution_result(self, node: BaseNode) -> ResultPayload:
        """The result a worker sends back: outputs with cached objects swapped for their keys."""
        output_values = cache_outputs_for_egress(node.parameter_output_values, node=node)
        unsendable = self._unencodable_value_names(output_values)
        if unsendable:
            library_name = node.metadata.get("library", "its library")
            details = (
                f"Attempted to send node '{node.name}' output {', '.join(unsendable)} out of "
                f"'{library_name}'s isolated process. Failed because it has no plain-data form. Give "
                f"the value a plain-data form, or declare its parameter serializable=False so the value "
                f"stays in that process and the next node receives a reference to it."
            )
            return ExecuteNodeResultFailure(result_details=details)
        set_by_run = node.values_set_by_run
        return ExecuteNodeResultSuccess(
            parameter_output_values=output_values,
            parameter_values_set_by_run=self._sendable_values_set_by_run(node, set_by_run, output_values),
            outputs_set_by_run=sorted(set_by_run.keys() & output_values.keys()),
            routing_state=node.routing_state_for_sync(),
            result_details=f"Node '{node.name}' executed successfully.",
        )

    @staticmethod
    def _sendable_values_set_by_run(
        node: BaseNode, set_by_run: dict[str, Any], output_values: dict[str, Any]
    ) -> dict[str, Any]:
        """The values the node's run set on itself that can leave the worker besides its outputs, warning of the others.

        A value that is also an output travels with the outputs. Other inputs are not cached for egress
        (see cache_outputs_for_egress), so only plain data travels.
        """
        sendable: dict[str, Any] = {}
        for name, value in set_by_run.items():
            if name in output_values:
                continue
            encoded = try_encode(value)
            if not isinstance(encoded, Unencodable):
                sendable[name] = value
                continue
            logger.warning(
                "Attempted to send the value node '%s' set on parameter '%s' while running out of %s's isolated "
                "process. Failed because %s The node keeps the value it had before the run.",
                node.name,
                name,
                node.metadata.get("library", "its library"),
                encoded.reason,
            )
        return sendable

    def execution_failure(self, exc: Exception, node_name: str) -> ExecuteNodeResultFailure:
        """Report a node whose `aprocess` raised, as a budget halt when Griptape Cloud refused its call.

        A halt found under Workflow nodes is reported in the halt's own wording, so the run stops exactly
        as a halt at the top level does. The failure stays the Workflow node's, so a Workflow node above
        adds itself to the path instead of starting a new one.
        """
        failure_tree = failure_trees.failure_tree_from_exception(node_name, exc)
        nested_halt_wording = failure_trees.budget_halt_behind_workflow_node(failure_tree)
        # A budget halt behind Workflow nodes is worded as the halt, while the failure stays the Workflow node's own.
        if nested_halt_wording is not None:
            return ExecuteNodeResultFailure(
                result_details=nested_halt_wording,
                exception=exc,
                error=failure_trees.render_error_details(failure_tree, text=str(exc), node_name=node_name),
            ).attach_failure_tree(failure_tree)
        budget_halt = self._budget_halt_for(exc, node_name)
        if budget_halt is not None:
            # The engine words the halt, so it carries no node-built details.
            return ExecuteNodeResultFailure(
                result_details=str(budget_halt),
                exception=budget_halt,
            ).attach_failure_tree(failure_trees.failure_tree_from_exception(node_name, exc, budget_halt=budget_halt))
        # The raised exception itself, so its traceback crosses the worker boundary. The details are
        # built here, where the real exception and anything it attached still exist.
        return ExecuteNodeResultFailure(
            result_details=f"Attempted to execute node '{node_name}'. Failed with error: {exc}",
            exception=exc,
            error=failure_trees.render_error_details(failure_tree, text=str(exc), node_name=node_name),
        ).attach_failure_tree(failure_tree)

    def _budget_halt_for(self, exc: Exception, node_name: str) -> BudgetExceededError | None:
        """Return the halt for a node whose call Griptape Cloud refused over budget, or None.

        Every node failure passes through here, so no node type has to catch the
        refusal itself. A halt that does not yet name a node (one a Cloud driver
        raised) is re-worded to name this one; a halt that already does is kept.
        """
        already_worded = self._named_budget_halt(exc)
        if already_worded is not None:
            return already_worded

        refusal = self._refusal_carried_by(exc)
        if refusal is None:
            return None

        logger.error("%s: %s", node_name, budget_log_line(refusal))
        halt = BudgetExceededError(describe_budget_refusal(refusal, node_name=node_name), refusal, node_name=node_name)
        # Raised from the failure rather than only built, so the halt keeps the original as its
        # cause and has a traceback of its own; without one the converter forwards no traceback
        # across the worker boundary.
        try:
            raise halt from exc
        except BudgetExceededError:
            return halt

    def _named_budget_halt(self, exc: Exception) -> BudgetExceededError | None:
        """Return the halt on this chain that already names its node, if there is one."""
        for halt in self._budget_halts_on(exc):
            if halt.node_name is not None:
                return halt
        return None

    def _refusal_carried_by(self, exc: Exception) -> BudgetRefusal | None:
        """Return the refusal behind this failure, from a halt already raised or from the HTTP error.

        A raised halt's parsed refusal is preferred, since the SDK may have closed
        the response. The host resolver is passed uncalled so the secret is read
        only for a failure that carries a response.
        """
        for halt in self._budget_halts_on(exc):
            return halt.refusal
        return refusal_from_exception(exc, cloud_host=self._cloud_host)

    def _cloud_host(self) -> str:
        """Hostname of the Griptape Cloud deployment this engine is pointed at."""
        return resolve_cloud_host(self.engine.secrets_manager)

    def _budget_halts_on(self, exc: Exception) -> Iterator[BudgetExceededError]:
        """Walk the cause chain, yielding each budget halt on it, outermost first.

        In-process only; a halt forwarded from a worker was already worded there.
        """
        seen: set[int] = set()
        current: BaseException | None = exc
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            if isinstance(current, BudgetExceededError):
                yield current
            current = current.__cause__

    @staticmethod
    def _can_receive_value(node: BaseNode, parameter_name: str, value: Any) -> bool:
        """Whether a value an ExecuteNodeRequest carried can be set on `node`, warning about any that can't.

        A value for a parameter the node doesn't have is skipped. One this process could not rebuild into
        its type is still set, since nodes that read artifact-shaped dicts can use it.
        """
        if node.get_parameter_by_name(parameter_name) is None:
            logger.warning(
                "Node '%s' received a value for parameter '%s', which it does not have. "
                "The value was left unapplied for this run.",
                node.name,
                parameter_name,
            )
            return False
        if type(value) is UndecodedValue:
            logger.warning(
                "Node '%s' received a value for parameter '%s' that this process cannot "
                "rebuild, so it arrives as plain data instead of its type. %s",
                node.name,
                parameter_name,
                value.reason,
            )
        return True

    def _apply_hydrated_values(
        self, node: BaseNode, node_name: str, parameter_values: dict[str, Any]
    ) -> ExecuteNodeResultFailure | None:
        """Set the values an ExecuteNodeRequest carried on the node about to run. Returns a failure or None.

        Set as an edit would set them, since they change the live node. A value for a parameter the node
        doesn't have is skipped with a warning.
        """
        for param_name, value in parameter_values.items():
            # Skip when the node already holds this value: setting it again would fire
            # before/after_value_set and emit a lifecycle event for no change -- observably breaking
            # nodes like LoadImage.
            current = node.parameter_values.get(param_name, _PARAM_MISSING)
            if current is value or current == value:
                continue
            if not self._can_receive_value(node, param_name, value):
                continue
            parameter = cast("Parameter", node.get_parameter_by_name(param_name))
            try:
                if not node._list_rows.set_as_rows_if_unconnected(parameter, value):
                    node.set_parameter_value(param_name, value)
            except Exception as e:
                return ExecuteNodeResultFailure(
                    result_details=f"Attempted to set parameter '{param_name}' on node '{node_name}'. Failed with error: {e}",
                    exception=e,
                )
        return None

    @staticmethod
    def _unencodable_value_names(values: dict[str, Any]) -> list[str]:
        """Name each value that has no plain-data form, with the reason."""
        names = []
        for name, value in values.items():
            encoded = try_encode(value)
            if isinstance(encoded, Unencodable):
                names.append(f"'{name}' ({encoded.reason})")
        return names

    @handles(ValidateNodeDependenciesRequest)
    def on_validate_node_dependencies_request(
        self, request: ValidateNodeDependenciesRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        node_name = request.node_name
        node = workflow.objects.get_as_type(node_name, BaseNode)
        if node is None:
            details = f'Failed to validate node dependencies. Node with "{node_name}" does not exist.'
            return ValidateNodeDependenciesResultFailure(result_details=details)
        try:
            flow_name = workflow.nodes.parent_flow_name(node_name)
        except Exception as e:
            details = f'Failed to validate node dependencies. Node with "{node_name}" has no parent flow. Error: {e}'
            return ValidateNodeDependenciesResultFailure(result_details=details)
        flow = workflow.objects.get_as_type(flow_name, ControlFlow)
        if not flow:
            details = f'Failed to validate node dependencies. Flow with "{flow_name}" does not exist.'
            return ValidateNodeDependenciesResultFailure(result_details=details)
        # Gets all dependent nodes
        nodes = self.engine.flow_manager.get_node_dependencies_in(workflow, node)
        all_exceptions = []
        for dependent_node in nodes:
            exceptions = dependent_node.validate_before_workflow_run()
            if exceptions:
                all_exceptions = all_exceptions + exceptions

        all_exceptions = all_exceptions + self.engine.flow_manager.run_library_flow_validation_hooks(flow, nodes)
        return ValidateNodeDependenciesResultSuccess(
            validation_succeeded=(len(all_exceptions) == 0),
            exceptions=all_exceptions,
            result_details=f"Successfully validated dependencies for node '{node_name}'. Found {len(all_exceptions)} validation issues.",
        )

    def _serialize_group_with_children(
        self,
        workflow: WorkflowRuntime,
        group_node: BaseNodeGroup,
        unique_uuid_to_values: dict,
        serialized_parameter_value_tracker: SerializedParameterValueTracker,
        *,
        serialize_all_parameter_values: bool = False,
    ) -> SerializedGroupResult:
        """Serialize a group node and its children for copy/paste operations.

        This method handles the special case of group nodes by serializing the group first,
        then each child with the group's UUID embedded in its metadata. This ordering ensures
        that during deserialization the group exists before its children are created, allowing
        each child's CreateNodeResultSuccess to include parent_group_name.

        Args:
            workflow: The workflow the group is in
            group_node: The group node to serialize
            unique_uuid_to_values: Shared pool of encoded parameter values, keyed by content
            serialized_parameter_value_tracker: Remembers how each value was saved
            serialize_all_parameter_values: If True, capture every parameter value on the group and
                on each child, not just the ones the ordinary save condition would record

        Returns:
            SerializedGroupResult containing the group command, child commands, and child UUIDs
        """
        group_name = group_node.name
        child_commands = []
        child_parameter_commands = {}
        child_uuids = []

        # Serialize the group node first so its UUID is known before children are serialized
        group_result = self.on_serialize_node_to_commands(
            SerializeNodeToCommandsRequest(
                node_name=group_name,
                unique_parameter_uuid_to_values=unique_uuid_to_values,
                serialized_parameter_value_tracker=serialized_parameter_value_tracker,
                serialize_all_parameter_values=serialize_all_parameter_values,
            ),
            workflow,
        )

        if not isinstance(group_result, SerializeNodeToCommandsResultSuccess):
            msg = f"Failed to serialize children and group node '{group_name}'"
            raise RuntimeError(msg)  # noqa: TRY004 Type Error doesn't make sense here, this is a runtime error.

        group_command = group_result.serialized_node_commands
        group_uuid = group_command.node_uuid

        # Clear node_names_to_add from the group's create command — children are assigned
        # to the group via _parent_group_uuid/parent_group_name during deserialization.
        # Leaving node_names_to_add set would cause on_create_node_request to call
        # add_nodes_to_group on the *original* child names, moving original nodes into
        # the new group instead of (or alongside) the newly created children.
        group_command.create_node_command.node_names_to_add = None

        # Serialize each child, embedding the group's UUID so deserialization can assign parentage
        for child_name in group_node.nodes:
            child_result = self.on_serialize_node_to_commands(
                SerializeNodeToCommandsRequest(
                    node_name=child_name,
                    unique_parameter_uuid_to_values=unique_uuid_to_values,
                    serialized_parameter_value_tracker=serialized_parameter_value_tracker,
                    serialize_all_parameter_values=serialize_all_parameter_values,
                ),
                workflow,
            )

            if not isinstance(child_result, SerializeNodeToCommandsResultSuccess):
                msg = f"Failed to serialize child node '{child_name}'"
                raise RuntimeError(msg)  # noqa: TRY004 Type Error doesn't make sense here, this is a runtime error.

            child_cmd = child_result.serialized_node_commands

            # Embed parent group UUID in child metadata for deserialization remapping
            if child_cmd.create_node_command.metadata is None:
                child_cmd.create_node_command.metadata = {}
            child_cmd.create_node_command.metadata["_parent_group_uuid"] = group_uuid

            child_commands.append(child_cmd)
            child_parameter_commands[child_cmd.node_uuid] = child_result.set_parameter_value_commands
            child_uuids.append(child_cmd.node_uuid)

        return SerializedGroupResult(
            group_command=group_command,
            group_parameter_commands=group_result.set_parameter_value_commands,
            child_commands=child_commands,
            child_parameter_commands=child_parameter_commands,
            child_uuids=child_uuids,
        )

    @handles(SerializeNodeToCommandsRequest)
    def on_serialize_node_to_commands(  # noqa: C901, PLR0912, PLR0915
        self, request: SerializeNodeToCommandsRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        node_name = request.node_name
        node = None

        if node_name is None:
            if not workflow.context.has_current_node():
                details = "Attempted to serialize a Node to commands from the Current Context. Failed because the Current Context is empty."
                return SerializeNodeToCommandsResultFailure(result_details=details)
            node = workflow.context.get_current_node()
            node_name = node.name

        # Does this node exist?
        if node is None:
            node = workflow.objects.get_as_type(node_name, BaseNode)
            if node is None:
                details = f"Attempted to serialize Node '{node_name}' to commands. Failed because no Node with that name could be found."
                return SerializeNodeToCommandsResultFailure(result_details=details)

        # This is our current dude.
        with workflow.context.node(node):
            # Get the library and version details for all nodes.
            # A node's owning library is normally injected into metadata by
            # LibraryRegistry.create_node, but proxy/placeholder nodes can be created
            # without it when that path fails. Fall back to the proxy's recorded
            # original library, and tolerate a missing key rather than crashing the
            # entire save.
            library_used = node.metadata.get("library")
            if library_used is None and isinstance(node, ErrorProxyNode):
                library_used = node.original_library_name
            if library_used is None:
                # No owning library could be determined. Use an empty name so the
                # metadata lookup below fails cleanly instead of crashing the save.
                library_used = ""
            # For SubflowNodeGroup, also check if execution environment uses a special library
            execution_env_library_details = None
            if isinstance(node, SubflowNodeGroup):
                execution_env = node.get_parameter_value(node.execution_environment.name)
                if execution_env not in (LOCAL_EXECUTION, ISOLATED_EXECUTION):
                    # Get library details for the execution environment library
                    exec_env_metadata_request = GetLibraryMetadataRequest(library=execution_env)
                    exec_env_metadata_result = self.engine.library_manager.catalog.get_library_metadata_request(
                        exec_env_metadata_request
                    )
                    if isinstance(exec_env_metadata_result, GetLibraryMetadataResultSuccess):
                        exec_env_library_version = exec_env_metadata_result.metadata.library_version
                        execution_env_library_details = LibraryNameAndVersion(
                            library_name=execution_env, library_version=exec_env_library_version
                        )
            # Get the library metadata so we can get the version.
            library_metadata_request = GetLibraryMetadataRequest(library=library_used)
            # Call LibraryManager directly to avoid error toasts when library is unavailable (expected for ErrorProxyNode)
            # Per https://github.com/griptape-ai/griptape-nodes-engine/issues/1940
            library_metadata_result = self.engine.library_manager.catalog.get_library_metadata_request(
                library_metadata_request
            )

            if not isinstance(library_metadata_result, GetLibraryMetadataResultSuccess):
                if isinstance(node, ErrorProxyNode):
                    # For ErrorProxyNode, use descriptive message when original library unavailable
                    library_version = "<version unavailable; workflow was saved when library was unable to be loaded>"
                    library_details = LibraryNameAndVersion(library_name=library_used, library_version=library_version)
                    details = f"Serializing Node '{node_name}' (original type: {node.original_node_type}) with unavailable library '{library_used}'. Saving as ErrorProxy with placeholder version. Fix the missing library and reload the workflow to restore the original node."
                    logger.warning(details)
                else:
                    # For regular nodes, this is still an error
                    details = f"Attempted to serialize Node '{node_name}' to commands. Failed to get metadata for library '{library_used}'."
                    return SerializeNodeToCommandsResultFailure(result_details=details)
            else:
                library_version = library_metadata_result.metadata.library_version
                library_details = LibraryNameAndVersion(library_name=library_used, library_version=library_version)

            # Handle BaseNodeGroup specially - serialize like normal nodes but preserve node group behavior
            if isinstance(node, BaseNodeGroup):
                if library_details is None:
                    details = f"Attempted to serialize Node '{node_name}' to commands. Library details missing."
                    return SerializeNodeToCommandsResultFailure(result_details=details)

                # Remove node_names_in_group from metadata - it's redundant and will be regenerated
                metadata_copy = copy.deepcopy(node.metadata)
                metadata_copy.pop("node_names_in_group", None)

                # Remove subflow_name for copy/paste operations (so pasted groups create fresh subflows)
                # Keep it for workflow file generation (so it can be extracted and used as a variable reference)
                if not request.include_existing_subflow_in_group:
                    metadata_copy.pop("subflow_name", None)

                # Note: Child serialization is handled in _serialize_group_with_children()
                # which is called from on_serialize_selected_nodes_to_commands()
                # This method just serializes the group node itself
                # Serialize like a normal node but add node group specific fields
                create_node_request = CreateNodeRequest(
                    node_type=node.__class__.__name__,
                    specific_library_name=library_details.library_name,
                    node_name=node_name,
                    node_names_to_add=list(node.nodes),
                    metadata=metadata_copy,
                )
            else:
                if library_details is None:
                    details = f"Attempted to serialize Node '{node_name}' to commands. Library details missing."
                    return SerializeNodeToCommandsResultFailure(result_details=details)

                # Handle ErrorProxyNode serialization - serialize as original node type
                if isinstance(node, ErrorProxyNode):
                    serialized_node_type = node.original_node_type
                    serialized_library_name = node.original_library_name
                else:
                    serialized_node_type = node.__class__.__name__
                    serialized_library_name = library_details.library_name

                # Get the creation details for regular nodes
                metadata_copy = copy.deepcopy(node.metadata)
                # A node resolved only by a locked pass-through never ran, so it reloads unresolved.
                if not request.include_run_results or node.resolved_while_locked:
                    resolution = NodeResolutionState.UNRESOLVED.value
                else:
                    resolution = node.state.value
                # Per live node, never per serialized form -- see the group branch above.
                create_node_request = CreateNodeRequest(
                    node_type=serialized_node_type,
                    node_name=node_name,
                    specific_library_name=serialized_library_name,
                    metadata=metadata_copy,
                    resolution=resolution,
                    initial_setup=True,
                )

            structure = self._serialize_node_structure(node, node_name)
            element_modification_commands = structure.commands
            omitted_parameter_names = structure.omitted_parameter_names

            # Now assignment of values to all of the parameters.
            set_value_commands = []

            # ErrorProxyNode uses normal parameter serialization now since we create real parameters
            # Only AlterParameterDetailsRequest commands are recorded and replayed
            # Normal node - use current parameter values
            for parameter in node.parameters:
                # No parameter to receive the value: it was left out of the commands above.
                if parameter.name in omitted_parameter_names:
                    continue
                # SetParameterValueRequest event
                set_param_value_requests = NodeManager.handle_parameter_value_saving(
                    parameter=parameter,
                    node=node,
                    unique_parameter_uuid_to_values=request.unique_parameter_uuid_to_values,
                    serialized_parameter_value_tracker=request.serialized_parameter_value_tracker,
                    create_node_request=create_node_request,
                    serialize_all_parameter_values=request.serialize_all_parameter_values,
                    include_run_results=request.include_run_results,
                )
                if set_param_value_requests is not None:
                    set_value_commands.extend(set_param_value_requests)

        # now check if locked
        if node.lock:
            lock_command = SetLockNodeStateRequest(node_name=None, lock=True)
        else:
            lock_command = None

        # Collect node dependencies
        node_dependencies = node.get_node_dependencies()
        if node_dependencies is None:
            # Ensure we always have a NodeDependencies object, even if empty
            node_dependencies = NodeDependencies()

        # Add the library dependency to the node dependencies (if applicable)
        if library_details is not None:
            node_dependencies.libraries.add(library_details)

        # For SubflowNodeGroup, also add execution environment library dependency if present
        if execution_env_library_details is not None:
            node_dependencies.libraries.add(execution_env_library_details)

        # Hooray
        serialized_node_commands = SerializedNodeCommands(
            create_node_command=create_node_request,
            element_modification_commands=element_modification_commands,
            node_dependencies=node_dependencies,
            lock_node_command=lock_command,
            is_node_group=isinstance(node, SubflowNodeGroup),
            node_uuid=SerializedNodeCommands.NodeUUID(node_name),
        )
        details = f"Successfully serialized node '{node_name}' into commands."
        result = SerializeNodeToCommandsResultSuccess(
            serialized_node_commands=serialized_node_commands,  # How to serialize this node
            set_parameter_value_commands=set_value_commands,  # The commands to serialize it with
            result_details=details,
        )
        return result

    def _serialize_node_structure(self, node: BaseNode, node_name: str) -> _NodeStructureCommands:  # noqa: C901, PLR0912, PLR0915
        """The commands that rebuild ``node``'s groups and parameters on a copy built from its class.

        A saved workflow replays them after creating the node, and a worker applies them to the copy it
        runs, so both rebuild the same shape.
        """
        # We're going to compare this node instance vs. a canonical one.
        # For ErrorProxyNode, we can't create a reference node, so skip comparison.
        if isinstance(node, ErrorProxyNode):
            reference_node = None
        else:
            reference_node = self._reference_node_for(node)

        # Now creation or alteration of all of the elements.
        element_modification_commands = []

        # Parameters left out of the commands below, so their values must be left out too.
        omitted_parameter_names: set[str] = set()

        # Groups and parameters replay in the order they are added, so walking the tree in order
        # gives the copy the same order as an artist who built these elements in that sequence.
        # A group comes before the elements inside it, so each has its parent when it is added.
        all_groups = node.root_ui_element.find_elements_by_type(ParameterGroup)
        for element in NodeManager._groups_and_parameters_in_order(node.root_ui_element):
            if isinstance(element, ParameterGroup):
                if element.user_defined:
                    add_group_request = AddParameterGroupToNodeRequest(
                        node_name=node_name,
                        group_name=element.name,
                        parent_element_name=element.parent_group_name,
                        ui_options=element.ui_options or {},
                        is_user_defined=True,
                        initial_setup=True,
                    )
                    element_modification_commands.append(add_group_request)
                continue
            parameter = element
            # Create the parameter, or alter it on the existing node
            if parameter.user_defined:
                # Always serialize user-defined parameters regardless of node type
                param_dict = parameter.save_dict()
                param_dict["traits"] = self._stabilize_trait_modules(param_dict["traits"])
                add_param_request = AddParameterToNodeRequest.create(**param_dict, initial_setup=True)
                element_modification_commands.append(add_param_request)
            elif isinstance(node, ErrorProxyNode):
                # For ErrorProxyNode, replay all recorded initialization requests for this parameter
                recorded_requests = node.get_recorded_initialization_requests()
                matching_requests = [
                    recorded_request
                    for recorded_request in recorded_requests
                    if (
                        hasattr(recorded_request, "parameter_name")
                        and getattr(recorded_request, "parameter_name", None) == parameter.name
                    )
                ]
                element_modification_commands.extend(matching_requests)
            elif reference_node is None:
                # Normal node with no reference - treat all parameters as needing serialization
                param_dict = parameter.save_dict()
                param_dict["traits"] = self._stabilize_trait_modules(param_dict["traits"])
                add_param_request = AddParameterToNodeRequest.create(**param_dict, initial_setup=True)
                element_modification_commands.append(add_param_request)
            elif (
                parameter.name in node.parameters_added_during_execution
                and reference_node.get_parameter_by_name(parameter.name) is None
            ):
                # Scratch state the run owns and tears down, so the copy should not have it at
                # all. An alter would find no element on the recreated node and fail the whole
                # deserialize, and an add would leave the artist a phantom property.
                omitted_parameter_names.add(parameter.name)
            elif (
                parameter.name in node.parameters_added_after_construction
                and reference_node.get_parameter_by_name(parameter.name) is None
            ):
                # Added outside ``__init__`` but meant to last — typically built from a value
                # hook as an input arrived. The recreated node has no such parameter when the
                # element commands replay, and the value replay will not rebuild it either
                # because ``initial_setup`` suppresses the hooks, so recreate it outright.
                #
                # Reference absence cannot pick these out on its own: the reference's metadata is
                # narrowed to library and node_type, so it also lacks parameters ``__init__``
                # derives from any other metadata key, and adding those would collide with the
                # copy's own and land as ``<name>_1``.
                param_dict = parameter.to_dict()
                param_dict["initial_setup"] = True
                add_param_request = AddParameterToNodeRequest.create(**param_dict)
                element_modification_commands.append(add_param_request)
            else:
                # Normal node - compare against reference node
                diff = NodeManager._manage_alter_details(parameter, reference_node)
                relevant = False
                for key in diff:
                    if key in AlterParameterDetailsRequest.relevant_parameters():
                        relevant = True
                        break
                if relevant:
                    diff["parameter_name"] = parameter.name
                    diff["initial_setup"] = True
                    if "traits" in diff:
                        diff["traits"] = self._stabilize_trait_modules(diff["traits"])
                    alter_param_request = AlterParameterDetailsRequest.create(**diff)
                    element_modification_commands.append(alter_param_request)

        # Check for ParameterGroup alterations (ui_options changes like collapsed state)
        if reference_node is not None and not isinstance(node, ErrorProxyNode):
            # Compare ALL groups against the reference node (not just user-defined)
            # This matches the pattern used for parameter alterations
            for group in all_groups:
                diff = NodeManager._manage_alter_group_details(group, reference_node)
                relevant = False
                for key in diff:
                    if key in AlterParameterGroupDetailsRequest.relevant_parameters():
                        relevant = True
                        break
                if relevant:
                    diff["group_name"] = group.name
                    diff["initial_setup"] = True
                    if "traits" in diff:
                        diff["traits"] = self._stabilize_trait_modules(diff["traits"])
                    alter_group_request = AlterParameterGroupDetailsRequest(**diff)
                    element_modification_commands.append(alter_group_request)

        element_modification_commands = [
            NodeManager._with_encodable_default(command, node_name) for command in element_modification_commands
        ]
        return _NodeStructureCommands(
            commands=element_modification_commands, omitted_parameter_names=omitted_parameter_names
        )

    @staticmethod
    def _built_in_element_after(
        container: BaseNodeElement, element: BaseNodeElement, position: int
    ) -> BaseNodeElement | None:
        """The first element built in to the node that would come after ``element`` placed at ``position``."""
        others = [child for child in container.children if child is not element]
        for other in others[position:]:
            if not getattr(other, "user_defined", False):
                return other
        return None

    @staticmethod
    def _groups_and_parameters_in_order(container: BaseNodeElement) -> list[ParameterGroup | Parameter]:
        """Every group and parameter under ``container``, each group ahead of what it holds."""
        found: list[ParameterGroup | Parameter] = []
        for child in container.children:
            if isinstance(child, (ParameterGroup, Parameter)):
                found.append(child)
            found.extend(NodeManager._groups_and_parameters_in_order(child))
        return found

    def check_response(self, response: object, class_to_check: type, attribute_to_retrieve: Any) -> Any:
        """Helper function for remake_duplicates to check whether response is of a particular type before getting an attribute.

        Args:
            response (object): The response object to retrieve the attribute from.
            class_to_check (type): The class the response needs to be part of in order to retrieve the attribute.
            attribute_to_retrieve (Any): The attribute the function will retrieve if it matches the type.

        Returns:
            attribute (Any): The attribute retrieved by the function, none if no attributes are retrieved.
        """
        attribute = None
        if isinstance(response, class_to_check):
            attribute = getattr(response, attribute_to_retrieve)
        return attribute

    def parameter_type(self, workflow: WorkflowRuntime, source_parameter_name: str, source_node_name: str) -> str:
        """Helper function to get type of a parameter in remake_duplicates.

        Args:
            workflow (WorkflowRuntime): The workflow the node is in.
            source_parameter_name (str): The name of the parameter to get info from.
            source_node_name (str): The name of the node the parameter is part of.

        Returns:
            The type of the parameter is returned, or None if the request fails.

        """
        connection_info_request = GetParameterDetailsRequest(source_parameter_name, source_node_name)
        connection_info_response = workflow.handle_request(connection_info_request)
        # only get value if it succeeds
        connection_type = NodeManager.check_response(
            self, connection_info_response, GetParameterDetailsResultSuccess, "type"
        )
        return connection_type

    def remake_connections(
        self, workflow: WorkflowRuntime, old_node_names: list[str], new_node_names: list[str]
    ) -> None:
        """Remakes the incoming data connections and outgoing control connections.

        for a list of new_node_names, using the connections from the corresponding old_node_names.

        Args:
            workflow (WorkflowRuntime): The workflow the nodes are in.
            old_node_names (list[str]): The old node names the connections are taken from.
            new_node_names (list[str]): The new node names the duplicate connections will be added to.

        Returns:
            None

        """
        # Since it is a duplicate, it makes sense to remake all the old incoming connections the original had
        for old_node_name, new_node_name in zip(old_node_names, new_node_names, strict=True):
            # List the old incoming connections (excluding internal node group connections)
            list_connections_for_node_request = ListConnectionsForNodeRequest(
                node_name=old_node_name, include_internal=False
            )
            list_connections_for_node_response = workflow.handle_request(list_connections_for_node_request)

            # Only get incoming/outgoing connections if it returns the proper type
            incoming_connections = NodeManager.check_response(
                self, list_connections_for_node_response, ListConnectionsForNodeResultSuccess, "incoming_connections"
            )
            outgoing_connections = NodeManager.check_response(
                self, list_connections_for_node_response, ListConnectionsForNodeResultSuccess, "outgoing_connections"
            )

            # Check if none to prevent an error in the for loops
            if incoming_connections is None:
                incoming_connections = []
            if outgoing_connections is None:
                outgoing_connections = []

            # If there are any incoming connections, loop over them
            for incoming_connection in incoming_connections:
                # Define some variables to reduce verbosity
                source_parameter_name = incoming_connection.source_parameter_name
                source_node_name = incoming_connection.source_node_name
                target_parameter_name = incoming_connection.target_parameter_name

                # Don't remake connections that are between selected duplicated nodes
                if source_node_name in old_node_names:
                    continue

                # Get info about parameter
                connection_type = NodeManager.parameter_type(self, workflow, source_parameter_name, source_node_name)

                # Skip control connections when it's incoming
                if connection_type != ParameterTypeBuiltin.CONTROL_TYPE:
                    create_old_incoming_connections_request = CreateConnectionRequest(
                        source_node_name=source_node_name,
                        source_parameter_name=source_parameter_name,
                        target_node_name=new_node_name,
                        target_parameter_name=target_parameter_name,
                    )
                    workflow.handle_request(create_old_incoming_connections_request)

            # If there are any outgoing connections, loop over them
            for outgoing_connection in outgoing_connections:
                # Define some variables to reduce verbosity
                source_parameter_name = outgoing_connection.source_parameter_name
                target_node_name = outgoing_connection.target_node_name
                target_parameter_name = outgoing_connection.target_parameter_name

                # Don't remake connections that are between selected duplicated nodes
                if target_node_name in old_node_names:
                    continue

                # Get info about parameter
                connection_type = NodeManager.parameter_type(self, workflow, source_parameter_name, new_node_name)

                # Only remake control connections when its outgoing
                if connection_type == ParameterTypeBuiltin.CONTROL_TYPE:
                    create_old_outgoing_connections_request = CreateConnectionRequest(
                        source_node_name=new_node_name,
                        source_parameter_name=outgoing_connection.source_parameter_name,
                        target_node_name=target_node_name,
                        target_parameter_name=outgoing_connection.target_parameter_name,
                    )
                    workflow.handle_request(create_old_outgoing_connections_request)

    @handles(DeserializeNodeFromCommandsRequest)
    def on_deserialize_node_from_commands(
        self, request: DeserializeNodeFromCommandsRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        # Issue the creation command first.
        create_node_request = request.serialized_node_commands.create_node_command
        create_node_result = workflow.handle_request(create_node_request)
        if not isinstance(create_node_result, CreateNodeResultSuccess):
            req_node_name = create_node_request.node_name
            details = f"Attempted to deserialize a serialized set of Node Creation commands. Failed to create node '{req_node_name}'."
            return DeserializeNodeFromCommandsResultFailure(result_details=details)

        # Adopt the newly-created node as our current context.
        node_name = create_node_result.node_name
        node = workflow.objects.get_as_type(node_name, BaseNode)
        if node is None:
            details = f"Attempted to deserialize a serialized set of Node Creation commands. Failed to get node '{node_name}'."
            return DeserializeNodeFromCommandsResultFailure(result_details=details)
        with workflow.context.node(node):
            for element_command in request.serialized_node_commands.element_modification_commands:
                # TODO: https://github.com/griptape-ai/griptape-nodes-engine/issues/4862
                # This isinstance allowlist must be updated by hand for every new
                # element-modification request type that carries a node_name. Any type
                # not listed here silently keeps pointing at the original node. Consider
                # retargeting any element command that exposes a node_name attribute instead.
                if isinstance(
                    element_command,
                    (
                        AlterParameterDetailsRequest,
                        AddParameterToNodeRequest,
                        AddParameterGroupToNodeRequest,
                        AlterParameterGroupDetailsRequest,
                    ),
                ):
                    element_command.node_name = node_name
                element_result = workflow.handle_request(element_command)
                if element_result.failed():
                    details = f"Attempted to deserialize a serialized set of Node Creation commands. Failed to execute an element command for node '{node_name}'."
                    self._cleanup_node_on_failed_deserialization(workflow, node_name)
                    return DeserializeNodeFromCommandsResultFailure(result_details=details)
        details = f"Successfully deserialized a serialized set of Node Creation commands for node '{node_name}'."
        return DeserializeNodeFromCommandsResultSuccess(node_name=node_name, result_details=details)

    @handles(SerializeSelectedNodesToCommandsRequest)
    def on_serialize_selected_nodes_to_commands(
        self, request: SerializeSelectedNodesToCommandsRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        with self.sharing_reference_nodes():
            return self._serialize_selected_nodes_to_commands(request, workflow)

    def _serialize_selected_nodes_to_commands(  # noqa: C901, PLR0912, PLR0915
        self, request: SerializeSelectedNodesToCommandsRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        """This will take the selected nodes in the Object manager and serialize them into commands."""
        # These have already been sorted by the time they were selected.
        nodes_to_serialize = request.nodes_to_serialize
        # This is node_uuid to the serialization command.
        node_commands = {}
        # Node Name to UUID
        node_name_to_uuid = {}
        connections_to_serialize = []
        # This is also node_uuid to the parameter serialization command.
        parameter_commands = {}
        # This is node_uuid to lock commands.
        lock_commands = {}
        # I need to store node names and parameter names to UUID
        unique_uuid_to_values = {}
        # And track how values map into that map.
        serialized_parameter_value_tracker = SerializedParameterValueTracker()
        selected_node_names = [values[0] for values in nodes_to_serialize]
        # Track explicitly selected names (for group children deduplication)
        explicitly_selected = set(selected_node_names)
        # Track all selected nodes (explicit + implicit children) for connection filtering
        all_selected_for_connections = set(selected_node_names)
        # Separate lists for ordering: children must come before parents
        child_node_commands_list = []

        for node_name, _ in nodes_to_serialize:
            # Check if this is a group node that needs special handling
            node = workflow.objects.get_as_type(node_name, BaseNode)
            if node is None:
                details = f"Attempted to serialize a selection of Nodes. Failed to get node '{node_name}'."
                return SerializeSelectedNodesToCommandsResultFailure(result_details=details)
            # A workflow holds one Configuration node per publish target, created by publishing, so
            # a copy makes a second one. Warn and let it through rather than refuse the whole
            # selection: refusing breaks select-all copy and Duplicate on every workflow that's
            # been published, and `_find_configuration_node` already tolerates a second node for
            # the same target by warning and using the first, so a stray duplicate is harmless.
            if isinstance(node, ConfigurationNode):
                logger.warning(
                    "Copying node '%s', which holds publish settings. The copy won't be used for "
                    "publishing; the original node stays the one the next publish reads from and writes to.",
                    node_name,
                )

            if isinstance(node, BaseNodeGroup):
                # Use special method to handle group + children
                group_result = self._serialize_group_with_children(
                    workflow,
                    group_node=node,
                    unique_uuid_to_values=unique_uuid_to_values,
                    serialized_parameter_value_tracker=serialized_parameter_value_tracker,
                )

                if group_result.group_command is None:
                    details = f"Attempted to serialize a selection of Nodes. Failed to serialize group '{node_name}'."
                    return SerializeSelectedNodesToCommandsResultFailure(result_details=details)

                # Process the group node command
                node_commands[node_name] = group_result.group_command
                node_name_to_uuid[node_name] = group_result.group_command.node_uuid
                parameter_commands[group_result.group_command.node_uuid] = group_result.group_parameter_commands
                lock_commands[group_result.group_command.node_uuid] = group_result.group_command.lock_node_command

                # Process each child node command and add to tracking structures
                for child_command in group_result.child_commands:
                    child_name = child_command.create_node_command.node_name
                    if not child_name:
                        details = f"Attempted to serialize group node '{node.name}'. Failed because child node command has no name."
                        return SerializeSelectedNodesToCommandsResultFailure(result_details=details)
                    if child_name in explicitly_selected and child_name in node_commands:
                        # We need to remove the explicitly selected name from the commands that already exist
                        node_commands.pop(child_name)
                        duplicated_node_uuid = node_name_to_uuid.pop(child_name)
                        parameter_commands.pop(duplicated_node_uuid)
                        lock_commands.pop(duplicated_node_uuid)
                    # Now we'll re-add everything else
                    child_node_commands_list.append(child_command)
                    node_name_to_uuid[child_name] = child_command.node_uuid
                    parameter_commands[child_command.node_uuid] = group_result.child_parameter_commands[
                        child_command.node_uuid
                    ]
                    lock_commands[child_command.node_uuid] = child_command.lock_node_command
                    # Add to connection filtering set
                    all_selected_for_connections.add(child_name)
                    # We need to somehow get connections here.

            else:
                # Not a group, regular node.
                # Check to make sure it hasn't been child serialized
                if node_name in node_name_to_uuid:
                    # We've already serialized this node as a child.
                    continue
                # Regular node - serialize normally
                result = self.on_serialize_node_to_commands(
                    SerializeNodeToCommandsRequest(
                        node_name=node_name,
                        unique_parameter_uuid_to_values=unique_uuid_to_values,
                        serialized_parameter_value_tracker=serialized_parameter_value_tracker,
                    ),
                    workflow,
                )
                if not isinstance(result, SerializeNodeToCommandsResultSuccess):
                    details = f"Attempted to serialize a selection of Nodes. Failed to serialize {node_name}."
                    return SerializeSelectedNodesToCommandsResultFailure(result_details=details)
                node_commands[node_name] = result.serialized_node_commands
                node_name_to_uuid[node_name] = result.serialized_node_commands.node_uuid
                parameter_commands[result.serialized_node_commands.node_uuid] = result.set_parameter_value_commands
                lock_commands[result.serialized_node_commands.node_uuid] = (
                    result.serialized_node_commands.lock_node_command
                )
        for node_name in all_selected_for_connections:
            try:
                flow_name = workflow.nodes.parent_flow_name(node_name)
                self.engine.flow_manager.get_flow_by_name_in(workflow, flow_name)
            except Exception:
                details = f"Attempted to serialize a selection of Nodes. Failed to get the flow of node {node_name}. Cannot serialize connections for this node."
                logger.warning(details)
                continue
            connections = workflow.flows.connections
            if node_name in connections.outgoing_index:
                node_connections = [
                    connections.connections[connection_id]
                    for category_dict in connections.outgoing_index[node_name].values()
                    for connection_id in category_dict
                ]
                for connection in node_connections:
                    # Include connections to both explicitly and implicitly selected nodes
                    if connection.target_node.name not in all_selected_for_connections:
                        continue
                    connections_to_serialize.append(connection)
        serialized_connections = []
        for connection in connections_to_serialize:
            source_node_uuid = node_name_to_uuid[connection.source_node.name]
            target_node_uuid = node_name_to_uuid[connection.target_node.name]
            serialized_connections.append(
                SerializedSelectedNodesCommands.IndirectConnectionSerialization(
                    source_node_uuid=source_node_uuid,
                    source_parameter_name=connection.source_parameter.name,
                    target_node_uuid=target_node_uuid,
                    target_parameter_name=connection.target_parameter.name,
                )
            )
        # Final result for serialized node commands
        # Groups must come before their children so deserialization can assign parent_group_name
        all_serialized_commands = list(node_commands.values()) + child_node_commands_list

        # Build node_names_in_order to match the actual command serialization order
        # This ensures remake_connections receives matching old/new node name lists
        # Exclude child nodes - only include explicitly selected nodes (groups and regular nodes)
        uuid_to_node_name = {uuid: name for name, uuid in node_name_to_uuid.items()}
        child_node_uuids = {cmd.node_uuid for cmd in child_node_commands_list}
        node_names_in_order = []
        for command in all_serialized_commands:
            # Skip child nodes - they're handled by their parent groups
            if command.node_uuid in child_node_uuids:
                continue
            node_name = uuid_to_node_name[command.node_uuid]
            node_names_in_order.append(node_name)
        final_result = SerializedSelectedNodesCommands(
            serialized_node_commands=all_serialized_commands,
            serialized_connection_commands=serialized_connections,
            set_parameter_value_commands=parameter_commands,
            set_lock_commands_per_node=lock_commands,
        )

        try:
            commands_text = dump_json(encode_commands(final_result))
        except ValueEncodeError as error:
            details = f"Attempted to copy {len(request.nodes_to_serialize)} nodes. Failed because {error}"
            return SerializeSelectedNodesToCommandsResultFailure(result_details=details)
        # The pool already holds encoded values, so each one only needs to become text.
        serialized_values = {uuid: json.dumps(value) for uuid, value in unique_uuid_to_values.items()}
        return SerializeSelectedNodesToCommandsResultSuccess(
            serialized_selected_node_commands=commands_text,
            pickled_values=serialized_values,
            node_names_serialized=node_names_in_order,
            result_details=f"Successfully serialized {len(request.nodes_to_serialize)} selected nodes to commands.",
        )

    @handles(DeserializeSelectedNodesFromCommandsRequest)
    def on_deserialize_selected_nodes_from_commands(  # noqa: C901, PLR0912, PLR0915
        self,
        request: DeserializeSelectedNodesFromCommandsRequest,
        workflow: WorkflowRuntime,
    ) -> ResultPayload:
        try:
            commands = self._read_copied_commands(request.deserialize_commands)
        except CopiedNodesError as error:
            details = f"Attempted to paste nodes. Failed because {error}."
            return DeserializeSelectedNodesFromCommandsResultFailure(result_details=details)
        copied_values = self._read_copied_values(request.pickled_values)
        connections = commands.serialized_connection_commands
        node_uuid_to_name = {}
        created_node_names: list[str] = []

        # Build a set of child node UUIDs to identify implicitly selected nodes
        child_node_uuids = set()
        for node_command in commands.serialized_node_commands:
            metadata = node_command.create_node_command.metadata
            if metadata and "_parent_group_uuid" in metadata:
                child_node_uuids.add(node_command.node_uuid)

        # Separate position index - only increments for explicitly selected nodes (not children)
        position_index = 0

        # Deserialize nodes
        for node_command in commands.serialized_node_commands:
            # Create a deepcopy of the metadata so the nodes don't all share the same position.
            node_command.create_node_command.metadata = copy.deepcopy(node_command.create_node_command.metadata)

            # Check if this node is an implicitly selected child
            is_child_node = node_command.node_uuid in child_node_uuids

            # Apply position only to explicitly selected nodes (not children)
            if not is_child_node and request.positions is not None and position_index < len(request.positions):
                if node_command.create_node_command.metadata is None:
                    node_command.create_node_command.metadata = {
                        "position": {
                            "x": request.positions[position_index][0],
                            "y": request.positions[position_index][1],
                        }
                    }
                else:
                    node_command.create_node_command.metadata["position"] = {
                        "x": request.positions[position_index][0],
                        "y": request.positions[position_index][1],
                    }
                position_index += 1

            # Assign parent_group_name for child nodes using their embedded parent group UUID
            metadata = node_command.create_node_command.metadata
            if metadata and "_parent_group_uuid" in metadata:
                parent_group_uuid = metadata["_parent_group_uuid"]
                if parent_group_uuid not in node_uuid_to_name:
                    return DeserializeSelectedNodesFromCommandsResultFailure(
                        result_details=f"Parent group UUID {parent_group_uuid} not found in UUID mapping"
                    )
                node_command.create_node_command.parent_group_name = node_uuid_to_name[parent_group_uuid]
                del metadata["_parent_group_uuid"]

            result = self.on_deserialize_node_from_commands(
                DeserializeNodeFromCommandsRequest(serialized_node_commands=node_command), workflow
            )
            if not isinstance(result, DeserializeNodeFromCommandsResultSuccess):
                details = "Attempted to deserialize node but ran into an error on node serialization."
                self._cleanup_created_nodes(workflow, created_node_names)
                return DeserializeSelectedNodesFromCommandsResultFailure(result_details=details)

            created_node_names.append(result.node_name)
            node_uuid_to_name[node_command.node_uuid] = result.node_name
            node = workflow.objects.get_as_type(result.node_name, BaseNode)
            if node is None:
                details = "Attempted to deserialize node but ran into an error on node serialization."
                self._cleanup_created_nodes(workflow, created_node_names)
                return DeserializeSelectedNodesFromCommandsResultFailure(result_details=details)
            with workflow.context.node(node):
                parameter_commands = commands.set_parameter_value_commands[node_command.node_uuid]
                for parameter_command in parameter_commands:
                    param_request = parameter_command.set_parameter_value_command
                    # Set the Node name
                    param_request.node_name = result.node_name
                    if parameter_command.unique_value_uuid in copied_values:
                        # Decoding builds a fresh object each time, so repeated pastes share nothing.
                        param_request.value = decode_value(copied_values[parameter_command.unique_value_uuid])
                        set_parameter_result = workflow.handle_request(parameter_command.set_parameter_value_command)
                        if not set_parameter_result.succeeded():
                            details = f"Failed to set parameter value for {param_request.parameter_name} on node {param_request.node_name}"
                            logger.warning(details)
                    else:
                        logger.warning(
                            "Attempted to paste the value of parameter '%s' on node '%s'. Failed because the "
                            "copied value could not be read, so the parameter uses its default.",
                            param_request.parameter_name,
                            param_request.node_name,
                        )
                lock_command = commands.set_lock_commands_per_node[node_command.node_uuid]
                if lock_command is not None:
                    lock_node_result = workflow.handle_request(lock_command)
                    if not lock_node_result.succeeded():
                        details = f"Failed to lock node {lock_command.node_name}"
                        logger.warning(details)

        # create Connections
        for connection_command in connections:
            connection_request = CreateConnectionRequest(
                source_node_name=node_uuid_to_name[connection_command.source_node_uuid],
                source_parameter_name=connection_command.source_parameter_name,
                target_node_name=node_uuid_to_name[connection_command.target_node_uuid],
                target_parameter_name=connection_command.target_parameter_name,
            )
            result = workflow.handle_request(connection_request)
            if result.failed():
                details = f"Failed to create a connection between {connection_request.source_node_name} and {connection_request.target_node_name}"
                logger.warning(details)
        # Build both lists: all nodes and explicitly selected nodes (for remake_connections)
        all_node_names = list(node_uuid_to_name.values())
        explicit_node_names = [name for uuid, name in node_uuid_to_name.items() if uuid not in child_node_uuids]
        return DeserializeSelectedNodesFromCommandsResultSuccess(
            node_names=all_node_names,
            non_children_names=explicit_node_names,
            result_details=f"Successfully deserialized {len(node_uuid_to_name)} nodes from commands.",
        )

    def _read_copied_commands(self, text: str) -> SerializedSelectedNodesCommands:
        """Read copied node commands, sent as JSON, or as pickle by earlier engines.

        Raises:
            CopiedNodesError: The text holds no readable node commands.
        """
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            try:
                return read_legacy_clipboard_commands(
                    text, self.engine.library_manager.module_loading.stable_module_names()
                )
            except LegacyPickleError as error:
                raise CopiedNodesError(str(error)) from error
        try:
            return decode_commands(data, SerializedSelectedNodesCommands)
        except CommandsFormatError as error:
            raise CopiedNodesError(str(error)) from error

    def _read_copied_values(self, texts: dict[str, str]) -> dict[str, JsonValue]:
        """Read copied parameter values, keeping them encoded until each use decodes its own copy.

        A value that cannot be read is left out, so its parameter pastes with its default.
        """
        values: dict[str, JsonValue] = {}
        library_modules = self.engine.library_manager.module_loading.stable_module_names()
        for uuid, text in texts.items():
            try:
                values[uuid] = json.loads(text)
            except json.JSONDecodeError:
                try:
                    values[uuid] = read_legacy_clipboard_value(text, library_modules)
                except LegacyPickleError as error:
                    logger.warning("Attempted to paste a copied parameter value. Failed because %s.", error)
        return values

    @handles(DuplicateSelectedNodesRequest)
    def on_duplicate_selected_nodes(
        self, request: DuplicateSelectedNodesRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        serialize_result = workflow.handle_request(
            SerializeSelectedNodesToCommandsRequest(nodes_to_serialize=request.nodes_to_duplicate)
        )
        if not isinstance(serialize_result, SerializeSelectedNodesToCommandsResultSuccess):
            details = "Failed to serialized selected nodes."
            return DuplicateSelectedNodesResultFailure(result_details=details)

        deserialize_request = DeserializeSelectedNodesFromCommandsRequest(
            deserialize_commands=serialize_result.serialized_selected_node_commands,
            pickled_values=serialize_result.pickled_values,
            positions=request.positions,
        )
        result = workflow.handle_request(deserialize_request)
        if not isinstance(result, DeserializeSelectedNodesFromCommandsResultSuccess):
            details = "Failed to deserialize selected nodes."
            return DuplicateSelectedNodesResultFailure(result_details=details)

        # Remake duplicate connections of node (only for explicitly selected nodes, not children)

        NodeManager.remake_connections(
            self,
            workflow,
            new_node_names=result.non_children_names,
            old_node_names=serialize_result.node_names_serialized,
        )
        return DuplicateSelectedNodesResultSuccess(
            result.node_names,
            result_details=f"Successfully duplicated {len(serialize_result.node_names_serialized)} nodes.",
        )

    def _stabilize_trait_modules(self, trait_states: list[dict[str, Any]]) -> list[dict[str, Any]]:
        library_manager = self.engine.library_manager
        for entry in trait_states:
            trait_module = entry.get("trait_module")
            if trait_module is None:
                continue
            if not library_manager.module_loading.is_dynamic_module(trait_module):
                continue
            stable_namespace = library_manager.module_loading.get_stable_namespace_for_dynamic_module(trait_module)
            if stable_namespace is None:
                entry["trait_module"] = None
                logger.warning(
                    "Attempted to save the '%s' control, but the library providing it has no stable name to "
                    "record. Its state can only be restored when the node rebuilds that control.",
                    entry.get("trait_name"),
                )
                continue
            entry["trait_module"] = stable_namespace
        return trait_states

    @staticmethod
    def _apply_trait_states(parameter: Parameter, trait_states: list[dict[str, Any]]) -> None:
        """Update attached traits in place to preserve constructor wiring such as callbacks."""
        unmatched = parameter.find_elements_by_type(Trait)
        for state in trait_states:
            entry = TraitStateEntry.from_dict(state)
            if entry is None:
                logger.warning(
                    "Parameter '%s' was saved with a trait entry that names no trait, so it is skipped. "
                    "The parameter will load without whatever control that entry described.",
                    parameter.name,
                )
                continue
            trait_class = None
            if entry.trait_module is not None:
                trait_class = resolve_trait(entry.trait_name, entry.trait_module)
            existing = NodeManager._take_attached_trait(unmatched, entry, trait_class)
            if existing is None:
                NodeManager._build_saved_trait(parameter, entry, trait_class)
                continue
            # Library code can raise anything, and a bad trait must not fail the load.
            try:
                existing.apply_state(entry.trait_state)
            except Exception as error:
                logger.warning(
                    "Parameter '%s' was saved with state for its '%s' control, but the control did not "
                    "accept it (%s). The parameter keeps the state its node supplied.",
                    parameter.name,
                    entry.trait_name,
                    error,
                )

    @staticmethod
    def _take_attached_trait(
        unmatched: list[Trait], entry: TraitStateEntry, trait_class: type[Trait] | None
    ) -> Trait | None:
        """Take the first match by resolved class, or by name when the class cannot be resolved.

        Consumed so two entries cannot share one trait. The name fallback covers a library moving
        a trait to another module while the node still builds it. Save-side pairing in
        ``changed_trait_states`` compares module strings instead, since both its sides are live.
        """
        for candidate in unmatched:
            if trait_class is None:
                matched = type(candidate).__name__ == entry.trait_name
            else:
                matched = type(candidate) is trait_class
            if matched:
                unmatched.remove(candidate)
                return candidate
        return None

    @staticmethod
    def _build_saved_trait(parameter: Parameter, entry: TraitStateEntry, trait_class: type[Trait] | None) -> None:
        if entry.trait_module is None:
            logger.warning(
                "Parameter '%s' was saved with a '%s' control, but no module was recorded and the node did "
                "not rebuild it. The parameter loads without that control.",
                parameter.name,
                entry.trait_name,
            )
            return
        if trait_class is None:
            logger.warning(
                "Parameter '%s' was saved with the '%s' trait from '%s', but that trait could not be loaded. "
                "The parameter will load without it. Check that the library providing it is installed.",
                parameter.name,
                entry.trait_name,
                entry.trait_module,
            )
            return
        # Library code can raise anything, and a bad trait must not drop the parameter.
        try:
            trait = trait_class.from_state(entry.trait_state)
        except Exception as error:
            logger.warning(
                "Parameter '%s' was saved with the '%s' trait, but its saved state could not build that "
                "control (%s). The parameter loads without it. Check that the library providing it is up to date.",
                parameter.name,
                entry.trait_name,
                error,
            )
            return
        parameter.add_trait(trait)

    @contextmanager
    def sharing_reference_nodes(self) -> Iterator[None]:
        """Build each node type's reference copy once for a batch of serializations.

        Serializing a node compares it with a freshly built copy of its type, and building one runs the
        type's ``__init__``. Nothing changes the copies between the serializations of one save, so every
        node of a type can be compared with the same copy. Copies are not kept past the batch, because
        what ``__init__`` builds can depend on engine state that changes, such as the model catalog.
        """
        if _shared_reference_nodes.get() is not None:
            yield
            return
        token = _shared_reference_nodes.set({})
        try:
            yield
        finally:
            _shared_reference_nodes.reset(token)

    def _reference_node_for(self, node: BaseNode) -> BaseNode:
        library = node.metadata.get("library")
        node_type = node.metadata.get("node_type")
        key = (type(node), library, node_type)
        shared = _shared_reference_nodes.get()
        if shared is not None and key in shared:
            return shared[key]
        # Wrap in ``LibraryRegistry.constructing_node()`` so the parameter-mutation detector skips
        # this ephemeral instance's declarative ``add_parameter`` calls (this construction bypasses
        # ``LibraryRegistry.create_node``). Carry the node's library and type so the reference
        # resolves the same library-backed ``__init__`` data the live node did (e.g. a model
        # dropdown sourced from the ``model_catalog``); otherwise it would look mutated.
        with LibraryRegistry.constructing_node(throwaway=True):
            reference_node = type(node)(name="REFERENCE NODE", metadata={"library": library, "node_type": node_type})
        if shared is not None:
            shared[key] = reference_node
        return reference_node

    @staticmethod
    def _manage_alter_details(parameter: Parameter, base_node_obj: BaseNode) -> dict:
        base_param = base_node_obj.get_parameter_by_name(parameter.name)
        if base_param:
            diff = base_param.equals(parameter)
        else:
            return vars(parameter)
        return diff

    @staticmethod
    def _manage_alter_group_details(group: ParameterGroup, base_node_obj: BaseNode) -> dict:
        """Compare a ParameterGroup against its base version and return differences.

        Args:
            group: The current ParameterGroup to compare
            base_node_obj: The reference node containing the base version

        Returns:
            Dictionary of differences, or empty dict if no changes
        """
        base_group = base_node_obj.get_element_by_name_and_type(group.name, ParameterGroup)
        if base_group and isinstance(base_group, ParameterGroup):
            diff = base_group.equals(group)
        else:
            return {"ui_options": group.ui_options}
        return diff

    @staticmethod
    def _with_encodable_default(command: Any, node_name: str) -> Any:
        """Return ``command``, with a default value that has no plain-data form replaced by None."""
        if not isinstance(command, AddParameterToNodeRequest | AlterParameterDetailsRequest):
            return command
        default_value = encodable_default(command.default_value, node_name, command.parameter_name)
        if default_value is command.default_value:
            return command
        return dataclasses.replace(command, default_value=default_value)

    @staticmethod
    def _handle_value_hashing(  # noqa: PLR0913, PLR0917
        value: Any,
        serialized_parameter_value_tracker: SerializedParameterValueTracker,
        unique_parameter_uuid_to_values: dict,
        parameter: Parameter,
        parameter_name: str,
        node_name: str,
        *,
        is_output: bool,
    ) -> SerializedNodeCommands.IndirectSetParameterValueCommand | None:
        """Pool ``value``'s encoded form under a hash of its content and return the command that restores it.

        Returns None when the value is not to be saved: the parameter opted out, or the value has no
        plain-data form. The tracker remembers each object's encoding outcome, so a value shared by
        several parameters is encoded once. It does not remember an opt-out, which is a property of
        the parameter rather than the value.
        """
        tracker_status = serialized_parameter_value_tracker.get_tracker_state(value)
        match tracker_status:
            case SerializedParameterValueTracker.TrackerState.SERIALIZABLE:
                unique_uuid = serialized_parameter_value_tracker.get_uuid_for_value(value)
            case SerializedParameterValueTracker.TrackerState.NOT_SERIALIZABLE:
                return None
            case SerializedParameterValueTracker.TrackerState.NOT_IN_TRACKER:
                # Author opt-out, e.g. drivers and file handles. It belongs to this parameter, so the
                # tracker does not keep it: another parameter holding the same object may be saved.
                if not parameter.serializable:
                    return None
                encoded = try_encode(value)
                if isinstance(encoded, Unencodable):
                    logger.debug("Not saving '%s' on node '%s': %s", parameter_name, node_name, encoded.reason)
                    serialized_parameter_value_tracker.add_as_not_serializable(value)
                    return None
                unique_uuid = SerializedNodeCommands.UniqueParameterValueUUID(value_key(encoded))
                unique_parameter_uuid_to_values[unique_uuid] = encoded
                serialized_parameter_value_tracker.add_as_serializable(value, unique_uuid)

        # Serialize it
        set_value_command = SetParameterValueRequest(
            parameter_name=parameter_name,
            value=None,  # <- this will get overridden when instantiated
            is_output=is_output,
            initial_setup=True,
        )
        indirect_set_value_command = SerializedNodeCommands.IndirectSetParameterValueCommand(
            set_parameter_value_command=set_value_command,
            unique_value_uuid=unique_uuid,
        )
        return indirect_set_value_command

    @staticmethod
    def handle_parameter_value_saving(  # noqa: PLR0913
        parameter: Parameter,
        node: BaseNode,
        unique_parameter_uuid_to_values: dict[SerializedNodeCommands.UniqueParameterValueUUID, Any],
        serialized_parameter_value_tracker: SerializedParameterValueTracker,
        create_node_request: CreateNodeRequest,
        *,
        serialize_all_parameter_values: bool = False,
        include_run_results: bool = True,
    ) -> list[SerializedNodeCommands.IndirectSetParameterValueCommand] | None:
        """Generates code to save a parameter value for a node in a Griptape workflow.

        This function handles the process of creating commands that will reconstruct and set
        parameter values for nodes. It performs the following steps:
        1. Retrieves the parameter value from the node's parameter values or output values
        2. Checks if the value has already been created in our map of unique values
        3. If so, it records the unique value UUID for later correlation.
        4. If not, confirm that the value will serialize reliably. If so,it adds the value to the uniques map and records the new UUID.
        5. Creates a SetParameterValueRequest to reconstruct this for the node

        Args:
            parameter (Parameter): The parameter object containing metadata
            node (BaseNode): The node object that contains the parameter
            unique_parameter_uuid_to_values (dict[SerializedNodeCommands.UniqueParameterValueUUID, Any]): Dictionary mapping unique value UUIDs to values
            serialized_parameter_value_tracker (SerializedParameterValueTracker): Remembers how each value was saved, by identity
            create_node_request (CreateNodeRequest): The node creation request that will be modified if serialization fails
            serialize_all_parameter_values (bool): If True, save all parameter values regardless of whether they were explicitly set or match defaults
            include_run_results (bool): If False, leave out the output value

        Returns:
            None (if no value to be serialized) or an IndirectSetParameterValueCommand linking the value to the unique value map

        Notes:
            - Parameter output values take precedence over regular parameter values
            - Each object is encoded once, tracked by its id, and pooled under a hash of its encoded content
        """
        output_value = None
        internal_value = None
        if include_run_results and parameter.name in node.parameter_output_values:
            # Output values are more important.
            output_value = node.parameter_output_values[parameter.name]
        # Get the effective value to check if it matches the default
        effective_value = node._get_raw_parameter_value(parameter.name)
        if isinstance(parameter, ParameterList) and node._has_connected_whole_list_value(parameter):
            # The node reads a connected list as the connected items, then its rows' items. The rows are
            # saved on their own, so saving what the node reads would add them again on every load.
            effective_value = node.parameter_values[parameter.name]
        # Save the value if it was explicitly set OR if it equals the default value.
        # The latter ensures the default is preserved when loading workflows,
        # even if the code's default value changes later.
        # If serialize_all_parameter_values is True, save all parameter values regardless.
        if (
            serialize_all_parameter_values
            or parameter.name in node.parameter_values
            or (parameter.default_value is not None and effective_value == parameter.default_value)
        ):
            internal_value = effective_value
        # A parameter can have BOTH an internal (set) value and an output value; each is
        # serialized independently against the same tracker/uniques map.
        commands = []
        internal_command = NodeManager._serialize_one_parameter_value_for_save(
            value=internal_value,
            value_kind="set",
            is_output=False,
            parameter=parameter,
            node=node,
            unique_parameter_uuid_to_values=unique_parameter_uuid_to_values,
            serialized_parameter_value_tracker=serialized_parameter_value_tracker,
            create_node_request=create_node_request,
        )
        if internal_command is not None:
            commands.append(internal_command)
        output_command = NodeManager._serialize_one_parameter_value_for_save(
            value=output_value,
            value_kind="output",
            is_output=True,
            parameter=parameter,
            node=node,
            unique_parameter_uuid_to_values=unique_parameter_uuid_to_values,
            serialized_parameter_value_tracker=serialized_parameter_value_tracker,
            create_node_request=create_node_request,
        )
        if output_command is not None:
            commands.append(output_command)
        return commands or None

    @staticmethod
    def _serialize_one_parameter_value_for_save(  # noqa: PLR0913
        *,
        value: Any,
        value_kind: str,
        is_output: bool,
        parameter: Parameter,
        node: BaseNode,
        unique_parameter_uuid_to_values: dict[SerializedNodeCommands.UniqueParameterValueUUID, Any],
        serialized_parameter_value_tracker: SerializedParameterValueTracker,
        create_node_request: CreateNodeRequest,
    ) -> SerializedNodeCommands.IndirectSetParameterValueCommand | None:
        """Serialize one of a parameter's values (internal-set or output) for workflow save.

        Returns the command to record on success. Returns None when there is nothing to record:
        either no value was present, the author opted out via serializable=False, or serialization
        genuinely failed. Whenever a value was present but could not be recorded (opt-out OR
        genuine failure) the node is marked UNRESOLVED so it re-runs on load and recomputes the
        missing value; downstream consumers would otherwise see None (issue #4994). Only the
        genuine-failure branch is recorded in the tracker's values_left_out, for a save to warn of.
        Opt-outs are silent.

        value_kind is "set" or "output".
        """
        # No value of this kind was set on the node.
        if value is None:
            return None
        # A key into this process's memory means nothing in another, and a workflow that saved one would
        # reload holding a dead reference on a node marked RESOLVED, with nothing re-running to replace it.
        # Asked of the store rather than inferred from the parameter's flag, so a key that reached a
        # serializable parameter is still skipped.
        if node.local_objects.contains_a_parked_object(value):
            if isinstance(create_node_request, CreateNodeRequest):
                create_node_request.resolution = NodeResolutionState.UNRESOLVED.value
            return None
        command = NodeManager._handle_value_hashing(
            value=value,
            serialized_parameter_value_tracker=serialized_parameter_value_tracker,
            unique_parameter_uuid_to_values=unique_parameter_uuid_to_values,
            parameter=parameter,
            is_output=is_output,
            parameter_name=parameter.name,
            node_name=node.name,
        )
        if command is not None:
            return command

        # Non-serialisable parameter means node must be re-resolved when loaded.
        if isinstance(create_node_request, CreateNodeRequest):
            create_node_request.resolution = NodeResolutionState.UNRESOLVED.value

        # Author opted out via serializable=False — silently skip; not a failure.
        if not parameter.serializable:
            return None
        serialized_parameter_value_tracker.values_left_out.append(
            ValueLeftOut(
                node_name=node.name,
                parameter_name=parameter.name,
                value_kind=value_kind,
                type_name=type(value).__name__,
            )
        )
        return None

    @staticmethod
    def result_parameter_values(node: BaseNode) -> dict[str, Any]:
        """Each parameter's result value, preferring its output value, for the flow's result event.

        A value with no plain-data form becomes None, so one such value cannot keep the others
        from reaching whoever runs the flow.
        """
        values = {}
        for parameter in node.parameters:
            if parameter.name in node.parameter_output_values:
                value = node.parameter_output_values[parameter.name]
            else:
                value = node._get_raw_parameter_value(parameter.name)
            encoded = try_encode(value)
            if isinstance(encoded, Unencodable):
                logger.warning(
                    "Node '%s' finished its flow with a '%s' value that cannot be sent on. Whoever ran "
                    "the flow receives no value for it. %s",
                    node.name,
                    parameter.name,
                    encoded.reason,
                )
                value = None
            values[parameter.name] = value
        return values

    @handles(RenameParameterGroupRequest)
    def on_rename_parameter_group_request(  # noqa: C901, PLR0911
        self, request: RenameParameterGroupRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        """Handle renaming a user-added parameter group on a node."""
        node_name = request.node_name
        if node_name is None:
            if not workflow.context.has_current_node():
                details = f"Attempted to rename ParameterGroup '{request.group_name}' in the Current Context. Failed because the Current Context was empty."
                return RenameParameterGroupResultFailure(result_details=details)
            node = workflow.context.get_current_node()
            node_name = node.name
        else:
            try:
                node = self.get_node_by_name_in(workflow, node_name)
            except ValueError as err:
                details = f"Attempted to rename ParameterGroup '{request.group_name}' on Node '{node_name}'. Failed because the Node could not be found. Error: {err}"
                return RenameParameterGroupResultFailure(result_details=details)

        if node.lock:
            details = f"Attempted to rename ParameterGroup '{request.group_name}' on Node '{node_name}'. Failed because the Node is locked."
            return RenameParameterGroupResultFailure(result_details=details)

        group = node.get_element_by_name_and_type(request.group_name, ParameterGroup)
        if not isinstance(group, ParameterGroup):
            details = f"Attempted to rename ParameterGroup '{request.group_name}' on Node '{node_name}'. Failed because no such ParameterGroup was found."
            return RenameParameterGroupResultFailure(result_details=details)

        if not group.user_defined:
            details = f"Attempted to rename ParameterGroup '{request.group_name}' on Node '{node_name}'. Failed because the ParameterGroup was not added by the user."
            return RenameParameterGroupResultFailure(result_details=details)

        if not request.new_group_name.strip():
            details = f"Attempted to rename ParameterGroup '{request.group_name}' on Node '{node_name}'. Failed because the new name was empty."
            return RenameParameterGroupResultFailure(result_details=details)

        if node.get_element_by_name_and_type(request.new_group_name) is not None:
            details = f"Attempted to rename ParameterGroup '{request.group_name}' to '{request.new_group_name}' on Node '{node_name}'. Failed because an element with that name already exists."
            return RenameParameterGroupResultFailure(result_details=details)

        old_name = group.name
        group.name = request.new_group_name
        group.track_change("name", request.new_group_name)
        for child in group.children:
            child.parent_group_name = request.new_group_name
            if isinstance(child, Parameter):
                child.parent_element_name = request.new_group_name

        return RenameParameterGroupResultSuccess(
            old_group_name=old_name,
            new_group_name=request.new_group_name,
            node_name=node_name,
            result_details=f"Successfully renamed ParameterGroup '{old_name}' to '{request.new_group_name}' on Node '{node_name}'.",
        )

    @handles(RenameParameterRequest)
    def on_rename_parameter_request(self, request: RenameParameterRequest, workflow: WorkflowRuntime) -> ResultPayload:  # noqa: C901, PLR0911, PLR0912
        """Handle renaming a parameter on a node.

        Args:
            request: The rename parameter request containing the old and new parameter names
            workflow: The workflow the node is in

        Returns:
            ResultPayload: Success or failure result
        """
        # Get the node
        node_name = request.node_name
        if node_name is None:
            if not workflow.context.has_current_node():
                details = "Attempted to rename Parameter in the Current Context. Failed because the Current Context was empty."
                return RenameParameterResultFailure(result_details=details)
            node = workflow.context.get_current_node()
            node_name = node.name
        else:
            try:
                node = self.get_node_by_name_in(workflow, node_name)
            except ValueError as err:
                details = f"Attempted to rename Parameter '{request.parameter_name}' on Node '{node_name}'. Failed because the Node could not be found. Error: {err}"
                return RenameParameterResultFailure(result_details=details)

        # Is the node locked?
        if node.lock:
            details = f"Attempted to rename Parameter '{request.parameter_name}' on Node '{node_name}'. Failed because the Node is locked."
            return RenameParameterResultFailure(result_details=details)

        # Get the parameter
        parameter = node.get_parameter_by_name(request.parameter_name)
        if parameter is None:
            details = f"Attempted to rename Parameter '{request.parameter_name}' on Node '{node_name}'. Failed because the Parameter could not be found."
            return RenameParameterResultFailure(result_details=details)

        # Only allow parameter rename for user-defined params
        if not parameter.user_defined:
            details = f"Attempted to rename Parameter '{request.parameter_name}' on Node '{node_name}'. Failed because the Parameter is not user-defined."
            return RenameParameterResultFailure(result_details=details)

        # Validate the new parameter name
        if any(char.isspace() for char in request.new_parameter_name):
            details = f"Failed to rename Parameter '{request.parameter_name}' to '{request.new_parameter_name}'. Parameter names cannot contain any whitespace characters."
            return RenameParameterResultFailure(result_details=details)

        # Check for duplicate names
        if node.does_name_exist(request.new_parameter_name):
            details = f"Failed to rename Parameter '{request.parameter_name}' to '{request.new_parameter_name}'. A Parameter with that name already exists."
            return RenameParameterResultFailure(result_details=details)

        # Get all connections for this node
        flow_name = workflow.nodes.parent_flow_name(node_name)
        self.engine.flow_manager.get_flow_by_name_in(workflow, flow_name)
        connections = workflow.flows.connections

        # Update connections that reference this parameter
        if node_name in connections.incoming_index:
            incoming_connections = connections.incoming_index[node_name]
            if request.parameter_name in incoming_connections:
                connection_ids = incoming_connections[request.parameter_name]
                for connection_id in connection_ids:
                    connection = connections.connections[connection_id]
                    if connection.target_parameter.name == request.parameter_name:
                        connection.target_parameter.name = request.new_parameter_name
                # Update the index key from old name to new name
                incoming_connections[request.new_parameter_name] = incoming_connections.pop(request.parameter_name)

        if node_name in connections.outgoing_index:
            outgoing_connections = connections.outgoing_index[node_name]
            if request.parameter_name in outgoing_connections:
                connection_ids = outgoing_connections[request.parameter_name]
                for connection_id in connection_ids:
                    connection = connections.connections[connection_id]
                    if connection.source_parameter.name == request.parameter_name:
                        connection.source_parameter.name = request.new_parameter_name
                # Update the index key from old name to new name
                outgoing_connections[request.new_parameter_name] = outgoing_connections.pop(request.parameter_name)

        old_name = parameter.name
        self._apply_parameter_rename(node, parameter, request.new_parameter_name)

        return RenameParameterResultSuccess(
            old_parameter_name=old_name,
            new_parameter_name=request.new_parameter_name,
            node_name=node_name,
            result_details=f"Successfully renamed parameter '{old_name}' to '{request.new_parameter_name}' on node '{node_name}'.",
        )

    def _apply_parameter_rename(self, node: BaseNode, parameter: Parameter, new_name: str) -> None:
        """Rename a parameter and carry the values stored under its old name across.

        The values move off the old name first and back on after, because the output value's change
        events are looked up by parameter name: a move done after the rename finds no parameter for
        the old name, so consumers are told the new name has a value but never that the old one lost
        it.
        """
        old_name = parameter.name
        output_value = None
        had_output_value = old_name in node.parameter_output_values
        if had_output_value:
            output_value = node.parameter_output_values[old_name]
            del node.parameter_output_values[old_name]

        set_value = None
        had_set_value = old_name in node.parameter_values
        if had_set_value:
            set_value = node.parameter_values.pop(old_name)

        parameter.name = new_name

        if had_set_value:
            node.parameter_values[new_name] = set_value
        if had_output_value:
            node.parameter_output_values[new_name] = output_value

    @handles(SetLockNodeStateRequest)
    def on_toggle_lock_node_request(self, request: SetLockNodeStateRequest, workflow: WorkflowRuntime) -> ResultPayload:
        node_name = request.node_name
        if node_name is None:
            if not workflow.context.has_current_node():
                details = "Attempted to lock node in the Current Context. Failed because the Current Context was empty."
                return SetLockNodeStateResultFailure(result_details=details)
            node = workflow.context.get_current_node()
            node_name = node.name
        else:
            try:
                node = self.get_node_by_name_in(workflow, node_name)
            except ValueError as err:
                details = f"Attempted to lock node '{request.node_name}'. Failed because the Node could not be found. Error: {err}"
                return SetLockNodeStateResultFailure(result_details=details)
        altered = node.lock != request.lock
        node.lock = request.lock
        self._unresolve_unlocked_node_left_unexecuted(workflow, node)
        # A locked node does not run, so its lists are never over their limit while it is locked.
        self.refresh_over_limits_of(workflow, node)
        return SetLockNodeStateResultSuccess(
            node_name=node_name,
            locked=node.lock,
            result_details=f"Successfully set lock state to {node.lock} for node '{node_name}'.",
            altered_workflow_state=altered,
        )

    @handles(BatchSetNodeLockStateRequest)
    def on_batch_set_lock_node_state_request(
        self, request: BatchSetNodeLockStateRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        updated: list[str] = []
        failed: dict[str, str] = {}
        altered = False
        for name in request.node_names:
            try:
                node = self.get_node_by_name_in(workflow, name)
            except ValueError as err:
                failed[name] = f"Node not found. Error: {err}"
                continue
            altered = altered or node.lock != request.lock
            node.lock = request.lock
            self._unresolve_unlocked_node_left_unexecuted(workflow, node)
            self.refresh_over_limits_of(workflow, node)
            updated.append(name)

        if not updated:
            details = f"Failed to update any nodes. Failed: {failed}"
            return BatchSetNodeLockStateResultFailure(result_details=details)
        details = f"Successfully set lock state to {request.lock} for nodes: {', '.join(updated)}." + (
            f" Failed: {failed}" if failed else ""
        )
        return BatchSetNodeLockStateResultSuccess(
            updated_nodes=updated,
            failed_nodes=failed,
            result_details=details,
            altered_workflow_state=altered,
        )

    def _unresolve_unlocked_node_left_unexecuted(self, workflow: WorkflowRuntime, node: BaseNode) -> None:
        """Unresolve an unlocked node, and everything downstream, unless it resolved by executing.

        While locked, a node is passed through without running, and that pass marks it RESOLVED even
        if it never ran. Its consumers resolve on whatever it held. Once it is unlocked, both must run
        again, or the next run stops at them and never reaches it.
        """
        if node.lock:
            return
        if node.state == NodeResolutionState.RESOLVED and not node.resolved_while_locked:
            return

        node.resolved_while_locked = False
        node.make_node_unresolved(current_states_to_trigger_change_event={NodeResolutionState.RESOLVED})
        workflow.flows.connections.unresolve_future_nodes(node)

    @handles(SendNodeMessageRequest)
    def on_send_node_message_request(self, request: SendNodeMessageRequest, workflow: WorkflowRuntime) -> ResultPayload:
        """Handle a SendNodeMessageRequest by calling the node's message callback.

        Args:
            request: The SendNodeMessageRequest containing message details
            workflow: The workflow the node is in

        Returns:
            ResultPayload: Success or failure result with callback response
        """
        node_name = request.node_name
        node = None

        if node_name is None:
            # Get from the current context
            if not workflow.context.has_current_node():
                details = "Attempted to send message to Node from Current Context. Failed because the Current Context is empty."
                return SendNodeMessageResultFailure(result_details=details, altered_workflow_state=False)

            node = workflow.context.get_current_node()
            node_name = node.name

        if node is None:
            # Find the node by name
            node = workflow.objects.get_as_type(node_name, BaseNode)
            if node is None:
                details = f"Attempted to send message to Node '{node_name}', but no such Node was found."
                return SendNodeMessageResultFailure(result_details=details, altered_workflow_state=False)

        # Validate optional_element_name if specified
        if request.optional_element_name is not None:
            element = node.root_ui_element.find_element_by_name(request.optional_element_name)
            if element is None:
                details = f"Attempted to send message to Node '{node_name}' with element '{request.optional_element_name}', but no such element was found."
                return SendNodeMessageResultFailure(result_details=details, altered_workflow_state=False)

        # Call the node's message callback
        callback_result = node.on_node_message_received(
            optional_element_name=request.optional_element_name,
            message_type=request.message_type,
            message=request.message,
        )

        if not callback_result.success:
            details = f"Failed to handle message for Node '{node_name}': {callback_result.details}"
            return SendNodeMessageResultFailure(
                result_details=callback_result.details,
                response=callback_result.response,
                altered_workflow_state=callback_result.altered_workflow_state,
            )

        details = f"Successfully sent message to Node '{node_name}': {callback_result.details}"
        return SendNodeMessageResultSuccess(
            result_details=callback_result.details,
            response=callback_result.response,
            altered_workflow_state=callback_result.altered_workflow_state,
        )

    @handles(GetFlowForNodeRequest)
    def on_get_flow_for_node_request(self, request: GetFlowForNodeRequest, workflow: WorkflowRuntime) -> ResultPayload:
        """Get the flow name that contains a specific node."""
        try:
            flow_name = workflow.nodes.parent_flow_name(request.node_name)
            return GetFlowForNodeResultSuccess(
                flow_name=flow_name,
                result_details=f"Successfully retrieved flow '{flow_name}' for node '{request.node_name}'.",
            )
        except KeyError:
            message = f"Node '{request.node_name}' not found or not assigned to any flow."
            if LibraryRegistry.is_constructing_node():
                # A node's __init__ asking for its own flow is an expected miss: serialization
                # builds throwaway reference instances that are never placed in a flow. Log at
                # DEBUG so that path doesn't flood the log; other misses still log as errors.
                return GetFlowForNodeResultFailure(
                    result_details=ResultDetails(message=message, level=logging.DEBUG),
                )
            return GetFlowForNodeResultFailure(result_details=message)

    @handles(MigrateParameterRequest)
    def on_migrate_parameter_request(
        self, request: MigrateParameterRequest, workflow: WorkflowRuntime
    ) -> MigrateParameterResultFailure | MigrateParameterResultSuccess:
        """Handle parameter migration requests."""
        # Validate nodes exist - get_node_by_name can raise ValueError
        try:
            source_node = self.get_node_by_name_in(workflow, request.source_node_name)
            target_node = self.get_node_by_name_in(workflow, request.target_node_name)
            logger.debug(
                "Successfully validated nodes exist for parameter migration: %s -> %s",
                source_node.name,
                target_node.name,
            )
        except ValueError as e:
            return MigrateParameterResultFailure(result_details=f"Node validation failed: {e}")

        # Get connections for the source parameter
        connections_result = self.on_get_connections_for_parameter_request(
            GetConnectionsForParameterRequest(
                parameter_name=request.source_parameter_name, node_name=request.source_node_name
            ),
            workflow,
        )

        if not isinstance(connections_result, GetConnectionsForParameterResultSuccess):
            return MigrateParameterResultFailure(
                result_details=f"Failed to get connections for parameter '{request.source_parameter_name}' on node '{request.source_node_name}'."
            )

        # Break original connections if requested (do this FIRST before creating new connections)
        if request.break_connections:
            self._break_parameter_connections(
                workflow, connections_result, request.source_node_name, request.source_parameter_name
            )

        # Handle incoming connections
        if connections_result.has_incoming_connections():
            result = self._migrate_incoming_connections(workflow, request, connections_result)
            if isinstance(result, MigrateParameterResultFailure):
                return result

        # Handle outgoing connections
        if connections_result.has_outgoing_connections():
            result = self._migrate_outgoing_connections(workflow, request, connections_result)
            if isinstance(result, MigrateParameterResultFailure):
                return result

        # Handle value migration (no incoming connections)
        if not connections_result.has_incoming_connections():
            result = self._migrate_parameter_value(workflow, request)
            if isinstance(result, MigrateParameterResultFailure):
                return result

        return MigrateParameterResultSuccess(
            result_details=f"Successfully migrated parameter '{request.source_parameter_name}' from '{request.source_node_name}' to '{request.target_parameter_name}' on '{request.target_node_name}'."
        )

    def _break_parameter_connections(
        self,
        workflow: WorkflowRuntime,
        connections_result: GetConnectionsForParameterResultSuccess,
        source_node_name: str,
        source_parameter_name: str,
    ) -> None:
        """Break all incoming and outgoing connections for a parameter."""
        # Break incoming connections
        for incoming_connection in connections_result.incoming_connections:
            delete_result = workflow.handle_request(
                DeleteConnectionRequest(
                    source_node_name=incoming_connection.source_node_name,
                    source_parameter_name=incoming_connection.source_parameter_name,
                    target_node_name=source_node_name,
                    target_parameter_name=source_parameter_name,
                )
            )
            if not isinstance(delete_result, DeleteConnectionResultSuccess):
                logger.warning(
                    "Failed to break incoming connection from %s.%s: %s",
                    incoming_connection.source_node_name,
                    incoming_connection.source_parameter_name,
                    delete_result,
                )

        # Break outgoing connections
        for outgoing_connection in connections_result.outgoing_connections:
            delete_result = workflow.handle_request(
                DeleteConnectionRequest(
                    source_node_name=source_node_name,
                    source_parameter_name=source_parameter_name,
                    target_node_name=outgoing_connection.target_node_name,
                    target_parameter_name=outgoing_connection.target_parameter_name,
                )
            )
            if not isinstance(delete_result, DeleteConnectionResultSuccess):
                logger.warning(
                    "Failed to break outgoing connection to %s.%s: %s",
                    outgoing_connection.target_node_name,
                    outgoing_connection.target_parameter_name,
                    delete_result,
                )

    def _migrate_incoming_connections(
        self,
        workflow: WorkflowRuntime,
        request: MigrateParameterRequest,
        connections_result: GetConnectionsForParameterResultSuccess,
    ) -> MigrateParameterResultFailure | None:
        """Handle migrating incoming connections with or without conversion."""
        if request.input_conversion:
            return self._create_input_conversion_node(workflow, request, connections_result)
        return self._create_direct_incoming_connections(workflow, request, connections_result)

    def _migrate_outgoing_connections(
        self,
        workflow: WorkflowRuntime,
        request: MigrateParameterRequest,
        connections_result: GetConnectionsForParameterResultSuccess,
    ) -> MigrateParameterResultFailure | None:
        """Handle migrating outgoing connections with or without conversion."""
        if request.output_conversion:
            return self._create_output_conversion_node(workflow, request, connections_result)
        return self._create_direct_outgoing_connections(workflow, request, connections_result)

    def _migrate_parameter_value(
        self, workflow: WorkflowRuntime, request: MigrateParameterRequest
    ) -> MigrateParameterResultFailure | None:
        """Handle migrating parameter value when no incoming connections exist."""
        # Get the current value from source
        get_value_result = workflow.handle_request(
            GetParameterValueRequest(node_name=request.source_node_name, parameter_name=request.source_parameter_name)
        )

        if not isinstance(get_value_result, GetParameterValueResultSuccess):
            return MigrateParameterResultFailure(
                result_details=f"Failed to get value for parameter '{request.source_parameter_name}' on node '{request.source_node_name}'."
            )

        # Apply transformation if provided - this is user code that can raise exceptions
        value = get_value_result.value
        if request.value_transform:
            try:
                value = request.value_transform(value)
            except Exception as e:
                return MigrateParameterResultFailure(result_details=f"Failed to apply value transformation: {e!s}")

        # Set the value on target
        set_value_result = workflow.handle_request(
            SetParameterValueRequest(
                node_name=request.target_node_name, parameter_name=request.target_parameter_name, value=value
            )
        )

        if not isinstance(set_value_result, SetParameterValueResultSuccess):
            return MigrateParameterResultFailure(
                result_details=f"Failed to set value for parameter '{request.target_parameter_name}' on node '{request.target_node_name}'."
            )

        return None

    def _create_input_conversion_node(
        self,
        workflow: WorkflowRuntime,
        request: MigrateParameterRequest,
        connections_result: GetConnectionsForParameterResultSuccess,
    ) -> MigrateParameterResultFailure | None:
        """Create intermediate node for input conversion."""
        intermediate_node_name = f"{request.target_node_name}_{request.source_parameter_name}_input_converter"
        input_conversion = request.input_conversion
        if input_conversion is None:
            return MigrateParameterResultFailure(result_details="Input conversion configuration is required")

        # Create the intermediate node
        offset_side = input_conversion.offset_side or "left"
        create_node_result = self._create_conversion_node_beside(
            workflow,
            reference_node_name=request.target_node_name,
            new_node_name=intermediate_node_name,
            conversion=input_conversion,
            offset_side=offset_side,  # type: ignore[arg-type]
        )

        if not isinstance(create_node_result, str):
            return MigrateParameterResultFailure(
                result_details=f"Failed to create intermediate node '{intermediate_node_name}': {create_node_result}"
            )

        # Set additional parameters
        if input_conversion.additional_parameters:
            for param_name, param_value in input_conversion.additional_parameters.items():
                set_value_result = workflow.handle_request(
                    SetParameterValueRequest(
                        node_name=intermediate_node_name, parameter_name=param_name, value=param_value
                    )
                )
                if not isinstance(set_value_result, SetParameterValueResultSuccess):
                    return MigrateParameterResultFailure(
                        result_details=f"Failed to set parameter '{param_name}' on intermediate node '{intermediate_node_name}': {set_value_result}"
                    )

        # Connect all sources to intermediate node
        for incoming_connection in connections_result.incoming_connections:
            connection_result = workflow.handle_request(
                CreateConnectionRequest(
                    source_node_name=incoming_connection.source_node_name,
                    source_parameter_name=incoming_connection.source_parameter_name,
                    target_node_name=intermediate_node_name,
                    target_parameter_name=input_conversion.input_parameter,
                )
            )

            if not isinstance(connection_result, CreateConnectionResultSuccess):
                return MigrateParameterResultFailure(
                    result_details=f"Failed to connect source '{incoming_connection.source_node_name}.{incoming_connection.source_parameter_name}' to intermediate node: {connection_result}"
                )

        # Connect intermediate node to target
        connection_result = workflow.handle_request(
            CreateConnectionRequest(
                source_node_name=intermediate_node_name,
                source_parameter_name=input_conversion.output_parameter,
                target_node_name=request.target_node_name,
                target_parameter_name=request.target_parameter_name,
            )
        )

        if not isinstance(connection_result, CreateConnectionResultSuccess):
            return MigrateParameterResultFailure(
                result_details=f"Failed to connect intermediate node to target: {connection_result}"
            )

        return None

    def _create_direct_incoming_connections(
        self,
        workflow: WorkflowRuntime,
        request: MigrateParameterRequest,
        connections_result: GetConnectionsForParameterResultSuccess,
    ) -> MigrateParameterResultFailure | None:
        """Create direct incoming connections without conversion."""
        for incoming_connection in connections_result.incoming_connections:
            connection_result = workflow.handle_request(
                CreateConnectionRequest(
                    source_node_name=incoming_connection.source_node_name,
                    source_parameter_name=incoming_connection.source_parameter_name,
                    target_node_name=request.target_node_name,
                    target_parameter_name=request.target_parameter_name,
                )
            )

            if not isinstance(connection_result, CreateConnectionResultSuccess):
                return MigrateParameterResultFailure(
                    result_details=f"Failed to create direct connection from '{incoming_connection.source_node_name}.{incoming_connection.source_parameter_name}': {connection_result}"
                )

        return None

    def _create_output_conversion_node(
        self,
        workflow: WorkflowRuntime,
        request: MigrateParameterRequest,
        connections_result: GetConnectionsForParameterResultSuccess,
    ) -> MigrateParameterResultFailure | None:
        """Create intermediate node for output conversion."""
        intermediate_node_name = f"{request.target_node_name}_{request.source_parameter_name}_output_converter"
        output_conversion = request.output_conversion
        if output_conversion is None:
            return MigrateParameterResultFailure(result_details="Output conversion configuration is required")

        # Create the intermediate node
        offset_side = output_conversion.offset_side or "right"
        create_node_result = self._create_conversion_node_beside(
            workflow,
            reference_node_name=request.target_node_name,
            new_node_name=intermediate_node_name,
            conversion=output_conversion,
            offset_side=offset_side,  # type: ignore[arg-type]
        )

        if not isinstance(create_node_result, str):
            return MigrateParameterResultFailure(
                result_details=f"Failed to create intermediate node '{intermediate_node_name}': {create_node_result}"
            )

        # Set additional parameters
        if output_conversion.additional_parameters:
            for param_name, param_value in output_conversion.additional_parameters.items():
                set_value_result = workflow.handle_request(
                    SetParameterValueRequest(
                        node_name=intermediate_node_name, parameter_name=param_name, value=param_value
                    )
                )
                if not isinstance(set_value_result, SetParameterValueResultSuccess):
                    return MigrateParameterResultFailure(
                        result_details=f"Failed to set parameter '{param_name}' on intermediate node '{intermediate_node_name}': {set_value_result}"
                    )

        # Connect target to intermediate node
        connection_result = workflow.handle_request(
            CreateConnectionRequest(
                source_node_name=request.target_node_name,
                source_parameter_name=request.target_parameter_name,
                target_node_name=intermediate_node_name,
                target_parameter_name=output_conversion.input_parameter,
            )
        )

        if not isinstance(connection_result, CreateConnectionResultSuccess):
            return MigrateParameterResultFailure(
                result_details=f"Failed to connect target to intermediate node: {connection_result}"
            )

        # Connect intermediate node to all destinations
        for outgoing_connection in connections_result.outgoing_connections:
            connection_result = workflow.handle_request(
                CreateConnectionRequest(
                    source_node_name=intermediate_node_name,
                    source_parameter_name=output_conversion.output_parameter,
                    target_node_name=outgoing_connection.target_node_name,
                    target_parameter_name=outgoing_connection.target_parameter_name,
                )
            )

            if not isinstance(connection_result, CreateConnectionResultSuccess):
                return MigrateParameterResultFailure(
                    result_details=f"Failed to connect intermediate node to destination '{outgoing_connection.target_node_name}.{outgoing_connection.target_parameter_name}': {connection_result}"
                )

        return None

    def _create_conversion_node_beside(
        self,
        workflow: WorkflowRuntime,
        *,
        reference_node_name: str,
        new_node_name: str,
        conversion: ConversionConfig,
        offset_side: OffsetSide,
    ) -> str | ResultPayload:
        """Create a conversion node beside the reference node, in its group, and lock the reference node.

        Returns the new node's name, or the failed result of the step that stopped it.
        """
        get_metadata_result = workflow.handle_request(GetNodeMetadataRequest(node_name=reference_node_name))
        if not isinstance(get_metadata_result, GetNodeMetadataResultSuccess):
            return get_metadata_result
        reference_position = get_metadata_result.metadata.get("position", {"x": 0, "y": 0})
        reference_size = get_metadata_result.metadata.get("size", {"width": 200, "height": 100})

        parent_group_name = None
        reference_node = workflow.objects.get_as_type(reference_node_name, BaseNode)
        if reference_node is not None and reference_node.parent_group is not None:
            parent_group_name = reference_node.parent_group.name

        # Created at its position, so a group it joins holds it there instead of growing to stack it below.
        new_position = calculate_relative_position(
            reference_position, reference_size, offset_side, conversion.offset_x, conversion.offset_y, swap=False
        )
        create_result = workflow.handle_request(
            CreateNodeRequest(
                node_name=new_node_name,
                node_type=conversion.node_type,
                specific_library_name=conversion.library,
                parent_group_name=parent_group_name,
                metadata={"position": new_position},
            )
        )
        if not isinstance(create_result, CreateNodeResultSuccess):
            return create_result
        created_node_name = create_result.node_name

        lock_result = workflow.handle_request(SetLockNodeStateRequest(node_name=reference_node_name, lock=True))
        if not isinstance(lock_result, SetLockNodeStateResultSuccess):
            return lock_result

        return created_node_name

    def _create_direct_outgoing_connections(
        self,
        workflow: WorkflowRuntime,
        request: MigrateParameterRequest,
        connections_result: GetConnectionsForParameterResultSuccess,
    ) -> MigrateParameterResultFailure | None:
        """Create direct outgoing connections without conversion."""
        for outgoing_connection in connections_result.outgoing_connections:
            connection_result = workflow.handle_request(
                CreateConnectionRequest(
                    source_node_name=request.target_node_name,
                    source_parameter_name=request.target_parameter_name,
                    target_node_name=outgoing_connection.target_node_name,
                    target_parameter_name=outgoing_connection.target_parameter_name,
                )
            )

            if not isinstance(connection_result, CreateConnectionResultSuccess):
                return MigrateParameterResultFailure(
                    result_details=f"Failed to create direct connection to '{outgoing_connection.target_node_name}.{outgoing_connection.target_parameter_name}': {connection_result}"
                )

        return None

    def _check_can_reset_node(self, node: BaseNode) -> CanResetResult:
        """Check if a node can be reset to defaults.

        Args:
            node: The node to check

        Returns:
            CanResetResult with can_reset flag and optional tooltip reason
        """
        if node.lock:
            return CanResetResult(
                can_reset=False,
                editor_tooltip_reason="Node is locked. Unlock the node in order to reset it.",
            )

        return CanResetResult(can_reset=True, editor_tooltip_reason=None)

    @handles(CanResetNodeToDefaultsRequest)
    def on_can_reset_node_to_defaults_request(
        self, request: CanResetNodeToDefaultsRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        """Check if a node can be reset to its default state."""
        node_name = request.node_name
        node = None

        # FAILURE CHECK: Validate node_name
        if node_name is None:
            if not workflow.context.has_current_node():
                details = (
                    "Attempted to check reset eligibility for a Node from the Current Context. "
                    "Failed because the Current Context is empty."
                )
                return CanResetNodeToDefaultsResultFailure(result_details=details)
            node = workflow.context.get_current_node()
            node_name = node.name

        # FAILURE CHECK: Get source node
        if node is None:
            node = workflow.objects.get_as_type(node_name, BaseNode)
        if node is None:
            details = f"Attempted to check reset eligibility for Node '{node_name}', but no such Node was found."
            return CanResetNodeToDefaultsResultFailure(result_details=details)

        # FAILURE CHECK: Get node type and library
        if "library" not in node.metadata:
            details = (
                f"Attempted to check reset eligibility for Node '{node_name}'. "
                f"Failed because node has no library information in metadata."
            )
            return CanResetNodeToDefaultsResultFailure(result_details=details)

        # Check if node can be reset
        can_reset_result = self._check_can_reset_node(node)
        if not can_reset_result.can_reset:
            details = f"Node '{node_name}' cannot be reset: {can_reset_result.editor_tooltip_reason}"
            return CanResetNodeToDefaultsResultSuccess(
                can_reset=False,
                editor_tooltip_reason=can_reset_result.editor_tooltip_reason,
                result_details=details,
            )

        # SUCCESS PATH: Node can be reset
        details = f"Node '{node_name}' can be reset to defaults."
        return CanResetNodeToDefaultsResultSuccess(
            can_reset=True,
            editor_tooltip_reason=None,
            result_details=details,
        )

    @handles(ResetNodeToDefaultsRequest)
    async def on_reset_node_to_defaults_request(  # noqa: C901, PLR0911, PLR0912, PLR0915
        self, request: ResetNodeToDefaultsRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        """Reset a node to its default state while preserving connections where possible."""
        node_name = request.node_name
        node = None

        # FAILURE CHECK: Validate node_name
        if node_name is None:
            if not workflow.context.has_current_node():
                details = (
                    "Attempted to reset a Node from the Current Context. Failed because the Current Context is empty."
                )
                return ResetNodeToDefaultsResultFailure(result_details=details)
            node = workflow.context.get_current_node()
            node_name = node.name

        # FAILURE CHECK: Get source node
        if node is None:
            node = workflow.objects.get_as_type(node_name, BaseNode)
        if node is None:
            details = f"Attempted to reset Node '{node_name}', but no such Node was found."
            return ResetNodeToDefaultsResultFailure(result_details=details)

        # FAILURE CHECK: Get node type and library
        node_type = node.__class__.__name__
        if "library" not in node.metadata:
            details = (
                f"Attempted to reset Node '{node_name}'. Failed because node has no library information in metadata."
            )
            return ResetNodeToDefaultsResultFailure(result_details=details)
        library_name = node.metadata["library"]

        # FAILURE CHECK: Check if node can be reset
        can_reset_result = self._check_can_reset_node(node)
        if not can_reset_result.can_reset:
            details = f"Attempted to reset Node '{node_name}'. Failed because: {can_reset_result.editor_tooltip_reason}"
            return ResetNodeToDefaultsResultFailure(result_details=details)

        # FAILURE CHECK: Gather node information
        all_info_request = GetAllNodeInfoRequest(node_name=node_name)
        all_info_result = self.on_get_all_node_info_request(all_info_request, workflow)
        if not isinstance(all_info_result, GetAllNodeInfoResultSuccess):
            details = f"Attempted to reset Node '{node_name}'. Failed to get node information."
            return ResetNodeToDefaultsResultFailure(result_details=details)

        connections = all_info_result.connections

        # FAILURE CHECK: Get parent flow name
        name_to_parent_flow_name = workflow.nodes.name_to_parent_flow_name
        if node_name not in name_to_parent_flow_name:
            details = f"Attempted to reset Node '{node_name}'. Failed to find parent flow name."
            return ResetNodeToDefaultsResultFailure(result_details=details)
        parent_flow_name = name_to_parent_flow_name[node_name]

        # Preserve parent group membership
        parent_group_name = node.parent_group.name if node.parent_group else None

        # TODO: (griptape-nodes) Don't rely on manually copying metadata fields. https://github.com/griptape-ai/griptape-nodes-engine/issues/2862
        # Copy only position and size from original node's metadata to preserve layout.
        # We don't copy the full metadata because it contains instance-specific data that shouldn't be transferred.
        # They go in with the create, so a group the node rejoins holds it at its old spot instead of growing.
        artifact_metadata = all_info_result.metadata
        layout_metadata = {
            key: copy.deepcopy(artifact_metadata[key]) for key in ("position", "size") if key in artifact_metadata
        }

        # FAILURE CHECK: Create new node with temporary name
        temp_node_name = f"{node_name}_temp"
        create_node_request = CreateNodeRequest(
            node_type=node_type,
            specific_library_name=library_name,
            node_name=temp_node_name,
            override_parent_flow_name=parent_flow_name,
            parent_group_name=parent_group_name,
            metadata=layout_metadata,
            create_error_proxy_on_failure=False,
        )
        create_result = self.on_create_node_request(create_node_request, workflow)
        if not isinstance(create_result, CreateNodeResultSuccess):
            details = f"Attempted to reset Node '{node_name}'. Failed to create new node of type '{node_type}'."
            return ResetNodeToDefaultsResultFailure(result_details=details)
        new_node_name = create_result.node_name

        # NON-FATAL: Attempt to reconnect connections
        failed_incoming: list[IncomingConnection] = []
        failed_outgoing: list[OutgoingConnection] = []

        for incoming_connection in connections.incoming_connections:
            connection_request = CreateConnectionRequest(
                source_node_name=incoming_connection.source_node_name,
                source_parameter_name=incoming_connection.source_parameter_name,
                target_node_name=new_node_name,
                target_parameter_name=incoming_connection.target_parameter_name,
            )
            connection_result = self.engine.flow_manager.on_create_connection_request(connection_request, workflow)
            if not isinstance(connection_result, CreateConnectionResultSuccess):
                failed_incoming.append(incoming_connection)

        for outgoing_connection in connections.outgoing_connections:
            connection_request = CreateConnectionRequest(
                source_node_name=new_node_name,
                source_parameter_name=outgoing_connection.source_parameter_name,
                target_node_name=outgoing_connection.target_node_name,
                target_parameter_name=outgoing_connection.target_parameter_name,
            )
            connection_result = self.engine.flow_manager.on_create_connection_request(connection_request, workflow)
            if not isinstance(connection_result, CreateConnectionResultSuccess):
                failed_outgoing.append(outgoing_connection)

        # FAILURE CHECK: Delete source node
        delete_request = DeleteNodeRequest(node_name=node_name)
        delete_result = await self.on_delete_node_request(delete_request, workflow)
        if not isinstance(delete_result, DeleteNodeResultSuccess):
            details = f"Attempted to reset Node '{node_name}'. Failed to delete original node."
            return ResetNodeToDefaultsResultFailure(result_details=details)

        # FAILURE CHECK: Rename new node to original name
        rename_request = RenameObjectRequest(
            object_name=new_node_name, requested_name=node_name, allow_next_closest_name_available=False
        )
        rename_result = self.engine.object_manager.on_rename_object_request(rename_request, workflow)
        if not isinstance(rename_result, RenameObjectResultSuccess):
            details = f"Attempted to reset Node '{node_name}'. Failed to rename new node to original name: {rename_result.result_details}"
            return ResetNodeToDefaultsResultFailure(result_details=details)

        # SUCCESS PATH
        if not failed_incoming and not failed_outgoing:
            details = f"Successfully reset node '{node_name}' to defaults."
            log_level = logging.DEBUG
        else:
            details = f"Successfully reset node '{node_name}' but one or more connections could not be restored."
            if failed_incoming:
                source_node_names = {conn.source_node_name for conn in failed_incoming}
                details += f" Connections FROM the following nodes were not restored: {source_node_names}."
            if failed_outgoing:
                target_node_names = {conn.target_node_name for conn in failed_outgoing}
                details += f" Connections TO the following nodes were not restored: {target_node_names}."
            log_level = logging.WARNING

        return ResetNodeToDefaultsResultSuccess(
            node_name=node_name,
            failed_incoming_connections=failed_incoming,
            failed_outgoing_connections=failed_outgoing,
            result_details=ResultDetails(message=details, level=log_level),
        )

    @handles(ReorderParameterListItemRequest)
    def on_reorder_parameter_list_item_request(  # noqa: C901, PLR0911
        self, request: ReorderParameterListItemRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        """Handle reordering an item within a ParameterList.

        Args:
            request: The reorder request containing the parameter list name and indices
            workflow: The workflow the node is in

        Returns:
            ResultPayload: Success or failure result
        """
        # Get the node
        node_name = request.node_name
        if node_name is None:
            if not workflow.context.has_current_node():
                details = "Attempted to reorder ParameterList item in the Current Context. Failed because the Current Context was empty."
                return ReorderParameterListItemResultFailure(result_details=details)
            node = workflow.context.get_current_node()
            node_name = node.name
        else:
            try:
                node = self.get_node_by_name_in(workflow, node_name)
            except ValueError as err:
                details = f"Attempted to reorder item in ParameterList '{request.parameter_list_name}' on Node '{node_name}'. Failed because the Node could not be found. Error: {err}"
                return ReorderParameterListItemResultFailure(result_details=details)

        # Is the node locked?
        if node.lock:
            details = f"Attempted to reorder item in ParameterList '{request.parameter_list_name}' on Node '{node_name}'. Failed because the Node is locked."
            return ReorderParameterListItemResultFailure(result_details=details)

        # Get the ParameterList
        parameter_list = node.get_parameter_by_name(request.parameter_list_name)
        if parameter_list is None:
            details = f"Attempted to reorder item in ParameterList '{request.parameter_list_name}' on Node '{node_name}'. Failed because the ParameterList could not be found."
            return ReorderParameterListItemResultFailure(result_details=details)

        # Validate it's actually a ParameterList
        if not isinstance(parameter_list, ParameterList):
            details = f"Attempted to reorder item in ParameterList '{request.parameter_list_name}' on Node '{node_name}'. Failed because '{request.parameter_list_name}' is not a ParameterList."
            return ReorderParameterListItemResultFailure(result_details=details)

        if parameter_list.driven_by is not None:
            details = f"Attempted to reorder item in ParameterList '{request.parameter_list_name}' on Node '{node_name}'. Failed because the list follows the order of '{parameter_list.driven_by}', so reorder the items there."
            return ReorderParameterListItemResultFailure(result_details=details)

        # Get child parameters
        children = parameter_list.get_child_parameters()
        list_length = len(children)

        # Validate indices
        if request.from_index < 0 or request.from_index >= list_length:
            details = f"Attempted to reorder item in ParameterList '{request.parameter_list_name}' on Node '{node_name}'. Failed because from_index {request.from_index} is out of range (list has {list_length} items)."
            return ReorderParameterListItemResultFailure(result_details=details)

        if request.to_index < 0 or request.to_index >= list_length:
            details = f"Attempted to reorder item in ParameterList '{request.parameter_list_name}' on Node '{node_name}'. Failed because to_index {request.to_index} is out of range (list has {list_length} items)."
            return ReorderParameterListItemResultFailure(result_details=details)

        # Early-out success: if indices are the same, item is already in correct position
        if request.from_index == request.to_index:
            details = f"Item in ParameterList '{request.parameter_list_name}' on Node '{node_name}' is already at index {request.from_index}. No reordering needed."
            return ReorderParameterListItemResultSuccess(
                result_details=ResultDetails(message=details, level=logging.DEBUG)
            )

        parameter_list.move_child(request.from_index, request.to_index)

        # Mark the node and what follows it as unresolved since the list's order changed
        node.state = NodeResolutionState.UNRESOLVED
        workflow.flows.connections.unresolve_future_nodes(node)

        return ReorderParameterListItemResultSuccess(
            result_details=f"Successfully reordered item in ParameterList '{request.parameter_list_name}' on Node '{node_name}' from index {request.from_index} to {request.to_index}."
        )

    @handles(MoveElementToPositionRequest)
    def on_move_element_to_position_request(  # noqa: C901, PLR0911, PLR0912, PLR0915
        self, request: MoveElementToPositionRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        """Move a parameter or group to a new position among the elements beside it."""
        node_name = request.node_name
        if node_name is None:
            if not workflow.context.has_current_node():
                details = f"Attempted to move '{request.element_name}' in the Current Context. Failed because the Current Context was empty."
                return MoveElementToPositionResultFailure(result_details=details)
            node = workflow.context.get_current_node()
            node_name = node.name
        else:
            try:
                node = self.get_node_by_name_in(workflow, node_name)
            except ValueError as err:
                details = f"Attempted to move '{request.element_name}' on Node '{node_name}'. Failed because the Node could not be found. Error: {err}"
                return MoveElementToPositionResultFailure(result_details=details)

        if node.lock:
            details = (
                f"Attempted to move '{request.element_name}' on Node '{node_name}'. Failed because the Node is locked."
            )
            return MoveElementToPositionResultFailure(result_details=details)

        if isinstance(node, ErrorProxyNode):
            details = f"Attempted to move '{request.element_name}' on Node '{node_name}'. Failed because the Node's library '{node.original_library_name}' did not load."
            return MoveElementToPositionResultFailure(result_details=details)

        element = node.root_ui_element.find_element_by_name(request.element_name)
        if element is None or element is node.root_ui_element:
            details = f"Attempted to move '{request.element_name}' on Node '{node_name}'. Failed because the Node has no parameter or group with that name."
            return MoveElementToPositionResultFailure(result_details=details)

        container = element.parent
        if isinstance(container, ParameterList):
            details = f"Attempted to move '{request.element_name}' on Node '{node_name}'. Failed because it is an item in the list '{container.name}', so reorder it within the list."
            return MoveElementToPositionResultFailure(result_details=details)

        # Only the top level and groups hold elements in an order a saved workflow rebuilds.
        if container is None or (container is not node.root_ui_element and not isinstance(container, ParameterGroup)):
            details = f"Attempted to move '{request.element_name}' on Node '{node_name}'. Failed because it is part of another parameter, so it can't be moved on its own."
            return MoveElementToPositionResultFailure(result_details=details)

        # The node rebuilds its own elements in its own order when a workflow loads, so only elements
        # a user added can keep a new place.
        if not getattr(element, "user_defined", False):
            details = f"Attempted to move '{request.element_name}' on Node '{node_name}'. Failed because it is built in to the node. Only parameters and groups added to the node can be moved."
            return MoveElementToPositionResultFailure(result_details=details)

        if request.destination_group_name and request.to_top_level:
            details = f"Attempted to move '{request.element_name}' on Node '{node_name}'. Failed because both a destination group and the top level were given. Choose one."
            return MoveElementToPositionResultFailure(result_details=details)

        where_given = [
            request.position is not None,
            bool(request.before_element_name),
            bool(request.after_element_name),
        ]
        if where_given.count(True) > 1:
            details = f"Attempted to move '{request.element_name}' on Node '{node_name}'. Failed because more than one of position, before_element_name, and after_element_name was given. Choose one."
            return MoveElementToPositionResultFailure(result_details=details)

        destination = container
        if request.to_top_level:
            destination = node.root_ui_element
        elif request.destination_group_name:
            destination_group = node.root_ui_element.find_element_by_name(request.destination_group_name)
            if not isinstance(destination_group, ParameterGroup):
                details = f"Attempted to move '{request.element_name}' on Node '{node_name}' into '{request.destination_group_name}'. Failed because the Node has no group with that name."
                return MoveElementToPositionResultFailure(result_details=details)
            destination = destination_group

        # With no position and no neighbor, the last place stands in once it is clamped below.
        requested_position = request.position
        if requested_position is None:
            requested_position = len(destination.children)

        neighbor_name = request.before_element_name or request.after_element_name
        if neighbor_name:
            neighbor = node.root_ui_element.find_element_by_name(neighbor_name)
            if neighbor is None or neighbor is node.root_ui_element or neighbor is element:
                details = f"Attempted to move '{request.element_name}' on Node '{node_name}' next to '{neighbor_name}'. Failed because the Node has no other parameter or group with that name."
                return MoveElementToPositionResultFailure(result_details=details)

            neighbor_container = neighbor.parent
            if neighbor_container is None or (
                neighbor_container is not node.root_ui_element and not isinstance(neighbor_container, ParameterGroup)
            ):
                details = f"Attempted to move '{request.element_name}' on Node '{node_name}' next to '{neighbor_name}'. Failed because '{neighbor_name}' is part of another parameter, so nothing can be placed beside it."
                return MoveElementToPositionResultFailure(result_details=details)

            named_destination = request.to_top_level or request.destination_group_name
            if named_destination and destination is not neighbor_container:
                details = f"Attempted to move '{request.element_name}' on Node '{node_name}' next to '{neighbor_name}'. Failed because '{neighbor_name}' is not in the destination that was given."
                return MoveElementToPositionResultFailure(result_details=details)

            destination = neighbor_container
            others = [child for child in destination.children if child is not element]
            requested_position = others.index(neighbor)
            if request.after_element_name:
                requested_position += 1

        if destination is not container:
            return self._move_element_to_other_container(
                request, node_name, element, container, destination, requested_position
            )

        if requested_position < 0:
            details = f"Attempted to move '{request.element_name}' on Node '{node_name}' to position {requested_position}. Failed because the position is out of range. Positions start at 0."
            return MoveElementToPositionResultFailure(result_details=details)

        # A position past the end means the last place.
        position = min(requested_position, len(container.children) - 1)

        if container.children.index(element) == position:
            details = (
                f"'{request.element_name}' on Node '{node_name}' is already at position {position}. No move needed."
            )
            return MoveElementToPositionResultSuccess(
                element_names=[sibling.name for sibling in container.children],
                altered_workflow_state=False,
                result_details=ResultDetails(message=details, level=logging.DEBUG),
            )

        built_in_after = NodeManager._built_in_element_after(container, element, position)
        if built_in_after is not None:
            details = f"Attempted to move '{request.element_name}' on Node '{node_name}' to position {position}. Failed because it would sit ahead of '{built_in_after.name}', which is built in to the node. Elements added to a node always come after the node's own."
            return MoveElementToPositionResultFailure(result_details=details)

        container.move_child_to_position(element, position)

        return MoveElementToPositionResultSuccess(
            element_names=[sibling.name for sibling in container.children],
            altered_workflow_state=True,
            result_details=f"Successfully moved '{request.element_name}' on Node '{node_name}' to position {position}.",
        )

    def _move_element_to_other_container(  # noqa: PLR0913, PLR0917
        self,
        request: MoveElementToPositionRequest,
        node_name: str,
        element: BaseNodeElement,
        container: BaseNodeElement,
        destination: BaseNodeElement,
        requested_position: int,
    ) -> ResultPayload:
        if destination is element or destination in element.find_elements_by_type(BaseNodeElement):
            details = f"Attempted to move '{request.element_name}' on Node '{node_name}' into '{destination.name}'. Failed because a group can't be moved into itself or into a group inside it."
            return MoveElementToPositionResultFailure(result_details=details)

        if requested_position < 0:
            details = f"Attempted to move '{request.element_name}' on Node '{node_name}' to position {requested_position}. Failed because the position is out of range. Positions start at 0."
            return MoveElementToPositionResultFailure(result_details=details)

        # The element is not in the destination yet, so the end of it is a valid place, and a
        # position past the end means that place.
        position = min(requested_position, len(destination.children))
        built_in_after = NodeManager._built_in_element_after(destination, element, position)
        if built_in_after is not None:
            details = f"Attempted to move '{request.element_name}' on Node '{node_name}' to position {position} in '{destination.name}'. Failed because it would sit ahead of '{built_in_after.name}', which is built in to the node. Elements added to a node always come after the node's own."
            return MoveElementToPositionResultFailure(result_details=details)

        container.move_child_to_container(element, destination, position)

        return MoveElementToPositionResultSuccess(
            element_names=[sibling.name for sibling in destination.children],
            altered_workflow_state=True,
            result_details=f"Successfully moved '{request.element_name}' on Node '{node_name}' to position {position} in '{destination.name}'.",
        )

    @handles(UnresolveNodeRequest)
    def on_unresolve_node_request(self, request: UnresolveNodeRequest, workflow: WorkflowRuntime) -> ResultPayload:
        """Mark a single node UNRESOLVED and propagate to downstream nodes."""
        node = workflow.objects.get_as_type(request.node_name, BaseNode)
        if node is None:
            return UnresolveNodeResultFailure(
                result_details=f"Attempted to unresolve Node '{request.node_name}'. Node not found."
            )
        if node.state == NodeResolutionState.RESOLVING:
            return UnresolveNodeResultFailure(
                result_details=f"Attempted to unresolve Node '{request.node_name}'. Node is currently RESOLVING."
            )
        node.make_node_unresolved(current_states_to_trigger_change_event={NodeResolutionState.RESOLVED})
        workflow.flows.connections.unresolve_future_nodes(node)
        return UnresolveNodeResultSuccess(result_details=f"Node '{request.node_name}' marked as unresolved.")
