"""Tests for the node types and flow the chat agent is given at the start of every run."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from griptape_nodes.agents.pydantic_ai.skills import WorkspaceSkills
from griptape_nodes.exe_types.core_types import Parameter, ParameterMode
from griptape_nodes.exe_types.node_types import ControlNode
from griptape_nodes.node_library.library_registry import (
    LibraryMetadata,
    LibraryRegistry,
    LibrarySchema,
    NodeDeprecationMetadata,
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
    _NODE_PLACEMENT_INSTRUCTIONS,
    _NODE_TYPES_NOT_LISTED_INSTRUCTION,
    _TOOL_APPROVAL_INSTRUCTIONS,
    _VOICE_INSTRUCTIONS,
    AgentManager,
    _build_agent_instructions,
    _build_voice_instructions,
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

    def test_base_instructions_tell_the_agent_to_give_each_new_node_a_position_beside_its_source(self) -> None:
        instructions = _build_agent_instructions(include_image_tool=False)

        assert _NODE_PLACEMENT_INSTRUCTIONS in instructions
        assert "Set metadata.position on its GriptapeNodes_CreateNodeRequest" in instructions
        assert "x is that node's x plus its width plus 200" in instructions
        assert "always send both width and height" in instructions

    def test_run_instructions_put_the_node_types_first_and_the_flow_last(self) -> None:
        composed = _compose_run_instructions(_WorkflowContext(node_types="NODE TYPES", flow="FLOW"), "RULES")

        assert composed == f"NODE TYPES\n\nRULES\n\n{_TOOL_APPROVAL_INSTRUCTIONS}\n\nFLOW"


def _voice_instructions(
    personalization: str = "", skills: WorkspaceSkills | None = None, run_instructions: str = ""
) -> str:
    return _build_voice_instructions(
        personalization=personalization, skills=skills or WorkspaceSkills(), run_instructions=run_instructions
    )


class TestVoiceInstructions:
    def test_includes_the_users_personalization_after_how_to_talk(self) -> None:
        instructions = _voice_instructions("Call me Boss.")

        assert instructions.index(_VOICE_INSTRUCTIONS) < instructions.index("Call me Boss.")

    def test_leaves_personalization_out_when_there_is_none(self) -> None:
        assert _voice_instructions() == _VOICE_INSTRUCTIONS

    def test_ends_with_the_node_types_and_flow_the_run_instructions_carry(self) -> None:
        instructions = _voice_instructions("Call me Boss.", run_instructions="## Node types\nText")

        assert instructions.endswith("## Node types\nText")
        assert instructions.index("Call me Boss.") < instructions.index("## Node types")

    def test_lists_each_skill_with_its_description_and_sends_the_work_to_ask_agent(self) -> None:
        skills = WorkspaceSkills(
            names=["blender-rig", "color-grade"],
            descriptions={"blender-rig": "Rigs a character.", "color-grade": "Grades a shot."},
        )

        instructions = _voice_instructions(skills=skills)

        assert "- blender-rig: Rigs a character." in instructions
        assert "- color-grade: Grades a shot." in instructions
        assert "call ask_agent, name the skill in the request" in instructions

    def test_says_nothing_of_skills_when_there_are_none(self) -> None:
        assert "Skills the assistant has" not in _voice_instructions()

    def test_does_not_give_the_voice_agent_a_way_to_load_a_skill_itself(self) -> None:
        skills = WorkspaceSkills(names=["blender-rig"], descriptions={"blender-rig": "Rigs a character."})

        assert "load_skill" not in _voice_instructions(skills=skills)

    def test_turns_the_saved_personalization_into_sentences(self) -> None:
        saved = (
            '{"name":"Jason","role":"Artist","about":"Likes Blender.","tone":"sarcastic",'
            '"instructions":"Persona: Grippy"}'
        )

        instructions = _voice_instructions(saved)

        assert "Address the user as Jason." in instructions
        assert "The user's role: Artist." in instructions
        assert "About the user: Likes Blender." in instructions
        assert "Speak in a sarcastic tone." in instructions
        assert instructions.index("Speak in a sarcastic tone.") < instructions.index("Persona: Grippy")
        assert '{"name"' not in instructions

    def test_says_nothing_of_a_default_tone_or_an_empty_field(self) -> None:
        instructions = _voice_instructions('{"tone":"default","name":"  ","instructions":"Be brief."}')

        assert "tone" not in instructions.split(_VOICE_INSTRUCTIONS)[1]
        assert "Address the user" not in instructions
        assert "Be brief." in instructions

    @pytest.mark.parametrize("text", ["Call me Boss.", "{not json", "[1, 2]", "42"])
    def test_keeps_personalization_that_is_not_a_saved_object_as_it_is(self, text: str) -> None:
        assert text in _voice_instructions(text)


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

    def test_display_name_is_shown_when_it_differs_from_the_type_name(self) -> None:
        nano_banana = NodeMetadata(
            category="image",
            description="Generate images",
            display_name="Google Nano Banana Image Generation",
        )
        same_name = NodeMetadata(category="image", description="Blurs", display_name="Blur")
        spaced_name = NodeMetadata(category="image", description="Loads", display_name="Load Image")
        libraries = {"L": {"GoogleImageGeneration": nano_banana, "Blur": same_name, "LoadImage": spaced_name}}

        lines = _render_node_types(libraries).splitlines()

        assert '    - GoogleImageGeneration ("Google Nano Banana Image Generation"): Generate images' in lines
        assert "    - Blur: Blurs" in lines
        assert "    - LoadImage: Loads" in lines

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
                size={"width": 600, "height": 420},
            ),
            FlowSummaryNode(
                name="save", type="Save", library="L", group=None, values={}, multi_inputs=[], position=None
            ),
        ]
        connections = [FlowSummaryConnection(source="gen.image", target="save.image")]

        lines = _render_flow(_flow(nodes, connections)).splitlines()

        assert lines[1:] == [
            "Nodes:",
            "  - gen (Generate from 'L') in group 'loop' at (10.0, 20.5) size 600x420 values {\"prompt\": \"a fox\"} list inputs images",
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
