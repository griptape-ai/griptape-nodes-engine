"""Provenance capture for the files a library worker saves, recorded by the engine it works for.

A worker writes files in its own engine, straight into the shared workspace. When the engine that
started it records provenance, the worker installs `ForwardingArtifactCaptureHook`, which sends each
step of the capture to that engine as a `PlanForwardedCaptureRequest`, `CaptureForwardedSaveRequest`
or `RollbackForwardedCaptureRequest`. That engine's `WorkerManager` turns the file the worker names
into one of its own paths with `local_artifact` and calls its artifact capture hook.

A worker on another computer writes the workspace through its own path to it, so a path crosses as
its macro form when it is inside a project directory, and that engine resolves the macro to its own
path. A file saved outside every project directory on another computer reaches no file on the
engine's computer, so the hook gets it as a `PathOnAnotherMachine`. The hook also gets the
identity of the engine on that computer, which ran the node, as `remote_worker_engine`.
"""

from __future__ import annotations

import logging
import platform
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Any

from griptape_nodes.common.macro_parser import MacroSyntaxError, ParsedMacro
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
    PlanForwardedCaptureResultSuccess,
    RollbackForwardedCaptureRequest,
    RollbackForwardedCaptureResultSuccess,
)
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
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

logger = logging.getLogger("griptape_nodes")


class ForwardedCaptureError(Exception):
    """A step of a forwarded capture failed. The message is written for the artist."""


@dataclass(frozen=True)
class LocalArtifact:
    """A file a worker saved, as the engine it works for names it.

    `path` is this engine's path to the file. For a file saved on another computer outside every
    project directory it is only the file's name, and `on_another_machine` says where it really is.
    """

    path: Path
    on_another_machine: PathOnAnotherMachine | None = None

    def facts(self, forwarded: ForwardedWriteFacts, remote_worker_host: str | None) -> ArtifactWriteFacts:
        """The write facts for the hook, from what the worker's write pipeline sent.

        Args:
            forwarded: What the worker's write pipeline sent.
            remote_worker_host: The id of the engine that runs the worker, when that is another
                engine (`current_remote_worker_host`), which the facts then name as the engine
                that ran the node. None for this engine's own worker.
        """
        remote_worker_engine = None
        if remote_worker_host is not None:
            remote_worker_engine = EngineIdentity(
                engine_id=remote_worker_host,
                engine_name=forwarded.host_engine_name,
                hostname=forwarded.artifact.machine,
            )
        return ArtifactWriteFacts(
            final_file_path=self.path,
            content_hash=forwarded.content_hash,
            size_bytes=forwarded.size_bytes,
            extension_coerced_from=forwarded.extension_coerced_from,
            on_another_machine=self.on_another_machine,
            remote_worker_engine=remote_worker_engine,
        )


class ForwardingArtifactCaptureHook:
    """The artifact capture hook of a worker whose parent records provenance: each step runs on the parent.

    A failure the parent reports, or a parent that can't be asked, fails the step, so a save the
    parent can't record doesn't keep its file.

    A `CaptureForwardedSaveResultFailure` needs no rollback on the parent: its `WorkerManager`
    rolled the capture back itself, or never reached its hook. So the save's rollback after it sends
    nothing. Any other failure, such as no reply or a remote host's relay giving up, is rolled back
    from here, because the capture may still have written its record.
    """

    def __init__(self, engine: Engine, host_engine_name: str) -> None:
        """Forward captures to the engine that started this worker.

        Args:
            engine: This worker's engine.
            host_engine_name: The name of the engine that started this worker, from its hello reply.
        """
        self._engine = engine
        self._host_engine_name = host_engine_name
        # The record ids of captures the parent rolled back itself, until the save's rollback.
        self._settled_by_parent: set[str] = set()

    async def plan_capture(
        self, provenance: ProvenanceContent, artifact_path: Path, workflow: WorkflowRuntime | None
    ) -> ProvenanceCapturePlan | None:
        artifact = await self._forwarded_path(artifact_path, workflow)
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
        request = CaptureForwardedSaveRequest(
            provenance=provenance,
            plan=plan,
            facts=await self._forwarded_facts(facts, workflow),
            node_values=self._producing_node_values(provenance, workflow),
        )
        result = await self._ask_parent(request, workflow)
        if isinstance(result, CaptureForwardedSaveResultFailure):
            self._settled_by_parent.add(plan.record_id)
        if not isinstance(result, CaptureForwardedSaveResultSuccess):
            return ProvenanceCaptureResult(error_message=str(result.result_details))
        return ProvenanceCaptureResult(details=result.details)

    async def rollback_capture(
        self, plan: ProvenanceCapturePlan, facts: ArtifactWriteFacts, workflow: WorkflowRuntime | None
    ) -> None:
        if plan.record_id in self._settled_by_parent:
            self._settled_by_parent.discard(plan.record_id)
            return
        request = RollbackForwardedCaptureRequest(plan=plan, facts=await self._forwarded_facts(facts, workflow))
        result = await self._ask_parent(request, workflow)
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
            artifact=await self._forwarded_path(facts.final_file_path, workflow),
            content_hash=facts.content_hash,
            size_bytes=facts.size_bytes,
            host_engine_name=self._host_engine_name,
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


async def local_artifact(
    artifact: ForwardedArtifactPath, workflow: WorkflowRuntime | None, engine: Engine, remote_worker_host: str | None
) -> LocalArtifact:
    """The file a worker names, as this engine names it.

    Args:
        artifact: The file as the worker named it.
        workflow: The workflow the save ran in, which resolves the macro path.
        engine: This engine.
        remote_worker_host: The engine that runs the worker, when that is another engine
            (`current_remote_worker_host`). The worker is then on another computer, and a path
            outside every project directory is not a path here. None for this engine's own worker,
            which shares this computer's files.

    Raises:
        ForwardedCaptureError: The file's macro path does not resolve here.
    """
    if artifact.macro_path is not None:
        return LocalArtifact(path=await _resolve_macro(artifact.macro_path, workflow, engine))
    if remote_worker_host is None:
        return LocalArtifact(path=Path(artifact.path))
    # A computer can report an empty network name; the engine that runs the worker still names it.
    machine = artifact.machine or remote_worker_host
    # Either separator: the worker's computer may not use this one's.
    file_name = PureWindowsPath(artifact.path).name
    return LocalArtifact(
        path=Path(file_name), on_another_machine=PathOnAnotherMachine(machine=machine, path=artifact.path)
    )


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
