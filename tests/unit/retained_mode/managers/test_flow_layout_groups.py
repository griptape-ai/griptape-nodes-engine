"""Tests for the pure group-box math in `flow_layout`: fitting, growing, stacking, and coordinate conversion."""

from __future__ import annotations

from griptape_nodes.retained_mode.managers.flow_layout import (
    DEFAULT_GROUP_INSETS,
    GROUP_HEADER_HEIGHT,
    GROUP_MEMBER_GAP,
    GROUP_PADDING_X,
    GROUP_PADDING_Y,
    GROUP_WALL_GAP,
    GROUP_WALL_ROW_HEIGHT,
    GROUP_WALL_TOP,
    BoxSize,
    CanvasPoint,
    GroupInsets,
    NodeBox,
    PlacedBox,
    fit_group_box,
    group_content_origin,
    group_insets_for_wall_rows,
    group_size_from_metadata,
    group_wall_area_height,
    grow_group_box,
    point_from_metadata,
    stack_below,
    to_absolute,
    to_relative,
)


class TestEditorPadding:
    def test_constants_match_the_editor_group_creation(self) -> None:
        # useGroupCreation.ts: position = (minX - 50, minY - 50 - 44), size = (w + 100, h + 100 + 44).
        assert (GROUP_PADDING_X, GROUP_PADDING_Y, GROUP_HEADER_HEIGHT) == (50.0, 50.0, 44.0)


class TestFitGroupBox:
    def test_surrounds_members_with_padding_and_header(self) -> None:
        members = [
            PlacedBox(name="A", x=100.0, y=200.0, width=400.0, height=300.0),
            PlacedBox(name="B", x=700.0, y=250.0, width=200.0, height=500.0),
        ]

        box = fit_group_box("G", members)

        assert box == PlacedBox(name="G", x=50.0, y=106.0, width=900.0, height=694.0)

    def test_no_members_gives_no_box(self) -> None:
        assert fit_group_box("G", []) is None


class TestGrowGroupBox:
    def test_large_box_is_never_shrunk(self) -> None:
        current = PlacedBox(name="G", x=0.0, y=0.0, width=2000.0, height=2000.0)
        members = [PlacedBox(name="A", x=100.0, y=200.0, width=100.0, height=100.0)]

        assert grow_group_box(current, members) == current

    def test_grows_to_hold_a_member_past_the_edge(self) -> None:
        current = PlacedBox(name="G", x=0.0, y=0.0, width=500.0, height=500.0)
        members = [PlacedBox(name="A", x=600.0, y=200.0, width=100.0, height=100.0)]

        grown = grow_group_box(current, members)

        assert grown == PlacedBox(name="G", x=0.0, y=0.0, width=750.0, height=500.0)

    def test_grows_up_and_left_for_a_member_above_the_box(self) -> None:
        current = PlacedBox(name="G", x=0.0, y=0.0, width=500.0, height=500.0)
        members = [PlacedBox(name="A", x=-200.0, y=-300.0, width=100.0, height=100.0)]

        grown = grow_group_box(current, members)

        top = -300.0 - GROUP_PADDING_Y - GROUP_HEADER_HEIGHT
        assert grown == PlacedBox(name="G", x=-250.0, y=top, width=750.0, height=500.0 - top)

    def test_no_members_keeps_the_box(self) -> None:
        current = PlacedBox(name="G", x=10.0, y=20.0, width=30.0, height=40.0)

        assert grow_group_box(current, []) == current


class TestStackBelow:
    def test_column_starts_under_the_lowest_placed_box(self) -> None:
        placed = [
            PlacedBox(name="A", x=100.0, y=0.0, width=100.0, height=100.0),
            PlacedBox(name="B", x=50.0, y=200.0, width=100.0, height=100.0),
        ]
        unplaced = [NodeBox(name="C", width=100.0, height=80.0), NodeBox(name="D", width=100.0, height=80.0)]

        stacked = stack_below(placed, unplaced, CanvasPoint(x=0.0, y=0.0))

        assert [(box.name, box.x, box.y) for box in stacked] == [
            ("C", 50.0, 300.0 + GROUP_MEMBER_GAP),
            ("D", 50.0, 300.0 + GROUP_MEMBER_GAP + 80.0 + GROUP_MEMBER_GAP),
        ]

    def test_nothing_placed_starts_at_the_default_origin(self) -> None:
        stacked = stack_below([], [NodeBox(name="C", width=10.0, height=10.0)], CanvasPoint(x=7.0, y=9.0))

        assert (stacked[0].x, stacked[0].y) == (7.0, 9.0)


class TestCoordinates:
    def test_relative_and_absolute_are_inverses(self) -> None:
        origin = CanvasPoint(x=4460.0, y=860.0)
        absolute = CanvasPoint(x=4500.0, y=950.0)

        relative = to_relative(absolute, origin)

        assert relative == CanvasPoint(x=40.0, y=90.0)
        assert to_absolute(relative, origin) == absolute

    def test_content_origin_is_inside_padding_and_header(self) -> None:
        assert group_content_origin() == CanvasPoint(x=GROUP_PADDING_X, y=GROUP_PADDING_Y + GROUP_HEADER_HEIGHT)


class TestMetadataReaders:
    def test_point_reads_numbers_and_rejects_the_rest(self) -> None:
        assert point_from_metadata({"x": 1, "y": 2.5}) == CanvasPoint(x=1.0, y=2.5)
        assert point_from_metadata({"x": True, "y": 2}) is None
        assert point_from_metadata({"x": float("nan"), "y": 2}) is None
        assert point_from_metadata(None) is None

    def test_group_size_prefers_expanded_dimensions(self) -> None:
        size = group_size_from_metadata({"width": 900, "height": 700}, {"width": 300, "height": 100})

        assert size == BoxSize(width=900.0, height=700.0)

    def test_group_size_falls_back_to_size(self) -> None:
        assert group_size_from_metadata(None, {"width": 300, "height": 100}) == BoxSize(width=300.0, height=100.0)
        assert group_size_from_metadata(None, None) is None


class TestWallInsets:
    """A group's own parameter rows sit under its header; its members start below the tallest wall."""

    def test_no_rows_keeps_the_editor_padding(self) -> None:
        assert group_insets_for_wall_rows(0) == DEFAULT_GROUP_INSETS

    def test_rows_push_the_members_below_them(self) -> None:
        insets = group_insets_for_wall_rows(4)

        expected_top = GROUP_HEADER_HEIGHT + GROUP_WALL_TOP + 4 * GROUP_WALL_ROW_HEIGHT + GROUP_WALL_GAP
        assert insets == GroupInsets(
            left=GROUP_PADDING_X, top=expected_top, right=GROUP_PADDING_X, bottom=GROUP_PADDING_Y
        )
        assert group_content_origin(insets) == CanvasPoint(x=GROUP_PADDING_X, y=expected_top)

    def test_fitting_with_rows_leaves_room_above_the_members(self) -> None:
        insets = group_insets_for_wall_rows(3)
        member = PlacedBox(name="A", x=100.0, y=500.0, width=400.0, height=200.0)

        box = fit_group_box("G", [member], insets)

        assert box is not None
        assert box.y == member.y - insets.top
        assert box.height == member.height + insets.top + insets.bottom
        assert box.y + group_wall_area_height(3) < member.y
