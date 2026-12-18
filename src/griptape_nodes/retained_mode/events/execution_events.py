from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Required, TypedDict

from griptape_nodes.common.loop_body_scope import LoopPassForNode, LoopPassSnapshot
from griptape_nodes.retained_mode.events.base_events import (
    ExecutionEvent,
    ExecutionPayload,
    GraphAccessMixin,
    ProgressEvent,
    RequestPayload,
    ResultDetails,
    ResultPayloadFailure,
    ResultPayloadSuccess,
    RunControlMixin,
    SkipTheLineMixin,
    WorkflowAlteredMixin,
    WorkflowNotAlteredMixin,
)
from griptape_nodes.retained_mode.events.failure_tree import CarriesFailureTree
from griptape_nodes.retained_mode.events.node_error_details import NodeErrorDetails
from griptape_nodes.retained_mode.events.payload_registry import PayloadRegistry
from griptape_nodes.serialization.values import DisplayValue, Value

# Requests and Results TO/FROM USER! These begin requests - and are not fully Execution Events.


@dataclass(kw_only=True)
class RunIdMixin:
    """For the result of a request that starts a run: the run it started or joined.

    None when the request failed before it became a run, such as a flow name that names no flow.
    """

    run_id: str | None = None


@dataclass
@PayloadRegistry.register
class ResolveNodeRequest(RequestPayload, GraphAccessMixin, RunControlMixin):
    """Resolve (execute) a specific node.

    Use when: Running individual nodes, testing node execution, debugging workflows,
    stepping through execution manually. Validates inputs and runs node logic.

    Args:
        node_name: Name of the node to resolve/execute
        debug_mode: Whether to run in debug mode (default: False)

    Results: ResolveNodeResultSuccess | ResolveNodeResultFailure (with validation exceptions)
    """

    node_name: str
    debug_mode: bool = False


@dataclass
@PayloadRegistry.register
class ResolveNodeResultSuccess(RunIdMixin, WorkflowAlteredMixin, ResultPayloadSuccess):
    """Node resolved successfully. Node execution completed and outputs are available."""


@dataclass
@PayloadRegistry.register
class ResolveNodeResultFailure(RunIdMixin, ResultPayloadFailure):
    """Node resolution failed. Contains validation errors that prevented execution.

    Args:
        validation_exceptions: List of validation errors that occurred
    """

    validation_exceptions: list[Exception]


@dataclass
@PayloadRegistry.register
class StartFlowRequest(RequestPayload, GraphAccessMixin, RunControlMixin):
    """Start executing a flow.

    Use when: Running workflows, beginning automated execution, testing complete flows.
    Validates all nodes and begins execution from resolved nodes.

    Args:
        flow_name: Name of the flow to start (deprecated, use flow_node_name)
        flow_node_name: Name of the flow node to start
        debug_mode: Whether to run in debug mode (default: False)

    Answers once the run ends. To run in the background, wrap the call in a task. To bound it,
    use `asyncio.wait_for` and send `CancelFlowRequest` on timeout.

    Results: StartFlowResultSuccess | StartFlowResultFailure (with validation exceptions)
    """

    # Maintaining flow_name for backwards compatibility. Will be removed in https://github.com/griptape-ai/griptape-nodes-engine/issues/1663
    flow_name: str | None = None
    flow_node_name: str | None = None
    debug_mode: bool = False
    # Deprecated and ignored. Flow results always travel as plain data.
    pickle_control_flow_result: bool = False


@dataclass
@PayloadRegistry.register
class StartFlowResultSuccess(RunIdMixin, WorkflowAlteredMixin, ResultPayloadSuccess):
    """Flow ran to completion."""


@dataclass
@PayloadRegistry.register
class StartFlowResultFailure(RunIdMixin, ResultPayloadFailure):
    """Flow start failed. Contains validation errors that prevented execution.

    Args:
        validation_exceptions: List of validation errors that occurred
    """

    validation_exceptions: list[Exception]


@dataclass
@PayloadRegistry.register
class StartLocalSubflowRequest(RequestPayload, GraphAccessMixin, RunControlMixin):
    """Start an independent local subflow that runs concurrently with the main flow.

    Use when: Running loop iterations or other independent subflows that need their own
    execution context and should not interfere with the main flow's state.

    This creates a separate ControlFlowMachine with its own DagBuilder to ensure full isolation.

    Args:
        flow_name: Name of the flow to start as a subflow
        start_node: The node to start execution from (None to auto-detect start node)
        pickle_control_flow_result: Deprecated and ignored. Flow results always travel as plain data.

    Results: StartLocalSubflowResultSuccess | StartLocalSubflowResultFailure
    """

    flow_name: str
    start_node: str | None = None
    pickle_control_flow_result: bool = False


@dataclass
@PayloadRegistry.register
class StartLocalSubflowResultSuccess(WorkflowAlteredMixin, ResultPayloadSuccess):
    """Local subflow started successfully and is running independently."""


@dataclass
@PayloadRegistry.register
class StartLocalSubflowResultFailure(ResultPayloadFailure, CarriesFailureTree):
    """Local subflow failed to start. Check result_details for error information.

    ``failure_tree`` says what failed inside the subflow, when a node in it did.
    """


@dataclass
@PayloadRegistry.register
class GetLoopPassForNodeRequest(RequestPayload):
    """Find which loop pass a node is running in.

    Use when: Recording which pass of a loop made something, such as a provenance capture hook
    naming the pass a save came from. A loop runs its body as copies of the nodes the artist
    placed; this names the placed node and the pass of each loop around it: which pass it is, how
    many passes the loop is set to run, and the item the pass works on. Sent through the node's
    workflow (`node.workflow.handle_request`), it answers from any thread, including threads a node
    library starts itself.

    Args:
        node_name: Name of the running node, such as a loop body's copy.

    Results: GetLoopPassForNodeResultSuccess | GetLoopPassForNodeResultFailure (no node by that name)
    """

    node_name: str
    # Only the code that asked needs the answer, and a capture hook asks on every save.
    broadcast_result: bool = field(default=False, kw_only=True)


@dataclass
@PayloadRegistry.register
class GetLoopPassForNodeResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The loop pass the node is running in.

    Args:
        loop_pass: The pass, or None when the node isn't running in a loop pass. A node in the
            workflow behind a Workflow node sees no loop outside that Workflow node: it gets None,
            or only the passes of loops inside that workflow.
    """

    loop_pass: LoopPassForNode | None


@dataclass
@PayloadRegistry.register
class GetLoopPassForNodeResultFailure(ResultPayloadFailure):
    """The loop pass could not be looked up. Check result_details for the reason."""


@dataclass
@PayloadRegistry.register
class GetLoopPassSnapshotsRequest(RequestPayload):
    """Find what every pass of a loop's latest run ran with, after the loop has ended.

    Use when: Recording what made a file saved after a loop, such as a provenance capture hook
    listing the loop's nodes once per pass. A loop runs each pass as copies of the nodes the artist
    placed and deletes them when it ends, leaving only the last pass's values on the placed nodes.
    The engine keeps each pass's copies, serialized, until the loop runs again. Sent through the
    loop's workflow (`node.workflow.handle_request`), it answers from any thread.

    Args:
        node_name: The loop: a loop group, or either node of a Start/End loop.

    Results: GetLoopPassSnapshotsResultSuccess | GetLoopPassSnapshotsResultFailure (no node by that
        name, or it isn't a loop)
    """

    node_name: str
    # Only the code that asked needs the answer, and it can be large: every value of every pass.
    broadcast_result: bool = field(default=False, kw_only=True)


@dataclass
@PayloadRegistry.register
class GetLoopPassSnapshotsResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """What every pass of the loop's latest run ran with.

    Args:
        passes: One snapshot per pass that delivered its result, in pass order. A pass that failed,
            or that the skip signal dropped, has none, and the passes around it keep their own
            indexes. Empty when the loop hasn't run, or no pass delivered its result. None when its
            passes ran in another process (Isolated Execution in a separate process, or a library's
            execution environment), which leaves no copies here to keep. A loop placed inside another
            loop's body runs as copies, so its passes are kept in the outer loop's passes
            (`inner_loop_passes` of the copy that ran it), not under its own name.
    """

    passes: list[LoopPassSnapshot] | None


@dataclass
@PayloadRegistry.register
class GetLoopPassSnapshotsResultFailure(ResultPayloadFailure):
    """The loop's passes could not be looked up. Check result_details for the reason."""


@dataclass
@PayloadRegistry.register
class StartFlowFromNodeRequest(RequestPayload, GraphAccessMixin, RunControlMixin):
    """Start executing a flow from a specific node.

    Use when: Resuming execution from a particular node, debugging specific parts of a flow,
    re-running portions of a workflow, implementing custom execution control.

    Args:
        flow_name: Name of the flow to start (deprecated)
        node_name: Name of the node to start execution from
        debug_mode: Whether to run in debug mode (default: False)
        pickle_control_flow_result: Deprecated and ignored. Flow results always travel as plain data.

    Results: StartFlowFromNodeResultSuccess | StartFlowFromNodeResultFailure (with validation exceptions)
    """

    flow_name: str | None = None
    node_name: str | None = None
    debug_mode: bool = False
    pickle_control_flow_result: bool = False


@dataclass
@PayloadRegistry.register
class StartFlowFromNodeResultSuccess(RunIdMixin, WorkflowAlteredMixin, ResultPayloadSuccess):
    """Flow started from node successfully. Execution is now running from the specified node."""


@dataclass
@PayloadRegistry.register
class StartFlowFromNodeResultFailure(RunIdMixin, ResultPayloadFailure):
    """Flow start from node failed. Contains validation errors that prevented execution.

    Args:
        validation_exceptions: List of validation errors that occurred
    """

    validation_exceptions: list[Exception]


@dataclass
@PayloadRegistry.register
class CancelFlowRequest(RequestPayload, GraphAccessMixin, RunControlMixin):
    """Cancel a running flow execution.

    Use when: Stopping long-running workflows, handling user cancellation,
    stopping execution due to errors or changes. Cleanly terminates execution.

    Args:
        flow_name: Name of the flow to cancel. Required today: the request fails without
            it. Planned for removal in griptape-ai/griptape-nodes#1663.

    Results: CancelFlowResultSuccess | CancelFlowResultFailure (cancellation error)
    """

    # Maintaining flow_name for backwards compatibility. Will be removed in https://github.com/griptape-ai/griptape-nodes-engine/issues/1663
    flow_name: str | None = None


@dataclass
@PayloadRegistry.register
class CancelFlowResultSuccess(WorkflowAlteredMixin, ResultPayloadSuccess):
    """Flow cancelled successfully. Execution has been terminated."""


@dataclass
@PayloadRegistry.register
class CancelFlowResultFailure(ResultPayloadFailure):
    """Flow cancellation failed. Common causes: flow not running, cancellation error."""


@dataclass
@PayloadRegistry.register
class CancelRunRequest(RequestPayload, GraphAccessMixin, RunControlMixin):
    """Cancel one run: a waiting run leaves the line without starting, and the run in progress stops.

    Use when: withdrawing a run queued behind another, or stopping a particular run. Run ids come
    from ListRunsRequest or RunQueuedEvent.

    Args:
        run_id: The run to cancel.

    Results: CancelRunResultSuccess | CancelRunResultFailure (no run with that id)
    """

    run_id: str


@dataclass
@PayloadRegistry.register
class CancelRunResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The run was cancelled."""


@dataclass
@PayloadRegistry.register
class CancelRunResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The run was not cancelled because no run with that id is in progress or waiting."""


@dataclass
@PayloadRegistry.register
class CancelAllRunsRequest(RequestPayload, GraphAccessMixin, RunControlMixin):
    """Cancel every waiting run, then the run in progress, without starting another.

    Use when: closing a workflow, or stopping everything a script queued.

    Results: CancelAllRunsResultSuccess | CancelAllRunsResultFailure (the run in progress could not be cancelled)
    """


@dataclass
@PayloadRegistry.register
class CancelAllRunsResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Every run was cancelled."""


@dataclass
@PayloadRegistry.register
class CancelAllRunsResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The waiting runs were cancelled, but the run in progress could not be."""


@dataclass
class RunInfo:
    """A run in progress or waiting for one to end.

    Args:
        run_id: The run.
        flow_name: The flow it executes.
        state: Its state: queued, running, or paused.
        position: Its place in line, 1 being next, or 0 for the run in progress. The run in progress has one
            too, and is queued, while its node waits in another engine's line.
        request_id: The id the client gave the request that submitted the run, or None if it gave none.
    """

    run_id: str
    flow_name: str
    state: str
    position: int
    request_id: str | None = None


@dataclass
@PayloadRegistry.register
class ListRunsRequest(RequestPayload, GraphAccessMixin):
    """List the run in progress and the runs waiting behind it.

    Use when: finding a queued run to cancel, or showing what is waiting.

    Results: ListRunsResultSuccess (the run in progress first, then the waiting runs in order)
    """


@dataclass
@PayloadRegistry.register
class ListRunsResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The runs: the one in progress first, then the waiting runs in the order they will start.

    Args:
        runs: The runs.
    """

    runs: list[RunInfo]


@dataclass
@PayloadRegistry.register
class ListRunsResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The runs could not be listed."""


@dataclass
@PayloadRegistry.register
class UnresolveFlowRequest(RequestPayload, GraphAccessMixin, RunControlMixin):
    """Reset every node in a flow back to unresolved.

    Use when: Clearing cached results so the next run re-executes every node.
    Does not stop a running flow; use CancelFlowRequest for that.

    Args:
        flow_name: Name of the flow to unresolve. Required today: the request fails without
            it. Planned for removal in griptape-ai/griptape-nodes#1663.

    Results: UnresolveFlowResultSuccess | UnresolveFlowResultFailure (unresolve error)
    """

    # Maintaining flow_name for backwards compatibility. Will be removed in https://github.com/griptape-ai/griptape-nodes-engine/issues/1663
    flow_name: str | None = None


@dataclass
@PayloadRegistry.register
class UnresolveFlowResultFailure(ResultPayloadFailure):
    pass


@dataclass
@PayloadRegistry.register
class UnresolveFlowResultSuccess(WorkflowAlteredMixin, ResultPayloadSuccess):
    pass


# User Tick Events


# Step In: Execute one resolving step at a time (per parameter)
@dataclass
@PayloadRegistry.register
class SingleExecutionStepRequest(RequestPayload, GraphAccessMixin, RunControlMixin):
    # Maintaining flow_name for backwards compatibility. Will be removed in https://github.com/griptape-ai/griptape-nodes-engine/issues/1663
    flow_name: str | None = None


@dataclass
@PayloadRegistry.register
class SingleExecutionStepResultSuccess(WorkflowAlteredMixin, ResultPayloadSuccess):
    pass


@PayloadRegistry.register
class SingleExecutionStepResultFailure(ResultPayloadFailure):
    pass


# Step Over: Execute one node at a time (execute whole node and move on) IS THIS CONTROL NODE OR ANY NODE?
@dataclass
@PayloadRegistry.register
class SingleNodeStepRequest(RequestPayload, GraphAccessMixin, RunControlMixin):
    # Maintaining flow_name for backwards compatibility. Will be removed in https://github.com/griptape-ai/griptape-nodes-engine/issues/1663
    flow_name: str | None = None


@dataclass
@PayloadRegistry.register
class SingleNodeStepResultSuccess(WorkflowAlteredMixin, ResultPayloadSuccess):
    pass


@dataclass
@PayloadRegistry.register
class SingleNodeStepResultFailure(ResolveNodeResultFailure):
    pass


# Continue
@dataclass
@PayloadRegistry.register
class ContinueExecutionStepRequest(RequestPayload, GraphAccessMixin, RunControlMixin):
    # Maintaining flow_name for backwards compatibility. Will be removed in https://github.com/griptape-ai/griptape-nodes-engine/issues/1663
    flow_name: str | None = None


@dataclass
@PayloadRegistry.register
class ContinueExecutionStepResultSuccess(WorkflowAlteredMixin, ResultPayloadSuccess):
    pass


@dataclass
@PayloadRegistry.register
class ContinueExecutionStepResultFailure(ResultPayloadFailure):
    pass


@dataclass
@PayloadRegistry.register
class GetFlowStateRequest(RequestPayload, GraphAccessMixin):
    """Get the current execution state of a flow.

    Use when: Monitoring execution progress, debugging workflow state,
    implementing execution UIs, checking which nodes are active.

    Results: GetFlowStateResultSuccess (with control/resolving nodes) | GetFlowStateResultFailure (flow not found)
    """

    # Maintaining flow_name for backwards compatibility. Will be removed in https://github.com/griptape-ai/griptape-nodes-engine/issues/1663
    flow_name: str | None = None


@dataclass
@PayloadRegistry.register
class GetFlowStateResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Flow execution state retrieved successfully.

    Args:
        control_nodes: Name of the current control node (if any)
        resolving_nodes: Name of the node currently being resolved (if any)
    """

    control_nodes: list[str]
    resolving_nodes: list[str]
    involved_nodes: list[str]


@dataclass
@PayloadRegistry.register
class GetFlowStateResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """Flow state retrieval failed. Common causes: flow not found, no current context."""


@dataclass
@PayloadRegistry.register
class GetIsFlowRunningRequest(RequestPayload, GraphAccessMixin):
    """Check if a flow is currently running.

    Use when: Monitoring execution status, preventing concurrent execution,
    implementing execution controls, checking if flow can be modified.

    Results: GetIsFlowRunningResultSuccess (with running status) | GetIsFlowRunningResultFailure (flow not found)
    """

    # Maintaining flow_name for backwards compatibility. Will be removed in https://github.com/griptape-ai/griptape-nodes-engine/issues/1663
    flow_name: str | None = None


@dataclass
@PayloadRegistry.register
class GetIsFlowRunningResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Flow running status retrieved successfully.

    Args:
        is_running: Whether the flow is currently executing
    """

    is_running: bool


@dataclass
@PayloadRegistry.register
class GetIsFlowRunningResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """Flow running status retrieval failed. Common causes: flow not found, no current context."""


# Execution Events! These are sent FROM the EE to the User/GUI. HOW MANY DO WE NEED?
@dataclass
@PayloadRegistry.register
class CurrentControlNodeEvent(ExecutionPayload):
    node_name: str


@dataclass
@PayloadRegistry.register
class CurrentDataNodeEvent(ExecutionPayload):
    node_name: str


@dataclass
@PayloadRegistry.register
class SelectedControlOutputEvent(ExecutionPayload):
    node_name: str
    selected_output_parameter_name: str


@dataclass
@PayloadRegistry.register
class ParameterSpotlightEvent(ExecutionPayload):
    node_name: str
    parameter_name: str


@dataclass
@PayloadRegistry.register
class ControlFlowResolvedEvent(ExecutionPayload):
    """A flow run finished.

    Args:
        end_node_name: The node the run ended on.
        parameter_output_values: That node's output values.
        run_seconds: Wall-clock seconds the whole run took, or None when the run was not timed.
    """

    end_node_name: str
    parameter_output_values: dict[str, Value]
    run_seconds: float | None = None


@dataclass
@PayloadRegistry.register
class ControlFlowCancelledEvent(ExecutionPayload):
    """A flow run was cancelled. run_seconds is how long it ran before that, or None when not timed."""

    result_details: ResultDetails | str | None = None
    exception: Exception | None = None
    run_seconds: float | None = None


@dataclass
@PayloadRegistry.register
class RunQueuedEvent(ExecutionPayload):
    """A run is waiting for the machine while another run has it.

    Sent when the run starts waiting, each time its place in line changes, and once more with
    position 0 when it stops waiting, whether it got the machine or its request was cancelled.

    Args:
        run_id: The waiting run.
        flow_name: The flow the run executes.
        position: Its place in line, 1 being next, or 0 once it is no longer waiting.
        request_id: The id the client gave the request that submitted the run, or None if it gave none.
    """

    run_id: str
    flow_name: str
    position: int
    request_id: str | None = None


@dataclass
@PayloadRegistry.register
class NodeResolvedEvent(ExecutionPayload):
    """A node finished running.

    Args:
        node_name: The node that finished.
        parameter_output_values: The node's output values, as displayed.
        node_type: The node's class name.
        specific_library_name: The library the node type came from, when only one provides it.
        run_seconds: Wall-clock seconds the node took to run, or None when it did not run (a locked node,
            or a Start Loop node). An End Loop node or a group node runs the nodes inside it, so its time
            covers theirs, and they also report their own. Summing every node's time counts loop and
            group bodies twice.
    """

    node_name: str
    parameter_output_values: dict[str, DisplayValue]
    node_type: str
    specific_library_name: str | None = None
    run_seconds: float | None = None


@dataclass
@PayloadRegistry.register
class ParameterValueUpdateEvent(ExecutionPayload):
    node_name: str
    parameter_name: str
    data_type: str
    value: DisplayValue


@dataclass
@PayloadRegistry.register
class SelectionChangedEvent(ExecutionPayload):
    """A script or another client set the workflow's selection. `selection` is in selection order.

    Sent only for `SetSelectionRequest`. Deleting or renaming a node, or undoing an edit, can change the
    selection without it, so treat the selection as advisory (see `GetSelectionRequest`).
    """

    selection: list[str]


class FrameMode(StrEnum):
    FIT = "fit"
    CENTER = "center"


@dataclass
@PayloadRegistry.register
class FrameNodesEvent(ExecutionPayload):
    """Ask the editor to bring nodes into view: `fit` zooms to show them all, `center` pans to them at the current zoom."""

    node_names: list[str]
    mode: FrameMode = FrameMode.FIT


@dataclass
@PayloadRegistry.register
class NodeUnresolvedEvent(ExecutionPayload):
    node_name: str


class NodeProcessOutcome(StrEnum):
    """How a node's run ended, as reported on `NodeFinishProcessEvent`.

    SUCCEEDED: the node finished its work.
    FAILED: the node ran into an error, described by the event's `error_message` and `error`. A
        node that runs into an error after the user asked it to stop still counts as failed.
    CANCELLED: the run was stopped, for example because the user cancelled the workflow, or the
        node stopped early because it was asked to.
    """

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
@PayloadRegistry.register
class NodeStartProcessEvent(ExecutionPayload):
    """A node is about to run. Sent before the node does any work.

    Sent once for every node the engine runs: regular nodes, nodes that run in a worker, group and
    loop nodes, and the nodes inside them. A loop runs its body once per iteration, so a body node
    sends one of these for each iteration.

    Nodes that never start send neither this nor `NodeFinishProcessEvent`: locked nodes, which keep
    their values without running; Start Loop nodes, since the loop is reported by its End Loop
    node; and nodes that fail before they start, such as when an input can't be read or the node
    fails validation, which send a `NodeErrorEvent` instead.

    A group set to Isolated Execution, or to run in a library's environment, can run its nodes in a
    separate Griptape Nodes process. Libraries load there too, so their listeners hear those nodes
    there, and the main process hears only the group node itself.

    Args:
        node_name: The node on the canvas. A loop body node is named as it is on the canvas on
            every iteration.
        node_type: The node's class name.
        specific_library_name: The library the node type came from.
        flow_name: The flow the node is in.
        execution_id: Identifies this run of the node. The `NodeFinishProcessEvent` for the same run
            carries the same value. Opaque: compare it, but don't parse it. Match a finish to its
            start by this rather than by `node_name`: a loop set to Run Group Items All at Once runs
            the nodes inside it at the same time, so the same node can have several runs going.
        parent_execution_id: The `execution_id` of the nearest run this one is part of, such as the
            group or loop node whose body this node is in, or None at the top of a run.
    """

    node_name: str
    node_type: str | None = None
    specific_library_name: str | None = None
    flow_name: str | None = None
    execution_id: str | None = None
    parent_execution_id: str | None = None


@dataclass
@PayloadRegistry.register
class NodeFinishProcessEvent(ExecutionPayload):
    """A node stopped running, whether it succeeded, failed, or was cancelled.

    Sent for every run that sent a `NodeStartProcessEvent`, after the node's work is over.

    Args:
        node_name: The node on the canvas, as on the matching `NodeStartProcessEvent`.
        node_type: The node's class name.
        specific_library_name: The library the node type came from.
        flow_name: The flow the node is in.
        execution_id: The same value as on the matching `NodeStartProcessEvent`.
        parent_execution_id: The same value as on the matching `NodeStartProcessEvent`.
        outcome: How the run ended. Optional so events from older engines still parse.
        error_message: When the run failed, the failure as one flattened string.
        error: When the run failed, the same failure in parts, as on `NodeErrorEvent`.
    """

    node_name: str
    node_type: str | None = None
    specific_library_name: str | None = None
    flow_name: str | None = None
    execution_id: str | None = None
    parent_execution_id: str | None = None
    outcome: NodeProcessOutcome | None = None
    error_message: str | None = None
    error: NodeErrorDetails | None = None


@dataclass
@PayloadRegistry.register
class NodeErrorEvent(ExecutionPayload):
    """A node failed during a flow run.

    Args:
        node_name: The node that failed.
        error_message: The failure as one flattened string, for logs and older editors.
        error: The same failure in parts, without engine preambles or the node name prefix.
            Optional so events from older engines still parse.
        run_seconds: Wall-clock seconds the node ran before failing, or None when it failed before
            it started running. For an End Loop node or a group node, this includes the nodes inside
            it, as on `NodeResolvedEvent`.
    """

    node_name: str
    error_message: str
    error: NodeErrorDetails | None = None
    run_seconds: float | None = None


@dataclass
@PayloadRegistry.register
class InvolvedNodesEvent(ExecutionPayload):
    """Event indicating which nodes are involved in the current execution.

    For parallel resolution: Dynamic list based on DAG builder state
    For control flow/sequential: All nodes when started, empty when complete
    """

    involved_nodes: list[str]


@dataclass
@PayloadRegistry.register
class GriptapeEvent(ExecutionPayload):
    node_name: str
    parameter_name: str
    type: str
    value: DisplayValue


def progress_to_execution_event(progress: ProgressEvent) -> ExecutionEvent:
    """The execution event a streamed progress event reaches clients as."""
    payload = GriptapeEvent(
        node_name=progress.node_name,
        parameter_name=progress.parameter_name,
        type=type(progress).__name__,
        value=progress.value,
    )
    return ExecutionEvent(payload=payload, open_workflow_id=progress.open_workflow_id)


class NodeMetadata(TypedDict, total=False):
    """Metadata dict carried on nodes. node_type and library are required; all other keys are optional."""

    node_type: Required[str]
    library: Required[str]


@dataclass
@PayloadRegistry.register
class ExecuteNodeRequest(RequestPayload, RunControlMixin):
    """Execute a node's aprocess() directly with provided parameter values.

    Hydrates the node's input parameters, calls aprocess(), and returns outputs.
    Unlike ResolveNodeRequest, this bypasses flow/DAG machinery and executes
    the node's process method directly.

    NodeExecutor sends it only after choosing, by the node's type, to run the node on its own, and
    a worker receives it from the orchestrator. Groups and loops never get one. Clients run a node with
    ResolveNodeRequest, which makes that choice.

    Handling depends on where the request lands:

    - **Orchestrator**: the node must already exist in ObjectManager. If it does
      not, the request fails; node_metadata is ignored on this path. The
      orchestrator is the sole source of truth for node identity and parameter
      values.
    - **Worker**: a copy of the node is loaded into the worker's own graph the way a saved
      workflow loads it -- created from node_metadata, given element_modification_commands,
      then parameter_values with initial_setup -- run, and discarded. The worker never persists
      nodes across requests, and nothing in the load reaches the orchestrator.

    Args:
        node_name: Name of the node to execute.
        parameter_values: On the orchestrator path, values to set on the node before execution. On
            the worker path, the node's own stored values, which the orchestrator fills in when it
            forwards the request: a list's rows by row name, and a list fed whole by a connection
            under the list's name.
        node_metadata: Full node metadata from the orchestrator. Required when
            the target library spawns a worker (used to create the worker's copy).
            Ignored on the orchestrator path.
        element_modification_commands: The groups and parameters the orchestrator's node has beyond
            its ``__init__`` shape, as a saved workflow records them, list rows included. The
            orchestrator fills them in when it forwards the request. Only the element request types a
            save writes are accepted. Ignored on the orchestrator path.
        local_object_source: The orchestrator's identity for this node in the process-local object
            cache. The worker's transient node adopts it so the objects it caches land in the same slots
            across runs, and survive the node being renamed. Carried as its own field rather than inside
            node_metadata, which clients can write: two live nodes sharing one identity would make the
            second one's first cached object displace and free the first's.
        variables: Workflow variable dict for inline {VAR} substitution, computed
            by the orchestrator from VariablesManager before the request is sent.
            An empty dict means substitution is disabled or there are no variables.
            Workers carry this field because they have no access to VariablesManager
            or the workflow context; in-process nodes use it to skip the NodeManager
            lookup that would otherwise resolve the flow.
        orchestrator_workflow_id: id of the orchestrator's open workflow the node runs for. Not
            `workflow_id`, which names the saved workflow a request acts on. The worker registers
            the workflow under this id (unlisted) and runs the node in the runtime it keeps for it.
        workflow_name / workflow_file_path / workflow_working_directory: the orchestrator's workflow
            CONTEXT, which the worker adopts as its own before running the node. Sent for the same
            reason as `variables` -- it lives in in-process state only the orchestrator has -- and
            sent as context rather than as resolved paths so that everything derived from it
            (`workflow_dir`, `workflow_name`, variable-substitution enablement, anything added
            later) is answered by the worker's normal code paths. A worker without it answers "no
            current workflow" to all of them, which silently degrades `{outputs}` from the
            workflow's own folder to a workspace-relative path. With the id, these are what the
            worker's registry entry for the workflow answers. The worker builds its copy of the
            node in that workflow, so a request with no orchestrator_workflow_id fails rather than
            running without one.

    Results: ExecuteNodeResultSuccess | ExecuteNodeResultFailure
    """

    node_name: str
    parameter_values: dict[str, Value] = field(default_factory=dict)
    # Plumbing between the flow and wherever the node runs, so no client needs the result. Values
    # cross strictly here, so broadcasting one the node holds in memory would fail to send.
    broadcast_result: bool = field(default=False, kw_only=True)
    node_metadata: NodeMetadata | None = None
    variables: dict[str, str | int] = field(default_factory=dict)
    local_object_source: str | None = None
    orchestrator_workflow_id: str | None = None
    workflow_name: str | None = None
    workflow_file_path: str | None = None
    workflow_working_directory: str | None = None
    element_modification_commands: list[RequestPayload] = field(default_factory=list)


@dataclass
@PayloadRegistry.register
class ExecuteNodeResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Successful result from executing a node directly.

    Args:
        parameter_output_values: Output parameter values from the node.
        parameter_values_set_by_run: Values a run in a worker gave the node's own parameters, such as
            a seed it rolled, so that the engine's copy of the node holds them too. Leaves out those in
            `outputs_set_by_run`. A value with no plain-data form stays in the worker.
        outputs_set_by_run: Names in `parameter_output_values` whose value the run also gave the
            parameter itself, so the engine's copy takes it from there rather than receiving it twice.
        routing_state: Run state a node's control-flow routing needs carried back from a worker (see
            `BaseNode.routing_state_for_sync`), because it lives in a plain attribute rather than a
            parameter. `None` means the node has nothing to carry, not that it reported a result.
    """

    parameter_output_values: dict[str, Value] = field(default_factory=dict)
    parameter_values_set_by_run: dict[str, Value] = field(default_factory=dict)
    outputs_set_by_run: list[str] = field(default_factory=list)
    routing_state: dict[str, Any] | None = None


@dataclass
@PayloadRegistry.register
class ExecuteNodeResultFailure(ResultPayloadFailure, CarriesFailureTree):
    """Failed result from executing a node directly.

    Args:
        validation_exceptions: Set when the node refused to run, rather than failing while running --
            `validate_in_execution_environment` returned or raised these. A caller can tell the two apart
            without reading the message, because they mean different things to whoever is looking:
            nothing ran, versus something ran and broke.
        error: The failure in parts for `NodeErrorEvent.error`, built from the node's own exception
            where the node failed, so it is complete even when the node ran in a worker. None when
            the engine wrote `result_details` itself, such as for a worker that stopped responding.

    ``failure_tree`` is the same failure as a `FailureTree`, built where the node failed.
    """

    validation_exceptions: list[Exception] | None = None
    error: NodeErrorDetails | None = None


@dataclass
@PayloadRegistry.register
class CancelExecuteNodeRequest(RequestPayload, SkipTheLineMixin, RunControlMixin):
    """Cancel an in-flight ExecuteNodeRequest on this engine.

    Dispatched by the orchestrator to a worker when a user cancels a flow and a
    node in that flow is currently executing on the worker. The worker locates
    the aprocess task registered under target_request_id, sets the cooperative
    cancellation flag on the node, and cancels the task.

    SkipTheLineMixin so the cancel bypasses the worker's event queue and reaches
    the dispatcher even when the queue is blocked behind the aprocess we are
    cancelling.

    Args:
        target_request_id: The request_id of the ExecuteNodeRequest to cancel.
    """

    target_request_id: str
    broadcast_result: bool = field(default=False, kw_only=True)


@dataclass
@PayloadRegistry.register
class CancelExecuteNodeResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Cancellation was delivered. The target request may or may not have been in-flight."""


@dataclass
@PayloadRegistry.register
class CancelExecuteNodeResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """Cancellation could not be delivered."""
