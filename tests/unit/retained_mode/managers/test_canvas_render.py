"""The canvas schematic: one PNG per call, capped in size, with tiles when the canvas is too big to read."""

from __future__ import annotations

import io

import pytest
from PIL import Image

from griptape_nodes.retained_mode.events.flow_events import CanvasLayoutBox, CanvasLayoutWall
from griptape_nodes.retained_mode.managers.flow.canvas_layout import CanvasScene, CanvasWire, find_layout_problems
from griptape_nodes.retained_mode.managers.flow.canvas_render import (
    MAX_IMAGE_SIDE,
    MIN_LEGIBLE_SCALE,
    CanvasViewError,
    render_canvas,
    tile_label,
)

_PROBLEM_RED = (215, 40, 40)
_NOTE_YELLOW = (255, 244, 179)
_GROUP_WALL_BLUE = (206, 220, 244)


def _box(  # noqa: PLR0913 - one keyword per box property
    name: str,
    x: float,
    y: float,
    *,
    group: str | None = None,
    is_group: bool = False,
    is_note: bool = False,
    width: float = 400,
    height: float = 300,
    walls: list[CanvasLayoutWall] | None = None,
    color: str | None = None,
) -> CanvasLayoutBox:
    return CanvasLayoutBox(
        name=name,
        type="T",
        x=x,
        y=y,
        width=width,
        height=height,
        group=group,
        is_group=is_group,
        is_note=is_note,
        size_estimated=False,
        walls=walls or [],
        color=color,
    )


def _scene(boxes: list[CanvasLayoutBox], wires: list[CanvasWire] | None = None) -> CanvasScene:
    return CanvasScene(flow_name="main", boxes=boxes, wires=wires or [])


def _image(png: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(png))
    image.load()
    return image


def _small_scene() -> CanvasScene:
    return _scene(
        [
            _box("Prompt", 0, 0),
            _box("Frame", 600, -100, is_group=True, width=600, height=500),
            _box("Describe", 700, 0, group="Frame"),
        ],
        [CanvasWire(source="Prompt", target="Describe")],
    )


def _wide_scene() -> CanvasScene:
    """Nodes spread over 12000 canvas units: too wide to read in one 1600 px image."""
    return _scene([_box("Left", 0, 0), _box("Middle", 6000, 0), _box("Right", 12000, 0)])


class TestOverview:
    def test_small_canvas_is_one_png_without_tiles(self) -> None:
        picture = render_canvas(_small_scene(), [])

        image = _image(picture.png)
        assert image.format == "PNG"
        assert (image.width, image.height) == (picture.width, picture.height)
        assert max(image.size) <= MAX_IMAGE_SIDE
        assert picture.scale >= MIN_LEGIBLE_SCALE
        assert "tiles" not in picture.description
        assert "No layout problems found" in picture.description

    def test_large_canvas_stays_within_the_size_cap_and_lists_nodes_per_tile(self) -> None:
        picture = render_canvas(_wide_scene(), [])

        assert max(_image(picture.png).size) <= MAX_IMAGE_SIDE
        assert picture.scale < MIN_LEGIBLE_SCALE
        assert "split into tiles" in picture.description
        assert "- A1: Left" in picture.description
        assert "- E1: Middle" in picture.description
        assert "- I1: Right" in picture.description

    def test_problem_nodes_are_outlined_in_red(self) -> None:
        boxes = [_box("A", 0, 0), _box("B", 100, 100)]
        clean = _image(render_canvas(_scene([_box("A", 0, 0), _box("B", 600, 0)]), []).png)
        flagged = _image(render_canvas(_scene(boxes), find_layout_problems(boxes)).png)

        assert _PROBLEM_RED not in {color for _, color in clean.getcolors(maxcolors=1_000_000) or []}
        assert _PROBLEM_RED in {color for _, color in flagged.getcolors(maxcolors=1_000_000) or []}

    def test_notes_are_drawn_in_their_own_colour(self) -> None:
        image = _image(render_canvas(_scene([_box("Note_1", 0, 0, is_note=True)]), []).png)

        assert _NOTE_YELLOW in {color for _, color in image.getcolors(maxcolors=1_000_000) or []}

    def test_a_group_s_parameter_rows_are_drawn(self) -> None:
        plain = _image(render_canvas(_scene([_box("G", 0, 0, is_group=True, width=900, height=700)]), []).png)
        with_rows = _image(
            render_canvas(
                _scene(
                    [
                        _box(
                            "G",
                            0,
                            0,
                            is_group=True,
                            width=900,
                            height=700,
                            walls=[CanvasLayoutWall(side="left", x=12, y=60, width=150, height=96, rows=3)],
                        )
                    ]
                ),
                [],
            ).png
        )

        assert _GROUP_WALL_BLUE not in {color for _, color in plain.getcolors(maxcolors=1_000_000) or []}
        assert _GROUP_WALL_BLUE in {color for _, color in with_rows.getcolors(maxcolors=1_000_000) or []}

    def test_a_group_is_drawn_in_its_own_color(self) -> None:
        image = _image(render_canvas(_scene([_box("G", 0, 0, is_group=True, color="#10b981")]), []).png)
        colors = {color for _, color in image.getcolors(maxcolors=1_000_000) or []}

        # The emerald outline, and its light tint as the fill.
        assert (16, 185, 129) in colors
        assert (219, 244, 236) in colors

    def test_a_group_with_an_unreadable_color_falls_back_to_blue(self) -> None:
        image = _image(render_canvas(_scene([_box("G", 0, 0, is_group=True, color="not a color")]), []).png)

        assert (226, 235, 250) in {color for _, color in image.getcolors(maxcolors=1_000_000) or []}

    def test_empty_flow_says_so(self) -> None:
        picture = render_canvas(_scene([]), [])

        assert "no nodes" in picture.description
        assert _image(picture.png).format == "PNG"


class TestCloserViews:
    def test_tile_is_drawn_at_a_legible_scale(self) -> None:
        picture = render_canvas(_wide_scene(), [], tile="e1")

        assert picture.scale >= MIN_LEGIBLE_SCALE
        assert max(_image(picture.png).size) <= MAX_IMAGE_SIDE
        assert picture.description.startswith("Tile E1 ")

    def test_tile_off_the_grid_names_the_grid(self) -> None:
        with pytest.raises(CanvasViewError, match="A1 to I1"):
            render_canvas(_wide_scene(), [], tile="Z9")

    def test_focus_crops_to_the_named_nodes_at_a_legible_scale(self) -> None:
        overview = render_canvas(_wide_scene(), [])
        picture = render_canvas(_wide_scene(), [], focus=["Middle"])

        assert picture.scale >= MIN_LEGIBLE_SCALE
        assert picture.scale > overview.scale
        assert "canvas x 5920 to 6480" in picture.description

    def test_focus_on_an_unknown_name_fails_naming_it(self) -> None:
        with pytest.raises(CanvasViewError, match="'Nope'"):
            render_canvas(_small_scene(), [], focus=["Nope"])

    def test_tile_and_focus_together_are_refused(self) -> None:
        with pytest.raises(CanvasViewError, match="one of them"):
            render_canvas(_small_scene(), [], tile="A1", focus=["Prompt"])


@pytest.mark.parametrize(
    ("column", "row", "label"),
    [(0, 0, "A1"), (1, 1, "B2"), (25, 0, "Z1"), (26, 2, "AA3")],
)
def test_tile_labels_read_like_a_spreadsheet(column: int, row: int, label: str) -> None:
    """Columns are letters, rows are numbers, and columns past Z continue AA, AB, ..."""
    assert tile_label(column, row) == label
