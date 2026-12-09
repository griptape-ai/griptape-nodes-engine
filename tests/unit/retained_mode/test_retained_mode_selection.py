from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from griptape_nodes.exe_types.node_types import DataNode
from griptape_nodes.node_library.library_registry import (
    LibraryMetadata,
    LibraryRegistry,
    LibrarySchema,
    NodeMetadata,
)
from griptape_nodes.retained_mode.events.flow_events import CreateFlowRequest, CreateFlowResultSuccess
from griptape_nodes.retained_mode.events.node_events import CreateNodeRequest, CreateNodeResultSuccess
from griptape_nodes.retained_mode.events.object_events import ClearAllObjectStateRequest
from griptape_nodes.retained_mode.retained_mode import RetainedMode

if TYPE_CHECKING:
    from collections.abc import Generator

    from griptape_nodes.retained_mode.engine import Engine

_LIBRARY_NAME = "retained-mode-selection-test-library"


class _SelectNode(DataNode):
    def process(self) -> None:
        pass


@pytest.fixture
def nodes(engine: Engine) -> Generator[list[str], None, None]:
    """Nodes n1, n2 and m1 in a fresh flow, with nothing selected."""
    engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
    LibraryRegistry._clear()
    schema = LibrarySchema(
        name=_LIBRARY_NAME,
        library_schema_version=LibrarySchema.LATEST_SCHEMA_VERSION,
        metadata=LibraryMetadata(
            author="test", description="test", library_version="0.1.0", engine_version="0.0.0", tags=[]
        ),
        categories=[],
        nodes=[],
    )
    library = LibraryRegistry.generate_new_library(schema)
    library.register_new_node_type(_SelectNode, NodeMetadata(category="test", description="d", display_name="Select"))
    engine.context_manager.push_workflow(workflow_name="selection_wf")
    flow = engine.handle_request(CreateFlowRequest(parent_flow_name=None, flow_name="canvas"))
    assert isinstance(flow, CreateFlowResultSuccess), flow

    names = ["n1", "n2", "m1"]
    for name in names:
        created = engine.handle_request(
            CreateNodeRequest(node_type="_SelectNode", specific_library_name=_LIBRARY_NAME, node_name=name)
        )
        assert isinstance(created, CreateNodeResultSuccess), created
    try:
        yield names
    finally:
        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
        LibraryRegistry._clear()


class TestSelectAndLs:
    def test_select_modes_return_and_read_back_the_ordered_selection(self, nodes: list[str]) -> None:  # noqa: ARG002
        assert RetainedMode.select("n2", "n1") == ["n2", "n1"]
        assert RetainedMode.ls(selected=True) == ["n2", "n1"]

        assert RetainedMode.select("m*", add=True) == ["n2", "n1", "m1"]
        assert RetainedMode.select("n1", toggle=True) == ["n2", "m1"]
        assert RetainedMode.select("n2", deselect=True) == ["m1"]
        assert RetainedMode.select(type="_SelectNode") == ["n1", "n2", "m1"]
        assert RetainedMode.select(clear=True) == []
        assert RetainedMode.ls(selected=True) == []

    def test_ls_selected_applies_the_other_filters(self, nodes: list[str]) -> None:  # noqa: ARG002
        RetainedMode.select("n1", "m1")
        assert RetainedMode.ls(selected=True, name="^n") == ["n1"]

    def test_ls_without_selected_still_lists_every_object(self, nodes: list[str]) -> None:
        RetainedMode.select("n1")
        assert set(nodes) <= set(RetainedMode.ls())

    def test_conflicting_modes_raise(self, nodes: list[str]) -> None:  # noqa: ARG002
        with pytest.raises(ValueError, match="only one can be used"):
            RetainedMode.select("n1", add=True, toggle=True)

    def test_an_unknown_type_raises_and_leaves_the_selection(self, nodes: list[str]) -> None:  # noqa: ARG002
        RetainedMode.select("n1")
        with pytest.raises(ValueError, match="no node has that type"):
            RetainedMode.select(type="Agnet")
        assert RetainedMode.ls(selected=True) == ["n1"]

    def test_a_library_selects_its_nodes_and_narrows_a_type(self, nodes: list[str]) -> None:
        assert RetainedMode.select(library=_LIBRARY_NAME) == nodes
        assert RetainedMode.select(type="_SelectNode", library=_LIBRARY_NAME) == nodes

    def test_an_unknown_library_or_type_in_a_library_raises(self, nodes: list[str]) -> None:  # noqa: ARG002
        RetainedMode.select("n1")
        with pytest.raises(ValueError, match="no node is in that library"):
            RetainedMode.select(library="other-library")
        with pytest.raises(ValueError, match="no node matches"):
            RetainedMode.select(type="_SelectNode", library="other-library")
        assert RetainedMode.ls(selected=True) == ["n1"]

    def test_brackets_are_literal_so_a_missing_bracketed_name_does_not_select_a_lookalike(
        self,
        engine: Engine,
        nodes: list[str],  # noqa: ARG002
    ) -> None:
        for name in ("Image [2]", "Image 2"):
            engine.handle_request(
                CreateNodeRequest(node_type="_SelectNode", specific_library_name=_LIBRARY_NAME, node_name=name)
            )
        assert RetainedMode.select("Image [2]") == ["Image [2]"]
        assert RetainedMode.select("Image ?") == ["Image 2"]
        assert RetainedMode.select("Image [2]*") == ["Image [2]"]
        with pytest.raises(ValueError, match="no node with that name"):
            RetainedMode.select("n[1]")

    def test_a_glob_that_matches_nothing_is_not_an_error(self, nodes: list[str]) -> None:  # noqa: ARG002
        RetainedMode.select("n1")
        assert RetainedMode.select("zzz*") == []

    def test_a_flow_cannot_be_selected(self, nodes: list[str]) -> None:  # noqa: ARG002
        assert RetainedMode.select("m*") == ["m1"]
        with pytest.raises(ValueError, match="no node with that name"):
            RetainedMode.select("canvas")

    def test_an_unknown_name_raises_and_leaves_the_selection(self, nodes: list[str]) -> None:  # noqa: ARG002
        RetainedMode.select("n1")
        with pytest.raises(ValueError, match="no node with that name"):
            RetainedMode.select("missing")
        assert RetainedMode.ls(selected=True) == ["n1"]


class TestWithNoWorkflowOpen:
    def test_select_and_ls_selected_raise(self, engine: Engine) -> None:
        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
        with pytest.raises(ValueError, match="workflow"):
            RetainedMode.select("n1")
        with pytest.raises(ValueError, match="workflow"):
            RetainedMode.ls(selected=True)
