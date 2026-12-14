"""The forwarded-capture requests cross the wire intact, and a forwarded path names the right file here."""

from __future__ import annotations

import platform
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

from griptape_nodes.common.project_templates.provenance_settings import ProvenanceCapturePolicy
from griptape_nodes.exe_types.core_types import Parameter
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events import converters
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
from griptape_nodes.worker.channel import ChannelClosedError
from tests.capture_hooks import RecordingHook
from tests.simulated_worker import simulated_worker_engine, through_the_wire
from tests.unit.exe_types.mocks import MockNode
from tests.workflow_context import the_open_workflow, unsaved_workflow_open

if TYPE_CHECKING:
    from collections.abc import Iterator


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

    @pytest.mark.asyncio
    async def test_a_macro_path_resolves_in_the_workflow_the_save_ran_in(self, engine: Engine) -> None:
        with unsaved_workflow_open(engine):
            local = await local_artifact(_ARTIFACT, the_open_workflow(engine), engine, "serving")

        assert local.path == engine.config_manager.workspace_path / "outputs" / "a.png"
        assert local.on_another_machine is None

    @pytest.mark.asyncio
    async def test_a_macro_path_the_workflow_cannot_resolve_is_refused(self, engine: Engine) -> None:
        unknown = ForwardedArtifactPath(path="/mnt/a.png", macro_path="{no_such_directory}/a.png", machine="vm")

        with unsaved_workflow_open(engine), pytest.raises(ForwardedCaptureError, match="does not resolve here"):
            await local_artifact(unknown, the_open_workflow(engine), engine, "serving")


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

        with patch.object(engine.event_manager, "request_from_orchestrator", ask):
            await hook.capture_artifact_save(
                ArtifactWriteFacts(final_file_path=Path("/elsewhere/a.png"), content_hash="abc", size_bytes=3),
                _PROVENANCE,
                _PLAN,
                None,
            )

        assert ask.await_args is not None
        [request, _workflow] = ask.await_args.args
        assert request.facts.host_engine_name == "artist-engine"


@pytest.fixture
def parents_hook(engine: Engine, tmp_path: Path) -> Iterator[RecordingHook]:
    """The capture hook of the engine a worker works for, removed again after the test."""
    hook = RecordingHook(engine=engine, store=tmp_path / "store")
    engine.event_manager.set_artifact_capture_hook(hook)
    try:
        yield hook
    finally:
        engine.event_manager.set_artifact_capture_hook(None)


@pytest.fixture
def workers_hook(engine: Engine) -> Iterator[ForwardingArtifactCaptureHook]:
    """A worker's forwarding hook, whose requests reach `engine` through the channel's gate."""
    with simulated_worker_engine(engine) as worker:
        yield ForwardingArtifactCaptureHook(worker.engine, "artist-engine")


def _written(path: Path) -> ArtifactWriteFacts:
    return ArtifactWriteFacts(final_file_path=path, content_hash="abc123", size_bytes=7)


class TestAWorkersSaveIsRecordedByTheEngineItWorksFor:
    @pytest.mark.asyncio
    async def test_the_parents_hook_plans_and_records_it(
        self, parents_hook: RecordingHook, workers_hook: ForwardingArtifactCaptureHook, tmp_path: Path
    ) -> None:
        saved = tmp_path / "a.png"

        plan = await workers_hook.plan_capture(_PROVENANCE, saved, None)
        assert plan is not None
        result = await workers_hook.capture_artifact_save(_written(saved), _PROVENANCE, plan, None)

        assert result.error_message is None
        assert result.details is not None
        assert result.details.record_id == plan.record_id
        [capture] = parents_hook.captures
        assert capture.facts.final_file_path == saved
        assert parents_hook.records() == [f"{plan.record_id}.yaml"]

    @pytest.mark.asyncio
    async def test_a_save_the_worker_does_not_keep_loses_its_record(
        self, parents_hook: RecordingHook, workers_hook: ForwardingArtifactCaptureHook, tmp_path: Path
    ) -> None:
        saved = tmp_path / "a.png"
        plan = await workers_hook.plan_capture(_PROVENANCE, saved, None)
        assert plan is not None
        await workers_hook.capture_artifact_save(_written(saved), _PROVENANCE, plan, None)

        await workers_hook.rollback_capture(plan, _written(saved), None)

        assert [rollback.plan for rollback in parents_hook.rollbacks] == [plan]
        assert parents_hook.records() == []

    @pytest.mark.asyncio
    async def test_a_plan_the_parent_refuses_fails_the_save(
        self, parents_hook: RecordingHook, workers_hook: ForwardingArtifactCaptureHook, tmp_path: Path
    ) -> None:
        parents_hook.raise_in_plan = True

        with pytest.raises(ForwardedCaptureError, match="plan exploded"):
            await workers_hook.plan_capture(_PROVENANCE, tmp_path / "a.png", None)

    @pytest.mark.asyncio
    async def test_a_capture_the_parent_rolled_back_is_not_rolled_back_again(
        self, parents_hook: RecordingHook, workers_hook: ForwardingArtifactCaptureHook, tmp_path: Path
    ) -> None:
        saved = tmp_path / "a.png"
        parents_hook.capture_error = "the store is full"
        plan = await workers_hook.plan_capture(_PROVENANCE, saved, None)
        assert plan is not None

        result = await workers_hook.capture_artifact_save(_written(saved), _PROVENANCE, plan, None)
        await workers_hook.rollback_capture(plan, _written(saved), None)

        assert result.error_message == "the store is full"
        assert [rollback.plan for rollback in parents_hook.rollbacks] == [plan]
        assert parents_hook.records() == []

    @pytest.mark.asyncio
    async def test_a_rollback_the_parent_fails_fails_the_save(
        self, parents_hook: RecordingHook, workers_hook: ForwardingArtifactCaptureHook, tmp_path: Path
    ) -> None:
        saved = tmp_path / "a.png"
        parents_hook.raise_in_rollback = True
        plan = await workers_hook.plan_capture(_PROVENANCE, saved, None)
        assert plan is not None
        await workers_hook.capture_artifact_save(_written(saved), _PROVENANCE, plan, None)

        with pytest.raises(ForwardedCaptureError, match="rollback exploded"):
            await workers_hook.rollback_capture(plan, _written(saved), None)


class TestAParentThatCannotBeAsked:
    @pytest.mark.asyncio
    async def test_fails_the_plan(self, engine: Engine, tmp_path: Path) -> None:
        hook = ForwardingArtifactCaptureHook(engine, "artist-engine")
        closed = AsyncMock(side_effect=ChannelClosedError("the channel closed"))

        with (
            patch.object(engine.event_manager, "request_from_orchestrator", closed),
            pytest.raises(ForwardedCaptureError, match="could not be asked to record it: the channel closed"),
        ):
            await hook.plan_capture(_PROVENANCE, tmp_path / "a.png", None)

    @pytest.mark.asyncio
    async def test_has_the_capture_rolled_back_from_the_worker(self, engine: Engine, tmp_path: Path) -> None:
        """No reply says nothing of whether the capture wrote its record, so the save's rollback still goes."""
        hook = ForwardingArtifactCaptureHook(engine, "artist-engine")
        parent = AsyncMock(
            side_effect=[TimeoutError("no answer"), RollbackForwardedCaptureResultSuccess(result_details="rolled back")]
        )
        saved = tmp_path / "a.png"

        with patch.object(engine.event_manager, "request_from_orchestrator", parent):
            with pytest.raises(ForwardedCaptureError, match="no answer"):
                await hook.capture_artifact_save(_written(saved), _PROVENANCE, _PLAN, None)
            await hook.rollback_capture(_PLAN, _written(saved), None)

        rollback = parent.await_args_list[1].args[0]
        assert isinstance(rollback, RollbackForwardedCaptureRequest)
        assert rollback.plan == _PLAN
        assert rollback.facts.artifact.path == str(saved)


class TestWhatAWorkerSendsFromItsWorkflow:
    @pytest.mark.asyncio
    async def test_a_file_in_a_project_directory_crosses_as_its_macro_path(self, engine: Engine) -> None:
        hook = ForwardingArtifactCaptureHook(engine, "artist-engine")
        parent = AsyncMock(return_value=PlanForwardedCaptureResultSuccess(plan=_PLAN, result_details="planned"))

        with unsaved_workflow_open(engine), patch.object(engine.event_manager, "request_from_orchestrator", parent):
            workflow = the_open_workflow(engine)
            saved = engine.config_manager.workspace_path / "outputs" / "a.png"
            plan = await hook.plan_capture(_PROVENANCE, saved, workflow)

        assert plan == _PLAN
        sent = parent.await_args_list[0].args[0]
        assert isinstance(sent, PlanForwardedCaptureRequest)
        assert sent.artifact == ForwardedArtifactPath(
            path=str(saved), macro_path="{outputs}/a.png", machine=platform.node()
        )

    @pytest.mark.asyncio
    async def test_the_producing_nodes_values_go_with_the_capture_except_those_with_no_plain_form(
        self, engine: Engine, tmp_path: Path
    ) -> None:
        hook = ForwardingArtifactCaptureHook(engine, "artist-engine")
        parent = AsyncMock(return_value=CaptureForwardedSaveResultFailure(result_details="the store is full"))
        node = MockNode(name="Saver")
        for name in ("seed", "handle", "unset"):
            node.add_parameter(Parameter(name=name, output_type="any", tooltip=""))
        node.parameter_values["seed"] = 9001
        node.parameter_values["handle"] = object()

        with unsaved_workflow_open(engine), patch.object(engine.event_manager, "request_from_orchestrator", parent):
            workflow = the_open_workflow(engine)
            engine.object_manager.add_object_by_name_in(workflow, "Saver", node)
            try:
                await hook.capture_artifact_save(_written(tmp_path / "a.png"), _PROVENANCE, _PLAN, workflow)
            finally:
                workflow.objects.remove("Saver")

        sent = parent.await_args_list[0].args[0]
        assert isinstance(sent, CaptureForwardedSaveRequest)
        assert sent.node_values == {"seed": 9001}

    @pytest.mark.asyncio
    async def test_a_producing_node_not_in_the_workers_workflow_sends_no_values(
        self, engine: Engine, tmp_path: Path
    ) -> None:
        hook = ForwardingArtifactCaptureHook(engine, "artist-engine")
        parent = AsyncMock(return_value=CaptureForwardedSaveResultFailure(result_details="the store is full"))

        with unsaved_workflow_open(engine), patch.object(engine.event_manager, "request_from_orchestrator", parent):
            await hook.capture_artifact_save(
                _written(tmp_path / "a.png"), _PROVENANCE, _PLAN, the_open_workflow(engine)
            )

        assert parent.await_args_list[0].args[0].node_values is None


class TestAForwardedRequestRunsInTheParentsWorkflow:
    """A worker's runtime for a workflow of the engine it works for names that workflow; any other names none."""

    @pytest.mark.asyncio
    async def test_a_runtime_kept_for_the_parents_workflow_names_it(self, engine: Engine) -> None:
        worker = Engine()
        runtime = worker.worker_workflows.runtime_for("the-artists-workflow")
        reply = PlanForwardedCaptureResultSuccess(plan=_PLAN, result_details="planned")
        send = AsyncMock(
            return_value={"result_type": type(reply).__name__, "result": converters.engine.unstructure(reply)}
        )
        request = PlanForwardedCaptureRequest(provenance=_PROVENANCE, artifact=_ARTIFACT)

        with patch.object(worker.event_manager, "_send_from_worker", send):
            in_runtime = await worker.event_manager.request_from_orchestrator(request, runtime)
            with unsaved_workflow_open(engine):
                await worker.event_manager.request_from_orchestrator(request, the_open_workflow(engine))
            await worker.event_manager.request_from_orchestrator(request, None)

        assert in_runtime == reply
        assert [call.kwargs["open_workflow_id"] for call in send.await_args_list] == [
            "the-artists-workflow",
            None,
            None,
        ]


_UNRESOLVABLE = ForwardedArtifactPath(path="/mnt/workspace/a.png", macro_path="{outputs/a.png", machine="vm")


class TestTheParentRefusesWhatItCannotRecord:
    @pytest.mark.asyncio
    async def test_an_engine_that_records_no_provenance_plans_nothing_and_has_nothing_to_roll_back(
        self, engine: Engine
    ) -> None:
        workers = engine.worker_manager

        planned = await workers.handle_plan_forwarded_capture_request(
            PlanForwardedCaptureRequest(provenance=_PROVENANCE, artifact=_ARTIFACT)
        )
        recorded = await workers.handle_capture_forwarded_save_request(
            CaptureForwardedSaveRequest(provenance=_PROVENANCE, plan=_PLAN, facts=_FACTS)
        )
        rolled_back = await workers.handle_rollback_forwarded_capture_request(
            RollbackForwardedCaptureRequest(plan=_PLAN, facts=_FACTS)
        )

        assert isinstance(planned, PlanForwardedCaptureResultSuccess)
        assert planned.plan is None
        assert isinstance(recorded, CaptureForwardedSaveResultFailure)
        assert "stopped recording provenance" in str(recorded.result_details)
        assert isinstance(rolled_back, RollbackForwardedCaptureResultSuccess)

    @pytest.mark.asyncio
    async def test_a_file_named_by_a_macro_path_that_does_not_resolve_is_refused_at_each_step(
        self, engine: Engine, parents_hook: RecordingHook
    ) -> None:
        workers = engine.worker_manager
        facts = ForwardedWriteFacts(
            artifact=_UNRESOLVABLE, content_hash="abc123", size_bytes=7, host_engine_name="artist-engine"
        )

        planned = await workers.handle_plan_forwarded_capture_request(
            PlanForwardedCaptureRequest(provenance=_PROVENANCE, artifact=_UNRESOLVABLE)
        )
        recorded = await workers.handle_capture_forwarded_save_request(
            CaptureForwardedSaveRequest(provenance=_PROVENANCE, plan=_PLAN, facts=facts)
        )
        rolled_back = await workers.handle_rollback_forwarded_capture_request(
            RollbackForwardedCaptureRequest(plan=_PLAN, facts=facts)
        )

        for result in (planned, recorded, rolled_back):
            assert not result.succeeded()
            assert "not a valid macro path" in str(result.result_details)
        assert parents_hook.plans == []
        assert parents_hook.captures == []
        assert parents_hook.rollbacks == []

    @pytest.mark.asyncio
    async def test_a_hook_that_raises_while_planning_fails_the_plan(
        self, engine: Engine, parents_hook: RecordingHook, tmp_path: Path
    ) -> None:
        parents_hook.raise_in_plan = True
        artifact = ForwardedArtifactPath(path=str(tmp_path / "a.png"), macro_path=None, machine=platform.node())

        planned = await engine.worker_manager.handle_plan_forwarded_capture_request(
            PlanForwardedCaptureRequest(provenance=_PROVENANCE, artifact=artifact)
        )

        assert not planned.succeeded()
        assert str(planned.result_details) == "plan exploded"

    @pytest.mark.asyncio
    async def test_a_hook_that_raises_while_rolling_back_fails_the_rollback(
        self, engine: Engine, parents_hook: RecordingHook, tmp_path: Path
    ) -> None:
        parents_hook.raise_in_rollback = True
        artifact = ForwardedArtifactPath(path=str(tmp_path / "a.png"), macro_path=None, machine=platform.node())

        rolled_back = await engine.worker_manager.handle_rollback_forwarded_capture_request(
            RollbackForwardedCaptureRequest(
                plan=_PLAN,
                facts=ForwardedWriteFacts(
                    artifact=artifact, content_hash="abc123", size_bytes=7, host_engine_name="artist-engine"
                ),
            )
        )

        assert not rolled_back.succeeded()
        assert "rollback exploded" in str(rolled_back.result_details)

    @pytest.mark.asyncio
    async def test_a_failed_capture_whose_rollback_raises_still_fails_with_the_captures_reason(
        self, engine: Engine, parents_hook: RecordingHook, tmp_path: Path
    ) -> None:
        parents_hook.capture_error = "the store is full"
        parents_hook.raise_in_rollback = True
        # The hook checks a capture runs in its plan's workflow; this plan was made with none.
        parents_hook.workflows.append(None)
        artifact = ForwardedArtifactPath(path=str(tmp_path / "a.png"), macro_path=None, machine=platform.node())

        recorded = await engine.worker_manager.handle_capture_forwarded_save_request(
            CaptureForwardedSaveRequest(
                provenance=_PROVENANCE,
                plan=_PLAN,
                facts=ForwardedWriteFacts(
                    artifact=artifact, content_hash="abc123", size_bytes=7, host_engine_name="artist-engine"
                ),
            )
        )

        assert isinstance(recorded, CaptureForwardedSaveResultFailure)
        assert str(recorded.result_details) == "the store is full"
        assert [rollback.plan for rollback in parents_hook.rollbacks] == [_PLAN]
