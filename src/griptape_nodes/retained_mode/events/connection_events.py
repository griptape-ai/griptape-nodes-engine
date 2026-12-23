from dataclasses import dataclass, field

from griptape_nodes.retained_mode.events.base_events import (
    GraphAccessMixin,
    RequestPayload,
    ResultPayloadFailure,
    ResultPayloadSuccess,
    WorkflowAlteredMixin,
    WorkflowNotAlteredMixin,
)
from griptape_nodes.retained_mode.events.payload_registry import PayloadRegistry


@dataclass
@PayloadRegistry.register
class CreateConnectionRequest(RequestPayload, GraphAccessMixin):
    """Create a connection between two node parameters.

    Use when: Connecting node outputs to inputs, building data flow between nodes,
    loading saved workflows. Validates type compatibility and connection rules.

    Args:
        source_parameter_name: Name of the parameter providing the data
        target_parameter_name: Name of the parameter receiving the data
        source_node_name: Name of the source node (None for current context)
        target_node_name: Name of the target node (None for current context)
        initial_setup: Skip setup work when loading from file
        is_node_group_internal: Mark this connection as internal to a node group (for DAG building)

    Results: CreateConnectionResultSuccess | CreateConnectionResultFailure (incompatible types, invalid nodes/parameters)
    """

    source_parameter_name: str
    target_parameter_name: str
    # If node name is None, use the Current Context
    source_node_name: str | None = None
    target_node_name: str | None = None
    # initial_setup prevents unnecessary work when we are loading a workflow from a file.
    initial_setup: bool = False
    # Mark this connection as internal to a node group proxy parameter
    is_node_group_internal: bool = False


@dataclass
class ReplacedConnection:
    """A connection that was deleted to make room for a new one."""

    source_node_name: str
    source_parameter_name: str
    target_node_name: str
    target_parameter_name: str


@dataclass
@PayloadRegistry.register
class CreateConnectionResultSuccess(WorkflowAlteredMixin, ResultPayloadSuccess):
    """Connection created successfully between parameters.

    Args:
        replaced_connection: The existing connection that was deleted to make room for this one,
            because the target input or source output allows only one connection (None if nothing
            was replaced)
    """

    replaced_connection: ReplacedConnection | None = None


@dataclass
@PayloadRegistry.register
class CreateConnectionResultFailure(ResultPayloadFailure):
    """Connection creation failed.

    Common causes: incompatible types, nodes/parameters not found,
    connection already exists, circular dependency.
    """


@dataclass
@PayloadRegistry.register
class DeleteConnectionRequest(RequestPayload, GraphAccessMixin):
    """Delete a connection between two node parameters.

    Use when: Removing unwanted connections, restructuring workflows, disconnecting nodes,
    updating data flow. Cleans up connection state and updates node resolution.

    Args:
        source_parameter_name: Name of the parameter providing the data
        target_parameter_name: Name of the parameter receiving the data
        source_node_name: Name of the source node (None for current context)
        target_node_name: Name of the target node (None for current context)

    Results: DeleteConnectionResultSuccess | DeleteConnectionResultFailure (connection not found, nodes/parameters not found)
    """

    source_parameter_name: str
    target_parameter_name: str
    # If node name is None, use the Current Context
    source_node_name: str | None = None
    target_node_name: str | None = None


@dataclass
@PayloadRegistry.register
class DeleteConnectionResultSuccess(WorkflowAlteredMixin, ResultPayloadSuccess):
    """Connection deleted successfully. Connection state cleaned up."""


@dataclass
@PayloadRegistry.register
class DeleteConnectionResultFailure(ResultPayloadFailure):
    """Connection deletion failed. Common causes: connection not found, nodes/parameters not found."""


@dataclass
@PayloadRegistry.register
class ListConnectionsForNodeRequest(RequestPayload, GraphAccessMixin):
    """List all connections for a specific node.

    Use when: Inspecting node connectivity, building connection visualizations,
    debugging data flow, validating workflow structure.

    Args:
        node_name: Name of the node to list connections for (None for current context)
        include_internal: Whether to include internal connections: the legs between a group and its members, such as the inner leg of a wire into the group through a proxy. Defaults to True.

    Results: ListConnectionsForNodeResultSuccess (with connection lists) | ListConnectionsForNodeResultFailure (node not found)
    """

    # If node name is None, use the Current Context
    node_name: str | None = None
    # Whether to include internal connections to groups (defaults to True for backward compatibility)
    include_internal: bool = True


@dataclass
class IncomingConnection:
    source_node_name: str
    source_parameter_name: str
    target_parameter_name: str


@dataclass
class OutgoingConnection:
    source_parameter_name: str
    target_node_name: str
    target_parameter_name: str


@dataclass
@PayloadRegistry.register
class ListConnectionsForNodeResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Node connections retrieved successfully.

    Args:
        incoming_connections: List of connections feeding into this node
        outgoing_connections: List of connections from this node to others
    """

    incoming_connections: list[IncomingConnection]
    outgoing_connections: list[OutgoingConnection]


@dataclass
@PayloadRegistry.register
class ListConnectionsForNodeResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """Node connections listing failed. Common causes: node not found, no current context."""


@dataclass
@PayloadRegistry.register
class GetParameterSourcesRequest(RequestPayload, GraphAccessMixin):
    """Find the node and output each of a node's inputs really takes its value from.

    Use when: Recording what a node ran with, such as a provenance capture hook walking upstream
    from a saved file. A wire into a group arrives on a proxy parameter the group carries it across
    its edge on, and in a loop pass a copy takes each value from outside the pass through a Start
    node the engine adds. A connection names only the near end of either; this follows them to
    the node the value came from. Sent through the node's workflow (`node.workflow.handle_request`),
    it answers from any thread.

    Inside a loop pass, ask while the pass runs: the engine forgets the pass, and deletes its
    copies, once the pass ends. A source outside the pass is the node as placed, or, for a loop
    nested in another loop's body, the enclosing pass's copy.

    Args:
        node_name: Name of the node whose inputs to look up, such as a loop body's copy.
        parameter_name: The input to look up, or None for every input with a data wire into it. On
            a group, None leaves out the group's proxies, whose values feed its members rather
            than the group.

    Results: GetParameterSourcesResultSuccess | GetParameterSourcesResultFailure (no node or parameter by that name)
    """

    node_name: str
    parameter_name: str | None = None
    # Only the code that asked needs the answer, and a capture hook asks for each node upstream of a save.
    broadcast_result: bool = field(default=False, kw_only=True)


@dataclass
class ProxyHop:
    """A group proxy a value passed through on its way to an input.

    Args:
        group_node_name: The group that carries the proxy, named as it runs: a copy, when the group
            is in a loop pass.
        parameter_name: The proxy parameter on that group.
        placed_group_node_name: The group the artist placed that this group is a copy of, when the
            group is a copy in a loop pass and traces back to one; otherwise None.
    """

    group_node_name: str
    parameter_name: str
    placed_group_node_name: str | None


@dataclass
class ParameterSource:
    """Where one input takes its value from.

    Args:
        target_parameter_name: The input on the node asked about.
        source_node_name: The node the value comes from, named as it runs: a copy, when the source
            is in a loop pass.
        source_parameter_name: The output on that node, or the proxy the value was set on when
            `value_set_on_proxy` is true.
        placed_source_node_name: The node the artist placed that the source is a copy of, when the
            source is a copy in a loop pass and traces back to one; otherwise None.
        value_set_on_proxy: True when no wire feeds the proxy the value arrives through, so the
            value was set on the group's proxy itself, such as one typed in after its outside wire
            was deleted. The source is then the group and that proxy.
        via_proxies: The group proxies the value passed through, nearest the asked node first. It
            leaves out the proxy a value was set on.
    """

    target_parameter_name: str
    source_node_name: str
    source_parameter_name: str
    placed_source_node_name: str | None
    value_set_on_proxy: bool
    via_proxies: list[ProxyHop]


@dataclass
@PayloadRegistry.register
class GetParameterSourcesResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The sources of the node's inputs.

    Args:
        sources: One per data wire into the inputs asked about. An input with no data wire into it
            has none.
    """

    sources: list[ParameterSource]


@dataclass
@PayloadRegistry.register
class GetParameterSourcesResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The sources could not be looked up. Check result_details for the reason."""
