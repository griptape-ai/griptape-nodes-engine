"""The view_canvas tool: offered by image support, returning a picture only to models that read images."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.messages import BinaryContent, ModelMessage, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from griptape_nodes.agents.pydantic_ai.canvas_tools import (
    VIEW_CANVAS_TOOL_NAME,
    CanvasViewer,
    ImageInputSupport,
    build_canvas_toolset,
    image_input_support,
)
from griptape_nodes.agents.pydantic_ai.runner import _stringify
from griptape_nodes.drivers.cloud_models import MODEL_CHOICES_ARGS, VISION_MODEL_CHOICES, ProviderID
from griptape_nodes.retained_mode.events.flow_events import CanvasLayoutBox
from griptape_nodes.retained_mode.managers.agent_manager import AgentManager
from griptape_nodes.retained_mode.managers.flow.canvas_layout import CanvasScene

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
