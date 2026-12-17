"""The `view_canvas` tool: lets the sidebar agent look at a schematic of the flow it is working on.

The picture is drawn by the engine (`canvas_render`), so it works without the editor attached. It
is returned to the model as an image, which only helps a model that reads images:

- a model known to read images gets the picture and its description;
- a model known not to gets no tool at all, and checks its layout with `GetCanvasLayoutRequest`;
- a model the engine knows nothing about (a local or custom endpoint) gets the tool, but it answers
  with the description only and points at `GetCanvasLayoutRequest`, since an image it can't read
  would only waste the turn.

The tool is built per run, because the cached agent is shared by chats about different workflows.
"""

from __future__ import annotations

import asyncio
import dataclasses
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from pydantic_ai import Tool
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.messages import BinaryContent, ModelRequest, ToolReturnPart
from pydantic_ai.toolsets import FunctionToolset

from griptape_nodes.drivers.cloud_models import MODEL_CHOICES_ARGS, VISION_MODEL_CHOICES, ProviderID
from griptape_nodes.retained_mode.managers.flow.canvas_layout import find_layout_problems
from griptape_nodes.retained_mode.managers.flow.canvas_render import CanvasViewError, render_canvas

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from pydantic_ai.messages import ModelMessage, ModelRequestPart

    from griptape_nodes.retained_mode.managers.flow.canvas_layout import CanvasScene

VIEW_CANVAS_TOOL_NAME = "view_canvas"
"""Name the canvas tool registers under."""

_CATALOG_MODEL_NAMES = frozenset(str(model["name"]) for model in MODEL_CHOICES_ARGS)
# Providers that serve the Griptape Cloud catalog's own model ids, so its `vision` flag applies.
_CATALOG_PROVIDERS = frozenset({ProviderID.GRIPTAPE_CLOUD, ProviderID.ANTHROPIC})

_NO_FLOW_MESSAGE = "No flow is open, so there is no canvas to view. Open or create a workflow first."
_TEXT_ONLY_NOTE = (
    "The image was left out because this model may not be able to read images. Use the description above, "
    "and call GriptapeNodes_GetCanvasLayoutRequest for every node's box in canvas coordinates."
)
_OLDER_PICTURE_NOTE = (
    "(An earlier canvas picture was here. Only the latest one is kept; call view_canvas to see the canvas now.)"
)


class ImageInputSupport(StrEnum):
    """Whether a chat model can read an image returned by a tool."""

    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


def image_input_support(provider: str, model_name: str, *, profile_supports_image_input: bool) -> ImageInputSupport:
    """Whether `model_name` on `provider` reads images.

    The Griptape Cloud catalog says so for its own models. Pydantic AI's model profile can only say
    no: its default is yes when nothing is known, so a yes from it counts only for the Anthropic API,
    whose models all read images.
    """
    if not profile_supports_image_input:
        return ImageInputSupport.UNSUPPORTED
    if provider in _CATALOG_PROVIDERS:
        if model_name in VISION_MODEL_CHOICES:
            return ImageInputSupport.SUPPORTED
        if model_name in _CATALOG_MODEL_NAMES:
            return ImageInputSupport.UNSUPPORTED
    if provider == ProviderID.ANTHROPIC:
        return ImageInputSupport.SUPPORTED
    return ImageInputSupport.UNKNOWN


def build_canvas_toolset(
    read_scene: Callable[[], CanvasScene | None], support: ImageInputSupport
) -> FunctionToolset[Any] | None:
    """The `view_canvas` tool for one run; None when the model can't read images.

    Args:
        read_scene: Reads the run's current flow; None when it has no flow open.
        support: Whether the run's model reads images.
    """
    if support == ImageInputSupport.UNSUPPORTED:
        return None
    viewer = CanvasViewer(read_scene, include_image=support == ImageInputSupport.SUPPORTED)
    return FunctionToolset([Tool(viewer.view_canvas, name=VIEW_CANVAS_TOOL_NAME, takes_ctx=False)])


class CanvasViewer:
    """Draws the run's flow when the agent asks to see it."""

    def __init__(self, read_scene: Callable[[], CanvasScene | None], *, include_image: bool) -> None:
        self._read_scene = read_scene
        self._include_image = include_image

    async def view_canvas(
        self, tile: str | None = None, focus: list[str] | None = None
    ) -> str | list[str | BinaryContent]:
        """Look at a schematic picture of the current flow's canvas, to check how a layout reads.

        The picture is your own drawing of the canvas, made by the engine when you call this. The user
        did not share it and does not see it, so never call it a screenshot or an image from the user.
        Call it after you move, group, or add nodes, when you want to see the result. It is never
        needed to build or run a workflow. With no arguments you get an overview. When the canvas is
        too big to read in one picture, the overview is split into tiles (A1, B2, ...) and the text
        lists the nodes in each; call again with one `tile`, or with `focus`.

        Args:
            tile: One tile of the overview, such as "B2". Leave empty for the overview.
            focus: Names of groups or nodes to zoom in on. Leave empty for the overview.

        Returns:
            The picture and a description: what area of the canvas it shows, how image pixels map
            to canvas coordinates, and the layout problems found.
        """
        scene = self._read_scene()
        if scene is None:
            return _NO_FLOW_MESSAGE
        problems = find_layout_problems(scene.boxes)
        try:
            # Drawing and PNG encoding are CPU work; keep them off the event loop.
            picture = await asyncio.to_thread(render_canvas, scene, problems, tile=tile, focus=focus)
        except CanvasViewError as exc:
            raise ModelRetry(str(exc)) from exc
        if not self._include_image:
            return f"{picture.description}\n{_TEXT_ONLY_NOTE}"
        return [picture.description, BinaryContent(data=picture.png, media_type="image/png")]


def drop_older_canvas_pictures(messages: Sequence[ModelMessage]) -> list[ModelMessage]:
    """The thread with only its latest canvas picture; earlier ones become a short note.

    Saved history is resent on every later turn, so each picture kept would be paid for again on every
    model request. The pictures' descriptions stay.
    """
    picture_parts = [
        (message_index, part_index)
        for message_index, message in enumerate(messages)
        if isinstance(message, ModelRequest)
        for part_index, part in enumerate(message.parts)
        if _is_canvas_picture(part)
    ]
    older = set(picture_parts[:-1])
    if not older:
        return list(messages)
    pruned: list[ModelMessage] = []
    for message_index, message in enumerate(messages):
        if not isinstance(message, ModelRequest):
            pruned.append(message)
            continue
        parts = [
            _without_picture(part) if (message_index, part_index) in older else part
            for part_index, part in enumerate(message.parts)
        ]
        pruned.append(dataclasses.replace(message, parts=parts))
    return pruned


def _is_canvas_picture(part: ModelRequestPart) -> bool:
    if not isinstance(part, ToolReturnPart) or part.tool_name != VIEW_CANVAS_TOOL_NAME:
        return False
    content: object = part.content
    if not isinstance(content, list):
        return False
    return any(isinstance(item, BinaryContent) for item in content)


def _without_picture(part: ModelRequestPart) -> ModelRequestPart:
    if not isinstance(part, ToolReturnPart):
        return part
    content: object = part.content
    if not isinstance(content, list):
        return part
    kept = [_OLDER_PICTURE_NOTE if isinstance(item, BinaryContent) else item for item in content]
    return dataclasses.replace(part, content=kept)
