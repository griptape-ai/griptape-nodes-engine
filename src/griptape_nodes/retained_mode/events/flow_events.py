from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, NamedTuple

from griptape_nodes.exe_types.node_types import NodeDependencies
from griptape_nodes.node_library.workflow_registry import LibraryNameAndNodeType, WorkflowShape
from griptape_nodes.retained_mode.events.base_events import (
    GraphAccessMixin,
    RequestPayload,
    ResultPayloadFailure,
    ResultPayloadSuccess,
    WorkflowAlteredMixin,
    WorkflowAlteredReportedMixin,
    WorkflowNotAlteredMixin,
)
from griptape_nodes.retained_mode.events.node_events import (
    SerializedNodeCommands,
    SetLockNodeStateRequest,
    ValueLeftOut,
)
from griptape_nodes.retained_mode.events.payload_registry import PayloadRegistry
from griptape_nodes.retained_mode.events.variable_events import CreateVariableRequest

# Flow-metadata flag marking a flow as a runtime-only artifact the engine must never serialize.
# A flow tagged with ``metadata[TRANSIENT_KEY] = True`` is skipped by the flow serializer, so it is
# never baked into a saved workflow. Used for execution-time artifacts that are recreated on every
# run and torn down after: SubflowWorkflowNode's imported subflows and the per-iteration loop-body
# flows the iterative executor deserializes.
TRANSIENT_KEY = "transient"

# Node-metadata flag on the StartFlow/EndFlow nodes the packager adds around a packaged body. They
# are the packaged flow's boundary: they only pass values in and out, and their parameters are
# added by request. Routing reads it to keep them in the orchestrator, where those parameters
# exist. A Start/End node a user placed carries no flag and is routed like any other node.
PACKAGED_FLOW_BOUNDARY_KEY = "packaged_flow_boundary"


class FlowMetadataExtractionFailureReason(StrEnum):
    """Reasons why flow metadata extraction from image failed."""

    FILE_NOT_FOUND = "file_not_found"
    FILE_READ_ERROR = "file_read_error"
    INVALID_IMAGE_FORMAT = "invalid_image_format"
    NO_FLOW_METADATA = "no_flow_metadata"
    INVALID_BASE64 = "invalid_base64"
    INVALID_PICKLE = "invalid_pickle"
    DESERIALIZATION_FAILED = "deserialization_failed"


@dataclass(kw_only=True)
@PayloadRegistry.register
class CreateFlowRequest(RequestPayload, GraphAccessMixin):
    """Create a new flow (sub-workflow) within a parent flow.

    Use when: Creating sub-workflows, organizing complex workflows into components,
    implementing reusable workflow patterns, building hierarchical workflows.

    Args:
        parent_flow_name: Name of the parent flow to create the new flow within
        flow_name: Name for the new flow (None for auto-generated)
        set_as_new_context: Deprecated and ignored. Name the flow on later requests instead.
        metadata: Initial metadata for the flow

    Results: CreateFlowResultSuccess (with flow name) | CreateFlowResultFailure (parent not found, name conflicts)
    """

    parent_flow_name: str | None
    flow_name: str | None = None
    set_as_new_context: bool = False
    metadata: dict | None = None


@dataclass
@PayloadRegistry.register
class CreateFlowResultSuccess(WorkflowAlteredMixin, ResultPayloadSuccess):
    """Flow created successfully.

    Args:
        flow_name: Name assigned to the new flow
    """

    flow_name: str


@dataclass
@PayloadRegistry.register
class CreateFlowResultFailure(ResultPayloadFailure):
    """Flow creation failed. Common causes: parent flow not found, name conflicts, invalid parameters."""


@dataclass
@PayloadRegistry.register
class ImportWorkflowAsReferencedSubFlowRequest(RequestPayload, GraphAccessMixin):
    """Import a workflow as a referenced sub-flow.

    Use when: Reusing workflows as components, creating modular workflows,
    importing workflow templates, building composite workflows.

    Name the imported workflow by `workflow_id`, by `workflow_name`, or by both when they name the
    same one.

    Results: ImportWorkflowAsReferencedSubFlowResultSuccess (with flow name) | ImportWorkflowAsReferencedSubFlowResultFailure (import error)
    """

    workflow_name: str | None = None
    flow_name: str | None = None  # If None, import into current context flow
    imported_flow_metadata: dict | None = None  # Metadata to apply to the imported flow
    track_as_referenced: bool = True  # If False, the flow serializes as inline content instead of an import command
    workflow_id: str | None = None


@dataclass
@PayloadRegistry.register
class DeleteFlowRequest(RequestPayload, GraphAccessMixin):
    """Delete a flow and all its contents.

    Use when: Removing unused sub-workflows, cleaning up complex workflows,
    implementing flow management features. Cascades to delete all nodes and sub-flows.

    Args:
        flow_name: Name of the flow to delete (None for current context flow)

    Results: DeleteFlowResultSuccess | DeleteFlowResultFailure (flow not found, deletion not allowed)
    """

    # If None is passed, assumes we're deleting the flow in the Current Context.
    flow_name: str | None = None


@dataclass
@PayloadRegistry.register
class DeleteFlowResultSuccess(WorkflowAlteredMixin, ResultPayloadSuccess):
    """Flow deleted successfully. All nodes and sub-flows removed."""


@dataclass
@PayloadRegistry.register
class DeleteFlowResultFailure(ResultPayloadFailure):
    """Flow deletion failed. Common causes: flow not found, no current context, deletion not allowed."""


@dataclass
@PayloadRegistry.register
class ListNodesInFlowRequest(RequestPayload, GraphAccessMixin):
    """List all nodes in a specific flow.

    Use when: Inspecting flow contents, building flow visualizations,
    implementing flow management features, debugging workflow structure.

    Args:
        flow_name: Name of the flow to list nodes from (None for current context flow)
        node_types: Optional list of Python class names to filter by (e.g. ["StartFlow", "Agent"]).
            None returns all nodes.

    Results: ListNodesInFlowResultSuccess (with node names) | ListNodesInFlowResultFailure (flow not found)
    """

    # If None is passed, assumes we're using the flow in the Current Context.
    flow_name: str | None = None
    node_types: list[str] | None = None


@dataclass
@PayloadRegistry.register
class ListNodesInFlowResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Flow nodes listed successfully.

    Args:
        node_names: List of node names in the flow
    """

    node_names: list[str]


@dataclass
@PayloadRegistry.register
class ListNodesInFlowResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """Flow nodes listing failed. Common causes: flow not found, no current context."""


@dataclass
class FlowSummaryNode:
    """One node in a flow summary.

    Args:
        name: Node name, the value to pass as `node_name` in other requests
        type: Node type name
        library: Name of the library the node type comes from
        group: Name of the node group (such as a loop) the node sits in, or None at the top level
        values: Values the user set: settable, unconnected inputs and properties whose value
            differs from the parameter's default. Runtime objects such as artifacts are shown as
            "<TypeName>", and long text and long lists are shortened. A ParameterList lists only
            the items not fed by a connection, as {item parameter name: value}.
        multi_inputs: Names of the node's ParameterList inputs. Each item of one is its own
            parameter, so a connection into an item names the item's parameter.
        position: Editor position as {"x": ..., "y": ...}, or None if the node has none. For a node
            in a group it is relative to the group's top-left corner, not to the canvas.
        size: The box the node takes on the canvas as {"width": ..., "height": ...}. A group's is
            its drawn size, or the box around its members when it has none.
        size_estimated: True when the editor has not measured the node, so `size` is an estimate
            from its visible parameters (for a group: from its members).
        position_relative_to_group: True when `position` is relative to `group` rather than to
            the canvas.
        is_group: True when the node is a group that holds other nodes.
        color: A group's color as the editor draws it (`metadata["color"]`, such as "#10b981"), or
            None for other nodes and for groups left at the editor's default.
    """

    name: str
    type: str
    library: str
    group: str | None
    values: dict[str, Any]
    multi_inputs: list[str]
    position: dict[str, float] | None
    size: dict[str, float] | None = None
    size_estimated: bool = False
    position_relative_to_group: bool = False
    is_group: bool = False
    color: str | None = None


@dataclass
class FlowSummaryConnection:
    """One connection in a flow summary, each end written as "<node name>.<parameter name>".

    A connection that crosses into or out of a node group passes through a proxy parameter on the
    group, named after the parameter it stands in for, so it appears as two connections: one to the
    group and one from it.
    """

    source: str
    target: str


@dataclass
@PayloadRegistry.register
class GetFlowSummaryRequest(RequestPayload, GraphAccessMixin):
    """Summarize a flow's nodes, the values set on them, and their connections, in one call.

    Use when: planning an edit to a workflow the user already has open, or checking what is in
    a flow before adding to it. One call replaces ListNodesInFlowRequest followed by
    GetAllNodeInfoRequest per node, and leaves out outputs, run results, and UI state. Read-only.
    For a parameter's full details, follow up with GetAllNodeInfoRequest.

    Args:
        flow_name: Name of the flow to summarize (None for the current context flow)

    Results: GetFlowSummaryResultSuccess (with the summary) | GetFlowSummaryResultFailure (flow not found, no current context)
    """

    flow_name: str | None = None


@dataclass
@PayloadRegistry.register
class GetFlowSummaryResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Flow summary retrieved successfully.

    Args:
        workflow_name: Name of the current workflow, or None when no workflow is open
        flow_name: Name of the summarized flow
        nodes: The flow's nodes in the order they were added, each node group followed by its members
        connections: Connections between those nodes, data and control
    """

    workflow_name: str | None
    flow_name: str
    nodes: list[FlowSummaryNode]
    connections: list[FlowSummaryConnection]


@dataclass
@PayloadRegistry.register
class GetFlowSummaryResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """Flow summary failed. Common causes: flow not found, no current context."""


@dataclass
class CanvasLayoutWall:
    """A column of a group's own parameter rows, down its left or right wall, in canvas coordinates.

    Args:
        side: "left" for the group's inputs, "right" for its outputs
        x: Left edge on the canvas
        y: Top edge on the canvas
        width: Width on the canvas
        height: Height on the canvas
        rows: How many parameter rows the column holds
    """

    side: str
    x: float
    y: float
    width: float
    height: float
    rows: int


@dataclass
class CanvasLayoutBox:
    """Where one node sits on the canvas, in canvas coordinates.

    Unlike a node's `metadata["position"]`, which is relative to its group, `x` and `y` here are
    absolute: the group's position is already added in.

    Args:
        name: Node name
        type: Node type name
        x: Left edge on the canvas
        y: Top edge on the canvas
        width: Width on the canvas
        height: Height on the canvas
        group: Name of the group the node sits in directly, or None at the top level
        is_group: True when the node is a group; its box is the frame around its members
        is_note: True when the node is a Note
        size_estimated: True when the editor has not measured the node, so its size is an estimate
        walls: For a subflow or loop group, the columns down its left and right walls where it draws its
            own parameter rows, in canvas coordinates; its members belong beside them. Empty for other nodes
        color: A group's color (`metadata["color"]`), or None for other nodes and default-colored groups
    """

    name: str
    type: str
    x: float
    y: float
    width: float
    height: float
    group: str | None
    is_group: bool
    is_note: bool
    size_estimated: bool
    walls: list[CanvasLayoutWall] = field(default_factory=list)
    color: str | None = None


class CanvasLayoutProblemKind(StrEnum):
    """What is wrong with part of a canvas layout."""

    # Two boxes at the same level (top level, or directly inside the same group) cover each other.
    OVERLAP = "overlap"
    # A node in a group reaches past the edge of the group's box.
    OUTSIDE_GROUP = "outside_group"
    # A node in a subflow or loop group covers the parameter rows the group draws down its walls.
    COVERS_GROUP_PARAMETERS = "covers_group_parameters"


@dataclass
class CanvasLayoutProblem:
    """One thing on the canvas that a person would see as a mistake.

    Args:
        kind: What is wrong
        node_names: The nodes involved: the two overlapping nodes, or the node outside its group
        group: The group the problem is inside, or None at the top level
        description: The problem in a sentence, with the distances involved
    """

    kind: CanvasLayoutProblemKind
    node_names: list[str]
    group: str | None
    description: str


@dataclass
@PayloadRegistry.register
class GetCanvasLayoutRequest(RequestPayload, GraphAccessMixin):
    """Check how a flow looks on the canvas: every node's box in canvas coordinates, and the layout problems.

    Use when: you have moved, grouped, or added nodes and want to confirm the result reads well
    before you finish. Reports boxes that overlap at the same level, and nodes in a group that
    reach past the group's box. Fix what it reports, then check again. Read-only.

    Boxes use the editor's measured sizes, or estimates for nodes it has not drawn yet. Group
    members are reported at their canvas position, with their group's position added in.

    Args:
        flow_name: Name of the flow to check (None for the current context flow)

    Results: GetCanvasLayoutResultSuccess (boxes and problems) | GetCanvasLayoutResultFailure (flow not found, no current context)
    """

    flow_name: str | None = None


@dataclass
@PayloadRegistry.register
class GetCanvasLayoutResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Canvas layout checked.

    Args:
        flow_name: Name of the checked flow
        boxes: Every node's box, each group followed by its members
        problems: Layout problems found; empty when the layout is clean
    """

    flow_name: str
    boxes: list[CanvasLayoutBox]
    problems: list[CanvasLayoutProblem]


@dataclass
@PayloadRegistry.register
class GetCanvasLayoutResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """Canvas layout check failed. Common causes: flow not found, no current context."""


# We have two different ways to list flows:
# 1. ListFlowsInFlowRequest - List flows in a specific flow, or if parent_flow_name=None, list canvas/top-level flows
# 2. ListFlowsInCurrentContext - List flows in whatever flow is at the top of the Current Context
# These are separate classes to avoid ambiguity and to catch incorrect usage at compile time.
# It was implemented this way to maintain backwards compatibility with the editor.
@dataclass
@PayloadRegistry.register
class ListFlowsInCurrentContextRequest(RequestPayload, GraphAccessMixin):
    pass


@dataclass
@PayloadRegistry.register
class ListFlowsInCurrentContextResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    flow_names: list[str]


@dataclass
@PayloadRegistry.register
class ListFlowsInCurrentContextResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    pass


@dataclass
class NodePosition:
    """Resulting editor position for a node in AutoLayoutFlowResultSuccess."""

    node_name: str
    x: float
    y: float


@dataclass
@PayloadRegistry.register
class AutoLayoutFlowRequest(RequestPayload, GraphAccessMixin):
    """Arrange nodes in a flow so data reads left to right without overlaps.

    Use when: you have built or changed a graph (nodes and connections) and want it readable in
    the editor without computing pixel positions yourself.

    - Building a workflow from scratch, or the user asks to re-arrange everything: omit
      `node_names` and the whole flow is laid out.
    - Adding nodes to an existing workflow: pass `node_names` with only the nodes you created.
      Every other node stays exactly where it is. Each group of new nodes wired to each other goes
      after the existing nodes that feed it and before the ones it feeds, reading left to right or
      top to bottom like the nodes around it, in the nearest free spot. Never re-arrange a
      workflow the user arranged by hand unless they ask.

    Each node goes in a column after the nodes that feed it, and nodes in a column are ordered to
    keep wires from crossing. Spacing uses each node's real size (`metadata["size"]`), or an
    estimate from its visible parameters when the editor hasn't measured it yet. A group is one box
    at its drawn size, and its nodes move with it. A whole-flow layout also arranges the nodes inside
    each group. Nodes inside a group that you name in `node_names` are arranged inside their group,
    and the group grows to hold them; their positions are relative to the group. Nodes in a
    subflow group (such as a loop group) live in the group's subflow: pass that flow as `flow_name`.
    Writes `metadata["position"] = {"x", "y"}` for each moved node and leaves other metadata keys alone.

    Args:
        flow_name: Flow to lay out. Defaults to the current-context flow.
        node_names: Only move these nodes. None (the default) lays out every node in the flow.
            If any name isn't a node in the flow, the request fails and nothing moves.
        origin_x: X coordinate of the left edge of the first column for a whole-flow layout.
            Ignored when `node_names` is set and the flow has other nodes.
        origin_y: Y coordinate of the top of the first row for a whole-flow layout. Ignored when
            `node_names` is set and the flow has other nodes.
        layer_spacing: Gap in editor pixels between the right edge of one column's widest node
            and the left edge of the next column.
        row_spacing: Gap in editor pixels between the bottom of one node and the top of the node
            below it.

    Results: AutoLayoutFlowResultSuccess (with the moved nodes' final positions) | AutoLayoutFlowResultFailure
    """

    flow_name: str | None = None
    node_names: list[str] | None = None
    origin_x: float = 0.0
    origin_y: float = 0.0
    layer_spacing: float = 250.0
    row_spacing: float = 150.0


@dataclass
@PayloadRegistry.register
class AutoLayoutFlowResultSuccess(WorkflowAlteredMixin, ResultPayloadSuccess):
    """Auto-layout applied.

    Args:
        flow_name: Flow that was laid out.
        positioned_nodes: Final (node_name, x, y) for every node that moved. Ordered by column
            then by row within a column so callers can reason about the visual shape.
    """

    flow_name: str
    positioned_nodes: list[NodePosition] = field(default_factory=list)


@dataclass
@PayloadRegistry.register
class AutoLayoutFlowResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """Auto-layout failed. Common causes: no flow in current context, named flow not found, unknown node name."""


# Gives a list of the flows directly parented by the node specified.
@dataclass
@PayloadRegistry.register
class ListFlowsInFlowRequest(RequestPayload, GraphAccessMixin):
    # Pass in None to get the canvas.
    parent_flow_name: str | None = None


@dataclass
@PayloadRegistry.register
class ListFlowsInFlowResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    flow_names: list[str]


@dataclass
@PayloadRegistry.register
class ListFlowsInFlowResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    pass


@dataclass
@PayloadRegistry.register
class GetTopLevelFlowRequest(RequestPayload, GraphAccessMixin):
    pass


@dataclass
@PayloadRegistry.register
class GetTopLevelFlowResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    flow_name: str | None


class SerializedConnectionKey(NamedTuple):
    """Identifies one serialized connection, so a Flow and its ancestors agree on which edge it is.

    A Flow's serialized connections include every connection from the Flows beneath it, so an edge
    crossing N nesting levels is reported N+1 times. Both halves of the round trip — rebuilding a
    saved Flow and generating a workflow file from one — need to act on each edge exactly once, and
    they need to agree on what "the same edge" means, hence one shared key.
    """

    source_node_uuid: SerializedNodeCommands.NodeUUID
    source_parameter_name: str
    target_node_uuid: SerializedNodeCommands.NodeUUID
    target_parameter_name: str


# A Flow's state can be serialized into a sequence of commands that the engine then runs.
@dataclass
class SerializedFlowCommands:
    """Represents the serialized commands for a flow, including the nodes and their connections.

    Useful for save/load, copy/paste, etc.

    Attributes:
        flow_initialization_command (CreateFlowRequest | ImportWorkflowAsReferencedSubFlowRequest | None): Command to initialize the flow that contains all of this.
            Can be CreateFlowRequest for standalone flows, ImportWorkflowAsReferencedSubFlowRequest for referenced workflows,
            or None to deserialize into whatever Flow is in the Current Context.
        serialized_node_commands (list[SerializedNodeCommands]): List of serialized commands for nodes.
            Handles creating all of the nodes themselves, along with configuring them. Does NOT set Parameter values,
            which is done as a separate step.
        serialized_connections (list[SerializedFlowCommands.IndirectConnectionSerialization]): List of serialized connections.
            Creates the connections between Nodes.
        unique_parameter_uuid_to_values (dict[SerializedNodeCommands.UniqueParameterValueUUID, Any]): Records the unique Parameter values used by the Flow.
        set_parameter_value_commands (dict[SerializedNodeCommands.NodeUUID, list[SerializedNodeCommands.IndirectSetParameterValueCommand]]): List of commands
            to set parameter values, keyed by node UUID, during deserialization.
        sub_flows_commands (list["SerializedFlowCommands"]): List of sub-flow commands. Cascades into sub-flows within this serialization.
        node_dependencies (NodeDependencies): Aggregated dependencies from all nodes in this flow and its sub-flows.
            Includes referenced workflows, static files, Python imports, and libraries. Used for workflow packaging,
            dependency resolution, and deployment planning.
        node_types_used (set[LibraryNameAndNodeType]): Set of all node types used in this flow and its sub-flows.
            Each entry contains the library name and node type name pair, used for tracking which node types are utilized.
    """

    @dataclass
    class IndirectConnectionSerialization:
        """Companion class to create connections from node IDs in a serialization, since we can't predict the names.

        These are UUIDs referencing into the serialized_node_commands we maintain.

        Attributes:
            source_node_uuid (SerializedNodeCommands.NodeUUID): UUID of the source node, as stored within the serialization.
            source_parameter_name (str): Name of the source parameter.
            target_node_uuid (SerializedNodeCommands.NodeUUID): UUID of the target node.
            target_parameter_name (str): Name of the target parameter.
        """

        source_node_uuid: SerializedNodeCommands.NodeUUID
        source_parameter_name: str
        target_node_uuid: SerializedNodeCommands.NodeUUID
        target_parameter_name: str

        def key(self) -> SerializedConnectionKey:
            """Identify this connection independently of which Flow reported it.

            Returns:
                The key naming this edge's two endpoints
            """
            return SerializedConnectionKey(
                source_node_uuid=self.source_node_uuid,
                source_parameter_name=self.source_parameter_name,
                target_node_uuid=self.target_node_uuid,
                target_parameter_name=self.target_parameter_name,
            )

    @dataclass
    class SerializedVariableCommand:
        """Companion class to recreate a Variable during deserialization, pulling its value from the unique-values pool.

        Attributes:
            create_variable_command (CreateVariableRequest): The base create-variable command.
                The ``value`` field on this command is ignored during AST generation — the generated script
                substitutes the value from ``top_level_unique_values_dict[<unique_value_uuid>]`` instead.
            unique_value_uuid (SerializedNodeCommands.UniqueParameterValueUUID): The UUID into the
                unique values dictionary for this variable's value. Shares the pool with parameter values.
        """

        create_variable_command: CreateVariableRequest
        unique_value_uuid: SerializedNodeCommands.UniqueParameterValueUUID

    flow_initialization_command: CreateFlowRequest | ImportWorkflowAsReferencedSubFlowRequest | None
    serialized_node_commands: list[SerializedNodeCommands]
    serialized_connections: list[IndirectConnectionSerialization]
    unique_parameter_uuid_to_values: dict[SerializedNodeCommands.UniqueParameterValueUUID, Any]
    set_parameter_value_commands: dict[
        SerializedNodeCommands.NodeUUID, list[SerializedNodeCommands.IndirectSetParameterValueCommand]
    ]
    set_lock_commands_per_node: dict[SerializedNodeCommands.NodeUUID, SetLockNodeStateRequest]
    sub_flows_commands: list[SerializedFlowCommands]
    node_dependencies: NodeDependencies
    node_types_used: set[LibraryNameAndNodeType]
    flow_name: str | None = None
    serialized_variable_commands: list[SerializedVariableCommand] = field(default_factory=list)


@dataclass
@PayloadRegistry.register
class SerializeFlowToCommandsRequest(RequestPayload, GraphAccessMixin):
    """Request payload to serialize a flow into a sequence of commands.

    Attributes:
        flow_name (str | None): The name of the flow to serialize. If None is passed, assumes we're serializing the flow in the Current Context.
        include_create_flow_command (bool): If set to False, this will omit the CreateFlow call from the serialized flow object.
            This can be useful so that the contents of a flow can be deserialized into an existing flow instead of creating a new one and deserializing the nodes into that.
            Copy/paste can make use of this.
        include_run_results (bool): If set to False, leaves out what a run produced: every node is written as
            unresolved, without its output values.
    """

    broadcast_result: bool = False
    flow_name: str | None = None
    include_create_flow_command: bool = True
    include_run_results: bool = True


@dataclass
@PayloadRegistry.register
class SerializeFlowToCommandsResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The flow's commands.

    Args:
        serialized_flow_commands: The commands that build the flow.
        values_left_out: Parameter values the commands could not hold, because they have no plain-data
            form. A caller that writes the commands to a file warns of each.
    """

    serialized_flow_commands: SerializedFlowCommands
    values_left_out: list[ValueLeftOut] = field(default_factory=list)


@dataclass
@PayloadRegistry.register
class SerializeFlowToCommandsResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    pass


@dataclass
@PayloadRegistry.register
class DeserializeFlowFromCommandsRequest(RequestPayload, GraphAccessMixin):
    """Build the nodes, connections and values a set of flow commands holds.

    Args:
        serialized_flow_commands: The commands to build from.
        existing_nodes: Nodes already in the workflow that the commands' connections may name, by
            node UUID, mapped to the node's name. The commands build only their own nodes, and
            connect them to these.
    """

    serialized_flow_commands: SerializedFlowCommands
    existing_nodes: dict[SerializedNodeCommands.NodeUUID, str] = field(default_factory=dict)


@dataclass
@PayloadRegistry.register
class DeserializeFlowFromCommandsResultSuccess(WorkflowAlteredMixin, ResultPayloadSuccess):
    flow_name: str
    node_name_mappings: dict[str, str] = field(default_factory=dict)  # original_name -> deserialized_name


@dataclass
@PayloadRegistry.register
class DeserializeFlowFromCommandsResultFailure(ResultPayloadFailure):
    pass


@dataclass
@PayloadRegistry.register
class ExtractFlowCommandsFromImageMetadataRequest(RequestPayload, GraphAccessMixin):
    """Extract flow commands from PNG image metadata.

    This request reads a PNG image file, extracts the embedded workflow metadata
    (specifically the gtn_flow_commands field), decodes it, and returns the
    SerializedFlowCommands object. Images saved by earlier engines, which stored it as
    pickle, still load. Optionally, it can automatically deserialize the flow by calling
    DeserializeFlowFromCommandsRequest.

    Use when: Loading flow commands from an exported image, inspecting workflow
    structure before deserialization, extracting flows shared as PNG files.

    Args:
        file_url_or_path: Path to the PNG image file (absolute or relative) or URL
        deserialize: If True, automatically deserialize the flow after extraction (default: False)

    Results:
        ExtractFlowCommandsFromImageMetadataResultSuccess - Commands extracted (and optionally deserialized)
        ExtractFlowCommandsFromImageMetadataResultFailure - Extraction or deserialization failed
    """

    file_url_or_path: str
    deserialize: bool = False


@dataclass(kw_only=True)
@PayloadRegistry.register
class ExtractFlowCommandsFromImageMetadataResultSuccess(WorkflowAlteredReportedMixin, ResultPayloadSuccess):
    """Flow commands extracted successfully from image metadata.

    An image without embedded flow commands is still a success: the image simply
    carries no workflow payload, which is a valid state. In that case
    serialized_flow_commands is None.

    Args:
        serialized_flow_commands: The extracted and decoded SerializedFlowCommands object, or None if the image has no embedded flow commands
        flow_name: Name of the deserialized flow (only present if deserialize=True)
        node_name_mappings: Mapping from original to deserialized node names (only present if deserialize=True)
    """

    serialized_flow_commands: SerializedFlowCommands | None = None
    flow_name: str | None = None
    node_name_mappings: dict[str, str] = field(default_factory=dict)


@dataclass
@PayloadRegistry.register
class ExtractFlowCommandsFromImageMetadataResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """Flow commands extraction failed.

    Args:
        file_path: The file path that was attempted (for error context)
    """

    file_path: str


@dataclass
@PayloadRegistry.register
class GetFlowDetailsRequest(RequestPayload, GraphAccessMixin):
    """Request payload to get detailed information about a flow.

    This provides metadata about a flow including its reference status and parent hierarchy,
    useful for editor integration to display flows appropriately.

    Attributes:
        flow_name (str | None): The name of the flow to get details for. If None is passed,
            assumes we're getting details for the flow in the Current Context.
    """

    # If None is passed, assumes we're getting details for the flow in the Current Context.
    flow_name: str | None = None


@dataclass
@PayloadRegistry.register
class GetFlowDetailsResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Success result containing flow details.

    Attributes:
        referenced_workflow_name (str | None): The name of the workflow that was
            imported to create this flow. None if this flow was created standalone.
        parent_flow_name (str | None): The name of the parent flow, or None if this is a
            top-level flow.
    """

    referenced_workflow_name: str | None
    parent_flow_name: str | None
    flow_type: str | None


@dataclass
@PayloadRegistry.register
class GetFlowDetailsResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """Failure result when flow details cannot be retrieved.

    This occurs when the specified flow doesn't exist, the current context is empty
    (when flow_name is None), or there are issues with the flow's parent mapping.
    """


@dataclass
@PayloadRegistry.register
class GetFlowMetadataRequest(RequestPayload, GraphAccessMixin):
    """Get metadata associated with a flow.

    Use when: Retrieving flow layout information, getting custom flow properties,
    implementing flow management features, debugging flow state.

    Results: GetFlowMetadataResultSuccess (with metadata dict) | GetFlowMetadataResultFailure (flow not found)
    """

    # If None is passed, assumes we're using the Flow in the Current Context
    flow_name: str | None = None


@dataclass
@PayloadRegistry.register
class GetFlowMetadataResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Flow metadata retrieved successfully.

    Args:
        metadata: Dictionary containing flow metadata
    """

    metadata: dict


@dataclass
@PayloadRegistry.register
class GetFlowMetadataResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """Flow metadata retrieval failed. Common causes: flow not found, no current context."""


@dataclass
@PayloadRegistry.register
class SetFlowMetadataRequest(RequestPayload, GraphAccessMixin):
    """Set metadata associated with a flow.

    Use when: Updating flow layout information, storing custom flow properties,
    implementing flow management features, saving flow state.

    Args:
        metadata: Keys to set. Keys it leaves out keep their values.
        flow_name: Name of the flow to update (None for the current context flow)
        remove_keys: Keys to remove from the flow's metadata

    Results: SetFlowMetadataResultSuccess | SetFlowMetadataResultFailure (flow not found, metadata error)
    """

    metadata: dict
    # If None is passed, assumes we're using the Flow in the Current Context
    flow_name: str | None = None
    remove_keys: list[str] = field(default_factory=list)


@dataclass
@PayloadRegistry.register
class SetFlowMetadataResultSuccess(WorkflowAlteredReportedMixin, ResultPayloadSuccess):
    """Flow metadata updated successfully.

    `altered_workflow_state` is False when the flow already had the metadata.
    """


@dataclass
@PayloadRegistry.register
class SetFlowMetadataResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """Flow metadata update failed. Common causes: flow not found, no current context, invalid metadata."""


# Type aliases for parameter mapping clarity
SanitizedParameterName = str  # What appears in the serialized flow
OriginalNodeName = str  # Original node name (can have spaces, dots, etc.)
OriginalParameterName = str  # Original parameter name
PackagedNodeName = str  # Name of Start/End node in packaged flow


class OriginalNodeParameter(NamedTuple):
    """Represents the original source of a parameter before sanitization."""

    node_name: OriginalNodeName
    parameter_name: OriginalParameterName


class PassthroughConnection(NamedTuple):
    """A data connection whose source and target both stay outside the package.

    Neither end is a packaged node, so the connection analysis never sees it. The packaged flow
    carries its value instead: the StartFlow node gets a parameter for the target, mapped to
    (target_node_name, target_parameter_name) like any other incoming boundary connection; the
    EndFlow node gets a parameter for the source, mapped to (source_node_name,
    source_parameter_name) like any other outgoing one; and the two are connected inside the flow.
    A loop uses this for a wire from its start node straight into its end node.
    """

    source_node_name: OriginalNodeName
    source_parameter_name: OriginalParameterName
    target_node_name: OriginalNodeName
    target_parameter_name: OriginalParameterName


class PackagedNodeParameterMapping(NamedTuple):
    """Parameter mappings for a packaged node (Start or End)."""

    node_name: PackagedNodeName  # Name of the packaged node (e.g., "Start_Package_MultiNode")
    parameter_mappings: dict[SanitizedParameterName, OriginalNodeParameter]  # Parameter name -> original node/param


class ParameterNameMapping(NamedTuple):
    """Maps a sanitized parameter name back to its original node and parameter."""

    output_sanitized_parameter_name: SanitizedParameterName
    original: OriginalNodeParameter


@dataclass
@PayloadRegistry.register
class PackageNodesAsSerializedFlowRequest(RequestPayload, GraphAccessMixin):
    """Package multiple nodes as a complete flow with artificial start and end nodes.

    Creates a serialized flow where:
    - Start node has output parameters matching all selected nodes' incoming connections
    - All selected nodes maintain their existing connections between each other
    - End node has input parameters matching all selected nodes' outgoing connections
    - Flow structure: Start → [Selected Nodes with internal connections] → End

    Use when: Creating complex reusable components, exporting node groups for templates,
    building multi-step sub-workflows, packaging interconnected functionality.

    Args:
        node_names: List of node names to package as a flow (empty list will create StartFlow→EndFlow only with warning)
        start_node_type: Node type name for the artificial start node (None or omitted defaults to "StartFlow")
        end_node_type: Node type name for the artificial end node (None or omitted defaults to "EndFlow")
        start_node_library_name: Library name containing the start node (defaults to "Griptape Nodes Library")
        end_node_library_name: Library name containing the end node (defaults to "Griptape Nodes Library")
        entry_control_node_name: Name of the node that should receive the control flow entry (required if entry_control_parameter_name specified)
        entry_control_parameter_name: Name of the control parameter on the entry node (None for auto-detection of first available control parameter)
        output_parameter_prefix: Prefix for parameter names on the generated end node to avoid collisions (defaults to "packaged_node_")
        node_group_name: Name of the SubflowNodeGroup being packaged, if any
        passthrough_connections: Data connections whose source and target are both outside the package. Each is carried from the StartFlow node to the EndFlow node inside the packaged flow.

    Results: PackageNodesAsSerializedFlowResultSuccess (with serialized flow and node name mapping) | PackageNodesAsSerializedFlowResultFailure
    """

    # List of node names to package (empty list creates StartFlow→EndFlow only with warning)
    node_names: list[str] = field(default_factory=list)
    start_node_type: str | None = None
    end_node_type: str | None = None
    start_node_library_name: str = "Griptape Nodes Library"
    end_node_library_name: str = "Griptape Nodes Library"
    entry_control_node_name: str | None = None
    entry_control_parameter_name: str | None = None
    output_parameter_prefix: str = "packaged_node_"
    node_group_name: str | None = None  # Name of the SubflowNodeGroup if packaging a group
    # Data connections with both ends outside the package, carried StartFlow -> EndFlow inside it
    passthrough_connections: list[PassthroughConnection] = field(default_factory=list)


@dataclass
@PayloadRegistry.register
class PackageNodesAsSerializedFlowResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Multiple nodes successfully packaged as serialized flow.

    Args:
        serialized_flow_commands: The complete serialized flow with StartFlow, selected nodes with preserved connections, and EndFlow
        workflow_shape: The workflow shape defining inputs and outputs for external callers
        packaged_node_names: List of node names that were included in the package
        parameter_name_mappings: List of parameter mappings for packaged nodes.
            Index 0 = Start node mappings, Index 1 = End node mappings.
            Each entry contains the node name and its parameter mappings.
    """

    serialized_flow_commands: SerializedFlowCommands
    workflow_shape: WorkflowShape
    packaged_node_names: list[str]
    parameter_name_mappings: list[PackagedNodeParameterMapping]


@dataclass
@PayloadRegistry.register
class PackageNodesAsSerializedFlowResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """Multiple nodes packaging failed.

    Common causes: one or more nodes not found, no current context, serialization error,
    entry control node/parameter not found, connection analysis failed.
    """
