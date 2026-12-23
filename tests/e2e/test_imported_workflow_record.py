"""The engine remembers what each workflow import ran: the workflow, its file, the file's hash and its node names (#6584).

The imported workflow is `loop_probe_workflow.py`: Start Flow, a for-each loop group named `Loop` whose body is
`Probe`, and End Flow. Its loop group has a subflow of its own, so an import of it creates two flows.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import anyio
import pytest

from griptape_nodes.common.workflow_nesting import ImportedWorkflow
from griptape_nodes.exe_types.node_types import NODE_GROUP_FLOW
from griptape_nodes.retained_mode.events.flow_events import DeleteFlowRequest, DeleteFlowResultSuccess
from griptape_nodes.retained_mode.events.library_events import (
    RegisterLibraryFromFileRequest,
    RegisterLibraryFromFileResultSuccess,
)
from griptape_nodes.retained_mode.events.node_events import DeleteNodeRequest, DeleteNodeResultSuccess
from griptape_nodes.retained_mode.events.object_events import RenameObjectRequest, RenameObjectResultSuccess
from griptape_nodes.retained_mode.events.workflow_events import (
    ImportWorkflowAsReferencedSubFlowRequest,
    ImportWorkflowAsReferencedSubFlowResultSuccess,
)
from griptape_nodes.retained_mode.file_metadata.provenance import hash_content
from tests.e2e.node_failure_support import create_node_in_flow, new_flow

if TYPE_CHECKING:
    from collections.abc import Callable

    from griptape_nodes.exe_types.flow import ControlFlow
    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

pytestmark = pytest.mark.timeout(300, method="thread")

FIXTURES_DIR = Path(__file__).parent / "fixtures"
WORKFLOW_LIBRARY_DIR = FIXTURES_DIR / "workflow_node_library"
LOOP_LIBRARY_DIR = FIXTURES_DIR / "iterative_group_library"
LIBRARY_NAME = "Workflow Node Library"
# The fixture loop group's library; the probe workflow's header names it.
LOOP_LIBRARY_NAME = "Griptape Nodes Library"
LOOP_PROBE_FILE = "loop_probe_workflow.py"
# The names loop_probe_workflow.py gives its nodes.
NODE_NAMES_IN_FILE = ("Start Flow", "Loop", "Probe", "End Flow")


class Import(NamedTuple):
    """One import of the probe workflow into the canvas flow."""

    workflow: WorkflowRuntime
    flow: ControlFlow


@pytest.fixture
def newline() -> str:
    """The line ending the probe workflow file is written with."""
    return "\n"


@pytest.fixture
def probe_workflow_path(tmp_path: Path, engine: Engine, materialize_library: Callable[..., Path], newline: str) -> Path:
    """Register the loop library and the workflow node library, and return the probe workflow's file."""
    loop_json = materialize_library(
        tmp_path / "loop_library",
        template=LOOP_LIBRARY_DIR / "griptape_nodes_library.json",
        node_file=LOOP_LIBRARY_DIR / "iterative_group_nodes.py",
        name=LOOP_LIBRARY_NAME,
    )
    loop_result = engine.handle_request(RegisterLibraryFromFileRequest(file_path=str(loop_json)))
    assert isinstance(loop_result, RegisterLibraryFromFileResultSuccess), loop_result

    library_json = materialize_library(
        tmp_path / "library",
        template=WORKFLOW_LIBRARY_DIR / "griptape_nodes_library.json",
        node_file=WORKFLOW_LIBRARY_DIR / "workflow_node_nodes.py",
        extra_files=[WORKFLOW_LIBRARY_DIR / "shout_workflow.py", WORKFLOW_LIBRARY_DIR / LOOP_PROBE_FILE],
    )
    schema = json.loads(library_json.read_text())
    schema["workflow_nodes"].append(
        {
            "node_type": "LoopProbeWorkflow",
            "workflow_path": LOOP_PROBE_FILE,
            "metadata": {"category": "test", "description": "loop probe", "display_name": "Loop Probe Workflow"},
        }
    )
    library_json.write_text(json.dumps(schema, indent=2))
    probe_path = library_json.parent / LOOP_PROBE_FILE
    probe_path.write_bytes(probe_path.read_text(encoding="utf-8").replace("\n", newline).encode("utf-8"))
    register_result = engine.handle_request(RegisterLibraryFromFileRequest(file_path=str(library_json)))
    assert isinstance(register_result, RegisterLibraryFromFileResultSuccess), register_result
    return probe_path


@pytest.fixture
def canvas_flow(engine: Engine, probe_workflow_path: Path) -> str:  # noqa: ARG001 - registers the libraries
    """The canvas flow of a new workflow, which the imports land in."""
    return new_flow(engine, "imported_workflow_record")


async def _import_probe(
    engine: Engine, canvas_flow: str, probe_workflow_path: Path, *, track_as_referenced: bool = True
) -> Import:
    workflow_name = probe_workflow_path.with_suffix("").as_posix()
    with engine.context_manager.flow(canvas_flow):
        result = await engine.ahandle_request(
            ImportWorkflowAsReferencedSubFlowRequest(
                workflow_name=workflow_name, flow_name=canvas_flow, track_as_referenced=track_as_referenced
            )
        )
    assert isinstance(result, ImportWorkflowAsReferencedSubFlowResultSuccess), result
    workflow = engine.current_workflow_or_none()
    assert workflow is not None
    return Import(workflow=workflow, flow=engine.flow_manager.get_flow_by_name_in(workflow, result.created_flow_name))


def _group_subflows_in(workflow: WorkflowRuntime, flow: ControlFlow) -> list[ControlFlow]:
    """The subflows of the groups in `flow`, which the import also created."""
    flow_manager = workflow.engine.flow_manager
    found = []
    for name, parent in workflow.flows.name_to_parent_name.items():
        if parent != flow.name:
            continue
        child = flow_manager.get_flow_by_name_in(workflow, name)
        if child.metadata.get("flow_type") == NODE_GROUP_FLOW:
            found.append(child)
    return found


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.asyncio
async def test_an_import_records_its_file_and_the_hash_of_the_bytes_run(
    engine: Engine, canvas_flow: str, probe_workflow_path: Path
) -> None:
    """The hash is of the file's bytes on disk, line endings included, not of the text Python read."""
    imported = await _import_probe(engine, canvas_flow, probe_workflow_path)
    file_bytes = await anyio.Path(probe_workflow_path).read_bytes()

    registered = engine.workflow_registry.find_by_path(probe_workflow_path)
    assert registered is not None
    assert registered.file_path is not None
    expected = ImportedWorkflow(file_path=registered.file_path, file_hash=hash_content(file_bytes))
    assert engine.flow_manager.imported_workflow_for(imported.workflow, imported.flow) == expected
    assert engine.flow_manager.get_referenced_workflow_name(imported.workflow, imported.flow) == registered.name


@pytest.mark.asyncio
async def test_an_import_copied_inline_has_no_records(
    engine: Engine, canvas_flow: str, probe_workflow_path: Path
) -> None:
    """An import that isn't tracked as referenced becomes the canvas's own content, so no workflow nests there."""
    imported = await _import_probe(engine, canvas_flow, probe_workflow_path, track_as_referenced=False)

    assert engine.flow_manager.imported_workflow_for(imported.workflow, imported.flow) is None
    assert imported.workflow.nodes.name_in_imported_workflow == {}


@pytest.mark.asyncio
async def test_a_group_subflow_inside_an_import_has_no_record(
    engine: Engine, canvas_flow: str, probe_workflow_path: Path
) -> None:
    """Only the import's top flow is recorded, though the import created its loop group's subflow too."""
    imported = await _import_probe(engine, canvas_flow, probe_workflow_path)

    group_subflows = _group_subflows_in(imported.workflow, imported.flow)
    assert len(group_subflows) == 1
    assert engine.flow_manager.imported_workflow_for(imported.workflow, group_subflows[0]) is None


@pytest.mark.asyncio
async def test_deleting_the_imported_flow_drops_its_records(
    engine: Engine, canvas_flow: str, probe_workflow_path: Path
) -> None:
    """Deleting the flow deletes its nodes, so neither the flow's record nor any node's file name is left."""
    imported = await _import_probe(engine, canvas_flow, probe_workflow_path)

    result = engine.handle_request(DeleteFlowRequest(flow_name=imported.flow.name))

    assert isinstance(result, DeleteFlowResultSuccess), result
    assert imported.workflow.flows.flow_to_imported_workflow == {}
    assert imported.workflow.nodes.name_in_imported_workflow == {}


@pytest.mark.asyncio
async def test_each_imported_node_keeps_the_name_its_file_gave_it(
    engine: Engine, canvas_flow: str, probe_workflow_path: Path
) -> None:
    """The second import's nodes are renamed because the first import took their names."""
    await _import_probe(engine, canvas_flow, probe_workflow_path)
    imported = await _import_probe(engine, canvas_flow, probe_workflow_path)

    names = imported.workflow.nodes.name_in_imported_workflow
    expected = {name: name for name in NODE_NAMES_IN_FILE}
    expected.update({f"{name}_1": name for name in NODE_NAMES_IN_FILE})
    assert names == expected


@pytest.mark.asyncio
async def test_renaming_or_deleting_an_imported_node_moves_or_drops_its_name(
    engine: Engine, canvas_flow: str, probe_workflow_path: Path
) -> None:
    """A renamed node keeps the name its file gave it; a deleted one leaves no entry."""
    imported = await _import_probe(engine, canvas_flow, probe_workflow_path)
    names = imported.workflow.nodes.name_in_imported_workflow

    rename_result = engine.handle_request(RenameObjectRequest(object_name="Probe", requested_name="Renamed Probe"))
    assert isinstance(rename_result, RenameObjectResultSuccess), rename_result
    assert names["Renamed Probe"] == "Probe"
    assert "Probe" not in names

    delete_result = engine.handle_request(DeleteNodeRequest(node_name="Renamed Probe"))
    assert isinstance(delete_result, DeleteNodeResultSuccess), delete_result
    assert "Renamed Probe" not in names


@pytest.mark.asyncio
async def test_a_node_created_outside_an_import_has_no_name_in_a_file(engine: Engine, canvas_flow: str) -> None:
    """A node the user places on the canvas wasn't created by an import, so nothing is recorded for it."""
    node_name = create_node_in_flow(engine, "ShoutNode", "Shout", canvas_flow, library_name=LIBRARY_NAME)

    workflow = engine.current_workflow_or_none()
    assert workflow is not None
    assert node_name not in workflow.nodes.name_in_imported_workflow
