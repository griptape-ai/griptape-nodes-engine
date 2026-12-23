from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any

from griptape_nodes.exe_types.core_types import (
    ControlParameter,
    ControlParameterInput,
    ControlParameterOutput,
    Parameter,
    ParameterMode,
    ParameterTypeBuiltin,
    Trait,
)
from griptape_nodes.exe_types.flow import ControlFlow
from griptape_nodes.exe_types.node_groups.base_node_group import BaseNodeGroup
from griptape_nodes.exe_types.node_types import (
    ISOLATED_EXECUTION,
    LEGACY_PRIVATE_EXECUTION,
    LOCAL_EXECUTION,
    get_library_names_with_publish_handlers,
)
from griptape_nodes.exe_types.param_components.subflow_execution_component import SubflowExecutionComponent
from griptape_nodes.retained_mode.events.connection_events import (
    CreateConnectionRequest,
    DeleteConnectionRequest,
    DeleteConnectionResultSuccess,
)
from griptape_nodes.retained_mode.events.execution_events import (
    StartLocalSubflowRequest,
    StartLocalSubflowResultFailure,
)
from griptape_nodes.retained_mode.events.failure_tree import FailureTreeError, GroupFailure
from griptape_nodes.retained_mode.events.flow_events import (
    CreateFlowRequest,
    CreateFlowResultSuccess,
    DeleteFlowRequest,
    DeleteFlowResultFailure,
)
from griptape_nodes.retained_mode.events.node_events import (
    MoveNodeToNewFlowRequest,
    MoveNodeToNewFlowResultSuccess,
)
from griptape_nodes.retained_mode.events.parameter_events import (
    AddParameterToNodeRequest,
    AddParameterToNodeResultSuccess,
    RemoveParameterFromNodeRequest,
)
from griptape_nodes.traits.options import Options

if TYPE_CHECKING:
    from griptape_nodes.exe_types.connections import Connections
    from griptape_nodes.exe_types.node_types import BaseNode, Connection

logger = logging.getLogger("griptape_nodes")

NODE_GROUP_FLOW = "NodeGroupFlow"
# Name which of the group's parameters sit on its left and right rail. Semantically
# these are sets, not lists (list only for serialization): the editor only ever tests
# parameter membership.
# NOTE: excluding a parameter from both lists effectively hides it in the UI.
LEFT_PARAMETERS_KEY = "left_parameters"
RIGHT_PARAMETERS_KEY = "right_parameters"


class NodeGroupMembershipError(Exception):
    """A group could not take on or release a node.

    Changing a subflow group's membership means moving nodes between Flows, and any of those moves
    can be refused. Raising this specific type lets the rollback paths catch exactly the failures
    the moves report, rather than every ValueError coming out of the request handlers they call
    into. The message is user-facing and reaches the editor as the reason the change was refused,
    so phrase it as "Attempted to X. Failed because Y."
    """


class SubflowNodeGroup(BaseNodeGroup, ABC):
    """Abstract base class for subflow node groups.

    Proxy node that represents a group of nodes during DAG execution.

    This node acts as a single execution unit for a group of nodes that should
    be executed in parallel. When the DAG executor encounters this proxy node,
    it passes the entire NodeGroup to the NodeExecutor which handles parallel
    execution of all grouped nodes.

    The proxy node has parameters that mirror the external connections to/from
    the group, allowing it to seamlessly integrate into the DAG structure.
    """

    # The proxy parameters this group made for connections into and out of it, which it removes once
    # no connection runs through them.
    _proxy_parameter_names: set[str]
    # The proxy parameters whose two connections this group is making, which it keeps meanwhile.
    _proxy_parameters_being_wired: set[str]

    def __init__(
        self,
        name: str,
        metadata: dict[Any, Any] | None = None,
        control_in: ControlParameterInput | None = None,
        control_out: ControlParameterOutput | None = None,
        *,
        inner_control_ports: bool = True,
    ) -> None:
        """Build the group with one entry port and one exit port.

        Args:
            name: The node name.
            metadata: Saved node metadata, if rebuilding from a workflow.
            control_in: The entry port. Defaults to ``group_exec_in`` ("Flow In"). A subclass whose
                entry means something more specific passes its own labelled port, as ControlNode's
                ``input_control_name`` does, rather than adding a second pair.
            control_out: The exit port. Defaults to ``group_exec_out`` ("Flow Out").
            inner_control_ports: Whether to add On Start / Group Complete, the ports a member's control
                wire uses inside the group. A group with its own inner control ports (a loop's On Each /
                Loop Complete) or whose inner control inputs mean something else (a retry's Done /
                Continue) passes False and sets ``inner_entry`` / ``inner_exit`` itself, or leaves them None.
        """
        super().__init__(name, metadata)
        self._dedupe_side_parameter_metadata()
        if control_in is None:
            control_in = ControlParameterInput(
                name="group_exec_in",
                tooltip="Wire the previous node's control output here to run this group after it.",
            )
        if control_out is None:
            control_out = ControlParameterOutput(
                name="group_exec_out",
                tooltip="Fires once the group has finished. Wire the next node's control input here.",
            )
        self.control_in = control_in
        self.add_parameter(self.control_in)
        self._register_side_parameter(LEFT_PARAMETERS_KEY, self.control_in.name)
        self.control_out = control_out
        self.add_parameter(self.control_out)
        self._register_side_parameter(RIGHT_PARAMETERS_KEY, self.control_out.name)
        # Inside the group, a member's control wire runs from inner_entry and into inner_exit; outside,
        # the same wire meets control_in / control_out (see _connect_control_wire_through_group).
        self.inner_entry: ControlParameterOutput | None = None
        self.inner_exit: ControlParameterInput | None = None
        if inner_control_ports:
            self.inner_entry = ControlParameterOutput(
                name="on_start",
                display_name="On Start",
                tooltip="Fires when the group starts. Connect it to the first node inside the group.",
            )
            self.add_parameter(self.inner_entry)
            self._register_side_parameter(LEFT_PARAMETERS_KEY, self.inner_entry.name)
            self.inner_exit = ControlParameterInput(
                name="group_complete",
                display_name="Group Complete",
                tooltip="Connect the last node inside the group here.",
            )
            self.add_parameter(self.inner_exit)
            self._register_side_parameter(RIGHT_PARAMETERS_KEY, self.inner_exit.name)
        self.execution_environment = Parameter(
            name="execution_environment",
            tooltip="Environment that the group should execute in",
            type=ParameterTypeBuiltin.STR,
            allowed_modes={ParameterMode.PROPERTY},
            default_value=LOCAL_EXECUTION,
            traits={Options(choices=get_library_names_with_publish_handlers(self.engine))},
        )
        self.add_parameter(self.execution_environment)
        self._proxy_parameter_names = set()
        self._proxy_parameters_being_wired = set()
        if "execution_environment" not in self.metadata:
            self.metadata["execution_environment"] = {}
        self.metadata["execution_environment"]["Griptape Nodes Library"] = {
            "start_flow_node": "StartFlow",
            "parameter_names": {},
        }
        self.metadata["executable"] = True

        # Don't create subflow in __init__ - it will be created on-demand when nodes are added
        # or restored during deserialization

        # Add parameters from registered StartFlow nodes for each publishing library
        self._add_start_flow_parameters()

        # Add subprocess execution status component for real-time GUI updates
        self._add_subflow_execution_parameters()

    @property
    def _entry_wire_owner(self) -> tuple[str, str] | None:
        """Which member's inner leg the outer control_in wire was drawn for.

        (member_node_name, member_param_name), or None when the port carries no such wire (either
        nothing has crossed the boundary yet, or the port is a loop's own Start Loop, wired directly
        by the artist rather than by _connect_control_wire_through_group). Release and absorb read
        this to decide whether the outer wire is theirs to move; a group's own permanent port is
        never touched based on wire count alone. See _connect_control_wire_through_group.

        Backed by self.metadata rather than a plain attribute, so it survives save/reopen: a fresh
        Python object is built from saved metadata, and a plain attribute would always come back
        None, silently reverting the "ungroup restores wiring" behavior this exists to provide.
        """
        owner = self.metadata.get("entry_wire_owner")
        return tuple(owner) if owner is not None else None

    @_entry_wire_owner.setter
    def _entry_wire_owner(self, value: tuple[str, str] | None) -> None:
        if value is None:
            self.metadata.pop("entry_wire_owner", None)
        else:
            self.metadata["entry_wire_owner"] = list(value)

    @property
    def _exit_wire_owner(self) -> tuple[str, str] | None:
        """Which member's inner leg the outer control_out wire was drawn for.

        Same shape as _entry_wire_owner, for the exit side: see that property for the full
        explanation of what is stored and why it is metadata-backed.
        """
        owner = self.metadata.get("exit_wire_owner")
        return tuple(owner) if owner is not None else None

    @_exit_wire_owner.setter
    def _exit_wire_owner(self, value: tuple[str, str] | None) -> None:
        if value is None:
            self.metadata.pop("exit_wire_owner", None)
        else:
            self.metadata["exit_wire_owner"] = list(value)

    def handle_child_node_rename(self, old_name: str, new_name: str) -> None:
        """Keep a recorded wire owner pointing at a direct member after it is renamed.

        _entry_wire_owner / _exit_wire_owner store (node_name, param_name) tuples, so a rename of
        the member either one names would otherwise leave it stale -- release/absorb would then
        fail to recognize the port as that member's. node_manager only calls a renamed node's
        direct parent_group, and these tuples only ever reference a direct member of this group
        (set from old_connection.target_node / old_connection.source_node in
        _connect_control_wire_through_group, which is always a direct member), so no walk through
        enclosing groups is needed here.

        Args:
            old_name: The child node's name before the rename
            new_name: The child node's name after the rename
        """
        super().handle_child_node_rename(old_name, new_name)
        entry_owner = self._entry_wire_owner
        if entry_owner is not None and entry_owner[0] == old_name:
            self._entry_wire_owner = (new_name, entry_owner[1])
        exit_owner = self._exit_wire_owner
        if exit_owner is not None and exit_owner[0] == old_name:
            self._exit_wire_owner = (new_name, exit_owner[1])

    def _create_subflow(self) -> None:
        """Create the dedicated subflow that will hold this NodeGroup's nodes.

        Called on demand from add_nodes_to_group, the first time this group is given anything to
        hold, so the group already knows where it lives and which group (if any) encloses it. That
        is what lets _get_subflow_parent_flow_name put the subflow in the right place immediately
        rather than parenting it arbitrarily and reparenting it later.

        Raises:
            RuntimeError: If the subflow could not be created
        """
        subflow_name = f"{self.name}_subflow"
        self.metadata["subflow_name"] = subflow_name

        # Create metadata with flow_type
        subflow_metadata = {"flow_type": NODE_GROUP_FLOW}

        request = CreateFlowRequest(
            flow_name=subflow_name,
            parent_flow_name=self._get_subflow_parent_flow_name(),
            metadata=subflow_metadata,
        )
        result = self._handle_request_in_workflow(request)
        if not isinstance(result, CreateFlowResultSuccess):
            # Drop the name we optimistically recorded: no such flow exists, and leaving it set
            # makes every later lookup point at a phantom flow.
            self.metadata.pop("subflow_name", None)
            # The engine-side detail goes to the log; the raised message stays readable, since it
            # surfaces in the editor as the reason the group could not be filled.
            logger.warning("%s failed to create subflow '%s': %s", self.name, subflow_name, result.result_details)
            msg = f"Attempted to create the group '{self.name}'. Failed because the space to hold its nodes could not be created."
            raise RuntimeError(msg)  # noqa: TRY004 - the request failed at runtime; this is not a type error.

        # Final name may be different that initial name due to de-dupe.
        self.metadata["subflow_name"] = result.flow_name

    def _get_subflow_parent_flow_name(self) -> str | None:
        """Pick the flow that should own this group's subflow.

        When this group is nested, its subflow belongs under the enclosing group's subflow so the
        flow hierarchy mirrors the nesting. Otherwise it goes under the flow that is currently
        being built, matching where the group node itself lives.

        Returns:
            The parent flow name, or None to let the engine parent it to the current context
        """
        parent_group = self.parent_group
        if isinstance(parent_group, SubflowNodeGroup):
            enclosing_subflow_name = parent_group.metadata.get("subflow_name")
            if isinstance(enclosing_subflow_name, str):
                return enclosing_subflow_name

        # A group can be built with no Flow on the context stack, so this may find nothing.
        workflow_context = self._require_workflow().context
        if not workflow_context.has_current_flow():
            return None
        return workflow_context.get_current_flow().name

    def _add_start_flow_parameters(self) -> None:
        """Add parameters from all registered StartFlow nodes to this SubflowNodeGroup.

        For each library that has registered a PublishWorkflowRequest handler with
        a StartFlow node, this method:
        1. Creates a temporary instance of that StartFlow node
        2. Extracts all its parameters
        3. Adds them to this SubflowNodeGroup with a prefix based on the class name
        4. Stores metadata mapping execution environments to their parameters
        """
        from griptape_nodes.retained_mode.events.workflow_events import PublishWorkflowRequest

        # Initialize metadata structure for execution environment mappings
        if self.metadata is None:
            self.metadata = {}
        if "execution_environment" not in self.metadata:
            self.metadata["execution_environment"] = {}

        # Get all libraries that have registered PublishWorkflowRequest handlers
        library_manager = self.engine.library_manager
        event_handlers = library_manager.get_registered_event_handlers(PublishWorkflowRequest)

        # Process each registered library
        for library_name, handler in event_handlers.items():
            self._process_library_start_flow_parameters(library_name, handler)

    def _add_subflow_execution_parameters(self) -> None:
        """Add parameters for subflow execution tracking."""
        self._subflow_execution_component = SubflowExecutionComponent(self)
        self._subflow_execution_component.add_output_parameters()

    def _process_library_start_flow_parameters(self, library_name: str, handler: Any) -> None:
        """Process and add StartFlow parameters from a single library.

        Args:
            library_name: Name of the library
            handler: The registered event handler containing event data
        """
        import logging

        from griptape_nodes.node_library.library_registry import LibraryRegistry
        from griptape_nodes.retained_mode.events.workflow_events import PublishWorkflowRegisteredEventData

        logger = logging.getLogger(__name__)

        registered_event_data = handler.event_data

        if registered_event_data is None:
            return
        if not isinstance(registered_event_data, PublishWorkflowRegisteredEventData):
            return

        # Get the StartFlow node information
        start_flow_node_type = registered_event_data.start_flow_node_type
        start_flow_library_name = registered_event_data.start_flow_node_library_name

        try:
            # Get the library that contains the StartFlow node
            library = LibraryRegistry.get_library(name=start_flow_library_name)
        except KeyError:
            logger.debug(
                "Library '%s' not found when adding StartFlow parameters for '%s'",
                start_flow_library_name,
                library_name,
            )
            return

        try:
            # Create a temporary instance of the StartFlow node to inspect its parameters
            temp_start_flow_node = library.create_node(
                node_type=start_flow_node_type,
                name=f"temp_{start_flow_node_type}",
            )
        except Exception as e:
            logger.debug(
                "Failed to create temporary StartFlow node '%s' from library '%s': %s",
                start_flow_node_type,
                start_flow_library_name,
                e,
            )
            return

        # Get the class name for prefixing (convert to lowercase for parameter naming)
        class_name_prefix = start_flow_node_type.lower()

        # Store metadata for this execution environment
        parameter_names = []

        # Add each parameter from the StartFlow node to this SubflowNodeGroup
        for param in temp_start_flow_node.parameters:
            if isinstance(param, ControlParameter):
                continue

            # Create prefixed parameter name
            prefixed_param_name = f"{class_name_prefix}_{param.name}"
            parameter_names.append(prefixed_param_name)

            # Clone and add the parameter
            self._clone_and_add_parameter(param, prefixed_param_name)

        # Store the mapping in metadata
        self.metadata["execution_environment"][library_name] = {
            "start_flow_node": start_flow_node_type,
            "parameter_names": parameter_names,
        }

    def _dedupe_side_parameter_metadata(self) -> None:
        """Drop duplicate rail entries carried by a workflow saved by an older engine.

        This is cleanup for workflows created before #5236; or after #5564 yet prior
        to libraries adopting it (in particular, griptape-nodes-library-standard#628).

        Older engines and node libraries appended their built-in names on every
        construction and the repeats were saved in the workflow metadata, growing
        indefinitely.
        """
        for metadata_key in (LEFT_PARAMETERS_KEY, RIGHT_PARAMETERS_KEY):
            side_parameters: list[str] | None = self.metadata.get(metadata_key)
            if side_parameters is None:
                continue
            side_parameters[:] = dict.fromkeys(side_parameters)

    def _register_side_parameter(self, metadata_key: str, parameter_name: str) -> None:
        """Record that a parameter belongs on the group's left or right rail.

        Membership is all that is recorded; where the name lands in the list means nothing (see the
        comment on LEFT_PARAMETERS_KEY / RIGHT_PARAMETERS_KEY).

        Args:
            metadata_key: LEFT_PARAMETERS_KEY or RIGHT_PARAMETERS_KEY
            parameter_name: The parameter to record on that side
        """
        side_parameters = self.metadata.setdefault(metadata_key, [])
        if parameter_name in side_parameters:
            return
        side_parameters.append(parameter_name)

    def _clone_and_add_parameter(self, param: Parameter, new_name: str) -> None:
        """Clone a parameter with a new name and add it to this node.

        Args:
            param: The parameter to clone
            new_name: The new name for the cloned parameter
        """
        # Extract traits from parameter children (traits are stored as children of type Trait)
        traits_set: set[type[Trait] | Trait] | None = {child for child in param.children if isinstance(child, Trait)}
        if not traits_set:
            traits_set = None

        # Clone the parameter with the new name
        cloned_param = Parameter(
            name=new_name,
            tooltip=param.tooltip,
            type=param.type,
            allowed_modes=param.allowed_modes,
            default_value=param.default_value,
            traits=traits_set,
            parent_container_name=param.parent_container_name,
            parent_element_name=param.parent_element_name,
            serializable=param.serializable,
        )

        # Add the parameter to this node
        self.add_parameter(cloned_param)

    def _create_proxy_parameter_for_connection(self, original_param: Parameter, *, is_incoming: bool) -> Parameter:
        """Create a proxy parameter on this SubflowNodeGroup for an external connection.

        Args:
            original_param: The parameter from the grouped node
            grouped_node: The node within the group that has the original parameter
            conn_id: The connection ID for uniqueness
            is_incoming: True if this is an incoming connection to the group

        Returns:
            A newly created proxy parameter for a data wire. For a control wire this is instead
            self.control_in / self.control_out, the group's own pre-existing port -- every caller
            must check for that (see the two call sites below) before treating the result as a
            disposable proxy it owns a refcount on.
        """
        # A control wire crossing the boundary moves onto the group's own entry or exit port: the
        # executor enters the group through control_in and continues from control_out, so a separate
        # proxy would leave whatever is wired downstream unreached, and it would draw as a second
        # Flow In / Flow Out. The wire then belongs to the group (see create_connections_for_proxy).
        if isinstance(original_param, ControlParameter):
            return self.control_in if is_incoming else self.control_out

        input_types = None
        output_type = None
        if is_incoming:
            input_types = original_param.input_types
        else:
            output_type = original_param.output_type

        request = AddParameterToNodeRequest(
            node_name=self.name,
            parameter_name=original_param.name,
            input_types=input_types,
            output_type=output_type,
            tooltip="",
            mode_allowed_input=True,
            mode_allowed_output=True,
            # Carries the value the mirrored parameter holds, so saves it on the same terms.
            serializable=original_param.serializable,
        )
        # Add with a request, because this will handle naming for us.
        result = self._handle_request_in_workflow(request)
        if not isinstance(result, AddParameterToNodeResultSuccess):
            msg = "Failed to add parameter to node."
            raise TypeError(msg)
        # Retrieve and return the newly created parameter
        proxy_param = self.get_parameter_by_name(result.parameter_name)
        if proxy_param is None:
            msg = f"{self.name} failed to create proxy parameter '{result.parameter_name}'"
            raise RuntimeError(msg)
        if is_incoming:
            side_key = LEFT_PARAMETERS_KEY
        else:
            side_key = RIGHT_PARAMETERS_KEY
        self._register_side_parameter(side_key, proxy_param.name)

        return proxy_param

    def get_next_control_output(self) -> Parameter | None:
        # The exit port, stated outright: inner_entry is a control output too, so the base's
        # first-control-output scan would depend on the order the ports were added in.
        return self.control_out

    def resolve_inner_entry_node(self) -> tuple[str | None, str | None]:
        """Return (entry_node_name, entry_param_name) from the inner entry's connection, or (None, None).

        The inner entry is On Each on a loop, On Start on a plain group, or nothing at all on a
        group whose inner control inputs mean something else (a while-group's Done / Continue):
        self.inner_entry is None there, and this falls back to implicit child-discovery the same way
        an unconnected inner entry does.

        Public (not an underscored helper) because NodeExecutor calls it too, to resolve the entry
        node when publishing or packaging this group's subflow -- the proxy-hop-walking below is
        not something a second call site should re-derive.
        """
        workflow = self._require_workflow()
        if self.inner_entry is None:
            return None, None
        connections = workflow.flows.connections
        # Use self.inner_entry.name instead of a literal so renames stay in sync.
        # Control outputs are single-target (enforced in connections.py), so index 0 is the only connection.
        on_each_conns = connections.outgoing_index.get(self.name, {}).get(self.inner_entry.name, [])
        if not on_each_conns:
            return None, None
        first_conn = connections.connections[on_each_conns[0]]
        if first_conn.target_node.name == self.name:
            # on_each is a proxy port on the group boundary. When the user wires on_each → a child node,
            # two hops are stored: group→proxy (boundary edge) then proxy→child (internal edge).
            # Follow both to find the actual entry node inside the group.
            proxy_param = first_conn.target_parameter
            proxy_conns = connections.outgoing_index.get(self.name, {}).get(proxy_param.name, [])
            if proxy_conns:
                # Control outputs are single-target, so index 0 is the only connection.
                internal_conn = connections.connections[proxy_conns[0]]
                if internal_conn.is_node_group_internal:
                    return internal_conn.target_node.name, internal_conn.target_parameter.name
            return None, None
        return first_conn.target_node.name, first_conn.target_parameter.name

    def _connect_control_wire_through_group(self, old_connection: Connection, *, is_incoming: bool) -> None:
        """Re-draw a member's control wire that crosses the boundary as an outer leg and an inner leg.

        Outside, the wire meets the group's own entry or exit port. Inside, it runs from inner_entry to
        the member, or from the member to inner_exit. Each port carries one direction, so the inner leg
        records which member the wire belongs to. A group without inner control ports gets the outer
        leg only. Drawing the inner leg here is also what makes the outer leg this member's: release
        and absorb only ever move the outer wire for the member recorded in _entry_wire_owner /
        _exit_wire_owner, which this is the one place that sets.

        inner_entry and control_out are both single-target ports, so drawing either leg when it is
        already wired to a different member would silently delete that wire. A second pre-wired node
        joining an already-populated group skips exactly that at-risk leg instead -- the member simply
        falls back to implicit entry discovery (entry side) or stays off the group's exit port
        (exit side), the same structural limit as two members both leading to the exit. The other leg
        of the pair is never at risk: control_in is an input and inner_exit is an input, and neither
        is single-target.

        inner_exit specifically allows fan-in: every joiner on the exit side still gets its own inner
        leg drawn into it, even when the port is already wired, because inner_exit is multi-target.
        What that joiner must not get is the outer wire's ownership -- _exit_wire_owner only ever
        transfers to the join that also won control_out (exit_already_wired is False), the same
        condition that gates whether the outer leg itself gets drawn. A later joiner's inner leg must
        never silently displace the real owner's claim on the outer wire, or release/absorb will later
        look for an owner who no longer has the wire and leave it stranded on the group instead of
        following whoever is actually left.

        Goes through _create_connection, which raises if a connection could not be made, rather than
        building CreateConnectionRequest objects and discarding the result: a failed connection must
        not leave an owner recorded for a wire that does not exist. Ownership is set only once the
        leg it names has actually been drawn, never ahead of the call that draws it.

        Args:
            old_connection: The member's connection that crossed the boundary, already deleted
            is_incoming: True if the wire came into the group

        Raises:
            RuntimeError: If either leg could not be connected
        """
        connections = self._require_workflow().flows.connections
        if is_incoming:
            self._create_connection(
                old_connection.source_node.name,
                old_connection.source_parameter.name,
                self.name,
                self.control_in.name,
            )
            entry_already_wired = self.inner_entry is not None and connections.get_outgoing_connections_from_parameter(
                self, self.inner_entry
            )
            if self.inner_entry is not None and not entry_already_wired:
                self._create_connection(
                    self.name,
                    self.inner_entry.name,
                    old_connection.target_node.name,
                    old_connection.target_parameter.name,
                    is_node_group_internal=True,
                )
                self._entry_wire_owner = (old_connection.target_node.name, old_connection.target_parameter.name)
        else:
            exit_already_wired = connections.get_outgoing_connections_from_parameter(self, self.control_out)
            if not exit_already_wired:
                self._create_connection(
                    self.name,
                    self.control_out.name,
                    old_connection.target_node.name,
                    old_connection.target_parameter.name,
                )
            if self.inner_exit is not None:
                self._create_connection(
                    old_connection.source_node.name,
                    old_connection.source_parameter.name,
                    self.name,
                    self.inner_exit.name,
                    is_node_group_internal=True,
                )
                if not exit_already_wired:
                    self._exit_wire_owner = (old_connection.source_node.name, old_connection.source_parameter.name)

    def _delete_connection(self, source: str, source_param: str, target: str, target_param: str) -> None:
        # Goes through _handle_request_in_workflow, not a direct call to the manager's handler
        # method, so the result is dispatched through Engine.handle_request and broadcast to
        # connected clients -- a direct call creates the real connection change but never tells
        # anyone it happened. See create_connections_for_proxy, which uses the same dispatch.
        request = DeleteConnectionRequest(
            source_parameter_name=source_param,
            target_parameter_name=target_param,
            source_node_name=source,
            target_node_name=target,
        )
        result = self._handle_request_in_workflow(request)
        if result.failed():
            msg = f"{self.name}: Failed to delete connection from {source}.{source_param} to {target}.{target_param}: {result.result_details}"
            raise RuntimeError(msg)

    def _create_connection(
        self, source: str, source_param: str, target: str, target_param: str, *, is_node_group_internal: bool = False
    ) -> None:
        # See the comment in _delete_connection: same dispatch, same reason.
        request = CreateConnectionRequest(
            source_parameter_name=source_param,
            target_parameter_name=target_param,
            source_node_name=source,
            target_node_name=target,
            is_node_group_internal=is_node_group_internal,
        )
        result = self._handle_request_in_workflow(request)
        if result.failed():
            msg = f"{self.name}: Failed to create connection from {source}.{source_param} to {target}.{target_param}: {result.result_details}"
            raise RuntimeError(msg)

    def _release_control_entry(self, member: BaseNode, member_param: str, connections: Connections) -> None:
        """A member leaves: drop its On Start leg, and wire it straight to the group's caller if it owned it.

        The group's entry port is only the departing member's to take if this is the member
        _connect_control_wire_through_group drew it for — never from how many wires happen to sit on
        the port, which on a loop is the loop's own trigger and has nothing to do with any one member.
        """
        if self.inner_entry is None:
            return
        self._delete_connection(self.name, self.inner_entry.name, member.name, member_param)
        if self._entry_wire_owner != (member.name, member_param):
            return
        self._entry_wire_owner = None
        outer = connections.get_incoming_connections_to_parameter(self, self.control_in)
        if len(outer) != 1:
            return
        caller = outer[0]
        self._delete_connection(caller.source_node.name, caller.source_parameter.name, self.name, self.control_in.name)
        self._create_connection(caller.source_node.name, caller.source_parameter.name, member.name, member_param)

    def _release_control_exit(self, member: BaseNode, member_param: str, connections: Connections) -> None:
        """A member leaves: drop its Group Complete leg, and wire it straight to the group's successor if it owned it.

        The group's exit port is only the departing member's to take if this is the member
        _connect_control_wire_through_group drew it for — never from how many wires happen to sit on
        the port, which on a loop is the loop's own completion signal and has nothing to do with any
        one member.
        """
        if self.inner_exit is None:
            return
        self._delete_connection(member.name, member_param, self.name, self.inner_exit.name)
        if self._exit_wire_owner != (member.name, member_param):
            return
        self._exit_wire_owner = None
        if connections.get_incoming_connections_to_parameter(self, self.inner_exit):
            return
        outer = connections.get_outgoing_connections_from_parameter(self, self.control_out)
        if len(outer) != 1:
            return
        successor = outer[0]
        self._delete_connection(
            self.name, self.control_out.name, successor.target_node.name, successor.target_parameter.name
        )
        self._create_connection(member.name, member_param, successor.target_node.name, successor.target_parameter.name)

    def _absorb_control_entry(self, node: BaseNode, node_param: str, connections: Connections) -> None:
        """The group's caller joins it: its wire into the entry port now goes straight to the member it led to.

        Only the owned inner leg moves: an unowned one is the artist's own wiring of a loop's Start
        Loop / On Each, not a pass-through this method is free to rewrite.
        """
        entered = []
        if self.inner_entry is not None and self._entry_wire_owner is not None:
            entered = connections.get_outgoing_connections_from_parameter(self, self.inner_entry)
        self._delete_connection(node.name, node_param, self.name, self.control_in.name)
        if connections.get_incoming_connections_to_parameter(self, self.control_in):
            # Other callers still enter through the group, so the inner leg stays for them.
            for leg in entered:
                self._create_connection(node.name, node_param, leg.target_node.name, leg.target_parameter.name)
            return
        for leg in entered:
            self._delete_connection(
                self.name, leg.source_parameter.name, leg.target_node.name, leg.target_parameter.name
            )
            self._create_connection(node.name, node_param, leg.target_node.name, leg.target_parameter.name)
        if entered:
            self._entry_wire_owner = None

    def _absorb_control_exit(self, node: BaseNode, node_param: str, connections: Connections) -> None:
        """The group's successor joins it: the member that led to the exit port now goes straight to it.

        Only the owned inner leg moves: inner_exit can carry other members' own wires too, and an
        unowned leg is the artist's own wiring of a loop's Loop Complete, not a pass-through this
        method is free to rewrite.
        """
        exited = []
        if self.inner_exit is not None and self._exit_wire_owner is not None:
            exited = [
                connection
                for connection in connections.get_incoming_connections_to_parameter(self, self.inner_exit)
                if (connection.source_node.name, connection.source_parameter.name) == self._exit_wire_owner
            ]
        self._delete_connection(self.name, self.control_out.name, node.name, node_param)
        for leg in exited:
            self._delete_connection(
                leg.source_node.name, leg.source_parameter.name, self.name, leg.target_parameter.name
            )
            self._create_connection(leg.source_node.name, leg.source_parameter.name, node.name, node_param)
        if exited:
            self._exit_wire_owner = None

    def get_all_nodes(self) -> dict[str, BaseNode]:
        """Collect this group's members and every node nested beneath them, at any depth.

        Recurses through nested groups rather than descending a single level, so callers that
        package a group for execution (remote/private/iterative) see the whole body instead of
        silently dropping nodes below depth 2.

        Returns:
            All nested nodes keyed by name, including the nested groups themselves
        """
        all_nodes: dict[str, BaseNode] = {}
        for node_name, node in self.nodes.items():
            all_nodes[node_name] = node
            if isinstance(node, SubflowNodeGroup):
                all_nodes.update(node.get_all_nodes())
        return all_nodes

    def is_proxy_parameter(self, parameter: Parameter) -> bool:
        """Whether `parameter` is a proxy this group carries a wire across its edge on, rather than one of its own.

        A proxy passes on the value of the wire into it, inside or outside the group; the group's own
        parameters (a loop's items, the item each pass works on) hold values the group sets or
        makes. Both can be wired from inside the group, so a connection's leg doesn't tell them
        apart. Proxies are added with `AddParameterToNodeRequest`, which marks them user-defined and
        keeps the mark through a save, while parameters a group class adds itself are not
        user-defined. A row of a `ParameterList` is user-defined too, but sits in its list, and
        a proxy never does. A user-defined parameter added to the group by hand reads as a proxy too.

        Override it in a group class that adds parameters of its own with `AddParameterToNodeRequest`.
        """
        return parameter.user_defined and parameter.parent_container_name is None

    def map_external_connection(self, conn: Connection, *, is_incoming: bool) -> bool:
        """Track a connection to/from a node in the group and rewire it through a proxy parameter.

        Args:
            conn: The external connection to track
            conn_id: ID of the connection
            is_incoming: True if connection is coming INTO the group
        """
        if is_incoming:
            grouped_parameter = conn.target_parameter
            # Store the existing connection so it can be recreated if needed.
        else:
            grouped_parameter = conn.source_parameter

        request = DeleteConnectionRequest(
            conn.source_parameter.name,
            conn.target_parameter.name,
            conn.source_node.name,
            conn.target_node.name,
        )
        result = self._handle_request_in_workflow(request)
        if not isinstance(result, DeleteConnectionResultSuccess):
            return False
        proxy_parameter = self._create_proxy_parameter_for_connection(grouped_parameter, is_incoming=is_incoming)
        # Create connections for proxy parameter
        self.create_connections_for_proxy(proxy_parameter, conn, is_incoming=is_incoming)
        return True

    def create_connections_for_proxy(
        self, proxy_parameter: Parameter, old_connection: Connection, *, is_incoming: bool
    ) -> None:

        create_first_connection = CreateConnectionRequest(
            source_parameter_name=old_connection.source_parameter.name,
            target_parameter_name=proxy_parameter.name,
            source_node_name=old_connection.source_node.name,
            target_node_name=self.name,
            is_node_group_internal=not is_incoming,
        )
        create_second_connection = CreateConnectionRequest(
            source_parameter_name=proxy_parameter.name,
            target_parameter_name=old_connection.target_parameter.name,
            source_node_name=self.name,
            target_node_name=old_connection.target_node.name,
            is_node_group_internal=is_incoming,
        )
        # _create_proxy_parameter_for_connection returns the group's own control_in / control_out for
        # a control wire, not a disposable proxy: a future caller that skips this check would track
        # the port as a proxy below, and _cleanup_proxy_parameter would delete it off the node once
        # no connection ran through it.
        if proxy_parameter is self.control_in or proxy_parameter is self.control_out:
            self._connect_control_wire_through_group(old_connection, is_incoming=is_incoming)
            return
        self._wire_proxy(proxy_parameter, create_first_connection, create_second_connection)

    def unmap_node_connections(self, node: BaseNode, connections: Connections) -> None:  # noqa: C901
        """Remove tracking of an external connection, restore original connection, and clean up proxy parameter.

        Args:
            node: The node to unmap
            connections: The connections object
        """
        # For the node being removed - We need to figure out all of it's connections TO the node group. These connections need to be remapped.
        # If we delete connections from a proxy parameter, and it has no more connections, then the proxy parameter should be deleted unless it's user defined.
        # It will 1. not be in the proxy map. and 2. it will have a value of > 0
        # Get all outgoing connections
        outgoing_connections = connections.get_outgoing_connections_to_node(node, to_node=self)
        # Delete outgoing connections
        for parameter_name, outgoing_connection_list in outgoing_connections.items():
            for outgoing_connection in outgoing_connection_list:
                proxy_parameter = outgoing_connection.target_parameter
                if proxy_parameter is self.inner_exit:
                    self._release_control_exit(node, parameter_name, connections)
                    continue
                # get old connections first, since this will delete the proxy
                remap_connections = connections.get_outgoing_connections_from_parameter(self, proxy_parameter)
                # Delete the internal connection
                delete_result = self.engine.flow_manager.on_delete_connection_request(
                    DeleteConnectionRequest(
                        source_parameter_name=parameter_name,
                        target_parameter_name=proxy_parameter.name,
                        source_node_name=node.name,
                        target_node_name=self.name,
                    ),
                    self._require_workflow(),
                )
                if delete_result.failed():
                    msg = f"{self.name}: Failed to delete internal outgoing connection from {node.name}.{parameter_name} to proxy {proxy_parameter.name}: {delete_result.result_details}"
                    raise RuntimeError(msg)

                # Now create the new connection! We need to get the connections from the proxy parameter
                for connection in remap_connections:
                    create_result = self.engine.flow_manager.on_create_connection_request(
                        CreateConnectionRequest(
                            source_parameter_name=parameter_name,
                            target_parameter_name=connection.target_parameter.name,
                            source_node_name=node.name,
                            target_node_name=connection.target_node.name,
                        ),
                        self._require_workflow(),
                    )
                    if create_result.failed():
                        msg = f"{self.name}: Failed to create direct outgoing connection from {node.name}.{parameter_name} to {connection.target_node.name}.{connection.target_parameter.name}: {create_result.result_details}"
                        raise RuntimeError(msg)

        # Get all incoming connections
        incoming_connections = connections.get_incoming_connections_from_node(node, from_node=self)
        # Delete incoming connections
        for parameter_name, incoming_connection_list in incoming_connections.items():
            for incoming_connection in incoming_connection_list:
                proxy_parameter = incoming_connection.source_parameter
                if proxy_parameter is self.inner_entry:
                    self._release_control_entry(node, parameter_name, connections)
                    continue
                # Get the incoming connections to the proxy parameter
                remap_connections = connections.get_incoming_connections_to_parameter(self, proxy_parameter)
                # Delete the internal connection
                delete_result = self.engine.flow_manager.on_delete_connection_request(
                    DeleteConnectionRequest(
                        source_parameter_name=proxy_parameter.name,
                        target_parameter_name=parameter_name,
                        source_node_name=self.name,
                        target_node_name=node.name,
                    ),
                    self._require_workflow(),
                )
                if delete_result.failed():
                    msg = f"{self.name}: Failed to delete internal incoming connection from proxy {proxy_parameter.name} to {node.name}.{parameter_name}: {delete_result.result_details}"
                    raise RuntimeError(msg)

                # Now create the new connection! We need to get the connections to the proxy parameter
                for connection in remap_connections:
                    create_result = self.engine.flow_manager.on_create_connection_request(
                        CreateConnectionRequest(
                            source_parameter_name=connection.source_parameter.name,
                            target_parameter_name=parameter_name,
                            source_node_name=connection.source_node.name,
                            target_node_name=node.name,
                        ),
                        self._require_workflow(),
                    )
                    if create_result.failed():
                        msg = f"{self.name}: Failed to create direct incoming connection from {connection.source_node.name}.{connection.source_parameter.name} to {node.name}.{parameter_name}: {create_result.result_details}"
                        raise RuntimeError(msg)

    def _wire_proxy(
        self,
        proxy_parameter: Parameter,
        create_first_connection: CreateConnectionRequest,
        create_second_connection: CreateConnectionRequest,
    ) -> None:
        """Connect ``proxy_parameter`` on both sides, keeping it until both connections are made.

        A connection that crosses another group's boundary too is remapped by that group as it is
        made, which deletes it. Until the second connection is made, nothing would run through the
        proxy, and `_cleanup_proxy_parameter` would remove it.
        """
        self._proxy_parameter_names.add(proxy_parameter.name)
        self._proxy_parameters_being_wired.add(proxy_parameter.name)
        try:
            self._handle_request_in_workflow(create_first_connection)
            self._handle_request_in_workflow(create_second_connection)
        finally:
            self._proxy_parameters_being_wired.discard(proxy_parameter.name)

    def _cleanup_proxy_parameter(self, proxy_parameter: Parameter, metadata_key: str) -> None:
        """Remove a proxy parameter this group made once no connection runs through it.

        Asks the connections that remain rather than counting them, so a connection made straight to
        the proxy keeps it as well as one the group made.

        Args:
            proxy_parameter: The proxy parameter to potentially clean up
            metadata_key: The metadata key ('left_parameters' or 'right_parameters')
        """
        if (
            proxy_parameter.name not in self._proxy_parameter_names
            or proxy_parameter.name in self._proxy_parameters_being_wired
        ):
            return
        connections = self._require_workflow().flows.connections
        if connections.get_incoming_connections_to_parameter(
            self, proxy_parameter
        ) or connections.get_outgoing_connections_from_parameter(self, proxy_parameter):
            return
        self.engine.node_manager.on_remove_parameter_from_node_request(
            RemoveParameterFromNodeRequest(node_name=self.name, parameter_name=proxy_parameter.name),
            self._require_workflow(),
        )
        self._proxy_parameter_names.discard(proxy_parameter.name)
        if metadata_key in self.metadata and proxy_parameter.name in self.metadata[metadata_key]:
            self.metadata[metadata_key].remove(proxy_parameter.name)

    def _refresh_proxy_serializable(self, proxy_parameter: Parameter) -> None:
        """Save a proxy's value only if every inner parameter connected to it saves its own.

        Runs on every connect and disconnect, including those replayed when a workflow opens.
        """
        if isinstance(proxy_parameter, ControlParameter):
            return
        connections = self._require_workflow().flows.connections
        incoming = connections.get_incoming_connections_to_parameter(self, proxy_parameter)
        outgoing = connections.get_outgoing_connections_from_parameter(self, proxy_parameter)
        inner_parameters = [c.source_parameter for c in incoming if c.source_node.parent_group is self] + [
            c.target_parameter for c in outgoing if c.target_node.parent_group is self
        ]
        if inner_parameters:
            proxy_parameter.serializable = all(p.serializable for p in inner_parameters)

    def _remap_outgoing_connections(self, node: BaseNode, connections: Connections) -> None:
        """Remap outgoing connections that go through proxy parameters.

        Args:
            node: The node being added to the group
            connections: Connections object from FlowManager
        """
        outgoing_connections = connections.get_outgoing_connections_to_node(node, to_node=self)
        for parameter_name, outgoing_connection_list in outgoing_connections.items():
            for outgoing_connection in outgoing_connection_list:
                proxy_parameter = outgoing_connection.target_parameter
                if proxy_parameter is self.control_in:
                    self._absorb_control_entry(node, parameter_name, connections)
                    continue
                remap_connections = connections.get_outgoing_connections_from_parameter(self, proxy_parameter)

                # Check if proxy has other incoming connections besides this one
                # If so, we should keep the proxy and its outgoing connections
                incoming_to_proxy = connections.get_incoming_connections_to_parameter(self, proxy_parameter)
                other_incoming_exists = any(
                    conn.source_node.name != node.name or conn.source_parameter.name != parameter_name
                    for conn in incoming_to_proxy
                )

                # Delete the connection from this node to proxy
                delete_result = self.engine.flow_manager.on_delete_connection_request(
                    DeleteConnectionRequest(
                        source_parameter_name=parameter_name,
                        target_parameter_name=proxy_parameter.name,
                        source_node_name=node.name,
                        target_node_name=self.name,
                    ),
                    self._require_workflow(),
                )
                if delete_result.failed():
                    msg = f"{self.name}: Failed to delete internal outgoing connection from {node.name}.{parameter_name} to proxy {proxy_parameter.name}: {delete_result.result_details}"
                    raise RuntimeError(msg)

                # Create direct connections from this node to target nodes
                for connection in remap_connections:
                    create_result = self.engine.flow_manager.on_create_connection_request(
                        CreateConnectionRequest(
                            source_parameter_name=parameter_name,
                            target_parameter_name=connection.target_parameter.name,
                            source_node_name=node.name,
                            target_node_name=connection.target_node.name,
                        ),
                        self._require_workflow(),
                    )
                    if create_result.failed():
                        msg = f"{self.name}: Failed to create direct outgoing connection from {node.name}.{parameter_name} to {connection.target_node.name}.{connection.target_parameter.name}: {create_result.result_details}"
                        raise RuntimeError(msg)

                # Only delete outgoing connections from proxy and clean up if no other incoming connections exist
                if not other_incoming_exists:
                    for connection in remap_connections:
                        delete_result = self.engine.flow_manager.on_delete_connection_request(
                            DeleteConnectionRequest(
                                source_parameter_name=connection.source_parameter.name,
                                target_parameter_name=connection.target_parameter.name,
                                source_node_name=connection.source_node.name,
                                target_node_name=connection.target_node.name,
                            ),
                            self._require_workflow(),
                        )
                        if delete_result.failed():
                            msg = f"{self.name}: Failed to delete external connection from proxy {proxy_parameter.name} to {connection.target_node.name}.{connection.target_parameter.name}: {delete_result.result_details}"
                            raise RuntimeError(msg)

                    self._cleanup_proxy_parameter(proxy_parameter, RIGHT_PARAMETERS_KEY)

    def _remap_incoming_connections(self, node: BaseNode, connections: Connections) -> None:
        """Remap incoming connections that go through proxy parameters.

        Args:
            node: The node being added to the group
            connections: Connections object from FlowManager
        """
        incoming_connections = connections.get_incoming_connections_from_node(node, from_node=self)
        for parameter_name, incoming_connection_list in incoming_connections.items():
            for incoming_connection in incoming_connection_list:
                proxy_parameter = incoming_connection.source_parameter
                if proxy_parameter is self.control_out:
                    self._absorb_control_exit(node, parameter_name, connections)
                    continue
                remap_connections = connections.get_incoming_connections_to_parameter(self, proxy_parameter)

                # Check if proxy has other outgoing connections besides this one
                # If so, we should keep the proxy and its incoming connections
                outgoing_from_proxy = connections.get_outgoing_connections_from_parameter(self, proxy_parameter)
                other_outgoing_exists = any(
                    conn.target_node.name != node.name or conn.target_parameter.name != parameter_name
                    for conn in outgoing_from_proxy
                )

                # Delete the connection from proxy to this node
                delete_result = self.engine.flow_manager.on_delete_connection_request(
                    DeleteConnectionRequest(
                        source_parameter_name=proxy_parameter.name,
                        target_parameter_name=parameter_name,
                        source_node_name=self.name,
                        target_node_name=node.name,
                    ),
                    self._require_workflow(),
                )
                if delete_result.failed():
                    msg = f"{self.name}: Failed to delete internal incoming connection from proxy {proxy_parameter.name} to {node.name}.{parameter_name}: {delete_result.result_details}"
                    raise RuntimeError(msg)

                # Create direct connections from source nodes to this node
                for connection in remap_connections:
                    create_result = self.engine.flow_manager.on_create_connection_request(
                        CreateConnectionRequest(
                            source_parameter_name=connection.source_parameter.name,
                            target_parameter_name=parameter_name,
                            source_node_name=connection.source_node.name,
                            target_node_name=node.name,
                        ),
                        self._require_workflow(),
                    )
                    if create_result.failed():
                        msg = f"{self.name}: Failed to create direct incoming connection from {connection.source_node.name}.{connection.source_parameter.name} to {node.name}.{parameter_name}: {create_result.result_details}"
                        raise RuntimeError(msg)

                # Only delete incoming connections to proxy and clean up if no other outgoing connections exist
                if not other_outgoing_exists:
                    for connection in remap_connections:
                        delete_result = self.engine.flow_manager.on_delete_connection_request(
                            DeleteConnectionRequest(
                                source_parameter_name=connection.source_parameter.name,
                                target_parameter_name=proxy_parameter.name,
                                source_node_name=connection.source_node.name,
                                target_node_name=self.name,
                            ),
                            self._require_workflow(),
                        )
                        if delete_result.failed():
                            msg = f"{self.name}: Failed to delete external connection from {connection.source_node.name}.{connection.source_parameter.name} to proxy {proxy_parameter.name}: {delete_result.result_details}"
                            raise RuntimeError(msg)

                    self._cleanup_proxy_parameter(proxy_parameter, LEFT_PARAMETERS_KEY)

    def remap_to_internal(self, nodes: list[BaseNode], connections: Connections) -> None:
        """Remap connections that are now internal after adding nodes to the group.

        When nodes are added to a group, some connections that previously went through
        proxy parameters may now be internal. This method identifies such connections
        and restores direct connections between the nodes.

        Args:
            nodes: List of nodes being added to the group
            connections: Connections object from FlowManager
        """
        for node in nodes:
            self._remap_outgoing_connections(node, connections)
            self._remap_incoming_connections(node, connections)

    def after_incoming_connection(
        self, source_node: BaseNode, source_parameter: Parameter, target_parameter: Parameter
    ) -> None:
        super().after_incoming_connection(source_node, source_parameter, target_parameter)
        self._refresh_proxy_serializable(target_parameter)

    def after_outgoing_connection(
        self, source_parameter: Parameter, target_node: BaseNode, target_parameter: Parameter
    ) -> None:
        super().after_outgoing_connection(source_parameter, target_node, target_parameter)
        self._refresh_proxy_serializable(source_parameter)

    def after_outgoing_connection_removed(
        self, source_parameter: Parameter, target_node: BaseNode, target_parameter: Parameter
    ) -> None:
        # Instead of right_parameters, we should check the internal connections
        if target_node.parent_group == self:
            metadata_key = LEFT_PARAMETERS_KEY
        else:
            metadata_key = RIGHT_PARAMETERS_KEY
        self._cleanup_proxy_parameter(source_parameter, metadata_key)
        self._refresh_proxy_serializable(source_parameter)
        return super().after_outgoing_connection_removed(source_parameter, target_node, target_parameter)

    def after_incoming_connection_removed(
        self, source_node: BaseNode, source_parameter: Parameter, target_parameter: Parameter
    ) -> None:
        # Instead of left_parameters, we should check the internal connections.
        if source_node.parent_group == self:
            metadata_key = RIGHT_PARAMETERS_KEY
        else:
            metadata_key = LEFT_PARAMETERS_KEY
        self._cleanup_proxy_parameter(target_parameter, metadata_key)
        self._refresh_proxy_serializable(target_parameter)
        return super().after_incoming_connection_removed(source_node, source_parameter, target_parameter)

    def set_parameter_value(
        self,
        param_name: str,
        value: Any,
        *,
        initial_setup: bool = False,
        emit_change: bool = True,
        skip_before_value_set: bool = False,
    ) -> None:
        """Set a parameter, reading execution_environment's old Private Execution name as Isolated Execution.

        Mapped here, ahead of every converter: the Options converter replaces a value it does not
        offer with its first choice, so a group saved with Private Execution would otherwise open
        as Local Execution.

        Not a `SetParameterVersionCompatibilityCheck`, although those also run before the converters.
        A check is handed only the node, name and value, and when it applies its result replaces the
        rest of `SetParameterValueRequest`'s handling. Rewriting the value there would either run
        this node's value hooks during a workflow load, since `initial_setup` does not reach the
        check, or skip the connection checks and the unresolving of downstream nodes that follow it.
        This only renames a value, so the normal path has to carry on. It also covers a direct
        `set_parameter_value` call, which never reaches the manager.
        """
        if param_name == self.execution_environment.name and value == LEGACY_PRIVATE_EXECUTION:
            value = ISOLATED_EXECUTION
        super().set_parameter_value(
            param_name,
            value,
            initial_setup=initial_setup,
            emit_change=emit_change,
            skip_before_value_set=skip_before_value_set,
        )

    def after_value_set(self, parameter: Parameter, value: Any) -> None:
        super().after_value_set(parameter, value)
        self.subflow_execution_component.after_value_set(parameter, value)

    def add_nodes_to_group(self, nodes: list[BaseNode]) -> list[BaseNode]:
        """Add nodes to the group and track their connections.

        Args:
            nodes: List of nodes to add to the group

        Returns:
            The nodes actually added, including any tethered companions pulled in and any extra
            nodes a previous owner released alongside them.

        Raises:
            ValueError: If the nodes cannot be nested
            NodeGroupMembershipError: If the nodes could not all be moved into the group
        """
        # Pull in companions this group does not already hold, so a Start/End pair joins together.
        nodes = self._expand_with_tethered_nodes(nodes, companion_must_be_member=False)
        # A node already here has nothing to move and no wires to remap: it is confirmed as a member,
        # not re-added. The editor re-sends every member after creating a group or loading a workflow.
        already_members = [node for node in nodes if node.parent_group is self]
        nodes = [node for node in nodes if node.parent_group is not self]
        if not nodes:
            return already_members

        # Reject impossible nesting and secure the subflow BEFORE touching any membership state:
        # both can fail, and a half-applied add leaves the group and its members disagreeing about
        # who owns what, which later reads as a silently unresolved graph. Validated after the
        # expansion above, since a tethered companion can itself be a group.
        self._validate_nodes_can_be_nested(nodes)

        # Create subflow on-demand if it doesn't exist
        subflow_name = self.metadata.get("subflow_name")
        created_subflow_for_this_add = subflow_name is None
        if subflow_name is None:
            self._create_subflow()
            subflow_name = self.metadata.get("subflow_name")

        nodes = nodes + self._remove_nodes_from_existing_parents(nodes)
        self._add_nodes_to_group_dict(nodes)

        if subflow_name is not None:
            try:
                self._relocate_nodes(
                    nodes, destination_flow_name=subflow_name, rollback_flow_name=self.parent_flow_name
                )
            except NodeGroupMembershipError:
                # The moves already rolled themselves back; this group still has to stop claiming
                # nodes it does not hold, or it advertises members that are not in its subflow.
                self._drop_membership(nodes)
                if created_subflow_for_this_add:
                    self._discard_subflow_created_for_a_failed_add()
                raise

        connections = self._require_workflow().flows.connections
        node_names_in_group = set(self.nodes.keys())
        self.metadata["node_names_in_group"] = list(node_names_in_group)
        self.remap_to_internal(nodes, connections)
        self._map_external_connections_for_nodes(nodes, connections, node_names_in_group)

        return already_members + nodes

    def _expand_with_tethered_nodes(self, nodes: list[BaseNode], *, companion_must_be_member: bool) -> list[BaseNode]:
        """Expand a node list with its tethered companions, so a Start/End pair is never split.

        Only subflow groups enforce this: they own a real subflow, so a split pair would leave one
        half in the subflow and the other in the parent flow. A plain BaseNodeGroup is a visual
        grouping with no flow of its own, so it groups exactly what it was asked to.

        Args:
            nodes: The requested nodes.
            companion_must_be_member: Which direction is being expanded. On removal (`True`) only
                companions this group currently holds can be pulled out. On addition (`False`) only
                companions it does not already hold are worth adding — a companion owned by a
                different group follows its partner here, and
                `_remove_nodes_from_existing_parents` detaches it from the old owner so no group
                advertises a node it no longer holds.

        Returns:
            The requested nodes plus any companions, with duplicates skipped.
        """
        expanded = list(nodes)
        for node in nodes:
            for companion in node.get_nodes_to_group_with():
                if companion in expanded:
                    continue
                if (companion.name in self.nodes) is not companion_must_be_member:
                    continue
                expanded.append(companion)

        return expanded

    def _relocate_nodes(
        self, nodes: list[BaseNode], destination_flow_name: str, rollback_flow_name: str | None
    ) -> None:
        """Move every node into one flow, or put back whatever moved and report the failure.

        Both directions of a membership change are the same move: adding sends the nodes into this
        group's subflow, removing sends them back out to the flow holding the group, and either way a
        node that is itself a group brings its own subflow along. Neither direction may stop halfway.
        A half-applied move leaves the group and the flow hierarchy disagreeing about where a node
        lives, which the editor draws one way and a save writes the other.

        Args:
            nodes: The nodes to move, all of which end up in the destination or none do
            destination_flow_name: The flow that should hold them all afterwards
            rollback_flow_name: The flow they came from, to put them back in if the move fails, or
                None if it could not be determined — then a failed move is only logged, since there
                is nowhere to put them back

        Raises:
            NodeGroupMembershipError: If any node could not be moved, after the successful moves
                have been undone
        """
        moved_nodes: list[BaseNode] = []
        try:
            for node in nodes:
                self._move_node_to_flow(node, flow_name=destination_flow_name)
                moved_nodes.append(node)

            # Nest the inner groups only once every node is where it belongs, so a failed move above
            # has not yet disturbed the flow hierarchy.
            for node in nodes:
                self._nest_subflow_of(node, parent_subflow_name=destination_flow_name)
        except NodeGroupMembershipError:
            self._move_nodes_back(moved_nodes, destination_flow_name=rollback_flow_name)
            raise

    def _move_nodes_back(self, moved_nodes: list[BaseNode], destination_flow_name: str | None) -> None:
        """Undo moves after a membership change failed, taking each node's own subflow along.

        Best effort by nature: this runs while a membership change is already failing, so a move
        that also fails is logged rather than raised, otherwise the original cause would be lost.

        Args:
            moved_nodes: The nodes to put back
            destination_flow_name: The flow they should end up in again, or None if it is unknown —
                then the nodes are left where they are and the situation is logged
        """
        if destination_flow_name is None:
            logger.error(
                "%s could not find the flow to return %d node(s) to, so they may be left in the wrong flow",
                self.name,
                len(moved_nodes),
            )
            return

        for node in moved_nodes:
            try:
                self._move_node_to_flow(node, flow_name=destination_flow_name)
            except NodeGroupMembershipError:
                logger.exception(
                    "%s could not move '%s' back into '%s'; it may be left in the wrong flow",
                    self.name,
                    node.name,
                    destination_flow_name,
                )
                continue
            try:
                self._nest_subflow_of(node, parent_subflow_name=destination_flow_name)
            except NodeGroupMembershipError:
                logger.exception(
                    "%s moved '%s' back into '%s' but could not move its contents along",
                    self.name,
                    node.name,
                    destination_flow_name,
                )

    def _drop_membership(self, nodes: list[BaseNode]) -> None:
        """Stop claiming nodes after an add failed, so the group does not advertise what it lost.

        The nodes are dropped whether or not they made it back to their old flow: the add is failing,
        so claiming them would be a lie either way. A node that was in another group before the add
        is left group-less rather than returned to it, since that group has already released it --
        the artist has to drag it back in.

        Args:
            nodes: Every node the failed add tried to take on
        """
        for node in nodes:
            node.parent_group = None
            self.nodes.pop(node.name, None)
        self.metadata["node_names_in_group"] = list(self.nodes.keys())

    def _discard_subflow_created_for_a_failed_add(self) -> None:
        """Tear down a subflow that only exists because of an add that then failed in full.

        The group had no subflow before this add, so leaving it behind means the artist is left owning
        a flow they never asked for, created by an operation that reported failure. `_create_subflow`
        already cleans up after itself when the create is what failed; this covers the case where the
        create succeeded and a later move did not.

        Anything still inside is a rollback that could not complete, and is already logged as such.
        Deleting the flow then would take those nodes with it, so the subflow is kept and the group
        keeps pointing at it -- a flow the artist can still see beats nodes that silently vanish.
        """
        subflow_name = self.metadata.get("subflow_name")
        if subflow_name is None:
            return

        subflow = self._require_workflow().objects.get_as_type(subflow_name, ControlFlow)
        if subflow is None:
            self.metadata.pop("subflow_name", None)
            return

        if len(subflow.nodes) > 0:
            logger.warning(
                "%s is keeping subflow '%s' after a failed add: it still holds %d node(s) that could not be moved back",
                self.name,
                subflow_name,
                len(subflow.nodes),
            )
            return

        delete_result = self._handle_request_in_workflow(DeleteFlowRequest(flow_name=subflow_name))
        if isinstance(delete_result, DeleteFlowResultFailure):
            # Not worth failing the add twice over: it is already failing, and the message the artist
            # gets should be why their nodes did not move, not a leftover flow they cannot see.
            logger.warning(
                "%s could not delete the subflow '%s' it created for a failed add: %s",
                self.name,
                subflow_name,
                delete_result.result_details,
            )
            return

        self.metadata.pop("subflow_name", None)

    def _move_node_to_flow(self, node: BaseNode, flow_name: str) -> None:
        """Move one node into a Flow.

        Args:
            node: The node to move
            flow_name: The Flow it should end up in

        Raises:
            NodeGroupMembershipError: If the engine refused the move, carrying the reason it gave
        """
        move_request = MoveNodeToNewFlowRequest(node_name=node.name, target_flow_name=flow_name)
        move_result = self._handle_request_in_workflow(move_request)
        if not isinstance(move_result, MoveNodeToNewFlowResultSuccess):
            # Carry the engine's own reason rather than only logging it: this is the innermost thing
            # that knows why the move was refused, and the caller turns it into what the artist reads.
            msg = (
                f"Attempted to move '{node.name}' into '{flow_name}' for group '{self.name}'. "
                f"Failed because the move was refused: {move_result.result_details}"
            )
            raise NodeGroupMembershipError(msg)

    def _nest_subflow_of(self, node: BaseNode, parent_subflow_name: str) -> None:
        """Move a nested group's own subflow so it sits under the flow now holding the group.

        Keeps the flow hierarchy mirroring the group nesting, in both directions: when a group is
        added, its subflow moves under this group's subflow; when it is removed, its subflow moves
        back out to this group's parent flow. Without this the inner group's subflow stays parented
        to whatever flow was current when it was created, so saving walks right past it and the inner
        group's members are lost on load.

        Args:
            node: The node whose membership just changed; only groups own a subflow
            parent_subflow_name: The flow that should now own that group's subflow

        Raises:
            NodeGroupMembershipError: If the nested group's subflow could not be moved
        """
        if not isinstance(node, SubflowNodeGroup):
            return

        child_subflow_name = node.metadata.get("subflow_name")
        if not isinstance(child_subflow_name, str):
            # The nested group has no subflow yet; it will be created under this one on first add.
            return

        # Deliberately not swallowed: a group whose subflow was not moved still looks right in the
        # editor but loses its contents on save, so the caller has to hear about it. Both callers
        # turn this into a failure result (see NodeManager.on_add_nodes_to_node_group_request).
        try:
            self.engine.flow_manager.reparent_flow_in(self._require_workflow(), child_subflow_name, parent_subflow_name)
        except ValueError as err:
            msg = (
                f"Attempted to change what group '{node.name}' belongs to. "
                f"Failed because its contents could not be moved to '{parent_subflow_name}': {err}"
            )
            raise NodeGroupMembershipError(msg) from err

    def _map_external_connections_for_nodes(
        self, nodes: list[BaseNode], connections: Connections, node_names_in_group: set[str]
    ) -> None:
        """Map external connections for nodes being added to the group.

        Args:
            nodes: List of nodes being added
            connections: Connections object from FlowManager
            node_names_in_group: Set of all node names currently in the group
        """
        # TODO(https://github.com/griptape-ai/griptape-nodes-engine/issues/5272): Skip hidden iterative
        # tether params here. When a Start/End pair straddles the group boundary, proxying their tethers
        # deletes the originals and every replacement hop is rejected, destroying the pairing.

        # Group outgoing connections by (source_node, source_parameter) to reuse proxy parameters
        # Skip connections that already go to the NodeGroup itself (existing proxy parameters)
        outgoing_by_source: dict[tuple[str, str], list[Connection]] = {}
        for node in nodes:
            outgoing_connections = connections.get_all_outgoing_connections(node)
            for conn in outgoing_connections:
                if conn.target_node.name not in node_names_in_group and conn.target_node.name != self.name:
                    key = (conn.source_node.name, conn.source_parameter.name)
                    outgoing_by_source.setdefault(key, []).append(conn)

        # Group incoming connections by (source_node, source_parameter) to reuse proxy parameters
        # This ensures that when an external node connects to multiple internal nodes,
        # they share a single proxy parameter
        # Skip connections that already come from the NodeGroup itself (existing proxy parameters)
        incoming_by_source: dict[tuple[str, str], list[Connection]] = {}
        for node in nodes:
            incoming_connections = connections.get_all_incoming_connections(node)
            for conn in incoming_connections:
                if conn.source_node.name not in node_names_in_group and conn.source_node.name != self.name:
                    key = (conn.source_node.name, conn.source_parameter.name)
                    incoming_by_source.setdefault(key, []).append(conn)

        # Map outgoing connections - one proxy parameter per source parameter
        for conn_list in outgoing_by_source.values():
            self._map_external_connections_group(conn_list, is_incoming=False)

        # Map incoming connections - one proxy parameter per source parameter
        for conn_list in incoming_by_source.values():
            self._map_external_connections_group(conn_list, is_incoming=True)

    def _map_external_connections_group(self, conn_list: list[Connection], *, is_incoming: bool) -> None:
        """Map a group of external connections that share the same external parameter.

        Creates a single proxy parameter and connects all nodes through it.
        If an existing proxy parameter already handles the same internal source,
        it will be reused instead of creating a new one.

        Args:
            conn_list: List of connections sharing the same external parameter
            is_incoming: True if these are incoming connections to the group
        """
        if not conn_list:
            return

        # All connections share the same external parameter
        # For outgoing: the internal (source) parameter is shared
        # For incoming: the external (source) parameter is shared
        first_conn = conn_list[0]
        # Use source_parameter in both cases since we group by source
        grouped_parameter = first_conn.source_parameter

        # Check if there's an existing proxy parameter we can reuse
        existing_proxy = self._find_existing_proxy_for_source(
            first_conn.source_node, first_conn.source_parameter, is_incoming=is_incoming
        )

        # Delete all original connections first
        for conn in conn_list:
            request = DeleteConnectionRequest(
                conn.source_parameter.name,
                conn.target_parameter.name,
                conn.source_node.name,
                conn.target_node.name,
            )
            result = self._handle_request_in_workflow(request)
            if not isinstance(result, DeleteConnectionResultSuccess):
                logger.warning(
                    "%s failed to delete connection from %s.%s to %s.%s",
                    self.name,
                    conn.source_node.name,
                    conn.source_parameter.name,
                    conn.target_node.name,
                    conn.target_parameter.name,
                )

        # Use existing proxy or create a new one
        if existing_proxy is not None:
            proxy_parameter = existing_proxy
        else:
            proxy_parameter = self._create_proxy_parameter_for_connection(grouped_parameter, is_incoming=is_incoming)

        # Create connections for all external nodes through the single proxy
        for conn in conn_list:
            self._create_connections_for_proxy_single(proxy_parameter, conn, is_incoming=is_incoming)

    def _find_existing_proxy_for_source(
        self, source_node: BaseNode, source_parameter: Parameter, *, is_incoming: bool
    ) -> Parameter | None:
        """Find an existing proxy parameter that already handles the given source.

        For outgoing connections (is_incoming=False):
            Looks for a right-side proxy that has an incoming connection from the
            same internal source node/parameter.

        For incoming connections (is_incoming=True):
            Looks for a left-side proxy that has an incoming connection from the
            same external source node/parameter.

        Args:
            source_node: The source node of the connection
            source_parameter: The source parameter of the connection
            is_incoming: True if looking for incoming connection proxies

        Returns:
            The existing proxy parameter if found, None otherwise
        """
        connections = self._require_workflow().flows.connections

        # Determine which proxy parameters to check based on direction
        if is_incoming:
            proxy_param_names = self.metadata.get(LEFT_PARAMETERS_KEY, [])
        else:
            proxy_param_names = self.metadata.get(RIGHT_PARAMETERS_KEY, [])

        for proxy_name in proxy_param_names:
            proxy_param = self.get_parameter_by_name(proxy_name)
            if proxy_param is None:
                continue

            # Check incoming connections to this proxy parameter
            incoming_to_proxy = connections.get_incoming_connections_to_parameter(self, proxy_param)
            for conn in incoming_to_proxy:
                if conn.source_node.name == source_node.name and conn.source_parameter.name == source_parameter.name:
                    return proxy_param

        return None

    def _create_connections_for_proxy_single(
        self, proxy_parameter: Parameter, old_connection: Connection, *, is_incoming: bool
    ) -> None:
        """Create connections for a single external connection through a proxy parameter.

        Unlike create_connections_for_proxy, this assumes the proxy parameter already exists
        and is being shared by multiple connections.

        Args:
            proxy_parameter: The proxy parameter to connect through
            old_connection: The original connection being remapped
            is_incoming: True if this is an incoming connection to the group
        """
        create_first_connection = CreateConnectionRequest(
            source_parameter_name=old_connection.source_parameter.name,
            target_parameter_name=proxy_parameter.name,
            source_node_name=old_connection.source_node.name,
            target_node_name=self.name,
            is_node_group_internal=not is_incoming,
        )
        create_second_connection = CreateConnectionRequest(
            source_parameter_name=proxy_parameter.name,
            target_parameter_name=old_connection.target_parameter.name,
            source_node_name=self.name,
            target_node_name=old_connection.target_node.name,
            is_node_group_internal=is_incoming,
        )

        # Same check as in create_connections_for_proxy above, and for the same reason: this proxy
        # may actually be the group's own control_in / control_out, which must never be tracked
        # as a disposable proxy below.
        if proxy_parameter is self.control_in or proxy_parameter is self.control_out:
            self._connect_control_wire_through_group(old_connection, is_incoming=is_incoming)
            return
        self._wire_proxy(proxy_parameter, create_first_connection, create_second_connection)

    def remove_nodes_from_group(self, nodes: list[BaseNode]) -> list[BaseNode]:
        """Move nodes back out to this group's own flow and stop claiming them.

        Args:
            nodes: List of nodes to remove from the group

        Returns:
            The nodes actually removed, including any tethered companions pulled out.

        Raises:
            ValueError: If the nodes are not in this group
            NodeGroupMembershipError: If this group holds a subflow but its own flow cannot be
                found, or if any node could not be moved back out to it
        """
        # Pull out companions this group holds, so removing a Start node does not leave its End node
        # behind — the same split state the add path prevents, reached from the other direction.
        # Expand before validating: restricting to current members means expansion cannot introduce a
        # node that _validate_nodes_in_group would reject.
        nodes = self._expand_with_tethered_nodes(nodes, companion_must_be_member=True)
        self._validate_nodes_in_group(nodes)

        # Establish where the nodes are going before disturbing anything. A group holding a subflow
        # keeps its members inside it, so with no destination flow there is no way to get them back
        # out, and dropping the membership regardless would leave them stranded in a subflow nothing
        # claims. A group with no subflow never moved its members anywhere, so it needs no
        # destination and nothing has to move.
        parent_flow_name = self.parent_flow_name
        subflow_name = self.metadata.get("subflow_name")
        if subflow_name is not None and parent_flow_name is None:
            node_names = ", ".join(f"'{node.name}'" for node in nodes)
            msg = (
                f"Attempted to remove {node_names} from group '{self.name}'. "
                f"Failed because the flow holding the group could not be found, "
                f"so there is nowhere to move them back to."
            )
            raise NodeGroupMembershipError(msg)

        if parent_flow_name is not None:
            # Rolling back means going the way they came: into this group's subflow.
            self._relocate_nodes(nodes, destination_flow_name=parent_flow_name, rollback_flow_name=subflow_name)

        connections = self._require_workflow().flows.connections
        for node in nodes:
            node.parent_group = None
            self.nodes.pop(node.name)
        for node in nodes:
            self.unmap_node_connections(node, connections)

        self.metadata["node_names_in_group"] = list(self.nodes.keys())

        remaining_nodes = list(self.nodes.values())
        if remaining_nodes:
            node_names_in_group = set(self.nodes.keys())
            self._map_external_connections_for_nodes(remaining_nodes, connections, node_names_in_group)

        return nodes

    async def execute_subflow(self) -> None:
        """Execute the subflow and propagate output values.

        This helper method:
        1. Starts the local subflow execution
        2. Collects output values from internal nodes
        3. Sets them on the NodeGroup's output (right) proxy parameters

        Can be called by concrete subclasses in their aprocess() implementation.
        """
        subflow = self.metadata.get("subflow_name")
        if subflow is not None and isinstance(subflow, str):
            entry_node_name, _entry_param_name = self.resolve_inner_entry_node()
            result = await self.engine.flow_manager.on_start_local_subflow_request(
                StartLocalSubflowRequest(flow_name=subflow, start_node=entry_node_name), self._require_workflow()
            )

            if isinstance(result, StartLocalSubflowResultFailure):
                # Clear partial outputs to prevent inconsistent state
                self.parameter_output_values.clear()
                # Re-raise the error message directly without wrapping
                msg = str(result.result_details)
                # When the subflow said which node failed, the group wraps that failure; otherwise the group itself is
                # recorded as the node that failed.
                if result.failure_tree is None:
                    raise RuntimeError(msg)
                raise FailureTreeError(GroupFailure(node_name=self.name, inner=result.failure_tree), msg)

        self._propagate_output_values_from_internal_nodes()

    def _propagate_output_values_from_internal_nodes(self) -> None:
        """Collect output values from internal nodes and set them on proxy output parameters.

        For each right (output) proxy parameter, finds the internal node connected
        to it and copies the value to this group's parameter_output_values.
        """
        connections = self._require_workflow().flows.connections

        right_params = self.metadata.get(RIGHT_PARAMETERS_KEY, [])
        for proxy_param_name in right_params:
            proxy_param = self.get_parameter_by_name(proxy_param_name)
            if proxy_param is None:
                continue

            incoming_connections = connections.get_incoming_connections_to_parameter(self, proxy_param)
            if not incoming_connections:
                continue

            for connection in incoming_connections:
                if not connection.is_node_group_internal:
                    continue

                internal_node = connection.source_node
                internal_param = connection.source_parameter

                if internal_param.name in internal_node.parameter_output_values:
                    value = internal_node.parameter_output_values[internal_param.name]
                else:
                    value = internal_node._get_raw_parameter_value(internal_param.name)

                if value is not None:
                    self.parameter_output_values[proxy_param_name] = value
                break

    @abstractmethod
    async def aprocess(self) -> None:
        """Execute all nodes in the group.

        Must be implemented by concrete subclasses to define execution behavior.
        """

    def process(self) -> Any:
        """Synchronous process method - not used for proxy nodes."""

    def after_node_deleted(self) -> None:
        nodes_to_remove = list(self.nodes.values())
        self.remove_nodes_from_group(nodes_to_remove)
        subflow_name = self.metadata.get("subflow_name")
        if subflow_name is not None:
            subflow = self._require_workflow().objects.get_as_type(subflow_name, ControlFlow)
            if subflow is not None:
                delete_result = self._handle_request_in_workflow(DeleteFlowRequest(flow_name=subflow_name))
                if isinstance(delete_result, DeleteFlowResultFailure):
                    # This will propagate up to DeleteNodeRequest, and prevent the node from deleting.
                    msg = f"Failed to delete subflow {subflow_name} when deleting node {self.name}"
                    raise ValueError(msg)
            else:
                # Deleting a parent flow removes child flows before child nodes, so the subflow is
                # already gone by the time its group node is deleted.
                logger.debug(
                    "Node %s has a subflow name of %s but %s doesn't exist. Removing from metadata.",
                    self.name,
                    subflow_name,
                    subflow_name,
                )
            # Delete the subflow name since now there is no subflow attached.
            self.metadata.pop("subflow_name")

    @property
    def parent_flow_name(self) -> str | None:
        """The Flow this group node itself lives in, which is where its members came from.

        None when the group is not in a Flow at all, which the membership paths treat as "there is
        nowhere to put these nodes" rather than an error in itself.
        """
        try:
            return self._require_workflow().nodes.parent_flow_name(self.name)
        except KeyError:
            logger.warning("%s has no parent flow", self.name)
            return None

    @property
    def subflow_execution_component(self) -> SubflowExecutionComponent:
        """Get the subflow execution component for real-time status updates."""
        return self._subflow_execution_component
