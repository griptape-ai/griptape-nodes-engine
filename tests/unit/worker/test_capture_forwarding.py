"""A worker's saves are recorded by the engine it works for, one plan at a time, whatever order its requests arrive in."""

from __future__ import annotations

import asyncio
import platform
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

from griptape_nodes.common.node_executor import current_executing_node_name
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
    ProducingNodeIdentitySource,
    ProvenanceContent,
    ProvenanceWriteDetails,
)
from griptape_nodes.retained_mode.managers.artifact_capture import (
    ArtifactWriteFacts,
    PathOnAnotherMachine,
    ProvenanceCapturePlan,
)
from griptape_nodes.retained_mode.managers.engine_identity_manager import EngineIdentity
from griptape_nodes.retained_mode.managers.event_manager import WorkerOrigin
from griptape_nodes.worker.capture_forwarding import (
    ForwardedCaptureError,
    ForwardedCaptures,
    ForwardingArtifactCaptureHook,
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
    artifact=_ARTIFACT, content_hash="abc123", size_bytes=7, parent_engine_name="gpu-box", extension_coerced_from=".jpg"
)
_OWN_WORKER = WorkerOrigin(worker_id="worker-1")
_REMOTE_WORKER = WorkerOrigin(worker_id="worker-2", host_engine_id="serving")


@pytest.mark.parametrize(
    "payload",
    [
        PlanForwardedCaptureRequest(provenance=_PROVENANCE, artifact=_ARTIFACT),
        PlanForwardedCaptureResultSuccess(plan=_PLAN, result_details="planned"),
        PlanForwardedCaptureResultSuccess(plan=None, result_details="not recorded"),
        PlanForwardedCaptureResultFailure(result_details="refused"),
        CaptureForwardedSaveRequest(
            record_id="record-1", provenance=_PROVENANCE, facts=_FACTS, node_values={"seed": 9001}
        ),
        CaptureForwardedSaveRequest(record_id="record-1", provenance=_PROVENANCE, facts=_FACTS),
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
        RollbackForwardedCaptureRequest(record_id="record-1"),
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
            ForwardedArtifactPath(path=str(saved), macro_path=None, machine=platform.node()), None, engine, _OWN_WORKER
        )

        assert local == saved

    @pytest.mark.parametrize(
        "path", ["C:\\Users\\artist\\renders\\a.png", "/home/artist/renders/a.png"], ids=["windows", "posix"]
    )
    @pytest.mark.asyncio
    async def test_a_path_from_a_remote_worker_is_kept_as_its_computers(self, engine: Engine, path: str) -> None:
        local = await local_artifact(
            ForwardedArtifactPath(path=path, macro_path=None, machine="another-computer"), None, engine, _REMOTE_WORKER
        )

        assert local == PathOnAnotherMachine(machine="another-computer", path=path)
        assert local.name == "a.png"

    @pytest.mark.asyncio
    async def test_a_remote_worker_whose_computer_shares_this_ones_name_is_still_on_another_computer(
        self, engine: Engine
    ) -> None:
        """Two computers can share a network name, so the name alone never makes a path one of this computer's."""
        local = await local_artifact(
            ForwardedArtifactPath(path="/home/artist/a.png", macro_path=None, machine=platform.node()),
            None,
            engine,
            _REMOTE_WORKER,
        )

        assert local == PathOnAnotherMachine(machine=platform.node(), path="/home/artist/a.png")

    @pytest.mark.asyncio
    async def test_a_remote_worker_with_no_network_name_is_named_by_the_engine_that_runs_it(
        self, engine: Engine
    ) -> None:
        local = await local_artifact(
            ForwardedArtifactPath(path="/home/artist/a.png", macro_path=None, machine=""), None, engine, _REMOTE_WORKER
        )

        assert local == PathOnAnotherMachine(machine="serving", path="/home/artist/a.png")

    @pytest.mark.parametrize("macro_path", ["{outputs/a.png", "{no_such_directory}/a.png"], ids=["invalid", "unknown"])
    @pytest.mark.asyncio
    async def test_a_macro_path_that_does_not_resolve_here_is_refused(self, engine: Engine, macro_path: str) -> None:
        with pytest.raises(ForwardedCaptureError, match="the worker named the file by the path"):
            await local_artifact(
                ForwardedArtifactPath(path="/mnt/workspace/a.png", macro_path=macro_path, machine="vm"),
                None,
                engine,
                _REMOTE_WORKER,
            )

    @pytest.mark.asyncio
    async def test_a_macro_path_resolves_in_the_workflow_the_save_ran_in(self, engine: Engine) -> None:
        with unsaved_workflow_open(engine):
            local = await local_artifact(_ARTIFACT, the_open_workflow(engine), engine, _REMOTE_WORKER)

        assert local == engine.config_manager.workspace_path / "outputs" / "a.png"

    @pytest.mark.asyncio
    async def test_a_macro_path_the_workflow_cannot_resolve_is_refused(self, engine: Engine) -> None:
        unknown = ForwardedArtifactPath(path="/mnt/a.png", macro_path="{no_such_directory}/a.png", machine="vm")

        with unsaved_workflow_open(engine), pytest.raises(ForwardedCaptureError, match="does not resolve here"):
            await local_artifact(unknown, the_open_workflow(engine), engine, _REMOTE_WORKER)


class TestTheFactsNameTheEngineTheNodeRanIn:
    @pytest.mark.asyncio
    async def test_a_save_from_a_remote_worker_names_the_engine_that_runs_it(
        self, engine: Engine, parents_hook: RecordingHook, tmp_path: Path
    ) -> None:
        captures = ForwardedCaptures(engine)
        plan = await _planned(captures, _here(tmp_path), _REMOTE_WORKER)

        recorded = await captures.capture(_capture(plan, _here(tmp_path), "render-node"), _REMOTE_WORKER, None)

        assert recorded.succeeded(), recorded.result_details
        assert parents_hook.captures[0].facts.remote_worker_engine == EngineIdentity(
            engine_id="serving", engine_name="render-node", hostname=platform.node()
        )

    @pytest.mark.asyncio
    async def test_a_save_from_this_engines_own_worker_names_no_other_engine(
        self, engine: Engine, parents_hook: RecordingHook, tmp_path: Path
    ) -> None:
        """A worker this engine started saves as this engine, so no other engine is named."""
        captures = ForwardedCaptures(engine)
        plan = await _planned(captures, _here(tmp_path))

        recorded = await captures.capture(_capture(plan, _here(tmp_path)), _OWN_WORKER, None)

        assert recorded.succeeded(), recorded.result_details
        assert parents_hook.captures[0].facts.remote_worker_engine is None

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
        assert request.facts.parent_engine_name == "artist-engine"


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
        assert rollback == RollbackForwardedCaptureRequest(record_id=_PLAN.record_id)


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


class TestASaveThatNamesNoNodeNamesTheNodeTheWorkerIsRunning:
    """The engine the worker works for handles the steps outside the node's run, so only the worker can tell."""

    @pytest.mark.asyncio
    async def test_the_plan_and_the_capture_name_the_running_node_as_inferred_and_send_its_values(
        self, engine: Engine, tmp_path: Path
    ) -> None:
        sent = await self._send_both_steps(engine, tmp_path, ProvenanceContent(), running="Captioner")

        inferred = ProvenanceContent(
            producing_node=ProducingNodeIdentity(
                name="Captioner",
                node_type="MockNode",
                identity_source=ProducingNodeIdentitySource.INFERRED_RESOLVING_NODE,
            )
        )
        assert [request.provenance for request in sent] == [inferred, inferred]
        assert isinstance(sent[1], CaptureForwardedSaveRequest)
        assert sent[1].node_values == {"seed": 9001}

    @pytest.mark.asyncio
    async def test_a_save_made_outside_any_nodes_run_still_names_none(self, engine: Engine, tmp_path: Path) -> None:
        sent = await self._send_both_steps(engine, tmp_path, ProvenanceContent(), running=None)

        assert [request.provenance for request in sent] == [ProvenanceContent(), ProvenanceContent()]
        assert isinstance(sent[1], CaptureForwardedSaveRequest)
        assert sent[1].node_values is None

    @pytest.mark.asyncio
    async def test_a_running_node_not_in_the_workers_workflow_is_not_named(
        self, engine: Engine, tmp_path: Path
    ) -> None:
        sent = await self._send_both_steps(engine, tmp_path, ProvenanceContent(), running="Elsewhere")

        assert [request.provenance for request in sent] == [ProvenanceContent(), ProvenanceContent()]

    @pytest.mark.asyncio
    async def test_a_save_that_names_its_node_keeps_it(self, engine: Engine, tmp_path: Path) -> None:
        sent = await self._send_both_steps(engine, tmp_path, _PROVENANCE, running="Captioner")

        assert [request.provenance for request in sent] == [_PROVENANCE, _PROVENANCE]

    @staticmethod
    async def _send_both_steps(
        engine: Engine, tmp_path: Path, provenance: ProvenanceContent, *, running: str | None
    ) -> list[PlanForwardedCaptureRequest | CaptureForwardedSaveRequest]:
        """Plan and capture a save of `provenance` while `running` is the node the worker runs; the requests sent."""
        hook = ForwardingArtifactCaptureHook(engine, "artist-engine")
        parent = AsyncMock(
            side_effect=[
                PlanForwardedCaptureResultSuccess(plan=_PLAN, result_details="planned"),
                CaptureForwardedSaveResultFailure(result_details="the store is full"),
            ]
        )
        node = MockNode(name="Captioner")
        node.add_parameter(Parameter(name="seed", output_type="any", tooltip=""))
        node.parameter_values["seed"] = 9001
        saved = tmp_path / "a.png"

        with unsaved_workflow_open(engine), patch.object(engine.event_manager, "request_from_orchestrator", parent):
            workflow = the_open_workflow(engine)
            engine.object_manager.add_object_by_name_in(workflow, "Captioner", node)
            token = current_executing_node_name.set(running)
            try:
                await hook.plan_capture(provenance, saved, workflow)
                await hook.capture_artifact_save(_written(saved), provenance, _PLAN, workflow)
            finally:
                current_executing_node_name.reset(token)
                workflow.objects.remove("Captioner")

        return [call.args[0] for call in parent.await_args_list]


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


def _here(tmp_path: Path) -> ForwardedArtifactPath:
    return ForwardedArtifactPath(path=str(tmp_path / "a.png"), macro_path=None, machine=platform.node())


def _facts(artifact: ForwardedArtifactPath, parent_engine_name: str = "worker-parent") -> ForwardedWriteFacts:
    return ForwardedWriteFacts(
        artifact=artifact, content_hash="abc123", size_bytes=7, parent_engine_name=parent_engine_name
    )


async def _planned(
    captures: ForwardedCaptures, artifact: ForwardedArtifactPath, worker: WorkerOrigin = _OWN_WORKER
) -> ProvenanceCapturePlan:
    result = await captures.plan(PlanForwardedCaptureRequest(provenance=_PROVENANCE, artifact=artifact), worker, None)
    assert isinstance(result, PlanForwardedCaptureResultSuccess), result.result_details
    assert result.plan is not None
    return result.plan


def _capture(
    plan: ProvenanceCapturePlan, artifact: ForwardedArtifactPath, parent_engine_name: str = "worker-parent"
) -> CaptureForwardedSaveRequest:
    return CaptureForwardedSaveRequest(
        record_id=plan.record_id, provenance=_PROVENANCE, facts=_facts(artifact, parent_engine_name)
    )


def _rollback(plan: ProvenanceCapturePlan) -> RollbackForwardedCaptureRequest:
    return RollbackForwardedCaptureRequest(record_id=plan.record_id)


class TestOnlyAWorkerMaySendItsSteps:
    """A forwarded step names its record by id, so who sent it is what keeps one client off another's record."""

    @pytest.mark.parametrize(
        "request_payload",
        [
            PlanForwardedCaptureRequest(provenance=_PROVENANCE, artifact=_ARTIFACT),
            CaptureForwardedSaveRequest(record_id="record-1", provenance=_PROVENANCE, facts=_FACTS),
            RollbackForwardedCaptureRequest(record_id="record-1"),
        ],
        ids=lambda payload: type(payload).__name__,
    )
    @pytest.mark.asyncio
    async def test_a_client_that_is_not_one_of_the_engines_workers_is_refused(
        self, engine: Engine, parents_hook: RecordingHook, request_payload: object
    ) -> None:
        result = await engine.ahandle_request(request_payload)  # type: ignore[arg-type]

        assert not result.succeeded()
        assert "library workers" in str(result.result_details)
        assert parents_hook.plans == []
        assert parents_hook.rollbacks == []


class TestTheParentRefusesWhatItCannotRecord:
    @pytest.mark.asyncio
    async def test_an_engine_that_records_no_provenance_plans_nothing_and_has_nothing_to_capture_or_roll_back(
        self, engine: Engine
    ) -> None:
        captures = ForwardedCaptures(engine)
        plan = ProvenanceCapturePlan(capture_policy=ProvenanceCapturePolicy.PRODUCING_NODE_ONLY, record_id="record-1")

        planned = await captures.plan(
            PlanForwardedCaptureRequest(provenance=_PROVENANCE, artifact=_ARTIFACT), _OWN_WORKER, None
        )
        recorded = await captures.capture(_capture(plan, _ARTIFACT), _OWN_WORKER, None)
        rolled_back = await captures.roll_back(_rollback(plan), _OWN_WORKER, None)

        assert isinstance(planned, PlanForwardedCaptureResultSuccess)
        assert planned.plan is None
        assert isinstance(recorded, CaptureForwardedSaveResultFailure)
        assert "planned no such record" in str(recorded.result_details)
        assert isinstance(rolled_back, RollbackForwardedCaptureResultSuccess)

    @pytest.mark.asyncio
    async def test_a_file_named_by_a_macro_path_that_does_not_resolve_is_not_planned(
        self, engine: Engine, parents_hook: RecordingHook
    ) -> None:
        planned = await ForwardedCaptures(engine).plan(
            PlanForwardedCaptureRequest(provenance=_PROVENANCE, artifact=_UNRESOLVABLE), _OWN_WORKER, None
        )

        assert isinstance(planned, PlanForwardedCaptureResultFailure)
        assert "not a valid macro path" in str(planned.result_details)
        assert parents_hook.plans == []

    @pytest.mark.asyncio
    async def test_a_capture_naming_a_file_by_a_macro_path_that_does_not_resolve_settles_its_save(
        self, engine: Engine, parents_hook: RecordingHook, tmp_path: Path
    ) -> None:
        captures = ForwardedCaptures(engine)
        plan = await _planned(captures, _here(tmp_path))

        recorded = await captures.capture(_capture(plan, _UNRESOLVABLE), _OWN_WORKER, None)
        again = await captures.capture(_capture(plan, _here(tmp_path)), _OWN_WORKER, None)

        assert isinstance(recorded, CaptureForwardedSaveResultFailure)
        assert "not a valid macro path" in str(recorded.result_details)
        assert isinstance(again, CaptureForwardedSaveResultFailure)
        assert parents_hook.captures == []

    @pytest.mark.asyncio
    async def test_a_hook_that_raises_while_planning_fails_the_plan(
        self, engine: Engine, parents_hook: RecordingHook, tmp_path: Path
    ) -> None:
        parents_hook.raise_in_plan = True

        planned = await ForwardedCaptures(engine).plan(
            PlanForwardedCaptureRequest(provenance=_PROVENANCE, artifact=_here(tmp_path)), _OWN_WORKER, None
        )

        assert not planned.succeeded()
        assert str(planned.result_details) == "plan exploded"

    @pytest.mark.asyncio
    async def test_a_hook_that_raises_while_rolling_back_fails_the_rollback(
        self, engine: Engine, parents_hook: RecordingHook, tmp_path: Path
    ) -> None:
        captures = ForwardedCaptures(engine)
        plan = await _planned(captures, _here(tmp_path))
        await captures.capture(_capture(plan, _here(tmp_path)), _OWN_WORKER, None)
        parents_hook.raise_in_rollback = True

        rolled_back = await captures.roll_back(_rollback(plan), _OWN_WORKER, None)

        assert not rolled_back.succeeded()
        assert "rollback exploded" in str(rolled_back.result_details)

    @pytest.mark.asyncio
    async def test_a_failed_capture_whose_rollback_raises_still_fails_with_the_captures_reason(
        self, engine: Engine, parents_hook: RecordingHook, tmp_path: Path
    ) -> None:
        captures = ForwardedCaptures(engine)
        plan = await _planned(captures, _here(tmp_path))
        parents_hook.capture_error = "the store is full"
        parents_hook.raise_in_rollback = True

        recorded = await captures.capture(_capture(plan, _here(tmp_path)), _OWN_WORKER, None)

        assert isinstance(recorded, CaptureForwardedSaveResultFailure)
        assert str(recorded.result_details) == "the store is full"
        assert [rollback.plan for rollback in parents_hook.rollbacks] == [plan]


class TestEachPlanIsActedOnOnceByTheWorkerGivenIt:
    @pytest.mark.asyncio
    async def test_the_capture_uses_the_plan_the_engine_made(
        self, engine: Engine, parents_hook: RecordingHook, tmp_path: Path
    ) -> None:
        captures = ForwardedCaptures(engine)
        plan = await _planned(captures, _here(tmp_path))

        recorded = await captures.capture(_capture(plan, _here(tmp_path)), _OWN_WORKER, None)

        assert isinstance(recorded, CaptureForwardedSaveResultSuccess), recorded.result_details
        [capture] = parents_hook.captures
        assert capture.plan == plan
        assert capture.facts.final_file_path == tmp_path / "a.png"

    @pytest.mark.asyncio
    async def test_another_worker_may_not_capture_or_roll_back_a_plan(
        self, engine: Engine, parents_hook: RecordingHook, tmp_path: Path
    ) -> None:
        captures = ForwardedCaptures(engine)
        plan = await _planned(captures, _here(tmp_path))
        await captures.capture(_capture(plan, _here(tmp_path)), _OWN_WORKER, None)
        unplanned = await _planned(captures, _here(tmp_path))

        recorded = await captures.capture(_capture(unplanned, _here(tmp_path)), _REMOTE_WORKER, None)
        rolled_back = await captures.roll_back(_rollback(plan), _REMOTE_WORKER, None)

        assert isinstance(recorded, CaptureForwardedSaveResultFailure)
        assert isinstance(rolled_back, RollbackForwardedCaptureResultFailure)
        assert "another worker" in str(rolled_back.result_details)
        assert len(parents_hook.captures) == 1
        assert parents_hook.rollbacks == []
        assert parents_hook.records() == [f"{plan.record_id}.yaml"]

    @pytest.mark.asyncio
    async def test_a_plan_is_captured_once(self, engine: Engine, parents_hook: RecordingHook, tmp_path: Path) -> None:
        captures = ForwardedCaptures(engine)
        plan = await _planned(captures, _here(tmp_path))

        first = await captures.capture(_capture(plan, _here(tmp_path)), _OWN_WORKER, None)
        second = await captures.capture(_capture(plan, _here(tmp_path)), _OWN_WORKER, None)

        assert first.succeeded()
        assert isinstance(second, CaptureForwardedSaveResultFailure)
        assert "already captured" in str(second.result_details)
        assert len(parents_hook.captures) == 1

    @pytest.mark.asyncio
    async def test_a_rollback_that_arrives_before_its_capture_leaves_the_capture_refused(
        self, engine: Engine, parents_hook: RecordingHook, tmp_path: Path
    ) -> None:
        captures = ForwardedCaptures(engine)
        plan = await _planned(captures, _here(tmp_path))

        rolled_back = await captures.roll_back(_rollback(plan), _OWN_WORKER, None)
        recorded = await captures.capture(_capture(plan, _here(tmp_path)), _OWN_WORKER, None)

        assert isinstance(rolled_back, RollbackForwardedCaptureResultSuccess)
        assert isinstance(recorded, CaptureForwardedSaveResultFailure)
        assert parents_hook.captures == []
        assert parents_hook.records() == []

    @pytest.mark.asyncio
    async def test_a_rollback_that_arrives_while_its_capture_runs_removes_the_record_once_it_is_written(
        self, engine: Engine, parents_hook: RecordingHook, tmp_path: Path
    ) -> None:
        captures = ForwardedCaptures(engine)
        plan = await _planned(captures, _here(tmp_path))
        parents_hook.capture_held = asyncio.Event()

        capture = asyncio.create_task(captures.capture(_capture(plan, _here(tmp_path)), _OWN_WORKER, None))
        await asyncio.wait_for(parents_hook.capture_started.wait(), 10)
        rollback = asyncio.create_task(captures.roll_back(_rollback(plan), _OWN_WORKER, None))
        for _ in range(20):
            await asyncio.sleep(0)
        assert parents_hook.rollbacks == []
        parents_hook.capture_held.set()
        recorded = await asyncio.wait_for(capture, 10)
        rolled_back = await asyncio.wait_for(rollback, 10)

        assert recorded.succeeded()
        assert isinstance(rolled_back, RollbackForwardedCaptureResultSuccess), rolled_back.result_details
        assert [r.plan for r in parents_hook.rollbacks] == [plan]
        assert parents_hook.records() == []

    @pytest.mark.asyncio
    async def test_a_rollback_waiting_on_a_capture_that_fails_removes_nothing_more(
        self, engine: Engine, parents_hook: RecordingHook, tmp_path: Path
    ) -> None:
        captures = ForwardedCaptures(engine)
        plan = await _planned(captures, _here(tmp_path))
        parents_hook.capture_held = asyncio.Event()
        parents_hook.capture_error = "disk full"

        capture = asyncio.create_task(captures.capture(_capture(plan, _here(tmp_path)), _OWN_WORKER, None))
        await asyncio.wait_for(parents_hook.capture_started.wait(), 10)
        rollback = asyncio.create_task(captures.roll_back(_rollback(plan), _OWN_WORKER, None))
        for _ in range(20):
            await asyncio.sleep(0)
        parents_hook.capture_held.set()
        recorded = await asyncio.wait_for(capture, 10)
        rolled_back = await asyncio.wait_for(rollback, 10)

        assert isinstance(recorded, CaptureForwardedSaveResultFailure)
        assert rolled_back.succeeded()
        assert [r.plan for r in parents_hook.rollbacks] == [plan]

    @pytest.mark.asyncio
    async def test_a_rollback_waiting_on_its_capture_still_removes_the_record_when_the_worker_ends_meanwhile(
        self, engine: Engine, parents_hook: RecordingHook, tmp_path: Path
    ) -> None:
        captures = ForwardedCaptures(engine)
        plan = await _planned(captures, _here(tmp_path))
        parents_hook.capture_held = asyncio.Event()

        capture = asyncio.create_task(captures.capture(_capture(plan, _here(tmp_path)), _OWN_WORKER, None))
        await asyncio.wait_for(parents_hook.capture_started.wait(), 10)
        rollback = asyncio.create_task(captures.roll_back(_rollback(plan), _OWN_WORKER, None))
        for _ in range(20):
            await asyncio.sleep(0)
        captures.forget_worker(_OWN_WORKER.worker_id)
        parents_hook.capture_held.set()
        recorded = await asyncio.wait_for(capture, 10)
        rolled_back = await asyncio.wait_for(rollback, 10)

        assert recorded.succeeded()
        assert rolled_back.succeeded()
        assert [r.plan for r in parents_hook.rollbacks] == [plan]
        assert parents_hook.records() == []

    @pytest.mark.asyncio
    async def test_a_second_rollback_removes_nothing(
        self, engine: Engine, parents_hook: RecordingHook, tmp_path: Path
    ) -> None:
        captures = ForwardedCaptures(engine)
        plan = await _planned(captures, _here(tmp_path))
        await captures.capture(_capture(plan, _here(tmp_path)), _OWN_WORKER, None)

        first = await captures.roll_back(_rollback(plan), _OWN_WORKER, None)
        second = await captures.roll_back(_rollback(plan), _OWN_WORKER, None)

        assert first.succeeded()
        assert second.succeeded()
        assert len(parents_hook.rollbacks) == 1

    @pytest.mark.usefixtures("parents_hook")
    @pytest.mark.asyncio
    async def test_a_worker_that_ends_leaves_no_plan_to_act_on(self, engine: Engine, tmp_path: Path) -> None:
        captures = ForwardedCaptures(engine)
        plan = await _planned(captures, _here(tmp_path))
        kept = await _planned(captures, _here(tmp_path), _REMOTE_WORKER)

        captures.forget_worker(_OWN_WORKER.worker_id)
        recorded = await captures.capture(_capture(plan, _here(tmp_path)), _OWN_WORKER, None)
        still_kept = await captures.capture(_capture(kept, _here(tmp_path)), _REMOTE_WORKER, None)

        assert isinstance(recorded, CaptureForwardedSaveResultFailure)
        assert "planned no such record" in str(recorded.result_details)
        assert still_kept.succeeded()
