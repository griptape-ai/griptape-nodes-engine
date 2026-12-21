from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, cast

import anyio

from griptape_nodes.bootstrap.utils.subprocess_websocket_base import SubprocessWebSocketUnavailableError
from griptape_nodes.bootstrap.workflow_publishers.subprocess_workflow_publisher import SubprocessWorkflowPublisher
from griptape_nodes.common import failure_trees
from griptape_nodes.common.isolated_execution_scope import isolated_execution_scope
from griptape_nodes.common.loop_body_scope import (
    IterationPass,
    LoopBodyScope,
    LoopPass,
    LoopPassNodeSnapshot,
    LoopPassSnapshot,
    current_loop_body_scope,
    entered_loop_body_scope,
    loop_body_scope_for,
)
from griptape_nodes.drivers.storage.storage_backend import StorageBackend
from griptape_nodes.exe_types import node_types
from griptape_nodes.exe_types.base_iterative_nodes import (
    BaseIterativeEndNode,
    BaseIterativeStartNode,
    IterativeNodeParam,
)
from griptape_nodes.exe_types.core_types import ParameterList, ParameterTypeBuiltin
from griptape_nodes.exe_types.node_groups import (
    BaseIterativeNodeGroup,
    BaseWhileNodeGroup,
    IterationControlParam,
    SubflowNodeGroup,
    WhileControlParam,
)
from griptape_nodes.exe_types.node_types import (
    CONTROL_INPUT_PARAMETER,
    ISOLATED_EXECUTION,
    LOCAL_EXECUTION,
    BaseNode,
    EndNode,
    NodeResolutionState,
    StartNode,
)
from griptape_nodes.exe_types.variable_resolver import VariableResolver
from griptape_nodes.exe_types.workflow_node import WorkflowNode
from griptape_nodes.machines.dag_builder import DagBuilder
from griptape_nodes.node_library.library_registry import Library, LibraryRegistry
from griptape_nodes.retained_mode.beta_features import ISOLATED_EXECUTION_IN_WORKER, is_beta_enabled
from griptape_nodes.retained_mode.engine import EngineScoped
from griptape_nodes.retained_mode.events.agent_events import AgentStreamEvent
from griptape_nodes.retained_mode.events.base_events import (
    ExecutionPayload,
    ProgressEvent,
    ResultPayload,
)
from griptape_nodes.retained_mode.events.connection_events import (
    CreateConnectionResultFailure,
    CreateConnectionResultSuccess,
    ListConnectionsForNodeRequest,
    ListConnectionsForNodeResultSuccess,
)
from griptape_nodes.retained_mode.events.execution_events import (
    ControlFlowCancelledEvent,
    ControlFlowResolvedEvent,
    CurrentControlNodeEvent,
    CurrentDataNodeEvent,
    ExecuteNodeRequest,
    ExecuteNodeResultSuccess,
    GriptapeEvent,
    InvolvedNodesEvent,
    NodeFinishProcessEvent,
    NodeMetadata,
    NodeProcessOutcome,
    NodeResolvedEvent,
    NodeStartProcessEvent,
    NodeUnresolvedEvent,
    ParameterSpotlightEvent,
    ParameterValueUpdateEvent,
    SelectedControlOutputEvent,
    StartLocalSubflowRequest,
    StartLocalSubflowResultFailure,
    StartLocalSubflowResultSuccess,
)
from griptape_nodes.retained_mode.events.failure_tree import FailureTreeError
from griptape_nodes.retained_mode.events.flow_events import (
    CreateFlowResultFailure,
    CreateFlowResultSuccess,
    DeleteFlowRequest,
    DeleteFlowResultFailure,
    DeleteFlowResultSuccess,
    DeserializeFlowFromCommandsRequest,
    DeserializeFlowFromCommandsResultFailure,
    DeserializeFlowFromCommandsResultSuccess,
    OriginalNodeParameter,
    PackagedNodeParameterMapping,
    PackageNodesAsSerializedFlowRequest,
    PackageNodesAsSerializedFlowResultSuccess,
    PassthroughConnection,
)
from griptape_nodes.retained_mode.events.node_events import (
    CreateNodeResultFailure,
    CreateNodeResultSuccess,
    DeserializeNodeFromCommandsResultFailure,
    DeserializeNodeFromCommandsResultSuccess,
    SerializedParameterValueTracker,
    SerializedSelectedNodesCommands,
    SerializeNodeToCommandsRequest,
    SerializeNodeToCommandsResultSuccess,
    SetLockNodeStateResultFailure,
    SetLockNodeStateResultSuccess,
)
from griptape_nodes.retained_mode.events.parameter_events import (
    AlterElementEvent,
    RemoveElementEvent,
    SetParameterValueRequest,
    SetParameterValueResultFailure,
    SetParameterValueResultSuccess,
)
from griptape_nodes.retained_mode.events.variable_events import (
    ListVariablesRequest,
    ListVariablesResultSuccess,
)
from griptape_nodes.retained_mode.events.workflow_events import (
    DeleteWorkflowRequest,
    DeleteWorkflowResultFailure,
    ImportWorkflowAsReferencedSubFlowResultFailure,
    ImportWorkflowAsReferencedSubFlowResultSuccess,
    LoadWorkflowMetadata,
    LoadWorkflowMetadataResultSuccess,
    PublishWorkflowProgressEvent,
    PublishWorkflowRegisteredEventData,
    PublishWorkflowRequest,
    SaveWorkflowFileFromSerializedFlowRequest,
    SaveWorkflowFileFromSerializedFlowResultSuccess,
)
from griptape_nodes.retained_mode.managers.event_manager import (
    EventSuppressionContext,
    EventTranslationContext,
)
from griptape_nodes.retained_mode.variable_types import VariableScope
from griptape_nodes.serialization.commands import encode_commands
from griptape_nodes.serialization.values import ValueEncodeError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence

    from griptape_nodes.common.directed_graph import DirectedGraph
    from griptape_nodes.common.loop_body_scope import LoopPassSnapshots
    from griptape_nodes.exe_types.connections import Connections
    from griptape_nodes.retained_mode.events.node_events import SerializedNodeCommands
    from griptape_nodes.retained_mode.managers.event_manager import EventManager
    from griptape_nodes.retained_mode.managers.library_manager import LibraryManager
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

logger = logging.getLogger("griptape_nodes")

# Tracks the name of the node currently being executed in this async context.
# Each asyncio task gets its own copy, so parallel node execution is safe.
current_executing_node_name: ContextVar[str | None] = ContextVar("current_executing_node_name", default=None)

# The execution_id of the node run in progress in this async context, sent as parent_execution_id
# on the node events of every run nested inside it.
current_node_execution_id: ContextVar[str | None] = ContextVar("current_node_execution_id", default=None)


class IterationControlAction(StrEnum):
    """Enum for iterative group control actions."""

    ADD = "add"  # Normal path - add result to list
    SKIP = "skip"  # Skip this iteration, don't add result
    BREAK = "break"  # Break out of loop immediately


# Results the engine produces while rebuilding a loop body into a transient flow. They describe
# node copies the artist never placed, in a flow that is deleted before the run ends, so an editor
# that hears about them asks the engine for a flow that no longer exists and reports an error.
#
# CreateNodeResultSuccess/Failure are here because node_manager.on_deserialize_node_from_commands
# dispatches a nested CreateNodeRequest whose result names the transient flow as the node's parent
# -- the specific leak behind the "no Flow with that name exists" toast on every loop run.
# _silence_packaged_node_creation_broadcasts covers the same leak at the source; this set is the
# backstop for any future creation path that escapes it.
LOOP_EVENTS_TO_SUPPRESS = {
    CreateNodeResultSuccess,
    CreateNodeResultFailure,
    CreateFlowResultSuccess,
    CreateFlowResultFailure,
    ImportWorkflowAsReferencedSubFlowResultSuccess,
    ImportWorkflowAsReferencedSubFlowResultFailure,
    DeserializeNodeFromCommandsResultSuccess,
    DeserializeNodeFromCommandsResultFailure,
    CreateConnectionResultSuccess,
    CreateConnectionResultFailure,
    SetParameterValueResultSuccess,
    SetParameterValueResultFailure,
    SetLockNodeStateResultSuccess,
    SetLockNodeStateResultFailure,
    DeserializeFlowFromCommandsResultSuccess,
    DeserializeFlowFromCommandsResultFailure,
    # Everything else the bookkeeping dispatches (connection listings, parameter additions, deletes), by
    # base class: should_suppress_event matches by isinstance.
    ResultPayload,
    # Element events of the packaged copies. These cannot be translated to the real node: the editor
    # matches elements by id, and a copy's ids are its own.
    AlterElementEvent,
    RemoveElementEvent,
}

# Execution events from a parallel loop's iteration flows. The editor has no node by those names.
# Don't use in the sequential path: it relies on EventTranslationContext to highlight the real node.
# Execution-event listeners hear every parallel iteration either way. NodeStartProcessEvent and
# NodeFinishProcessEvent are not here: the loop body scope reports them under canvas names (#5950).
# Only ExecutionPayload members belong here; request results go in LOOP_EVENTS_TO_SUPPRESS.
EXECUTION_EVENTS_TO_SUPPRESS = {
    CurrentControlNodeEvent,
    CurrentDataNodeEvent,
    SelectedControlOutputEvent,
    ParameterSpotlightEvent,
    ControlFlowResolvedEvent,
    ControlFlowCancelledEvent,
    NodeResolvedEvent,
    ParameterValueUpdateEvent,
    NodeUnresolvedEvent,
    InvolvedNodesEvent,
    GriptapeEvent,
    PublishWorkflowProgressEvent,
    AgentStreamEvent,
    AlterElementEvent,
    RemoveElementEvent,
    ProgressEvent,
}


@dataclass
class PublishWorkflowStartEndNodes:
    start_flow_node_type: str
    start_flow_node_library_name: str
    end_flow_node_type: str
    end_flow_node_library_name: str


class PublishLocalWorkflowResult(NamedTuple):
    """Result from publishing a local workflow."""

    workflow_result: SaveWorkflowFileFromSerializedFlowResultSuccess
    file_name: str
    output_parameter_prefix: str
    package_result: PackageNodesAsSerializedFlowResultSuccess


class EntryNodeParameter(NamedTuple):
    """Entry node and Entry Parameter."""

    entry_node: str | None
    entry_parameter: str | None


class LoopBodyNodes(NamedTuple):
    """Result of collecting loop body nodes."""

    all_nodes: set[str]
    execution_type: str
    node_group_name: str | None


class NodeExecutor(EngineScoped):
    """Executes nodes dynamically. One instance per engine, owned by FlowManager."""

    def get_workflow_handler(self, library_name: str) -> LibraryManager.RegisteredEventHandler:
        """Get the PublishWorkflowRequest handler for a library, or None if not available."""
        library_manager = self.engine.library_manager
        registered_handlers = library_manager.get_registered_event_handlers(PublishWorkflowRequest)
        if library_name in registered_handlers:
            return registered_handlers[library_name]
        msg = f"Could not find PublishWorkflowRequest handler for library {library_name}"
        raise ValueError(msg)

    async def execute(self, node: BaseNode) -> None:
        """Execute the given node in the workflow it joined, sending NodeStartProcessEvent before it runs and NodeFinishProcessEvent after.

        The events use the synchronous put_event so the finish event still goes out from a cancelled
        task. Nodes the engine added to a loop body run without either event. The node's own
        workflow is the one it runs in, so the node lookup, the worker's paths and cancellation
        can't disagree with the helpers below, which read it from the node too.

        Args:
            node: The BaseNode to execute

        Raises:
            WorkflowContextError: The node never joined a workflow.
        """
        workflow = node._require_workflow()
        loop_body_scope = current_loop_body_scope.get()
        if loop_body_scope is not None and loop_body_scope.is_engine_node(node.name):
            await self._run_node(workflow, node)
            return

        start_event = self._node_start_process_event(workflow, node, loop_body_scope)
        self._put_execution_event(workflow, start_event)
        outcome = NodeProcessOutcome.FAILED
        failure: Exception | None = None
        token = current_node_execution_id.set(start_event.execution_id)
        try:
            await self._run_node(workflow, node)
            outcome = self._outcome_after_return(node)
        except asyncio.CancelledError:
            outcome = NodeProcessOutcome.CANCELLED
            raise
        except Exception as err:
            # Broad by design: only recorded for the finish event, then re-raised unchanged.
            failure = err
            raise
        finally:
            current_node_execution_id.reset(token)
            self._put_execution_event(
                workflow, self._node_finish_process_event(start_event, outcome=outcome, failure=failure)
            )

    async def _run_node(self, workflow: WorkflowRuntime, node: BaseNode) -> None:  # noqa: C901, PLR0911
        """Run the given node by the path its type and execution environment call for.

        Args:
            workflow: The workflow the node runs in
            node: The BaseNode to execute
        """
        token = current_executing_node_name.set(node.name)
        try:
            # Handle while-loop node groups (RetryGroup, etc.)
            # Check this BEFORE SubflowNodeGroup since BaseWhileNodeGroup extends SubflowNodeGroup
            if isinstance(node, BaseWhileNodeGroup):
                await self.handle_while_group_execution(node)
                return

            # Handle iterative node groups (ForEachGroup, ForLoopGroup, etc.)
            # Check this BEFORE SubflowNodeGroup since BaseIterativeNodeGroup extends SubflowNodeGroup
            if isinstance(node, BaseIterativeNodeGroup):
                await self.handle_iterative_group_execution(node)
                return

            if isinstance(node, SubflowNodeGroup):
                execution_type = node.get_parameter_value(node.execution_environment.name)
                if self._runs_locally(execution_type):
                    # Just execute the node normally! This means we aren't doing any special packaging,
                    # so there is no subprocess state to clear. Isolated Execution in the worker runs here
                    # too, inside the scope that sends each of the group's nodes to the worker.
                    with self._local_execution_scope(execution_type, node.name):
                        await node.aprocess()
                    return
                # Clear execution state before subprocess execution starts
                node.subflow_execution_component.clear_execution_state()
                if execution_type == ISOLATED_EXECUTION:
                    # Package the flow and run it in a subprocess.
                    await self._execute_private_workflow(node)
                    return
                # If it isn't Local or Private, it must be a library name. We'll try to execute it, and if the library name doesn't exist, it'll raise an error.
                await self._execute_library_workflow(node, execution_type)
                return

            # Handle iterative loop nodes - check if we need to package and execute the loop
            if isinstance(node, BaseIterativeEndNode):
                await self.handle_loop_execution(node)
                return

            if isinstance(node, WorkflowNode):
                await self._run_workflow_node(node)
                return

            # Resolved here because only this process has workflow context to resolve it FROM;
            # a worker would answer from an empty context and silently degrade the paths its node
            # writes to. Harmless on the local route, where these are this process's own values.
            workflow_context = self.engine.project_manager.workflow_context_for_dispatch(workflow)
            variables = self._resolve_variables_for_node(workflow, node.name)
            node.record_templates_for_run(variables)
            # The request reads an empty dict as "substitute nothing".
            request_variables: dict[str, str | int] = {}
            if variables is not None:
                request_variables = variables
            # Single entry point for both local and worker execution. The
            # ExecuteNodeRequest handler routes to a worker subprocess when the
            # node's library requires it, otherwise runs aprocess in-process.
            result = await workflow.ahandle_request(
                ExecuteNodeRequest(
                    node_name=node.name,
                    node_metadata=cast("NodeMetadata", dict(node.metadata)),
                    variables=request_variables,
                    local_object_source=node.local_object_source,
                    orchestrator_workflow_id=workflow_context.workflow_id,
                    workflow_name=workflow_context.name,
                    workflow_file_path=workflow_context.file_path,
                    workflow_working_directory=workflow_context.working_directory,
                    # The failure is raised below and reported by whoever started the run.
                    failure_log_level=logging.DEBUG,
                )
            )
            if not isinstance(result, ExecuteNodeResultSuccess):
                # The node did not succeed. The error carries the failure tree so whoever ran this node can report
                # which node failed.
                exc = getattr(result, "exception", None)
                raise failure_trees.execute_node_failure_error_from_result(node.name, result, exc) from exc
            # Copy outputs back onto the in-memory node. Write directly into
            # parameter_output_values (not through set_parameter_value, which
            # targets parameter_values and re-fires before/after_value_set and
            # lifecycle events). TrackedParameterOutputValues.__setitem__
            # guards with old_value != value, so on the local/in-process path
            # -- where aprocess already wrote these entries in place -- the
            # write is idempotent and emits no duplicate AlterElementEvent.
            # Downstream delivery is handled later by
            # parallel_resolution.collect_values_from_upstream_nodes, which
            # reads from parameter_output_values.
            for name, value in result.parameter_output_values.items():
                node.parameter_output_values[name] = value
            # So a node that ran in a worker computes with the same values next time, as one run here does.
            node.take_values_set_by_run(
                {
                    **result.parameter_values_set_by_run,
                    **{name: result.parameter_output_values[name] for name in result.outputs_set_by_run},
                }
            )
            # So control-flow routing that reads a plain attribute rather than a parameter (see
            # BaseNode.routing_state_for_sync) sees the worker's run result instead of the pre-run
            # placeholder this node's own copy was left with. `None` means the node type has nothing
            # to carry, not that it reported a result, so it's a no-op here rather than a write of
            # "nothing happened" -- same reasoning as the parameter_output_values write above.
            if result.routing_state is not None:
                node.apply_synced_routing_state(result.routing_state)
        finally:
            current_executing_node_name.reset(token)
            # A connection torn down while this node was running left its input value in place so the
            # node could finish on it. Now that it has, drop it.
            node.reset_deferred_input_values()

    async def _run_workflow_node(self, node: WorkflowNode) -> None:
        """Run a Workflow node in this process and outside any node's run, as a local group runs.

        It loads a workflow file and runs it as a subflow, which is graph work rather than node code:
        inside a node's run, strict mode and the other running-node checks would treat the loaded
        workflow as the node's own code. Failures are built as ExecuteNodeRequest builds them, so
        budget-halt failures read the same.
        """
        try:
            await node.aprocess()
        except Exception as exc:
            failure = self.engine.node_manager.execution_failure(exc, node.name)
            raise failure_trees.execute_node_failure_error_from_result(
                node.name, failure, failure.exception
            ) from failure.exception

    def _node_start_process_event(
        self, workflow: WorkflowRuntime, node: BaseNode, loop_body_scope: LoopBodyScope | None
    ) -> NodeStartProcessEvent:
        """Describe the node about to run as the artist placed it, with a fresh execution_id.

        Everything is captured here, before the run, so the finish event can describe a node that
        was deleted while it ran.
        """
        canvas_node_name = node.name
        if loop_body_scope is not None:
            scoped_node_name = loop_body_scope.canvas_name_for(node.name)
            if scoped_node_name is not None:
                canvas_node_name = scoped_node_name
        return NodeStartProcessEvent(
            node_name=canvas_node_name,
            node_type=node.__class__.__name__,
            specific_library_name=node.metadata.get("library"),
            flow_name=self._parent_flow_name(workflow, canvas_node_name),
            execution_id=uuid.uuid4().hex,
            parent_execution_id=current_node_execution_id.get(),
        )

    def _node_finish_process_event(
        self,
        start_event: NodeStartProcessEvent,
        *,
        outcome: NodeProcessOutcome,
        failure: Exception | None,
    ) -> NodeFinishProcessEvent:
        """Describe how the run that start_event announced ended."""
        error_message = None
        error = None
        if failure is not None:
            error_message = str(failure)
            error = failure_trees.error_details_from_exception(failure, start_event.node_name)
        return NodeFinishProcessEvent(
            node_name=start_event.node_name,
            node_type=start_event.node_type,
            specific_library_name=start_event.specific_library_name,
            flow_name=start_event.flow_name,
            execution_id=start_event.execution_id,
            parent_execution_id=start_event.parent_execution_id,
            outcome=outcome,
            error_message=error_message,
            error=error,
        )

    def _parent_flow_name(self, workflow: WorkflowRuntime, node_name: str) -> str | None:
        """The flow the node is in, or None when no node by that name exists."""
        try:
            return workflow.nodes.parent_flow_name(node_name)
        except KeyError:
            return None

    def _put_execution_event(self, workflow: WorkflowRuntime, payload: ExecutionPayload) -> None:
        self.engine.event_manager.put_event(workflow.execution_event(payload))

    @staticmethod
    def _outcome_after_return(node: BaseNode) -> NodeProcessOutcome:
        """A node that returned after a cancel was requested stopped early on purpose: it was cancelled."""
        if node.is_cancellation_requested:
            return NodeProcessOutcome.CANCELLED
        return NodeProcessOutcome.SUCCEEDED

    def _resolve_variables_for_node(self, workflow: WorkflowRuntime, node_name: str) -> dict[str, str | int] | None:
        """Resolve the variable dict for a node's flow on the orchestrator.

        Workers run transient nodes that are never added to ObjectManager, so the
        lazy fetch inside VariableResolver.get_variables_if_enabled fails with
        KeyError. Pre-seeding here lets the worker skip that path entirely.

        Returns None when substitution is off or the variables cannot be looked up, the same
        answer `VariableResolver.get_variables_without_memoizing` gives. What a node records about
        its templates here is compared with what that function renders before its next run, so
        the two must agree on every path or the node runs again for nothing.
        """
        if not VariableResolver.is_substitution_enabled(self.engine, workflow):
            return None
        try:
            flow_name = workflow.nodes.parent_flow_name(node_name)
        except KeyError:
            return None
        var_result = workflow.handle_request(
            ListVariablesRequest(starting_flow=flow_name, lookup_scope=VariableScope.HIERARCHICAL)
        )
        if not isinstance(var_result, ListVariablesResultSuccess):
            logger.debug("Variable substitution skipped for node %s: %s", node_name, var_result.result_details)
            return None
        return VariableResolver._filter_for_substitution({v.name: v.value for v in var_result.variables})

    @staticmethod
    def _silence_packaged_node_creation_broadcasts(
        package_result: PackageNodesAsSerializedFlowResultSuccess,
    ) -> None:
        """Keep editors from ever hearing about the nodes inside a packaged loop body.

        A loop body is rebuilt into a transient child flow on every run and torn down
        afterwards. Each rebuild dispatches a nested CreateNodeRequest whose success result
        names that transient flow, and an editor that receives it turns around and asks the
        engine for the flow's details -- by which time the flow is gone, so the artist gets an
        error toast naming a flow they never made. Marking the creation commands non-broadcast
        keeps the rebuild entirely inside the engine: in-process callers still get the full
        result, only the queued broadcast is skipped.

        Call this at the boundary that deserializes in-process, not at the one that packages.
        Generated workflow files are emitted by reflecting over each create command's non-default
        fields (WorkflowCodeGenerator._generate_node_creation_code), so a command carrying
        broadcast_result=False writes that transport detail into the saved artifact. Packaging runs
        before the execution-environment branch, and the private and cloud-publisher branches hand
        the very same serialized_flow_commands to SaveWorkflowFileFromSerializedFlowRequest -- so
        silencing at packaging time reaches a file on disk, and on the publisher branch a file in a
        library. The local deserialization sites are the only ones that both need the flag and never
        save; they also already own the EventSuppressionContext window that backs this up, which
        puts the two halves of the fix in one place.

        The mutation is in place and permanent for the lifetime of the package_result, which is safe
        here only because these callers do not save it.
        """
        for serialized_node in package_result.serialized_flow_commands.serialized_node_commands:
            serialized_node.create_node_command.broadcast_result = False

    async def _execute_and_apply_workflow(
        self,
        node: BaseNode,
        workflow_path: Path,
        file_name: str,
        package_result: PackageNodesAsSerializedFlowResultSuccess,
    ) -> None:
        """Execute workflow in subprocess and apply results to node.

        Args:
            node: The node to apply results to
            workflow_path: Path to workflow file to execute
            file_name: Name of workflow for logging
            package_result: The packaging result containing parameter mappings
        """
        # Pass node for event updates if it's a SubflowNodeGroup
        subflow_node = node if isinstance(node, SubflowNodeGroup) else None
        my_subprocess_result = await self._execute_subprocess(workflow_path, file_name, node=subflow_node)
        parameter_output_values = self._extract_parameter_output_values(my_subprocess_result)
        self._apply_parameter_values_to_node(node, parameter_output_values, package_result)

    def _runs_isolated_execution_in_worker(self, execution_type: str) -> bool:
        """Whether an Isolated Execution run sends its nodes to the worker rather than starting a process."""
        if execution_type != ISOLATED_EXECUTION:
            return False
        return is_beta_enabled(ISOLATED_EXECUTION_IN_WORKER, self.engine.config_manager)

    def _runs_locally(self, execution_type: str) -> bool:
        """Whether a run goes through the local path: Local Execution, or Isolated Execution in the worker."""
        if execution_type == LOCAL_EXECUTION:
            return True
        return self._runs_isolated_execution_in_worker(execution_type)

    def _local_execution_scope(self, execution_type: str, owner_name: str) -> AbstractContextManager[None]:
        """The scope a local run executes in: for Isolated Execution, the one sending its nodes to the worker."""
        if execution_type == ISOLATED_EXECUTION:
            return isolated_execution_scope(owner_name)
        return nullcontext()

    async def _execute_private_workflow(self, node: BaseNode) -> None:
        """Execute node in private subprocess environment.

        Args:
            node: The node to execute
        """
        workflow_result = None
        try:
            result = await self._publish_local_workflow(node)
            if result is None:
                # Length of list is 0, no node names in group.
                return
            workflow_result = result.workflow_result
        except Exception as e:
            logger.exception(
                "Failed to publish local workflow for node '%s'. Node type: %s",
                node.name,
                node.__class__.__name__,
            )
            msg = f"Failed to publish workflow for node '{node.name}': {e}"
            raise RuntimeError(msg) from e

        try:
            await self._execute_and_apply_workflow(
                node=node,
                workflow_path=Path(workflow_result.file_path),
                file_name=result.file_name,
                package_result=result.package_result,
            )
        except RuntimeError:
            raise
        except Exception as e:
            logger.exception(
                "Subprocess execution failed for node '%s'. Node type: %s",
                node.name,
                node.__class__.__name__,
            )
            msg = f"Failed to execute node '{node.name}' in local subprocess: {e}"
            raise RuntimeError(msg) from e
        finally:
            if workflow_result is not None:
                await self._delete_workflow(workflow_path=Path(workflow_result.file_path))

    async def _execute_library_workflow(self, node: BaseNode, execution_type: str) -> None:
        """Execute node via library handler.

        Args:
            node: The node to execute
            execution_type: Library name for execution
        """
        try:
            library = LibraryRegistry.get_library(name=execution_type)
        except KeyError:
            msg = f"Could not find library for execution environment {execution_type} for node {node.name}."
            raise RuntimeError(msg)  # noqa: B904

        library_name = library.get_library_data().name

        try:
            self.get_workflow_handler(library_name)
        except ValueError as e:
            msg = f"Failed to execute node '{node.name}' via library '{library_name}': {e}"
            raise RuntimeError(msg) from e

        workflow_result = None
        published_workflow_filename = None

        try:
            result = await self._publish_local_workflow(node, library=library)
            if result is None:
                # Length of list is 0, no node names in group.
                return
            workflow_result = result.workflow_result
        except Exception as e:
            logger.exception(
                "Failed to publish local workflow for node '%s' via library '%s'. Node type: %s",
                node.name,
                library_name,
                node.__class__.__name__,
            )
            msg = f"Failed to publish workflow for node '{node.name}' via library '{library_name}': {e}"
            raise RuntimeError(msg) from e

        try:
            published_workflow_filename = await self._publish_library_workflow(
                workflow_result, library_name, result.file_name, node=node
            )
        except Exception as e:
            logger.exception(
                "Failed to publish library workflow for node '%s' via library '%s'. Node type: %s",
                node.name,
                library_name,
                node.__class__.__name__,
            )
            msg = f"Failed to publish library workflow for node '{node.name}' via library '{library_name}': {e}"
            raise RuntimeError(msg) from e

        try:
            await self._execute_and_apply_workflow(
                node,
                published_workflow_filename,
                result.file_name,
                result.package_result,
            )
        except RuntimeError:
            raise
        except Exception as e:
            logger.exception(
                "Subprocess execution failed for node '%s' via library '%s'. Node type: %s",
                node.name,
                library_name,
                node.__class__.__name__,
            )
            msg = f"Failed to execute node '{node.name}' via library '{library_name}': {e}"
            raise RuntimeError(msg) from e
        finally:
            if workflow_result is not None:
                await self._delete_workflow(workflow_path=Path(workflow_result.file_path))
            if published_workflow_filename is not None:
                await self._delete_workflow(workflow_path=published_workflow_filename)

    async def _get_workflow_start_end_nodes(self, library: Library | None) -> PublishWorkflowStartEndNodes:
        library_name = "Griptape Nodes Library"
        start_node_type = "StartFlow"
        end_node_type = "EndFlow"

        if library is not None:
            # Attempt to get start and end nodes from the registered handler
            library_name = library.get_library_data().name
            registered_event_handler = self.get_workflow_handler(library_name)
            registered_event_data = registered_event_handler.event_data
            if registered_event_data is not None and isinstance(
                registered_event_data, PublishWorkflowRegisteredEventData
            ):
                return PublishWorkflowStartEndNodes(
                    start_flow_node_type=registered_event_data.start_flow_node_type,
                    start_flow_node_library_name=registered_event_data.start_flow_node_library_name,
                    end_flow_node_type=registered_event_data.end_flow_node_type,
                    end_flow_node_library_name=registered_event_data.end_flow_node_library_name,
                )

            start_nodes = library.get_nodes_by_base_type(StartNode)
            end_nodes = library.get_nodes_by_base_type(EndNode)
            if len(start_nodes) > 0 and len(end_nodes) > 0:
                start_node_type = start_nodes[0]
                end_node_type = end_nodes[0]
                library_name = library.get_library_data().name

        return PublishWorkflowStartEndNodes(
            start_flow_node_type=start_node_type,
            start_flow_node_library_name=library_name,
            end_flow_node_type=end_node_type,
            end_flow_node_library_name=library_name,
        )

    async def _publish_local_workflow(
        self, node: BaseNode, library: Library | None = None
    ) -> PublishLocalWorkflowResult | None:
        """Package and publish a workflow for subprocess execution.

        Returns:
            PublishLocalWorkflowResult containing workflow_result, file_name, and output_parameter_prefix
        """
        workflow = node._require_workflow()
        sanitized_node_name = node.name.replace(" ", "_")
        output_parameter_prefix = f"{sanitized_node_name}_packaged_node_"
        # We have to make our defaults strings because the PackageNodesAsSerializedFlowRequest doesn't accept None types.
        library_name = library.get_library_data().name if library is not None else "Griptape Nodes Library"
        workflow_start_end_nodes = await self._get_workflow_start_end_nodes(library)

        sanitized_library_name = library_name.replace(" ", "_")
        # If we are packaging a SubflowNodeGroup, that means that we are packaging multiple nodes together, so we have to get the list of nodes from the group node.
        # A single, non-group node has no entry port of its own to resolve: it is the only node in
        # the package, so there is nothing to point an explicit entry at.
        entry_control_node_name: str | None = None
        entry_control_parameter_name: str | None = None
        if isinstance(node, SubflowNodeGroup):
            node_names = list(node.get_all_nodes().keys())
            entry_control_node_name, entry_control_parameter_name = node.resolve_inner_entry_node()
        else:
            # Otherwise, it's a list of one node!
            node_names = [node.name]

        if len(node_names) == 0:
            return None

        # Pass node_group_name if we're packaging a SubflowNodeGroup
        node_group_name = node.name if isinstance(node, SubflowNodeGroup) else None

        request = PackageNodesAsSerializedFlowRequest(
            node_names=node_names,
            start_node_type=workflow_start_end_nodes.start_flow_node_type,
            end_node_type=workflow_start_end_nodes.end_flow_node_type,
            start_node_library_name=workflow_start_end_nodes.start_flow_node_library_name,
            end_node_library_name=workflow_start_end_nodes.end_flow_node_library_name,
            output_parameter_prefix=output_parameter_prefix,
            entry_control_node_name=entry_control_node_name,
            entry_control_parameter_name=entry_control_parameter_name,
            node_group_name=node_group_name,
        )
        package_result = workflow.handle_request(request)
        if not isinstance(package_result, PackageNodesAsSerializedFlowResultSuccess):
            msg = f"Failed to package node '{node.name}'. Error: {package_result.result_details}"
            raise RuntimeError(msg)  # noqa: TRY004

        file_name = f"{sanitized_node_name}_{sanitized_library_name}_packaged_flow"
        workflow_file_request = SaveWorkflowFileFromSerializedFlowRequest(
            file_name=file_name,
            serialized_flow_commands=package_result.serialized_flow_commands,
            workflow_shape=package_result.workflow_shape,
        )

        workflow_result = await workflow.ahandle_request(workflow_file_request)
        if not isinstance(workflow_result, SaveWorkflowFileFromSerializedFlowResultSuccess):
            msg = f"Failed to Save Workflow File from Serialized Flow for node '{node.name}'. Error: {workflow_result.result_details}"
            raise RuntimeError(msg)  # noqa: TRY004

        return PublishLocalWorkflowResult(
            workflow_result=workflow_result,
            file_name=file_name,
            output_parameter_prefix=output_parameter_prefix,
            package_result=package_result,
        )

    async def _publish_library_workflow(
        self,
        workflow_result: SaveWorkflowFileFromSerializedFlowResultSuccess,
        library_name: str,
        file_name: str,
        node: BaseNode | None = None,
    ) -> Path:
        # Define event callback if node is a SubflowNodeGroup for GUI updates
        on_event: Callable[[dict], None] | None = None
        if isinstance(node, SubflowNodeGroup):
            on_event = node.subflow_execution_component.handle_publishing_event

        subprocess_workflow_publisher = SubprocessWorkflowPublisher(on_event=on_event)
        published_filename = f"{Path(workflow_result.file_path).stem}_published"
        published_workflow_filename = self.engine.config_manager.workspace_path / (published_filename + ".py")

        async with subprocess_workflow_publisher:
            await subprocess_workflow_publisher.arun(
                workflow_name=file_name,
                workflow_path=workflow_result.file_path,
                publisher_name=library_name,
                published_workflow_file_name=published_filename,
            )

        if not await anyio.Path(published_workflow_filename).exists():
            msg = f"Published workflow file does not exist at path: {published_workflow_filename}"
            raise FileNotFoundError(msg)

        return published_workflow_filename

    async def _execute_subprocess(
        self,
        published_workflow_filename: Path,
        file_name: str,
        flow_input: dict[str, Any] | None = None,
        node: SubflowNodeGroup | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Execute the published workflow in a subprocess.

        Args:
            published_workflow_filename: Path to the workflow file to execute
            file_name: Name of the workflow for logging
            flow_input: Optional dictionary of parameter values to pass to the workflow's StartFlow node
            node: Optional SubflowNodeGroup to receive real-time event updates

        Returns:
            The subprocess execution output dictionary
        """
        from griptape_nodes.bootstrap.workflow_executors.subprocess_workflow_executor import (
            SubprocessWorkflowExecutor,
        )

        # Define event callback if node provided for GUI updates
        on_event: Callable[[dict], None] | None = None
        if node is not None:
            on_event = node.subflow_execution_component.handle_execution_event

        subprocess_executor = SubprocessWorkflowExecutor(
            workflow_path=str(published_workflow_filename),
            on_event=on_event,
        )
        async with subprocess_executor as executor:
            await executor.arun(
                flow_input=flow_input or {},
                storage_backend=await self._get_storage_backend(),
            )

        my_subprocess_result = subprocess_executor.output
        if my_subprocess_result is None:
            msg = f"Subprocess completed but returned no output for workflow '{file_name}'"
            raise ValueError(msg)
        return my_subprocess_result

    def _find_loop_entry_node(
        self, start_node: BaseIterativeStartNode, node_group_name: str | None, connections: Any
    ) -> EntryNodeParameter:
        """Find the entry control node and parameter for a loop body.

        Args:
            start_node: The loop start node
            node_group_name: Name of NodeGroup if loop body is a NodeGroup, None otherwise
            connections: Connections object from FlowManager

        Returns:
            Tuple of (entry_node_name, entry_parameter_name) or (None, None) if not found
        """
        entry_control_node_name = None
        entry_control_parameter_name = None
        exec_out_param_name = start_node.exec_out.name

        if start_node.name not in connections.outgoing_index:
            return EntryNodeParameter(None, None)

        exec_out_connections = connections.outgoing_index[start_node.name].get(exec_out_param_name, [])
        if not exec_out_connections:
            return EntryNodeParameter(None, None)

        first_conn_id = exec_out_connections[0]
        first_conn = connections.connections[first_conn_id]

        # If connecting to a NodeGroup, find the actual internal entry node
        if node_group_name is not None and first_conn.target_node.name == node_group_name:
            # The connection goes to a proxy parameter on the NodeGroup
            # Find the internal connection from that proxy parameter to the actual entry node
            proxy_param = first_conn.target_parameter
            if node_group_name in connections.outgoing_index:
                proxy_connections = connections.outgoing_index[node_group_name].get(proxy_param.name, [])
                if proxy_connections:
                    internal_conn_id = proxy_connections[0]
                    internal_conn = connections.connections[internal_conn_id]
                    if internal_conn.is_node_group_internal:
                        entry_control_node_name = internal_conn.target_node.name
                        entry_control_parameter_name = internal_conn.target_parameter.name
        else:
            # Direct connection to a regular node
            entry_control_node_name = first_conn.target_node.name
            entry_control_parameter_name = first_conn.target_parameter.name
            # If the connection is just to the End Node, then we don't have an entry control connection.
            if first_conn.target_node == start_node.end_node:
                return EntryNodeParameter(None, None)

        return EntryNodeParameter(entry_node=entry_control_node_name, entry_parameter=entry_control_parameter_name)

    def _collect_loop_body_nodes(
        self,
        start_node: BaseIterativeStartNode,
        end_node: BaseIterativeEndNode,
        nodes_in_control_flow: set[str],
        connections: Any,
    ) -> LoopBodyNodes:
        """Collect all nodes in the loop body, including data dependencies.

        Returns:
            LoopBodyNodes containing all_nodes, execution_type, and node_group_name
        """
        workflow = start_node._require_workflow()
        all_nodes: set[str] = set()
        visited_deps: set[str] = set()

        node_manager = self.engine.node_manager
        # Exclude the start node from packaging. And, we don't want their dependencies.
        nodes_in_control_flow.discard(start_node.name)
        for node_name in nodes_in_control_flow:
            # Add ALL nodes in control flow for removal from parent DAG
            all_nodes.add(node_name)
            node_obj = node_manager.get_node_by_name_in(workflow, node_name)
            deps = DagBuilder.collect_data_dependencies_for_node(
                node_obj, connections, nodes_in_control_flow, visited_deps
            )
            all_nodes.update(deps)
        # Discard the end node from packaging.
        all_nodes.discard(end_node.name)
        # Make sure the start node wasn't added in the dependencies.
        all_nodes.discard(start_node.name)

        # See if they're all in one NodeGroup
        execution_type = LOCAL_EXECUTION
        node_group_name = None
        if len(all_nodes) == 1:
            node_inside = all_nodes.pop()
            node_obj = node_manager.get_node_by_name_in(workflow, node_inside)
            if isinstance(node_obj, SubflowNodeGroup):
                execution_type = node_obj.get_parameter_value(node_obj.execution_environment.name)
                all_nodes.update(node_obj.get_all_nodes())
                node_group_name = node_obj.name
            else:
                all_nodes.add(node_inside)

        return LoopBodyNodes(all_nodes=all_nodes, execution_type=execution_type, node_group_name=node_group_name)

    async def _package_loop_body(
        self,
        start_node: BaseIterativeStartNode,
        end_node: BaseIterativeEndNode,
    ) -> tuple[PackageNodesAsSerializedFlowResultSuccess, str] | None:
        """Package the loop body (nodes between start and end) into a serialized flow.

        Args:
            start_node: The BaseIterativeStartNode marking the start of the loop
            end_node: The BaseIterativeEndNode marking the end of the loop
            execution_type: The execution environment type

        Returns:
            PackageNodesAsSerializedFlowResultSuccess if successful, None if empty loop body
        """
        workflow = start_node._require_workflow()
        connections = workflow.flows.connections

        # Data dependency collection skips RESOLVED nodes. A node fed by the start node's per-pass
        # outputs is still RESOLVED from the previous run, and must be packaged to re-evaluate per pass.
        connections.unresolve_future_nodes(start_node)

        # Collect all nodes in the forward control path from start to end
        nodes_in_control_flow = DagBuilder.collect_nodes_in_forward_control_path(start_node, end_node, connections)

        # Filter out nodes already in the current DAG and collect data dependencies
        loop_body_result = self._collect_loop_body_nodes(start_node, end_node, nodes_in_control_flow, connections)
        all_nodes = loop_body_result.all_nodes
        execution_type = loop_body_result.execution_type
        node_group_name = loop_body_result.node_group_name

        # Handle empty loop body (no nodes between start and end)
        if not all_nodes:
            await self._handle_empty_loop_body(start_node, end_node)
            return None
        # Find the first node in the loop body (where start_node.exec_out connects to)
        entry_node_parameter = self._find_loop_entry_node(start_node, node_group_name, connections)
        entry_control_node_name = entry_node_parameter.entry_node
        entry_control_parameter_name = entry_node_parameter.entry_parameter
        # Determine library and node types based on execution_type
        library = None
        if execution_type not in (LOCAL_EXECUTION, ISOLATED_EXECUTION):
            try:
                library = LibraryRegistry.get_library(name=execution_type)
            except KeyError:
                msg = f"Could not find library '{execution_type}' for loop execution"
                raise RuntimeError(msg)  # noqa: B904

            library_name = library.get_library_data().name
        workflow_start_end_nodes = await self._get_workflow_start_end_nodes(library)
        start_node_type = workflow_start_end_nodes.start_flow_node_type
        end_node_type = workflow_start_end_nodes.end_flow_node_type
        library_name = workflow_start_end_nodes.start_flow_node_library_name

        # Create the packaging request
        request = PackageNodesAsSerializedFlowRequest(
            node_names=list(all_nodes),
            start_node_type=start_node_type,
            end_node_type=end_node_type,
            start_node_library_name=library_name,
            end_node_library_name=library_name,
            entry_control_node_name=entry_control_node_name,
            entry_control_parameter_name=entry_control_parameter_name,
            output_parameter_prefix=f"{end_node.name.replace(' ', '_')}_loop_",
            node_group_name=node_group_name,
            # Neither loop node is packaged, so a wire straight from start to end (current_item into
            # new_item_to_add) has no packaged endpoint. Carried StartFlow -> EndFlow, it is set per
            # iteration and read back like a body node's output.
            passthrough_connections=self._passthrough_connections_between(
                connections, start_node, end_node, IterativeNodeParam.NEW_ITEM_TO_ADD.value
            ),
        )

        package_result = workflow.handle_request(request)
        if not isinstance(package_result, PackageNodesAsSerializedFlowResultSuccess):
            msg = f"Failed to package loop nodes for '{end_node.name}'. Error: {package_result.result_details}"
            raise TypeError(msg)

        logger.debug(
            "Successfully packaged %d nodes for loop execution from '%s' to '%s'",
            len(all_nodes),
            start_node.name,
            end_node.name,
        )

        # Mark all packaged nodes as RESOLVED to prevent them from executing in the outer flow.
        # This is critical for nested loops: when an inner loop's body is packaged, those nodes
        # exist in the outer flow but should not execute there - they only execute in the packaged iterations.
        node_manager = self.engine.node_manager
        for node_name in all_nodes:
            node = node_manager.get_node_by_name_in(workflow, node_name)
            if node:
                node.state = NodeResolutionState.RESOLVED

        # Remove packaged nodes from global queue since they will be copied into loop iterations.
        # end_node stays in the outer DAG and is where the real values land once copied back, so
        # any outside consumer of a packaged node waits on end_node instead of losing the edge.
        self._remove_packaged_nodes_from_queue(workflow, all_nodes, replacement_node_name=end_node.name)

        return package_result, execution_type

    async def _handle_empty_loop_body(
        self,
        start_node: BaseIterativeStartNode,
        end_node: BaseIterativeEndNode,
    ) -> None:
        """Handle empty loop body (no nodes between start and end).

        Args:
            start_node: The BaseIterativeStartNode
            end_node: The BaseIterativeEndNode
        """
        workflow = start_node._require_workflow()
        total_iterations = start_node._get_total_iterations()
        logger.debug(
            "No nodes found between '%s' and '%s'. Processing empty loop body.",
            start_node.name,
            end_node.name,
        )

        # Check if there are direct data connections from start to end
        list_connections_request = ListConnectionsForNodeRequest(node_name=start_node.name)
        list_connections_result = workflow.handle_request(list_connections_request)

        connected_source_param = None
        if isinstance(list_connections_result, ListConnectionsForNodeResultSuccess):
            for conn in list_connections_result.outgoing_connections:
                if conn.target_node_name == end_node.name and conn.target_parameter_name == "new_item_to_add":
                    connected_source_param = conn.source_parameter_name
                    break

        logger.debug(
            "Processing %d iterations for empty loop from '%s' to '%s' (connected param: %s)",
            total_iterations,
            start_node.name,
            end_node.name,
            connected_source_param,
        )

        # Process iterations to collect results from direct connections
        end_node._results_list = []
        if connected_source_param:
            for iteration_index in range(total_iterations):
                start_node._current_iteration_count = iteration_index

                # Get the value based on which parameter is connected
                if connected_source_param == "current_item":
                    value = start_node._get_current_item_value()
                elif connected_source_param == "index":
                    value = start_node.get_current_index()
                else:
                    start_node._get_current_item_value()
                    value = start_node.parameter_output_values.get(connected_source_param)

                if value is not None:
                    end_node._results_list.append(value)

        end_node._output_results_list()

    def _get_iteration_control_action(
        self,
        end_loop_node: BaseIterativeEndNode | BaseIterativeNodeGroup,
        end_node_mapping: PackagedNodeParameterMapping,
        node_name_mappings: dict[str, str],
    ) -> IterationControlAction:
        """Determine which control action was taken during an iteration.

        Checks whether control left the body through a node output connected to the loop end
        node's skip_iteration, break_loop, or loop_complete inputs. Works for both the legacy
        BaseIterativeEndNode path and the BaseIterativeNodeGroup path — both expose
        identically-named control inputs and the detection is purely connection/name based.

        Args:
            end_loop_node: The loop end node (BaseIterativeEndNode or BaseIterativeNodeGroup)
            end_node_mapping: Parameter mappings for the packaged End node
            node_name_mappings: Mapping from original to deserialized node names

        Returns:
            IterationControlAction indicating which control path was taken
        """
        workflow = end_loop_node._require_workflow()
        # Get incoming connections to the end_loop_node (the iterative group)
        list_connections_request = ListConnectionsForNodeRequest(node_name=end_loop_node.name)
        list_connections_result = workflow.handle_request(list_connections_request)
        if not isinstance(list_connections_result, ListConnectionsForNodeResultSuccess):
            logger.warning("Failed to list connections for node %s", end_loop_node.name)
            return IterationControlAction.ADD

        incoming_connections = list_connections_result.incoming_connections

        source_that_reached_end = self._get_control_source_that_reached_end(
            workflow, end_node_mapping, node_name_mappings
        )

        # Check each control parameter to see if one of its sources is the exit the body took.
        # Several body paths can converge on one input, so every source is checked, not just the
        # first wire drawn. Priority: BREAK > SKIP > LOOP_COMPLETE > default ADD
        break_sources = self._find_sources_for_control_param(
            workflow, incoming_connections, IterationControlParam.BREAK_LOOP
        )
        skip_sources = self._find_sources_for_control_param(
            workflow, incoming_connections, IterationControlParam.SKIP_ITERATION
        )
        loop_complete_sources = self._find_sources_for_control_param(
            workflow, incoming_connections, IterationControlParam.LOOP_COMPLETE
        )

        # Check if break was triggered
        if any(self._check_control_source_fired(source, source_that_reached_end) for source in break_sources):
            return IterationControlAction.BREAK

        # Check if skip was triggered
        if any(self._check_control_source_fired(source, source_that_reached_end) for source in skip_sources):
            return IterationControlAction.SKIP

        # Check if loop_complete was triggered
        if any(self._check_control_source_fired(source, source_that_reached_end) for source in loop_complete_sources):
            return IterationControlAction.ADD

        # If none of the control parameters were triggered, default to ADD
        # This preserves backward compatibility for workflows without explicit loop_complete connections
        return IterationControlAction.ADD

    def _get_control_source_that_reached_end(
        self,
        workflow: WorkflowRuntime,
        end_node_mapping: PackagedNodeParameterMapping,
        node_name_mappings: dict[str, str],
    ) -> OriginalNodeParameter | None:
        """Return the body node and control output that handed control to the packaged End node.

        The End node records the control input it was entered on, and the packager gives it one
        control input per body control output that leaves the group, so that input names exactly
        which exit the body took. A body node's own next control output cannot answer this: a
        node on a branch that was not taken can still run, pulled in to supply the End node's
        data, and it reports the output it would follow even though control never reached it.

        Args:
            workflow: The workflow the nodes are in.
            end_node_mapping: Parameter mappings for the packaged End node
            node_name_mappings: Mapping from original to deserialized node names

        Returns:
            The original node and control output that reached the End node, or None if control
            never reached it
        """
        end_node = self._get_packaged_end_node(workflow, end_node_mapping, node_name_mappings)
        if end_node is None:
            return None

        entry_parameter = end_node._entry_control_parameter
        if entry_parameter is None:
            return None

        return end_node_mapping.parameter_mappings.get(entry_parameter.name)

    def _forget_control_source_that_reached_end(
        self,
        workflow: WorkflowRuntime,
        end_node_mapping: PackagedNodeParameterMapping,
        node_name_mappings: dict[str, str],
    ) -> None:
        """Clear the packaged End node's recorded entry before a pass runs.

        Every pass reuses the same End node, and a pass whose control never reaches it leaves the
        previous pass's entry in place, which would read as this pass taking the same exit.
        """
        end_node = self._get_packaged_end_node(workflow, end_node_mapping, node_name_mappings)
        if end_node is None:
            return

        end_node.set_entry_control_parameter(None)

    def _get_packaged_end_node(
        self,
        workflow: WorkflowRuntime,
        end_node_mapping: PackagedNodeParameterMapping,
        node_name_mappings: dict[str, str],
    ) -> BaseNode | None:
        deserialized_end_node_name = node_name_mappings.get(end_node_mapping.node_name)
        if deserialized_end_node_name is None:
            logger.debug("No deserialized name for packaged End node '%s'", end_node_mapping.node_name)
            return None

        try:
            return self.engine.node_manager.get_node_by_name_in(workflow, deserialized_end_node_name)
        except ValueError:
            logger.debug("Packaged End node '%s' not found", deserialized_end_node_name)
            return None

    def _check_control_source_fired(
        self,
        source: tuple[str, str] | None,
        source_that_reached_end: OriginalNodeParameter | None,
    ) -> bool:
        """Check if control left the body through a given control output.

        Args:
            source: Tuple of (source_node_name, source_parameter_name) or None
            source_that_reached_end: The node and control output that reached the packaged End
                node, from _get_control_source_that_reached_end

        Returns:
            True if source is the control output that reached the End node
        """
        if source is None:
            return False

        if source_that_reached_end is None:
            return False

        return tuple(source_that_reached_end) == source

    async def _execute_loop_iterations_sequentially(  # noqa: PLR0912, PLR0915, C901
        self,
        package_result: PackageNodesAsSerializedFlowResultSuccess,
        total_iterations: int,
        parameter_values_per_iteration: dict[int, dict[str, Any]],
        end_loop_node: BaseIterativeEndNode | BaseIterativeNodeGroup,
        loop_node: BaseIterativeStartNode | BaseIterativeNodeGroup,
    ) -> tuple[dict[int, Any], list[int], dict[str, Any], int, bool, list[failure_trees.IterationFailure]]:
        """Execute loop iterations sequentially by running one flow instance N times.

        Args:
            package_result: The packaged flow with parameter mappings
            total_iterations: Number of iterations to run
            parameter_values_per_iteration: Dict mapping iteration_index -> parameter values
            end_loop_node: The End Loop Node to extract results for
            loop_node: The node the passes are recorded under, which holds the loop's items: the
                loop group, or a Start/End loop's Start node

        Returns:
            Tuple of:
            - iteration_results: Dict mapping iteration_index -> result value
            - successful_iterations: List of iteration indices that executed without error
            - last_iteration_values: Dict mapping parameter names -> values from last iteration
            - skipped_count: Number of iterations that were skipped via skip control signal
            - break_occurred: True if the loop exited early due to a break signal
            - iteration_failures: One IterationFailure per iteration that raised a subflow error
        """
        workflow = end_loop_node._require_workflow()
        # Deserialize the loop body once and reuse it for every iteration.
        # Everything from deserialization onward is inside the try so the finally deletes the
        # iteration flow on ALL exit paths (success, exception, cancellation), closing the window
        # where a raise after creation but before execution would leak the flow. deserialized_flows
        # is populated the instant the flow is created. (The flow is also tagged transient at
        # packaging time, so a mid-run save cannot bake it into the workflow regardless.)
        event_manager = self.engine.event_manager
        deserialized_flows: list[tuple[int, str, dict[str, str]]] = []
        self._silence_packaged_node_creation_broadcasts(package_result)
        try:
            with EventSuppressionContext(event_manager, LOOP_EVENTS_TO_SUPPRESS):
                deserialize_request = DeserializeFlowFromCommandsRequest(
                    serialized_flow_commands=package_result.serialized_flow_commands
                )
                deserialize_result = workflow.handle_request(deserialize_request)
                if not isinstance(deserialize_result, DeserializeFlowFromCommandsResultSuccess):
                    msg = f"Failed to deserialize flow for sequential loop. Error: {deserialize_result.result_details}"
                    raise TypeError(msg)

                flow_name = deserialize_result.flow_name
                node_name_mappings = deserialize_result.node_name_mappings
                # Track for cleanup as soon as the flow exists (iteration index 0 is a placeholder;
                # the single flow is reused across all iterations).
                deserialized_flows.append((0, flow_name, node_name_mappings))
                self._record_iteration_flow_owner(workflow, flow_name, end_loop_node.name)

            logger.debug("Successfully deserialized flow for sequential execution: %s", flow_name)
            # Get node mappings
            start_node_mapping = self.get_node_parameter_mappings(package_result, "start")
            start_node_name = start_node_mapping.node_name
            packaged_start_node_name = node_name_mappings.get(start_node_name)
            end_node_mapping = self.get_node_parameter_mappings(package_result, "end")

            iteration_results: dict[int, Any] = {}
            successful_iterations: list[int] = []
            iteration_failures: list[failure_trees.IterationFailure] = []
            skipped_count = 0
            break_occurred = False

            # Build reverse mapping: packaged_name → original_name for event translation
            reverse_node_mapping = {
                packaged_name: original_name for original_name, packaged_name in node_name_mappings.items()
            }
            loop_body_scope = self._loop_body_scope(package_result, node_name_mappings)

            if packaged_start_node_name is None:
                msg = f"Could not find deserialized Start node (original: '{start_node_name}') for sequential loop"
                raise TypeError(msg)

            pass_items = loop_node.get_pass_items()

            # Execute iterations one at a time
            for iteration_index in range(total_iterations):
                logger.debug(
                    "Starting sequential iteration %d/%d for loop ending at '%s'",
                    iteration_index,
                    total_iterations,
                    end_loop_node.name,
                )
                self._forget_control_source_that_reached_end(workflow, end_node_mapping, node_name_mappings)
                self._forget_inner_loop_passes(workflow, loop_body_scope)

                # Set input values for this iteration
                parameter_values = parameter_values_per_iteration[iteration_index]

                for startflow_param_name, value_to_set in parameter_values.items():
                    set_value_request = SetParameterValueRequest(
                        node_name=packaged_start_node_name,
                        parameter_name=startflow_param_name,
                        value=value_to_set,
                    )
                    set_value_result = await workflow.ahandle_request(set_value_request)
                    if not isinstance(set_value_result, SetParameterValueResultSuccess):
                        logger.warning(
                            "Failed to set parameter '%s' on Start node '%s' for iteration %d: %s",
                            startflow_param_name,
                            packaged_start_node_name,
                            iteration_index,
                            set_value_result.result_details,
                        )

                # Execute this iteration with event translation instead of suppression
                # This allows the UI to show the original nodes highlighting during loop execution
                logger.debug(
                    "Executing subflow for iteration %d - flow: '%s', start_node: '%s'",
                    iteration_index,
                    flow_name,
                    packaged_start_node_name,
                )
                loop_pass = LoopPass(
                    loop_node_name=loop_node.name,
                    index=iteration_index,
                    count=total_iterations,
                    item=self._pass_item(pass_items, iteration_index),
                )
                with (
                    self._recorded_loop_pass(workflow, flow_name, loop_body_scope, loop_pass) as iteration_pass,
                    EventTranslationContext(event_manager, reverse_node_mapping),
                    entered_loop_body_scope(loop_body_scope),
                    EventSuppressionContext(event_manager, LOOP_EVENTS_TO_SUPPRESS),
                ):
                    start_subflow_request = StartLocalSubflowRequest(
                        flow_name=flow_name,
                        start_node=packaged_start_node_name,
                    )
                    start_subflow_result = await workflow.ahandle_request(start_subflow_request)

                pass_succeeded = isinstance(start_subflow_result, StartLocalSubflowResultSuccess)
                if not pass_succeeded:
                    logger.warning(
                        "Sequential iteration %d failed for loop ending at '%s'. Will attempt to extract partial results. Error: %s",
                        iteration_index,
                        end_loop_node.name,
                        start_subflow_result.result_details,
                    )
                    # Don't immediately store None - try to extract results first in case there are partial results
                    # (e.g., nested loop that had some failures but still produced output)
                    iteration_failure_tree = failure_trees.failure_tree_from_subflow_result(
                        start_subflow_result, loop_body_scope.canvas_node_names
                    )
                    iteration_failure = failure_trees.IterationFailure(
                        iteration_index=iteration_index,
                        detail=failure_trees.iteration_failure_detail(
                            iteration_failure_tree, str(start_subflow_result.result_details)
                        ),
                        failure_tree=iteration_failure_tree,
                    )
                    iteration_failures.append(iteration_failure)
                    # A workflow nested too deeply is refused again on every remaining iteration,
                    # and each one re-runs the whole nested tree first, so the loop stops here and
                    # reports it. The warning below names the recursion limit, the only failure that ends a loop early.
                    if iteration_failure.failure_tree is not None and failure_trees.has_early_termination(
                        iteration_failure.failure_tree
                    ):
                        logger.warning(
                            "Stopping loop ending at '%s' after iteration %d: a workflow inside it is nested too deeply.",
                            end_loop_node.name,
                            iteration_index,
                        )
                        break
                else:
                    successful_iterations.append(iteration_index)

                # Check control action to handle skip/break for both group and legacy end nodes
                control_action = self._get_iteration_control_action(end_loop_node, end_node_mapping, node_name_mappings)

                if control_action == IterationControlAction.SKIP:
                    logger.debug(
                        "Skip detected at iteration %d/%d - skipping result collection",
                        iteration_index + 1,
                        total_iterations,
                    )
                    skipped_count += 1
                    continue

                # The pass delivered its result. The next pass reuses these copies, so keep them now.
                if pass_succeeded:
                    self._keep_pass_snapshot(workflow, end_loop_node.pass_snapshots, iteration_pass)

                if control_action == IterationControlAction.BREAK:
                    logger.debug(
                        "Break detected at iteration %d/%d - collecting result then stopping",
                        iteration_index + 1,
                        total_iterations,
                    )
                    # Extract result from this iteration before breaking
                    # (the work was done, so we should collect the result)
                    single_flow_ref = [(iteration_index, flow_name, node_name_mappings)]
                    single_iteration_results = self.get_parameter_values_from_iterations(
                        end_loop_node=end_loop_node,
                        deserialized_flows=single_flow_ref,
                        package_flow_result_success=package_result,
                    )
                    iteration_results.update(single_iteration_results)
                    break_occurred = True
                    break

                # control_action == ADD: fall through to extract result

                # Extract result from this iteration
                single_flow_ref = [(iteration_index, flow_name, node_name_mappings)]
                single_iteration_results = self.get_parameter_values_from_iterations(
                    end_loop_node=end_loop_node,
                    deserialized_flows=single_flow_ref,
                    package_flow_result_success=package_result,
                )
                iteration_results.update(single_iteration_results)

                logger.debug("Completed sequential iteration %d/%d", iteration_index + 1, total_iterations)

                if isinstance(end_loop_node, BaseIterativeEndNode) and end_loop_node.start_node is not None:
                    end_loop_node.start_node.advance_sequential_progress(iteration_index)
                    # Yield to the event loop so queued publish_update_to_parameter events
                    # are dispatched to the UI before the next iteration begins.
                    await asyncio.sleep(0)

            # Extract last iteration values from the last successful iteration
            last_successful_iteration = successful_iterations[-1] if successful_iterations else 0
            single_flow_ref = [(last_successful_iteration, flow_name, node_name_mappings)]
            last_iteration_values = self.get_last_iteration_values_for_packaged_nodes(
                workflow,
                deserialized_flows=single_flow_ref,
                package_result=package_result,
                total_iterations=len(successful_iterations),
            )

            return (
                iteration_results,
                successful_iterations,
                last_iteration_values,
                skipped_count,
                break_occurred,
                iteration_failures,
            )

        finally:
            # Cleanup - delete the iteration flow on ALL exit paths (success, exception, cancel).
            await self._delete_iteration_flows(workflow, deserialized_flows, event_manager)

    async def _handle_sequential_loop_execution(  # noqa: C901
        self, start_node: BaseIterativeStartNode, end_node: BaseIterativeEndNode
    ) -> None:
        """Handle sequential loop execution by running iterations one at a time.

        Args:
            start_node: The BaseIterativeStartNode marking the start of the loop
            end_node: The BaseIterativeEndNode marking the end of the loop
        """
        workflow = start_node._require_workflow()
        total_iterations = start_node._get_total_iterations()
        logger.debug(
            "Executing loop sequentially from '%s' to '%s' for %d iterations",
            start_node.name,
            end_node.name,
            total_iterations,
        )

        # Initialize here (not just in aprocess/exec_in) because the sequential executor
        # drives the loop body itself rather than going through the normal start-node signal path.
        start_node._progress_bar.initialize(total_iterations)
        await asyncio.sleep(0)

        # Package the loop body (nodes between start and end)
        package_result_and_execution = await self._package_loop_body(start_node, end_node)

        # Handle empty loop body (no nodes between start and end)
        if package_result_and_execution is None:
            logger.debug("Empty loop body - results already set by _package_loop_body")
            return
        package_result, execution_type = package_result_and_execution

        # Get parameter values per iteration
        parameter_values_per_iteration = self.get_parameter_values_per_iteration(start_node, package_result)

        # Get resolved upstream values (constant across all iterations)
        # Reuse the packaged_node_names from package_result instead of recalculating
        resolved_upstream_values = self.get_resolved_upstream_values(
            workflow, packaged_node_names=package_result.packaged_node_names, package_result=package_result
        )

        # Merge upstream values into each iteration (only if parameter doesn't already exist)
        if resolved_upstream_values:
            for iteration_index in parameter_values_per_iteration:
                for param_name, param_value in resolved_upstream_values.items():
                    if param_name not in parameter_values_per_iteration[iteration_index]:
                        parameter_values_per_iteration[iteration_index][param_name] = param_value

        # Execute iterations sequentially based on execution environment
        break_occurred = False
        iteration_failures: list[failure_trees.IterationFailure] = []
        if self._runs_locally(execution_type):
            with self._local_execution_scope(execution_type, end_node.name):
                (
                    iteration_results,
                    successful_iterations,
                    last_iteration_values,
                    _skipped_count,
                    break_occurred,
                    iteration_failures,
                ) = await self._execute_loop_iterations_sequentially(
                    package_result=package_result,
                    total_iterations=total_iterations,
                    parameter_values_per_iteration=parameter_values_per_iteration,
                    end_loop_node=end_node,
                    loop_node=start_node,
                )
        elif execution_type == ISOLATED_EXECUTION:
            (
                iteration_results,
                successful_iterations,
                last_iteration_values,
            ) = await self._execute_loop_iterations_sequentially_private(
                package_result=package_result,
                total_iterations=total_iterations,
                parameter_values_per_iteration=parameter_values_per_iteration,
                end_loop_node=end_node,
            )
        else:
            # Cloud publisher execution (Deadline Cloud, etc.)
            (
                iteration_results,
                successful_iterations,
                last_iteration_values,
            ) = await self._execute_loop_iterations_sequentially_via_publisher(
                package_result=package_result,
                total_iterations=total_iterations,
                parameter_values_per_iteration=parameter_values_per_iteration,
                end_loop_node=end_node,
                execution_type=execution_type,
            )
        # A break legitimately stops the loop early — not a failure.
        if break_occurred:
            logger.debug(
                "Loop '%s' broke early at %d of %d iterations (break signal)",
                end_node.name,
                len(successful_iterations),
                total_iterations,
            )
        # Only the local sequential path reports per-iteration failures; private and cloud loops
        # leave this empty and fall through to the short-count branch below.
        elif iteration_failures:
            loop_failure = failure_trees.loop_failure_from_iterations(
                end_node.name,
                total_iterations,
                iteration_failures,
                failure_trees.iterations_run_before_early_termination(iteration_failures),
            )
            raise FailureTreeError(loop_failure, failure_trees.render_loop_message(loop_failure))
        elif len(successful_iterations) < total_iterations:
            logger.debug(
                "Loop execution stopped early at %d of %d iterations",
                len(successful_iterations),
                total_iterations,
            )

        # Build results list in iteration order
        end_node._results_list = []
        for iteration_index in sorted(iteration_results.keys()):
            value = iteration_results[iteration_index]
            end_node._results_list.append(value)

        logger.debug(
            "Loop '%s': Built results list with %d items from sequential iterations",
            end_node.name,
            len(end_node._results_list),
        )

        # Output final results to the results parameter
        end_node._output_results_list()
        logger.debug("Loop '%s': Outputted final results list", end_node.name)

        # Apply last iteration values to the original packaged nodes
        self._apply_last_iteration_to_packaged_nodes(
            workflow,
            last_iteration_values=last_iteration_values,
            package_result=package_result,
        )
        logger.debug("Loop '%s': Applied last iteration values to packaged nodes", end_node.name)

        logger.debug(
            "Completed sequential loop execution from '%s' to '%s' with %d results",
            start_node.name,
            end_node.name,
            len(iteration_results),
        )

    def _get_merged_parameter_values_for_iterations(
        self, start_node: BaseIterativeStartNode, package_result: PackageNodesAsSerializedFlowResultSuccess
    ) -> dict[int, dict[str, Any]]:
        """Get parameter values for each iteration with resolved upstream values merged in.

        Args:
            start_node: The start node for the loop
            package_result: The packaged flow result containing parameter mappings

        Returns:
            Dict mapping iteration_index -> {parameter_name: value}
        """
        workflow = start_node._require_workflow()
        # Get parameter values from start node (vary per iteration)
        parameter_values_per_iteration = self.get_parameter_values_per_iteration(start_node, package_result)

        # Get resolved upstream values (constant across all iterations)
        resolved_upstream_values = self.get_resolved_upstream_values(
            workflow, packaged_node_names=package_result.packaged_node_names, package_result=package_result
        )

        # Merge upstream values into each iteration (only if parameter doesn't already exist)
        if resolved_upstream_values:
            for iteration_index in parameter_values_per_iteration:
                for param_name, param_value in resolved_upstream_values.items():
                    if param_name not in parameter_values_per_iteration[iteration_index]:
                        parameter_values_per_iteration[iteration_index][param_name] = param_value
            logger.debug(
                "Added %d resolved upstream values to %d iterations",
                len(resolved_upstream_values),
                len(parameter_values_per_iteration),
            )

        return parameter_values_per_iteration

    async def handle_loop_execution(self, node: BaseIterativeEndNode) -> None:
        """Handle execution of a loop by packaging nodes from start to end and running them.

        Args:
            node: The BaseIterativeEndNode marking the end of the loop
            execution_type: The execution environment type
        """
        workflow = node._require_workflow()
        # Before any return, so an empty run doesn't show the previous run's passes.
        node.pass_snapshots.start_run()
        # Validate start node exists
        if node.start_node is None:
            msg = f"BaseIterativeEndNode '{node.name}' has no start_node reference"
            raise ValueError(msg)

        start_node = node.start_node

        # Initialize iteration data to determine total iterations
        start_node._initialize_iteration_data()

        total_iterations = start_node._get_total_iterations()
        if total_iterations == 0:
            logger.debug("No iterations for empty loop from '%s' to '%s'", start_node.name, node.name)
            return

        # Check if we should run in order (default is in order / True)
        run_in_order = start_node.get_parameter_value("run_in_order")
        if run_in_order:
            # Sequential execution - run iterations one at a time in the main execution flow
            await self._handle_sequential_loop_execution(start_node, node)
            return

        # Parallel execution - package and run all iterations concurrently
        # Package the loop body (nodes between start and end)
        package_result_and_execution_type = await self._package_loop_body(start_node, node)

        # Handle empty loop body (no nodes between start and end)
        if package_result_and_execution_type is None:
            logger.debug("Empty loop body - results already set by _package_loop_body")
            return
        package_result, execution_type = package_result_and_execution_type
        # Get parameter values for each iteration
        parameter_values_to_set_before_run = self._get_merged_parameter_values_for_iterations(
            start_node, package_result
        )

        # Step 5: Execute all iterations based on execution environment
        if self._runs_locally(execution_type):
            with self._local_execution_scope(execution_type, node.name):
                (
                    iteration_results,
                    successful_iterations,
                    last_iteration_values,
                ) = await self._execute_loop_iterations_locally(
                    package_result=package_result,
                    total_iterations=total_iterations,
                    parameter_values_per_iteration=parameter_values_to_set_before_run,
                    end_loop_node=node,
                    loop_node=start_node,
                )
        elif execution_type == ISOLATED_EXECUTION:
            (
                iteration_results,
                successful_iterations,
                last_iteration_values,
            ) = await self._execute_loop_iterations_privately(
                package_result=package_result,
                total_iterations=total_iterations,
                parameter_values_per_iteration=parameter_values_to_set_before_run,
                end_loop_node=node,
            )
        else:
            # Cloud publisher execution (Deadline Cloud, etc.)
            (
                iteration_results,
                successful_iterations,
                last_iteration_values,
            ) = await self._execute_loop_iterations_via_publisher(
                package_result=package_result,
                total_iterations=total_iterations,
                parameter_values_per_iteration=parameter_values_to_set_before_run,
                end_loop_node=node,
                execution_type=execution_type,
            )

        if len(successful_iterations) != total_iterations:
            failed_count = total_iterations - len(successful_iterations)
            logger.warning(
                "Loop execution: %d of %d iterations failed. Results will contain None for failed iterations.",
                failed_count,
                total_iterations,
            )

        logger.debug(
            "Completed execution of %d iterations for loop '%s' (%d successful, %d failed)",
            total_iterations,
            start_node.name,
            len(successful_iterations),
            total_iterations - len(successful_iterations),
        )

        # Step 6: Build results list in iteration order. Failed iterations were recorded as None by
        # the execution path; a skipped iteration, or one with nothing wired to new_item_to_add, adds nothing.
        node._results_list = []
        for iteration_index in sorted(iteration_results.keys()):
            node._results_list.append(iteration_results[iteration_index])

        # Step 7: Output final results to the results parameter
        node._output_results_list()

        # Step 8: Apply last iteration values to the original packaged nodes in main flow
        self._apply_last_iteration_to_packaged_nodes(
            workflow,
            last_iteration_values=last_iteration_values,
            package_result=package_result,
        )

        logger.debug(
            "Successfully aggregated %d results for loop '%s' to '%s'",
            len(iteration_results),
            start_node.name,
            node.name,
        )

    async def handle_while_group_execution(self, node: BaseWhileNodeGroup) -> None:
        """Handle execution of a while-loop node group by running its child nodes in a loop.

        This method:
        1. Packages the child nodes into a serialized flow
        2. Deserializes and executes the flow
        3. Checks which control input was triggered (done vs continue_loop)
        4. If continue_loop and iterations remain, re-executes the flow
        5. Propagates final results when done

        Args:
            node: The BaseWhileNodeGroup to execute
        """
        workflow = node._require_workflow()
        # Before any return, so an empty run doesn't show the previous run's passes.
        node.pass_snapshots.start_run()
        node._initialize_loop_data()
        max_iterations = node._get_max_iterations()

        # Get execution environment
        execution_type = node.get_parameter_value(node.execution_environment.name)

        if execution_type != LOCAL_EXECUTION:
            node.subflow_execution_component.clear_execution_state()

        # Package the group body (child nodes)
        package_result = await self._package_subflow_group_body(node, "while_group")

        if package_result is None:
            logger.debug("Empty while group '%s' - no child nodes to execute", node.name)
            node._on_complete(condition_met=True, iterations=0)
            return

        # Get resolved upstream values (constant across all iterations)
        resolved_upstream_values = self.get_resolved_upstream_values(
            workflow, packaged_node_names=package_result.packaged_node_names, package_result=package_result
        )

        # Find StartFlow parameter(s) that correspond to iteration
        start_node_mapping = self.get_node_parameter_mappings(package_result, "start")
        iteration_startflow_params = self._get_while_iteration_param_mappings(
            node, start_node_mapping.parameter_mappings
        )
        end_node_mapping = self.get_node_parameter_mappings(package_result, "end")

        # Deserialize the flow once for sequential re-execution
        flow_name, node_name_mappings, packaged_start_node_name = self._deserialize_while_flow(
            workflow, package_result, start_node_mapping.node_name, node.name
        )

        # Build reverse mapping for event translation
        reverse_node_mapping = {
            packaged_name: original_name for original_name, packaged_name in node_name_mappings.items()
        }

        condition_met = False
        last_iteration_values: dict[str, Any] = {}
        total_iterations = max_iterations + 1  # first iteration + re-iterations
        event_manager = self.engine.event_manager

        try:
            condition_met = await self._run_while_loop_iterations(
                node=node,
                flow_name=flow_name,
                node_name_mappings=node_name_mappings,
                end_node_mapping=end_node_mapping,
                packaged_start_node_name=packaged_start_node_name,
                resolved_upstream_values=resolved_upstream_values,
                iteration_startflow_params=iteration_startflow_params,
                reverse_node_mapping=reverse_node_mapping,
                loop_body_scope=self._loop_body_scope(package_result, node_name_mappings),
                event_manager=event_manager,
                max_iterations=max_iterations,
                total_iterations=total_iterations,
            )

            # Extract final values from the deserialized flow
            deserialized_flows = [(0, flow_name, node_name_mappings)]
            last_iteration_values = self.get_last_iteration_values_for_packaged_nodes(
                workflow,
                deserialized_flows=deserialized_flows,
                package_result=package_result,
                total_iterations=1,
            )

        finally:
            # Clean up the deserialized flow
            with EventSuppressionContext(event_manager, LOOP_EVENTS_TO_SUPPRESS):
                delete_request = DeleteFlowRequest(flow_name=flow_name)
                delete_result = workflow.handle_request(delete_request)
                if isinstance(delete_result, DeleteFlowResultFailure):
                    logger.warning("Failed to clean up while group flow '%s': %s", flow_name, delete_result)

        # Notify subclass and set base outputs
        total_iterations_executed = node._current_iteration + 1
        node._on_complete(condition_met=condition_met, iterations=total_iterations_executed)

        # Apply last iteration values to the original child nodes
        self._apply_last_iteration_to_packaged_nodes(
            workflow,
            last_iteration_values=last_iteration_values,
            package_result=package_result,
        )

        # Propagate output values from child nodes through proxy parameters
        node._propagate_output_values_from_internal_nodes()

        logger.debug(
            "While group '%s': completed after %d iteration(s), condition_met=%s",
            node.name,
            node._current_iteration + 1,
            condition_met,
        )

    def _deserialize_while_flow(
        self,
        workflow: WorkflowRuntime,
        package_result: PackageNodesAsSerializedFlowResultSuccess,
        start_node_name: str,
        loop_node_name: str,
    ) -> tuple[str, dict[str, str], str]:
        """Deserialize a packaged while-loop flow and return execution context.

        Args:
            workflow: The workflow the nodes are in.
            package_result: The packaged flow result
            start_node_name: Original name of the start node
            loop_node_name: Name of the while group node that runs the flow

        Returns:
            Tuple of (flow_name, node_name_mappings, packaged_start_node_name)
        """
        event_manager = self.engine.event_manager
        self._silence_packaged_node_creation_broadcasts(package_result)
        with EventSuppressionContext(event_manager, LOOP_EVENTS_TO_SUPPRESS):
            deserialize_request = DeserializeFlowFromCommandsRequest(
                serialized_flow_commands=package_result.serialized_flow_commands
            )
            deserialize_result = workflow.handle_request(deserialize_request)
            if not isinstance(deserialize_result, DeserializeFlowFromCommandsResultSuccess):
                msg = f"Failed to deserialize flow for while group. Error: {deserialize_result.result_details}"
                raise TypeError(msg)

            flow_name = deserialize_result.flow_name
            node_name_mappings = deserialize_result.node_name_mappings
            self._record_iteration_flow_owner(workflow, flow_name, loop_node_name)

        packaged_start_node_name = node_name_mappings.get(start_node_name)
        if packaged_start_node_name is None:
            msg = f"Could not find deserialized Start node (original: '{start_node_name}') for while group"
            raise TypeError(msg)

        return flow_name, node_name_mappings, packaged_start_node_name

    def _record_iteration_flow_owner(
        self, workflow: WorkflowRuntime, iteration_flow_name: str, loop_node_name: str
    ) -> None:
        """Note which flow holds the loop that runs an iteration flow, for the recursion-depth count."""
        owner_flow_name = workflow.nodes.parent_flow_name(loop_node_name)
        self.engine.flow_manager.record_iteration_flow_owner(workflow, iteration_flow_name, owner_flow_name)

    async def _run_while_loop_iterations(  # noqa: PLR0913
        self,
        *,
        node: BaseWhileNodeGroup,
        flow_name: str,
        node_name_mappings: dict[str, str],
        end_node_mapping: PackagedNodeParameterMapping,
        packaged_start_node_name: str,
        resolved_upstream_values: dict[str, Any],
        iteration_startflow_params: list[str],
        reverse_node_mapping: dict[str, str],
        loop_body_scope: LoopBodyScope,
        event_manager: Any,
        max_iterations: int,
        total_iterations: int,
    ) -> bool:
        """Execute while-loop iterations until the done condition is met or iterations are exhausted.

        Returns:
            True if the loop's done condition was met, False otherwise
        """
        workflow = node._require_workflow()
        for iteration in range(total_iterations):
            node._current_iteration = iteration
            logger.debug(
                "While group '%s': starting iteration %d/%d",
                node.name,
                iteration + 1,
                total_iterations,
            )

            if iteration > 0:
                node._before_loop_iteration(iteration, flow_name)

            self._forget_control_source_that_reached_end(workflow, end_node_mapping, node_name_mappings)
            self._forget_inner_loop_passes(workflow, loop_body_scope)

            await self._set_while_iteration_parameters(
                workflow,
                packaged_start_node_name=packaged_start_node_name,
                resolved_upstream_values=resolved_upstream_values,
                iteration_startflow_params=iteration_startflow_params,
                iteration=iteration,
            )

            # Execute the subflow
            # A While loop doesn't know how many passes it will run, and its passes have no item.
            loop_pass = LoopPass(loop_node_name=node.name, index=iteration, count=None, item=None)
            with (
                self._recorded_loop_pass(workflow, flow_name, loop_body_scope, loop_pass) as iteration_pass,
                EventTranslationContext(event_manager, reverse_node_mapping),
                entered_loop_body_scope(loop_body_scope),
                EventSuppressionContext(event_manager, LOOP_EVENTS_TO_SUPPRESS),
            ):
                start_subflow_request = StartLocalSubflowRequest(
                    flow_name=flow_name,
                    start_node=packaged_start_node_name,
                )
                start_subflow_result = await workflow.ahandle_request(start_subflow_request)
                execution_failed = isinstance(start_subflow_result, StartLocalSubflowResultFailure)
                # A failed pass is retried or ends the loop; only a pass that ran through is kept.
                if not execution_failed:
                    self._keep_pass_snapshot(workflow, node.pass_snapshots, iteration_pass)

            if execution_failed:
                self._raise_if_while_iteration_ended_early(
                    node, iteration, start_subflow_result, loop_body_scope.canvas_node_names
                )
                logger.warning(
                    "While group '%s' iteration %d execution error: %s",
                    node.name,
                    iteration + 1,
                    start_subflow_result.result_details,
                )

            result = self._evaluate_while_iteration_result(
                node=node,
                execution_failed=execution_failed,
                node_name_mappings=node_name_mappings,
                end_node_mapping=end_node_mapping,
                iteration=iteration,
                max_iterations=max_iterations,
            )

            if result is not None:
                return result

        return False

    def _raise_if_while_iteration_ended_early(
        self,
        node: BaseWhileNodeGroup,
        iteration: int,
        start_subflow_result: Any,
        canvas_node_names: Mapping[str, str],
    ) -> None:
        """Stop the while group when a failed iteration would fail the same way on every retry.

        Retrying would be refused again after re-running the whole nested tree. Recursion is currently
        the only failure that ends a loop early.
        """
        failure_tree = failure_trees.failure_tree_from_subflow_result(start_subflow_result, canvas_node_names)
        # Most failed iterations are left to the while group, which tries again; only one that would fail the same way
        # every time stops it here.
        if failure_tree is None or not failure_trees.has_early_termination(failure_tree):
            return
        iteration_failure = failure_trees.IterationFailure(
            iteration_index=iteration,
            detail=failure_trees.iteration_failure_detail(failure_tree, str(start_subflow_result.result_details)),
            failure_tree=failure_tree,
        )
        loop_failure = failure_trees.loop_failure_from_while_iteration(node.name, iteration + 1, iteration_failure)
        raise FailureTreeError(loop_failure, failure_trees.render_loop_message(loop_failure))

    async def _set_while_iteration_parameters(
        self,
        workflow: WorkflowRuntime,
        *,
        packaged_start_node_name: str,
        resolved_upstream_values: dict[str, Any],
        iteration_startflow_params: list[str],
        iteration: int,
    ) -> None:
        """Set parameter values on the StartFlow node for a while-loop iteration."""
        parameter_values: dict[str, Any] = {}
        if resolved_upstream_values:
            parameter_values.update(resolved_upstream_values)
        for startflow_param in iteration_startflow_params:
            parameter_values[startflow_param] = iteration

        for startflow_param_name, value_to_set in parameter_values.items():
            set_value_request = SetParameterValueRequest(
                node_name=packaged_start_node_name,
                parameter_name=startflow_param_name,
                value=value_to_set,
            )
            set_value_result = await workflow.ahandle_request(set_value_request)
            if not isinstance(set_value_result, SetParameterValueResultSuccess):
                logger.warning(
                    "Failed to set parameter '%s' on Start node '%s' for iteration %d: %s",
                    startflow_param_name,
                    packaged_start_node_name,
                    iteration,
                    set_value_result.result_details,
                )

    def _evaluate_while_iteration_result(  # noqa: PLR0913
        self,
        *,
        node: BaseWhileNodeGroup,
        execution_failed: bool,
        node_name_mappings: dict[str, str],
        end_node_mapping: PackagedNodeParameterMapping,
        iteration: int,
        max_iterations: int,
    ) -> bool | None:
        """Evaluate the result of a single while-loop iteration.

        Returns:
            True if done condition met, False if iterations exhausted, None if should continue looping
        """
        total_iterations = max_iterations + 1
        iterations_remaining = iteration < max_iterations

        # If the execution itself errored, treat as continue (retry) regardless of control signals
        if execution_failed:
            if iterations_remaining:
                logger.debug(
                    "While group '%s': execution error on iteration %d/%d, will continue",
                    node.name,
                    iteration + 1,
                    total_iterations,
                )
                return None
            logger.debug(
                "While group '%s': execution error on iteration %d/%d, no iterations remaining",
                node.name,
                iteration + 1,
                total_iterations,
            )
            return False

        # Check which control input was triggered
        loop_action = self._get_while_control_action(node, end_node_mapping, node_name_mappings)

        if loop_action == WhileControlParam.DONE:
            logger.debug("While group '%s': done on iteration %d/%d", node.name, iteration + 1, total_iterations)
            return True

        if loop_action == WhileControlParam.CONTINUE:
            if iterations_remaining:
                logger.debug(
                    "While group '%s': continuing on iteration %d/%d",
                    node.name,
                    iteration + 1,
                    total_iterations,
                )
                return None
            logger.debug(
                "While group '%s': continue requested on iteration %d/%d, no iterations remaining",
                node.name,
                iteration + 1,
                total_iterations,
            )
            return False

        # Neither done nor continue was triggered and execution didn't error - treat as done
        logger.debug(
            "While group '%s': completed without control signal on iteration %d, treating as done",
            node.name,
            iteration + 1,
        )
        return True

    def _resolve_outgoing_target_through_proxy(
        self,
        workflow: WorkflowRuntime,
        target_node_name: str,
        target_param_name: str,
    ) -> tuple[str, str]:
        """Resolve a connection target through SubflowNodeGroup proxy parameters.

        If the target is a SubflowNodeGroup, follows the internal outgoing connection
        to find the actual destination node and parameter.

        Args:
            workflow: The workflow the nodes are in.
            target_node_name: Name of the direct target node
            target_param_name: Name of the direct target parameter

        Returns:
            Tuple of (resolved_node_name, resolved_param_name)
        """
        node_manager = self.engine.node_manager
        try:
            target_node = node_manager.get_node_by_name_in(workflow, target_node_name)
        except ValueError:
            return (target_node_name, target_param_name)

        if not isinstance(target_node, SubflowNodeGroup):
            return (target_node_name, target_param_name)

        connections = workflow.flows.connections
        proxy_param = target_node.get_parameter_by_name(target_param_name)
        if proxy_param:
            internal_connections = connections.get_all_outgoing_connections(target_node)
            for internal_conn in internal_connections:
                if internal_conn.source_parameter.name == target_param_name and internal_conn.is_node_group_internal:
                    return (internal_conn.target_node.name, internal_conn.target_parameter.name)

        return (target_node_name, target_param_name)

    def _get_while_iteration_param_mappings(
        self,
        node: BaseWhileNodeGroup,
        start_node_param_mappings: dict,
    ) -> list[str]:
        """Find StartFlow parameter names that correspond to the while group's iteration output.

        Traces outgoing connections from the while group's iteration parameter
        to internal nodes, then maps those targets to their StartFlow parameter names.

        Args:
            node: The while group node
            start_node_param_mappings: Mappings from StartFlow param names to original node/param

        Returns:
            List of StartFlow parameter names that should receive the iteration value
        """
        workflow = node._require_workflow()
        iteration_params: list[str] = []

        list_connections_request = ListConnectionsForNodeRequest(node_name=node.name)
        list_connections_result = workflow.handle_request(list_connections_request)
        if not isinstance(list_connections_result, ListConnectionsForNodeResultSuccess):
            logger.warning("Failed to list connections for while group node %s", node.name)
            return iteration_params

        for conn in list_connections_result.outgoing_connections:
            if conn.source_parameter_name != "iteration":
                continue

            target_node_name, target_param_name = self._resolve_outgoing_target_through_proxy(
                workflow, conn.target_node_name, conn.target_parameter_name
            )

            # Find the corresponding StartFlow parameter
            for startflow_param_name, original_node_param in start_node_param_mappings.items():
                if (
                    original_node_param.node_name == target_node_name
                    and original_node_param.parameter_name == target_param_name
                ):
                    iteration_params.append(startflow_param_name)
                    break

        return iteration_params

    def _get_while_control_action(
        self,
        while_node: BaseWhileNodeGroup,
        end_node_mapping: PackagedNodeParameterMapping,
        node_name_mappings: dict[str, str],
    ) -> WhileControlParam | None:
        """Determine which control action was taken during while group execution.

        Checks whether control left the body through a node output connected to the 'done' or
        'continue_loop' control inputs on the while group. Multiple nodes may connect to the
        same control input, so all sources are checked.

        Args:
            while_node: The BaseWhileNodeGroup being executed
            end_node_mapping: Parameter mappings for the packaged End node
            node_name_mappings: Mapping from original to deserialized node names

        Returns:
            WhileControlParam.DONE, WhileControlParam.CONTINUE, or None
        """
        workflow = while_node._require_workflow()
        list_connections_request = ListConnectionsForNodeRequest(node_name=while_node.name)
        list_connections_result = workflow.handle_request(list_connections_request)
        if not isinstance(list_connections_result, ListConnectionsForNodeResultSuccess):
            logger.warning("Failed to list connections for while group node %s", while_node.name)
            return None

        incoming_connections = list_connections_result.incoming_connections

        # Collect all sources for both control params
        done_sources = self._find_sources_for_control_param(workflow, incoming_connections, WhileControlParam.DONE)
        continue_sources = self._find_sources_for_control_param(
            workflow, incoming_connections, WhileControlParam.CONTINUE
        )

        source_that_reached_end = self._get_control_source_that_reached_end(
            workflow, end_node_mapping, node_name_mappings
        )

        # Check if any done source fired
        done_fired = any(self._check_control_source_fired(source, source_that_reached_end) for source in done_sources)
        # Check if any continue source fired
        continue_fired = any(
            self._check_control_source_fired(source, source_that_reached_end) for source in continue_sources
        )

        logger.debug(
            "While group '%s': done_fired=%s (sources=%s), continue_fired=%s (sources=%s)",
            while_node.name,
            done_fired,
            done_sources,
            continue_fired,
            continue_sources,
        )

        # If both fired (shouldn't normally happen), continue takes priority to be safe
        if continue_fired:
            return WhileControlParam.CONTINUE
        if done_fired:
            return WhileControlParam.DONE

        return None

    def _find_sources_for_control_param(
        self,
        workflow: WorkflowRuntime,
        incoming_connections: list,
        control_param_name: str,
    ) -> list[tuple[str, str]]:
        """Find all source nodes and parameters that connect to a control parameter.

        Returns all matching sources, in the order their connections were made. Several body
        nodes can connect to the same control input, so callers check every source rather than
        trusting the first.

        Args:
            workflow: The workflow the nodes are in.
            incoming_connections: List of incoming connections to the group
            control_param_name: Name of the control parameter to find

        Returns:
            List of (source_node_name, source_parameter_name) tuples
        """
        connections = workflow.flows.connections
        sources: list[tuple[str, str]] = []

        for conn in incoming_connections:
            if conn.target_parameter_name != control_param_name:
                continue

            source_node_name = conn.source_node_name
            source_param_name = conn.source_parameter_name

            # If source is a SubflowNodeGroup, follow the internal connection to get the actual source
            node_manager = self.engine.node_manager
            try:
                source_node = node_manager.get_node_by_name_in(workflow, source_node_name)
            except ValueError:
                continue

            if isinstance(source_node, SubflowNodeGroup):
                proxy_param = source_node.get_parameter_by_name(source_param_name)
                if proxy_param:
                    internal_connections = connections.get_all_incoming_connections(source_node)
                    for internal_conn in internal_connections:
                        if (
                            internal_conn.target_parameter.name == source_param_name
                            and internal_conn.is_node_group_internal
                        ):
                            source_node_name = internal_conn.source_node.name
                            source_param_name = internal_conn.source_parameter.name
                            break

            sources.append((source_node_name, source_param_name))

        return sources

    async def _package_subflow_group_body(
        self, node: SubflowNodeGroup, label: str
    ) -> PackageNodesAsSerializedFlowResultSuccess | None:
        """Package the child nodes of a subflow group into a serialized flow.

        Args:
            node: The SubflowNodeGroup whose children should be packaged
            label: Label used for the output parameter prefix (e.g., "while_group", "iterative_group")

        Returns:
            PackageNodesAsSerializedFlowResultSuccess if successful, None if no child nodes
        """
        workflow = node._require_workflow()
        all_nodes = node.get_all_nodes()
        node_names = list(all_nodes.keys())

        if not node_names:
            return None

        execution_type = node.get_parameter_value(node.execution_environment.name)

        library = None
        if execution_type not in (LOCAL_EXECUTION, ISOLATED_EXECUTION):
            try:
                library = LibraryRegistry.get_library(name=execution_type)
            except KeyError as err:
                msg = f"Could not find library '{execution_type}' for {label} execution"
                raise RuntimeError(msg) from err

        workflow_start_end_nodes = await self._get_workflow_start_end_nodes(library)

        sanitized_node_name = node.name.replace(" ", "_")
        output_parameter_prefix = f"{sanitized_node_name}_{label}_"

        entry_control_node_name, entry_control_parameter_name = node.resolve_inner_entry_node()

        request = PackageNodesAsSerializedFlowRequest(
            node_names=node_names,
            start_node_type=workflow_start_end_nodes.start_flow_node_type,
            end_node_type=workflow_start_end_nodes.end_flow_node_type,
            start_node_library_name=workflow_start_end_nodes.start_flow_node_library_name,
            end_node_library_name=workflow_start_end_nodes.end_flow_node_library_name,
            output_parameter_prefix=output_parameter_prefix,
            entry_control_node_name=entry_control_node_name,
            entry_control_parameter_name=entry_control_parameter_name,
            node_group_name=node.name,
            # The group is not packaged with its children, so a wire from one of its own outputs
            # into one of its own inputs (current_item into new_item_to_add) has no packaged
            # endpoint. Carried StartFlow -> EndFlow, it is set per iteration and read back like a
            # child's output.
            passthrough_connections=self._passthrough_connections_between(
                workflow.flows.connections, node, node, IterativeNodeParam.NEW_ITEM_TO_ADD.value
            ),
        )

        package_result = workflow.handle_request(request)
        if not isinstance(package_result, PackageNodesAsSerializedFlowResultSuccess):
            msg = f"Failed to package {label} '{node.name}'. Error: {package_result.result_details}"
            raise TypeError(msg)

        logger.debug(
            "Successfully packaged %d nodes for %s '%s'",
            len(node_names),
            label,
            node.name,
        )

        # Mark packaged nodes as RESOLVED to prevent outer flow execution
        node_manager = self.engine.node_manager
        for node_name in node_names:
            node_reference = node_manager.get_node_by_name_in(workflow, node_name)
            if node_reference:
                node_reference.state = NodeResolutionState.RESOLVED

        # node (the group) stays in the outer DAG, so an outside consumer of a packaged child
        # waits on it instead of losing the edge -- see _remove_packaged_nodes_from_queue.
        self._remove_packaged_nodes_from_queue(workflow, set(node_names), replacement_node_name=node.name)

        return package_result

    async def handle_iterative_group_execution(self, node: BaseIterativeNodeGroup) -> None:
        """Handle execution of an iterative node group by running its child nodes for each iteration.

        This method is similar to handle_loop_execution but simplified for node groups:
        - Child nodes are already known (node.get_all_nodes())
        - No need to find/validate start-end node connections
        - The group itself holds iteration parameters (items, current_item, index, results)

        Args:
            node: The BaseIterativeNodeGroup to execute
        """
        workflow = node._require_workflow()
        # Before any return, so an empty run doesn't show the previous run's passes.
        node.pass_snapshots.start_run()
        # Initialize iteration data to determine total iterations
        node._initialize_iteration_data()

        total_iterations = node._get_total_iterations()
        if total_iterations == 0:
            logger.debug("No iterations for empty iterative group '%s'", node.name)
            node._output_results_list()
            return

        # Get execution environment
        execution_type = node.get_parameter_value(node.execution_environment.name)

        # Clear execution state before subprocess execution starts (for non-local execution)
        if execution_type != LOCAL_EXECUTION:
            node.subflow_execution_component.clear_execution_state()

        # Check if we should run in order (default is sequential/True)
        run_in_order = node.get_parameter_value("run_in_order")

        if run_in_order:
            # Sequential execution
            await self._handle_sequential_iterative_group_execution(node, execution_type)
            return

        # Parallel execution - package and run all iterations concurrently
        package_result = await self._package_subflow_group_body(node, "iterative_group")

        # Handle empty group (no child nodes)
        if package_result is None:
            logger.debug("Empty iterative group '%s' - no child nodes to execute", node.name)
            node._output_results_list()
            return

        # Get parameter values for each iteration
        parameter_values_to_set_before_run = self._get_merged_parameter_values_for_iterative_group(node, package_result)

        # Execute all iterations based on execution environment
        match execution_type:
            case _ if self._runs_locally(execution_type):
                with self._local_execution_scope(execution_type, node.name):
                    (
                        iteration_results,
                        successful_iterations,
                        last_iteration_values,
                    ) = await self._execute_loop_iterations_locally(
                        package_result=package_result,
                        total_iterations=total_iterations,
                        parameter_values_per_iteration=parameter_values_to_set_before_run,
                        end_loop_node=node,
                        loop_node=node,
                    )
            case node_types.ISOLATED_EXECUTION:
                (
                    iteration_results,
                    successful_iterations,
                    last_iteration_values,
                ) = await self._execute_loop_iterations_privately(
                    package_result=package_result,
                    total_iterations=total_iterations,
                    parameter_values_per_iteration=parameter_values_to_set_before_run,
                    end_loop_node=node,
                )
            case _:
                # Cloud publisher execution (Deadline Cloud, etc.)
                (
                    iteration_results,
                    successful_iterations,
                    last_iteration_values,
                ) = await self._execute_loop_iterations_via_publisher(
                    package_result=package_result,
                    total_iterations=total_iterations,
                    parameter_values_per_iteration=parameter_values_to_set_before_run,
                    end_loop_node=node,
                    execution_type=execution_type,
                )

        if len(successful_iterations) != total_iterations:
            failed_count = total_iterations - len(successful_iterations)
            msg = f"Iterative group execution failed: {failed_count} of {total_iterations} iterations failed"
            raise RuntimeError(msg)

        logger.debug(
            "Successfully completed parallel execution of %d iterations for iterative group '%s'",
            total_iterations,
            node.name,
        )

        # Build results list in iteration order
        node._results_list = []
        for iteration_index in sorted(iteration_results.keys()):
            value = iteration_results[iteration_index]
            node._results_list.append(value)

        # Output final results to the results parameter
        node._output_results_list()

        # Apply last iteration values to the original child nodes in main flow
        self._apply_last_iteration_to_packaged_nodes(
            workflow,
            last_iteration_values=last_iteration_values,
            package_result=package_result,
        )

        logger.debug(
            "Successfully aggregated %d results for iterative group '%s'",
            len(iteration_results),
            node.name,
        )

    async def _handle_sequential_iterative_group_execution(
        self, node: BaseIterativeNodeGroup, execution_type: str
    ) -> None:
        """Handle sequential execution of an iterative node group.

        Args:
            node: The BaseIterativeNodeGroup to execute
            execution_type: The execution environment type
        """
        workflow = node._require_workflow()
        total_iterations = node._get_total_iterations()
        logger.debug(
            "Executing iterative group '%s' sequentially for %d iterations",
            node.name,
            total_iterations,
        )

        # Package the group body (child nodes)
        package_result = await self._package_subflow_group_body(node, "iterative_group")

        # Handle empty group (no child nodes)
        if package_result is None:
            logger.debug("Empty iterative group '%s' - no child nodes to execute", node.name)
            node._output_results_list()
            return

        # Get parameter values per iteration
        parameter_values_per_iteration = self._get_merged_parameter_values_for_iterative_group(node, package_result)

        # Execute iterations sequentially based on execution environment
        break_occurred = False
        iteration_failures: list[failure_trees.IterationFailure] = []
        match execution_type:
            case _ if self._runs_locally(execution_type):
                with self._local_execution_scope(execution_type, node.name):
                    (
                        iteration_results,
                        successful_iterations,
                        last_iteration_values,
                        _skipped_count,
                        break_occurred,
                        iteration_failures,
                    ) = await self._execute_loop_iterations_sequentially(
                        package_result=package_result,
                        total_iterations=total_iterations,
                        parameter_values_per_iteration=parameter_values_per_iteration,
                        end_loop_node=node,
                        loop_node=node,
                    )
            case node_types.ISOLATED_EXECUTION:
                (
                    iteration_results,
                    successful_iterations,
                    last_iteration_values,
                ) = await self._execute_loop_iterations_sequentially_private(
                    package_result=package_result,
                    total_iterations=total_iterations,
                    parameter_values_per_iteration=parameter_values_per_iteration,
                    end_loop_node=node,
                )
            case _:
                # Cloud publisher execution
                (
                    iteration_results,
                    successful_iterations,
                    last_iteration_values,
                ) = await self._execute_loop_iterations_sequentially_via_publisher(
                    package_result=package_result,
                    total_iterations=total_iterations,
                    parameter_values_per_iteration=parameter_values_per_iteration,
                    end_loop_node=node,
                    execution_type=execution_type,
                )

        # Check if execution stopped early
        if break_occurred:
            logger.debug(
                "Iterative group execution stopped early at %d of %d iterations (break signal)",
                len(successful_iterations),
                total_iterations,
            )
        # Only the local sequential path reports per-iteration failures; private and cloud loops
        # leave this empty and fall through to the short-count branch below.
        elif iteration_failures:
            loop_failure = failure_trees.loop_failure_from_iterations(
                node.name,
                total_iterations,
                iteration_failures,
                failure_trees.iterations_run_before_early_termination(iteration_failures),
            )
            raise FailureTreeError(loop_failure, failure_trees.render_loop_message(loop_failure))
        elif len(successful_iterations) < total_iterations:
            logger.debug(
                "Iterative group execution stopped early at %d of %d iterations",
                len(successful_iterations),
                total_iterations,
            )

        # Build results list in iteration order
        node._results_list = []
        for iteration_index in sorted(iteration_results.keys()):
            value = iteration_results[iteration_index]
            node._results_list.append(value)

        logger.debug(
            "Iterative group '%s': Built results list with %d items from sequential iterations",
            node.name,
            len(node._results_list),
        )

        # Output final results
        node._output_results_list()

        # Apply last iteration values to the original child nodes
        self._apply_last_iteration_to_packaged_nodes(
            workflow,
            last_iteration_values=last_iteration_values,
            package_result=package_result,
        )

        logger.debug(
            "Completed sequential iterative group execution for '%s' with %d results",
            node.name,
            len(iteration_results),
        )

    def _get_merged_parameter_values_for_iterative_group(
        self, node: BaseIterativeNodeGroup, package_result: PackageNodesAsSerializedFlowResultSuccess
    ) -> dict[int, dict[str, Any]]:
        """Get parameter values for each iteration with resolved upstream values merged in.

        Args:
            node: The iterative node group
            package_result: The packaged flow result

        Returns:
            Dict mapping iteration_index -> {parameter_name: value}
        """
        workflow = node._require_workflow()
        # Get parameter values that vary per iteration (current_item, index mappings)
        parameter_values_per_iteration = self.get_parameter_values_per_iteration(node, package_result)

        # Get resolved upstream values (constant across all iterations)
        resolved_upstream_values = self.get_resolved_upstream_values(
            workflow, packaged_node_names=package_result.packaged_node_names, package_result=package_result
        )

        # Merge upstream values into each iteration
        if resolved_upstream_values:
            for iteration_index in parameter_values_per_iteration:
                for param_name, param_value in resolved_upstream_values.items():
                    if param_name not in parameter_values_per_iteration[iteration_index]:
                        parameter_values_per_iteration[iteration_index][param_name] = param_value
            logger.debug(
                "Added %d resolved upstream values to %d iterations for group '%s'",
                len(resolved_upstream_values),
                len(parameter_values_per_iteration),
                node.name,
            )

        return parameter_values_per_iteration

    def _get_iteration_value_for_parameter(
        self,
        source_param_name: str,
        iteration_index: int,
        index_values: list[int],
        current_item_values: list[Any],
    ) -> Any:
        """Get the value for a specific parameter at a given iteration.

        Args:
            source_param_name: Name of the source parameter (e.g., "index" or "current_item")
            iteration_index: 0-based iteration index
            index_values: List of actual loop values for ForLoop nodes
            current_item_values: List of items for ForEach nodes

        Returns:
            The value to set for this parameter at this iteration
        """
        if source_param_name == "index":
            # For ForLoop nodes, use actual loop value; otherwise use iteration_index
            if index_values and iteration_index < len(index_values):
                return index_values[iteration_index]
            return iteration_index
        if source_param_name == "current_item" and iteration_index < len(current_item_values):
            return current_item_values[iteration_index]
        return None

    def get_parameter_values_per_iteration(
        self,
        iteration_source: BaseIterativeStartNode | BaseIterativeNodeGroup,
        package_result: PackageNodesAsSerializedFlowResultSuccess,
    ) -> dict[int, dict[str, Any]]:
        """Get parameter values for each iteration of the loop.

        This maps iteration index to parameter values that should be set on the packaged flow's StartFlow node.
        Useful for: setting local values, sending as input for cloud publishing, or private workflow execution.

        Args:
            iteration_source: The node providing iteration values (BaseIterativeStartNode or BaseIterativeNodeGroup)
            package_result: PackageNodesAsSerializedFlowResultSuccess containing parameter_name_mappings

        Returns:
            Dict mapping iteration_index -> {startflow_param_name: value}
        """
        workflow = iteration_source._require_workflow()
        total_iterations = iteration_source._get_total_iterations()

        # Calculate current_item values for ForEach nodes
        iteration_items = iteration_source._get_iteration_items()
        current_item_values = list(iteration_items)

        # Calculate index values for ForLoop nodes
        # For ForLoop, we need actual loop values (start, start+step, start+2*step, ...)
        # not just 0-based iteration indices
        index_values = iteration_source.get_all_iteration_values()

        list_connections_request = ListConnectionsForNodeRequest(node_name=iteration_source.name)
        list_connections_result = workflow.handle_request(list_connections_request)
        if not isinstance(list_connections_result, ListConnectionsForNodeResultSuccess):
            msg = (
                f"Failed to list connections for node {iteration_source.name}: {list_connections_result.result_details}"
            )
            raise RuntimeError(msg)  # noqa: TRY004 This should be a runtime error because it happens during execution.
        # Build parameter values for each iteration
        outgoing_connections = list_connections_result.outgoing_connections

        # Get Start node's parameter mappings (index 0 in the list)
        start_node_mapping = self.get_node_parameter_mappings(package_result, "start")
        start_node_param_mappings = start_node_mapping.parameter_mappings

        # For each outgoing connection from iteration_source, find the corresponding StartFlow parameter
        # The start_node_param_mappings tells us: startflow_param_name -> OriginalNodeParameter(target_node, target_param)
        # We need to match the target of each connection to find the right startflow parameter
        parameter_val_mappings = {}
        for iteration_index in range(total_iterations):
            iteration_values = {}
            # iteration_values is going to be startflow parameter name -> value to set

            # For each outgoing data connection from iteration_source
            for conn in outgoing_connections:
                source_param_name = conn.source_parameter_name
                target_node_name, target_param_name = self._resolve_outgoing_target_through_proxy(
                    workflow, conn.target_node_name, conn.target_parameter_name
                )

                # Find the target parameter that corresponds to this target
                for startflow_param_name, original_node_param in start_node_param_mappings.items():
                    if (
                        original_node_param.node_name == target_node_name
                        and original_node_param.parameter_name == target_param_name
                    ):
                        # This StartFlow parameter feeds the target - set the appropriate value
                        value = self._get_iteration_value_for_parameter(
                            source_param_name, iteration_index, index_values, current_item_values
                        )
                        if value is not None:
                            iteration_values[startflow_param_name] = value
                        break

            parameter_val_mappings[iteration_index] = iteration_values

        return parameter_val_mappings

    def get_resolved_upstream_values(
        self,
        workflow: WorkflowRuntime,
        packaged_node_names: list[str],
        package_result: PackageNodesAsSerializedFlowResultSuccess,
    ) -> dict[str, Any]:
        """Collect parameter values from resolved upstream nodes outside the loop.

        When nodes inside the loop have connections to nodes outside that have already
        executed (RESOLVED state), we need to pass those values into the packaged flow
        via the StartFlow node parameters.

        Args:
            workflow: The workflow the nodes are in.
            packaged_node_names: List of node names being packaged in the loop
            package_result: PackageNodesAsSerializedFlowResultSuccess containing parameter_name_mappings

        Returns:
            Dict mapping startflow_param_name -> value from resolved upstream node
        """
        connections = workflow.flows.connections
        node_manager = self.engine.node_manager

        # Get Start node's parameter mappings (index 0 in the list)
        start_node_mapping = self.get_node_parameter_mappings(package_result, "start")
        start_node_param_mappings = start_node_mapping.parameter_mappings

        resolved_upstream_values = {}

        # For each packaged node, check its incoming data connections
        for packaged_node_name in packaged_node_names:
            try:
                packaged_node = node_manager.get_node_by_name_in(workflow, packaged_node_name)
            except Exception:
                logger.warning("Could not find packaged node '%s' to check upstream connections", packaged_node_name)
                continue

            # Check each parameter for incoming connections
            for param in packaged_node.parameters:
                # Skip control parameters
                if param.type == ParameterTypeBuiltin.CONTROL_TYPE:
                    continue

                # Get upstream connection
                upstream_connection = connections.get_connected_node(packaged_node, param)
                if not upstream_connection:
                    continue

                upstream_node, upstream_param = upstream_connection

                # Get upstream value if it meets criteria (resolved, not internal)
                upstream_value = self._get_upstream_connection_value(upstream_node, upstream_param, packaged_node_names)
                if upstream_value is None:
                    continue

                # Find the corresponding StartFlow parameter name
                startflow_param_name = self._map_to_startflow_parameter(
                    packaged_node_name, param.name, start_node_param_mappings
                )
                if startflow_param_name:
                    resolved_upstream_values[startflow_param_name] = upstream_value
                    logger.debug(
                        "Collected resolved upstream value: %s.%s -> StartFlow.%s = %s",
                        upstream_node.name,
                        upstream_param.name,
                        startflow_param_name,
                        upstream_value,
                    )

        logger.debug("Collected %d resolved upstream values for loop execution", len(resolved_upstream_values))
        return resolved_upstream_values

    def _get_upstream_connection_value(
        self,
        upstream_node: BaseNode,
        upstream_param: Any,
        packaged_node_names: list[str],
    ) -> Any | None:
        """Extract value from upstream node if it meets criteria.

        Args:
            upstream_node: The upstream node that provides the value
            upstream_param: The parameter on the upstream node
            packaged_node_names: List of packaged node names to exclude internal connections

        Returns:
            The upstream value if criteria met, None otherwise
        """
        # If upstream is a SubflowNodeGroup (e.g., ForEach Group, Retry Group) that's currently executing,
        # we need to trace through its proxy parameter to find the actual resolved source.
        # This handles the case where: ExternalNode -> Group.proxy_param -> InternalNode
        if isinstance(upstream_node, SubflowNodeGroup) and upstream_node.state != NodeResolutionState.RESOLVED:
            return self._get_value_through_subflow_group_proxy(upstream_node, upstream_param, packaged_node_names)

        if upstream_node.state != NodeResolutionState.RESOLVED:
            return None

        if upstream_node.name in packaged_node_names:
            return None

        if upstream_param.name in upstream_node.parameter_output_values:
            return upstream_node.parameter_output_values[upstream_param.name]

        return upstream_node._get_raw_parameter_value(upstream_param.name)

    def _get_value_through_subflow_group_proxy(
        self,
        subflow_group: SubflowNodeGroup,
        proxy_param: Any,
        packaged_node_names: list[str],
    ) -> Any | None:
        """Trace through a subflow group's proxy parameter to get value from the actual resolved source.

        When a packaged node inside a group has an incoming connection from the group's
        proxy parameter, we need to find the external node that connects TO that proxy parameter
        and get the value from there.

        Connection chain: ResolvedExternalNode -> Group.proxy_param -> PackagedInternalNode
        We want to get the value from ResolvedExternalNode.

        Args:
            subflow_group: The SubflowNodeGroup with the proxy parameter
            proxy_param: The proxy parameter on the group
            packaged_node_names: List of packaged node names to exclude

        Returns:
            The value from the resolved external source, or None if not found
        """
        workflow = subflow_group._require_workflow()
        connections = workflow.flows.connections

        # Find the incoming connection TO the proxy parameter on the group
        # This will give us the actual external source node
        incoming_to_proxy = connections.get_incoming_connections_to_parameter(subflow_group, proxy_param)

        for conn in incoming_to_proxy:
            # Skip internal connections (from nodes inside the group)
            if conn.is_node_group_internal:
                continue

            source_node = conn.source_node
            source_param = conn.source_parameter

            # Skip if the source is also inside the packaged nodes
            if source_node.name in packaged_node_names:
                continue

            # The source must be resolved for us to get its value
            if source_node.state != NodeResolutionState.RESOLVED:
                logger.debug(
                    "Source node '%s' for proxy param '%s.%s' is not resolved (state: %s)",
                    source_node.name,
                    subflow_group.name,
                    proxy_param.name,
                    source_node.state,
                )
                continue

            # Get the value from the resolved source node
            if source_param.name in source_node.parameter_output_values:
                value = source_node.parameter_output_values[source_param.name]
            else:
                value = source_node._get_raw_parameter_value(source_param.name)

            logger.debug(
                "Traced through proxy: %s.%s -> %s.%s (value type: %s)",
                source_node.name,
                source_param.name,
                subflow_group.name,
                proxy_param.name,
                type(value).__name__ if value is not None else "None",
            )
            return value

        return None

    def _map_to_startflow_parameter(
        self,
        packaged_node_name: str,
        param_name: str,
        start_node_param_mappings: dict[str, Any],
    ) -> str | None:
        """Find the StartFlow parameter name that maps to a packaged node parameter.

        Args:
            packaged_node_name: Name of the packaged node
            param_name: Name of the parameter on the packaged node
            start_node_param_mappings: Dict mapping startflow_param_name -> OriginalNodeParameter

        Returns:
            The StartFlow parameter name if found, None otherwise
        """
        for startflow_param_name, original_node_param in start_node_param_mappings.items():
            if original_node_param.node_name == packaged_node_name and original_node_param.parameter_name == param_name:
                return startflow_param_name
        return None

    def _find_endflow_param_for_end_loop_node(
        self,
        workflow: WorkflowRuntime,
        incoming_connections: list,
        end_node_param_mappings: dict,
    ) -> str | None:
        """Find the EndFlow parameter name that corresponds to BaseIterativeEndNode's new_item_to_add.

        Args:
            workflow: The workflow the nodes are in.
            incoming_connections: List of incoming connections to end_loop_node
            end_node_param_mappings: Parameter mappings from EndFlow node

        Returns:
            Sanitized parameter name on EndFlow node, or None if not found
        """
        for conn in incoming_connections:
            if conn.target_parameter_name == "new_item_to_add":
                source_node_name = conn.source_node_name
                source_param_name = conn.source_parameter_name

                # If source is a NodeGroup, follow the internal connection to get the actual source
                node_manager = self.engine.node_manager
                try:
                    source_node = node_manager.get_node_by_name_in(workflow, source_node_name)
                except ValueError:
                    continue
                if isinstance(source_node, SubflowNodeGroup):
                    # Get connections to this proxy parameter to find the actual internal source
                    connections = workflow.flows.connections
                    proxy_param = source_node.get_parameter_by_name(source_param_name)
                    if proxy_param:
                        internal_connections = connections.get_all_incoming_connections(source_node)
                        for internal_conn in internal_connections:
                            if (
                                internal_conn.target_parameter.name == source_param_name
                                and internal_conn.is_node_group_internal
                            ):
                                source_node_name = internal_conn.source_node.name
                                source_param_name = internal_conn.source_parameter.name
                                break

                # Find the EndFlow parameter that corresponds to this source
                for sanitized_param_name, original_node_param in end_node_param_mappings.items():
                    if (
                        original_node_param.node_name == source_node_name
                        and original_node_param.parameter_name == source_param_name
                    ):
                        return sanitized_param_name

        return None

    @staticmethod
    def _passthrough_connections_between(
        connections: Connections, source_node: BaseNode, target_node: BaseNode, target_parameter_name: str
    ) -> list[PassthroughConnection]:
        """The connections from source_node into target_node's target_parameter_name, as packager passthroughs.

        Both nodes stay outside the package, so the packager would never see these connections. Only
        the named parameter is carried: the loop nodes are also joined by a hidden tether that holds
        no value, and it must not become a packaged parameter.
        """
        passthroughs = []
        for conn in connections.get_all_outgoing_connections(source_node):
            if conn.target_node is not target_node or conn.target_parameter.name != target_parameter_name:
                continue
            passthroughs.append(
                PassthroughConnection(
                    source_node_name=source_node.name,
                    source_parameter_name=conn.source_parameter.name,
                    target_node_name=target_node.name,
                    target_parameter_name=conn.target_parameter.name,
                )
            )
        return passthroughs

    def get_node_parameter_mappings(
        self, package_result: PackageNodesAsSerializedFlowResultSuccess, start_or_end: str
    ) -> PackagedNodeParameterMapping:
        if start_or_end.lower() == "start":
            return package_result.parameter_name_mappings[0]
        if start_or_end.lower() == "end":
            return package_result.parameter_name_mappings[1]
        msg = f"start_or_end must be 'start' or 'end', got {start_or_end}"
        raise ValueError(msg)

    def _loop_body_scope(
        self, package_result: PackageNodesAsSerializedFlowResultSuccess, node_name_mappings: dict[str, str]
    ) -> LoopBodyScope:
        """The scope naming one deserialized copy of a loop body by the canvas nodes it stands for.

        Entered around each iteration, so the node events it sends name canvas nodes rather than
        the copies, and leave out the Start and End nodes the engine adds to the body.
        """
        engine_made_node_names = {
            self.get_node_parameter_mappings(package_result, "start").node_name,
            self.get_node_parameter_mappings(package_result, "end").node_name,
        }
        return loop_body_scope_for(
            node_name_mappings,
            engine_made_node_names=engine_made_node_names,
            enclosing_scope=current_loop_body_scope.get(),
        )

    @contextmanager
    def _recorded_loop_pass(
        self, workflow: WorkflowRuntime, flow_name: str, loop_body_scope: LoopBodyScope, loop_pass: LoopPass
    ) -> Iterator[IterationPass]:
        """Record on an iteration flow the pass it runs, for `GetLoopPassForNodeRequest`, while the pass runs.

        Enter it before the pass's scope, so `current_loop_body_scope` is the pass this loop is
        nested in, if any. There, the loop node is the outer pass's copy, so it is recorded under
        the node the artist placed. Yields the recorded pass, for `_keep_pass_snapshot`.

        Args:
            workflow: The workflow the loop runs in.
            flow_name: The iteration flow that runs the pass.
            loop_body_scope: The scope of the pass, naming the flow's copies by the nodes they stand for.
            loop_pass: The pass, with its loop node named as it is where the loop runs.
        """
        enclosing_scope = current_loop_body_scope.get()
        if enclosing_scope is not None:
            placed_loop_node_name = enclosing_scope.canvas_name_for(loop_pass.loop_node_name)
            # A loop node the enclosing pass can't trace has no placed name; its own name is the
            # nearest one there is.
            if placed_loop_node_name is not None:
                loop_pass = replace(loop_pass, loop_node_name=placed_loop_node_name)
        iteration_pass = IterationPass(loop_pass=loop_pass, body_node_names=dict(loop_body_scope.canvas_node_names))
        self.engine.flow_manager.record_iteration_flow_pass(workflow, flow_name, iteration_pass)
        try:
            yield iteration_pass
        finally:
            self.engine.flow_manager.forget_iteration_flow_pass(workflow, flow_name)

    def _keep_pass_snapshot(
        self,
        workflow: WorkflowRuntime,
        pass_snapshots: LoopPassSnapshots,
        iteration_pass: IterationPass,
    ) -> None:
        """Keep what each copy held when a pass delivered its result, for `GetLoopPassSnapshotsRequest`.

        Call it where the loop counts the pass as delivered, before the next pass of a loop running
        one pass at a time reuses the same copies, and before the loop deletes them when it ends.

        Args:
            workflow: The workflow the loop runs in.
            pass_snapshots: The snapshots of the loop node running the pass.
            iteration_pass: The pass, as `_recorded_loop_pass` recorded it.
        """
        node_snapshots = []
        for copy_name, placed_node_name in iteration_pass.body_node_names.items():
            node_snapshot = self._snapshot_pass_node(workflow, pass_snapshots, copy_name, placed_node_name)
            if node_snapshot is not None:
                node_snapshots.append(node_snapshot)
        pass_snapshots.keep(LoopPassSnapshot(loop_pass=iteration_pass.loop_pass, nodes=tuple(node_snapshots)))

    def _snapshot_pass_node(
        self, workflow: WorkflowRuntime, pass_snapshots: LoopPassSnapshots, copy_name: str, placed_node_name: str
    ) -> LoopPassNodeSnapshot | None:
        """Serialize one copy in a pass as copied nodes are, or None when it can't be.

        A value with no plain-data form never reaches `encode_commands`: serializing the node leaves
        it out and records it in the tracker, so the copy is kept without it and names it. Each
        parameter left out is warned of once per loop run, not once per pass.
        """
        unique_values: dict[SerializedNodeCommands.UniqueParameterValueUUID, Any] = {}
        value_tracker = SerializedParameterValueTracker()
        serialize_result = workflow.handle_request(
            SerializeNodeToCommandsRequest(
                node_name=copy_name,
                unique_parameter_uuid_to_values=unique_values,
                serialized_parameter_value_tracker=value_tracker,
                serialize_all_parameter_values=True,
            )
        )
        if not isinstance(serialize_result, SerializeNodeToCommandsResultSuccess):
            logger.warning(
                "Loop pass snapshot leaves out '%s' (a copy of '%s'): it failed to serialize. %s",
                copy_name,
                placed_node_name,
                serialize_result.result_details,
            )
            return None
        node_commands = serialize_result.serialized_node_commands
        commands = SerializedSelectedNodesCommands(
            serialized_node_commands=[node_commands],
            set_parameter_value_commands={node_commands.node_uuid: serialize_result.set_parameter_value_commands},
            set_lock_commands_per_node={node_commands.node_uuid: node_commands.lock_node_command},
            serialized_connection_commands=[],
        )
        try:
            encoded_commands = encode_commands(commands)
        except ValueEncodeError as error:
            logger.warning(
                "Loop pass snapshot leaves out '%s' (a copy of '%s'): its commands have no plain-data form. %s",
                copy_name,
                placed_node_name,
                error,
            )
            return None
        for value_left_out in value_tracker.values_left_out:
            if not pass_snapshots.first_left_out_this_run(placed_node_name, value_left_out.parameter_name):
                continue
            logger.warning(
                "Loop pass snapshots of '%s' leave out the %s value of parameter '%s': a '%s' value has no "
                "plain-data form. To keep the value, register its class with register_value_codec, or set "
                "serializable=False on the parameter to stop this warning.",
                placed_node_name,
                value_left_out.value_kind,
                value_left_out.parameter_name,
                value_left_out.type_name,
            )
        return LoopPassNodeSnapshot(
            placed_node_name=placed_node_name,
            node_commands=encoded_commands,
            # The pool already holds encoded values (serialization/values.py).
            parameter_values={str(uuid): value for uuid, value in unique_values.items()},
            inner_loop_passes=self._inner_loop_passes(workflow, copy_name),
            # A parameter can leave out both its set value and its output.
            parameters_left_out=tuple(dict.fromkeys(left.parameter_name for left in value_tracker.values_left_out)),
        )

    def _inner_loop_passes(self, workflow: WorkflowRuntime, copy_name: str) -> tuple[LoopPassSnapshot, ...] | None:
        """The passes a copy kept, when it runs a loop nested in the pass, before it is deleted with the pass."""
        pass_snapshots = self._nested_loop_pass_snapshots(workflow, copy_name)
        if pass_snapshots is None:
            return ()
        passes = pass_snapshots.passes()
        if passes is None:
            return None
        return tuple(passes)

    def _forget_inner_loop_passes(self, workflow: WorkflowRuntime, loop_body_scope: LoopBodyScope) -> None:
        """Empty the passes each loop copy in a pass kept, before a pass of a loop running one at a time.

        The pass reuses the copies of the pass before it. A nested loop the pass doesn't reach would
        otherwise still hold the passes it ran in an earlier pass.
        """
        for copy_name in loop_body_scope.canvas_node_names:
            pass_snapshots = self._nested_loop_pass_snapshots(workflow, copy_name)
            if pass_snapshots is not None:
                pass_snapshots.start_run()

    def _nested_loop_pass_snapshots(self, workflow: WorkflowRuntime, copy_name: str) -> LoopPassSnapshots | None:
        """The snapshots of a copy that runs a loop nested in the pass, or None when it doesn't run one."""
        copy = workflow.objects.get_as_type(copy_name, BaseNode)
        if not isinstance(copy, BaseIterativeEndNode | BaseIterativeNodeGroup | BaseWhileNodeGroup):
            return None
        return copy.pass_snapshots

    def get_parameter_values_from_iterations(
        self,
        end_loop_node: BaseIterativeEndNode | BaseIterativeNodeGroup,
        deserialized_flows: list[tuple[int, str, dict[str, str]]],
        package_flow_result_success: PackageNodesAsSerializedFlowResultSuccess,
    ) -> dict[int, Any]:
        """Extract parameter values from each iteration's EndFlow node.

        The BaseIterativeEndNode is NOT packaged. Instead, we find what connects TO it,
        then extract those values from the packaged EndFlow node.

        Mirrors get_parameter_values_per_iteration pattern but works in reverse.

        Args:
            end_loop_node: The End Loop Node (NOT packaged, just used for reference)
            deserialized_flows: List of (iteration_index, flow_name, node_name_mappings)
            package_flow_result_success: PackageNodesAsSerializedFlowResultSuccess containing parameter_name_mappings

        Returns:
            Dict mapping iteration_index -> value for that iteration
        """
        workflow = end_loop_node._require_workflow()
        # Step 1: Get incoming connections TO the end_loop_node
        list_connections_request = ListConnectionsForNodeRequest(node_name=end_loop_node.name)
        list_connections_result = workflow.handle_request(list_connections_request)
        if not isinstance(list_connections_result, ListConnectionsForNodeResultSuccess):
            msg = f"Failed to list connections for node {end_loop_node.name}: {list_connections_result.result_details}"
            raise RuntimeError(msg)  # noqa: TRY004

        incoming_connections = list_connections_result.incoming_connections

        # Step 2: Get End node's parameter mappings (index 1 = EndFlow node)

        end_node_mapping = self.get_node_parameter_mappings(package_flow_result_success, "end")
        end_node_param_mappings = end_node_mapping.parameter_mappings

        # Step 3: Find the EndFlow parameter that corresponds to new_item_to_add
        endflow_param_name = self._find_endflow_param_for_end_loop_node(
            workflow, incoming_connections, end_node_param_mappings
        )

        if endflow_param_name is None:
            logger.warning(
                "No connections found to BaseIterativeEndNode '%s' new_item_to_add parameter. No results will be collected.",
                end_loop_node.name,
            )
            return {}

        # Step 4: Extract values from each iteration's EndFlow node
        packaged_end_node_name = end_node_mapping.node_name
        iteration_results = {}
        node_manager = self.engine.node_manager

        for iteration_index, flow_name, node_name_mappings in deserialized_flows:
            deserialized_end_node_name = node_name_mappings.get(packaged_end_node_name)
            if deserialized_end_node_name is None:
                logger.warning(
                    "Could not find deserialized End node for iteration %d in flow '%s'",
                    iteration_index,
                    flow_name,
                )
                continue

            try:
                deserialized_end_node = node_manager.get_node_by_name_in(workflow, deserialized_end_node_name)
                if endflow_param_name in deserialized_end_node.parameter_output_values:
                    extracted_value = deserialized_end_node.parameter_output_values[endflow_param_name]
                    iteration_results[iteration_index] = extracted_value
            except Exception as e:
                logger.warning(
                    "Failed to extract result from End node for iteration %d: %s",
                    iteration_index,
                    e,
                )
        return iteration_results

    def get_last_iteration_values_for_packaged_nodes(
        self,
        workflow: WorkflowRuntime,
        deserialized_flows: list[tuple[int, str, dict[str, str]]],
        package_result: PackageNodesAsSerializedFlowResultSuccess,
        total_iterations: int,
    ) -> dict[str, Any]:
        """Extract parameter values from the LAST iteration's End Flow node for all output parameters.

        Returns values in same format as _extract_parameter_output_values(), ready to pass to
        _apply_parameter_values_to_node(). This sets the final state of packaged nodes after loop completes.

        Args:
            workflow: The workflow the nodes are in.
            deserialized_flows: List of (iteration_index, flow_name, node_name_mappings)
            package_result: PackageNodesAsSerializedFlowResultSuccess containing parameter mappings
            total_iterations: Total number of iterations that were executed

        Returns:
            Dict mapping sanitized parameter names -> values from last iteration's End node
        """
        if total_iterations == 0:
            return {}

        last_iteration_index = total_iterations - 1

        # Find the last iteration in deserialized_flows
        last_iteration_flow = None
        for iteration_index, flow_name, node_name_mappings in deserialized_flows:
            if iteration_index == last_iteration_index:
                last_iteration_flow = (iteration_index, flow_name, node_name_mappings)
                break

        if last_iteration_flow is None:
            logger.warning(
                "Could not find last iteration (index %d) in deserialized flows. Cannot extract final values.",
                last_iteration_index,
            )
            return {}

        # Get End node's parameter mappings (index 1 = EndFlow node)
        end_node_mapping = self.get_node_parameter_mappings(package_result, "end")
        packaged_end_node_name = end_node_mapping.node_name

        # Get the deserialized End node name for last iteration
        _, _, node_name_mappings = last_iteration_flow
        deserialized_end_node_name = node_name_mappings.get(packaged_end_node_name)

        if deserialized_end_node_name is None:
            logger.warning(
                "Could not find deserialized End node (packaged name: '%s') in last iteration",
                packaged_end_node_name,
            )
            return {}

        # Get the End node instance
        node_manager = self.engine.node_manager
        try:
            deserialized_end_node = node_manager.get_node_by_name_in(workflow, deserialized_end_node_name)
        except Exception as e:
            logger.warning("Failed to get End node '%s' for last iteration: %s", deserialized_end_node_name, e)
            return {}

        # Extract ALL parameter output values from the End node
        # Return them with sanitized names (as they appear on End node)
        last_iteration_values = {}
        for sanitized_param_name in end_node_mapping.parameter_mappings:
            if sanitized_param_name in deserialized_end_node.parameter_output_values:
                last_iteration_values[sanitized_param_name] = deserialized_end_node.parameter_output_values[
                    sanitized_param_name
                ]

        logger.debug(
            "Extracted %d parameter values from last iteration's End node '%s'",
            len(last_iteration_values),
            deserialized_end_node_name,
        )

        return last_iteration_values

    def _parallel_iteration_gate(self, total_iterations: int) -> asyncio.Semaphore:
        """Semaphore sized by `max_loop_iterations_in_parallel`; 0 or unset means no limit."""
        configured_limit = self.engine.config_manager.get_config_value("max_loop_iterations_in_parallel", default=0)
        if configured_limit is None or configured_limit <= 0:
            return asyncio.Semaphore(max(total_iterations, 1))
        return asyncio.Semaphore(configured_limit)

    async def _delete_iteration_flows(
        self,
        workflow: WorkflowRuntime,
        deserialized_flows: list[tuple[int, str, dict[str, str]]],
        event_manager: EventManager,
    ) -> None:
        """Delete every per-iteration flow, tolerating already-gone flows and surfacing real failures.

        Called from a finally so it runs on all exit paths (success, exception, cancellation). A
        delete that reports failure because the flow no longer exists is expected during cleanup and
        is logged at debug; any other failure is logged at error so a genuinely stuck flow is
        surfaced rather than silently leaked. We never raise here — a raise from finally would mask
        an in-flight exception (including CancelledError).
        """
        # Suppress events during deletion to prevent sending them to websockets.
        with EventSuppressionContext(event_manager, LOOP_EVENTS_TO_SUPPRESS):
            for iteration_index, flow_name, _ in deserialized_flows:
                # Skip flows already torn down (e.g. a partially-run iteration cleaned itself up).
                if workflow.objects.get(flow_name) is None:
                    continue
                delete_result = await workflow.ahandle_request(DeleteFlowRequest(flow_name=flow_name))
                if not isinstance(delete_result, DeleteFlowResultSuccess):
                    logger.error(
                        "Failed to delete iteration flow '%s' (iteration %d): %s. This flow may leak into a "
                        "subsequent save; it is tagged transient so it will not be serialized, but it remains "
                        "in engine memory.",
                        flow_name,
                        iteration_index,
                        delete_result.result_details,
                    )

    async def _execute_loop_iterations_locally(  # noqa: C901, PLR0912, PLR0915
        self,
        package_result: PackageNodesAsSerializedFlowResultSuccess,
        total_iterations: int,
        parameter_values_per_iteration: dict[int, dict[str, Any]],
        end_loop_node: BaseIterativeEndNode | BaseIterativeNodeGroup,
        loop_node: BaseIterativeStartNode | BaseIterativeNodeGroup,
    ) -> tuple[dict[int, Any], list[int], dict[str, Any]]:
        """Execute loop iterations locally by deserializing and running flows.

        This method handles LOCAL execution of loop iterations. Other libraries
        can implement their own execution strategies (cloud, remote, etc.) by
        creating similar methods with the same signature.

        Args:
            package_result: The packaged flow with parameter mappings
            total_iterations: Number of iterations to run
            parameter_values_per_iteration: Dict mapping iteration_index -> parameter values
            end_loop_node: The End Loop Node to extract results for
            loop_node: The node the passes are recorded under, which holds the loop's items: the
                loop group, or a Start/End loop's Start node

        Returns:
            Tuple of:
            - iteration_results: Dict mapping iteration_index -> result value
            - successful_iterations: List of iteration indices that succeeded
            - last_iteration_values: Dict mapping parameter names -> values from last iteration
        """
        workflow = end_loop_node._require_workflow()
        # Step 1: Deserialize N flow instances from the serialized flow
        # Save the current context and restore it after each deserialization to prevent
        # iteration flows from becoming children of each other.
        #
        # The deserialize loop runs INSIDE the try so its finally tears down every iteration flow
        # already created even if a later deserialization raises. Each flow is appended to
        # deserialized_flows the instant it is created, so the cleanup set is always complete —
        # if deserialization of iteration k raises, flows 0..k-1 are still deleted. (The iteration
        # flows are also tagged transient at packaging time, so a mid-run save can never bake them
        # into the workflow even in the window before cleanup runs.)
        deserialized_flows = []
        self._silence_packaged_node_creation_broadcasts(package_result)

        # Everything about the iteration flows stays off the wire, from the first deserialize to the last
        # delete: the bookkeeping and, since nothing here can be translated to a canvas node, the
        # execution events of the copies too.
        event_manager = self.engine.event_manager
        with (
            EventSuppressionContext(event_manager, LOOP_EVENTS_TO_SUPPRESS),
            EventSuppressionContext(event_manager, EXECUTION_EVENTS_TO_SUPPRESS),
        ):
            try:
                for iteration_index in range(total_iterations):
                    deserialize_request = DeserializeFlowFromCommandsRequest(
                        serialized_flow_commands=package_result.serialized_flow_commands
                    )
                    deserialize_result = workflow.handle_request(deserialize_request)
                    if not isinstance(deserialize_result, DeserializeFlowFromCommandsResultSuccess):
                        msg = f"Failed to deserialize flow for iteration {iteration_index}. Error: {deserialize_result.result_details}"
                        raise TypeError(msg)

                    deserialized_flows.append(
                        (iteration_index, deserialize_result.flow_name, deserialize_result.node_name_mappings)
                    )
                    self._record_iteration_flow_owner(workflow, deserialize_result.flow_name, end_loop_node.name)

                logger.debug("Successfully deserialized %d flow instances for parallel execution", total_iterations)
                # Step 2: Define the per-iteration coroutine
                packaged_start_node_name = self.get_node_parameter_mappings(package_result, "start").node_name
                # All tasks are created up front so a cancel reaches them; the gate limits how many run.
                concurrency_gate = self._parallel_iteration_gate(total_iterations)
                # Each pass's record, so the passes that deliver a result can be kept once all have run.
                iteration_passes: dict[int, IterationPass] = {}

                async def run_single_iteration(
                    flow_name: str,
                    iteration_index: int,
                    start_node_name: str,
                    loop_body_scope: LoopBodyScope,
                    loop_pass: LoopPass,
                ) -> failure_trees.IterationOutcome:
                    """Run a single iteration flow and report whether it finished, and why not."""
                    async with concurrency_gate:
                        with (
                            self._recorded_loop_pass(workflow, flow_name, loop_body_scope, loop_pass) as iteration_pass,
                            entered_loop_body_scope(loop_body_scope),
                        ):
                            start_subflow_request = StartLocalSubflowRequest(
                                flow_name=flow_name,
                                start_node=start_node_name,
                            )
                            start_subflow_result = await workflow.ahandle_request(start_subflow_request)
                            iteration_passes[iteration_index] = iteration_pass
                            if isinstance(start_subflow_result, StartLocalSubflowResultSuccess):
                                return failure_trees.IterationOutcome(
                                    iteration_index=iteration_index, succeeded=True, detail=""
                                )
                            # The reason travels out with the verdict: this closure is the only place that
                            # holds it, so anything narrower than IterationOutcome loses it for good.
                            iteration_failure_tree = failure_trees.failure_tree_from_subflow_result(
                                start_subflow_result, loop_body_scope.canvas_node_names
                            )
                            return failure_trees.IterationOutcome(
                                iteration_index=iteration_index,
                                succeeded=False,
                                detail=failure_trees.iteration_failure_detail(
                                    iteration_failure_tree, str(start_subflow_result.result_details)
                                ),
                                failure_tree=iteration_failure_tree,
                            )

                # Step 3: Set input values on start nodes for each iteration
                for iteration_index, _, node_name_mappings in deserialized_flows:
                    parameter_values = parameter_values_per_iteration[iteration_index]

                    # Get Start node mapping (index 0 in the list)
                    start_node_mapping = self.get_node_parameter_mappings(package_result, "start")
                    start_node_name = start_node_mapping.node_name
                    start_params = start_node_mapping.parameter_mappings

                    # Find the deserialized name for the Start node
                    deserialized_start_node_name = node_name_mappings.get(start_node_name)
                    if deserialized_start_node_name is None:
                        logger.warning(
                            "Could not find deserialized Start node (original: '%s') for iteration %d",
                            start_node_name,
                            iteration_index,
                        )
                        continue

                    # Set all parameter values on the deserialized Start node
                    for startflow_param_name in start_params:
                        if startflow_param_name not in parameter_values:
                            continue

                        value_to_set = parameter_values[startflow_param_name]

                        set_value_request = SetParameterValueRequest(
                            node_name=deserialized_start_node_name,
                            parameter_name=startflow_param_name,
                            value=value_to_set,
                        )
                        set_value_result = await workflow.ahandle_request(set_value_request)
                        if not isinstance(set_value_result, SetParameterValueResultSuccess):
                            logger.warning(
                                "Failed to set parameter '%s' on Start node '%s' for iteration %d: %s",
                                startflow_param_name,
                                deserialized_start_node_name,
                                iteration_index,
                                set_value_result.result_details,
                            )

                logger.debug("Successfully set input values for %d iterations", total_iterations)
                pass_items = loop_node.get_pass_items()
                # Step 4: Run all iterations concurrently.
                # Wrap the coroutines in real Tasks so that if THIS coroutine is cancelled mid-run
                # (e.g. the user cancels the flow), we can cancel each iteration task AND await it before
                # falling through to the finally that deletes the iteration flows. Each iteration unwinds
                # its isolated subflow machine on cancellation (see on_start_local_subflow_request), so
                # awaiting them here guarantees no body-node task is still running when its flow is
                # deleted. gather(return_exceptions=True) alone would not await the children on cancel.
                iteration_tasks = [
                    asyncio.ensure_future(
                        run_single_iteration(
                            flow_name,
                            iteration_index,
                            node_name_mappings.get(packaged_start_node_name),
                            self._loop_body_scope(package_result, node_name_mappings),
                            LoopPass(
                                loop_node_name=loop_node.name,
                                index=iteration_index,
                                count=total_iterations,
                                item=self._pass_item(pass_items, iteration_index),
                            ),
                        )
                    )
                    for iteration_index, flow_name, node_name_mappings in deserialized_flows
                ]
                try:
                    iteration_task_results = await self._run_iteration_tasks_until_early_termination(iteration_tasks)
                except asyncio.CancelledError:
                    for task in iteration_tasks:
                        task.cancel()
                    # Let every iteration finish unwinding (tearing down its isolated machine) before the
                    # finally deletes the flows out from under them.
                    await asyncio.gather(*iteration_tasks, return_exceptions=True)
                    raise

                # Step 5: Collect successful and failed iterations
                successful_iterations = []
                failed_iteration_indices = []
                iteration_failures: list[failure_trees.IterationFailure] = []

                for idx, result in enumerate(iteration_task_results):
                    if isinstance(result, asyncio.CancelledError):
                        # Only a sibling ending the loop early cancels an iteration here; the flow's
                        # own cancellation raised above. Recursion is currently the only cause.
                        failed_iteration_indices.append(idx)
                        iteration_failures.append(
                            failure_trees.iteration_failure_from_cancellation(end_loop_node.name, idx)
                        )
                        continue
                    if isinstance(result, Exception):
                        # Exception doesn't include iteration_index, use enumerate index
                        # A task that raised returned no outcome, so there is no failure tree to carry.
                        failed_iteration_indices.append(idx)
                        iteration_failures.append(
                            failure_trees.IterationFailure(iteration_index=idx, detail=str(result))
                        )
                        continue
                    if isinstance(result, failure_trees.IterationOutcome):
                        if result.succeeded:
                            successful_iterations.append(result.iteration_index)
                        else:
                            failed_iteration_indices.append(result.iteration_index)
                            iteration_failures.append(
                                failure_trees.IterationFailure(
                                    iteration_index=result.iteration_index,
                                    detail=result.detail or "The iteration reported failure without a reason.",
                                    failure_tree=result.failure_tree,
                                )
                            )

                if failed_iteration_indices:
                    loop_failure = failure_trees.loop_failure_from_iterations(
                        end_loop_node.name, total_iterations, iteration_failures
                    )
                    # A workflow nested too deeply is not a partial result to carry on with: raising lets each
                    # level above cancel its own siblings and report it, instead of re-running the tree.
                    if failure_trees.has_early_termination(loop_failure):
                        raise FailureTreeError(loop_failure, failure_trees.render_loop_message(loop_failure))
                    logger.warning(
                        "Loop execution: %d of %d parallel iterations failed. Results will contain None for failed "
                        "iterations.\n%s",
                        len(failed_iteration_indices),
                        total_iterations,
                        "\n".join(
                            failure_trees.format_iteration_failure_lines(
                                iteration_failures, total_iterations=total_iterations
                            )
                        ),
                    )

                # Step 6: Extract parameter values from iterations BEFORE cleanup. An iteration that
                # exited through skip_iteration adds nothing. Every iteration has already run, so a
                # break_loop exit has nothing left to stop and its result is collected.
                end_node_mapping = self.get_node_parameter_mappings(package_result, "end")
                skipped_iteration_indices = {
                    iteration_index
                    for iteration_index, _, node_name_mappings in deserialized_flows
                    if self._get_iteration_control_action(end_loop_node, end_node_mapping, node_name_mappings)
                    == IterationControlAction.SKIP
                }
                iteration_results = self.get_parameter_values_from_iterations(
                    end_loop_node=end_loop_node,
                    deserialized_flows=[
                        flow_ref for flow_ref in deserialized_flows if flow_ref[0] not in skipped_iteration_indices
                    ],
                    package_flow_result_success=package_result,
                )
                for iteration_index in sorted(set(successful_iterations) - skipped_iteration_indices):
                    self._keep_pass_snapshot(workflow, end_loop_node.pass_snapshots, iteration_passes[iteration_index])

                # Add None values for failed iterations that didn't produce any results
                # (e.g., nested loops may fail but still produce partial output)
                for failed_idx in failed_iteration_indices:
                    if failed_idx not in iteration_results and failed_idx not in skipped_iteration_indices:
                        iteration_results[failed_idx] = None

                # Step 7: Extract last iteration values BEFORE cleanup (deleted in finally)
                last_iteration_values = self.get_last_iteration_values_for_packaged_nodes(
                    workflow,
                    deserialized_flows=deserialized_flows,
                    package_result=package_result,
                    total_iterations=total_iterations,
                )

                return iteration_results, successful_iterations, last_iteration_values
            finally:
                # Cleanup - delete every iteration flow created above, on ALL exit paths
                # (success, raise, cancellation). deserialized_flows is complete because each flow is
                # appended immediately after creation, inside this try.
                await self._delete_iteration_flows(workflow, deserialized_flows, event_manager)

    async def _run_iteration_tasks_until_early_termination(
        self, iteration_tasks: Sequence[asyncio.Future[failure_trees.IterationOutcome]]
    ) -> list[failure_trees.IterationOutcome | BaseException]:
        """Wait for every iteration task, cancelling the rest once one ends the loop early.

        Every iteration task already exists; cancelling stops those still waiting for a turn as well as those
        running. Each cancelled task is awaited, so none is still running when its flow is deleted. Results are
        in task order; a cancelled task's result is its CancelledError.
        """
        pending = set(iteration_tasks)
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            # One finished iteration ended the loop early, so the iterations still running are cancelled instead of
            # waited for.
            if any(failure_trees.task_hit_early_termination(task) for task in done):
                for task in pending:
                    task.cancel()
                break
        return await asyncio.gather(*iteration_tasks, return_exceptions=True)

    async def _execute_loop_iterations_via_subprocess(  # noqa: PLR0913, PLR0917
        self,
        package_result: PackageNodesAsSerializedFlowResultSuccess,
        total_iterations: int,
        parameter_values_per_iteration: dict[int, dict[str, Any]],
        end_loop_node: BaseIterativeEndNode | BaseIterativeNodeGroup,
        workflow_path: Path,
        workflow_result: Any,  # noqa: ARG002 - Used by wrapper methods for cleanup
        file_name_prefix: str,
        execution_type: str,
        *,
        run_sequentially: bool,
    ) -> tuple[dict[int, Any], list[int], dict[str, Any]]:
        """Execute loop iterations via subprocess (unified helper for private/cloud execution).

        This unified helper handles both sequential and parallel execution modes for
        workflows that run as subprocesses (PRIVATE or CLOUD publishers).

        Args:
            package_result: The packaged flow with parameter mappings
            total_iterations: Number of iterations to run
            parameter_values_per_iteration: Dict mapping iteration_index -> parameter values
            end_loop_node: The End Loop Node to extract results for
            workflow_path: Path to the saved/published workflow file
            workflow_result: Result from saving/publishing the workflow
            file_name_prefix: Prefix for iteration-specific file names
            execution_type: Human-readable execution mode name for logging
            run_sequentially: If True, run iterations one-at-a-time; if False, run concurrently

        Returns:
            Tuple of (iteration_results, successful_iterations, last_iteration_values)
        """
        # The passes' copies exist only in the other process, so there is nothing here to keep.
        end_loop_node.pass_snapshots.mark_ran_in_another_process()
        # if it's isolated execution, we aren't republishing it in a library.
        # So our original package is what is running, and we can count on using these mappings
        if execution_type == ISOLATED_EXECUTION:
            start_node_mapping = self.get_node_parameter_mappings(package_result, "start")
            start_node_name = start_node_mapping.node_name
        # For published libraries, we need to get the new Start Node name, based on what their registered nodes are.
        else:
            library = LibraryRegistry.get_library(execution_type)
            node_details = await self._get_workflow_start_end_nodes(library)
            start_node_type = node_details.start_flow_node_type
            node_metadata = library.get_node_metadata(start_node_type)
            start_node_name = node_metadata.display_name

        mode_str = "sequentially" if run_sequentially else "concurrently"
        logger.debug(
            "Executing %d iterations %s in %s for loop '%s'",
            total_iterations,
            mode_str,
            execution_type,
            end_loop_node.name,
        )

        try:
            if run_sequentially:
                # Execute iterations one-at-a-time
                iteration_outputs: list[tuple[int, bool, dict[str, Any] | None]] = []
                for iteration_index in range(total_iterations):
                    try:
                        flow_input = {start_node_name: parameter_values_per_iteration[iteration_index]}
                        logger.debug(
                            "Executing iteration %d/%d for loop '%s'",
                            iteration_index + 1,
                            total_iterations,
                            end_loop_node.name,
                        )

                        # Pass node for event updates if it's a SubflowNodeGroup (includes BaseIterativeNodeGroup)
                        subflow_node = end_loop_node if isinstance(end_loop_node, SubflowNodeGroup) else None
                        subprocess_result = await self._execute_subprocess(
                            published_workflow_filename=workflow_path,
                            file_name=f"{file_name_prefix}_iteration_{iteration_index}",
                            flow_input=flow_input,
                            node=subflow_node,
                        )
                        iteration_outputs.append((iteration_index, True, subprocess_result))
                    except SubprocessWebSocketUnavailableError:
                        raise
                    except Exception:
                        logger.exception("Iteration %d failed for loop '%s'", iteration_index, end_loop_node.name)
                        iteration_outputs.append((iteration_index, False, None))
            else:
                # Execute all iterations concurrently
                # Get subflow_node reference for event updates (scoped outside the closure)
                subflow_node = end_loop_node if isinstance(end_loop_node, SubflowNodeGroup) else None

                async def run_single_iteration(iteration_index: int) -> tuple[int, bool, dict[str, Any] | None]:
                    try:
                        flow_input = {start_node_name: parameter_values_per_iteration[iteration_index]}
                        logger.debug(
                            "Executing iteration %d/%d for loop '%s'",
                            iteration_index + 1,
                            total_iterations,
                            end_loop_node.name,
                        )

                        subprocess_result = await self._execute_subprocess(
                            published_workflow_filename=workflow_path,
                            file_name=f"{file_name_prefix}_iteration_{iteration_index}",
                            flow_input=flow_input,
                            node=subflow_node,
                        )
                    except SubprocessWebSocketUnavailableError:
                        raise
                    except Exception:
                        logger.exception("Iteration %d failed for loop '%s'", iteration_index, end_loop_node.name)
                        return iteration_index, False, None
                    else:
                        return iteration_index, True, subprocess_result

                iteration_tasks = [run_single_iteration(i) for i in range(total_iterations)]
                iteration_outputs = await asyncio.gather(*iteration_tasks)

            # Extract results
            iteration_results, successful_iterations, last_iteration_values = (
                self._extract_iteration_results_from_subprocess(
                    iteration_outputs=iteration_outputs,
                    package_result=package_result,
                    end_loop_node=end_loop_node,
                )
            )

            logger.debug(
                "Successfully completed %d/%d iterations %s in %s for loop '%s'",
                len(successful_iterations),
                total_iterations,
                mode_str,
                execution_type,
                end_loop_node.name,
            )

            return iteration_results, successful_iterations, last_iteration_values
        finally:
            # Cleanup handled by wrapper methods
            pass

    async def _execute_loop_iterations_sequentially_private(
        self,
        package_result: PackageNodesAsSerializedFlowResultSuccess,
        total_iterations: int,
        parameter_values_per_iteration: dict[int, dict[str, Any]],
        end_loop_node: BaseIterativeEndNode | BaseIterativeNodeGroup,
    ) -> tuple[dict[int, Any], list[int], dict[str, Any]]:
        """Execute loop iterations sequentially in private subprocesses (no cloud publishing)."""
        workflow_path, workflow_result = await self._save_workflow_file_for_loop(
            end_loop_node=end_loop_node,
            package_result=package_result,
        )
        sanitized_loop_name = end_loop_node.name.replace(" ", "_")
        file_name_prefix = f"{sanitized_loop_name}_private_sequential_loop_flow"

        try:
            return await self._execute_loop_iterations_via_subprocess(
                package_result=package_result,
                total_iterations=total_iterations,
                parameter_values_per_iteration=parameter_values_per_iteration,
                end_loop_node=end_loop_node,
                workflow_path=workflow_path,
                workflow_result=workflow_result,
                file_name_prefix=file_name_prefix,
                execution_type=ISOLATED_EXECUTION,
                run_sequentially=True,
            )
        finally:
            try:
                await self._delete_workflow(workflow_path=workflow_path)
            except Exception as e:
                logger.warning("Failed to cleanup workflow file: %s", e)

    async def _execute_loop_iterations_privately(
        self,
        package_result: PackageNodesAsSerializedFlowResultSuccess,
        total_iterations: int,
        parameter_values_per_iteration: dict[int, dict[str, Any]],
        end_loop_node: BaseIterativeEndNode | BaseIterativeNodeGroup,
    ) -> tuple[dict[int, Any], list[int], dict[str, Any]]:
        """Execute loop iterations in parallel via private subprocesses (no cloud publishing)."""
        workflow_path, workflow_result = await self._save_workflow_file_for_loop(
            end_loop_node=end_loop_node,
            package_result=package_result,
        )
        sanitized_loop_name = end_loop_node.name.replace(" ", "_")
        file_name_prefix = f"{sanitized_loop_name}_private_loop_flow"

        try:
            return await self._execute_loop_iterations_via_subprocess(
                package_result=package_result,
                total_iterations=total_iterations,
                parameter_values_per_iteration=parameter_values_per_iteration,
                end_loop_node=end_loop_node,
                workflow_path=workflow_path,
                workflow_result=workflow_result,
                file_name_prefix=file_name_prefix,
                execution_type=ISOLATED_EXECUTION,
                run_sequentially=False,
            )
        finally:
            try:
                await self._delete_workflow(workflow_path=workflow_path)
            except Exception as e:
                logger.warning("Failed to cleanup workflow file: %s", e)

    async def _save_workflow_file_for_loop(
        self,
        end_loop_node: BaseIterativeEndNode | BaseIterativeNodeGroup,
        package_result: PackageNodesAsSerializedFlowResultSuccess,
    ) -> tuple[Path, Any]:
        """Save workflow file for loop execution.

        Args:
            end_loop_node: The end loop node
            package_result: The packaged flow

        Returns:
            Tuple of (workflow_path, workflow_result)
        """
        workflow = end_loop_node._require_workflow()
        sanitized_loop_name = end_loop_node.name.replace(" ", "_")
        file_name = f"{sanitized_loop_name}_private_loop_flow"

        workflow_file_request = SaveWorkflowFileFromSerializedFlowRequest(
            file_name=file_name,
            serialized_flow_commands=package_result.serialized_flow_commands,
            workflow_shape=package_result.workflow_shape,
        )

        workflow_result = await workflow.ahandle_request(workflow_file_request)
        if not isinstance(workflow_result, SaveWorkflowFileFromSerializedFlowResultSuccess):
            msg = f"Failed to save workflow file for private loop execution: {workflow_result.result_details}"
            raise TypeError(msg)

        workflow_path = Path(workflow_result.file_path)
        logger.debug("Saved workflow to '%s'", workflow_path)

        return workflow_path, workflow_result

    def _extract_iteration_results_from_subprocess(
        self,
        iteration_outputs: list[tuple[int, bool, dict[str, Any] | None]],
        package_result: PackageNodesAsSerializedFlowResultSuccess,
        end_loop_node: BaseIterativeEndNode | BaseIterativeNodeGroup,
    ) -> tuple[dict[int, Any], list[int], dict[str, Any]]:
        """Extract results from subprocess iteration outputs.

        Args:
            iteration_outputs: List of (iteration_index, success, subprocess_result) tuples
            package_result: The packaged flow
            end_loop_node: The end loop node

        Returns:
            Tuple of (iteration_results, successful_iterations, last_iteration_values)
        """
        workflow = end_loop_node._require_workflow()
        successful_iterations = []
        iteration_subprocess_outputs = {}

        for iteration_index, success, subprocess_result in iteration_outputs:
            if success and subprocess_result is not None:
                successful_iterations.append(iteration_index)
                iteration_subprocess_outputs[iteration_index] = subprocess_result

        # Extract the actual result values from subprocess outputs
        end_node_mapping = self.get_node_parameter_mappings(package_result, "end")
        end_node_param_mappings = end_node_mapping.parameter_mappings

        # Find which EndFlow parameter corresponds to new_item_to_add
        list_connections_request = ListConnectionsForNodeRequest(node_name=end_loop_node.name)
        list_connections_result = workflow.handle_request(list_connections_request)

        endflow_param_name = None
        if isinstance(list_connections_result, ListConnectionsForNodeResultSuccess):
            endflow_param_name = self._find_endflow_param_for_end_loop_node(
                workflow, list_connections_result.incoming_connections, end_node_param_mappings
            )

        # Extract iteration results from subprocess outputs. A failed iteration is recorded as None,
        # as the local parallel path does, so the results list keeps its place.
        iteration_results: dict[int, Any] = {}
        for iteration_index, success, subprocess_result in iteration_outputs:
            if not success or subprocess_result is None:
                iteration_results[iteration_index] = None
        for iteration_index in successful_iterations:
            subprocess_result = iteration_subprocess_outputs[iteration_index]
            parameter_output_values = self._extract_parameter_output_values(subprocess_result)

            if endflow_param_name and endflow_param_name in parameter_output_values:
                iteration_results[iteration_index] = parameter_output_values[endflow_param_name]

        # Get last iteration values from the last successful iteration
        last_iteration_values = {}
        if successful_iterations:
            last_iteration_index = max(successful_iterations)
            last_subprocess_result = iteration_subprocess_outputs[last_iteration_index]
            last_iteration_values = self._extract_parameter_output_values(last_subprocess_result)

        return iteration_results, successful_iterations, last_iteration_values

    async def _execute_loop_iterations_sequentially_via_publisher(
        self,
        package_result: PackageNodesAsSerializedFlowResultSuccess,
        total_iterations: int,
        parameter_values_per_iteration: dict[int, dict[str, Any]],
        end_loop_node: BaseIterativeEndNode | BaseIterativeNodeGroup,
        execution_type: str,
    ) -> tuple[dict[int, Any], list[int], dict[str, Any]]:
        """Execute loop iterations sequentially via cloud publisher (Deadline Cloud, etc.)."""
        workflow = end_loop_node._require_workflow()
        try:
            library = LibraryRegistry.get_library(name=execution_type)
        except KeyError:
            msg = f"Could not find library for execution environment {execution_type}"
            raise RuntimeError(msg)  # noqa: B904

        library_name = library.get_library_data().name
        sanitized_loop_name = end_loop_node.name.replace(" ", "_")
        file_name_prefix = f"{sanitized_loop_name}_{library_name.replace(' ', '_')}_sequential_loop_flow"

        # Pass node for publishing progress events if it's a SubflowNodeGroup
        publish_node = end_loop_node if isinstance(end_loop_node, SubflowNodeGroup) else None
        published_workflow_filename, workflow_result = await self._publish_workflow_for_loop_execution(
            workflow,
            package_result=package_result,
            library_name=library_name,
            file_name=file_name_prefix,
            node=publish_node,
        )

        try:
            return await self._execute_loop_iterations_via_subprocess(
                package_result=package_result,
                total_iterations=total_iterations,
                parameter_values_per_iteration=parameter_values_per_iteration,
                end_loop_node=end_loop_node,
                workflow_path=Path(published_workflow_filename),
                workflow_result=workflow_result,
                file_name_prefix=file_name_prefix,
                execution_type=execution_type,
                run_sequentially=True,
            )
        finally:
            await self._cleanup_published_workflows(
                workflow_result=workflow_result,
                published_workflow_filename=published_workflow_filename,
            )

    async def _execute_loop_iterations_via_publisher(
        self,
        package_result: PackageNodesAsSerializedFlowResultSuccess,
        total_iterations: int,
        parameter_values_per_iteration: dict[int, dict[str, Any]],
        end_loop_node: BaseIterativeEndNode | BaseIterativeNodeGroup,
        execution_type: str,
    ) -> tuple[dict[int, Any], list[int], dict[str, Any]]:
        """Execute loop iterations in parallel via cloud publisher (Deadline Cloud, etc.)."""
        workflow = end_loop_node._require_workflow()
        try:
            library = LibraryRegistry.get_library(name=execution_type)
        except KeyError:
            msg = f"Could not find library for execution environment {execution_type}"
            raise RuntimeError(msg)  # noqa: B904

        library_name = library.get_library_data().name
        sanitized_loop_name = end_loop_node.name.replace(" ", "_")
        file_name_prefix = f"{sanitized_loop_name}_{library_name.replace(' ', '_')}_loop_flow"

        # Pass node for publishing progress events if it's a SubflowNodeGroup
        publish_node = end_loop_node if isinstance(end_loop_node, SubflowNodeGroup) else None
        published_workflow_filename, workflow_result = await self._publish_workflow_for_loop_execution(
            workflow,
            package_result=package_result,
            library_name=library_name,
            file_name=file_name_prefix,
            node=publish_node,
        )

        try:
            return await self._execute_loop_iterations_via_subprocess(
                package_result=package_result,
                total_iterations=total_iterations,
                parameter_values_per_iteration=parameter_values_per_iteration,
                end_loop_node=end_loop_node,
                workflow_path=Path(published_workflow_filename),
                workflow_result=workflow_result,
                file_name_prefix=file_name_prefix,
                execution_type=library_name,
                run_sequentially=False,
            )
        finally:
            await self._cleanup_published_workflows(
                workflow_result=workflow_result,
                published_workflow_filename=published_workflow_filename,
            )

    async def _publish_workflow_for_loop_execution(
        self,
        workflow: WorkflowRuntime,
        package_result: PackageNodesAsSerializedFlowResultSuccess,
        library_name: str,
        file_name: str,
        node: BaseNode | None = None,
    ) -> tuple[Path, Any]:
        """Save and publish workflow for loop execution via publisher.

        Args:
            workflow: The workflow the nodes are in.
            package_result: The packaged flow
            library_name: Name of the library to publish to
            file_name: Base file name for the workflow
            node: Optional node to receive publishing progress events

        Returns:
            Tuple of (published_workflow_filename, workflow_result)
        """
        workflow_file_request = SaveWorkflowFileFromSerializedFlowRequest(
            file_name=file_name,
            serialized_flow_commands=package_result.serialized_flow_commands,
            workflow_shape=package_result.workflow_shape,
        )

        workflow_result = await workflow.ahandle_request(workflow_file_request)
        if not isinstance(workflow_result, SaveWorkflowFileFromSerializedFlowResultSuccess):
            msg = f"Failed to save workflow file for loop: {workflow_result.result_details}"
            raise RuntimeError(msg)  # noqa: TRY004 - This is a runtime failure, not a type validation error

        # Publish to the library
        published_workflow_filename = await self._publish_library_workflow(
            workflow_result, library_name, file_name, node=node
        )

        logger.info("Successfully published workflow to '%s'", published_workflow_filename)

        return published_workflow_filename, workflow_result

    async def _cleanup_published_workflows(
        self,
        workflow_result: Any,
        published_workflow_filename: Path,
    ) -> None:
        """Clean up published workflow files.

        Args:
            workflow_result: The workflow result containing metadata
            published_workflow_filename: Path to the published workflow file
        """
        try:
            await self._delete_workflow(workflow_path=Path(workflow_result.file_path))
            await self._delete_workflow(workflow_path=published_workflow_filename)
        except Exception as e:
            logger.warning("Failed to cleanup workflow files: %s", e)

    def _extract_parameter_output_values(self, subprocess_result: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """Merge the output values of every end node in a subprocess result."""
        parameter_output_values = {}
        for end_node_values in subprocess_result.values():
            parameter_output_values.update(end_node_values)
        return parameter_output_values

    def _remove_packaged_nodes_from_queue(
        self, workflow: WorkflowRuntime, packaged_node_names: set[str], replacement_node_name: str
    ) -> None:
        """Remove nodes from global flow queue after they've been packaged for loop execution.

        When nodes are packaged for For Each loops, they will be deserialized into separate
        flow instances. We need to remove them from the global queue to prevent them from
        being executed in the main flow while also being copied into loop iterations.

        A packaged node can still have a data consumer outside the package (a loose sink, or a
        node pulled in only because it reads one of these nodes). Dropping the packaged node from
        a network drops that edge too, so the consumer's in-degree reaches zero and it can run
        before this node's real value is copied back onto ``replacement_node_name`` (the node that
        stays in the outer DAG standing in for the whole package -- the loop's End node, or the
        group node itself). Re-pointing the edge at that stand-in instead keeps the consumer
        waiting until the copy-back has happened.

        Args:
            workflow: The workflow the nodes are in.
            packaged_node_names: Set of node names that were packaged
            replacement_node_name: The node left in the outer DAG to carry packaged nodes'
                outside-facing data edges once the package's real values land on it
        """
        flows = workflow.flows
        node_manager = self.engine.node_manager

        # Get the nodes from the names
        packaged_nodes = set()
        for node_name in packaged_node_names:
            node = node_manager.get_node_by_name_in(workflow, node_name)
            if node:
                packaged_nodes.add(node)

        # Remove matching queue items from global queue
        items_to_remove = [item for item in flows.global_flow_queue.queue if item.node in packaged_nodes]

        for item in items_to_remove:
            flows.global_flow_queue.queue.remove(item)

        # Remove from DAG builder to prevent parallel execution in parent flow
        dag_builder = flows.global_dag_builder
        if dag_builder:
            for node_name in packaged_node_names:
                # Remove from node_to_reference
                if node_name in dag_builder.node_to_reference:
                    dag_builder.node_to_reference.pop(node_name)

            for network in list(dag_builder.graphs.values()):
                self._redirect_packaged_edges_and_remove(network, packaged_node_names, replacement_node_name)

    @staticmethod
    def _redirect_packaged_edges_and_remove(
        network: DirectedGraph, packaged_node_names: set[str], replacement_node_name: str
    ) -> None:
        """Drop every packaged node from one network, keeping its outside-facing edges alive.

        An outside consumer's edge from a packaged node is re-pointed to `replacement_node_name`
        instead of being dropped, so the consumer still waits for the real value. An edge whose
        successor is the replacement node itself is left alone rather than turned into a self-loop
        that would never clear -- that is simply the replacement node's own existing dependency.
        """
        for node_name in packaged_node_names:
            if node_name not in network.nodes():
                continue
            for successor in network.get_successors(node_name):
                if successor in packaged_node_names or successor == replacement_node_name:
                    continue
                network.add_edge(replacement_node_name, successor)
            network.remove_node(node_name)

    def _apply_parameter_values_to_node(
        self,
        node: BaseNode,
        parameter_output_values: dict[str, Any],
        package_result: PackageNodesAsSerializedFlowResultSuccess,
    ) -> None:
        """Apply deserialized parameter values back to the node.

        Sets parameter values on the node and updates parameter_output_values dictionary.
        Uses parameter_name_mappings from package_result to map packaged parameters back to original nodes.
        Works for both single-node and multi-node packages (SubflowNodeGroup).
        """
        workflow = node._require_workflow()
        # If the packaged flow fails, the End Flow Node in the library published workflow will have entered from 'failed'
        if "failed" in parameter_output_values and parameter_output_values["failed"] == CONTROL_INPUT_PARAMETER:
            msg = f"Failed to execute node: {node.name}, with exception: {parameter_output_values.get('result_details', 'No result details were returned.')}"
            raise RuntimeError(msg)

        # Use parameter mappings to apply values back to original nodes
        # Output values come from the End node (index 1 in the list)
        end_node_mapping = self.get_node_parameter_mappings(package_result, "end")
        end_node_param_mappings = end_node_mapping.parameter_mappings

        for param_name, param_value in parameter_output_values.items():
            # Check if this parameter has a mapping in the End node
            if param_name not in end_node_param_mappings:
                continue

            original_node_param = end_node_param_mappings[param_name]
            target_node_name = original_node_param.node_name
            target_param_name = original_node_param.parameter_name

            # Determine the target node - if this is a SubflowNodeGroup, look up the child node
            if isinstance(node, SubflowNodeGroup):
                if target_node_name not in node.nodes:
                    logger.warning(
                        "Node '%s' not found in SubflowNodeGroup '%s', skipping value application",
                        target_node_name,
                        node.name,
                    )
                    continue
                target_node = node.nodes[target_node_name]
            else:
                target_node = node

            # Get the parameter from the target node
            target_param = target_node.get_parameter_by_name(target_param_name)
            if target_param is None:
                logger.warning(
                    "Parameter '%s' not found on node '%s', skipping value application",
                    target_param_name,
                    target_node_name,
                )
                continue

            # Set the value on the target node
            # Provide source node/parameter to bypass connection conflict validation
            # These values are coming from execution results, treat as upstream values
            if target_param.type != ParameterTypeBuiltin.CONTROL_TYPE:
                # Skip the request entirely when the parameter holds a {VAR} template:
                # param_value is the resolved text, and the handler would route it into
                # parameter_values, destroying the template the user typed rather than
                # merely hiding it. The output write below still hands downstream nodes
                # the resolved value.
                #
                # is_output=True is not a substitute for skipping. The handler gates
                # unresolve_future_nodes on `modified`, and for an output write that is
                # only true when the key *already* held a different value; an absent key
                # yields False. parallel_resolution calls parameter_output_values
                # .silent_clear() before executing a node, so the key is routinely absent
                # and downstream invalidation would quietly stop firing on this path.
                if target_node.should_preserve_stored_template(target_param_name, param_value):
                    self._unresolve_future_nodes_for_skipped_write(target_node, target_param_name)
                else:
                    self.engine.node_manager.on_set_parameter_value_request(
                        SetParameterValueRequest(
                            node_name=target_node_name,
                            parameter_name=target_param_name,
                            value=param_value,
                            incoming_connection_source_node_name=node.name,
                            incoming_connection_source_parameter_name=target_param_name,
                        ),
                        workflow,
                    )
            target_node.parameter_output_values[target_param_name] = param_value

            logger.debug(
                "Set parameter '%s' on node '%s' to value: %s",
                target_param_name,
                target_node_name,
                param_value,
            )

    def _unresolve_future_nodes_for_skipped_write(self, target_node: BaseNode, target_param_name: str) -> None:
        """Invalidate downstream nodes for a copy-back that bypassed the request handler.

        ``SetParameterValueRequest`` unresolves future nodes whenever the value it set
        actually changed. Preserving a {VAR} template means not sending that request,
        so the same bookkeeping has to happen here or downstream nodes keep stale
        results from before the group ran.

        Unconditional, because the request this stands in for was too: the handler
        compares the *stored* value, and on this path that is the template while the
        value is the resolved text (``_differs`` is a precondition of
        ``should_preserve_stored_template``), so it always saw a change. Skipping when
        the resolved output happens to match the previous run's would be a new
        optimisation, and getting it wrong leaves a node resolved against stale input.

        Two other things the handler's ``modified`` flag drives are not reproduced.
        ``make_node_unresolved`` on the target would be overwritten immediately -- the
        resolution machine marks the node RESOLVED once the executor returns. The
        downstream property pass-through is redundant because delivery is pull-based:
        ``collect_values_from_upstream_nodes`` re-reads upstream
        ``parameter_output_values`` before each node runs.
        """
        workflow = target_node._require_workflow()
        try:
            workflow.flows.connections.unresolve_future_nodes(target_node)
        except Exception:
            logger.warning(
                "Could not unresolve nodes downstream of '%s' after preserving the variable template on '%s'",
                target_node.name,
                target_param_name,
                exc_info=True,
            )

    def _apply_last_iteration_to_packaged_nodes(
        self,
        workflow: WorkflowRuntime,
        last_iteration_values: dict[str, Any],
        package_result: PackageNodesAsSerializedFlowResultSuccess,
    ) -> None:
        """Apply last iteration values to the original packaged nodes in main flow.

        After parallel loop execution, this sets the final state of each packaged node
        to match the last iteration's execution results. This is important for nodes that
        output values or produce artifacts during loop execution.

        Args:
            workflow: The workflow the nodes are in.
            last_iteration_values: Dict mapping sanitized End node parameter names to values
            package_result: PackageNodesAsSerializedFlowResultSuccess containing parameter mappings and node names
        """
        if not last_iteration_values:
            logger.debug("No last iteration values to apply to packaged nodes")
            return

        # Get End node parameter mappings (index 1 in the list)
        end_node_mapping = self.get_node_parameter_mappings(package_result, "end")
        end_node_param_mappings = end_node_mapping.parameter_mappings

        node_manager = self.engine.node_manager

        # For each parameter in the End node, map it back to the original node and set the value
        for sanitized_param_name, param_value in last_iteration_values.items():
            # Check if this parameter has a mapping in the End node
            if sanitized_param_name not in end_node_param_mappings:
                continue

            original_node_param = end_node_param_mappings[sanitized_param_name]
            target_node_name = original_node_param.node_name
            target_param_name = original_node_param.parameter_name

            # Get the original packaged node in the main flow
            try:
                target_node = node_manager.get_node_by_name_in(workflow, target_node_name)
            except Exception:
                logger.warning(
                    "Could not find packaged node '%s' in main flow to apply last iteration values", target_node_name
                )
                continue

            # Get the parameter from the target node
            target_param = target_node.get_parameter_by_name(target_param_name)

            # Skip if parameter not found or is special parameter
            if target_param is None:
                logger.debug("Skipping missing parameter '%s' on node '%s'", target_param_name, target_node_name)
                continue

            # Skip control parameters
            if target_param.type == ParameterTypeBuiltin.CONTROL_TYPE:
                logger.debug("Skipping control parameter '%s' on node '%s'", target_param_name, target_node_name)
                continue

            # Set the value on the target node.
            #
            # Skip the stored-value write when the parameter holds a {VAR} template:
            # param_value is the last iteration's resolved text, and writing it into
            # parameter_values would destroy the template the user typed rather than
            # merely hiding it. The output value below still reflects the last
            # iteration for downstream consumers and artifacts.
            #
            # Skip it as well for a list whose rows are connected to other nodes. A whole
            # list written to a node becomes its rows, and replacing a connected row would
            # remove its connection, which the list refuses. Those rows belong to their
            # connections; the output value below still carries the iteration's list.
            #
            # And for a list connected to as a whole: the value here is the connected items
            # followed by the list's own entries, and storing it as the connected value would
            # read the entries twice, and save them twice. The connection is checked itself, since
            # a body node the loop never fed holds no stored value yet on the first run.
            preserves_template = target_node.should_preserve_stored_template(target_param_name, param_value)
            rows_are_connected = target_node._list_rows.has_connected_rows(target_param)
            whole_list_is_connected = isinstance(
                target_param, ParameterList
            ) and target_node._param_has_incoming_connection(target_param.name)
            if not preserves_template and not rows_are_connected and not whole_list_is_connected:
                target_node.set_parameter_value(target_param_name, param_value)
            target_node.parameter_output_values[target_param_name] = param_value

            logger.debug(
                "Applied last iteration value to packaged node '%s' parameter '%s'",
                target_node_name,
                target_param_name,
            )

        logger.debug(
            "Successfully applied %d parameter values from last iteration to packaged nodes",
            len(last_iteration_values),
        )

    async def _delete_workflow(self, workflow_path: Path) -> None:
        workflow = self.engine.workflow_registry.find_by_path(workflow_path)
        if workflow is None:
            # Register the workflow so DeleteWorkflowRequest can find and remove it.
            # A subprocess may have registered it in its own process but not in the main process.
            # Unlisted: it is registered only to be deleted.
            load_workflow_metadata_request = LoadWorkflowMetadata(file_name=workflow_path.name)
            result = await self.engine.ahandle_request(load_workflow_metadata_request)
            if not isinstance(result, LoadWorkflowMetadataResultSuccess):
                logger.debug("Could not read workflow '%s' to clean it up: %s", workflow_path, result.result_details)
                return
            try:
                workflow = self.engine.workflow_registry.register_file(workflow_path, result.metadata, listed=False)
            except ValueError as err:
                logger.debug("Could not register workflow '%s' to clean it up: %s", workflow_path, err)
                return

        delete_request = DeleteWorkflowRequest(workflow_id=workflow.workflow_id)
        delete_result = await self.engine.ahandle_request(delete_request)
        if not isinstance(delete_result, DeleteWorkflowResultFailure):
            logger.debug(
                "Cleanup result for workflow '%s': %s",
                workflow.name,
                delete_result.result_details,
            )

    async def _get_storage_backend(self) -> StorageBackend:
        storage_backend_str = self.engine.config_manager.get_config_value("storage_backend")
        # Convert string to StorageBackend enum
        try:
            storage_backend = StorageBackend(storage_backend_str)
        except ValueError:
            storage_backend = StorageBackend.LOCAL
        return storage_backend

    @staticmethod
    def _pass_item(pass_items: Sequence[Any], index: int) -> Any:
        """The item of the pass at `index`, or None when the loop has fewer items than passes."""
        if index < len(pass_items):
            return pass_items[index]
        return None
