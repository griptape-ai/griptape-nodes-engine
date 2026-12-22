from __future__ import annotations

import contextlib
import functools
import logging
import threading
import uuid
import warnings
from abc import ABC
from collections import Counter
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum, StrEnum, auto
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple, TypeVar

from griptape_nodes.common.strict_mode import STRICT_MODE, StrictModeScopeKind
from griptape_nodes.common.strict_mode_checks import RULES
from griptape_nodes.exe_types.core_types import (
    BaseNodeElement,
    ControlParameterInput,
    ControlParameterOutput,
    NodeMessageResult,
    Parameter,
    ParameterContainer,
    ParameterGroup,
    ParameterList,
    ParameterMessage,
    ParameterMode,
    ParameterTypeBuiltin,
)
from griptape_nodes.exe_types.list_rows import ListRows, flattened_items, handle_container_parameter
from griptape_nodes.exe_types.local_objects import LocalObjectScope
from griptape_nodes.exe_types.node_loading import loading_node_name
from griptape_nodes.exe_types.param_components.execution_status_component import ExecutionStatusComponent
from griptape_nodes.exe_types.parameter_mutation import _sanctioned_mutation
from griptape_nodes.exe_types.saved_structure import is_replaying_saved_structure
from griptape_nodes.exe_types.variable_resolver import VariableResolver
from griptape_nodes.node_library.library_registry import LibraryNameAndVersion, LibraryRegistry
from griptape_nodes.retained_mode.events.base_events import (
    ExecutionGriptapeNodeEvent,
    ProgressEvent,
    RequestPayload,
    build_execution_event,
)
from griptape_nodes.retained_mode.events.config_events import (
    GetConfigValueRequest,
    GetConfigValueResultSuccess,
    IsBetaFeatureEnabledRequest,
    IsBetaFeatureEnabledResultSuccess,
    SetConfigValueRequest,
)
from griptape_nodes.retained_mode.events.connection_events import (
    ListConnectionsForNodeRequest,
    ListConnectionsForNodeResultSuccess,
)
from griptape_nodes.retained_mode.events.parameter_events import (
    AddParameterToNodeRequest,
    RemoveElementEvent,
    RemoveParameterFromNodeRequest,
)
from griptape_nodes.retained_mode.events.resource_events import (
    GetExecutionDeviceRequest,
    GetExecutionDeviceResultSuccess,
)
from griptape_nodes.retained_mode.runtime.binding import NO_WORKFLOW
from griptape_nodes.retained_mode.runtime.context import WorkflowContextError
from griptape_nodes.retained_mode.variable_types import VariableScope  # noqa: TC001 - read at runtime by the converter
from griptape_nodes.traits.options import Options
from griptape_nodes.traits.widget import Widget
from griptape_nodes.utils import async_utils

if TYPE_CHECKING:
    from griptape_nodes.exe_types.core_types import NodeMessagePayload
    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.events.base_events import ExecutionPayload, ResultPayload
    from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

logger = logging.getLogger("griptape_nodes")

T = TypeVar("T")

NODE_GROUP_FLOW = "NodeGroupFlow"
NODE_DEFAULT_SIZE = {"width": 400, "height": 320}


class TransformedParameterValue(NamedTuple):
    """Return type for BaseNode.before_value_set() to transform both value and type.

    When before_value_set() needs to transform a parameter value to a different type
    (e.g., converting a string path to an artifact object), it can return this NamedTuple
    to inform the node manager of both the new value AND its type. This ensures proper
    type validation during parameter setting.

    If before_value_set() only transforms the value without changing its type, it can
    return the value directly without using this NamedTuple.

    Example:
        def before_value_set(self, parameter: Parameter, value: Any) -> Any:
            if parameter == self.artifact_param and isinstance(value, str):
                # Transform string to artifact
                artifact = self._create_artifact(value)
                # Return both transformed value and its type
                return TransformedParameterValue(
                    value=artifact,
                    parameter_type=self.artifact_param.output_type
                )
            return value

    Attributes:
        value: The transformed parameter value
        parameter_type: The type string of the transformed value (e.g., "ImageArtifact")
    """

    value: Any
    parameter_type: str


AsyncResult = Generator[Callable[[], T], T]

LOCAL_EXECUTION = "Local Execution"
ISOLATED_EXECUTION = "Isolated Execution"
# What Isolated Execution was called before it was renamed. Workflows saved before then hold this
# value, so a group's execution_environment reads it as ISOLATED_EXECUTION.
LEGACY_PRIVATE_EXECUTION = "Private Execution"
CONTROL_INPUT_PARAMETER = "Control Input Selection"


# Per-task flag: True only while ``await node.aprocess()`` is on the stack.
# The detector uses this to distinguish actual aprocess execution from the
# surrounding RUNTIME_EXECUTE scope, which also wraps input hydration.
# Hydration-time set_parameter_value calls run before/after_value_set hooks,
# and many real nodes (e.g. dynamic-pipeline diffuser nodes) legitimately
# call add_parameter / remove_parameter_element from those hooks; keying off
# the broader RUNTIME_EXECUTE scope would false-positive on every such node.
_in_aprocess: ContextVar[bool] = ContextVar("_node_types_in_aprocess", default=False)

# Which node's body is running, for the same window as the flag above. That flag answers "is any
# node running", which is what the detector and variable substitution want. Deciding whether a set
# records a result needs the identity as well: a running node can set a value on a *different*
# node, and on that node the value is an ordinary authored one, not something it produced.
_running_node: ContextVar[BaseNode | None] = ContextVar("_node_types_running_node", default=None)

# The node taking in a value through an incoming connection, while it sets that value and what its
# hooks derive from it (see `connection_feed_scope`).
_fed_node: ContextVar[BaseNode | None] = ContextVar("_node_types_fed_node", default=None)


class _ValueOrigin(Enum):
    """Where a parameter's value came from, when it wasn't an edit."""

    # This node's own run set it.
    RUN = "run"
    # It came in through an incoming connection, or the node derived it from one as it came in.
    CONNECTION = "connection"


@functools.cache
def _base_node_attribute_names() -> frozenset[str]:
    """The attributes every node has from ``BaseNode`` itself, which is engine bookkeeping rather than node state."""

    class _AttributeProbe(DataNode):
        def process(self) -> None:
            pass

    # Lazy import: library_registry imports BaseNode from this module,
    # so importing at module load creates a cycle.
    from griptape_nodes.node_library.library_registry import LibraryRegistry

    with LibraryRegistry.constructing_node(throwaway=True):
        probe = _AttributeProbe(name="attribute probe")
    return frozenset(vars(probe))


class _PreservedTemplate(NamedTuple):
    """A stored {VAR} template that must survive a resolved output value.

    A one-field wrapper rather than returning the template bare: the template can
    itself be any value, so a ``Any | <sentinel>`` return type would collapse to
    ``Any`` and pyright would not flag a caller that forgot the sentinel check.
    Wrapping makes ``_variable_template_to_preserve`` return ``... | None``, so
    forgetting the check is a real type error.
    """

    value: Any


def _differs(raw_value: Any, output_value: Any) -> bool:
    """Whether a stored template and a resolved output are different values.

    ``!=`` is not guaranteed to return a bool: numpy arrays and DataFrames
    return elementwise results whose truthiness raises. A stored template is a
    str/dict/list (that is what ``contains_variable_macro`` matches), but the
    output it is compared against can be any type a node chose to emit. Fall back
    to "same", which keeps the pre-existing behaviour of showing and storing the
    real output.

    This does not make such outputs safe in general: the ``old_value != value``
    comparison in ``TrackedParameterOutputValues.__setitem__`` is unguarded and
    raises first on every write after the first. Guarding only here keeps an
    elementwise ``__ne__`` from turning template preservation into a new failure
    mode; it does not fix the pre-existing one.
    """
    try:
        return bool(raw_value != output_value)
    except Exception:
        return False


@contextmanager
def aprocess_scope(
    precomputed_variables: dict[str, str | int] | None = None, node: BaseNode | None = None
) -> Iterator[None]:
    """Mark the enclosed block as the actual aprocess() execution.

    The framework wraps ``await node.aprocess()`` with this so the
    parameter-mutation-during-aprocess detector fires only for mutations
    that happen inside aprocess itself, not the surrounding hydration
    pass that also runs under the RUNTIME_EXECUTE strict-mode scope.

    Args:
        precomputed_variables: Optional variable dict from the orchestrator.
            When provided, the variable cache is pre-seeded so nodes resolve
            {VAR} tokens without a NodeManager lookup. This is required for
            worker-executed nodes (which have no registry access) and is a
            performance shortcut for in-process nodes.
        node: The node whose body is about to run. A value it sets on itself is
            what this run produced; one it sets on another node is not.
    """
    token = _in_aprocess.set(True)
    node_token = _running_node.set(node)
    # Pre-seed with orchestrator-resolved variables when provided; otherwise
    # VariableResolver.get_variables_if_enabled() will populate lazily on first call.
    cache_token = VariableResolver.seed_cache(precomputed_variables)
    try:
        yield
    finally:
        _in_aprocess.reset(token)
        _running_node.reset(node_token)
        VariableResolver.reset_cache(cache_token)


@contextmanager
def connection_feed_scope(node: BaseNode) -> Iterator[None]:
    """Mark the enclosed block as ``node`` taking in a value through an incoming connection.

    What ``node`` sets on itself meanwhile, the value and what its hooks derive from it, came from the
    connection, not an edit (see `BaseNode.parameters_set_by_run_or_connection`).
    """
    token = _fed_node.set(node)
    try:
        yield
    finally:
        _fed_node.reset(token)


class ImportDependency(NamedTuple):
    """Import dependency specification for a node.

    Attributes:
        module: The module name to import
        class_name: Optional class name to import from the module. If None, imports the entire module.
    """

    module: str
    class_name: str | None = None


class VariableAccess(StrEnum):
    """How a node interacts with a referenced variable."""

    READ = "read"
    WRITE = "write"
    READ_WRITE = "read_write"


@dataclass(frozen=True)
class VariableReference:
    """A reference to a workflow variable by name, scope, and access pattern.

    Nodes that read from or write to a named variable declare it via this dataclass
    so that serialization can persist only the variables that are actually used by
    the workflow graph (rather than every variable currently in engine state).

    Access is part of the hash/equality contract: the same variable may legitimately
    appear under different access modes from different nodes in the same flow (e.g. a
    GetVariable declares READ while a SetVariable declares READ_WRITE on the same name).
    Both entries are retained in the aggregated set so downstream consumers can merge
    them as needed.

    Attributes:
        name: The variable's name as the node knows it.
        scope: The scope the node uses to resolve the variable (HIERARCHICAL is the
            common case; the serializer will resolve the actual owning flow).
        access: Whether the node reads, writes, or both. Defaults to READ_WRITE as
            the safe choice when a node's access pattern is unknown or mixed.
    """

    name: str
    scope: VariableScope
    access: VariableAccess = VariableAccess.READ_WRITE


@dataclass
class NodeDependencies:
    """Dependencies that a node has on external resources.

    This class provides a way for nodes to declare their dependencies on workflows,
    static files, Python imports, and libraries. This information can be used by the system
    for workflow packaging, dependency resolution, and deployment planning.

    Attributes:
        referenced_workflows: Set of workflow names that this node references
        static_files: Set of static file names that this node depends on
        imports: Set of Python imports that this node requires
        libraries: Set of library names and versions that this node uses
        variable_references: Set of variable references this node reads or writes
    """

    referenced_workflows: set[str] = field(default_factory=set)
    static_files: set[str] = field(default_factory=set)
    imports: set[ImportDependency] = field(default_factory=set)
    libraries: set[LibraryNameAndVersion] = field(default_factory=set)
    variable_references: set[VariableReference] = field(default_factory=set)

    def aggregate_from(self, other: NodeDependencies) -> None:
        """Aggregate dependencies from another NodeDependencies object into this one.

        Args:
            other: The NodeDependencies object to aggregate from
        """
        # Aggregate all dependency types - no None checks needed since we use default_factory=set
        self.referenced_workflows.update(other.referenced_workflows)
        self.static_files.update(other.static_files)
        self.imports.update(other.imports)
        self.libraries.update(other.libraries)
        self.variable_references.update(other.variable_references)


class NodeResolutionState(StrEnum):
    """Possible states for a node during resolution."""

    UNRESOLVED = auto()
    RESOLVING = auto()
    RESOLVED = auto()


def get_library_names_with_publish_handlers(engine: Engine) -> list[str]:
    """Get names of all registered libraries that have PublishWorkflowRequest handlers.

    Takes the engine rather than reaching for the facade: a free function has no ``self`` to
    resolve it from, so its caller (a node, which has one) supplies it.
    """
    from griptape_nodes.retained_mode.events.workflow_events import PublishWorkflowRequest

    event_handlers = engine.library_manager.get_registered_event_handlers(PublishWorkflowRequest)

    # Always include Local and Isolated Execution as the first options
    library_names = [LOCAL_EXECUTION, ISOLATED_EXECUTION]

    # Add all registered library names that can handle PublishWorkflowRequest
    library_names.extend(sorted(event_handlers.keys()))

    return library_names


class BaseNode(ABC):
    # Attributes a node class keeps outside its parameters on purpose, set from its value or connection
    # hooks, which the strict-mode rule state-outside-parameters then leaves alone. Only for attributes
    # nothing that runs the node reads: a reopened workflow and a worker's copy never have them.
    attributes_outside_parameters: ClassVar[frozenset[str]] = frozenset()

    # Owned by a flow
    name: str
    metadata: dict[Any, Any]
    _parent_group: BaseNode | None
    # Node Context Fields
    current_spotlight_parameter: Parameter | None = None
    parameter_values: dict[str, Any]
    parameter_output_values: TrackedParameterOutputValues
    _local_objects: LocalObjectScope | None
    stop_flow: bool = False
    # False for a node built under ``LibraryRegistry.constructing_node(throwaway=True)``.
    broadcasts_events: bool = True
    root_ui_element: BaseNodeElement
    _state: NodeResolutionState
    _tracked_parameters: list[BaseNodeElement]
    # Set by the ObjectManager while this node is registered, so a node with queued changes is
    # flushed without the manager scanning every object after each request.
    _on_change_queued: Callable[[BaseNode], None] | None = None
    # Set by the ObjectManager when this node joins a workflow's objects; see `workflow`.
    _workflow: WorkflowRuntime | None = None
    _entry_control_parameter: Parameter | None = (
        None  # The control input parameter used to enter this node during execution
    )
    lock: bool = False  # When lock is true, the node is locked and can't be modified. When lock is false, the node is unlocked and can be modified.
    # True when the node reads RESOLVED only because a run passed through it while it was locked,
    # not because it executed. Unlocking such a node unresolves it so the next run executes it.
    resolved_while_locked: bool = False
    # What each `{...}` template on this node rendered to when it last started running, or None if it
    # has not run in this session. See `validate_before_workflow_run`.
    _templates_at_last_run: dict[str, Any] | None = None
    _cancellation_requested: threading.Event  # Event indicating if cancellation has been requested for this node
    _inputs_to_reset_after_execution: set[str]  # Input values a connection teardown deferred until this node finishes
    _deferred_inputs_were_reset: bool  # Whether one of those deferred resets actually fired
    _parameters_added_after_construction: set[str]
    _parameters_added_during_execution: set[str]
    # Where each parameter's value came from, when it wasn't an edit, until an edit sets it.
    _value_origins: dict[str, _ValueOrigin]
    _engine: Engine | None

    @property
    def parameters(self) -> list[Parameter]:
        return self.root_ui_element.find_elements_by_type(Parameter)

    @property
    def parameters_added_after_construction(self) -> set[str]:
        """Names of parameters the node grew outside its declarative ``__init__``.

        A parameter declared in ``__init__`` reappears whenever the node is recreated from its
        create command, even one built from the node's own metadata rather than hardcoded. One
        added later does not, so serialization has to recreate it by hand.
        """
        return self._parameters_added_after_construction

    @property
    def parameters_added_during_execution(self) -> set[str]:
        """Names of parameters the node is growing while it runs, a subset of the set above.

        These are scratch state rather than node shape: a node adds one to feed a helper and drops
        it when the run ends, so serialization leaves it out entirely. Only ever populated while a
        run is in flight -- the framework empties it when the run ends, so a parameter that outlived
        its run is durable structure from then on. Parameters a node builds from its value hooks are
        excluded too, because those arrive during input hydration and are meant to last, which is
        why this is narrower than ``parameters_added_after_construction``.
        """
        return self._parameters_added_during_execution

    @property
    def values_set_by_run(self) -> dict[str, Any]:
        """The values this node's own run gave its parameters, which nothing has set since.

        Such as a seed a node rolls while it runs. They are what the run computed with, so they
        travel back from a worker with the run's outputs (see `take_values_set_by_run`).
        """
        return {
            name: self.parameter_values[name]
            for name, origin in self._value_origins.items()
            if origin is _ValueOrigin.RUN and name in self.parameter_values
        }

    @property
    def parameters_set_by_run_or_connection(self) -> frozenset[str]:
        """The parameters whose value no edit set since a run or a connection did.

        This node's own run set it, such as a seed it rolled or the status it reported, or it came in
        through a connection, with what the node derived from it as it did, such as a preview. An undo
        leaves these out of what it compares, as results rather than changes.
        """
        return frozenset(self._value_origins)

    def __hash__(self) -> int:
        return hash(self.name)

    def __init__(
        self,
        name: str,
        metadata: dict[Any, Any] | None = None,
        state: NodeResolutionState = NodeResolutionState.UNRESOLVED,
        *,
        engine: Engine | None = None,
    ) -> None:
        """Initialize the node.

        Args:
            name: Node name, unique within its flow.
            metadata: Node metadata (node_type and library, plus optional extras).
            state: Initial resolution state.
            engine: The engine this node belongs to. Keyword-only and optional so a library's
                ``super().__init__(name, metadata=metadata)`` keeps working untouched.

                Nothing in the engine passes it today: ``LibraryRegistry.create_node`` builds
                nodes as ``node_class(name=name, metadata=metadata)``, and it cannot start
                passing an engine without breaking every library node and several engine-internal
                subclasses, all of which fix their signature at two arguments. So in practice a
                node resolves the ambient engine via ``current_engine()``. The parameter exists
                for embedders and tests that DO hold a reference, and so the fallback has
                somewhere to be overridden from -- which is what the unit tests use it for.
        """
        self._engine = engine
        self.name = name
        self._state = state
        self.broadcasts_events = not LibraryRegistry.is_constructing_throwaway_node()
        if metadata is None:
            self.metadata = {}
        else:
            self.metadata = metadata
        # The identity cached objects are held under. Display names are recycled -- delete Producer_1 and
        # the next node created gets Producer_1 back -- so caching under the name would let a new node
        # displace and free a dead node's object while a consumer still holds its key. An attribute rather
        # than a metadata entry, because metadata is client-writable and a replayed copy would give two
        # live nodes one identity. A worker's transient node adopts the orchestrator's through
        # ExecuteNodeRequest.local_object_source; it survives rename, so a renamed node keeps displacing
        # its own prior objects.
        self.local_object_source = f"{name}@{uuid.uuid4().hex[:8]}"
        self.parameter_values = {}
        self._list_rows = ListRows(self)
        self.parameter_output_values = TrackedParameterOutputValues(self)
        self._local_objects = None
        self.root_ui_element = BaseNodeElement()
        # Set the node context for the root element
        self.root_ui_element._node_context = self
        self.process_generator = None
        self._tracked_parameters = []
        self._cancellation_requested = threading.Event()
        self._inputs_to_reset_after_execution = set()
        self._deferred_inputs_were_reset = False
        self._parameters_added_after_construction = set()
        self._parameters_added_during_execution = set()
        self._value_origins = {}
        self._parent_group = None
        self.set_entry_control_parameter(None)

    @property
    def engine(self) -> Engine:
        """The engine this node belongs to.

        Node machinery reaches managers and dispatches requests through here rather than the
        process-wide ``GriptapeNodes`` facade. The facade remains what it is documented to be:
        the surface for separately-versioned library code and saved workflow files.

        For a node built without an explicit engine -- which is every node the engine itself
        creates -- this is the engine holding the workflow the node joined, so its managers and its
        workflow always belong to one engine. Before the node joins one, such as during its
        ``__init__``, it resolves the ambient engine, the same process-wide resolution the facade
        would have done. What the migration buys is not per-node isolation
        but the classification it forced: questions about workflow state now travel as requests,
        which is what makes them answerable from inside a worker.
        """
        if self._engine is None and self._workflow is not None:
            return self._workflow.engine
        if self._engine is None:
            # Deferred import: griptape_nodes.retained_mode.engine pulls in the manager graph,
            # which pulls in the event payloads, which import this module for
            # NodeDependencies/NodeResolutionState. Importing it at module scope is a cycle.
            from griptape_nodes.retained_mode.engine import current_engine

            return current_engine()
        return self._engine

    @property
    def workflow(self) -> WorkflowRuntime | None:
        """The workflow whose objects this node joined, or None for a node that never joined one.

        Set when the node joins a workflow's objects, so it is None while the node's ``__init__``
        runs and for nodes built only to be inspected. A worker's copy of a node names the runtime
        the worker keeps for the orchestrator's workflow. A deleted node keeps naming the workflow
        it was in.
        """
        return self._workflow

    @property
    def state(self) -> NodeResolutionState:
        """Get the current resolution state of the node.

        Existence as @property facilitates subclasses overriding the getter for dynamic/computed state.
        """
        return self._state

    @state.setter
    def state(self, new_state: NodeResolutionState) -> None:
        self._state = new_state

    @property
    def parent_group(self) -> BaseNode | None:
        return self._parent_group

    @parent_group.setter
    def parent_group(self, parent_group: BaseNode | None) -> None:
        self._parent_group = parent_group

    @property
    def is_frozen(self) -> bool:
        """Whether a run passes through this node without executing it, keeping its current values.

        A run marks a frozen node done instead of queueing it, pushes no upstream values into it,
        and hands downstream nodes the values it already holds. A locked node is frozen. Subclasses
        that never execute (see ``ConfigurationNode``) are frozen without being locked, so the
        engine can still write their values.
        """
        return self.lock

    def prepare_to_run_again(self) -> None:
        """Clear this node's resolution so it executes again, and tell the editor it did.

        Frozen nodes keep the values they hold, so they are left alone.

        Unlike a bare ``make_node_unresolved``, the change event fires from every state
        rather than only from the ones that made visible progress: a node that is about to
        run needs its status cleared in the editor even if it already looked unresolved.
        """
        if self.is_frozen:
            return

        self.make_node_unresolved(
            current_states_to_trigger_change_event={
                NodeResolutionState.UNRESOLVED,
                NodeResolutionState.RESOLVED,
                NodeResolutionState.RESOLVING,
            }
        )

    # This is gross and we need to have a universal pass on resolution state changes and emission of events. That's what this ticket does!
    # https://github.com/griptape-ai/griptape-nodes-engine/issues/994
    def make_node_unresolved(self, current_states_to_trigger_change_event: set[NodeResolutionState] | None) -> None:
        # See if the current state is in the set of states to trigger a change event.
        if current_states_to_trigger_change_event is not None and self.state in current_states_to_trigger_change_event:
            # Trigger the change event.
            # Send an event to the GUI so it knows this node has changed resolution state.
            from griptape_nodes.retained_mode.events.execution_events import NodeUnresolvedEvent

            self.engine.event_manager.put_event(self.execution_event(NodeUnresolvedEvent(node_name=self.name)))
        self.state = NodeResolutionState.UNRESOLVED
        # NOTE: _entry_control_parameter is NOT cleared here as it represents execution context
        # that should persist through the resolve/unresolve cycle during a single execution

    def set_entry_control_parameter(self, parameter: Parameter | None) -> None:
        """Set the control parameter that was used to enter this node.

        This should only be called by the ControlFlowContext during execution.

        Args:
            parameter: The control input parameter that triggered this node's execution, or None to clear
        """
        self._entry_control_parameter = parameter

    @property
    def is_cancellation_requested(self) -> bool:
        """Check if cancellation has been requested for this node.

        Returns:
            True if cancellation has been requested, False otherwise
        """
        return self._cancellation_requested.is_set()

    def request_cancellation(self) -> None:
        """Request cancellation of this node's execution.

        Sets a flag that the node can check during long-running operations
        to cooperatively cancel execution.
        """
        self._cancellation_requested.set()

    def clear_cancellation(self) -> None:
        """Clear the cancellation request flag."""
        self._cancellation_requested.clear()

    def _set_workflow(self, workflow: WorkflowRuntime) -> None:
        """Record the workflow whose objects this node joined. Only the ObjectManager calls this."""
        self._workflow = workflow
        # Objects put from `__init__` had no workflow to belong to until now, so closing it releases them.
        self.engine.resource_manager.tag_untagged_objects_for_workflow(
            owner=self.local_objects.owner, source=self.local_object_source, workflow=workflow
        )

    def _handle_request_in_workflow(self, request: RequestPayload) -> ResultPayload:
        """Send `request` through the workflow this node joined.

        A node that never joined one, such as during its ``__init__`` or a helper a library builds
        without adding it, sends through its engine bound to no workflow. Requests about the engine
        still answer, and a request that acts on a workflow fails rather than act on whichever
        workflow the caller happens to be in.
        """
        if self._workflow is None:
            with self.engine.bind_workflow(NO_WORKFLOW):
                return self.engine.handle_request(request)
        return self._workflow.handle_request(request)

    async def _ahandle_request_in_workflow(self, request: RequestPayload) -> ResultPayload:
        """Like `_handle_request_in_workflow`, awaiting the request."""
        if self._workflow is None:
            with self.engine.bind_workflow(NO_WORKFLOW):
                return await self.engine.ahandle_request(request)
        return await self._workflow.ahandle_request(request)

    def execution_event(self, payload: ExecutionPayload) -> ExecutionGriptapeNodeEvent:
        """An execution event about this node, naming the workflow it joined (None when it never joined one)."""
        return build_execution_event(payload, self._event_workflow_id())

    def _event_workflow_id(self) -> str | None:
        """The id of the workflow this node's events name: the one it joined, or None."""
        if self._workflow is None:
            return None
        return self._workflow.workflow_id

    def _require_workflow(self) -> WorkflowRuntime:
        """The workflow this node joined, for engine code that acts on it.

        Raises:
            WorkflowContextError: The node never joined a workflow.
        """
        if self._workflow is None:
            msg = f"Attempted to use node '{self.name}' in its workflow. Failed because the node isn't in a workflow."
            raise WorkflowContextError(msg)
        return self._workflow

    def set_change_listener(self, listener: Callable[[BaseNode], None] | None) -> None:
        """Call ``listener`` whenever this node queues a change, and now if one is already queued."""
        self._on_change_queued = listener
        if listener is not None and self._tracked_parameters:
            listener(self)

    def queue_element_change(self, element: BaseNodeElement) -> None:
        """Queue an element for the next batched UI update, once per flush."""
        if element in self._tracked_parameters:
            return
        self._tracked_parameters.append(element)
        if self._on_change_queued is not None:
            self._on_change_queued(self)

    def emit_parameter_changes(self) -> None:
        if self._tracked_parameters:
            for parameter in self._tracked_parameters:
                parameter._emit_alter_element_event_if_possible()
            self._tracked_parameters.clear()

    def allow_incoming_connection(
        self,
        source_node: BaseNode,  # noqa: ARG002
        source_parameter: Parameter,  # noqa: ARG002
        target_parameter: Parameter,  # noqa: ARG002
    ) -> bool:
        """Callback to confirm allowing a Connection coming TO this Node."""
        return True

    def allow_outgoing_connection(
        self,
        source_parameter: Parameter,  # noqa: ARG002
        target_node: BaseNode,  # noqa: ARG002
        target_parameter: Parameter,  # noqa: ARG002,
    ) -> bool:
        """Callback to confirm allowing a Connection going OUT of this Node."""
        return True

    @classmethod
    def allow_incoming_connection_by_class(
        cls,
        source_node_class: type[BaseNode] | None,  # noqa: ARG003
        source_parameter_name: str | None,  # noqa: ARG003
        target_parameter_name: str,  # noqa: ARG003
    ) -> bool:
        """Class-level validation for incoming connections (no instantiation required).

        This method is called during serialization when node instances don't exist yet.
        Override this method in subclasses to restrict connections based on node type.

        Args:
            source_node_class: Class of the source node (may be None if unknown)
            source_parameter_name: Output name of the source parameter (may be None if unknown)
            target_parameter_name: Input name of the target parameter

        Returns:
            True if the connection is allowed, False otherwise
        """
        return True

    @classmethod
    def allow_outgoing_connection_by_class(
        cls,
        target_node_class: type[BaseNode],  # noqa: ARG003
        source_parameter_name: str,  # noqa: ARG003
        target_parameter_name: str | None,  # noqa: ARG003
    ) -> bool:
        """Class-level validation for outgoing connections (no instantiation required).

        This method is called during serialization when node instances don't exist yet.
        Override this method in subclasses to restrict connections based on node type.

        Args:
            target_node_class: Class of the target node
            source_parameter_name: Output name of the source parameter
            target_parameter_name: Input name of the target parameter (may be None if unknown)

        Returns:
            True if the connection is allowed, False otherwise
        """
        return True

    def before_incoming_connection(
        self,
        source_node: BaseNode,  # noqa: ARG002
        source_parameter_name: str,  # noqa: ARG002
        target_parameter_name: str,  # noqa: ARG002
    ) -> None:
        """Callback before validating a Connection coming TO this Node."""
        return

    def after_incoming_connection(
        self,
        source_node: BaseNode,  # noqa: ARG002
        source_parameter: Parameter,  # noqa: ARG002
        target_parameter: Parameter,  # noqa: ARG002
    ) -> None:
        """Callback after a Connection has been established TO this Node."""
        return

    def before_outgoing_connection(
        self,
        source_parameter_name: str,  # noqa: ARG002
        target_node: BaseNode,  # noqa: ARG002
        target_parameter_name: str,  # noqa: ARG002
    ) -> None:
        """Callback before validating a Connection going OUT of this Node."""
        return

    def after_outgoing_connection(
        self,
        source_parameter: Parameter,  # noqa: ARG002
        target_node: BaseNode,  # noqa: ARG002
        target_parameter: Parameter,  # noqa: ARG002
    ) -> None:
        """Callback after a Connection has been established OUT of this Node."""
        return

    def before_incoming_connection_removed(
        self,
        source_node: BaseNode,  # noqa: ARG002
        source_parameter: Parameter,  # noqa: ARG002
        target_parameter: Parameter,  # noqa: ARG002
    ) -> None:
        """Callback before a Connection TO this Node is REMOVED."""
        return

    def after_incoming_connection_removed(
        self,
        source_node: BaseNode,
        source_parameter: Parameter,
        target_parameter: Parameter,
    ) -> None:
        """Callback after a Connection TO this Node was REMOVED."""
        for callback in target_parameter.on_incoming_connection_removed:
            callback(target_parameter, source_node.name, source_parameter.name)

    def before_outgoing_connection_removed(
        self,
        source_parameter: Parameter,  # noqa: ARG002
        target_node: BaseNode,  # noqa: ARG002
        target_parameter: Parameter,  # noqa: ARG002
    ) -> None:
        """Callback before a Connection OUT of this Node is REMOVED."""
        return

    def after_outgoing_connection_removed(
        self,
        source_parameter: Parameter,
        target_node: BaseNode,
        target_parameter: Parameter,
    ) -> None:
        """Callback after a Connection OUT of this Node was REMOVED."""
        for callback in source_parameter.on_outgoing_connection_removed:
            callback(source_parameter, target_node.name, target_parameter.name)

    def before_value_set(
        self,
        parameter: Parameter,  # noqa: ARG002
        value: Any,
    ) -> Any | TransformedParameterValue:
        """Callback when a Parameter's value is ABOUT to be set.

        Custom nodes may elect to override the default behavior by implementing this function in their node code.

        This gives the node an opportunity to perform custom logic before a parameter is set. This may result in:
          * Further mutating the value that would be assigned to the Parameter
          * Mutating other Parameters or state within the Node

        Args:
            parameter: the Parameter on this node that is about to be changed
            value: the value intended to be set. A direct `set_parameter_value()` call has already run it through
                the Parameter's converters and validators. A SetParameterValueRequest (a UI edit or a value pushed
                over a connection) calls this hook first, on the value as requested, before any converters or
                validators run.
                For a ParameterList fed by a connection to the list itself, this is only what the connection
                delivered, and the list's own items are not included. It isn't called when one of those items changes.

        Returns:
            The final value to set for the Parameter. This gives the Node logic one last opportunity to mutate the value
            before it is assigned. Can return either:
              * The transformed value directly (if type doesn't change)
              * TransformedParameterValue(value=..., parameter_type=...) to specify both value and type
                when transforming to a different type (e.g., string to artifact)
        """
        # Default behavior is to do nothing to the supplied value.
        return value

    def after_value_set(
        self,
        parameter: Parameter,  # noqa: ARG002
        value: Any,  # noqa: ARG002
    ) -> None:
        """Callback AFTER a Parameter's value was set.

        Custom nodes may elect to override the default behavior by implementing this function in their node code.

        This gives the node an opportunity to perform custom logic after a parameter is set. This may result in
        changing other Parameters on the node.

        Args:
            parameter: the Parameter on this node that was just changed
            value: the value that was set (already converted, validated, and possibly mutated by the node code).
                For a ParameterList fed by a connection to the list itself, this is the list the node reads:
                what the connection delivered, then the list's own items.

        Returns:
            Nothing
        """
        # Default behavior is to do nothing.
        return None  # noqa: RET501

    def get_nodes_to_group_with(self) -> list[BaseNode]:
        """Nodes that must share this node's node group membership.

        Override when a node is only meaningful alongside a partner, e.g. an iterative Start node
        and its paired End node. Node groups both pull these in on add and pull them out on remove,
        so the pair is never split across a group boundary.
        """
        return []

    def after_node_deleted(self) -> None:
        """Called before a node is deleted. Override to perform cleanup (e.g. deleting a loaded subflow)."""
        return

    def after_settings_changed(self, **kwargs: Any) -> None:  # noqa: ARG002
        """Callback for when the settings of this Node are changed."""
        # Waiting for https://github.com/griptape-ai/griptape-nodes-engine/issues/1309
        return

    def on_node_message_received(
        self,
        optional_element_name: str | None,
        message_type: str,
        message: NodeMessagePayload | None,
    ) -> NodeMessageResult:
        """Callback for when a message is sent directly to this node.

        Custom nodes may elect to override this method to handle specific message types
        and implement custom communication patterns with external systems.

        If optional_element_name is provided, this method will attempt to find the
        element and delegate the message handling to that element's on_message_received method.

        Args:
            optional_element_name: Optional element name this message relates to
            message_type: String indicating the message type for parsing
            message: Message payload of any type

        Returns:
            NodeMessageResult: Result containing success status, details, and optional response
        """
        # If optional_element_name is provided, delegate to the specific element
        if optional_element_name is not None:
            element = self.root_ui_element.find_element_by_name(optional_element_name)
            if element is None:
                return NodeMessageResult(
                    success=False,
                    details=f"Node '{self.name}' received message for element '{optional_element_name}' but no element with that name was found",
                    response=None,
                )
            # Delegate to the element's message handler
            result = element.on_message_received(message_type, message)
            if result is None:
                return NodeMessageResult(
                    success=False,
                    details=f"Element '{optional_element_name}' received message type '{message_type}' but no handler was available",
                    response=None,
                )
            return result

        # If no element name specified, fall back to node-level handling
        return NodeMessageResult(
            success=False,
            details=f"Node '{self.name}' was sent a message of type '{message_type}'. Failed because no message handler was specified for this node. Implement the on_node_message_received method in this node class in order for it to receive messages.",
            response=None,
        )

    def does_name_exist(self, param_name: str) -> bool:
        for parameter in self.parameters:
            if parameter.name == param_name:
                return True
        return False

    def add_parameter(self, param: Parameter) -> None:
        """Adds a Parameter to the Node. Control and Data Parameters are all treated equally."""
        self._report_parameter_mutation_if_in_aprocess(parameter_name=param.name, mutation="add_parameter")
        if any(char.isspace() for char in param.name):
            msg = f"Failed to add Parameter `{param.name}`. Parameter names cannot currently any whitespace characters. Please see https://github.com/griptape-ai/griptape-nodes-engine/issues/714 to check the status on a remedy for this issue."
            raise ValueError(msg)
        if self.does_name_exist(param.name):
            msg = f"Cannot have duplicate names on parameters. Encountered two instances of '{param.name}'."
            raise ValueError(msg)
        driver = self._driver_of(param)
        parameter_group = (
            self.get_group_by_name_or_element_id(param.parent_element_name) if param.parent_element_name else None
        )
        if parameter_group is not None:
            # add_node_element runs this check on the other branch.
            self._reject_shared_names(param)
            parameter_group.add_child(param)
        else:
            self.add_node_element(param)
        if driver is not None:
            self._list_rows.sync_driven_lists(driver)
        self._record_parameter_add_scope(param.name)
        self._emit_parameter_lifecycle_event(param)

    def _driver_of(self, param: Parameter) -> ParameterList | None:
        """The list `param` is driven by, or None. A driver has to be declared on the node before the list it drives."""
        if not isinstance(param, ParameterList) or param.driven_by is None:
            return None
        driver = self.get_parameter_by_name(param.driven_by)
        if driver is None:
            msg = f"Attempted to add list '{param.name}' to node '{self.name}'. Failed because it is driven by '{param.driven_by}', which is not declared on the node yet."
            raise ValueError(msg)
        if not isinstance(driver, ParameterList):
            msg = f"Attempted to add list '{param.name}' to node '{self.name}'. Failed because it is driven by '{param.driven_by}', which is not a list."
            raise TypeError(msg)
        return driver

    def _reject_shared_names(self, element: BaseNodeElement) -> None:
        """Refuse an element, or anything inside it, whose name another element on the node already has.

        Requests name elements, and a name lookup takes the first match, so a shared name could aim a later
        move or add at the wrong element. Replaying a saved workflow skips this, since it may already hold one.
        """
        if is_replaying_saved_structure():
            return
        added = [element, *element.find_elements_by_type(BaseNodeElement)]
        added_ids = {id(each) for each in added}
        name_counts = Counter(each.name for each in added)
        name_counts.update(
            each.name
            for each in self.root_ui_element.find_elements_by_type(BaseNodeElement)
            if id(each) not in added_ids
        )
        for each in added:
            if name_counts[each.name] > 1:
                msg = f"Attempted to add '{each.name}' to the node. Failed because another parameter or group on the node already has that name."
                raise ValueError(msg)

    def remove_parameter_element_by_name(self, element_name: str) -> None:
        element = self.root_ui_element.find_element_by_name(element_name)
        if element is not None:
            self.remove_parameter_element(element)

    def remove_parameter_element(self, param: BaseNodeElement) -> None:
        self._report_parameter_mutation_if_in_aprocess(parameter_name=param.name, mutation="remove_parameter_element")
        self._parameters_added_after_construction.discard(param.name)
        self._parameters_added_during_execution.discard(param.name)
        # Emit event before removal if it's a Parameter
        if isinstance(param, Parameter):
            self._emit_parameter_lifecycle_event(param)
        for child in param.find_elements_by_type(BaseNodeElement):
            self.remove_node_element(child)
        self.remove_node_element(param)

    def get_group_by_name_or_element_id(self, group: str) -> ParameterGroup | None:
        group_items = self.root_ui_element.find_elements_by_type(ParameterGroup)
        for group_item in group_items:
            if group in (group_item.name, group_item.element_id):
                return group_item
        return None

    def add_node_element(self, ui_element: BaseNodeElement) -> None:
        self._reject_shared_names(ui_element)
        # Set the node context before adding to ensure proper propagation
        ui_element._node_context = self
        self.root_ui_element.add_child(ui_element)

    def remove_node_element(self, ui_element: BaseNodeElement) -> None:
        self.root_ui_element.remove_child(ui_element)

    def get_current_parameter(self) -> Parameter | None:
        return self.current_spotlight_parameter

    def _set_parameter_visibility(self, names: str | list[str], *, visible: bool) -> None:
        """Sets the visibility of one or more parameters.

        Args:
            names (str or list of str): The parameter name(s) to update.
            visible (bool): Whether to show (True) or hide (False) the parameters.
        """
        if isinstance(names, str):
            names = [names]

        for name in names:
            parameter = self.get_parameter_by_name(name)
            if parameter is not None:
                parameter.update_ui_options({"hide": not visible})

    def get_message_by_name_or_element_id(self, element: str) -> ParameterMessage | None:
        element_items = self.root_ui_element.find_elements_by_type(ParameterMessage)
        for element_item in element_items:
            if element in (element_item.name, element_item.element_id):
                return element_item
        return None

    def _set_message_visibility(self, names: str | list[str], *, visible: bool) -> None:
        """Sets the visibility of one or more messages.

        Args:
            names (str or list of str): The message name(s) to update.
            visible (bool): Whether to show (True) or hide (False) the messages.
        """
        if isinstance(names, str):
            names = [names]

        for name in names:
            message = self.get_message_by_name_or_element_id(name)
            if message is not None:
                message.update_ui_options({"hide": not visible})

    def hide_message_by_name(self, names: str | list[str]) -> None:
        self._set_message_visibility(names, visible=False)

    def show_message_by_name(self, names: str | list[str]) -> None:
        self._set_message_visibility(names, visible=True)

    def hide_parameter_by_name(self, names: str | list[str]) -> None:
        """Hides one or more parameters by name."""
        self._set_parameter_visibility(names, visible=False)

    def show_parameter_by_name(self, names: str | list[str]) -> None:
        """Shows one or more parameters by name."""
        self._set_parameter_visibility(names, visible=True)

    def _update_option_choices(self, param: str, choices: list[str], default: str) -> None:
        """Updates the model selection parameter with a new set of choices.

        This method is intended to be called by subclasses to set the available
        models for the driver. It modifies the 'model' parameter's `Options` trait
        to reflect the provided choices.

        Args:
            param: The name of the parameter representing the model selection or the Parameter object itself.
            choices: A list of model names to be set as choices.
            default: The default model name to be set. It must be one of the provided choices.
        """
        parameter = self.get_parameter_by_name(param)
        if parameter is not None:
            # Find the Options trait by type since element_id is a UUID
            traits = parameter.find_elements_by_type(Options)
            if traits:
                trait = traits[0]  # Take the first Options trait
                trait.choices = choices

                if default in choices:
                    parameter.default_value = default
                    self.set_parameter_value(param, default)
                else:
                    msg = f"Default model '{default}' is not in the provided choices."
                    raise ValueError(msg)

            else:
                msg = f"No Options trait found for parameter '{param}'."
                raise ValueError(msg)
        else:
            msg = f"Parameter '{param}' not found for updating model choices."
            raise ValueError(msg)

    def _remove_options_trait(self, param: str) -> None:
        """Removes the options trait from the specified parameter.

        This method is intended to be called by subclasses to remove the
        `Options` trait from a parameter, if it exists.

        Args:
            param: The name of the parameter from which to remove the `Options` trait.
        """
        parameter = self.get_parameter_by_name(param)
        if parameter is not None:
            # Find the Options trait by type since element_id is a UUID
            traits = parameter.find_elements_by_type(Options)
            if traits:
                trait = traits[0]  # Take the first Options trait
                parameter.remove_trait(trait)
            else:
                msg = f"No Options trait found for parameter '{param}'."
                raise ValueError(msg)
        else:
            msg = f"Parameter '{param}' not found for removing options trait."
            raise ValueError(msg)

    def _replace_param_by_name(  # noqa: PLR0913, PLR0917
        self,
        param_name: str,
        new_param_name: str,
        new_output_type: str | None = None,
        tooltip: str | list[dict] | None = None,
        default_value: Any = None,
        ui_options: dict | None = None,
    ) -> None:
        """Replaces a parameter in the node configuration.

        This method is used to replace a parameter with a new name and
        optionally update its tooltip and default value.

        Args:
            param_name (str): The name of the parameter to replace.
            new_param_name (str): The new name for the parameter.
            new_output_type (str, optional): The new output type for the parameter.
            tooltip (str, list[dict], optional): The new tooltip for the parameter.
            default_value (Any, optional): The new default value for the parameter.
            ui_options (dict, optional): UI options for the parameter.
        """
        param = self.get_parameter_by_name(param_name)
        if param is not None:
            param.name = new_param_name
            if tooltip is not None:
                param.tooltip = tooltip
            if default_value is not None:
                param.default_value = default_value
            if new_output_type is not None:
                param.output_type = new_output_type
            if ui_options is not None:
                param.ui_options = ui_options
        else:
            msg = f"Parameter '{param_name}' not found in node configuration."
            raise ValueError(msg)

    def initialize_spotlight(self) -> None:
        # Create a linked list of parameters for spotlight navigation.
        curr_param = None
        prev_param = None
        for parameter in self.parameters:
            if (
                ParameterMode.INPUT in parameter.get_mode()
                and ParameterTypeBuiltin.CONTROL_TYPE.value not in parameter.input_types
            ):
                if not self.current_spotlight_parameter or prev_param is None:
                    # Use the original parameter and assign it to current spotlight
                    self.current_spotlight_parameter = parameter
                    prev_param = parameter
                    # go on to the next one because prev and next don't need to be set yet.
                    continue
                # prev_param will have been initialized at this point
                curr_param = parameter
                prev_param.next = curr_param
                curr_param.prev = prev_param
                prev_param = curr_param

    # Advance the current index to the next index
    def advance_parameter(self) -> bool:
        if self.current_spotlight_parameter is not None and self.current_spotlight_parameter.next is not None:
            self.current_spotlight_parameter = self.current_spotlight_parameter.next
            return True
        self.current_spotlight_parameter = None
        return False

    def get_parameter_by_element_id(self, param_element_id: str) -> Parameter | None:
        candidate = self.root_ui_element.find_element_by_id(element_id=param_element_id)
        if (candidate is not None) and (isinstance(candidate, Parameter)):
            return candidate
        return None

    def get_parameter_by_name(self, param_name: str) -> Parameter | None:
        return self.root_ui_element.find_element_by_type_and_name(Parameter, param_name)

    def get_element_by_name_and_type(
        self, elem_name: str, element_type: type[BaseNodeElement] | None = None
    ) -> BaseNodeElement | None:
        find_type = element_type if element_type is not None else BaseNodeElement
        return self.root_ui_element.find_element_by_type_and_name(find_type, elem_name)

    def set_parameter_value(
        self,
        param_name: str,
        value: Any,
        *,
        initial_setup: bool = False,
        emit_change: bool = True,
        skip_before_value_set: bool = False,
    ) -> None:
        """Attempt to set a Parameter's value.

        The value goes to `parameter_values`. A Parameter with an OUTPUT, set while this node's own body
        is running, additionally records it in `parameter_output_values`, since a running node is
        computing and what it computes is what travels back when its library runs in its own process.

        The Node may choose to store a different value (or type) than what was passed in.
        Conversion callbacks on the Parameter may raise Exceptions, which will cancel
        the value assignment. Similarly, validator callbacks may reject the value and
        raise an Exception.

        Exceptions should be handled by the caller; this may result in canceling
        a running Flow or forcing an upstream object to alter its assumptions.

        Changing a Parameter may trigger other Parameters within the Node
        to be changed.

        Args:
            param_name: the name of the Parameter on this node that is about to be changed
            value: the value intended to be set
            emit_change: whether to emit a parameter lifecycle event, defaults to True
            initial_setup: Whether this value is being set as the initial setup on the node, defaults to False. When True, the value is not given to any before/after hooks.
            skip_before_value_set: Whether to skip the before_value_set hook, defaults to False. Used when before_value_set has already been called earlier in the flow.
        """
        parameter = self.get_parameter_by_name(param_name)
        if parameter is None:
            err = f"Attempted to set value for Parameter '{param_name}' but no such Parameter could be found."
            raise KeyError(err)
        if self._list_rows.write_from_node(
            parameter, value, initial_setup=initial_setup, running=_running_node.get() is self
        ):
            return
        # THESE MAY RAISE EXCEPTIONS. These can cause a running Flow to be canceled, or
        # cause a calling object to alter its assumptions/behavior. The value requested
        # to be assigned will NOT be set.
        candidate_value = self._list_rows.convert_and_validate(parameter, value, initial_setup=initial_setup)
        self._list_rows.check_row_within_max_items(parameter, candidate_value, initial_setup=initial_setup)
        self._list_rows.check_connected_list_within_max_items(parameter, candidate_value, initial_setup=initial_setup)

        # Allow custom node logic to prepare and possibly mutate the value before it is actually set.
        if not initial_setup:
            # A row's hooks run while it is being set, so they mustn't replace its list's rows.
            with self._list_rows.hooks_running(parameter.parent_container_name):
                if skip_before_value_set:
                    final_value = candidate_value
                else:
                    final_value = self.before_value_set(parameter=parameter, value=candidate_value)
                # ACTUALLY SET THE NEW VALUE
                self.parameter_values[param_name] = final_value
                self._also_record_as_result(parameter, final_value)
                self._record_who_set(parameter)

                # Allow custom node logic to respond after it's been set.
                # A connected list's hook sees the list the node now reads, its rows' items included.
                with self._reporting_state_set_by("after_value_set"):
                    self.after_value_set(
                        parameter=parameter, value=self._list_rows.read_with_rows(parameter, final_value)
                    )
            if emit_change:
                self._emit_parameter_lifecycle_event(parameter)
        else:
            self.parameter_values[param_name] = candidate_value
            self._also_record_as_result(parameter, candidate_value)
            self._record_who_set(parameter)
        if parameter.parent_container_name is not None:
            container = self.get_parameter_by_name(parameter.parent_container_name)
            if isinstance(container, ParameterContainer):
                self._list_rows.rows_changed(container, initial_setup=initial_setup)

    @staticmethod
    def _convert_and_validate(parameter: Parameter, value: Any) -> Any:
        """Run the parameter's converters on `value`, then its validators on the result."""
        candidate_value = BaseNode._convert_value(parameter, value)
        for validator in parameter.validators:
            validator(parameter, candidate_value)
        return candidate_value

    @staticmethod
    def _convert_value(parameter: Parameter, value: Any) -> Any:
        """Run the parameter's converters on `value`, and a list's item converters on each of its items first."""
        candidate_value = value
        if isinstance(parameter, ParameterList):
            candidate_value = parameter.convert_items(candidate_value)
        for converter in parameter.converters:
            candidate_value = converter(candidate_value)
        return candidate_value

    def _also_record_as_result(self, parameter: Parameter, value: Any) -> None:
        """Additionally record `value` in `parameter_output_values` if it is something this run produced.

        `parameter_values` always keeps the value, so this only ever adds. What it adds is reach: of the
        node's two stores, `parameter_output_values` is the one that survives egress from a worker, which
        ships produced values back and leaves the node's `parameter_values` behind. A node that reports
        its result with the setter is therefore empty when its library runs isolated, unless the result
        is recorded here as well. Writing both is what a library node does by hand today; doing it in the
        setter is the same thing for the nodes that do not.

        Moving the value here instead of copying it would not do: `parameter_output_values` is transient,
        cleared before each run and by `clear_node`, and a value set during a run often has to outlive it.
        `SeedParameter` is the example -- it rolls a seed mid-run so you can turn randomizing off and keep
        the seed that gave you a result you liked.

        A run is the window because outside it the node is being authored rather than computing, and it
        has to be *this* node running, not any node: a running node can set a value on another node, which
        is how a value reaches a connected input and how a node driving a subflow feeds it. That value is
        not the recipient's result, and filing it as one would lose it to the recipient's pre-run clear.

        A Parameter with no OUTPUT has no port to publish on, and a container's child never travels on its
        own account -- `handle_container_parameter` rebuilds the whole container from its children, and it
        is the container that publishes.
        """
        if (
            _running_node.get() is self
            and parameter.parent_container_name is None
            and ParameterMode.OUTPUT in parameter.allowed_modes
        ):
            self.parameter_output_values[parameter.name] = value

    def _record_who_set(self, parameter: Parameter) -> None:
        """Record where `parameter`'s value came from, for `values_set_by_run` and `parameters_set_by_run_or_connection`.

        The run's window is the same as `_also_record_as_result`'s: this node's body running. A
        connection's is this node taking in a value through it (`connection_feed_scope`). A value set
        any other way, such as by an edit or loading the workflow, is an edit. A container's child is
        left out, as there: its container travels for it.
        """
        if parameter.parent_container_name is None:
            if _running_node.get() is self:
                self._value_origins[parameter.name] = _ValueOrigin.RUN
                return
            if _fed_node.get() is self:
                self._value_origins[parameter.name] = _ValueOrigin.CONNECTION
                return
        self._value_origins.pop(parameter.name, None)

    def take_values_set_by_run(self, values: dict[str, Any]) -> None:
        """Take the values a run of this node set on its parameters where it ran, such as in a worker.

        Written straight in, as the run's outputs are: the node's value hooks already ran where the
        node ran, and running them again here would treat the run's value as an edit.
        """
        for name, value in values.items():
            self.parameter_values[name] = value
            self._value_origins[name] = _ValueOrigin.RUN

    def set_initial_node_size(
        self, width: int = NODE_DEFAULT_SIZE["width"], height: int = NODE_DEFAULT_SIZE["height"]
    ) -> None:
        """Set the node's UI size. Node authors can call this to give the node a default or custom size.

        Args:
            width: Width in pixels.
            height: Height in pixels.
        """
        if "size" not in self.metadata:
            self.metadata["size"] = {"width": width, "height": height}

    def kill_parameter_children(self, parameter: Parameter) -> None:
        for child in parameter.find_elements_by_type(Parameter):
            self._handle_request_in_workflow(
                RemoveParameterFromNodeRequest(parameter_name=child.name, node_name=self.name)
            )

    def get_parameter_value(self, param_name: str) -> Any:
        """The value a node reads, with a held object substituted for the key standing in for it.

        A `serializable=False` parameter's value is held in the process that produced it and travels as a
        key, so this is where the key becomes the object again -- the node reads its parameter normally.
        Engine code that moves values between nodes, saves them, or sends them to the editor wants the key
        and calls `_get_raw_parameter_value`, which is also the one to override for a computed value.

        The reading parameter's own declaration is not consulted. Only the producer declares the flag, and
        its key travels down connections to consumers that declare nothing -- gating translation on the
        reader would hand those consumers the key string instead of the object.

        Raises:
            RuntimeError: if the value is a key this process is no longer holding, naming the parameter.
        """
        value = self._get_raw_parameter_value(param_name)
        return self.local_objects.resolve_if_held(value, parameter_name=param_name, node_name=self.name)

    def _get_raw_parameter_value(self, param_name: str) -> Any:
        """The value as stored, with no cached-object substitution. Engine-internal.

        What is in a parameter is a reference when the object is cached, and a reference is what has to
        travel to a worker, into a saved workflow, or to the editor. Node authors want
        `get_parameter_value` and have no use for this one, which is why it is private: two public readers
        would only raise the question of which to pick.

        Saving, dispatch, events and metadata all read through here, so an engine subclass computing a
        value rather than storing it overrides this rather than the public wrapper -- an override there
        would be bypassed by every one of them.
        """
        param = self.get_parameter_by_name(param_name)
        if param is None:
            return None
        # Scoped to ParameterList rather than ParameterContainer: the gate's checks are
        # list-shaped (isinstance list, max_items), and no concrete non-list container exists
        # (ParameterDictionary is abstract with no implementations). If one lands, lift this to
        # ParameterContainer and have each subclass supply its own payload-shape check.
        if isinstance(param, ParameterList) and self._has_connected_whole_list_value(param):
            return self._connected_list_with_rows(param)
        if isinstance(param, ParameterContainer):
            return handle_container_parameter(self, param)
        if param_name in self.parameter_values:
            value = self.parameter_values[param_name]
        else:
            value = param.default_value
        if (
            isinstance(value, str)
            and VariableResolver.contains_variable_macro(value)
            and _in_aprocess.get()
            and not self._param_has_incoming_connection(param_name)
            and param.allow_variable_substitution
        ):
            value = self._resolve_variables_in_string(value)
        return value

    def get_parameter_list_value(self, param: str) -> list:
        """Flattens the given param from self.params into a single list.

        Args:
            param (str): Name of the param key in self.params.

        Returns:
            list: Flattened list of items from the param.
        """
        raw = self.get_parameter_value(param) or []  # ← Fallback for None
        # The same flattening `max_items` counts with, so the limit covers exactly these items.
        return list(flattened_items(raw))

    def remove_parameter_value(self, param_name: str) -> None:
        parameter = self.get_parameter_by_name(param_name)
        if parameter is None:
            err = f"Attempted to remove value for Parameter '{param_name}' but parameter doesn't exist."
            raise KeyError(err)
        if isinstance(parameter, ParameterContainer):
            # Drops a value a connection handed the list, and leaves its rows as they are.
            self.parameter_values.pop(param_name, None)
        elif param_name in self.parameter_values:
            # Reset the parameter to default.
            default_val = parameter.default_value
            # A row's set also tells its list.
            self.set_parameter_value(param_name, default_val)
        else:
            err = f"Attempted to remove value for Parameter '{param_name}' but no value was set."
            raise KeyError(err)

    def reset_input_value_after_execution(self, param_name: str) -> None:
        """Reset this input to its default once the node stops executing, rather than right now.

        Deleting a connection into an input that cannot hold a value on its own resets that input to
        the parameter default. Doing that while the node is mid-`process` would make it finish on the
        default instead of the value it is actually running on, so the reset waits until it is done.
        """
        self._inputs_to_reset_after_execution.add(param_name)

    def reset_deferred_input_values(self) -> None:
        """Apply any input resets that were deferred while this node was executing.

        Called once execution ends, however it ends. A parameter whose value has gone away in the
        meantime needs no reset and is not an error.

        Records that a reset fired rather than acting on it. The node's resolution state is not
        settled until the driver reaps the task, which happens after this runs, so unresolving from
        here would be overwritten moments later. See `consume_deferred_reset_flag`.
        """
        deferred_param_names = self._inputs_to_reset_after_execution
        self._inputs_to_reset_after_execution = set()
        for param_name in deferred_param_names:
            if param_name in self.parameter_values:
                self.remove_parameter_value(param_name)
                self._deferred_inputs_were_reset = True

    def consume_deferred_reset_flag(self) -> bool:
        """Whether a deferred input reset fired during the execution that just ended.

        Clears the flag on the way out, so the run that follows does not start from a node still
        claiming a reset that belonged to the last one.
        """
        was_reset = self._deferred_inputs_were_reset
        self._deferred_inputs_were_reset = False
        return was_reset

    def routing_state_for_sync(self) -> dict[str, Any] | None:
        """Run state a subclass's `get_next_control_output()` needs carried back from a worker.

        A plain attribute a subclass's own `process()` writes never travels back from a worker's
        copy of the node (only parameter values do), so a node whose control-flow routing branches
        on one needs it carried across that boundary explicitly, as a dict the subclass defines and
        owns. `None` means this node type has nothing to carry.
        """
        return None

    def apply_synced_routing_state(self, routing_state: dict[str, Any]) -> None:  # noqa: B027
        """Apply routing state a worker's run of this node carried back. Paired with `routing_state_for_sync`."""

    def get_next_control_output(self) -> Parameter | None:
        # The default behavior for nodes is to find the first control output found.
        # Advanced nodes can override this behavior (e.g., nodes that have multiple possible
        # control paths).
        for param in self.parameters:
            if (
                ParameterTypeBuiltin.CONTROL_TYPE.value == param.output_type
                and ParameterMode.OUTPUT in param.allowed_modes
            ):
                return param
        return None

    # Must save the values of the output parameters in NodeContext.
    def process(self) -> AsyncResult | None:
        raise NotImplementedError

    async def aprocess(self) -> None:
        """Async version of process().

        Default implementation wraps the existing process() method to maintain backwards compatibility.
        Subclasses can override this method to provide direct async implementation.
        """
        result = self.process()

        if result is None:
            # Simple synchronous node - nothing to do
            return

        if isinstance(result, Generator):
            try:
                # Start the generator
                func = next(result)

                while True:
                    # Send result back and get next callable
                    func_result = await async_utils.to_thread(func)
                    func = result.send(func_result)

            except StopIteration:
                # Generator is done
                return
        else:
            # Some other return type - log warning but continue
            logger.warning("Node %s process() returned unexpected type: %s", self.name, type(result))

    # if not implemented, it will return no issues.
    def validate_before_workflow_run(self) -> list[Exception] | None:
        """Runs before the entire workflow is run.

        A RESOLVED node whose `{...}` templates would now render differently from when it last ran
        is stale, and so is everything downstream of it: a variable changed, the project changed, or
        substitution was switched off. Comparing what the templates render to, rather than tracking
        every way a variable can change, makes the answer the same whichever way it changed.
        """
        if self.lock or self.state != NodeResolutionState.RESOLVED:
            return None
        if not self._template_values():
            return None
        variables = VariableResolver.get_variables_without_memoizing(self.engine, self._workflow, self.name)
        if self._templates_at_last_run == self._render_templates(variables):
            return None
        self.make_node_unresolved(current_states_to_trigger_change_event={NodeResolutionState.RESOLVED})
        self._require_workflow().flows.connections.unresolve_future_nodes(self)
        return None

    def record_templates_for_run(self, variables: dict[str, str | int] | None) -> None:
        """Remember what this node's `{...}` templates render to with the variables it is about to run with.

        `variables` is None when substitution is off, so the templates render as written.
        """
        self._templates_at_last_run = self._render_templates(variables)

    def validate_before_node_run(self) -> list[Exception] | None:
        """Runs on the ORCHESTRATOR, immediately before this node is dispatched.

        Structural checks only: what a parameter declares, whether a value is present, what the graph
        looks like. This process may be nothing like the one that runs the node -- a library whose nodes
        execute in a worker is installed here with its edit-time dependencies only, and a value produced
        by a worker is held there and cannot be read from here.

        It runs in a worker thread, not on the engine's event loop, so a slow check doesn't freeze the
        editor or other flows; the node waits for it before running. Setting parameter values and
        sending events from here is safe. Engine requests run on this thread too, so keep them to quick
        lookups, and don't touch asyncio objects or await anything.

        For anything that needs the real thing -- a loaded model, a tensor an upstream node produced --
        use `validate_in_execution_environment`, which runs where the node runs.
        """
        return None

    def validate_in_execution_environment(self) -> list[Exception] | None:
        """Runs in the process that executes this node, immediately before `aprocess()`.

        The counterpart to `validate_before_node_run`: same purpose, different place. Here the node's
        execution dependencies are importable and its input values are the objects themselves, so this
        is where a check that needs a built model or a real tensor belongs.

        Called on both paths, so a library behaves the same whether or not its nodes run in a worker.
        Returning exceptions fails the node without running it, and the orchestrator reports that as a
        validation failure rather than as a crash.

        Inspection only: read a tensor's shape, confirm a model is already loaded. Building the thing
        being checked is what this hook exists to stop. It runs synchronously on the executing process's
        event loop, so a slow check on a worker holds up everything else that worker is asked to do,
        including cancelling the node.

        Not a substitute for the other two hooks. This one cannot run before the flow starts, and it
        sees a transient node with no connections, so a question about the graph has no answer here.
        """
        return None

    def can_queue_for_execution(self) -> bool:
        """Check if this node is ready to be queued for execution.

        This hook allows nodes to implement custom readiness checks before being
        added to the execution queue. If this returns False, the node will be kept
        in a waiting state and re-checked later.

        Returns:
            True if the node can be queued for execution, False otherwise.

        Note:
            By default, all nodes are considered ready. Override this method to
            implement custom readiness logic (e.g., waiting for external resources,
            rate limiting, time-based delays, etc.).
        """
        return True

    # It could be quite common to want to validate whether or not a parameter is empty.
    # this helper function can be used within the `validate_before_workflow_run` method along with other validations
    #
    # Example:
    """
    def validate_before_workflow_run(self) -> list[Exception] | None:
        exceptions = []
        prompt_error = self.validate_empty_parameter(
            param="prompt", additional_msg="Please provide a prompt to generate an image.", skip_if_connected=True
        )
        if prompt_error:
            exceptions.append(prompt_error)
        return exceptions if exceptions else None
    """

    def validate_empty_parameter(
        self, param: str, additional_msg: str = "", *, skip_if_connected: bool = False
    ) -> Exception | None:
        """Report a text parameter that holds no text.

        Pass ``skip_if_connected=True`` from ``validate_before_workflow_run``: it runs before any
        connection has delivered a value, so a connected parameter may hold nothing yet. That is not a
        blank; the upstream node provides the value when it runs, and a missing one is reported there.
        Leave it off at run time, where the connection has already delivered and an empty value is a
        real error.
        """
        if skip_if_connected and self._param_has_incoming_connection(param):
            return None
        param_value = self.parameter_values.get(param, None)
        node_name = self.name
        if not isinstance(param_value, str) or not param_value.strip():
            msg = str(f"Parameter \"{param}\" was left blank for node '{node_name}'. {additional_msg}").strip()
            return ValueError(msg)
        return None

    @property
    def execution_device(self) -> str:
        """The compute device this node should run on: "cuda", "mps" or "cpu".

        Answered by the engine, which detects the machine's backends without importing a
        framework. Every model-wrapping library currently imports torch purely to call
        `torch.cuda.is_available()`, which pulls an execution-time dependency into whichever
        process asks -- including one that only edits, where the import fails outright.

            def process(self) -> None:
                model = model.to(self.execution_device)

        Falls back to "cpu" if the engine cannot determine the backends, because a node that
        cannot pick a device is worse than one running slowly.
        """
        result = self.engine.handle_request(GetExecutionDeviceRequest())
        if isinstance(result, GetExecutionDeviceResultSuccess):
            return result.device
        logger.warning(
            "Node %s could not determine an execution device (%s); using cpu.",
            self.name,
            result.result_details,
        )
        return "cpu"

    @property
    def available_compute(self) -> list[str]:
        """Every compute backend this machine has, in detection order.

        Cpu first, then any accelerator found. NOT ranked: `available_compute[0]` is "cpu" even on
        a machine with a GPU. Use
        `execution_device` to get the device to actually run on; this list answers "what
        exists here", which is a different question.

        For a node that wants to decide for itself rather than take `execution_device`.
        """
        result = self.engine.handle_request(GetExecutionDeviceRequest())
        if isinstance(result, GetExecutionDeviceResultSuccess):
            return result.available
        # A GPU-less machine still takes the success path above, so reaching here means detection
        # itself failed. Logged because a node branching on this list would otherwise take its CPU
        # path on an accelerated machine with nothing to show why.
        logger.warning("Could not detect compute backends; reporting cpu only. %s", result.result_details)
        return ["cpu"]

    def is_beta_feature_enabled(self, feature_id: str) -> bool:
        """Whether a beta feature declared by this node's library is on.

        The feature must be listed in the `beta_features` section of the library JSON. Returns the
        user's choice from the Beta Features settings page, or the feature's default when they
        haven't made one. Logs a warning and returns False when the library doesn't declare a
        valid feature with this id.

        Always create the parameters a feature uses, and only hide or show them based on this, so
        workflows saved with the feature on still open with it off.
        """
        library_name = self.metadata.get("library")
        if library_name is None:
            logger.warning(
                "Attempted to check beta feature '%s' for node '%s'. Failed because the node doesn't belong to a library.",
                feature_id,
                self.name,
            )
            return False

        # A failure here is an author mistake this method reports itself, so keep the dispatcher
        # from also logging it as an error on every node created and every run.
        result = self.engine.handle_request(
            IsBetaFeatureEnabledRequest(
                feature_id=feature_id, library_name=library_name, failure_log_level=logging.DEBUG
            )
        )
        if not isinstance(result, IsBetaFeatureEnabledResultSuccess):
            logger.warning("%s The feature is treated as off for node '%s'.", result.result_details, self.name)
            return False

        return result.enabled

    def get_config_value(self, service: str, value: str) -> str:
        warnings.warn(
            "get_config_value() is deprecated. Use GetSecretValueRequest for secrets/API keys or "
            "GetConfigValueRequest for other config values. Both are answered by the main engine "
            "even when your node runs in an isolated process, where the manager accessors are "
            "refused.",
            UserWarning,
            stacklevel=2,
        )

        result = self.engine.handle_request(GetConfigValueRequest(category_and_key=f"nodes.{service}.{value}"))
        # Typed loosely on purpose: config values are `Any`, and an absent key has always
        # come back as None here despite the declared return type.
        config_value: Any = result.value if isinstance(result, GetConfigValueResultSuccess) else None
        return config_value

    def set_config_value(self, service: str, value: str, new_value: str) -> None:
        warnings.warn(
            "set_config_value() is deprecated. Use SetSecretValueRequest for secrets/API keys or "
            "SetConfigValueRequest for other config values. Both are answered by the main engine "
            "even when your node runs in an isolated process, where the manager accessors are "
            "refused.",
            UserWarning,
            stacklevel=2,
        )

        self.engine.handle_request(SetConfigValueRequest(category_and_key=f"nodes.{service}.{value}", value=new_value))

    @property
    def local_objects(self) -> LocalObjectScope:
        """This node's view of the process-local object store, for a resource it reuses across runs.

        A value passed between nodes does not need this: mark the output parameter `serializable=False` and
        assign the object to it. The engine holds it, sends the key on, and releases it when the value is
        replaced or this node goes away.
        """
        if self._local_objects is None:
            self._local_objects = LocalObjectScope(node=self, library=self.metadata.get("library"))
        return self._local_objects

    def clear_node(self) -> None:
        # set state to unresolved
        self.state = NodeResolutionState.UNRESOLVED
        # delete all output values potentially generated
        self.parameter_output_values.clear()
        # Clear cancellation flag
        self.clear_cancellation()
        # Clear the spotlight linked list
        # First, clear all next/prev pointers to break the linked list
        current = self.current_spotlight_parameter
        while current is not None:
            next_param = current.next
            current.next = None
            current.prev = None
            current = next_param
        # Then clear the reference to the first spotlight parameter
        self.current_spotlight_parameter = None

    def get_node_dependencies(self) -> NodeDependencies | None:
        """Return the dependencies that this node has on external resources.

        This base implementation collects library dependencies from Widget traits
        on parameters. Subclasses should call super().get_node_dependencies() and
        aggregate their own dependencies using NodeDependencies.aggregate_from().

        This method can be overridden by nodes that have additional dependencies on:
        - Referenced workflows: Other workflows that this node calls or references
        - Static files: Files that this node reads from or requires for operation
        - Python imports: Modules or classes that this node imports beyond standard dependencies

        This information can be used by the system for workflow packaging, dependency
        resolution, deployment planning, and ensuring all required resources are available.

        Returns:
            NodeDependencies object containing the node's dependencies, or None if the node
            has no external dependencies beyond the standard framework dependencies.

        Example:
            def get_node_dependencies(self) -> NodeDependencies | None:
                # Start with base class dependencies (Widget traits)
                deps = super().get_node_dependencies()
                if deps is None:
                    deps = NodeDependencies()

                # Add this node's specific dependencies
                deps.referenced_workflows.update({"image_processing_workflow", "validation_workflow"})
                deps.static_files.update({"config.json", "model_weights.pkl"})
                deps.imports.update({
                    ImportDependency("numpy"),
                    ImportDependency("sklearn.linear_model", "LinearRegression"),
                    ImportDependency("custom_module", "SpecialProcessor")
                })
                return deps
        """
        widget_libraries: set[LibraryNameAndVersion] = set()

        logger.debug("Getting dependencies for node: %s", self.name)

        for parameter in self.parameters:
            widgets = parameter.find_elements_by_type(Widget)
            for widget in widgets:
                if widget.library:
                    try:
                        library = LibraryRegistry.get_library(widget.library)
                        library_data = library.get_library_data()
                        widget_libraries.add(
                            LibraryNameAndVersion(
                                library_name=library_data.name,
                                library_version=library_data.metadata.library_version,
                            )
                        )
                    except KeyError:
                        logger.warning(
                            "Library '%s' not found for Widget '%s'",
                            widget.library,
                            widget,
                        )

        if widget_libraries:
            logger.debug("Node '%s' has widget library dependencies: %s", self.name, widget_libraries)
            return NodeDependencies(libraries=widget_libraries)
        return None

    def append_value_to_parameter(self, parameter_name: str, value: Any) -> None:
        # Add the value to the node
        if parameter_name in self.parameter_output_values:
            try:
                self.parameter_output_values[parameter_name] = self.parameter_output_values[parameter_name] + value
            except TypeError:
                try:
                    self.parameter_output_values[parameter_name].append(value)
                except Exception as e:
                    msg = f"Value is not appendable to parameter '{parameter_name}' on {self.name}"
                    raise RuntimeError(msg) from e
        else:
            self.parameter_output_values[parameter_name] = value

        # ProgressEvent carries a streamed *delta* that the UI concatenates into the
        # same field, so emitting it would rebuild the resolved text on top of the
        # preserved template one chunk at a time -- the same leak shape as
        # publish_update_to_parameter. Streaming is display-only; the accumulated
        # output value above is what downstream nodes read.
        #
        # Suppression has to be re-checked here rather than inferred from the write
        # above: the assignment branches emitted a display-suppressed
        # AlterElementEvent via __setitem__, but the in-place `.append()` fallback
        # never goes through __setitem__ and so emitted nothing at all.
        #
        # This is a display decision, so it asks _variable_template_to_preserve --
        # the same predicate __setitem__ used -- and not the narrower
        # should_preserve_stored_template. Disagreeing with __setitem__ would leave
        # the field suppressed but still receiving deltas, which is the leak.
        if (
            self._variable_template_to_preserve(parameter_name, self.parameter_output_values[parameter_name])
            is not None
        ):
            return

        # Publish the event up!
        self.engine.event_manager.put_event(
            ProgressEvent(
                value=value,
                node_name=self.name,
                parameter_name=parameter_name,
                open_workflow_id=self._event_workflow_id(),
            )
        )

    def publish_update_to_parameter(self, parameter_name: str, value: Any) -> None:
        from griptape_nodes.retained_mode.events.execution_events import ParameterValueUpdateEvent

        parameter = self.get_parameter_by_name(parameter_name)
        if parameter:
            data_type = parameter.type
            self.parameter_output_values[parameter_name] = value
            # The write above already emitted a display-suppressed AlterElementEvent.
            # Suppress here too, or this event lands second and overwrites the
            # template the UI was just told to keep.
            payload = ParameterValueUpdateEvent(
                node_name=self.name,
                parameter_name=parameter_name,
                data_type=data_type,
                value=self.get_display_value_for_output(parameter_name, value),
            )

            self.engine.event_manager.put_event(self.execution_event(payload))
        else:
            msg = f"Parameter '{parameter_name} doesn't exist on {self.name}'"
            raise RuntimeError(msg)

    def reorder_elements(self, element_order: list[str] | list[int] | list[str | int]) -> None:
        """Reorder the elements of this node.

        Args:
            element_order: A list of element names or indices in the desired order.
                         Can mix names and indices. Names take precedence over indices.

        Example:
            # Reorder by names
            node.reorder_elements(["element1", "element2", "element3"])

            # Reorder by indices
            node.reorder_elements([0, 2, 1])

            # Mix names and indices
            node.reorder_elements(["element1", 2, "element3"])
        """
        # Get current elements
        current_elements = self.root_ui_element._children

        # Create a new ordered list of elements
        ordered_elements = []
        for item in element_order:
            if isinstance(item, str):
                # Find element by name
                element = self.root_ui_element.find_element_by_name(item)
                if element is None:
                    msg = f"Element '{item}' not found"
                    raise ValueError(msg)
                ordered_elements.append(element)
            elif isinstance(item, int):
                # Get element by index
                if item < 0 or item >= len(current_elements):
                    msg = f"Element index {item} out of range"
                    raise ValueError(msg)
                ordered_elements.append(current_elements[item])
            else:
                msg = "Element order must contain strings (names) or integers (indices)"
                raise TypeError(msg)

        # Verify we have all elements
        if len(ordered_elements) != len(current_elements):
            ordered_names = {e.name for e in ordered_elements}
            current_names = {e.name for e in current_elements}
            diff = current_names - ordered_names
            msg = f"Element order must include all elements exactly once. Missing from new order: {diff}"
            raise ValueError(msg)

        # Remove all elements from root_ui_element
        for element in current_elements:
            self.root_ui_element.remove_child(element)

        # Add elements back in the new order
        for element in ordered_elements:
            self.root_ui_element.add_child(element)

    def move_element_to_position(self, element: str | int, position: str | int) -> None:
        """Move a single element to a specific position in the element list.

        Args:
            element: The element to move, specified by name or index
            position: The target position, which can be:
                     - "first" to move to the beginning
                     - "last" to move to the end
                     - An integer index (0-based) for a specific position

        Example:
            # Move element to first position by name
            node.move_element_to_position("element1", "first")

            # Move element to last position by index
            node.move_element_to_position(0, "last")

            # Move element to specific position
            node.move_element_to_position("element1", 2)
        """
        # Get list of all element names
        element_names = [child.name for child in self.root_ui_element._children]

        # Convert element index to name if needed
        element = self._get_element_name(element, element_names)

        # Create new order with moved element
        new_order = element_names.copy()
        idx = new_order.index(element)

        # Handle special position values
        if position == "first":
            target_pos = 0
        elif position == "last":
            target_pos = len(new_order) - 1
        elif isinstance(position, int):
            if position < 0 or position >= len(new_order):
                msg = f"Target position {position} out of range"
                raise ValueError(msg)
            target_pos = position
        else:
            msg = "Position must be 'first', 'last', or an integer index"
            raise TypeError(msg)

        # Remove element from current position and insert at target position
        new_order.pop(idx)
        new_order.insert(target_pos, element)

        # Use reorder_elements to apply the move
        self.reorder_elements(list(new_order))

    def _param_has_incoming_connection(self, param_name: str) -> bool:
        """Whether ``param_name`` is fed by a connection.

        Asked as a request rather than read from a local manager: this is a question about
        the workflow, and the workflow's single source of truth is the orchestrator. A node
        executing in an isolated process holds only a transient copy of itself, so reading
        its own process's connection index would answer from almost nothing.
        """
        result = self._handle_request_in_workflow(
            ListConnectionsForNodeRequest(node_name=self.name, broadcast_result=False)
        )
        if not isinstance(result, ListConnectionsForNodeResultSuccess):
            return False
        return any(connection.target_parameter_name == param_name for connection in result.incoming_connections)

    def _has_connected_whole_list_value(self, parameter_list: ParameterList) -> bool:
        """Whether a ParameterList was handed an entire list through a connection to the list itself.

        Without that connection the list has no stored value, and is read from its rows.
        """
        param_name = parameter_list.name
        if param_name not in self.parameter_values:
            return False

        # Both cheap local checks run before the connection question, which costs a request
        # dispatch -- and a cross-process round trip in a worker -- on a path that
        # get_parameter_value reaches for every read of a populated list.
        value = self.parameter_values[param_name]
        if not isinstance(value, list):
            return False

        # A save keeps a whole value only for a list a connection fed, or one equal to its default, which
        # its rows also give. Mid-load the connection may not exist yet, so the stored value is taken as is.
        if loading_node_name() == self.name:
            return True

        return self._param_has_incoming_connection(param_name)

    def incoming_value_overrun_reason(self, target: Parameter, value: Any) -> str | None:
        """Why a connection delivering `value` to `target` would put more items in its list than `max_items` allows."""
        return self._list_rows.incoming_overrun_reason(target, value)

    def _connected_list_with_rows(self, parameter_list: ParameterList) -> list[Any]:
        """The list a connection delivered, followed by the items of the list's own rows.

        Warns when the result overruns `max_items`, since the extra items may otherwise go unnoticed.
        """
        items = self._list_rows.connected_then_rows(parameter_list, self.parameter_values[parameter_list.name])
        max_items = parameter_list.max_items
        if max_items is None:
            return items
        item_count = self._list_rows.offered_item_count(parameter_list, {})
        if item_count > max_items:
            logger.warning(
                "Node '%s' list '%s' received %d item(s) but accepts at most %d. The node runs with all of them.",
                self.name,
                parameter_list.name,
                item_count,
                max_items,
            )
        return items

    def _resolve_variables_in_value(self, value: Any) -> Any:
        """Recursively substitute workflow variables in any str/dict/list value."""
        variables = VariableResolver.get_variables_if_enabled(self.engine, self._workflow, self.name)
        if variables is None:
            return value
        return VariableResolver.resolve_value(value, variables, self.name)

    def _resolve_variables_in_string(self, text: str) -> str:
        variables = VariableResolver.get_variables_if_enabled(self.engine, self._workflow, self.name)
        if variables is None:
            return text
        return VariableResolver.resolve_string(text, variables, self.name)

    def _substitution_would_rewrite(self, raw_value: Any) -> bool:
        r"""Whether substitution would actually rewrite a token in `raw_value`.

        Display suppression settles for ``contains_variable_macro``, the cheap
        ``\{[A-Za-z_]`` heuristic, because a false positive there only misdraws a
        field while a false negative is the leak the guard exists to stop.
        Declining a stored-state write is not so forgiving. The heuristic also
        fires on LaTeX (``\textbf{x}``), CSS (``{color: red}``) and prose that
        mentions a dict literal, and declining the write for one of those would
        freeze that parameter's stored value for good -- no group run would ever
        update it again. So parse the tokens instead of trusting the brace.

        Delegates the token-level judgement to ``VariableResolver.would_substitute``,
        which asks the resolver itself rather than re-deriving its rules.

        Copy-back callers run on the orchestrator, where the variable dict is
        available. Where it is not -- a node with no parent flow, as transient worker
        nodes have -- fall back to trusting the heuristic, which errs toward keeping
        the user's text rather than overwriting it. (Substitution being off is not
        one of those cases: ``_variable_template_to_preserve`` has already returned
        early by then, so the only caller never reaches here.)

        The dict is resolved per call, keyed on *this* node's name, rather than reusing
        the one the run substituted with. That leaves a narrow skew -- delete a variable
        between the run and the copy-back and the write goes through -- but the
        alternatives are worse: seeding one dict for a whole copy-back loop would hand
        one flow's variables to a node in another (see the no-per-flow-key note on
        ``get_variables_if_enabled``).
        """
        # get_variables_without_memoizing, not get_variables_if_enabled: this runs
        # outside aprocess_scope(), where the latter's memo write has no reset token
        # and would leave a stale variable dict on the surrounding context.
        variables = VariableResolver.get_variables_without_memoizing(self.engine, self._workflow, self.name)
        if variables is None:
            return True
        return VariableResolver.would_substitute(raw_value, variables)

    def _render_templates(self, variables: dict[str, str | int] | None) -> dict[str, Any]:
        """Each `{...}` template on this node as substitution would render it with `variables`.

        None renders a template as written, which is what a run does with substitution off.
        """
        rendered = {}
        for name, template in self._template_values().items():
            if variables is None:
                rendered[name] = template
            else:
                rendered[name] = VariableResolver.resolve_value(template, variables, self.name)
        return rendered

    def _template_values(self) -> dict[str, Any]:
        """The stored value of every parameter that substitution applies to and that holds a `{...}` token."""
        templates = {}
        for param in self.parameters:
            if not param.allow_variable_substitution:
                continue
            value = self.parameter_values.get(param.name, param.default_value)
            if VariableResolver.contains_variable_macro(value):
                templates[param.name] = value
        return templates

    def _variable_template_to_preserve(self, parameter_name: str, output_value: Any) -> _PreservedTemplate | None:
        """Return the stored {VAR} template that must survive `output_value`.

        Returns None when the resolved output can be used as-is. Single source of
        truth for both display suppression and for callers that write execution
        results back onto a node.

        The conditions mirror the substitution gate in ``get_parameter_value``:
        there is only a template worth preserving where substitution would
        actually have replaced it. A parameter that opts out
        (``allow_variable_substitution=False``) or that is fed by an incoming
        connection never gets substituted, so its output is genuine and its
        stored value must stay writable.
        """
        if not VariableResolver.is_substitution_enabled(self.engine, self._workflow):
            return None
        parameter = self.get_parameter_by_name(parameter_name)
        if parameter is None:
            return None
        raw_value = self.parameter_values.get(parameter_name, parameter.default_value)
        # One short-circuiting chain rather than a ladder of early returns, so the
        # cheap checks stay ordered ahead of the expensive ones. The connection
        # lookup is last: it costs a request round trip to the FlowManager, and the
        # checks before it already rule out the common case. Mid-load the connection
        # may not exist yet, so the template is kept, as for an unconnected parameter.
        substitution_would_have_applied = (
            ParameterMode.PROPERTY in parameter.allowed_modes
            and parameter.allow_variable_substitution
            and VariableResolver.contains_variable_macro(raw_value)
            and _differs(raw_value, output_value)
            and (loading_node_name() == self.name or not self._param_has_incoming_connection(parameter_name))
        )
        return _PreservedTemplate(raw_value) if substitution_would_have_applied else None

    def get_display_value_for_output(self, parameter_name: str, output_value: Any) -> Any:
        """Return the UI display value for an output parameter.

        Returns the stored template, so users always see and can edit the {VAR}
        syntax rather than the resolved value, whenever
        ``_variable_template_to_preserve`` finds one worth preserving (see there
        for the full set of conditions). Otherwise returns `output_value`.
        """
        template = self._variable_template_to_preserve(parameter_name, output_value)
        if template is None:
            return output_value
        return template.value

    def should_preserve_stored_template(self, parameter_name: str, output_value: Any) -> bool:
        """Whether writing `output_value` into stored state would destroy a {VAR} template.

        ``parameter_values`` is where ``get_display_value_for_output`` reads the
        template from, so a caller that copies execution results back onto a node
        must not route a resolved value through ``set_parameter_value`` when this
        returns True -- doing so makes the loss permanent rather than cosmetic
        (a browser refresh cannot recover it, and a save persists the substituted
        string). Such callers should write to ``parameter_output_values`` only.

        Strictly narrower than display suppression: it adds
        ``_substitution_would_rewrite`` on top, because getting this wrong in
        either direction is permanent, whereas a wrongly suppressed *display* is
        only cosmetic. The two cannot disagree in the dangerous direction -- a
        skipped write always implies a suppressed display.

        Because of that asymmetry this is the wrong predicate for a display
        decision; use ``get_display_value_for_output`` or
        ``_variable_template_to_preserve`` for those.
        """
        template = self._variable_template_to_preserve(parameter_name, output_value)
        if template is None:
            return False
        return self._substitution_would_rewrite(template.value)

    @contextmanager
    def _reporting_state_set_by(self, hook_name: str) -> Iterator[None]:
        """Report attributes `hook_name` adds or replaces on this node (strict-mode rule state-outside-parameters).

        Wraps the engine's own calls to a value or connection hook, which don't run when a node loads.
        Attributes are compared by identity, so a change made in place is not seen. With no strict-mode
        scope active, as for an edit in the editor, one is opened for the hook.
        """
        before = {name: id(value) for name, value in vars(self).items()}
        with contextlib.ExitStack() as stack:
            if STRICT_MODE.current_scope() is None:
                stack.enter_context(
                    STRICT_MODE.open_scope(
                        kind=StrictModeScopeKind.EDIT,
                        subject=self.name,
                        library_name=self.metadata.get("library"),
                        is_worker=self.engine.library_manager.is_worker,
                    )
                )
            yield
            exempt = _base_node_attribute_names() | type(self).attributes_outside_parameters
            changed = sorted(
                name for name, value in vars(self).items() if name not in exempt and before.get(name) != id(value)
            )
            if not changed:
                return
            rule = RULES["state-outside-parameters"]
            STRICT_MODE.report(
                rule_id=rule.rule_id,
                message=rule.render(
                    node_name=self.name,
                    attribute_names=", ".join(f"'{name}'" for name in changed),
                    hook_name=hook_name,
                ),
            )

    def _report_parameter_mutation_if_in_aprocess(self, *, parameter_name: str, mutation: str) -> None:
        """Report parameter-mutation-during-aprocess when a node mutates its own params directly.

        Request handlers reach ``add_parameter`` / ``remove_parameter_element``
        via ``AddParameterToNodeRequest`` / ``RemoveParameterFromNodeRequest``
        and wrap the call in ``sanctioned_parameter_mutation()``. Any call
        that arrives here from aprocess without that wrapper is a direct
        mutation, which does not sync back to the orchestrator when the
        node runs in a worker subprocess.

        Detection keys off ``_in_aprocess`` (set by ``aprocess_scope()`` only
        around ``await node.aprocess()``) rather than the broader
        ``RUNTIME_EXECUTE`` strict-mode scope, because that scope also wraps
        input hydration. Hydration runs ``set_parameter_value`` ->
        ``before_value_set`` / ``after_value_set``, and dynamic-pipeline
        nodes legitimately call ``add_parameter`` from those hooks; keying
        off ``RUNTIME_EXECUTE`` would false-positive on every such node.

        Nested node construction (a node's ``__init__`` declaring parameters
        from inside another node's ``aprocess``) is handled by the
        ``is_constructing_node()`` short-circuit: declarative ``__init__``
        calls to ``add_parameter`` are not violations even when an outer
        ``aprocess`` is on the stack.
        """
        # Lazy import: library_registry imports BaseNode from this module,
        # so importing at module load creates a cycle.
        from griptape_nodes.node_library.library_registry import LibraryRegistry

        if _sanctioned_mutation.get():
            return
        if LibraryRegistry.is_constructing_node():
            return
        if not _in_aprocess.get():
            return
        rule = RULES["parameter-mutation-during-aprocess"]
        STRICT_MODE.report(
            rule_id=rule.rule_id,
            message=rule.render(
                node_name=self.name,
                node_class=type(self).__name__,
                parameter_name=parameter_name,
                mutation=mutation,
            ),
        )

    def _record_parameter_add_scope(self, parameter_name: str) -> None:
        """Populate the two parameter-origin sets from the scope this add arrived in.

        Reads the same flags as the detector above, but not the same way: a sanctioned
        mutation is exempt from the execution set only, because ``AddParameterToNodeRequest``
        syncs the parameter back to the orchestrator and so builds durable structure even
        mid-run, while it is still structure the node did not declare in ``__init__``.
        """
        # Lazy import: library_registry imports BaseNode from this module,
        # so importing at module load creates a cycle.
        from griptape_nodes.node_library.library_registry import LibraryRegistry

        if LibraryRegistry.is_constructing_node():
            return
        self._parameters_added_after_construction.add(parameter_name)
        if _in_aprocess.get() and not _sanctioned_mutation.get():
            self._parameters_added_during_execution.add(parameter_name)

    def forget_parameters_added_during_execution(self) -> None:
        """Drop the scratch marker from every parameter still carrying it. Called when a run ends.

        Scratch parameters are torn down by the run that made them, so one that outlives the
        run was structure after all. Keeping the marker would drop it from every later save.
        """
        self._parameters_added_during_execution.clear()

    def _emit_parameter_lifecycle_event(self, parameter: BaseNodeElement, *, remove: bool = False) -> None:
        """Emit an AlterElementEvent for parameter add/remove operations."""
        if not self.broadcasts_events:
            return
        from griptape_nodes.retained_mode.events.parameter_events import AlterElementEvent

        # Create event data using the parameter's to_event method
        if remove:
            event = self.execution_event(RemoveElementEvent(element_id=parameter.element_id))
        else:
            event_data = parameter.to_event(self)
            # Display-preservation guard. Gated on _in_aprocess here, unlike
            # TrackedParameterOutputValues._emit_parameter_change_event, because this
            # value comes from Parameter.to_event -> node._get_raw_parameter_value(),
            # and substitution only happens inside aprocess. Outside it the value is
            # already the template, so the guard would be a no-op.
            if _in_aprocess.get() and "value" in event_data:
                event_data["value"] = self.get_display_value_for_output(parameter.name, event_data["value"])
            # Publish the event
            event = self.execution_event(AlterElementEvent(element_details=event_data))

        self.engine.event_manager.put_event(event)

    def _get_element_name(self, element: str | int, element_names: list[str]) -> str:
        """Convert an element identifier (name or index) to its name.

        Args:
            element: Element identifier, either a name (str) or index (int)
            element_names: List of all element names

        Returns:
            The element name

        Raises:
            ValueError: If index is out of range
        """
        if isinstance(element, int):
            if element < 0 or element >= len(element_names):
                msg = f"Element index {element} out of range"
                raise ValueError(msg)
            return element_names[element]
        return element

    def swap_elements(self, elem1: str | int, elem2: str | int) -> None:
        """Swap the positions of two elements.

        Args:
            elem1: First element to swap, specified by name or index
            elem2: Second element to swap, specified by name or index

        Example:
            # Swap by names
            node.swap_elements("element1", "element2")

            # Swap by indices
            node.swap_elements(0, 2)

            # Mix names and indices
            node.swap_elements("element1", 2)
        """
        # Get list of all element names
        element_names = [child.name for child in self.root_ui_element._children]

        # Convert indices to names if needed
        elem1 = self._get_element_name(elem1, element_names)
        elem2 = self._get_element_name(elem2, element_names)

        # Create new order with swapped elements
        new_order = element_names.copy()
        idx1 = new_order.index(elem1)
        idx2 = new_order.index(elem2)
        new_order[idx1], new_order[idx2] = new_order[idx2], new_order[idx1]

        # Use reorder_elements to apply the swap
        self.reorder_elements(list(new_order))

    def move_element_up_down(self, element: str | int, *, up: bool = True) -> None:
        """Move an element up or down one position in the element list.

        Args:
            element: The element to move, specified by name or index
            up: If True, move element up one position. If False, move down one position.

        Example:
            # Move element up by name
            node.move_element_up_down("element1", up=True)

            # Move element down by index
            node.move_element_up_down(0, up=False)
        """
        # Get list of all element names
        element_names = [child.name for child in self.root_ui_element._children]

        # Convert index to name if needed
        element = self._get_element_name(element, element_names)

        # Create new order with moved element
        new_order = element_names.copy()
        idx = new_order.index(element)

        if up:
            if idx == 0:
                msg = "Element is already at the top"
                raise ValueError(msg)
            new_order[idx], new_order[idx - 1] = new_order[idx - 1], new_order[idx]
        else:
            if idx == len(new_order) - 1:
                msg = "Element is already at the bottom"
                raise ValueError(msg)
            new_order[idx], new_order[idx + 1] = new_order[idx + 1], new_order[idx]

        # Use reorder_elements to apply the move
        self.reorder_elements(list(new_order))

    def get_element_index(self, element: str | BaseNodeElement, root: BaseNodeElement | None = None) -> int:
        """Get the current index of an element in the element list.

        Args:
            element: The element to get the index for, specified by name or element object
            root: The root element to search within. If None, uses root_ui_element

        Returns:
            The current index of the element (0-based)

        Raises:
            ValueError: If element is not found

        Example:
            # Get index by name in root container
            index = node.get_element_index("element1")

            # Get index within a specific parameter group
            group = node.get_element_by_name_and_type("my_group", ParameterGroup)
            index = node.get_element_index("parameter1", root=group)

            # Get index of a parameter to position another element relative to it
            reference_index = node.get_element_index("some_parameter")
            node.move_element_to_position("new_parameter", reference_index + 1)
        """
        # Use root_ui_element if no root specified
        if root is None:
            root = self.root_ui_element

        # Get list of all element names in the root
        element_names = [child.name for child in root._children]

        # Get element name
        if isinstance(element, str):
            element_name = element
        else:
            element_name = element.name

        # Find the index of the element
        return element_names.index(element_name)


def _values_differ(old_value: Any, new_value: Any) -> bool:
    """Whether a parameter's value changed, for values that may not support `!=` as a bool.

    A node can hold an array-like whose `__ne__` returns another array rather than a bool, so
    `old != new` raises instead of answering ("The truth value of an array with more than one
    element is ambiguous"). Identity is checked first because it answers the common re-assignment
    without touching `__ne__` at all, and an uncomparable pair is reported as changed: emitting an
    event the editor ignores costs a message, while swallowing one leaves it showing a stale value.
    """
    if old_value is new_value:
        return False
    try:
        return bool(old_value != new_value)
    except (ValueError, TypeError):
        return True


class TrackedParameterOutputValues(dict[str, Any]):
    """A dictionary that tracks modifications and emits AlterElementEvent when parameter output values change."""

    def __init__(self, node: BaseNode) -> None:
        super().__init__()
        self._node = node

    def __setitem__(self, key: str, value: Any) -> None:
        had_key = key in self
        old_value = self.get(key)
        # Substitute variables in dict/list output values so downstream nodes
        # receive resolved values without the node needing to know about variables.
        # String values are already substituted in get_parameter_value(); this
        # handles structured types (JSON Input dicts, list outputs, etc.).
        if _in_aprocess.get() and self._substitutes_on_write(key, value):
            value = self._node._resolve_variables_in_value(value)
        super().__setitem__(key, value)

        # Emit if the key is newly added, or if its value actually changed.
        # `key in self` distinguishes an absent key from one already present as
        # None -- self.get(key) returns None for both, so without the had_key
        # check an unset -> None transition would be silently dropped and the UI
        # would keep showing the stale prior value.
        if not had_key or _values_differ(old_value, value):
            self._emit_parameter_change_event(key, value)

    def _substitutes_on_write(self, key: str, value: Any) -> bool:
        """Whether a value written to ``key`` during a run gets its variables resolved.

        Mirrors the gate in ``get_parameter_value``: a parameter fed by a connection is not
        substituted. Its value was resolved once already, by the node that produced it, or that
        node opted out, which is a statement that the text is data rather than a template. A
        node that copies a connected input onto its own output (the End node does this for
        every parameter) would otherwise resolve it a second time, and a status such as
        ``Saved to: {outputs}/a.mp4`` that the producer deliberately kept as a macro would be
        written into the saved workflow as the absolute path.

        Ordered cheap to expensive. The connection lookup is a request round trip, and this
        runs on every output write, including each token a streaming node appends, so a value
        with no macro in it must leave before reaching it.
        """
        if not VariableResolver.contains_variable_macro(value):
            return False
        parameter = self._node.get_parameter_by_name(key)
        if parameter is not None and not parameter.allow_variable_substitution:
            return False
        return not self._node._param_has_incoming_connection(key)

    def __delitem__(self, key: str) -> None:
        if key in self:
            super().__delitem__(key)
            # Emit the set value, as clear() does. Consumers display whatever the event carries,
            # so None would blank a parameter that still has a value. Raw, also as clear() does: the
            # public reader resolves a held object, which raises for one held in another process.
            value = self._node._get_raw_parameter_value(key)
            self._emit_parameter_change_event(key, value, deleted=True)

    def clear(self) -> None:
        if self:  # Only emit events if there were values to clear
            keys_to_clear = list(self.keys())
            super().clear()
            for key in keys_to_clear:
                # Some nodes still have values set, even if their output values are cleared
                # Here, we are emitting an event with those set values, to not misrepresent the values of the parameters in the UI.
                # Raw: this goes to the editor, which shows the stored value. Translating here would put
                # a held object into an event payload and json-serialize it on the way out.
                value = self._node._get_raw_parameter_value(key)
                self._emit_parameter_change_event(key, value, deleted=True)

    def silent_clear(self) -> None:
        """Clear all values without emitting parameter change events."""
        super().clear()

    def update(self, *args, **kwargs) -> None:
        # Handle both dict.update(other) and dict.update(**kwargs) patterns
        if args:
            other = args[0]
            if hasattr(other, "items"):
                for key, value in other.items():
                    self[key] = value  # Use __setitem__ to trigger events
            else:
                for key, value in other:
                    self[key] = value

        for key, value in kwargs.items():
            self[key] = value

    def _emit_parameter_change_event(self, parameter_name: str, value: Any, *, deleted: bool = False) -> None:
        """Emit an AlterElementEvent for parameter output value changes."""
        if not self._node.broadcasts_events:
            return
        parameter = self._node.get_parameter_by_name(parameter_name)
        if parameter is not None:
            from griptape_nodes.retained_mode.events.parameter_events import AlterElementEvent

            # Create event data using the parameter's to_event method
            event_data = parameter.to_event(self._node)

            # When a PROPERTY|OUTPUT parameter contains a variable template (e.g.
            # "{SHOT}") and substitution ran during execution, the computed output
            # value would overwrite the template in the UI. Show the raw typed
            # value instead so users can always see and edit the template they
            # typed. Only suppress when substitution actually changed the value
            # (raw contains "{" and differs from the output); other PROPERTY|OUTPUT
            # parameters like loop counters show their computed value normally.
            #
            # Deliberately NOT gated on _in_aprocess: the orchestrator copies
            # worker/group outputs back into parameter_output_values after
            # aprocess_scope has exited, so gating here let a node inside a
            # ForEach/ForLoop group display the last iteration's resolved text.
            # get_display_value_for_output is itself narrow enough to be safe
            # unconditionally -- it only substitutes for a PROPERTY parameter
            # whose stored value contains a macro and differs from the output.
            display_value = value
            if not deleted:
                display_value = self._node.get_display_value_for_output(parameter_name, value)
            event_data["value"] = display_value

            # Add modification metadata
            event_data["modification_type"] = "deleted" if deleted else "set"

            # Publish the event
            event = self._node.execution_event(AlterElementEvent(element_details=event_data))

            # This is a plain dict subclass, not a node, so the engine comes from the node it
            # belongs to.
            self._node.engine.event_manager.put_event(event)


class ControlNode(BaseNode):
    # Control Nodes may have one Control Input Port and at least one Control Output Port
    def __init__(
        self,
        name: str,
        metadata: dict[Any, Any] | None = None,
        input_control_name: str | None = None,
        output_control_name: str | None = None,
    ) -> None:
        super().__init__(name, metadata=metadata)
        self.control_parameter_in = ControlParameterInput(
            display_name=input_control_name if input_control_name is not None else "Flow In"
        )
        self.control_parameter_out = ControlParameterOutput(
            display_name=output_control_name if output_control_name is not None else "Flow Out"
        )

        self.add_parameter(self.control_parameter_in)
        self.add_parameter(self.control_parameter_out)


class DataNode(BaseNode):
    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata=metadata)

        # Create control parameters like ControlNode, but initialize them as hidden
        # This allows the user to turn a DataNode "into" a Control Node; useful when
        # in situations like within a For Loop.
        self.control_parameter_in = ControlParameterInput()
        self.control_parameter_out = ControlParameterOutput()

        # Hide the control parameters by default
        self.control_parameter_in.ui_options["hide"] = True
        self.control_parameter_out.ui_options["hide"] = True

        self.add_parameter(self.control_parameter_in)
        self.add_parameter(self.control_parameter_out)


class SuccessFailureNode(BaseNode):
    """Base class for nodes that have success/failure branching with control outputs.

    This class provides:
    - Control input parameter
    - Two control outputs: success ("exec_out") and failure ("failure")
    - Execution state tracking for control flow routing
    - Helper method to check outgoing connections
    - Helper method to create standard status output parameters
    """

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata=metadata)

        # Track execution state for control flow routing
        self._execution_succeeded: bool | None = None

        # Add control input parameter
        self.control_parameter_in = ControlParameterInput()
        self.add_parameter(self.control_parameter_in)

        # Add success control output (uses default "exec_out" name)
        self.control_parameter_out = ControlParameterOutput(
            display_name="Succeeded", tooltip="Control path when the operation succeeds"
        )
        self.add_parameter(self.control_parameter_out)

        # Add failure control output
        self.failure_output = ControlParameterOutput(
            name="failure",
            display_name="Failed",
            tooltip="Control path when the operation fails",
        )
        self.add_parameter(self.failure_output)

    def get_next_control_output(self) -> Parameter | None:
        """Determine which control output to follow based on execution result."""
        # A locked node never executes, so it has no result to branch on this run. Whatever
        # _execution_succeeded holds is left over from a previous run (it is only ever written by
        # _set_status_results and reset by _clear_execution_status, both reached via process()).
        # Follow the success path so locking a node to freeze its outputs doesn't route down
        # Failed or dead-end the control flow.
        if self.is_frozen:
            return self.control_parameter_out

        if self._execution_succeeded is None:
            # Execution hasn't completed yet
            self.stop_flow = True
            return None

        if self._execution_succeeded:
            return self.control_parameter_out
        return self.failure_output

    def routing_state_for_sync(self) -> dict[str, Any] | None:
        """`_execution_succeeded`, so a worker's run of this node carries it back to the orchestrator.

        `get_next_control_output` branches on this plain attribute rather than the already-synced
        `was_successful` parameter so an author's `process()` that never reports a result still routes
        to a stop rather than being misread as a reported failure; a worker's run needs that same
        three-way read, so the attribute (not just the parameter) has to make the trip.
        """
        return {"execution_succeeded": self._execution_succeeded}

    def apply_synced_routing_state(self, routing_state: dict[str, Any]) -> None:
        """Apply the routing state a worker's run of this node carried back. Paired with `routing_state_for_sync`."""
        self._execution_succeeded = routing_state["execution_succeeded"]

    def _has_outgoing_connections(self, parameter: Parameter) -> bool:
        """Check if a specific parameter has outgoing connections."""
        result = self._handle_request_in_workflow(
            ListConnectionsForNodeRequest(node_name=self.name, broadcast_result=False)
        )
        if not isinstance(result, ListConnectionsForNodeResultSuccess):
            return False
        return any(connection.source_parameter_name == parameter.name for connection in result.outgoing_connections)

    def _create_status_parameters(
        self,
        *,
        result_details_tooltip: str = "Details about the operation result",
        result_details_placeholder: str = "Details on the operation will be presented here.",
        parameter_group_initially_collapsed: bool = True,
    ) -> None:
        """Create and add standard status output parameters in a collapsible group.

        This method creates a "Status" ParameterGroup and immediately adds it to the node.
        Nodes that use this are responsible for calling this at their desired location
        in their class constructor.

        Creates and adds:
        - was_successful: Boolean parameter indicating success/failure
        - result_details: String parameter with operation details

        Args:
            result_details_tooltip: Custom tooltip for result_details parameter
            result_details_placeholder: Custom placeholder text for result_details parameter
            parameter_group_initially_collapsed: Whether the Status group should start collapsed
        """
        # Create status component with OUTPUT modes for SuccessFailureNode
        self.status_component = ExecutionStatusComponent(
            self,
            was_successful_modes={ParameterMode.OUTPUT},
            result_details_modes={ParameterMode.OUTPUT},
            parameter_group_initially_collapsed=parameter_group_initially_collapsed,
            result_details_tooltip=result_details_tooltip,
            result_details_placeholder=result_details_placeholder,
            # The node writes its own status, often naming a project path as a macro such as
            # {outputs}/file.png. Substitution would expand it to the absolute path.
            result_details_allow_variable_substitution=False,
        )

    def _clear_execution_status(self) -> None:
        """Clear execution status and reset status parameters.

        This method should be called at the start of process() to reset the node state.
        """
        self._execution_succeeded = None
        self.status_component.clear_execution_status("Beginning execution...")

    def _set_status_results(self, *, was_successful: bool, result_details: str) -> None:
        """Set status results and update execution state.

        This method should be called from the process() method to communicate success or failure.
        It sets the execution state for control flow routing and updates the status output parameters.

        Args:
            was_successful: Whether the operation succeeded
            result_details: Details about the operation result
        """
        self._execution_succeeded = was_successful
        self.status_component.set_execution_result(was_successful=was_successful, result_details=result_details)

    def _handle_failure_exception(self, exception: Exception) -> None:
        """Handle failure exceptions based on whether failure output is connected.

        If the failure output has outgoing connections, logs the error and continues execution
        to allow graceful failure handling. If no connections exist, raises the exception
        to crash the flow and provide immediate feedback.

        Args:
            exception: The exception that caused the failure
        """
        if self._has_outgoing_connections(self.failure_output):
            # User has connected something to Failed output, they want to handle errors gracefully
            logger.error(
                "Error in node '%s': %s. Continuing execution since failure output is connected for graceful handling.",
                self.name,
                exception,
            )
        else:
            # No graceful handling, raise the exception to crash the flow
            raise exception

    def validate_before_workflow_run(self) -> list[Exception] | None:
        """Clear result details before workflow runs to avoid confusion from previous sessions."""
        self._set_status_results(was_successful=False, result_details="<Results will appear when the node executes>")
        return super().validate_before_workflow_run()

    def validate_before_node_run(self) -> list[Exception] | None:
        """Clear result details before node runs to avoid confusion from previous sessions."""
        self._set_status_results(was_successful=False, result_details="<Results will appear when the node executes>")
        return super().validate_before_node_run()


class StartNode(BaseNode):
    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(ControlParameterOutput())


class EndNode(BaseNode):
    # TODO: https://github.com/griptape-ai/griptape-nodes-engine/issues/854
    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)

        # Add dual control inputs
        self.succeeded_control = ControlParameterInput(
            display_name="Succeeded", tooltip="Control path when the flow completed successfully"
        )
        self.failed_control = ControlParameterInput(
            name="failed", display_name="Failed", tooltip="Control path when the flow failed"
        )

        self.add_parameter(self.succeeded_control)
        self.add_parameter(self.failed_control)

        # Create status component with INPUT and PROPERTY modes
        self.status_component = ExecutionStatusComponent(
            self,
            was_successful_modes={ParameterMode.PROPERTY},
            result_details_modes={ParameterMode.INPUT},
            parameter_group_initially_collapsed=True,
            result_details_placeholder="Details about the completion or failure will be shown here.",
        )

    def process(self) -> None:
        # Detect which control input was used to enter this node and determine success status
        match self._entry_control_parameter:
            case self.succeeded_control:
                was_successful = True
                status_prefix = "[SUCCEEDED]"
                logger.debug("End Node '%s': Matched succeeded_control path", self.name)
            case self.failed_control:
                was_successful = False
                status_prefix = "[FAILED]"
                logger.debug("End Node '%s': Matched failed_control path", self.name)
            case _:
                # No specific success/failure connection provided, assume success
                was_successful = True
                status_prefix = "[SUCCEEDED] No connection provided for success or failure, assuming successful"
                logger.debug("End Node '%s': No specific control connection, assuming success", self.name)

        # Get result details and format the final message
        result_details_value = self.get_parameter_value("result_details")
        if result_details_value and self._entry_control_parameter in (self.succeeded_control, self.failed_control):
            details = f"{status_prefix}\n{result_details_value}"
        elif self._entry_control_parameter in (self.succeeded_control, self.failed_control):
            details = f"{status_prefix}\nNo details supplied by flow"
        else:
            details = status_prefix

        self.status_component.set_was_successful(was_successful=was_successful)

        # Update all values to use the output value
        for param in self.parameters:
            if param.type != ParameterTypeBuiltin.CONTROL_TYPE:
                # Raw: this copies a value along rather than reading it for use, so a held value
                # stays the key it already is instead of being resolved and parked a second time.
                value = self._get_raw_parameter_value(param.name)
                self.parameter_output_values[param.name] = value

        # The message is this node's output, which publishing writes. The result_details input keeps
        # what the flow supplied, so the next run does not read this run's message as its details.
        self.publish_update_to_parameter("result_details", details)

        entry_parameter = self._entry_control_parameter
        # Update which control parameter to flag as the output value.
        if entry_parameter is not None:
            self.parameter_output_values[entry_parameter.name] = CONTROL_INPUT_PARAMETER


class ConfigurationNode(BaseNode):
    """Holds one publish target's settings for a workflow. It is not part of the flow and never executes.

    A library ships one subclass per publish target and names it in its
    ``PublishWorkflowRegisteredEventData.configuration_node_type``. The engine creates the node
    before the first publish to that target if the workflow doesn't have one yet, reuses it on
    later publishes, hands its values to the publisher, and writes back the values the publisher
    returns. A workflow holds at most one per target.

    Settings the publish dialog asks for or the publisher records are PROPERTY parameters. Values
    the target supplies when the published workflow runs (for example a webhook payload) are
    OUTPUT parameters, which the user can wire into the flow. Configuration nodes have no control
    parameters and are not part of the workflow's inputs or outputs.
    """

    @property
    def is_frozen(self) -> bool:
        """Always frozen: a run reads this node's values but never executes it or clears them."""
        return True

    def process(self) -> None:
        pass


# StartLoopNode and EndLoopNode have been moved to base_iterative_nodes.py
# They are now BaseIterativeStartNode and BaseIterativeEndNode
# Import them here if needed for backwards compatibility in this file
# (they are imported elsewhere directly from base_iterative_nodes)


class ErrorProxyNode(BaseNode):
    """A proxy node that substitutes for nodes that failed to create due to missing dependencies, policy denials, or errors.

    This node maintains the original node type information and allows workflows to continue loading
    even when some node types are unavailable. It generates parameters dynamically as connections
    and values are assigned to maintain workflow structure.

    A node denied by an authorization policy is a recoverable restriction rather than a broken node,
    so a node given a `denial` substitutes a warning treatment for the hard-error one and explains the
    cause as a permission gate instead of a load failure. The engine stays policy-agnostic: the
    reasons arrive in `denial` from whatever hook denied the node. They render as one bullet per
    distinct reason and travel to the editor, in full, as the `permission_denial` UI option of the
    message element. `failure_reason` is the reason shown when the `denial` lists no failures.
    """

    PERMISSION_DENIAL_UI_OPTION = "permission_denial"

    def __init__(  # noqa: PLR0913
        self,
        name: str,
        original_node_type: str,
        original_library_name: str,
        failure_reason: str,
        metadata: dict[Any, Any] | None = None,
        *,
        denial: CheckpointDenial | None = None,
    ) -> None:
        super().__init__(name, metadata)

        self.original_node_type = original_node_type
        self.original_library_name = original_library_name
        self.failure_reason = failure_reason
        self.denial = denial

        # The owning library/node type are normally injected into metadata by
        # LibraryRegistry.create_node, but a proxy is created precisely because that
        # path failed, so the keys may be absent. Record the original library and node
        # type here (without clobbering anything a round-tripped workflow already
        # carried) so serialization can resolve the library and the proxy round-trips.
        self.metadata.setdefault("library", original_library_name)
        self.metadata.setdefault("node_type", original_node_type)
        # Record ALL initial_setup=True requests in order for 1:1 replay
        self._recorded_initialization_requests: list[RequestPayload] = []

        # Track if user has made connection modifications after initial setup
        self._has_connection_modifications: bool = False

        # A policy denial is a recoverable "not yet permitted" state, not a broken
        # node, so it surfaces as a warning rather than an error. Markdown lets the
        # message emphasize that distinction; the editor renders both the variant and the markdown.
        self._error_message = ParameterMessage(
            name="error_proxy_message",
            variant="warning" if self.denied_by_policy else "error",
            value="",  # Will be set by _update_error_message
            markdown=self.denied_by_policy,
        )
        if self.denial is not None:
            self._error_message.update_ui_options_key(
                self.PERMISSION_DENIAL_UI_OPTION, self._permission_denial_payload()
            )
        self.add_node_element(self._error_message)
        self._update_error_message()

    @property
    def denied_by_policy(self) -> bool:
        return self.denial is not None

    def _get_base_error_message(self) -> str:
        """Generate the base error message for this ErrorProxyNode."""
        if self.denied_by_policy:
            return f"**Permission denied**\n\n{self._permission_denied_body()}"
        return (
            f"This placeholder stands in for the '{self.original_node_type}' node "
            f"from the '{self.original_library_name}' library, which could not be loaded.\n\n"
            f"The technical issue:\n{self.failure_reason}\n\n"
            f"Your original node will be restored automatically once the issue is resolved. "
            f"This may require updating your engine, registering the appropriate library, "
            f"or getting a fix from the node author."
        )

    def on_attempt_set_parameter_value(self, param_name: str) -> None:
        """Public method to attempt setting a parameter value during initial setup.

        Creates a PROPERTY mode parameter if it doesn't exist to support value setting.

        Args:
            param_name: Name of the parameter to prepare for value setting
        """
        self._ensure_parameter_exists(param_name)

    def _ensure_parameter_exists(self, param_name: str) -> None:
        """Ensures a parameter exists on this node.

        Creates a universal parameter with all modes enabled for maximum flexibility.
        Auto-generated parameters are marked as non-user-defined so they don't get serialized.

        Args:
            param_name: Name of the parameter to ensure exists
        """
        existing_param = super().get_parameter_by_name(param_name)

        if existing_param is None:
            # Create new universal parameter with all modes enabled
            request = AddParameterToNodeRequest(
                node_name=self.name,
                parameter_name=param_name,
                type=ParameterTypeBuiltin.ANY.value,  # ANY = parameter's main type for maximum flexibility
                input_types=[ParameterTypeBuiltin.ANY.value],  # ANY = accepts any single input type
                output_type=ParameterTypeBuiltin.ALL.value,  # ALL = can output any type (passthrough)
                tooltip="Parameter created for placeholder node to preserve workflow connections",
                mode_allowed_input=True,  # Enable all modes upfront
                mode_allowed_output=True,
                mode_allowed_property=True,
                is_user_defined=False,  # Don't serialize this parameter
                initial_setup=True,  # Allows setting non-settable parameters and prevents resolution cascades during workflow loading
            )
            result = self._handle_request_in_workflow(request)

            # Check if parameter creation was successful
            from griptape_nodes.retained_mode.events.parameter_events import AddParameterToNodeResultSuccess

            if not isinstance(result, AddParameterToNodeResultSuccess):
                failure_message = f"Failed to create parameter '{param_name}': {result.result_details}"
                raise RuntimeError(failure_message)
        # If parameter already exists, nothing to do - it already has all modes

    def allow_incoming_connection(
        self,
        source_node: BaseNode,  # noqa: ARG002
        source_parameter: Parameter,  # noqa: ARG002
        target_parameter: Parameter,  # noqa: ARG002
    ) -> bool:
        """ErrorProxyNode allows connections - it's a shell for maintaining connections."""
        return True

    def allow_outgoing_connection(
        self,
        source_parameter: Parameter,  # noqa: ARG002
        target_node: BaseNode,  # noqa: ARG002
        target_parameter: Parameter,  # noqa: ARG002
    ) -> bool:
        """ErrorProxyNode allows connections - it's a shell for maintaining connections."""
        return True

    def before_incoming_connection(
        self,
        source_node: BaseNode,  # noqa: ARG002
        source_parameter_name: str,  # noqa: ARG002
        target_parameter_name: str,
    ) -> None:
        """Create target parameter before connection validation."""
        self._ensure_parameter_exists(target_parameter_name)

    def before_outgoing_connection(
        self,
        source_parameter_name: str,
        target_node: BaseNode,  # noqa: ARG002
        target_parameter_name: str,  # noqa: ARG002
    ) -> None:
        """Create source parameter before connection validation."""
        self._ensure_parameter_exists(source_parameter_name)

    def set_post_init_connections_modified(self) -> None:
        """Mark that user-initiated connections have been modified and update the warning message."""
        if not self._has_connection_modifications:
            self._has_connection_modifications = True
            self._update_error_message()

    def _update_error_message(self) -> None:
        """Update the ParameterMessage to include connection modification warning."""
        # Build the updated message with connection warning
        base_message = self._get_base_error_message()

        # Add connection modification warning if applicable
        if self._has_connection_modifications:
            connection_warning = "\n\nWARNING: You have modified connections to this placeholder. These may require manual fixes after restoration."
            final_message = base_message + connection_warning
        else:
            # Add the general note only if no modifications have been made
            general_warning = "\n\nNote: Changes made to this placeholder may require manual fixes after restoration."
            final_message = base_message + general_warning

        # Update the error message value
        self._error_message.value = final_message

    def validate_before_node_run(self) -> list[Exception] | None:
        """Prevent ErrorProxy nodes from running - validate at node level only."""
        if self.denied_by_policy:
            return [RuntimeError(f"Cannot run node '{self.name}': {self._permission_denied_body()}")]
        error_msg = (
            f"Cannot run node '{self.name}': This is a placeholder node put in place to preserve your workflow until the breaking issue is fixed.\n\n"
            f"The original '{self.original_node_type}' from library '{self.original_library_name}' failed to load due to this technical issue:\n\n"
            f"{self.failure_reason}\n\n"
            f"Once you resolve the issue above, reload this workflow and the placeholder will be automatically replaced with the original node."
        )
        return [RuntimeError(error_msg)]

    def _permission_denied_body(self) -> str:
        """The explanation, reasons, and restore advice shared by the placeholder message and the run-time error."""
        return (
            f"You don't have permission to use the **{self.original_node_type}** node from the "
            f"**{self.original_library_name}** library, so this placeholder is holding its spot.\n\n"
            f"{self._denial_reasons_markdown()}\n\n"
            f"Once permission is granted, reload this workflow and the placeholder will be automatically "
            f"replaced with the original node. Contact your administrator if you need this capability enabled."
        )

    def _denial_reasons_markdown(self) -> str:
        """One bullet per distinct denial detail, in order, falling back to `failure_reason`."""
        if self.denial is None:
            return self.failure_reason
        details: list[str] = []
        for failure in self.denial.failures:
            if failure.detail not in details:
                details.append(failure.detail)
        if not details:
            return self.failure_reason
        return "\n".join(f"- {detail}" for detail in details)

    def _permission_denial_payload(self) -> dict[str, Any]:
        """The structured denial the editor renders in place of the markdown fallback."""
        failures: list[dict[str, str | None]] = []
        if self.denial is not None:
            for failure in self.denial.failures:
                entry = {
                    "detail": failure.detail,
                    "capability": failure.capability,
                    "advice": failure.advice,
                    "source": failure.source,
                }
                if entry not in failures:
                    failures.append(entry)
        return {
            "node_type": self.original_node_type,
            "library_name": self.original_library_name,
            "failures": failures,
        }

    def record_initialization_request(self, request: RequestPayload) -> None:
        """Record an initialization request for replay during serialization.

        This method captures requests that modify ErrorProxyNode structure during workflow loading,
        preserving information needed for restoration when the original node becomes available.

        WHAT WE RECORD:
        - AlterParameterDetailsRequest: Parameter modifications from original node definition
        - Any request with initial_setup=True that changes node structure in ways that cannot
          be reconstructed from final state alone

        WHAT WE DO NOT RECORD (and why):
        - SetParameterValueRequest: Final parameter values are serialized normally via parameter_values
        - AddParameterToNodeRequest: User-defined parameters are serialized via is_user_defined=True flag
        - CreateConnectionRequest: Connections are serialized separately and recreated during loading
        - RenameParameterRequest: Final parameter names are preserved in serialized state
        - SetNodeMetadataRequest: Final metadata state is preserved in node.metadata
        - SetLockNodeStateRequest: Final lock state is preserved in node.lock
        """
        self._recorded_initialization_requests.append(request)

    def get_recorded_initialization_requests(self, request_type: type | None = None) -> list[RequestPayload]:
        """Get recorded initialization requests for 1:1 serialization replay.

        Args:
            request_type: Optional class to filter by. If provided, only returns requests
                         of that type. If None, returns all recorded requests.

        Returns:
            List of recorded requests in the order they were received.
        """
        if request_type is None:
            return self._recorded_initialization_requests

        return [req for req in self._recorded_initialization_requests if isinstance(req, request_type)]

    def process(self) -> Any:
        """No-op process method. Error Proxy nodes do nothing during execution."""
        return None


class Connection:
    source_node: BaseNode
    target_node: BaseNode
    source_parameter: Parameter
    target_parameter: Parameter
    is_node_group_internal: bool

    def __init__(
        self,
        source_node: BaseNode,
        source_parameter: Parameter,
        target_node: BaseNode,
        target_parameter: Parameter,
        *,
        is_node_group_internal: bool = False,
    ) -> None:
        self.source_node = source_node
        self.target_node = target_node
        self.source_parameter = source_parameter
        self.target_parameter = target_parameter
        self.is_node_group_internal = is_node_group_internal

    def get_target_node(self) -> BaseNode:
        return self.target_node

    def get_source_node(self) -> BaseNode:
        return self.source_node
