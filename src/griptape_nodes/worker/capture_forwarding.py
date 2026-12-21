"""Provenance capture for the files a library worker saves, recorded by the engine it works for.

A worker writes files in its own engine, straight into the shared workspace. When the engine that
started it records provenance, the worker installs `ForwardingArtifactCaptureHook`, which sends each
step of the capture to that engine as a `PlanForwardedCaptureRequest`, `CaptureForwardedSaveRequest`
or `RollbackForwardedCaptureRequest`. That engine's `WorkerManager` answers them with
`ForwardedCaptures`, which keeps each plan it gave a worker so the capture and rollback act on that
plan, and turns the file the worker names into one of its own with `local_artifact`.

A worker on another computer writes the workspace through its own path to it, so a path crosses as
its macro form when it is inside a project directory, and that engine resolves the macro to its own
path. A file saved outside every project directory on another computer reaches no file on the
engine's computer, so the hook gets it as a `PathOnAnotherMachine`.

That engine handles the steps outside the node's run, so it can't tell which node was running when
a save names none. The worker can, and names it, flagged as inferred.
"""

from __future__ import annotations

import asyncio
import logging
import platform
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING, Any

from griptape_nodes.common.macro_parser import MacroSyntaxError, ParsedMacro
from griptape_nodes.common.node_executor import current_executing_node_name
from griptape_nodes.exe_types.node_types import BaseNode
from griptape_nodes.retained_mode.events.project_events import (
    AttemptMapAbsolutePathToProjectRequest,
    AttemptMapAbsolutePathToProjectResultSuccess,
    GetPathForMacroRequest,
    GetPathForMacroResultSuccess,
)
from griptape_nodes.retained_mode.events.worker_events import (
    CaptureForwardedSaveRequest,
    CaptureForwardedSaveResultFailure,
    CaptureForwardedSaveResultSuccess,
    ForwardedArtifactPath,
    ForwardedWriteFacts,
    PlanForwardedCaptureRequest,
    PlanForwardedCaptureResultFailure,
    PlanForwardedCaptureResultSuccess,
    RollbackForwardedCaptureRequest,
    RollbackForwardedCaptureResultFailure,
    RollbackForwardedCaptureResultSuccess,
)
from griptape_nodes.retained_mode.file_metadata.provenance import ProducingNodeIdentity, ProducingNodeIdentitySource
from griptape_nodes.retained_mode.managers.artifact_capture import (
    ArtifactWriteFacts,
    PathOnAnotherMachine,
    ProvenanceCapturePlan,
    ProvenanceCaptureResult,
)
from griptape_nodes.retained_mode.managers.engine_identity_manager import EngineIdentity
from griptape_nodes.serialization.values import Unencodable, try_encode
from griptape_nodes.worker.channel import ChannelClosedError, ChannelRequestError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.events.base_events import RequestPayload, ResultPayload
    from griptape_nodes.retained_mode.file_metadata.provenance import ProvenanceContent
    from griptape_nodes.retained_mode.managers.artifact_capture import ArtifactCaptureHook
    from griptape_nodes.retained_mode.managers.event_manager import WorkerOrigin
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

logger = logging.getLogger("griptape_nodes")


class ForwardedCaptureError(Exception):
    """A step of a forwarded capture failed. The message is written for the artist."""


class ForwardingArtifactCaptureHook:
    """The artifact capture hook of a worker whose parent records provenance: each step runs on the parent.

    A failure the parent reports, or a parent that can't be asked, fails the step, so a save the
    parent can't record doesn't keep its file. The save's rollback is always sent: the parent
    answers it for a capture it already rolled back, or one it never saw, without removing anything.
    """

    def __init__(self, engine: Engine, parent_engine_name: str) -> None:
        """Forward captures to the engine that started this worker.

        Args:
            engine: This worker's engine.
            parent_engine_name: The name of the engine that started this worker, from its hello reply.
        """
        self._engine = engine
        self._parent_engine_name = parent_engine_name

    async def plan_capture(
        self,
        provenance: ProvenanceContent,
        artifact_path: Path | PathOnAnotherMachine,
        workflow: WorkflowRuntime | None,
    ) -> ProvenanceCapturePlan | None:
        provenance = _naming_the_running_node(provenance, workflow)
        artifact = await self._forwarded_path(_written_here(artifact_path), workflow)
        result = await self._ask_parent(PlanForwardedCaptureRequest(provenance=provenance, artifact=artifact), workflow)
        if not isinstance(result, PlanForwardedCaptureResultSuccess):
            raise ForwardedCaptureError(result.result_details)
        return result.plan

    async def capture_artifact_save(
        self,
        facts: ArtifactWriteFacts,
        provenance: ProvenanceContent,
        plan: ProvenanceCapturePlan,
        workflow: WorkflowRuntime | None,
        *,
        node_values: Mapping[str, Any] | None = None,  # noqa: ARG002 (the worker's own node is the current one)
    ) -> ProvenanceCaptureResult:
        provenance = _naming_the_running_node(provenance, workflow)
        request = CaptureForwardedSaveRequest(
            record_id=plan.record_id,
            provenance=provenance,
            facts=await self._forwarded_facts(facts, workflow),
            node_values=self._producing_node_values(provenance, workflow),
        )
        result = await self._ask_parent(request, workflow)
        if not isinstance(result, CaptureForwardedSaveResultSuccess):
            return ProvenanceCaptureResult(error_message=str(result.result_details))
        return ProvenanceCaptureResult(details=result.details)

    async def rollback_capture(
        self,
        plan: ProvenanceCapturePlan,
        facts: ArtifactWriteFacts,  # noqa: ARG002 (the parent rolls back with the facts its capture ran with)
        workflow: WorkflowRuntime | None,
    ) -> None:
        result = await self._ask_parent(RollbackForwardedCaptureRequest(record_id=plan.record_id), workflow)
        if not isinstance(result, RollbackForwardedCaptureResultSuccess):
            raise ForwardedCaptureError(result.result_details)

    async def _ask_parent(self, request: RequestPayload, workflow: WorkflowRuntime | None) -> ResultPayload:
        try:
            return await self._engine.event_manager.request_from_orchestrator(request, workflow)
        except (ChannelClosedError, ChannelRequestError, TimeoutError) as e:
            msg = f"the engine this worker works for could not be asked to record it: {e}"
            raise ForwardedCaptureError(msg) from e

    async def _forwarded_facts(
        self, facts: ArtifactWriteFacts, workflow: WorkflowRuntime | None
    ) -> ForwardedWriteFacts:
        return ForwardedWriteFacts(
            artifact=await self._forwarded_path(_written_here(facts.final_file_path), workflow),
            content_hash=facts.content_hash,
            size_bytes=facts.size_bytes,
            parent_engine_name=self._parent_engine_name,
            extension_coerced_from=facts.extension_coerced_from,
        )

    async def _forwarded_path(self, path: Path, workflow: WorkflowRuntime | None) -> ForwardedArtifactPath:
        """`path` with its macro form when it is inside a project directory, which the parent can resolve."""
        request = AttemptMapAbsolutePathToProjectRequest(absolute_path=path)
        if workflow is None:
            mapped = await self._engine.ahandle_request(request)
        else:
            mapped = await workflow.ahandle_request(request)
        macro_path = None
        if isinstance(mapped, AttemptMapAbsolutePathToProjectResultSuccess):
            macro_path = mapped.mapped_path
        return ForwardedArtifactPath(path=str(path), macro_path=macro_path, machine=platform.node())

    @staticmethod
    def _producing_node_values(
        provenance: ProvenanceContent, workflow: WorkflowRuntime | None
    ) -> dict[str, Any] | None:
        """The parameter values of the worker's copy of the node that made the file, as far as they can be sent.

        None when the save names no node, or the node isn't here: the record then uses the parent's values.
        """
        if provenance.producing_node is None or workflow is None:
            return None
        node = workflow.objects.get_as_type(provenance.producing_node.name, BaseNode)
        if node is None:
            return None
        values: dict[str, Any] = {}
        for parameter in node.parameters:
            if parameter.name not in node.parameter_values:
                continue
            value = node.parameter_values[parameter.name]
            encoded = try_encode(value)
            if isinstance(encoded, Unencodable):
                logger.debug(
                    "The provenance record for a save by node '%s' keeps the engine's value of parameter '%s': %s",
                    node.name,
                    parameter.name,
                    encoded.reason,
                )
                continue
            values[parameter.name] = value
        return values


class _IssuedPlanState(Enum):
    """How far the save an issued plan belongs to has got. A settled save's plan is no longer kept."""

    # Planned; the worker has not asked for the capture.
    PLANNED = auto()
    # The capture is running.
    CAPTURING = auto()
    # The capture wrote its record. A rollback can still follow, when the save then doesn't keep its file.
    CAPTURED = auto()


@dataclass
class _IssuedPlan:
    """A provenance plan this engine gave one of its workers, and how far that save has got."""

    worker: WorkerOrigin
    plan: ProvenanceCapturePlan
    state: _IssuedPlanState = _IssuedPlanState.PLANNED
    # The facts the capture ran with, once it starts. A rollback removes the record they describe.
    facts: ArtifactWriteFacts | None = None
    capture_finished: asyncio.Event = field(default_factory=asyncio.Event)
    # Set once a rollback, or a failed capture, has settled the save. A worker's end drops the plan without settling it.
    settled: bool = False


class ForwardedCaptures:
    """Records the files this engine's workers save, with its artifact capture hook, one plan at a time.

    Each plan the hook makes for a worker is kept by its `record_id` until the save settles, so a
    capture or rollback acts only on a plan that worker was given, with the plan and facts this
    engine holds rather than ones the request names. Requests can arrive in any order: a rollback
    waits for a capture that is running, and one that arrives first settles the save, so the capture
    is refused when it comes. A captured save's plan is kept until a rollback or the worker's end,
    because the worker may not have heard that the capture succeeded.

    Runs on the engine's event loop, where its requests are dispatched.
    """

    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._issued: dict[str, _IssuedPlan] = {}

    async def plan(
        self,
        request: PlanForwardedCaptureRequest,
        worker: WorkerOrigin,
        workflow: WorkflowRuntime | None,
    ) -> PlanForwardedCaptureResultSuccess | PlanForwardedCaptureResultFailure:
        """Plan the record for a file `worker` is about to save, and keep the plan for its capture."""
        hook = self._engine.event_manager.artifact_capture_hook
        if hook is None:
            return PlanForwardedCaptureResultSuccess(plan=None, result_details="This engine records no provenance.")
        try:
            artifact = await local_artifact(request.artifact, workflow, self._engine, worker)
        except ForwardedCaptureError as e:
            return PlanForwardedCaptureResultFailure(result_details=str(e))
        # Any exception from a hook method fails the step: the hook protocol says so, as FileWriter applies it.
        try:
            plan = await hook.plan_capture(request.provenance, artifact, workflow)
        except Exception as e:
            logger.exception("The artifact capture hook raised while planning provenance for '%s'", artifact)
            return PlanForwardedCaptureResultFailure(result_details=str(e))
        if plan is not None:
            self._issued[plan.record_id] = _IssuedPlan(worker=worker, plan=plan)
        return PlanForwardedCaptureResultSuccess(plan=plan, result_details=f"Planned provenance for '{artifact.name}'.")

    async def capture(
        self,
        request: CaptureForwardedSaveRequest,
        worker: WorkerOrigin,
        workflow: WorkflowRuntime | None,
    ) -> CaptureForwardedSaveResultSuccess | CaptureForwardedSaveResultFailure:
        """Write the record for a file `worker` saved under a plan it was given, removing it if the capture fails."""
        attempted = f"Attempted to write a provenance record for '{request.facts.artifact.path}'."
        issued = self._issued.get(request.record_id)
        if issued is None or issued.worker != worker:
            return CaptureForwardedSaveResultFailure(
                result_details=f"{attempted} Failed because this engine planned no such record for the worker."
            )
        if issued.state is not _IssuedPlanState.PLANNED:
            return CaptureForwardedSaveResultFailure(
                result_details=f"{attempted} Failed because the record was already captured."
            )
        # Marked before anything awaits, so a rollback arriving meanwhile waits for this capture.
        issued.state = _IssuedPlanState.CAPTURING
        try:
            return await self._capture(issued, request, workflow)
        finally:
            issued.capture_finished.set()

    async def roll_back(
        self,
        request: RollbackForwardedCaptureRequest,
        worker: WorkerOrigin,
        workflow: WorkflowRuntime | None,
    ) -> RollbackForwardedCaptureResultSuccess | RollbackForwardedCaptureResultFailure:
        """Settle a save `worker` did not keep: remove its record, or refuse the capture still to come."""
        issued = self._issued.get(request.record_id)
        if issued is not None and issued.worker != worker:
            return RollbackForwardedCaptureResultFailure(
                result_details=(
                    f"Attempted to remove the provenance record '{request.record_id}'. "
                    "Failed because another worker's save planned it."
                )
            )
        if issued is not None and issued.state is _IssuedPlanState.CAPTURING:
            await issued.capture_finished.wait()
        # A failed capture removes its own record, and another rollback may have settled it while this one waited.
        if issued is None or issued.settled:
            return RollbackForwardedCaptureResultSuccess(
                result_details=f"No provenance record '{request.record_id}' is kept."
            )
        self._settle(issued)
        if issued.state is _IssuedPlanState.PLANNED:
            return RollbackForwardedCaptureResultSuccess(
                result_details=f"Settled provenance record '{request.record_id}' before its capture, which is now refused."
            )
        return await self._remove_captured_record(issued, workflow)

    def forget_worker(self, worker_id: str) -> None:
        """Drop the plans given to a worker that has ended: no capture or rollback can come from it now."""
        for record_id in [
            record_id for record_id, issued in self._issued.items() if issued.worker.worker_id == worker_id
        ]:
            del self._issued[record_id]

    async def _capture(
        self, issued: _IssuedPlan, request: CaptureForwardedSaveRequest, workflow: WorkflowRuntime | None
    ) -> CaptureForwardedSaveResultSuccess | CaptureForwardedSaveResultFailure:
        """Run the hook's capture for a plan marked as capturing, and settle the plan if it fails."""
        attempted = f"Attempted to write a provenance record for '{request.facts.artifact.path}'."
        hook = self._engine.event_manager.artifact_capture_hook
        if hook is None:
            self._settle(issued)
            return CaptureForwardedSaveResultFailure(
                result_details=f"{attempted} Failed because the engine the worker works for stopped recording provenance."
            )
        try:
            artifact = await local_artifact(request.facts.artifact, workflow, self._engine, issued.worker)
        except ForwardedCaptureError as e:
            self._settle(issued)
            return CaptureForwardedSaveResultFailure(result_details=f"{attempted} Failed because {e}")
        facts = ArtifactWriteFacts(
            final_file_path=artifact,
            content_hash=request.facts.content_hash,
            size_bytes=request.facts.size_bytes,
            extension_coerced_from=request.facts.extension_coerced_from,
            remote_worker_engine=_remote_worker_engine(issued.worker, request.facts),
        )
        issued.facts = facts
        # Any exception from a hook method fails the step: the hook protocol says so, as FileWriter applies it.
        try:
            result = await hook.capture_artifact_save(
                facts, request.provenance, issued.plan, workflow, node_values=request.node_values
            )
        except Exception as e:
            logger.exception("The artifact capture hook raised while capturing provenance for '%s'", artifact)
            await self._roll_back_failed_capture(hook, issued, workflow)
            return CaptureForwardedSaveResultFailure(
                result_details=f"Attempted to write a provenance record for '{artifact.name}'. Failed due to: {e}"
            )
        if result.error_message is not None:
            await self._roll_back_failed_capture(hook, issued, workflow)
            return CaptureForwardedSaveResultFailure(result_details=result.error_message)
        issued.state = _IssuedPlanState.CAPTURED
        return CaptureForwardedSaveResultSuccess(
            details=result.details, result_details=f"Captured provenance for '{artifact.name}'."
        )

    async def _remove_captured_record(
        self, issued: _IssuedPlan, workflow: WorkflowRuntime | None
    ) -> RollbackForwardedCaptureResultSuccess | RollbackForwardedCaptureResultFailure:
        """Remove the record a capture wrote for a save the worker did not keep."""
        record_id = issued.plan.record_id
        attempted = f"Attempted to remove the provenance record '{record_id}'."
        if issued.facts is None:
            return RollbackForwardedCaptureResultSuccess(
                result_details=f"Provenance record '{record_id}' was never written: its capture did not reach the hook."
            )
        hook = self._engine.event_manager.artifact_capture_hook
        if hook is None:
            return RollbackForwardedCaptureResultFailure(
                result_details=f"{attempted} Failed because this engine stopped recording provenance."
            )
        # Any exception from a hook method fails the step: the hook protocol says so, as FileWriter applies it.
        try:
            await hook.rollback_capture(issued.plan, issued.facts, workflow)
        except Exception as e:
            logger.exception("The artifact capture hook raised while rolling back provenance '%s'", record_id)
            return RollbackForwardedCaptureResultFailure(result_details=f"{attempted} Failed due to: {e}")
        return RollbackForwardedCaptureResultSuccess(result_details=f"Removed provenance record '{record_id}'.")

    async def _roll_back_failed_capture(
        self, hook: ArtifactCaptureHook, issued: _IssuedPlan, workflow: WorkflowRuntime | None
    ) -> None:
        """Remove what a failed capture wrote, and settle its plan. Logged, not raised: the save fails either way."""
        self._settle(issued)
        if issued.facts is None:
            return
        try:
            await hook.rollback_capture(issued.plan, issued.facts, workflow)
        except Exception:
            logger.exception(
                "The artifact capture hook raised while rolling back provenance '%s'", issued.plan.record_id
            )

    def _settle(self, issued: _IssuedPlan) -> None:
        """Stop keeping a plan whose save has settled."""
        issued.settled = True
        if self._issued.get(issued.plan.record_id) is issued:
            del self._issued[issued.plan.record_id]


def _naming_the_running_node(provenance: ProvenanceContent, workflow: WorkflowRuntime | None) -> ProvenanceContent:
    """`provenance`, naming the node this worker is running when the save names none.

    The node is flagged `INFERRED_RESOLVING_NODE`, as a capture hook flags a node it infers. A save made
    outside any node's run, or by a node not in `workflow`, still names none.
    """
    if provenance.producing_node is not None or workflow is None:
        return provenance
    node_name = current_executing_node_name.get()
    if node_name is None:
        return provenance
    node = workflow.objects.get_as_type(node_name, BaseNode)
    if node is None:
        return provenance
    running = ProducingNodeIdentity(
        name=node_name,
        node_type=type(node).__name__,
        identity_source=ProducingNodeIdentitySource.INFERRED_RESOLVING_NODE,
    )
    return provenance.model_copy(update={"producing_node": running})


def _remote_worker_engine(worker: WorkerOrigin, forwarded: ForwardedWriteFacts) -> EngineIdentity | None:
    """The facts' `ArtifactWriteFacts.remote_worker_engine` for a save from `worker`."""
    if worker.host_engine_id is None:
        return None
    return EngineIdentity(
        engine_id=worker.host_engine_id,
        engine_name=forwarded.parent_engine_name,
        hostname=forwarded.artifact.machine,
    )


async def local_artifact(
    artifact: ForwardedArtifactPath, workflow: WorkflowRuntime | None, engine: Engine, worker: WorkerOrigin
) -> Path | PathOnAnotherMachine:
    """The file a worker names, as this engine names it.

    Args:
        artifact: The file as the worker named it.
        workflow: The workflow the save ran in, which resolves the macro path.
        engine: This engine.
        worker: The worker that saved it. One another engine runs is on another computer, and a path
            outside every project directory is not a path here; one this engine started shares this
            computer's files.

    Raises:
        ForwardedCaptureError: The file's macro path does not resolve here.
    """
    if artifact.macro_path is not None:
        return await _resolve_macro(artifact.macro_path, workflow, engine)
    if worker.host_engine_id is None:
        return Path(artifact.path)
    # A computer can report an empty network name; the engine that runs the worker still names it.
    machine = artifact.machine or worker.host_engine_id
    return PathOnAnotherMachine(machine=machine, path=artifact.path)


def _written_here(path: Path | PathOnAnotherMachine) -> Path:
    """The path a worker's own write landed at. A worker's writes are on its own computer, so always a `Path`."""
    if isinstance(path, PathOnAnotherMachine):
        msg = f"the worker was asked to forward a save on {path.machine}, which only the engine it works for records"
        raise ForwardedCaptureError(msg)
    return path


async def _resolve_macro(macro_path: str, workflow: WorkflowRuntime | None, engine: Engine) -> Path:
    try:
        parsed = ParsedMacro(macro_path)
    except MacroSyntaxError as e:
        msg = f"the worker named the file by the path '{macro_path}', which is not a valid macro path: {e}"
        raise ForwardedCaptureError(msg) from e
    request = GetPathForMacroRequest(parsed_macro=parsed, variables={})
    if workflow is None:
        resolved = await engine.ahandle_request(request)
    else:
        resolved = await workflow.ahandle_request(request)
    if not isinstance(resolved, GetPathForMacroResultSuccess):
        msg = f"the worker named the file by the path '{macro_path}', which does not resolve here: {resolved.result_details}"
        raise ForwardedCaptureError(msg)
    return resolved.absolute_path
