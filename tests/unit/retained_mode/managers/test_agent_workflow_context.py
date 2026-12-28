"""Tests for the node types and flow the chat agent is given at the start of every run."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from griptape_nodes.exe_types.core_types import Parameter, ParameterMode
from griptape_nodes.exe_types.node_types import ControlNode
from griptape_nodes.node_library.library_declarations import LifecycleStage, LifecycleStageNodeProperty
from griptape_nodes.node_library.library_registry import (
    LibraryMetadata,
    LibraryRegistry,
    LibrarySchema,
    NodeDeprecationMetadata,
    NodeDeprecationReplacement,
    NodeMetadata,
)
from griptape_nodes.retained_mode.events.flow_events import (
    CreateFlowRequest,
    CreateFlowResultSuccess,
    FlowSummaryConnection,
    FlowSummaryNode,
    GetFlowSummaryResultSuccess,
)
from griptape_nodes.retained_mode.events.node_events import CreateNodeRequest, CreateNodeResultSuccess
from griptape_nodes.retained_mode.events.object_events import ClearAllObjectStateRequest
from griptape_nodes.retained_mode.managers.agent_manager import (
    _MAX_NODE_DESCRIPTION_LENGTH,
    _NO_FLOW_INSTRUCTION,
    _NO_WORKFLOW_INSTRUCTION,
    _NODE_TYPES_NOT_LISTED_INSTRUCTION,
    _TOOL_APPROVAL_INSTRUCTIONS,
    AgentManager,
    _build_agent_instructions,
    _compose_run_instructions,
    _render_flow,
    _render_node_types,
    _WorkflowContext,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from griptape_nodes.retained_mode.engine import Engine

_LIBRARY_NAME = "Chat Context Library"


class _ContextNode(ControlNode):
    def __init__(self, name: str, metadata: dict | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            Parameter(
                name="prompt",
                type="str",
                default_value="",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
                tooltip="prompt",
            )
        )

    def process(self) -> None:
        pass


def _metadata(category: str, description: str, *, deprecated: bool = False) -> NodeMetadata:
    deprecation = NodeDeprecationMetadata() if deprecated else None
    return NodeMetadata(category=category, description=description, display_name="", deprecation=deprecation)


def _flow(nodes: list[FlowSummaryNode], connections: list[FlowSummaryConnection]) -> GetFlowSummaryResultSuccess:
    return GetFlowSummaryResultSuccess(
        workflow_name="wf", flow_name="main", nodes=nodes, connections=connections, result_details="ok"
    )


class TestAgentInstructions:
    def test_base_instructions_point_at_the_given_context_and_batching(self) -> None:
        instructions = _build_agent_instructions(include_image_tool=False)

        assert "start with discovery" not in instructions
        assert "Work from the node types and the current flow given below" in instructions
        assert "GriptapeNodes_EventRequestBatch" in instructions

    def test_base_instructions_say_what_to_do_rather_than_what_not_to(self) -> None:
        instructions = _build_agent_instructions(include_image_tool=False)

        assert "Do not" not in instructions
        assert "NEVER" not in instructions

    def test_run_instructions_put_the_node_types_first_and_the_flow_last(self) -> None:
        composed = _compose_run_instructions(_WorkflowContext(node_types="NODE TYPES", flow="FLOW"), "RULES")

        assert composed == f"NODE TYPES\n\nRULES\n\n{_TOOL_APPROVAL_INSTRUCTIONS}\n\nFLOW"


class TestRenderNodeTypes:
    def test_one_line_per_node_type_under_its_library_and_category(self) -> None:
        libraries = {
            "Images": {
                "LoadImage": _metadata("image", "Loads an\n   image"),
                "Blur": _metadata("edit", "Blurs"),
                "OldLoader": _metadata("image", "Old loader", deprecated=True),
                "Bare": _metadata("image", ""),
            }
        }

        lines = _render_node_types(libraries).splitlines()

        assert lines[1:] == [
            "Library 'Images':",
            "  image:",
            "    - LoadImage: Loads an image",
            "    - OldLoader (deprecated, do not use for new work): Old loader",
            "    - Bare",
            "  edit:",
            "    - Blur: Blurs",
        ]

    def test_deprecated_node_type_names_its_replacement(self) -> None:
        libraries = {
            "Images": {
                "OldLoader": self._replaced_metadata(NodeDeprecationReplacement(library="Media", node_type="LoadImage"))
            },
            "Media": {"LoadImage": _metadata("image", "Loads an image")},
        }

        lines = _render_node_types(libraries).splitlines()

        assert "    - OldLoader (deprecated, use 'LoadImage' from library 'Media' instead): Old loader" in lines

    def test_replacement_without_a_library_is_in_the_deprecated_nodes_library(self) -> None:
        libraries = {
            "Images": {
                "OldLoader": self._replaced_metadata(NodeDeprecationReplacement(node_type="LoadImage")),
                "LoadImage": _metadata("image", "Loads an image"),
            }
        }

        lines = _render_node_types(libraries).splitlines()

        assert "    - OldLoader (deprecated, use 'LoadImage' from library 'Images' instead): Old loader" in lines

    def test_every_listed_replacement_is_named(self) -> None:
        libraries = {
            "Video": {
                "Seedance": self._replaced_metadata(
                    NodeDeprecationReplacement(node_type="Seedance20"),
                    NodeDeprecationReplacement(node_type="Seedance25"),
                    NodeDeprecationReplacement(node_type="NotListed"),
                ),
                "Seedance20": _metadata("video", "2.0"),
                "Seedance25": _metadata("video", "2.5"),
            }
        }

        line = _render_node_types(libraries).splitlines()[3]

        assert line == (
            "    - Seedance (deprecated, use 'Seedance20' from library 'Video' or "
            "'Seedance25' from library 'Video' instead): Old loader"
        )

    def test_deprecated_replacement_is_not_named(self) -> None:
        libraries = {
            "Images": {
                "OldLoader": self._replaced_metadata(NodeDeprecationReplacement(node_type="OlderLoader")),
                "OlderLoader": _metadata("image", "Older loader", deprecated=True),
            }
        }

        line = _render_node_types(libraries).splitlines()[3]

        assert line == "    - OldLoader (deprecated, do not use for new work): Old loader"

    def test_replacement_that_is_not_listed_is_not_named(self) -> None:
        libraries = {
            "Images": {
                "OldLoader": self._replaced_metadata(NodeDeprecationReplacement(library="Media", node_type="LoadImage"))
            }
        }

        line = _render_node_types(libraries).splitlines()[-1]

        assert line == "    - OldLoader (deprecated, do not use for new work): Old loader"

    def test_node_deprecated_only_by_its_lifecycle_stage_names_no_replacement(self) -> None:
        # No deprecation entry, so there are no replacements to read.
        libraries = {"Images": {"OldLoader": self._stage_deprecated_metadata("Old loader")}}

        line = _render_node_types(libraries).splitlines()[-1]

        assert line == "    - OldLoader (deprecated, do not use for new work): Old loader"

    def test_replacement_deprecated_by_its_lifecycle_stage_is_not_named(self) -> None:
        libraries = {
            "Images": {
                "OldLoader": self._replaced_metadata(NodeDeprecationReplacement(node_type="OlderLoader")),
                "OlderLoader": self._stage_deprecated_metadata("Older loader"),
            }
        }

        line = _render_node_types(libraries).splitlines()[3]

        assert line == "    - OldLoader (deprecated, do not use for new work): Old loader"

    @staticmethod
    def _stage_deprecated_metadata(description: str) -> NodeMetadata:
        return NodeMetadata(
            category="image",
            description=description,
            display_name="",
            declarations=[LifecycleStageNodeProperty(stage=LifecycleStage.DEPRECATED)],
        )

    @staticmethod
    def _replaced_metadata(*replacements: NodeDeprecationReplacement) -> NodeMetadata:
        return NodeMetadata(
            category="image",
            description="Old loader",
            display_name="",
            deprecation=NodeDeprecationMetadata(replacements=list(replacements)),
        )

    def test_long_description_is_cut(self) -> None:
        libraries = {"L": {"Wordy": _metadata("c", "word " * 100)}}

        line = _render_node_types(libraries).splitlines()[-1]

        assert line.endswith("...")
        assert len(line) == len("    - Wordy: ") + _MAX_NODE_DESCRIPTION_LENGTH


class TestRenderFlow:
    def test_empty_flow_says_so(self) -> None:
        assert _render_flow(_flow([], [])).endswith("The flow is empty.")

    def test_nodes_and_connections(self) -> None:
        nodes = [
            FlowSummaryNode(
                name="gen",
                type="Generate",
                library="L",
                group="loop",
                values={"prompt": "a fox"},
                multi_inputs=["images"],
                position={"x": 10.0, "y": 20.5},
            ),
            FlowSummaryNode(
                name="save", type="Save", library="L", group=None, values={}, multi_inputs=[], position=None
            ),
        ]
        connections = [FlowSummaryConnection(source="gen.image", target="save.image")]

        lines = _render_flow(_flow(nodes, connections)).splitlines()

        assert lines[1:] == [
            "Nodes:",
            "  - gen (Generate from 'L') in group 'loop' at (10.0, 20.5) values {\"prompt\": \"a fox\"} list inputs images",
            "  - save (Save from 'L')",
            "Connections:",
            "  - gen.image -> save.image",
        ]


@pytest.fixture
def chat_manager(engine: Engine) -> Iterator[AgentManager]:
    """An AgentManager over the real engine, with one registered node type and no flow open."""
    engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
    LibraryRegistry._clear()
    engine.library_manager._libraries_loading_complete.set()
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
    library.register_new_node_type(
        _ContextNode, NodeMetadata(category="text", description="Holds a prompt", display_name="Context")
    )
    manager = AgentManager.__new__(AgentManager)
    manager._engine = engine
    try:
        yield manager
    finally:
        engine.library_manager._libraries_loading_complete.set()
        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
        LibraryRegistry._clear()


class TestWorkflowContext:
    @pytest.mark.asyncio
    async def test_no_workflow_gives_the_node_types_and_says_to_open_one(self, chat_manager: AgentManager) -> None:
        context = await chat_manager._workflow_context(None, None)

        assert f"Library '{_LIBRARY_NAME}':\n  text:\n    - _ContextNode: Holds a prompt" in context.node_types
        assert context.flow == _NO_WORKFLOW_INSTRUCTION
        assert "EnsureWorkflowAndFlowRequest" in context.flow

    @pytest.mark.asyncio
    async def test_a_workflow_with_no_flow_says_to_create_one(self, engine: Engine, chat_manager: AgentManager) -> None:
        workflow = engine.open_workflow(engine.workflow_registry.register_unsaved("flowless").workflow_id)

        context = await chat_manager._workflow_context(workflow, workflow)

        assert context.flow == _NO_FLOW_INSTRUCTION

    @pytest.mark.asyncio
    async def test_libraries_still_loading_says_how_to_get_the_node_types_without_waiting(
        self, engine: Engine, chat_manager: AgentManager
    ) -> None:
        engine.library_manager._libraries_loading_complete.clear()

        # Loading never finishes in this test, so a wait of any length would time out here.
        context = await asyncio.wait_for(chat_manager._workflow_context(None, None), timeout=1)

        assert context.node_types == _NODE_TYPES_NOT_LISTED_INSTRUCTION
        assert "answers once libraries finish loading" in context.node_types

    @pytest.mark.asyncio
    async def test_node_types_are_listed_once_libraries_have_loaded(
        self, engine: Engine, chat_manager: AgentManager
    ) -> None:
        engine.library_manager._libraries_loading_complete.clear()
        assert (await chat_manager._workflow_context(None, None)).node_types == _NODE_TYPES_NOT_LISTED_INSTRUCTION

        engine.library_manager._libraries_loading_complete.set()

        assert f"Library '{_LIBRARY_NAME}':" in (await chat_manager._workflow_context(None, None)).node_types

    @pytest.mark.asyncio
    async def test_open_flow_gives_its_summary(self, engine: Engine, chat_manager: AgentManager) -> None:
        engine.context_manager.push_workflow(workflow_name="chat_context_wf")
        flow = engine.handle_request(
            CreateFlowRequest(parent_flow_name=None, flow_name="main", set_as_new_context=True)
        )
        assert isinstance(flow, CreateFlowResultSuccess), flow
        created = engine.handle_request(CreateNodeRequest(node_type="_ContextNode", node_name="writer"))
        assert isinstance(created, CreateNodeResultSuccess), created

        context = await chat_manager._workflow_context(engine.current_workflow(), engine.current_workflow())

        assert context.flow.startswith("Current flow: 'main',")
        assert f"  - writer (_ContextNode from '{_LIBRARY_NAME}')" in context.flow

    @pytest.mark.asyncio
    async def test_the_handed_workflow_is_described_not_another_open_one(
        self, engine: Engine, chat_manager: AgentManager
    ) -> None:
        described = engine.open_workflow(engine.workflow_registry.register_unsaved("described").workflow_id)
        engine.open_workflow(engine.workflow_registry.register_unsaved("beside").workflow_id)
        flow = described.handle_request(
            CreateFlowRequest(parent_flow_name=None, flow_name="main", set_as_new_context=True)
        )
        assert isinstance(flow, CreateFlowResultSuccess), flow

        handed = await chat_manager._workflow_context(described, described)
        unnamed = await chat_manager._workflow_context(None, None)

        assert handed.flow.startswith("Current flow: 'main',")
        # Handed none, it describes none rather than guessing.
        assert unnamed.flow == _NO_WORKFLOW_INSTRUCTION

    @pytest.mark.asyncio
    async def test_flow_that_cannot_be_rendered_is_left_out(
        self, engine: Engine, chat_manager: AgentManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine.context_manager.push_workflow(workflow_name="chat_context_wf")
        flow = engine.handle_request(
            CreateFlowRequest(parent_flow_name=None, flow_name="main", set_as_new_context=True)
        )
        assert isinstance(flow, CreateFlowResultSuccess), flow

        def unrenderable(_summary: object) -> str:
            msg = "Unknown format code"
            raise ValueError(msg)

        monkeypatch.setattr(f"{AgentManager.__module__}._render_flow", unrenderable)

        context = await chat_manager._workflow_context(engine.current_workflow(), engine.current_workflow())

        assert context.flow == ""
