"""Draw a flow's canvas as a schematic PNG for an agent to look at.

Boxes and wires go in, an image and a description come out. Nothing here reads the engine, so the
picture is the same every time for the same layout and can be tested without a model.

One image per call, never more than `MAX_IMAGE_SIDE` pixels on its longest side. When the whole
canvas would be drawn smaller than `MIN_LEGIBLE_SCALE`, the overview carries a labelled tile grid
(A1, B2, ...) and the description lists the nodes in each tile, so a follow-up call can ask for one
tile, or focus on named groups and nodes.
"""

from __future__ import annotations

import io
import math
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple

from PIL import Image, ImageColor, ImageDraw, ImageFont

from griptape_nodes.retained_mode.managers.flow_layout import GROUP_HEADER_HEIGHT, PlacedBox, group_wall_boxes

if TYPE_CHECKING:
    from collections.abc import Sequence

    from griptape_nodes.retained_mode.events.flow_events import CanvasLayoutBox, CanvasLayoutProblem
    from griptape_nodes.retained_mode.managers.flow.canvas_layout import CanvasScene

# Longest side of the image, in pixels. Larger images cost the model more and gain little.
MAX_IMAGE_SIDE = 1600
# Below this many image pixels per canvas unit, node names become too small to read.
MIN_LEGIBLE_SCALE = 0.5
# Drawing larger than the canvas only makes the picture blurrier.
MAX_SCALE = 1.0
# Side of one overview tile in canvas units. A tile drawn on its own fits the image near full scale.
TILE_SIZE = 1500.0
# Empty space drawn around the boxes, in canvas units.
CANVAS_MARGIN = 40.0
# Extra space kept around focused groups and nodes, in canvas units.
FOCUS_MARGIN = 80.0
# Node names are drawn at this size at full scale, and never smaller than the minimum.
LABEL_FONT_SIZE = 18
MIN_LABEL_FONT_SIZE = 10
TILE_LABEL_FONT_SIZE = 28
# Names listed per tile before the rest are counted.
MAX_NAMES_PER_TILE = 30

_BACKGROUND = (245, 246, 248)
_NODE_FILL = (255, 255, 255)
_NODE_OUTLINE = (60, 60, 60)
_NOTE_FILL = (255, 244, 179)
_NOTE_OUTLINE = (190, 160, 40)
_GROUP_FILL = (226, 235, 250)
_GROUP_HEADER = (196, 212, 240)
_GROUP_WALL = (206, 220, 244)
_GROUP_OUTLINE = (70, 110, 190)
# How much of a group's own color its fill, header and wall bands take; the rest is white.
_GROUP_FILL_TINT = 0.15
_GROUP_HEADER_TINT = 0.35
_GROUP_WALL_TINT = 0.25
_PROBLEM_OUTLINE = (215, 40, 40)
_WIRE = (125, 125, 125)
_TEXT = (25, 25, 25)
_TILE_LINE = (150, 150, 175)
_TILE_LABEL = (90, 90, 130)

_TILE_PATTERN = re.compile(r"^([A-Za-z]+)(\d+)$")


class TilePosition(NamedTuple):
    """Zero-based column and row of a tile in the overview grid."""

    column: int
    row: int


class GroupPalette(NamedTuple):
    """The colors one group is drawn in."""

    fill: tuple[int, int, int]
    header: tuple[int, int, int]
    wall: tuple[int, int, int]
    outline: tuple[int, int, int]


class ImageRect(NamedTuple):
    """A box in image pixels, in the order Pillow takes it."""

    left: float
    top: float
    right: float
    bottom: float


class CanvasViewError(ValueError):
    """The requested view does not exist, such as an unknown tile or node name. The message is meant for the model."""


@dataclass(frozen=True)
class TileGrid:
    """How the canvas is split into tiles: columns A, B, ... left to right, rows 1, 2, ... top to bottom."""

    left: float
    top: float
    columns: int
    rows: int

    def tile_box(self, column: int, row: int) -> PlacedBox:
        return PlacedBox(
            name=tile_label(column, row),
            x=self.left + column * TILE_SIZE,
            y=self.top + row * TILE_SIZE,
            width=TILE_SIZE,
            height=TILE_SIZE,
        )


@dataclass(frozen=True)
class CanvasPicture:
    """A drawn view of the canvas and the text that goes with it."""

    png: bytes
    width: int
    height: int
    scale: float
    description: str


def render_canvas(
    scene: CanvasScene,
    problems: Sequence[CanvasLayoutProblem],
    *,
    tile: str | None = None,
    focus: Sequence[str] | None = None,
) -> CanvasPicture:
    """Draw `scene`: the whole canvas, one `tile` of the overview grid, or the area around the `focus` names.

    Raises:
        CanvasViewError: Both `tile` and `focus` were given, the tile is not on the grid, or a focus
            name is not a node in the scene.
    """
    if tile is not None and focus:
        msg = "Attempted to view the canvas. Failed because both a tile and focus names were given; pass one of them."
        raise CanvasViewError(msg)
    if not scene.boxes:
        return _draw_empty(scene.flow_name)

    bounds = _bounds(scene.boxes).inflated(CANVAS_MARGIN, CANVAS_MARGIN)
    grid = _tile_grid(bounds)
    if tile is not None:
        area = _tile_area(grid, tile, bounds)
        heading = f"Tile {tile.upper()} of the canvas of Flow '{scene.flow_name}'."
        show_grid = False
    elif focus:
        area = _focus_area(scene.boxes, focus)
        heading = f"Close-up of {', '.join(repr(name) for name in focus)} in Flow '{scene.flow_name}'."
        show_grid = False
    else:
        area = bounds
        heading = f"Overview of the canvas of Flow '{scene.flow_name}'."
        show_grid = _fit_scale(area) < MIN_LEGIBLE_SCALE

    scale = _fit_scale(area)
    problem_names = {name for problem in problems for name in problem.node_names}
    image = _draw(scene, area, scale, problem_names)
    if show_grid:
        _draw_tile_grid(image, grid, area, scale)

    lines = [heading, *_describe_view(area, scale, image.size)]
    if show_grid:
        lines.extend(_describe_tiles(scene.boxes, grid))
    elif scale < MIN_LEGIBLE_SCALE:
        lines.append("This area is too large to read node names; focus on fewer groups or nodes.")
    lines.extend(_describe_problems(problems))
    return CanvasPicture(
        png=_encode(image), width=image.width, height=image.height, scale=scale, description="\n".join(lines)
    )


def tile_label(column: int, row: int) -> str:
    """The label of the tile in zero-based `column` and `row`: A1 is the top-left tile, B1 is right of it."""
    letters = ""
    number = column + 1
    while number > 0:
        number, remainder = divmod(number - 1, 26)
        letters = chr(ord("A") + remainder) + letters
    return f"{letters}{row + 1}"


def _bounds(boxes: Sequence[CanvasLayoutBox]) -> PlacedBox:
    left = min(box.x for box in boxes)
    top = min(box.y for box in boxes)
    right = max(box.x + box.width for box in boxes)
    bottom = max(box.y + box.height for box in boxes)
    return PlacedBox(name="canvas", x=left, y=top, width=right - left, height=bottom - top)


def _fit_scale(area: PlacedBox) -> float:
    return min(MAX_IMAGE_SIDE / area.width, MAX_IMAGE_SIDE / area.height, MAX_SCALE)


def _tile_grid(bounds: PlacedBox) -> TileGrid:
    return TileGrid(
        left=bounds.x,
        top=bounds.y,
        columns=max(1, math.ceil(bounds.width / TILE_SIZE)),
        rows=max(1, math.ceil(bounds.height / TILE_SIZE)),
    )


def _tile_area(grid: TileGrid, tile: str, bounds: PlacedBox) -> PlacedBox:
    match = _TILE_PATTERN.match(tile.strip())
    position = None
    if match is not None:
        position = _parse_tile(match.group(1).upper(), int(match.group(2)))
    last = tile_label(grid.columns - 1, grid.rows - 1)
    if position is None or position.column >= grid.columns or position.row >= grid.rows:
        msg = (
            f"Attempted to view tile '{tile}' of the canvas. Failed because the overview's tiles run from A1 to {last}."
        )
        raise CanvasViewError(msg)
    box = grid.tile_box(position.column, position.row)
    right = min(box.right, bounds.right)
    bottom = min(box.bottom, bounds.bottom)
    return PlacedBox(name=box.name, x=box.x, y=box.y, width=right - box.x, height=bottom - box.y)


def _parse_tile(letters: str, row_number: int) -> TilePosition | None:
    """The position of a label such as "B2"; None for row 0."""
    if row_number < 1:
        return None
    column = 0
    for letter in letters:
        column = column * 26 + (ord(letter) - ord("A") + 1)
    return TilePosition(column=column - 1, row=row_number - 1)


def _focus_area(boxes: Sequence[CanvasLayoutBox], focus: Sequence[str]) -> PlacedBox:
    by_name = {box.name: box for box in boxes}
    unknown = [name for name in focus if name not in by_name]
    if unknown:
        quoted = ", ".join(f"'{name}'" for name in unknown)
        msg = f"Attempted to focus the canvas view on {quoted}. Failed because the flow has no node or group with that name."
        raise CanvasViewError(msg)
    return _bounds([by_name[name] for name in focus]).inflated(FOCUS_MARGIN, FOCUS_MARGIN)


def _draw(scene: CanvasScene, area: PlacedBox, scale: float, problem_names: set[str]) -> Image.Image:
    width = max(1, min(MAX_IMAGE_SIDE, math.ceil(area.width * scale)))
    height = max(1, min(MAX_IMAGE_SIDE, math.ceil(area.height * scale)))
    image = Image.new("RGB", (width, height), _BACKGROUND)
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=max(MIN_LABEL_FONT_SIZE, round(LABEL_FONT_SIZE * scale)))
    by_name = {box.name: box for box in scene.boxes}

    def to_image(box: CanvasLayoutBox) -> ImageRect:
        left = (box.x - area.x) * scale
        top = (box.y - area.y) * scale
        return ImageRect(left=left, top=top, right=left + box.width * scale, bottom=top + box.height * scale)

    groups = sorted((box for box in scene.boxes if box.is_group), key=lambda box: _depth(box, by_name))
    for group in groups:
        rect = to_image(group)
        palette = _group_palette(group.color)
        draw.rectangle(rect, fill=palette.fill, outline=palette.outline, width=3)
        header = rect._replace(bottom=min(rect.bottom, rect.top + GROUP_HEADER_HEIGHT * scale))
        draw.rectangle(header, fill=palette.header, outline=palette.outline, width=3)
        # The group's own parameter rows, which its members must stay clear of.
        for wall in group_wall_boxes(_placed(group), group.wall_rows):
            left = (wall.x - area.x) * scale
            top = (wall.y - area.y) * scale
            draw.rectangle((left, top, left + wall.width * scale, top + wall.height * scale), fill=palette.wall)
        _label(draw, font, group.name, rect)

    for wire in scene.wires:
        source = to_image(by_name[wire.source])
        target = to_image(by_name[wire.target])
        start = (source.right, (source.top + source.bottom) / 2)
        end = (target.left, (target.top + target.bottom) / 2)
        draw.line((start, end), fill=_WIRE, width=2)

    for box in scene.boxes:
        if box.is_group:
            continue
        fill = _NODE_FILL
        outline = _NODE_OUTLINE
        if box.is_note:
            fill = _NOTE_FILL
            outline = _NOTE_OUTLINE
        rect = to_image(box)
        draw.rectangle(rect, fill=fill, outline=outline, width=2)
        _label(draw, font, box.name, rect)

    for name in problem_names:
        box = by_name.get(name)
        if box is None:
            continue
        draw.rectangle(to_image(box), outline=_PROBLEM_OUTLINE, width=4)
    return image


def _depth(box: CanvasLayoutBox, by_name: dict[str, CanvasLayoutBox]) -> int:
    depth = 0
    current = box
    while current.group is not None and current.group in by_name:
        depth += 1
        current = by_name[current.group]
    return depth


def _label(
    draw: ImageDraw.ImageDraw,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    text: str,
    rect: ImageRect,
) -> None:
    """Write `text` in the top-left corner of `rect`, cut with "..." to fit its width; nothing when there is no room."""
    padding = 4
    room = rect.right - rect.left - 2 * padding
    if room <= 0:
        return
    label = _fit_text(draw, font, text, room)
    if not label:
        return
    draw.text((rect.left + padding, rect.top + padding), label, fill=_TEXT, font=font)


def _fit_text(
    draw: ImageDraw.ImageDraw, font: ImageFont.FreeTypeFont | ImageFont.ImageFont, text: str, room: float
) -> str:
    """`text`, or its longest start followed by "..." that is at most `room` pixels wide; empty when nothing fits."""
    if draw.textlength(text, font=font) <= room:
        return text
    for length in range(len(text) - 1, 0, -1):
        candidate = f"{text[:length]}..."
        if draw.textlength(candidate, font=font) <= room:
            return candidate
    return ""


def _draw_tile_grid(image: Image.Image, grid: TileGrid, area: PlacedBox, scale: float) -> None:
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=TILE_LABEL_FONT_SIZE)
    for column in range(grid.columns):
        for row in range(grid.rows):
            box = grid.tile_box(column, row)
            left = (box.x - area.x) * scale
            top = (box.y - area.y) * scale
            draw.rectangle((left, top, left + box.width * scale, top + box.height * scale), outline=_TILE_LINE, width=1)
            draw.text((left + 6, top + 4), box.name, fill=_TILE_LABEL, font=font)


def _draw_empty(flow_name: str) -> CanvasPicture:
    image = Image.new("RGB", (400, 120), _BACKGROUND)
    ImageDraw.Draw(image).text((16, 48), "The flow is empty.", fill=_TEXT, font=ImageFont.load_default(size=20))
    description = f"Flow '{flow_name}' has no nodes, so the canvas is empty."
    return CanvasPicture(png=_encode(image), width=image.width, height=image.height, scale=1.0, description=description)


def _describe_view(area: PlacedBox, scale: float, size: tuple[int, int]) -> list[str]:
    return [
        (
            "A schematic drawn by the engine, not a screenshot of the editor: blue frames are groups with their "
            "name in the header, white boxes are nodes, yellow boxes are notes, grey lines are connections, and "
            "red outlines mark layout problems."
        ),
        (
            f"The image is {size[0]}x{size[1]} pixels and shows canvas x {_number(area.x)} to {_number(area.right)}, "
            f"y {_number(area.y)} to {_number(area.bottom)}, at scale {scale:.2f}. Image pixel (0, 0) is canvas "
            f"({_number(area.x)}, {_number(area.y)}); divide image pixels by {scale:.2f} to get canvas units."
        ),
    ]


def _describe_tiles(boxes: Sequence[CanvasLayoutBox], grid: TileGrid) -> list[str]:
    lines = [
        (
            "The canvas is too large to read in one image, so it is split into tiles. Call view_canvas again with "
            'tile (such as "B2") to see one tile, or with focus set to group or node names. Nodes in each tile:'
        )
    ]
    for row in range(grid.rows):
        for column in range(grid.columns):
            tile = grid.tile_box(column, row)
            names = [box.name for box in boxes if _placed(box).overlaps(tile)]
            if not names:
                continue
            shown = ", ".join(names[:MAX_NAMES_PER_TILE])
            hidden_count = len(names) - MAX_NAMES_PER_TILE
            if hidden_count > 0:
                shown = f"{shown}, and {hidden_count} more"
            lines.append(f"- {tile.name}: {shown}")
    return lines


def _describe_problems(problems: Sequence[CanvasLayoutProblem]) -> list[str]:
    if not problems:
        return ["No layout problems found: nothing overlaps and every grouped node is inside its group."]
    return [f"Layout problems ({len(problems)}):", *(f"- {problem.description}" for problem in problems)]


def _placed(box: CanvasLayoutBox) -> PlacedBox:
    return PlacedBox(name=box.name, x=box.x, y=box.y, width=box.width, height=box.height)


def _number(value: float) -> str:
    return str(round(value))


def _encode(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _group_palette(color: str | None) -> GroupPalette:
    """Tints of the group's own color, as the editor draws it; the default blue tints for none or an unreadable one."""
    default = GroupPalette(fill=_GROUP_FILL, header=_GROUP_HEADER, wall=_GROUP_WALL, outline=_GROUP_OUTLINE)
    if color is None:
        return default
    try:
        rgb = ImageColor.getrgb(color)
    except ValueError:
        return default
    base = (rgb[0], rgb[1], rgb[2])
    return GroupPalette(
        fill=_tint(base, _GROUP_FILL_TINT),
        header=_tint(base, _GROUP_HEADER_TINT),
        wall=_tint(base, _GROUP_WALL_TINT),
        outline=base,
    )


def _tint(color: tuple[int, int, int], amount: float) -> tuple[int, int, int]:
    """`color` mixed with white, `amount` of the way to the color."""
    red, green, blue = (round(255 + (channel - 255) * amount) for channel in color)
    return (red, green, blue)
