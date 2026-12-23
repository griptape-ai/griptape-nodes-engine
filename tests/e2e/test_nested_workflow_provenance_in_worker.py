"""A save a library worker makes inside a nested workflow still names the workflows around it.

A Workflow node always runs on the orchestrator, so the workflows it imports live there; only the
nodes inside them cross to their libraries' workers. The worker forwards each save to the
orchestrator's capture hook, which asks `GetLoopPassForNodeRequest` about the node that saved, and
the orchestrator answers with the whole chain. The worker here is the simulated worker from
``tests.simulated_worker``, which has an engine of its own.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import pytest

from griptape_nodes.common.workflow_nesting import NodeNesting
from griptape_nodes.retained_mode.events.base_events import ResultPayloadFailure
from griptape_nodes.retained_mode.events.execution_events import (
    GetLoopPassForNodeRequest,
    GetLoopPassForNodeResultSuccess,
    StartFlowRequest,
    StartFlowResultSuccess,
)
from griptape_nodes.retained_mode.events.library_events import (
    RegisterLibraryFromFileRequest,
    RegisterLibraryFromFileResultSuccess,
)
from griptape_nodes.retained_mode.events.project_events import ActivateWorkspaceProjectRequest
from griptape_nodes.testing.libraries import WORKER_BEHAVIOR_LIBRARY_NAME, materialize_worker_behavior_library
from griptape_nodes.testing.libraries.worker_behavior_library.worker_behavior_nodes import (
    SaveImageWithProvenanceNode,
)
from griptape_nodes.worker.capture_forwarding import ForwardingArtifactCaptureHook
from tests.capture_hooks import RecordingHook
from tests.e2e.node_failure_support import create_node_in_flow, new_flow
from tests.e2e.workflow_node_support import (
    MiddleNode,
    expected_level,
    register_image_provider,
    write_one_node_workflow,
    write_workflow_node_library,
)
from tests.simulated_worker import SimulatedWorker, simulated_worker

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.file_metadata.provenance import ProvenanceContent
    from griptape_nodes.retained_mode.managers.artifact_capture import PathOnAnotherMachine, ProvenanceCapturePlan
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

pytestmark = pytest.mark.timeout(300, method="thread")

FIXTURES_DIR = Path(__file__).parent / "fixtures"
WORKFLOW_LIBRARY_DIR = FIXTURES_DIR / "workflow_node_library"
WORKFLOW_LIBRARY_NAME = "Workflow Node Library"
SAVER = "Saver"
INNER_RUNNER = "Inner Runner"
SAVE_WORKFLOW = "save_in_worker_workflow"
SAVE_NODE_TYPE = "SaveInWorkerWorkflow"
NESTED_WORKFLOW = "nested_save_in_worker_workflow"
NESTED_NODE_TYPE = "NestedSaveInWorkerWorkflow"
SAVE_HOST_LIBRARY = "Save In Worker Host Library"
NESTED_HOST_LIBRARY = "Nested Save In Worker Host Library"


@dataclass
class NestingRecordingHook(RecordingHook):
    """A `RecordingHook` that asks, for each save it plans, what the engine reports about the node that saved."""

    answers: list[GetLoopPassForNodeResultSuccess] = field(default_factory=list)

    async def plan_capture(
        self,
        provenance: ProvenanceContent,
        artifact_path: Path | PathOnAnotherMachine,
        workflow: WorkflowRuntime | None,
    ) -> ProvenanceCapturePlan | None:
        assert workflow is not None
        assert provenance.producing_node is not None
        answer = await workflow.ahandle_request(GetLoopPassForNodeRequest(node_name=provenance.producing_node.name))
        assert isinstance(answer, GetLoopPassForNodeResultSuccess), answer.result_details
        self.answers.append(answer)
        return await super().plan_capture(provenance, artifact_path, workflow)


@pytest.fixture
def hook(engine: Engine, tmp_path: Path) -> Iterator[NestingRecordingHook]:
    """The orchestrator's capture hook."""
    installed = NestingRecordingHook(engine=engine, store=tmp_path / "store")
    engine.event_manager.set_artifact_capture_hook(installed)
    yield installed
    engine.event_manager.set_artifact_capture_hook(None)


class WorkflowFiles(NamedTuple):
    """The two workflow files the test runs, each beside the library holding its Workflow node."""

    save: Path
    nested: Path


@pytest.fixture
def workflow_files(engine: Engine, tmp_path: Path, materialize_library: Callable[..., Path]) -> WorkflowFiles:
    """Register the libraries, then write and register a Workflow node for each of the two workflows.

    `save_in_worker_workflow.py` runs the saver; `nested_save_in_worker_workflow.py` runs a Workflow node for the
    first. Each is built here rather than committed, so the test does not depend on the generated fixture files.
    """
    behavior_json = materialize_worker_behavior_library(tmp_path / "behavior_library")
    workflow_json = materialize_library(
        tmp_path / "workflow_library",
        template=WORKFLOW_LIBRARY_DIR / "griptape_nodes_library.json",
        node_file=WORKFLOW_LIBRARY_DIR / "workflow_node_nodes.py",
        extra_files=[WORKFLOW_LIBRARY_DIR / "shout_workflow.py"],
    )
    for library_json in (behavior_json, workflow_json):
        result = engine.handle_request(RegisterLibraryFromFileRequest(file_path=str(library_json)))
        assert isinstance(result, RegisterLibraryFromFileResultSuccess), result
    activation = engine.handle_request(ActivateWorkspaceProjectRequest())
    assert not isinstance(activation, ResultPayloadFailure), activation
    register_image_provider(engine)

    save = write_one_node_workflow(
        engine,
        tmp_path / "save_host",
        SAVE_WORKFLOW,
        MiddleNode(SaveImageWithProvenanceNode.__name__, SAVER, WORKER_BEHAVIOR_LIBRARY_NAME),
    )
    _register_host_library(engine, save, SAVE_HOST_LIBRARY, SAVE_NODE_TYPE)
    nested = write_one_node_workflow(
        engine,
        tmp_path / "nested_host",
        NESTED_WORKFLOW,
        MiddleNode(SAVE_NODE_TYPE, INNER_RUNNER, SAVE_HOST_LIBRARY),
    )
    _register_host_library(engine, nested, NESTED_HOST_LIBRARY, NESTED_NODE_TYPE)
    return WorkflowFiles(save=save, nested=nested)


@pytest.fixture
def worker(engine: Engine, workflow_files: WorkflowFiles) -> Iterator[SimulatedWorker]:  # noqa: ARG001
    """A worker for every node of the worker behavior library, forwarding its saves' provenance as a real one is told to."""
    with simulated_worker(engine, WORKER_BEHAVIOR_LIBRARY_NAME) as simulated:
        register_image_provider(simulated.engine)
        simulated.engine.event_manager.set_artifact_capture_hook(
            ForwardingArtifactCaptureHook(simulated.engine, engine.engine_identity_manager.engine_name)
        )
        yield simulated


@pytest.mark.asyncio
async def test_a_save_in_a_worker_two_workflows_down_names_both_levels_and_the_files_name(
    engine: Engine, hook: NestingRecordingHook, worker: SimulatedWorker, workflow_files: WorkflowFiles
) -> None:
    """The saver runs in the worker, and the orchestrator's hook gets each level with the saver by its file's name."""
    flow_name = new_flow(engine, "nested_save_in_worker")
    # A canvas node already named after the saver, so importing the saver renames it.
    create_node_in_flow(engine, "TextEndNode", SAVER, flow_name, library_name=WORKFLOW_LIBRARY_NAME)
    create_node_in_flow(engine, NESTED_NODE_TYPE, "Runner", flow_name, library_name=NESTED_HOST_LIBRARY)

    result = await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name="Runner"))

    assert isinstance(result, StartFlowResultSuccess), result
    [crossed] = worker.received
    # The canvas node took the name, so the import placed the saver under another one.
    assert crossed.node_name != SAVER
    assert (crossed.node_metadata or {}).get("node_type") == SaveImageWithProvenanceNode.__name__
    [capture] = hook.captures
    assert capture.provenance.producing_node is not None
    assert capture.provenance.producing_node.name == crossed.node_name
    [answer] = hook.answers
    assert answer.loop_pass is None
    assert answer.nesting == NodeNesting(
        node_name=SAVER,
        workflow_nodes=(
            expected_level(engine, workflow_files.nested, "Runner", depth=1),
            expected_level(engine, workflow_files.save, INNER_RUNNER, depth=2),
        ),
        loop_passes=(),
    )


def _register_host_library(engine: Engine, workflow_path: Path, library_name: str, node_type: str) -> None:
    """Register a library beside `workflow_path` whose only node is a Workflow node for it."""
    library_json = write_workflow_node_library(workflow_path.parent, library_name, node_type, workflow_path.name)
    result = engine.handle_request(RegisterLibraryFromFileRequest(file_path=str(library_json)))
    assert isinstance(result, RegisterLibraryFromFileResultSuccess), result
