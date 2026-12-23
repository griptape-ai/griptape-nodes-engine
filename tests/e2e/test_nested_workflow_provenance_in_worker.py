"""A save a library worker makes inside a nested workflow still names the workflows around it.

A Workflow node always runs on the orchestrator, so the workflows it imports live there; only the
nodes inside them cross to their libraries' workers. The worker forwards each save to the
orchestrator's capture hook, which asks `GetLoopPassForNodeRequest` about the node that saved, and
the orchestrator answers with the whole chain. The worker here is the simulated worker from
``tests.simulated_worker``, which has an engine of its own.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from griptape_nodes.common.workflow_nesting import NodeNesting, WorkflowNodeLevel
from griptape_nodes.node_library.workflow_registry import WorkflowMetadata, WorkflowShape
from griptape_nodes.retained_mode.events.artifact_events import (
    RegisterArtifactProviderRequest,
    RegisterArtifactProviderResultSuccess,
)
from griptape_nodes.retained_mode.events.base_events import ResultPayloadFailure
from griptape_nodes.retained_mode.events.connection_events import CreateConnectionRequest
from griptape_nodes.retained_mode.events.execution_events import (
    GetLoopPassForNodeRequest,
    GetLoopPassForNodeResultSuccess,
    StartFlowRequest,
    StartFlowResultSuccess,
)
from griptape_nodes.retained_mode.events.flow_events import (
    CreateFlowRequest,
    CreateFlowResultSuccess,
    SerializeFlowToCommandsRequest,
    SerializeFlowToCommandsResultSuccess,
)
from griptape_nodes.retained_mode.events.library_events import (
    RegisterLibraryFromFileRequest,
    RegisterLibraryFromFileResultSuccess,
)
from griptape_nodes.retained_mode.events.node_events import CreateNodeRequest, CreateNodeResultSuccess
from griptape_nodes.retained_mode.events.object_events import (
    ClearAllObjectStateRequest,
    ClearAllObjectStateResultSuccess,
)
from griptape_nodes.retained_mode.events.project_events import ActivateWorkspaceProjectRequest
from griptape_nodes.retained_mode.file_metadata.provenance import hash_content
from griptape_nodes.retained_mode.managers.artifact_providers.image.image_artifact_provider import (
    ImageArtifactProvider,
)
from griptape_nodes.testing.libraries import WORKER_BEHAVIOR_LIBRARY_NAME, materialize_worker_behavior_library
from griptape_nodes.testing.libraries.worker_behavior_library.worker_behavior_nodes import (
    SaveImageWithProvenanceNode,
)
from griptape_nodes.utils.version_utils import engine_version
from griptape_nodes.worker.capture_forwarding import ForwardingArtifactCaptureHook
from tests.capture_hooks import RecordingHook
from tests.e2e.node_failure_support import create_node_in_flow, new_flow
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


@pytest.fixture
def host_dirs(engine: Engine, tmp_path: Path, materialize_library: Callable[..., Path]) -> tuple[Path, Path]:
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
    _register_image_provider(engine)

    save_dir = tmp_path / "save_host"
    _write_workflow(
        engine,
        save_dir,
        SAVE_WORKFLOW,
        node_type=SaveImageWithProvenanceNode.__name__,
        node_name=SAVER,
        library_name=WORKER_BEHAVIOR_LIBRARY_NAME,
    )
    _register_host_library(engine, save_dir, SAVE_HOST_LIBRARY, SAVE_NODE_TYPE, SAVE_WORKFLOW)
    nested_dir = tmp_path / "nested_host"
    _write_workflow(
        engine,
        nested_dir,
        NESTED_WORKFLOW,
        node_type=SAVE_NODE_TYPE,
        node_name=INNER_RUNNER,
        library_name=SAVE_HOST_LIBRARY,
    )
    _register_host_library(engine, nested_dir, NESTED_HOST_LIBRARY, NESTED_NODE_TYPE, NESTED_WORKFLOW)
    return save_dir, nested_dir


@pytest.fixture
def worker(engine: Engine, host_dirs: tuple[Path, Path]) -> Iterator[SimulatedWorker]:  # noqa: ARG001
    """A worker for every node of the worker behavior library, forwarding its saves' provenance as a real one is told to."""
    with simulated_worker(engine, WORKER_BEHAVIOR_LIBRARY_NAME) as simulated:
        _register_image_provider(simulated.engine)
        simulated.engine.event_manager.set_artifact_capture_hook(
            ForwardingArtifactCaptureHook(simulated.engine, engine.engine_identity_manager.engine_name)
        )
        yield simulated


@pytest.mark.asyncio
async def test_a_save_in_a_worker_two_workflows_down_names_both_levels_and_the_files_name(
    engine: Engine, hook: NestingRecordingHook, worker: SimulatedWorker, host_dirs: tuple[Path, Path]
) -> None:
    """The saver runs in the worker, and the orchestrator's hook gets each level with the saver by its file's name."""
    save_dir, nested_dir = host_dirs
    flow_name = new_flow(engine, "nested_save_in_worker")
    # A canvas node already named after the saver, so importing the saver renames it.
    create_node_in_flow(engine, "TextEndNode", SAVER, flow_name, library_name=WORKFLOW_LIBRARY_NAME)
    create_node_in_flow(engine, NESTED_NODE_TYPE, "Runner", flow_name, library_name=NESTED_HOST_LIBRARY)

    result = await engine.ahandle_request(StartFlowRequest(flow_name=flow_name, flow_node_name="Runner"))

    assert isinstance(result, StartFlowResultSuccess), result
    [crossed] = [request for request in worker.received if request.node_name != SAVER]
    assert (crossed.node_metadata or {}).get("node_type") == SaveImageWithProvenanceNode.__name__
    [capture] = hook.captures
    assert capture.provenance.producing_node is not None
    assert capture.provenance.producing_node.name == crossed.node_name
    [answer] = hook.answers
    assert answer.loop_pass is None
    assert answer.nesting == NodeNesting(
        node_name=SAVER,
        workflow_nodes=(
            _level(engine, nested_dir / f"{NESTED_WORKFLOW}.py", "Runner", depth=1),
            _level(engine, save_dir / f"{SAVE_WORKFLOW}.py", INNER_RUNNER, depth=2),
        ),
        loop_passes=(),
    )


def _level(engine: Engine, workflow_path: Path, node_name: str, depth: int) -> WorkflowNodeLevel:
    """The level a node running the workflow at `workflow_path` adds, with the file's hash as it is on disk."""
    registered = engine.workflow_registry.find_by_path(workflow_path)
    assert registered is not None
    assert registered.file_path is not None
    return WorkflowNodeLevel(
        node_name=node_name,
        workflow_name=registered.name,
        workflow_file_path=registered.file_path,
        workflow_file_hash=hash_content(workflow_path.read_bytes()),
        depth=depth,
        loop_passes=(),
    )


def _register_image_provider(engine: Engine) -> None:
    """Only files an artifact provider claims reach a capture hook, and the saver writes a `.png`."""
    result = engine.handle_request(RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider))
    assert isinstance(result, RegisterArtifactProviderResultSuccess), result.result_details


def _write_workflow(  # noqa: PLR0913
    engine: Engine, host_dir: Path, workflow_name: str, *, node_type: str, node_name: str, library_name: str
) -> None:
    """Save a Start Flow -> `node_name` -> End Flow workflow as `<workflow_name>.py` in `host_dir`."""
    host_dir.mkdir(parents=True)
    engine.context_manager.push_workflow(workflow_name=workflow_name)
    flow_result = engine.handle_request(
        CreateFlowRequest(parent_flow_name=None, flow_name="ControlFlow_1", set_as_new_context=False)
    )
    assert isinstance(flow_result, CreateFlowResultSuccess), flow_result
    flow_name = flow_result.flow_name
    nodes = [
        ("TextStartNode", "Start Flow", WORKFLOW_LIBRARY_NAME),
        (node_type, node_name, library_name),
        ("TextEndNode", "End Flow", WORKFLOW_LIBRARY_NAME),
    ]
    for each_type, each_name, each_library in nodes:
        node_result = engine.handle_request(
            CreateNodeRequest(
                node_type=each_type,
                specific_library_name=each_library,
                node_name=each_name,
                override_parent_flow_name=flow_name,
                initial_setup=True,
            )
        )
        assert isinstance(node_result, CreateNodeResultSuccess), node_result
    for source, target in [("Start Flow", node_name), (node_name, "End Flow")]:
        connection_result = engine.handle_request(
            CreateConnectionRequest(
                source_node_name=source,
                source_parameter_name="exec_out",
                target_node_name=target,
                target_parameter_name="exec_in",
            )
        )
        assert connection_result.succeeded(), connection_result

    workflow_manager = engine.workflow_manager
    shape = workflow_manager.extract_workflow_shape(workflow_name, flow_name=flow_name)
    serialize_result = engine.handle_request(SerializeFlowToCommandsRequest(flow_name=flow_name))
    assert isinstance(serialize_result, SerializeFlowToCommandsResultSuccess), serialize_result
    commands = serialize_result.serialized_flow_commands
    metadata = WorkflowMetadata(
        name=workflow_name,
        schema_version=WorkflowMetadata.LATEST_SCHEMA_VERSION,
        engine_version_created_with="0.0.0",
        node_libraries_referenced=list(commands.node_dependencies.libraries),
        workflow_shape=WorkflowShape(inputs=shape["input"], outputs=shape["output"]),
    )
    content = workflow_manager.codegen.generate_workflow_file_content(
        serialized_flow_commands=commands, workflow_metadata=metadata
    )
    (host_dir / f"{workflow_name}.py").write_text(content)

    clear_result = engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
    assert isinstance(clear_result, ClearAllObjectStateResultSuccess), clear_result


def _register_host_library(
    engine: Engine, host_dir: Path, library_name: str, node_type: str, workflow_name: str
) -> None:
    """Register a library in `host_dir` whose only node is a Workflow node for `<workflow_name>.py`."""
    schema = {
        "name": library_name,
        "library_schema_version": "0.11.0",
        "metadata": {
            "author": "Test Fixture",
            "description": "Library holding one Workflow node",
            "library_version": "0.1.0",
            "engine_version": engine_version,
            "tags": ["test"],
            "dependencies": {"pip_dependencies": []},
        },
        "categories": [
            {"test": {"title": "test", "description": "Test nodes", "color": "border-gray-500", "icon": "Folder"}}
        ],
        "nodes": [],
        "workflow_nodes": [
            {
                "node_type": node_type,
                "workflow_path": f"{workflow_name}.py",
                "metadata": {"category": "test", "description": node_type, "display_name": node_type},
            }
        ],
    }
    library_json = host_dir / "griptape_nodes_library.json"
    library_json.write_text(json.dumps(schema, indent=2))
    result = engine.handle_request(RegisterLibraryFromFileRequest(file_path=str(library_json)))
    assert isinstance(result, RegisterLibraryFromFileResultSuccess), result
