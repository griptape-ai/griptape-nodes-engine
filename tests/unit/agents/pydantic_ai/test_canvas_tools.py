"""The view_canvas tool: offered by image support, returning a picture only to models that read images."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.messages import (
    BinaryContent,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from griptape_nodes.agents.pydantic_ai.canvas_tools import (
    VIEW_CANVAS_TOOL_NAME,
    CanvasViewer,
    ImageInputSupport,
    build_canvas_toolset,
    drop_older_canvas_pictures,
    image_input_support,
)
from griptape_nodes.agents.pydantic_ai.runner import _stringify
from griptape_nodes.drivers.cloud_models import MODEL_CHOICES_ARGS, VISION_MODEL_CHOICES, ProviderID
from griptape_nodes.retained_mode.events.flow_events import CanvasLayoutBox, CanvasLayoutProblemKind
from griptape_nodes.retained_mode.managers.agent_manager import AgentManager
from griptape_nodes.retained_mode.managers.flow.canvas_layout import (
    MAX_DESCRIBED_PROBLEMS,
    CanvasScene,
    find_layout_problems,
)

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_TEXT_ONLY_MODEL = next(str(model["name"]) for model in MODEL_CHOICES_ARGS if not model.get("vision"))


def _scene() -> CanvasScene:
    box = CanvasLayoutBox(
        name="Prompt",
        type="T",
        x=0,
        y=0,
        width=400,
        height=300,
        group=None,
        is_group=False,
        is_note=False,
        size_estimated=False,
    )
    return CanvasScene(flow_name="main", boxes=[box], wires=[])


class TestImageInputSupport:
    def test_catalog_vision_model_reads_images(self) -> None:
        support = image_input_support(
            ProviderID.GRIPTAPE_CLOUD, VISION_MODEL_CHOICES[0], profile_supports_image_input=True
        )

        assert support == ImageInputSupport.SUPPORTED

    def test_catalog_text_only_model_does_not(self) -> None:
        support = image_input_support(ProviderID.GRIPTAPE_CLOUD, _TEXT_ONLY_MODEL, profile_supports_image_input=True)

        assert support == ImageInputSupport.UNSUPPORTED

    def test_local_model_is_unknown_even_when_the_profile_says_yes(self) -> None:
        support = image_input_support(ProviderID.OLLAMA, "llama3", profile_supports_image_input=True)

        assert support == ImageInputSupport.UNKNOWN

    def test_a_profile_that_says_no_wins(self) -> None:
        support = image_input_support(ProviderID.OLLAMA, "llama3", profile_supports_image_input=False)

        assert support == ImageInputSupport.UNSUPPORTED

    def test_anthropic_model_outside_the_catalog_reads_images(self) -> None:
        support = image_input_support(ProviderID.ANTHROPIC, "claude-new-model", profile_supports_image_input=True)

        assert support == ImageInputSupport.SUPPORTED


class TestBuildCanvasToolset:
    def test_not_offered_to_a_model_that_cannot_read_images(self) -> None:
        assert build_canvas_toolset(_scene, ImageInputSupport.UNSUPPORTED) is None

    @pytest.mark.parametrize("support", [ImageInputSupport.SUPPORTED, ImageInputSupport.UNKNOWN])
    def test_offered_otherwise(self, support: ImageInputSupport) -> None:
        toolset = build_canvas_toolset(_scene, support)

        assert toolset is not None
        assert list(toolset.tools) == [VIEW_CANVAS_TOOL_NAME]


class TestViewCanvas:
    def test_description_says_the_picture_is_the_agents_own_drawing(self) -> None:
        description = CanvasViewer.view_canvas.__doc__ or ""

        assert "your own drawing of the canvas" in description
        assert "did not share it" in description

    @pytest.mark.asyncio
    async def test_vision_model_gets_the_description_and_a_png(self) -> None:
        result = await CanvasViewer(_scene, include_image=True).view_canvas()

        assert isinstance(result, list)
        text, image = result
        assert isinstance(text, str)
        assert "Overview of the canvas of Flow 'main'" in text
        assert isinstance(image, BinaryContent)
        assert image.media_type == "image/png"
        assert image.data.startswith(_PNG_SIGNATURE)

    @pytest.mark.asyncio
    async def test_unknown_model_gets_text_and_is_pointed_at_the_layout_check(self) -> None:
        result = await CanvasViewer(_scene, include_image=False).view_canvas()

        assert isinstance(result, str)
        assert "Overview of the canvas" in result
        assert "GetCanvasLayoutRequest" in result

    @pytest.mark.asyncio
    async def test_no_flow_says_so(self) -> None:
        result = await CanvasViewer(lambda: None, include_image=True).view_canvas()

        assert result == "No flow is open, so there is no canvas to view. Open or create a workflow first."

    @pytest.mark.asyncio
    async def test_unknown_focus_name_asks_the_model_to_retry(self) -> None:
        with pytest.raises(ModelRetry, match="'Nope'"):
            await CanvasViewer(_scene, include_image=True).view_canvas(focus=["Nope"])

    @pytest.mark.asyncio
    async def test_the_picture_reaches_the_model_in_the_tool_result(self) -> None:
        toolset = build_canvas_toolset(_scene, ImageInputSupport.SUPPORTED)
        assert toolset is not None

        def call_then_finish(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            if len(messages) == 1:
                return ModelResponse(parts=[ToolCallPart(tool_name=VIEW_CANVAS_TOOL_NAME, args={})])
            return ModelResponse(parts=[TextPart(content="done")])

        result = await Agent(FunctionModel(call_then_finish), toolsets=[toolset]).run("look")

        returns = [
            part
            for message in result.all_messages()
            for part in getattr(message, "parts", [])
            if isinstance(part, ToolReturnPart)
        ]
        content = returns[0].content
        assert isinstance(content, list)
        assert any(isinstance(item, BinaryContent) and item.media_type == "image/png" for item in content)


def test_tool_result_shown_in_the_editor_names_the_image_instead_of_its_bytes() -> None:
    """The editor's tool result card gets the text and a short note, not kilobytes of PNG."""
    shown = _stringify(["Overview", BinaryContent(data=b"12345", media_type="image/png")])

    assert shown == "Overview\n<image/png, 5 bytes>"


class TestAgentManagerCanvasToolsets:
    @staticmethod
    def _runner(provider: str, model_name: str) -> MagicMock:
        runner = MagicMock(provider=provider, model_name=model_name)
        runner.model.profile = {}
        return runner

    def test_no_tool_without_a_workflow(self) -> None:
        # _canvas_toolsets reads no manager state, so a bare instance is enough.
        manager = AgentManager.__new__(AgentManager)

        assert manager._canvas_toolsets(None, self._runner(ProviderID.GRIPTAPE_CLOUD, VISION_MODEL_CHOICES[0])) == []

    def test_no_tool_for_a_text_only_model(self) -> None:
        # _canvas_toolsets reads no manager state, so a bare instance is enough.
        manager = AgentManager.__new__(AgentManager)

        assert manager._canvas_toolsets(MagicMock(), self._runner(ProviderID.GRIPTAPE_CLOUD, _TEXT_ONLY_MODEL)) == []

    def test_tool_for_a_vision_model(self) -> None:
        # _canvas_toolsets reads no manager state, so a bare instance is enough.
        manager = AgentManager.__new__(AgentManager)

        toolsets = manager._canvas_toolsets(
            MagicMock(), self._runner(ProviderID.GRIPTAPE_CLOUD, VISION_MODEL_CHOICES[0])
        )

        assert len(toolsets) == 1


def _box(name: str, x: float, y: float, **kwargs: object) -> CanvasLayoutBox:
    fields: dict = {
        "type": "T",
        "width": 400,
        "height": 300,
        "group": None,
        "is_group": False,
        "is_note": False,
        "size_estimated": False,
    }
    fields.update(kwargs)
    return CanvasLayoutBox(name=name, x=x, y=y, **fields)


class TestViewCanvasProblemList:
    @pytest.mark.asyncio
    async def test_lists_at_most_the_shared_cap_and_says_how_many_more(self) -> None:
        # 15 boxes on one spot overlap pairwise: 105 problems.
        boxes = [_box(f"Node{i}", 0, 0) for i in range(15)]
        viewer = CanvasViewer(lambda: CanvasScene(flow_name="main", boxes=boxes, wires=[]), include_image=False)

        result = await viewer.view_canvas()

        assert isinstance(result, str)
        problem_lines = [line for line in result.splitlines() if line.startswith("- ") and "overlap" in line]
        assert len(problem_lines) == MAX_DESCRIBED_PROBLEMS
        assert f"- ... and {105 - MAX_DESCRIBED_PROBLEMS} more;" in result


class TestUnsizedGroupBox:
    def test_members_of_a_group_with_no_stored_size_are_not_reported_outside_it(self) -> None:
        group = _box("Group", 0, 0, width=400, height=200, is_group=True, size_estimated=True)
        member = _box("Member", 300, 94, width=300, height=200, group="Group")

        problems = find_layout_problems([group, member])

        assert all(problem.kind != CanvasLayoutProblemKind.OUTSIDE_GROUP for problem in problems)

    def test_members_of_a_sized_group_still_are(self) -> None:
        group = _box("Group", 0, 0, width=400, height=200, is_group=True)
        member = _box("Member", 300, 94, width=300, height=200, group="Group")

        problems = find_layout_problems([group, member])

        assert any(problem.kind == CanvasLayoutProblemKind.OUTSIDE_GROUP for problem in problems)


def _picture_return(call_id: str) -> ModelRequest:
    return ModelRequest(
        parts=[
            ToolReturnPart(
                tool_name=VIEW_CANVAS_TOOL_NAME,
                content=[f"description {call_id}", BinaryContent(data=_PNG_SIGNATURE, media_type="image/png")],
                tool_call_id=call_id,
            )
        ]
    )


def _return_content(message: ModelMessage) -> list[object]:
    assert isinstance(message, ModelRequest)
    part = message.parts[0]
    assert isinstance(part, ToolReturnPart)
    content: object = part.content
    assert isinstance(content, list)
    return list(content)


class TestDropOlderCanvasPictures:
    def test_keeps_only_the_latest_picture_and_every_description(self) -> None:
        messages: list[ModelMessage] = [
            _picture_return("a"),
            ModelResponse(parts=[TextPart("ok")]),
            _picture_return("b"),
        ]

        pruned = drop_older_canvas_pictures(messages)

        assert _return_content(pruned[0])[0] == "description a"
        assert not any(isinstance(item, BinaryContent) for item in _return_content(pruned[0]))
        assert any(isinstance(item, BinaryContent) for item in _return_content(pruned[2]))
        # The input is left alone: the run in progress may still hold it.
        assert any(isinstance(item, BinaryContent) for item in _return_content(messages[0]))

    def test_a_single_picture_is_kept(self) -> None:
        messages: list[ModelMessage] = [_picture_return("a")]

        assert drop_older_canvas_pictures(messages) == messages
