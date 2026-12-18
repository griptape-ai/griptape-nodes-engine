"""The artifact capture hook: how provenance capture plugs into the engine's file writes.

The engine records no provenance itself. An application installs one `ArtifactCaptureHook` with
`EventManager.set_artifact_capture_hook`, and `FileWriter.on_write_file_request` calls it around each
write whose request carries `ProvenanceContent` or sidecar `file_metadata`. With no hook installed
the write behaves as if it carried neither.

A save the hook plans a record for never keeps its file without that record: if the record can't
be planned or written, the save fails with `provenance_write_failed`. Capture is interleaved with
the write rather than run after it, because a failed capture must stop an overwrite before it
replaces the prior file, or remove a file the write just created. The order of calls for one write:

1. `plan_capture`, before any bytes move. None records nothing; an exception fails the save.
2. `capture_artifact_save`, before the replace for an overwrite, and after the write otherwise.
3. `rollback_capture`, when a capture made before the write is followed by a write that fails or
   is cancelled before its bytes land.

A save cancelled during its write (once or repeatedly) waits for the write to finish, then keeps the
rule that no record outlives its save and no save keeps a file without its record: an overwrite
that landed keeps the record captured for it, and a new file that landed is removed before its
capture runs. A post-write capture that is cancelled removes the file the write created too. A
capture cancelled partway must clean up any record files it wrote before re-raising.

Which writes reach the hook: one whose request carries `provenance`, and one that carries only
`file_metadata` (a sidecar request). Either way, only for a file an artifact provider claims
(`ArtifactManager.artifact_kind_for_path` returns a kind); a workflow `.py` never reaches the hook.
A write with neither `provenance` nor `file_metadata` is never captured, and neither is an append:
appended bytes cannot be taken back, and the media files that get records are never appended to. A `File` or `FileDestination` built on a `MacroPath` always sends `file_metadata`, so a
hook writes its own records with a plain-path `WriteFileRequest` that sets neither.

A save from inside a loop comes from a copy of the node the artist placed, one copy per pass
(`Save Image_2` for `Save Image`). Send `GetLoopPassForNodeRequest` with the saving node's name to
learn the placed node and which pass of each loop around it made the file. A save after a loop has
finished can send `GetLoopPassSnapshotsRequest` with the loop's name to learn what every pass of its
latest run ran with, since the copies are gone by then.

The hook is installed on one engine's `EventManager`, so it sees only that engine's writes. A library
worker answers its file writes in its own engine, so saves from nodes running in a worker never reach
a hook installed in the parent.

Hook methods are coroutines, awaited on the engine's event loop by the write handler. Send engine
requests with `workflow.ahandle_request`, and move blocking work (hashing a large file, rendering a
workflow) off the loop, or the engine serves nothing else while a record is built. Writes can run
on several loops and threads at once (a node may save from its own threads), so hook methods can be
called concurrently and any state a hook keeps must be thread-safe. An exception from a hook
method counts as that step failing; see `FileWriter` for each step.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from griptape_nodes.common.project_templates.provenance_settings import ProvenanceCapturePolicy

if TYPE_CHECKING:
    from pathlib import Path

    from griptape_nodes.retained_mode.file_metadata.provenance import ProvenanceContent, ProvenanceWriteDetails
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime


@dataclass(frozen=True)
class ProvenanceCapturePlan:
    """What the record for one save holds, resolved before any bytes move.

    A plan that would record nothing is None instead, so `capture_policy` is never
    `no_provenance_recorded`.

    Raises:
        ValueError: If `capture_policy` is `no_provenance_recorded`.
    """

    capture_policy: ProvenanceCapturePolicy

    def __post_init__(self) -> None:
        if self.capture_policy == ProvenanceCapturePolicy.NO_PROVENANCE_RECORDED:
            msg = (
                f"Attempted to build a provenance capture plan. Failed because capture_policy is "
                f"'{self.capture_policy}'; a save that records nothing plans None."
            )
            raise ValueError(msg)


@dataclass(frozen=True)
class ArtifactWriteFacts:
    """What the write pipeline knows about the artifact being captured.

    `final_file_path` is the path after the collision walk and extension coercion.
    `final_content_bytes` is exactly what lands on disk.
    `extension_coerced_from` is the requested suffix when the bytes forced a rename, else None.
    """

    final_file_path: Path
    final_content_bytes: bytes
    extension_coerced_from: str | None = None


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
        self, provenance: ProvenanceContent, artifact_path: Path, workflow: WorkflowRuntime | None
    ) -> ProvenanceCapturePlan | None:
        """Resolve what the record for a save to `artifact_path` holds, or None to record nothing for it.

        Return None when the current project's template has no `save_artifact_provenance`
        situation: the project has nowhere to put records. The level the project asks for is
        `resolve_capture_policy(settings, artifact_kind=ArtifactManager.artifact_kind_for_path(artifact_path))`;
        the engine calls only for paths that lookup gives a kind.
        """
        raise NotImplementedError

    async def capture_artifact_save(
        self,
        facts: ArtifactWriteFacts,
        provenance: ProvenanceContent,
        plan: ProvenanceCapturePlan,
        workflow: WorkflowRuntime | None,
    ) -> ProvenanceCaptureResult:
        """Record the save described by `facts`. Report a failure in the result rather than raising."""
        raise NotImplementedError

    async def rollback_capture(self, details: ProvenanceWriteDetails, workflow: WorkflowRuntime | None) -> None:
        """Remove a record captured before a write that then failed. Best effort."""
        raise NotImplementedError
