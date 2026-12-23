"""Helpers for e2e tests that build a workflow file at runtime and register a Workflow node for it.

Building the workflow in the test, rather than committing it, keeps the test independent of the
generated fixture files, which change whenever the code generator does.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, NamedTuple

from griptape_nodes.common.workflow_nesting import WorkflowNodeLevel
from griptape_nodes.node_library.workflow_registry import WorkflowMetadata, WorkflowShape
from griptape_nodes.retained_mode.events.artifact_events import (
    RegisterArtifactProviderRequest,
    RegisterArtifactProviderResultSuccess,
)
from griptape_nodes.retained_mode.events.connection_events import CreateConnectionRequest
from griptape_nodes.retained_mode.events.flow_events import (
    CreateFlowRequest,
    CreateFlowResultSuccess,
    SerializeFlowToCommandsRequest,
    SerializeFlowToCommandsResultSuccess,
)
from griptape_nodes.retained_mode.events.node_events import CreateNodeRequest, CreateNodeResultSuccess
from griptape_nodes.retained_mode.events.object_events import (
    ClearAllObjectStateRequest,
    ClearAllObjectStateResultSuccess,
)
from griptape_nodes.retained_mode.file_metadata.provenance import hash_content
from griptape_nodes.retained_mode.managers.artifact_providers.image.image_artifact_provider import (
    ImageArtifactProvider,
)
from griptape_nodes.utils.version_utils import engine_version

if TYPE_CHECKING:
    from pathlib import Path

    from griptape_nodes.common.loop_body_scope import LoopPass
    from griptape_nodes.retained_mode.engine import Engine

WORKFLOW_LIBRARY_NAME = "Workflow Node Library"
START_NODE = "Start Flow"
END_NODE = "End Flow"


class MiddleNode(NamedTuple):
    """The one node a written workflow runs between its Start Flow and End Flow nodes."""

    node_type: str
    node_name: str
    library_name: str


def write_one_node_workflow(engine: Engine, host_dir: Path, workflow_name: str, middle: MiddleNode) -> Path:
    """Save a Start Flow -> `middle` -> End Flow workflow as `<workflow_name>.py` in `host_dir`, and return its path.

    The workflow is built in `engine` and cleared again afterwards, so the test starts from a clean slate.
    """
    host_dir.mkdir(parents=True)
    engine.context_manager.push_workflow(workflow_name=workflow_name)
    flow_result = engine.handle_request(
        CreateFlowRequest(parent_flow_name=None, flow_name="ControlFlow_1", set_as_new_context=False)
    )
    assert isinstance(flow_result, CreateFlowResultSuccess), flow_result
    flow_name = flow_result.flow_name
    nodes = [
        MiddleNode("TextStartNode", START_NODE, WORKFLOW_LIBRARY_NAME),
        middle,
        MiddleNode("TextEndNode", END_NODE, WORKFLOW_LIBRARY_NAME),
    ]
    for node in nodes:
        node_result = engine.handle_request(
            CreateNodeRequest(
                node_type=node.node_type,
                specific_library_name=node.library_name,
                node_name=node.node_name,
                override_parent_flow_name=flow_name,
                initial_setup=True,
            )
        )
        assert isinstance(node_result, CreateNodeResultSuccess), node_result
    for source, target in [(START_NODE, middle.node_name), (middle.node_name, END_NODE)]:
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
    workflow_path = host_dir / f"{workflow_name}.py"
    workflow_path.write_text(content)

    clear_result = engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
    assert isinstance(clear_result, ClearAllObjectStateResultSuccess), clear_result
    return workflow_path


def write_workflow_node_library(host_dir: Path, library_name: str, node_type: str, workflow_file_name: str) -> Path:
    """Write a library in `host_dir` whose only node is a Workflow node for `workflow_file_name`; return its JSON."""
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
                "workflow_path": workflow_file_name,
                "metadata": {"category": "test", "description": node_type, "display_name": node_type},
            }
        ],
    }
    library_json = host_dir / "griptape_nodes_library.json"
    library_json.write_text(json.dumps(schema, indent=2))
    return library_json


def expected_level(
    engine: Engine, workflow_path: Path, node_name: str, depth: int, loop_passes: tuple[LoopPass, ...] = ()
) -> WorkflowNodeLevel:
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
        loop_passes=loop_passes,
    )


def register_image_provider(engine: Engine) -> None:
    """Only files an artifact provider claims reach a capture hook, and the test savers write `.png` files."""
    result = engine.handle_request(RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider))
    assert isinstance(result, RegisterArtifactProviderResultSuccess), result.result_details
