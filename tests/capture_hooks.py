"""A capture hook for tests that records each call and writes a real record file through the engine.

Also registers the image artifact provider, which a test needs before any `.png` save reaches a hook.
"""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from griptape_nodes.common.project_templates.provenance_settings import ProvenanceCapturePolicy
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.artifact_events import (
    RegisterArtifactProviderRequest,
    RegisterArtifactProviderResultSuccess,
)
from griptape_nodes.retained_mode.events.os_events import ExistingFilePolicy, WriteFileRequest, WriteFileResultSuccess
from griptape_nodes.retained_mode.file_metadata.provenance import ProvenanceContent, ProvenanceWriteDetails
from griptape_nodes.retained_mode.managers.artifact_capture import (
    ArtifactWriteFacts,
    PathOnAnotherMachine,
    ProvenanceCapturePlan,
    ProvenanceCaptureResult,
)
from griptape_nodes.retained_mode.managers.artifact_providers.image.image_artifact_provider import (
    ImageArtifactProvider,
)
from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime


@dataclass
class Capture:
    """One `capture_artifact_save` call, with the artifact's on-disk content at that moment."""

    facts: ArtifactWriteFacts
    provenance: ProvenanceContent
    plan: ProvenanceCapturePlan
    node_values: Mapping[str, Any] | None
    content_on_disk: bytes | None


@dataclass
class Rollback:
    """One `rollback_capture` call."""

    plan: ProvenanceCapturePlan
    facts: ArtifactWriteFacts


@dataclass
class RecordingHook:
    """A capture hook that writes a real record file in the store, through the engine.

    Each plan names a new record id, and the record is the file `<record id>.yaml` in the store.
    Capture writes the record before it acts on `capture_error`, `raise_in_capture` or
    `cancel_in_capture`, so a failed capture leaves a record behind for rollback to remove. Set
    `plan_none` or one of the other `raise_in_*` flags to drive the remaining failure paths. Set
    `capture_held` to keep each capture from writing its record until the event is set;
    `capture_started` is set once a capture has begun.
    """

    engine: Engine
    store: Path
    plan_none: bool = False
    capture_error: str | None = None
    raise_in_plan: bool = False
    raise_in_capture: bool = False
    cancel_in_capture: bool = False
    raise_in_rollback: bool = False
    capture_held: asyncio.Event | None = None
    capture_started: asyncio.Event = field(default_factory=asyncio.Event)
    plans: list[ProvenanceContent] = field(default_factory=list)
    captures: list[Capture] = field(default_factory=list)
    rollbacks: list[Rollback] = field(default_factory=list)
    workflows: list[WorkflowRuntime | None] = field(default_factory=list)

    async def plan_capture(
        self,
        provenance: ProvenanceContent,
        artifact_path: Path | PathOnAnotherMachine,
        workflow: WorkflowRuntime | None,
    ) -> ProvenanceCapturePlan | None:
        self.plans.append(provenance)
        self.workflows.append(workflow)
        if self.raise_in_plan:
            msg = "plan exploded"
            raise RuntimeError(msg)
        if self.plan_none:
            return None
        assert isinstance(artifact_path, PathOnAnotherMachine) or artifact_path.is_absolute()
        return ProvenanceCapturePlan(
            capture_policy=ProvenanceCapturePolicy.PRODUCING_NODE_ONLY, record_id=f"record-{len(self.plans)}"
        )

    async def capture_artifact_save(
        self,
        facts: ArtifactWriteFacts,
        provenance: ProvenanceContent,
        plan: ProvenanceCapturePlan,
        workflow: WorkflowRuntime | None,
        *,
        node_values: Mapping[str, Any] | None = None,
    ) -> ProvenanceCaptureResult:
        content_on_disk = None
        if isinstance(facts.final_file_path, Path) and facts.final_file_path.exists():
            content_on_disk = facts.final_file_path.read_bytes()
        self.captures.append(
            Capture(
                facts=facts, provenance=provenance, plan=plan, node_values=node_values, content_on_disk=content_on_disk
            )
        )
        self.capture_started.set()
        if self.capture_held is not None:
            await self.capture_held.wait()
        record_path = self.record_path(plan)
        # The hook's own write carries no provenance, so it never reaches the hook again.
        result = await self.engine.ahandle_request(
            WriteFileRequest(file_path=str(record_path), content="record", existing_file_policy=ExistingFilePolicy.FAIL)
        )
        assert isinstance(result, WriteFileResultSuccess), result.result_details
        assert workflow is self.workflows[-1]
        if self.raise_in_capture:
            msg = "capture exploded"
            raise RuntimeError(msg)
        if self.cancel_in_capture:
            raise asyncio.CancelledError
        if self.capture_error is not None:
            return ProvenanceCaptureResult(error_message=self.capture_error)
        return ProvenanceCaptureResult(
            details=ProvenanceWriteDetails(
                record_id=plan.record_id,
                record_path=str(record_path),
                content_hash=facts.content_hash,
                capture_policy=plan.capture_policy,
            )
        )

    async def rollback_capture(
        self,
        plan: ProvenanceCapturePlan,
        facts: ArtifactWriteFacts,
        workflow: WorkflowRuntime | None,  # noqa: ARG002
    ) -> None:
        self.rollbacks.append(Rollback(plan=plan, facts=facts))
        if self.raise_in_rollback:
            msg = "rollback exploded"
            raise RuntimeError(msg)
        await asyncio.to_thread(self.record_path(plan).unlink, missing_ok=True)

    def record_path(self, plan: ProvenanceCapturePlan) -> Path:
        return self.store / f"{plan.record_id}.yaml"

    def records(self) -> list[str]:
        """The names of the record files in the store."""
        if not self.store.exists():
            return []
        return sorted(p.name for p in self.store.iterdir())


def register_image_provider(engine: Engine) -> None:
    """Only files an artifact provider claims reach a capture hook, and the test savers write `.png` files."""
    result = engine.handle_request(RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider))
    assert isinstance(result, RegisterArtifactProviderResultSuccess), result.result_details
