"""The artifact capture hook: how provenance capture plugs into the engine's file writes.

The engine records no provenance itself. An application installs one `ArtifactCaptureHook` with
`EventManager.set_artifact_capture_hook`, and `FileWriter.on_write_file_request` calls it around each
write whose request carries `ProvenanceContent` or sidecar `file_metadata`. With no hook installed
the write behaves as if it carried neither.

A save the hook plans a record for never keeps its file without that record: if the record can't
be planned or written, the save fails with `provenance_write_failed`. Capture is interleaved with
the write rather than run after it, because a failed capture must stop an overwrite before it
replaces the prior file, or remove a file the write just created. The order of calls for one write:

1. `plan_capture`, before any bytes move. None records nothing; an exception fails the save. The
   plan names the id the record will be written under.
2. `capture_artifact_save`, before the replace for an overwrite, and after the write otherwise.
3. `rollback_capture`, once, when the save does not keep its file after `capture_artifact_save` was
   called: the capture failed, raised or was cancelled, or the write after it failed or was
   cancelled before its bytes landed.

Rollback finds the record from the plan's `record_id` and the write's facts alone, never from the
capture's result, so it also removes a record that was written by a capture that then reported a
failure, raised, or never returned. A record that was never written makes it a no-op.

A save cancelled during its write (once or repeatedly) waits for the write to finish, then keeps the
rule that no record outlives its save and no save keeps a file without its record: an overwrite
that landed keeps the record captured for it, and a new file that landed is removed before its
capture runs. A post-write capture that is cancelled removes the file the write created too, and
rolls back.

Which writes reach the hook: one whose request carries `provenance`, and one that carries only
`file_metadata` (a sidecar request). Either way, only for a file an artifact provider claims
(`ArtifactManager.artifact_kind_for_path` returns a kind); a workflow `.py` never reaches the hook.
A write with neither `provenance` nor `file_metadata` is never captured, and neither is an append:
appended bytes cannot be taken back, and the media files that get records are never appended to. A `File` or `FileDestination` built on a `MacroPath` always sends `file_metadata`, so a
hook writes its own records with a plain-path `WriteFileRequest` that sets neither.

A save from inside a loop comes from a copy of the node the artist placed, one copy per pass
(`Save Image_2` for `Save Image`). Send `GetLoopPassForNodeRequest` with the saving node's name to
learn the placed node and which pass of each loop around it made the file. A save from inside a
workflow that a Workflow node runs comes from a copy of that workflow's file, renamed where its
names were taken; the same request's `nesting` names each Workflow node around the save, outermost
first, with the workflow file, the hash of the bytes that ran and the recursion depth, and the loop
passes around each. That tells apart saves from different levels of a workflow that runs itself.

The hook is installed on the engine the artist works in. A library worker writes files in its own
engine, straight into the shared workspace, and forwards each step to that engine, whose
`WorkerManager` calls the hook with the workflow the node ran in. Such a call passes `node_values`,
because the worker's copy of the node holds the values the save was made with. The calls keep the
order above whatever order the worker's requests arrive in: `WorkerManager` captures only under a
plan it gave the same worker, and a rollback that arrives before its capture settles the save, so
the capture is refused. A worker on another computer names a file inside a project directory by its
macro path, which the hook's engine resolves to its own path for it. A file it saves outside every
project directory names no file on the hook's computer, so the hook gets a `PathOnAnotherMachine`
in place of a `Path`. See `ArtifactWriteFacts.remote_worker_engine` for the engine that ran the
node.

Hook methods are coroutines, awaited on the engine's event loop by the write handler. Send engine
requests with `workflow.ahandle_request`, and move blocking work (hashing a large file, rendering a
workflow) off the loop, or the engine serves nothing else while a record is built. Writes can run
on several loops and threads at once (a node may save from its own threads), so hook methods can be
called concurrently and any state a hook keeps must be thread-safe. An exception from a hook
method counts as that step failing; see `FileWriter` for each step.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PureWindowsPath
from typing import TYPE_CHECKING, Any, Protocol

from griptape_nodes.common.project_templates.provenance_settings import ProvenanceCapturePolicy

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from griptape_nodes.retained_mode.file_metadata.provenance import ProvenanceContent, ProvenanceWriteDetails
    from griptape_nodes.retained_mode.managers.engine_identity_manager import EngineIdentity
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime


@dataclass(frozen=True)
class ProvenanceCapturePlan:
    """What the record for one save holds, resolved before any bytes move.

    A plan that would record nothing is None instead, so `capture_policy` is never
    `no_provenance_recorded`. `record_id` is the id the hook writes this save's record under; it is
    minted with the plan so `rollback_capture` can find the record whatever the capture returned.

    Raises:
        ValueError: If `capture_policy` is `no_provenance_recorded`.
    """

    capture_policy: ProvenanceCapturePolicy
    record_id: str

    def __post_init__(self) -> None:
        if self.capture_policy == ProvenanceCapturePolicy.NO_PROVENANCE_RECORDED:
            msg = (
                f"Attempted to build a provenance capture plan. Failed because capture_policy is "
                f"'{self.capture_policy}'; a save that records nothing plans None."
            )
            raise ValueError(msg)


@dataclass(frozen=True)
class PathOnAnotherMachine:
    """A file a worker on another computer saved outside every project directory, as that computer names it.

    `machine` is that computer's network name, and `path` the absolute path the file was written to there.
    """

    machine: str
    path: str

    @property
    def name(self) -> str:
        """The file's name, read with either separator, since that computer may not use this one's."""
        return PureWindowsPath(self.path).name


@dataclass(frozen=True)
class ArtifactWriteFacts:
    """What the write pipeline knows about the artifact being captured.

    `final_file_path` is the path after the collision walk and extension coercion, or a
    `PathOnAnotherMachine` for a file a worker on another computer saved outside every project
    directory, which no path on this computer reaches.
    `content_hash` is `hash_content` of exactly the bytes that land on disk, and `size_bytes` their length.
    `extension_coerced_from` is the requested suffix when the bytes forced a rename, else None.
    `remote_worker_engine` is the engine that ran the node, when that engine is not this one: a
    library worker it runs for this engine saved the file. None when the node ran in this engine or
    in a worker this engine started: records name this engine for both.
    """

    final_file_path: Path | PathOnAnotherMachine
    content_hash: str
    size_bytes: int
    extension_coerced_from: str | None = None
    remote_worker_engine: EngineIdentity | None = None


@dataclass(frozen=True)
class ProvenanceCaptureResult:
    """Outcome of one capture attempt.

    Exactly one of three shapes:
    - skipped: `details` and `error_message` are both None (nothing recorded, not a failure)
    - success: `details` is set
    - failure: `error_message` is set, artist-readable; the write fails and quotes it
    """

    details: ProvenanceWriteDetails | None = None
    error_message: str | None = None

    @property
    def failed(self) -> bool:
        return self.error_message is not None


class ArtifactCaptureHook(Protocol):
    """Captures provenance for file writes. Installed with `EventManager.set_artifact_capture_hook`.

    `workflow` is the workflow the write resolves its paths in, or None for a write made outside
    any workflow. Send requests through `workflow.ahandle_request` so they resolve the same way.
    """

    async def plan_capture(
        self,
        provenance: ProvenanceContent,
        artifact_path: Path | PathOnAnotherMachine,
        workflow: WorkflowRuntime | None,
    ) -> ProvenanceCapturePlan | None:
        """Resolve what the record for a save to `artifact_path` holds, or None to record nothing for it.

        Return None when the current project's template has no `save_artifact_provenance`
        situation: the project has nowhere to put records. The level the project asks for is
        `resolve_capture_policy(settings, artifact_kind=ArtifactManager.artifact_kind_for_path(artifact_path))`;
        the engine calls only for paths that lookup gives a kind. For a save on another computer
        outside every project directory, `artifact_path` is a `PathOnAnotherMachine`.
        """
        raise NotImplementedError

    async def capture_artifact_save(
        self,
        facts: ArtifactWriteFacts,
        provenance: ProvenanceContent,
        plan: ProvenanceCapturePlan,
        workflow: WorkflowRuntime | None,
        *,
        node_values: Mapping[str, Any] | None = None,
    ) -> ProvenanceCaptureResult:
        """Record the save described by `facts` under `plan.record_id`. Report a failure in the result rather than raising.

        `node_values` are the producing node's parameter values by name, when the node ran somewhere
        other than `workflow` and `workflow`'s copy of it may hold older ones. The record uses them
        in place of that copy's values for the parameters they name. None means `workflow`'s node is
        current.
        """
        raise NotImplementedError

    async def rollback_capture(
        self, plan: ProvenanceCapturePlan, facts: ArtifactWriteFacts, workflow: WorkflowRuntime | None
    ) -> None:
        """Remove the record `plan.record_id` names for the save `facts` describes, if it was written. Best effort."""
        raise NotImplementedError
