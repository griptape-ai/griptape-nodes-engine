"""A file a worker saves gets its provenance record from the engine the worker works for.

The worker has no capture hook of its own. Its `ForwardingArtifactCaptureHook` sends each step of
a save (plan, capture, rollback) to the orchestrator's `WorkerManager`, which calls the hook
installed there. The worker writes the file into the shared workspace itself, so in these tests,
which run the worker in-process (``tests.simulated_worker``), both engines see the same files.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from griptape_nodes.retained_mode.engine import Engine, current_engine
from griptape_nodes.retained_mode.events.artifact_events import (
    RegisterArtifactProviderRequest,
    RegisterArtifactProviderResultSuccess,
)
from griptape_nodes.retained_mode.events.base_events import EventRequest, ResultPayloadFailure
from griptape_nodes.retained_mode.events.execution_events import (
    ExecuteNodeRequest,
    ExecuteNodeResultFailure,
    ExecuteNodeResultSuccess,
)
from griptape_nodes.retained_mode.events.flow_events import CreateFlowRequest, CreateFlowResultSuccess
from griptape_nodes.retained_mode.events.library_events import (
    RegisterLibraryFromFileRequest,
    RegisterLibraryFromFileResultSuccess,
)
from griptape_nodes.retained_mode.events.node_events import CreateNodeRequest, CreateNodeResultSuccess
from griptape_nodes.retained_mode.events.parameter_events import SetParameterValueRequest
from griptape_nodes.retained_mode.events.project_events import ActivateWorkspaceProjectRequest
from griptape_nodes.retained_mode.events.worker_events import (
    CaptureForwardedSaveRequest,
    PlanForwardedCaptureRequest,
    RollbackForwardedCaptureRequest,
)
from griptape_nodes.retained_mode.file_metadata.provenance import ProducingNodeIdentity, ProducingNodeIdentitySource
from griptape_nodes.retained_mode.managers.artifact_providers.image.image_artifact_provider import (
    ImageArtifactProvider,
)
from griptape_nodes.testing.libraries import WORKER_BEHAVIOR_LIBRARY_NAME, materialize_worker_behavior_library
from griptape_nodes.testing.libraries.worker_behavior_library.worker_behavior_nodes import (
    SaveImageWithProvenanceNode,
)
from griptape_nodes.worker.capture_forwarding import ForwardingArtifactCaptureHook
from griptape_nodes.worker.wire import event_request_envelope, request_failure
from tests.capture_hooks import RecordingHook
from tests.simulated_worker import SimulatedWorker, sent_from_open_workflow, simulated_worker

if TYPE_CHECKING:
    from collections.abc import Iterator

    from griptape_nodes.retained_mode.events.base_events import ResultPayload

_FLOW = "provenance_canvas"
_SAVER = "Saver"


@pytest.fixture(autouse=True)
def _register_library(tmp_path: Path) -> None:
    library_json = materialize_worker_behavior_library(tmp_path)
    result = current_engine().handle_request(RegisterLibraryFromFileRequest(file_path=str(library_json)))
    assert isinstance(result, RegisterLibraryFromFileResultSuccess), getattr(result, "result_details", result)
    activation = current_engine().handle_request(ActivateWorkspaceProjectRequest())
    assert not isinstance(activation, ResultPayloadFailure), getattr(activation, "result_details", activation)
    _register_image_provider(current_engine())


@pytest.fixture
def hook(tmp_path: Path) -> Iterator[RecordingHook]:
    """The orchestrator's capture hook."""
    installed = RecordingHook(engine=current_engine(), store=tmp_path / "store")
    current_engine().event_manager.set_artifact_capture_hook(installed)
    yield installed
    current_engine().event_manager.set_artifact_capture_hook(None)


@pytest.fixture
def worker() -> Iterator[SimulatedWorker]:
    """A worker for every node of the library, forwarding its saves' provenance as a real one is told to."""
    with simulated_worker(current_engine(), WORKER_BEHAVIOR_LIBRARY_NAME) as simulated:
        _register_image_provider(simulated.engine)
        simulated.engine.event_manager.set_artifact_capture_hook(
            ForwardingArtifactCaptureHook(simulated.engine, current_engine().engine_identity_manager.engine_name)
        )
        yield simulated


@pytest.fixture
def out_dir(tmp_path: Path) -> Path:
    """A folder outside every project directory, so the file's path is known before the run."""
    return tmp_path / "out"


def _register_image_provider(engine: Engine) -> None:
    """Only files an artifact provider claims reach a capture hook, and the saver writes a `.png`."""
    result = engine.handle_request(RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider))
    assert isinstance(result, RegisterArtifactProviderResultSuccess), result.result_details


def _create_saver(**values: Any) -> None:
    engine = current_engine()
    if not engine.context_manager.has_current_workflow():
        engine.context_manager.push_workflow(workflow_name="provenance_workflow")
    flow = engine.handle_request(CreateFlowRequest(parent_flow_name=None, flow_name=_FLOW, set_as_new_context=False))
    assert isinstance(flow, CreateFlowResultSuccess), flow
    node = engine.handle_request(
        CreateNodeRequest(
            node_type=SaveImageWithProvenanceNode.__name__,
            specific_library_name=WORKER_BEHAVIOR_LIBRARY_NAME,
            node_name=_SAVER,
            override_parent_flow_name=_FLOW,
        )
    )
    assert isinstance(node, CreateNodeResultSuccess), getattr(node, "result_details", node)
    for name, value in values.items():
        result = engine.handle_request(SetParameterValueRequest(node_name=_SAVER, parameter_name=name, value=value))
        assert result.succeeded(), result


async def _run_saver() -> ResultPayload:
    engine = current_engine()
    request = ExecuteNodeRequest(
        node_name=_SAVER,
        node_metadata={"node_type": SaveImageWithProvenanceNode.__name__, "library": WORKER_BEHAVIOR_LIBRARY_NAME},
    )
    return await engine.current_workflow().ahandle_request(sent_from_open_workflow(request, engine))


def _forwarded[T](worker: SimulatedWorker, request_type: type[T]) -> list[T]:
    return [request for request in worker.forwarded if isinstance(request, request_type)]


def _failing(worker: SimulatedWorker, request_type: type, *, after_sending: bool) -> Any:
    """Patch `worker`'s channel so a `request_type` request times out, before or after the orchestrator answers it."""
    carry = worker.request_from_worker

    async def request_from_worker(event_request: EventRequest) -> dict[str, Any]:
        if not isinstance(event_request.request, request_type):
            return await carry(event_request)
        if after_sending:
            await carry(event_request)
        msg = "no reply"
        raise TimeoutError(msg)

    return patch.object(worker, "request_from_worker", side_effect=request_from_worker)


def _relayed_as_failure(worker: SimulatedWorker, request_type: type) -> Any:
    """Patch `worker`'s channel so a `request_type` request reaches the orchestrator, then comes back as a generic failure.

    A remote worker's host engine answers that way when the orchestrator misses its relay timeout.
    """
    carry = worker.request_from_worker

    async def request_from_worker(event_request: EventRequest) -> dict[str, Any]:
        if not isinstance(event_request.request, request_type):
            return await carry(event_request)
        await carry(event_request)
        return request_failure(event_request_envelope(event_request), "did not answer in time")

    return patch.object(worker, "request_from_worker", side_effect=request_from_worker)


@pytest.mark.usefixtures("worker")
class TestAWorkerSaveIsRecordedWhereTheArtistWorks:
    @pytest.mark.asyncio
    async def test_the_orchestrators_hook_records_the_file_with_the_values_the_node_ran_with(
        self, hook: RecordingHook
    ) -> None:
        _create_saver()

        result = await _run_saver()

        assert isinstance(result, ExecuteNodeResultSuccess), getattr(result, "result_details", result)
        saved = Path(result.parameter_output_values["saved_to"])
        assert await asyncio.to_thread(saved.read_bytes) == SaveImageWithProvenanceNode.PAYLOAD
        [capture] = hook.captures
        assert capture.facts.final_file_path == saved
        assert capture.content_on_disk == SaveImageWithProvenanceNode.PAYLOAD
        assert capture.provenance.producing_node is not None
        assert capture.provenance.producing_node.name == _SAVER
        # The seed the node picked exists only in the worker's copy of it.
        assert capture.node_values is not None
        assert capture.node_values["seed"] == SaveImageWithProvenanceNode.RUN_SEED
        assert hook.records() == [f"{capture.plan.record_id}.yaml"]
        assert hook.workflows == [current_engine().current_workflow()]

    @pytest.mark.asyncio
    async def test_a_file_in_a_project_directory_crosses_as_its_macro_path(
        self, hook: RecordingHook, worker: SimulatedWorker
    ) -> None:
        _create_saver()

        result = await _run_saver()

        assert isinstance(result, ExecuteNodeResultSuccess), getattr(result, "result_details", result)
        [capture_request] = _forwarded(worker, CaptureForwardedSaveRequest)
        assert capture_request.facts.artifact.macro_path is not None
        assert capture_request.facts.artifact.macro_path.startswith("{outputs}")
        assert isinstance(hook.captures[0].facts.final_file_path, Path)
        # This engine started the worker, so the record names this engine as the one the node ran in.
        assert hook.captures[0].facts.remote_worker_engine is None

    @pytest.mark.asyncio
    async def test_a_file_outside_every_project_directory_is_found_by_its_path(
        self, hook: RecordingHook, out_dir: Path
    ) -> None:
        _create_saver(directory=str(out_dir))

        result = await _run_saver()

        assert isinstance(result, ExecuteNodeResultSuccess), getattr(result, "result_details", result)
        [capture] = hook.captures
        assert capture.facts.final_file_path == out_dir / f"{_SAVER}.png"

    @pytest.mark.asyncio
    async def test_a_save_that_names_no_node_is_recorded_with_the_node_the_worker_ran_as_inferred(
        self, hook: RecordingHook
    ) -> None:
        _create_saver(names_itself=False)

        result = await _run_saver()

        assert isinstance(result, ExecuteNodeResultSuccess), getattr(result, "result_details", result)
        [capture] = hook.captures
        assert capture.provenance.producing_node == ProducingNodeIdentity(
            name=_SAVER,
            node_type=SaveImageWithProvenanceNode.__name__,
            identity_source=ProducingNodeIdentitySource.INFERRED_RESOLVING_NODE,
        )
        assert capture.node_values is not None
        assert capture.node_values["seed"] == SaveImageWithProvenanceNode.RUN_SEED

    @pytest.mark.asyncio
    async def test_a_save_from_the_nodes_own_thread_is_recorded(self, hook: RecordingHook) -> None:
        """A thread the node starts has no workflow bound, in a worker or not, so the record names none."""
        _create_saver(from_own_thread=True)

        result = await _run_saver()

        assert isinstance(result, ExecuteNodeResultSuccess), getattr(result, "result_details", result)
        [capture] = hook.captures
        assert capture.facts.final_file_path == Path(result.parameter_output_values["saved_to"])
        assert hook.workflows == [None]
        assert hook.records() == [f"{capture.plan.record_id}.yaml"]


@pytest.mark.usefixtures("worker")
class TestAWorkerSaveThatCannotBeRecordedKeepsNoFile:
    @pytest.mark.asyncio
    async def test_a_plan_the_orchestrator_refuses(self, hook: RecordingHook, out_dir: Path) -> None:
        hook.raise_in_plan = True
        _create_saver(directory=str(out_dir))

        result = await _run_saver()

        assert isinstance(result, ExecuteNodeResultFailure), result
        assert not (out_dir / f"{_SAVER}.png").exists()
        assert hook.records() == []

    @pytest.mark.asyncio
    async def test_a_plan_whose_request_times_out(
        self, hook: RecordingHook, worker: SimulatedWorker, out_dir: Path
    ) -> None:
        _create_saver(directory=str(out_dir))

        with _failing(worker, PlanForwardedCaptureRequest, after_sending=False):
            result = await _run_saver()

        assert isinstance(result, ExecuteNodeResultFailure), result
        assert "could not be asked to record it" in str(result.result_details)
        assert not (out_dir / f"{_SAVER}.png").exists()
        assert hook.captures == []

    @pytest.mark.parametrize("failure", ["error", "raise"])
    @pytest.mark.asyncio
    async def test_a_capture_that_fails_on_the_orchestrator_is_rolled_back_there(
        self, hook: RecordingHook, worker: SimulatedWorker, out_dir: Path, failure: str
    ) -> None:
        if failure == "error":
            hook.capture_error = "the store is full"
        else:
            hook.raise_in_capture = True
        _create_saver(directory=str(out_dir))

        result = await _run_saver()

        assert isinstance(result, ExecuteNodeResultFailure), result
        assert not (out_dir / f"{_SAVER}.png").exists()
        # The orchestrator rolled back the record the capture wrote, so the worker's rollback removes nothing more.
        assert hook.records() == []
        assert len(hook.rollbacks) == 1
        assert _forwarded(worker, CaptureForwardedSaveRequest)
        assert _forwarded(worker, RollbackForwardedCaptureRequest)

    @pytest.mark.asyncio
    async def test_a_capture_whose_reply_is_lost_leaves_no_record(
        self, hook: RecordingHook, worker: SimulatedWorker, out_dir: Path
    ) -> None:
        """The orchestrator kept the record, so the worker's rollback is what removes it."""
        _create_saver(directory=str(out_dir))

        with _failing(worker, CaptureForwardedSaveRequest, after_sending=True):
            result = await _run_saver()

        assert isinstance(result, ExecuteNodeResultFailure), result
        assert len(hook.captures) == 1
        assert not (out_dir / f"{_SAVER}.png").exists()
        assert _forwarded(worker, RollbackForwardedCaptureRequest)
        assert len(hook.rollbacks) == 1
        assert hook.records() == []

    @pytest.mark.asyncio
    async def test_a_capture_whose_relay_gives_up_leaves_no_record(
        self, hook: RecordingHook, worker: SimulatedWorker, out_dir: Path
    ) -> None:
        """A remote host's failure reply doesn't say the orchestrator rolled back, so the worker's rollback removes it."""
        _create_saver(directory=str(out_dir))

        with _relayed_as_failure(worker, CaptureForwardedSaveRequest):
            result = await _run_saver()

        assert isinstance(result, ExecuteNodeResultFailure), result
        assert len(hook.captures) == 1
        assert not (out_dir / f"{_SAVER}.png").exists()
        assert _forwarded(worker, RollbackForwardedCaptureRequest)
        assert hook.records() == []


class TestAnOrchestratorThatRecordsNoProvenance:
    @pytest.mark.asyncio
    async def test_a_forwarded_save_succeeds_unrecorded(self, worker: SimulatedWorker, out_dir: Path) -> None:
        """A worker told to forward keeps saving if the hook is gone by the time it asks."""
        assert current_engine().event_manager.artifact_capture_hook is None
        _create_saver(directory=str(out_dir))

        result = await _run_saver()

        assert isinstance(result, ExecuteNodeResultSuccess), getattr(result, "result_details", result)
        assert (out_dir / f"{_SAVER}.png").read_bytes() == SaveImageWithProvenanceNode.PAYLOAD
        assert _forwarded(worker, PlanForwardedCaptureRequest)
        assert not _forwarded(worker, CaptureForwardedSaveRequest)
