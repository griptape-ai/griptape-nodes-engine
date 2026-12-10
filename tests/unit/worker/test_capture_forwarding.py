"""The forwarded-capture requests cross the wire intact, and a forwarded path names the right file here."""

from __future__ import annotations

import platform
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from griptape_nodes.common.project_templates.provenance_settings import ProvenanceCapturePolicy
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
from griptape_nodes.retained_mode.file_metadata.provenance import (
    ProducingNodeIdentity,
    ProvenanceContent,
    ProvenanceWriteDetails,
)
from griptape_nodes.retained_mode.managers.artifact_capture import (
    ArtifactWriteFacts,
    PathOnAnotherMachine,
    ProvenanceCapturePlan,
)
from griptape_nodes.retained_mode.managers.engine_identity_manager import EngineIdentity
from griptape_nodes.worker.capture_forwarding import (
    ForwardedCaptureError,
    ForwardingArtifactCaptureHook,
    LocalArtifact,
    local_artifact,
)
from tests.simulated_worker import through_the_wire

if TYPE_CHECKING:
    from griptape_nodes.retained_mode.engine import Engine

_PLAN = ProvenanceCapturePlan(capture_policy=ProvenanceCapturePolicy.PRODUCING_NODE_ONLY, record_id="record-1")
_PROVENANCE = ProvenanceContent(producing_node=ProducingNodeIdentity(name="Saver", node_type="SaveImage"))
_ARTIFACT = ForwardedArtifactPath(path="/mnt/workspace/outputs/a.png", macro_path="{outputs}/a.png", machine="vm")
_FACTS = ForwardedWriteFacts(
    artifact=_ARTIFACT, content_hash="abc123", size_bytes=7, host_engine_name="gpu-box", extension_coerced_from=".jpg"
)


@pytest.mark.parametrize(
    "payload",
    [
        PlanForwardedCaptureRequest(provenance=_PROVENANCE, artifact=_ARTIFACT),
        PlanForwardedCaptureResultSuccess(plan=_PLAN, result_details="planned"),
        PlanForwardedCaptureResultSuccess(plan=None, result_details="not recorded"),
        PlanForwardedCaptureResultFailure(result_details="refused"),
        CaptureForwardedSaveRequest(provenance=_PROVENANCE, plan=_PLAN, facts=_FACTS, node_values={"seed": 9001}),
        CaptureForwardedSaveRequest(provenance=_PROVENANCE, plan=_PLAN, facts=_FACTS),
        CaptureForwardedSaveResultSuccess(
            details=ProvenanceWriteDetails(
                record_id="record-1",
                record_path="/store/record-1.yaml",
                content_hash="abc123",
                capture_policy=ProvenanceCapturePolicy.PRODUCING_NODE_ONLY,
            ),
            result_details="recorded",
        ),
        CaptureForwardedSaveResultFailure(result_details="the store is full"),
        RollbackForwardedCaptureRequest(plan=_PLAN, facts=_FACTS),
        RollbackForwardedCaptureResultSuccess(result_details="rolled back"),
        RollbackForwardedCaptureResultFailure(result_details="could not roll back"),
    ],
    ids=lambda payload: type(payload).__name__,
)
def test_each_request_and_result_crosses_the_wire_intact(payload: object) -> None:
    """A worker and the engine it works for rebuild each payload as the other sent it."""
    assert through_the_wire(payload) == payload


class TestAForwardedPathNamesTheFileHere:
    @pytest.mark.asyncio
    async def test_a_path_from_this_engines_own_worker_is_used_as_it_is(self, engine: Engine, tmp_path: Path) -> None:
        saved = tmp_path / "a.png"

        local = await local_artifact(
            ForwardedArtifactPath(path=str(saved), macro_path=None, machine=platform.node()), None, engine, None
        )

        assert local.path == saved
        assert local.on_another_machine is None

    @pytest.mark.parametrize(
        "path", ["C:\\Users\\artist\\renders\\a.png", "/home/artist/renders/a.png"], ids=["windows", "posix"]
    )
    @pytest.mark.asyncio
    async def test_a_path_from_a_remote_worker_is_kept_as_its_computers(self, engine: Engine, path: str) -> None:
        local = await local_artifact(
            ForwardedArtifactPath(path=path, macro_path=None, machine="another-computer"), None, engine, "serving"
        )

        assert local.path == Path("a.png")
        assert local.on_another_machine == PathOnAnotherMachine(machine="another-computer", path=path)

    @pytest.mark.asyncio
    async def test_a_remote_worker_whose_computer_shares_this_ones_name_is_still_on_another_computer(
        self, engine: Engine
    ) -> None:
        """Two computers can share a network name, so the name alone never makes a path one of this computer's."""
        local = await local_artifact(
            ForwardedArtifactPath(path="/home/artist/a.png", macro_path=None, machine=platform.node()),
            None,
            engine,
            "serving",
        )

        assert local.on_another_machine == PathOnAnotherMachine(machine=platform.node(), path="/home/artist/a.png")

    @pytest.mark.asyncio
    async def test_a_remote_worker_with_no_network_name_is_named_by_the_engine_that_runs_it(
        self, engine: Engine
    ) -> None:
        local = await local_artifact(
            ForwardedArtifactPath(path="/home/artist/a.png", macro_path=None, machine=""), None, engine, "serving"
        )

        assert local.on_another_machine == PathOnAnotherMachine(machine="serving", path="/home/artist/a.png")

    @pytest.mark.parametrize("macro_path", ["{outputs/a.png", "{no_such_directory}/a.png"], ids=["invalid", "unknown"])
    @pytest.mark.asyncio
    async def test_a_macro_path_that_does_not_resolve_here_is_refused(self, engine: Engine, macro_path: str) -> None:
        with pytest.raises(ForwardedCaptureError, match="the worker named the file by the path"):
            await local_artifact(
                ForwardedArtifactPath(path="/mnt/workspace/a.png", macro_path=macro_path, machine="vm"),
                None,
                engine,
                "serving",
            )


class TestTheFactsNameTheEngineTheNodeRanIn:
    def test_a_save_from_a_remote_worker_names_the_engine_that_runs_it(self) -> None:
        facts = LocalArtifact(path=Path("a.png")).facts(_FACTS, "serving")

        assert facts.remote_worker_engine == EngineIdentity(engine_id="serving", engine_name="gpu-box", hostname="vm")

    def test_a_save_from_this_engines_own_worker_names_no_other_engine(self) -> None:
        """A worker this engine started saves as this engine, so no other engine is named."""
        facts = LocalArtifact(path=Path("a.png")).facts(_FACTS, None)

        assert facts.remote_worker_engine is None

    @pytest.mark.asyncio
    async def test_the_worker_sends_the_name_its_engine_gave_it_with_each_save(self, engine: Engine) -> None:
        hook = ForwardingArtifactCaptureHook(engine, "artist-engine")
        ask = AsyncMock(return_value=CaptureForwardedSaveResultSuccess(details=None, result_details="recorded"))
        engine.event_manager.request_from_orchestrator = ask  # type: ignore[method-assign]

        await hook.capture_artifact_save(
            ArtifactWriteFacts(final_file_path=Path("/elsewhere/a.png"), content_hash="abc", size_bytes=3),
            _PROVENANCE,
            _PLAN,
            None,
        )

        assert ask.await_args is not None
        [request, _workflow] = ask.await_args.args
        assert request.facts.host_engine_name == "artist-engine"
