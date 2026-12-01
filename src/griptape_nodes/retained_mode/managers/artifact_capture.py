"""The artifact capture hook: how provenance capture plugs into the engine's file writes.

The engine records no provenance itself. An application installs one `ArtifactCaptureHook` with
`EventManager.set_artifact_capture_hook`, and `FileWriter.on_write_file_request` calls it around each
write whose request carries a `ProvenanceContent` election or sidecar `file_metadata`. With no hook
installed the write behaves as if it carried no election.

Capture is interleaved with the write rather than run after it, because the hook's answer can change
the write: a failed capture under `fail_artifact_save` stops the save before an overwrite replaces
the prior file, or removes a file the write just created. The order of calls for one write:

1. `plan_capture`, before any bytes move. None records nothing and never fails the save.
2. `preflight_capture`, only for an append under `fail_artifact_save`: appends cannot be rolled back,
   so capture is proven possible before any bytes are appended.
3. `capture_artifact_save`, before the replace for an overwrite under `fail_artifact_save`, and after
   the write otherwise.
4. `rollback_capture`, when a capture made before the write is followed by a write that fails.

Which writes reach the hook: one whose request carries `provenance`, and one that carries only
`file_metadata` (a sidecar request), which is offered with both of the project's policies. A write
with neither is never captured. A `File` or `FileDestination` built on a `MacroPath` always sends `file_metadata`,
so a hook writes its own records with a plain-path `WriteFileRequest` that sets neither.

The hook is installed on one engine's `EventManager`, so it sees only that engine's writes. A library
worker answers its file writes in its own engine, so saves from nodes running in a worker never reach
a hook installed in the parent.

The hook is called synchronously on the thread handling the write, and may issue engine requests.
Writes can run on several threads at once (a node may save from its own threads), so hook methods
can be called concurrently and any state a hook keeps must be thread-safe. An exception from a hook
method counts as that step failing; see `FileWriter` for each step.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from griptape_nodes.common.project_templates.provenance_settings import (
    ProvenanceCapturePolicy,
    ProvenanceFailurePolicy,
)

if TYPE_CHECKING:
    from pathlib import Path

    from griptape_nodes.retained_mode.file_metadata.provenance import ProvenanceContent, ProvenanceWriteDetails
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime


@dataclass(frozen=True)
class ProvenanceCapturePlan:
    """The policies resolved for one save before any bytes move.

    `capture_policy` is what the record holds; `failure_policy` decides whether a failed capture
    fails the save. Both are resolved: a plan that would record nothing is None instead, so
    `capture_policy` is never `inherit_project_policy` or `no_provenance_recorded`, and
    `failure_policy` is never `inherit_project_policy`.

    Raises:
        ValueError: If either policy is one a resolved plan never holds.
    """

    capture_policy: ProvenanceCapturePolicy
    failure_policy: ProvenanceFailurePolicy

    def __post_init__(self) -> None:
        unresolved_capture = {
            ProvenanceCapturePolicy.INHERIT_PROJECT_POLICY,
            ProvenanceCapturePolicy.NO_PROVENANCE_RECORDED,
        }
        if self.capture_policy in unresolved_capture:
            msg = (
                f"Attempted to build a provenance capture plan. Failed because capture_policy is "
                f"'{self.capture_policy}'; a plan holds a resolved policy, and a save that records nothing "
                f"plans None."
            )
            raise ValueError(msg)
        if self.failure_policy == ProvenanceFailurePolicy.INHERIT_PROJECT_POLICY:
            msg = (
                f"Attempted to build a provenance capture plan. Failed because failure_policy is "
                f"'{self.failure_policy}'; resolve it against the project before planning."
            )
            raise ValueError(msg)


@dataclass(frozen=True)
class ArtifactWriteFacts:
    """What the write pipeline knows about the artifact being captured.

    `final_file_path` is the path after the collision walk and extension coercion.
    `final_content_bytes` is exactly what lands on disk; for an append it is the whole resulting
    file, not the appended chunk, so a record's hash always covers the file's content.
    `extension_coerced_from` is the requested suffix when the bytes forced a rename, else None.
    """

    final_file_path: Path
    final_content_bytes: bytes
    append: bool = False
    extension_coerced_from: str | None = None


@dataclass(frozen=True)
class ProvenanceCaptureResult:
    """Outcome of one capture attempt.

    Exactly one of three shapes:
    - skipped: `details` and `error_message` are both None (nothing recorded, not a failure)
    - success: `details` is set
    - failure: `error_message` is set, artist-readable; the plan's failure policy decides what the
      write does with it
    """

    details: ProvenanceWriteDetails | None = None
    error_message: str | None = None

    @property
    def failed(self) -> bool:
        return self.error_message is not None


class ArtifactCaptureHook(Protocol):
    """Captures provenance for file writes. Installed with `EventManager.set_artifact_capture_hook`.

    `workflow` is the workflow the write resolves its paths in, or None for a write made outside
    any workflow. Send requests through `workflow.handle_request` so they resolve the same way.
    """

    def plan_capture(
        self, provenance: ProvenanceContent, artifact_path: Path, workflow: WorkflowRuntime | None
    ) -> ProvenanceCapturePlan | None:
        """Resolve the policies for a save to `artifact_path`, or None to record nothing for it."""
        ...

    def preflight_capture(self, artifact_path: Path, workflow: WorkflowRuntime | None) -> str | None:
        """Prove capture can succeed before an append that cannot be rolled back.

        Returns an artist-readable message that stops the save, or None when capture can go ahead.
        """
        ...

    def capture_artifact_save(
        self,
        facts: ArtifactWriteFacts,
        provenance: ProvenanceContent,
        plan: ProvenanceCapturePlan,
        workflow: WorkflowRuntime | None,
    ) -> ProvenanceCaptureResult:
        """Record the save described by `facts`. Report a failure in the result rather than raising."""
        ...

    def rollback_capture(self, details: ProvenanceWriteDetails, workflow: WorkflowRuntime | None) -> None:
        """Remove a record captured before a write that then failed. Best effort."""
        ...
