"""Tests for the pure group-box math in `flow_layout`: fitting, growing, stacking, and coordinate conversion."""

from __future__ import annotations

from types import SimpleNamespace

from griptape_nodes.exe_types.node_groups.base_node_group import BaseNodeGroup
from griptape_nodes.exe_types.node_types import DataNode
from griptape_nodes.retained_mode.managers.flow_layout import (
    DEFAULT_GROUP_INSETS,
    GROUP_FEEDER_GAP,
    GROUP_HEADER_HEIGHT,
    GROUP_MEMBER_GAP,
    GROUP_PADDING_X,
    GROUP_PADDING_Y,
    GROUP_WALL_BOTTOM,
    GROUP_WALL_GAP,
    GROUP_WALL_INSET,
    GROUP_WALL_MAX_WIDTH,
    GROUP_WALL_ROW_HEIGHT,
    GROUP_WALL_TOP,
    NO_WALL,
    NO_WALLS,
    PLACEMENT_CLEARANCE,
    BoxSize,
    CanvasPoint,
    GroupContent,
    GroupGrowth,
    GroupInsets,
    GroupWall,
    GroupWalls,
    GrowthFit,
    LayoutBoundary,
    LayoutEdge,
    LayoutSpacing,
    NodeBox,
    PlacedBox,
    fit_group_box,
    group_content,
    group_content_origin,
    group_insets_for_walls,
    group_size_from_metadata,
    group_wall_area_height,
    group_wall_width,
    grow_group_box,
    keep_clear_of_neighbors,
    keep_inside_content,
    layout_nodes,
    place_beside_feeders,
    point_from_metadata,
    stack_below,
    to_absolute,
    to_relative,
)
from griptape_nodes.retained_mode.managers.flow_manager import _group_boundary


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

    def test_never_grows_up_or_left(self) -> None:
        current = PlacedBox(name="G", x=0.0, y=0.0, width=500.0, height=500.0)
        members = [
            PlacedBox(name="A", x=-200.0, y=-300.0, width=100.0, height=100.0),
            PlacedBox(name="B", x=600.0, y=500.0, width=100.0, height=100.0),
        ]

        grown = grow_group_box(current, members)

        right = 700.0 + GROUP_PADDING_X
        bottom = 600.0 + GROUP_PADDING_Y
        assert grown == PlacedBox(name="G", x=0.0, y=0.0, width=right, height=bottom)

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

    def test_column_never_starts_left_of_or_above_the_content(self) -> None:
        placed = [PlacedBox(name="A", x=-500.0, y=-400.0, width=100.0, height=100.0)]
        content = GroupContent(left=50.0, top=94.0)

        stacked = stack_below(placed, [NodeBox(name="C", width=10.0, height=10.0)], CanvasPoint(x=0.0, y=0.0), content)

        assert (stacked[0].x, stacked[0].y) == (50.0, 94.0)


class TestPlaceBesideFeeders:
    FEEDER = PlacedBox(name="F", x=0.0, y=0.0, width=100.0, height=100.0)
    NEW = NodeBox(name="N", width=100.0, height=100.0)
    BESIDE_X = 100.0 + GROUP_FEEDER_GAP

    def test_goes_one_gap_right_of_the_feeder_top_aligned(self) -> None:
        placed = place_beside_feeders(self.NEW, [self.FEEDER], [self.FEEDER])

        assert (placed.x, placed.y) == (self.BESIDE_X, 0.0)

    def test_uses_the_rightmost_feeder(self) -> None:
        other = PlacedBox(name="G", x=0.0, y=300.0, width=400.0, height=100.0)

        placed = place_beside_feeders(self.NEW, [self.FEEDER, other], [self.FEEDER, other])

        assert (placed.x, placed.y) == (400.0 + GROUP_FEEDER_GAP, 300.0)

    def test_searches_right_then_down_inside_the_box(self) -> None:
        # The spot beside the feeder is taken and the box has no room further right, so it goes down a row.
        blocker = PlacedBox(name="B", x=self.BESIDE_X, y=0.0, width=100.0, height=100.0)
        content = GroupContent(left=0.0, top=0.0, right=self.BESIDE_X + 100.0, bottom=1000.0)

        placed = place_beside_feeders(self.NEW, [self.FEEDER], [self.FEEDER, blocker], content)

        assert (placed.x, placed.y) == (self.BESIDE_X, 100.0 + GROUP_MEMBER_GAP)

    def test_with_no_room_inside_it_stays_in_the_feeder_row_right_of_the_others(self) -> None:
        blocker = PlacedBox(name="B", x=self.BESIDE_X, y=0.0, width=100.0, height=100.0)
        content = GroupContent(left=0.0, top=0.0, right=self.BESIDE_X + 100.0, bottom=100.0)

        placed = place_beside_feeders(self.NEW, [self.FEEDER], [self.FEEDER, blocker], content)

        assert (placed.x, placed.y) == (self.BESIDE_X + 100.0 + GROUP_FEEDER_GAP, 0.0)

    def test_never_goes_above_or_left_of_the_content(self) -> None:
        feeder = PlacedBox(name="F", x=-2000.0, y=-500.0, width=100.0, height=100.0)
        content = GroupContent(left=50.0, top=94.0)

        placed = place_beside_feeders(self.NEW, [feeder], [feeder], content)

        assert (placed.x, placed.y) == (50.0, 94.0)

    def test_content_of_a_box_is_inside_its_insets(self) -> None:
        content = group_content(PlacedBox(name="G", x=10.0, y=20.0, width=1000.0, height=500.0))

        assert content == GroupContent(
            left=10.0 + GROUP_PADDING_X,
            top=20.0 + GROUP_PADDING_Y + GROUP_HEADER_HEIGHT,
            right=1010.0 - GROUP_PADDING_X,
            bottom=520.0 - GROUP_PADDING_Y,
        )


class TestKeepInsideContent:
    ORIGIN = CanvasPoint(x=50.0, y=94.0)

    def test_a_block_inside_is_unchanged(self) -> None:
        placed = [PlacedBox(name="A", x=60.0, y=100.0, width=10.0, height=10.0)]

        assert keep_inside_content(placed, [], self.ORIGIN, 150.0) == placed

    def test_a_block_left_of_the_origin_moves_right_as_a_whole(self) -> None:
        placed = [
            PlacedBox(name="A", x=-300.0, y=100.0, width=100.0, height=100.0),
            PlacedBox(name="B", x=-100.0, y=300.0, width=100.0, height=100.0),
        ]
        fixed = [PlacedBox(name="F", x=2000.0, y=100.0, width=100.0, height=100.0)]

        moved = keep_inside_content(placed, fixed, self.ORIGIN, 150.0)

        assert [(box.x, box.y) for box in moved] == [(50.0, 100.0), (250.0, 300.0)]

    def test_a_moved_block_that_would_overlap_goes_below_the_fixed_members(self) -> None:
        placed = [PlacedBox(name="A", x=-450.0, y=94.0, width=100.0, height=100.0)]
        fixed = [PlacedBox(name="F", x=50.0, y=94.0, width=400.0, height=200.0)]

        moved = keep_inside_content(placed, fixed, self.ORIGIN, 150.0)

        assert [(box.x, box.y) for box in moved] == [(50.0, 294.0 + 150.0)]


def _box(name: str, x: float, y: float, width: float, height: float) -> PlacedBox:
    return PlacedBox(name=name, x=x, y=y, width=width, height=height)


class TestGroupGrowth:
    """A group's growth for a new member keeps clear of the boxes beside the group (#6503, S6, D28)."""

    GROUP = _box("G", 0.0, 0.0, 1000.0, 800.0)
    NODE = 400.0
    # Below the group and reaching under its right half, like the user's Cat Meme group in S6.
    BELOW = _box("Below", 600.0, 900.0, 1000.0, 600.0)

    def _growth(self, *neighbors: PlacedBox) -> GroupGrowth:
        return GroupGrowth(box=self.GROUP, insets=DEFAULT_GROUP_INSETS, neighbors=list(neighbors))

    def test_without_neighbors_every_spot_is_clear(self) -> None:
        growth = self._growth()

        assert growth.fit(_box("N", 5000.0, 5000.0, self.NODE, self.NODE)) is GrowthFit.CLEAR
        assert growth.fit(_box("N", -500.0, -500.0, self.NODE, self.NODE)) is GrowthFit.CLEAR

    def test_a_spot_inside_the_box_is_clear(self) -> None:
        assert self._growth(self.BELOW).fit(_box("N", 100.0, 100.0, self.NODE, self.NODE)) is GrowthFit.CLEAR

    def test_growing_down_into_a_neighbor_is_blocked(self) -> None:
        # The bottom strip spans the group's whole width, so a spot at the left edge still reaches Below.
        spot = _box("N", 50.0, 700.0, self.NODE, self.NODE)

        assert self._growth(self.BELOW).fit(spot) is GrowthFit.BLOCKED

    def test_growing_right_past_a_neighbor_is_clear(self) -> None:
        spot = _box("N", 900.0, 100.0, self.NODE, self.NODE)

        assert self._growth(self.BELOW).fit(spot) is GrowthFit.CLEAR

    def test_growing_right_into_a_neighbor_is_blocked(self) -> None:
        beside = _box("Beside", 1300.0, 0.0, 400.0, 400.0)
        spot = _box("N", 900.0, 100.0, self.NODE, self.NODE)

        assert self._growth(beside).fit(spot) is GrowthFit.BLOCKED

    def test_growth_within_the_clearance_of_a_neighbor_is_blocked(self) -> None:
        # The grown box ends 1 px short of the neighbor, inside PLACEMENT_CLEARANCE.
        spot = _box("N", 50.0, 100.0, self.NODE, 800.0)
        grown_bottom = 100.0 + 800.0 + GROUP_PADDING_Y
        near = _box("Near", 0.0, grown_bottom + PLACEMENT_CLEARANCE - 1.0, 100.0, 100.0)

        assert self._growth(near).fit(spot) is GrowthFit.BLOCKED

    def test_growing_both_ways_is_worse_than_one(self) -> None:
        far = _box("Far", 5000.0, 5000.0, 10.0, 10.0)

        assert self._growth(far).fit(_box("N", 900.0, 700.0, self.NODE, self.NODE)) is GrowthFit.TWO_SIDES

    def test_a_spot_above_or_left_of_the_content_is_blocked(self) -> None:
        far = _box("Far", 5000.0, 5000.0, 10.0, 10.0)

        assert self._growth(far).fit(_box("N", 0.0, 100.0, 10.0, 10.0)) is GrowthFit.BLOCKED
        assert self._growth(far).fit(_box("N", 100.0, 0.0, 10.0, 10.0)) is GrowthFit.BLOCKED

    def test_turning_twice_gives_back_the_growth(self) -> None:
        growth = GroupGrowth(
            box=self.GROUP,
            insets=GroupInsets(left=1.0, top=2.0, right=3.0, bottom=4.0),
            neighbors=[self.BELOW],
        )

        assert growth.turned().turned() == growth


class TestKeepClearOfNeighbors:
    GROUP = TestGroupGrowth.GROUP
    BELOW = TestGroupGrowth.BELOW
    # Members leaving no room in the box for a 400 x 200 node, like S6's Ad Campaign group.
    MEMBERS = (
        _box("A", 50.0, 94.0, 400.0, 200.0),
        _box("B", 550.0, 94.0, 400.0, 200.0),
        _box("C", 300.0, 400.0, 400.0, 200.0),
    )

    def test_a_stacked_member_that_would_grow_the_group_into_a_neighbor_goes_right_instead(self) -> None:
        growth = GroupGrowth(box=self.GROUP, insets=DEFAULT_GROUP_INSETS, neighbors=[self.BELOW])
        stacked = stack_below(self.MEMBERS, [NodeBox(name="N", width=400.0, height=200.0)], CanvasPoint(x=0, y=0))[0]
        assert growth.fit(stacked) is GrowthFit.BLOCKED

        placed = keep_clear_of_neighbors(stacked, self.MEMBERS, growth)

        assert growth.fit(placed) is GrowthFit.CLEAR
        grown = grow_group_box(self.GROUP, [*self.MEMBERS, placed])
        assert grown.height == self.GROUP.height
        assert not grown.overlaps(self.BELOW)
        padded = placed.inflated(GROUP_MEMBER_GAP, GROUP_MEMBER_GAP)
        assert not any(padded.overlaps(member) for member in self.MEMBERS)

    def test_a_clear_spot_is_kept(self) -> None:
        growth = GroupGrowth(box=self.GROUP, insets=DEFAULT_GROUP_INSETS, neighbors=[self.BELOW])
        spot = _box("N", 1100.0, 94.0, 400.0, 200.0)

        assert keep_clear_of_neighbors(spot, self.MEMBERS, growth) == spot

    def test_when_nothing_does_better_the_spot_is_kept(self) -> None:
        # Neighbors hem the group in on the right and below, so every spot outside it is blocked.
        right = _box("Right", 1000.0 + PLACEMENT_CLEARANCE, -5000.0, 100.0, 10000.0)
        growth = GroupGrowth(box=self.GROUP, insets=DEFAULT_GROUP_INSETS, neighbors=[self.BELOW, right])
        stacked = _box("N", 50.0, 650.0, 400.0, 200.0)

        assert keep_clear_of_neighbors(stacked, self.MEMBERS, growth) == stacked

    def test_without_growth_the_spot_is_kept(self) -> None:
        stacked = _box("N", 50.0, 650.0, 400.0, 200.0)

        assert keep_clear_of_neighbors(stacked, self.MEMBERS, None) == stacked


class TestLayoutInGroupKeepsClearOfNeighbors:
    """S6's geometry, relative to the Ad Campaign group's top-left (#6503)."""

    GROUP = _box("Ad Campaign", 0.0, 0.0, 1650.0, 2130.0)
    MEMBERS = (
        _box("Slogan Writer", 59.0, 141.0, 600.0, 708.0),
        _box("Ad Copy Writer", 981.0, 107.0, 600.0, 708.0),
        _box("Campaign Text", 443.0, 1085.0, 600.0, 500.0),
        _box("Campaign Output", 430.0, 1831.0, 600.0, 236.0),
    )
    # The flow inside reads top to bottom.
    EDGES = (
        LayoutEdge(source="Slogan Writer", target="Campaign Text"),
        LayoutEdge(source="Ad Copy Writer", target="Campaign Text"),
        LayoutEdge(source="Campaign Text", target="Campaign Output"),
    )
    NEIGHBORS = (
        _box("Ad Strategist", 837.0, -782.0, 600.0, 708.0),
        _box("Visual Prompt Writer", 1849.0, 170.0, 600.0, 708.0),
        _box("Ad Visual", 1873.0, 1107.0, 600.0, 652.0),
        _box("Ad Visual Output", 2580.0, 1132.0, 600.0, 348.0),
        _box("Ad Visual Describer", 1837.0, 1969.0, 600.0, 624.0),
        _box("Inputs", 840.0, -2580.0, 760.0, 1580.0),
        _box("Cat Meme", 1310.0, 2710.0, 1610.0, 2620.0),
    )
    NEW = NodeBox(name="Hashtag Writer", width=600.0, height=708.0)
    SPACING = LayoutSpacing(origin_x=50.0, origin_y=94.0, layer_spacing=250.0, row_spacing=150.0)

    def test_the_new_member_grows_the_group_right_beside_its_members_not_down_into_cat_meme(self) -> None:
        growth = GroupGrowth(box=self.GROUP, insets=DEFAULT_GROUP_INSETS, neighbors=list(self.NEIGHBORS))

        layout = layout_nodes([self.NEW], self.EDGES, self.SPACING, self.MEMBERS, growth=growth)

        placed = layout.placed[0]
        grown = grow_group_box(self.GROUP, [*self.MEMBERS, placed])
        assert grown.height == self.GROUP.height
        assert grown.width > self.GROUP.width
        assert not any(grown.overlaps(neighbor) for neighbor in self.NEIGHBORS)
        padded = placed.inflated(PLACEMENT_CLEARANCE, PLACEMENT_CLEARANCE)
        assert not any(padded.overlaps(member) for member in self.MEMBERS)

    def test_without_neighbors_it_goes_below_as_before(self) -> None:
        growth = GroupGrowth(box=self.GROUP, insets=DEFAULT_GROUP_INSETS, neighbors=[])

        with_growth = layout_nodes([self.NEW], self.EDGES, self.SPACING, self.MEMBERS, growth=growth)
        without = layout_nodes([self.NEW], self.EDGES, self.SPACING, self.MEMBERS)

        assert with_growth.placed == without.placed
        assert without.placed[0].y > max(member.bottom for member in self.MEMBERS)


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
    """A group's own parameter rows are columns down its walls; its members sit beside them, not under them."""

    def test_no_walls_keeps_the_editor_padding(self) -> None:
        assert group_insets_for_walls(NO_WALLS) == DEFAULT_GROUP_INSETS

    def test_members_start_one_gap_right_of_the_left_wall_at_the_top(self) -> None:
        walls = GroupWalls(left=GroupWall(rows=4, width=150.0), right=GroupWall(rows=2, width=90.0))

        insets = group_insets_for_walls(walls)

        assert insets == GroupInsets(
            left=GROUP_WALL_INSET + 150.0 + GROUP_WALL_GAP,
            top=GROUP_PADDING_Y + GROUP_HEADER_HEIGHT,
            right=GROUP_WALL_INSET + 90.0 + GROUP_WALL_GAP,
            bottom=GROUP_PADDING_Y,
            min_height=GROUP_HEADER_HEIGHT + GROUP_WALL_TOP + 4 * GROUP_WALL_ROW_HEIGHT + GROUP_WALL_BOTTOM,
        )
        assert group_content_origin(insets).y == DEFAULT_GROUP_INSETS.top

    def test_a_side_without_rows_keeps_the_padding(self) -> None:
        insets = group_insets_for_walls(GroupWalls(left=GroupWall(rows=3, width=100.0), right=NO_WALL))

        assert insets.right == GROUP_PADDING_X

    def test_wall_width_grows_with_the_longest_label_up_to_the_editor_cap(self) -> None:
        assert group_wall_width(4) < group_wall_width(12)
        assert group_wall_width(500) == GROUP_WALL_MAX_WIDTH

    def test_fitting_leaves_the_wall_beside_the_members(self) -> None:
        walls = GroupWalls(left=GroupWall(rows=3, width=120.0), right=GroupWall(rows=3, width=120.0))
        insets = group_insets_for_walls(walls)
        member = PlacedBox(name="A", x=1000.0, y=500.0, width=400.0, height=600.0)

        box = fit_group_box("G", [member], insets)

        assert box is not None
        # The wall's inner edge is a full gap left of the member, and the member is at the normal top inset.
        assert box.x + GROUP_WALL_INSET + walls.left.width + GROUP_WALL_GAP == member.x
        assert box.y == member.y - DEFAULT_GROUP_INSETS.top

    def test_a_group_is_never_shorter_than_its_taller_wall(self) -> None:
        walls = GroupWalls(left=GroupWall(rows=20, width=120.0), right=NO_WALL)
        insets = group_insets_for_walls(walls)
        short_member = PlacedBox(name="A", x=0.0, y=0.0, width=400.0, height=50.0)

        box = fit_group_box("G", [short_member], insets)

        assert box is not None
        assert box.height == group_wall_area_height(20) + GROUP_WALL_BOTTOM


class TestLayoutBoundary:
    """Inside a group, members wired to the group's own ports sit next to the wall those ports are on."""

    SPACING = LayoutSpacing(origin_x=0.0, origin_y=0.0, layer_spacing=100.0, row_spacing=50.0)

    def test_member_feeding_an_output_goes_in_the_last_column(self) -> None:
        boxes = [NodeBox(name=name, width=100.0, height=50.0) for name in ("A", "B", "C", "Out")]
        edges = [LayoutEdge(source="A", target="B"), LayoutEdge(source="B", target="C")]
        boundary = LayoutBoundary(fed_by_inputs={}, feeding_outputs=frozenset({"Out"}))

        placed = {box.name: box for box in layout_nodes(boxes, edges, self.SPACING, boundary=boundary).placed}

        assert placed["Out"].x == placed["C"].x

    def test_members_fed_by_inputs_head_the_first_column_in_port_order(self) -> None:
        boxes = [NodeBox(name=name, width=100.0, height=50.0) for name in ("A", "B", "C")]
        boundary = LayoutBoundary(fed_by_inputs={"C": 0, "A": 2}, feeding_outputs=frozenset())

        placed = {box.name: box for box in layout_nodes(boxes, [], self.SPACING, boundary=boundary).placed}

        assert placed["C"].y < placed["A"].y < placed["B"].y

    def test_member_that_also_feeds_another_member_keeps_its_column(self) -> None:
        boxes = [NodeBox(name=name, width=100.0, height=50.0) for name in ("A", "B", "C")]
        edges = [LayoutEdge(source="A", target="B"), LayoutEdge(source="B", target="C")]
        boundary = LayoutBoundary(fed_by_inputs={}, feeding_outputs=frozenset({"A"}))

        placed = {box.name: box for box in layout_nodes(boxes, edges, self.SPACING, boundary=boundary).placed}

        assert placed["A"].x < placed["B"].x < placed["C"].x


class TestGroupBoundaryWiring:
    """The wires between a group and its members become the boundary its in-group layout uses."""

    def test_group_port_wires_are_read_as_inputs_and_outputs(self) -> None:
        group = _BoundaryGroup("G")
        first_input = object()
        inside = _BoundaryNode("Inside")
        last = _BoundaryNode("Last")
        group.add_nodes_to_group([inside, last])
        connections = [
            SimpleNamespace(source_node=group, source_parameter=first_input, target_node=inside, target_parameter=None),
            SimpleNamespace(source_node=last, source_parameter=None, target_node=group, target_parameter=None),
        ]

        boundary = _group_boundary(connections, dict(group.nodes), group)  # type: ignore[arg-type]

        assert boundary.fed_by_inputs == {"Inside": 0}
        assert boundary.feeding_outputs == frozenset({"Last"})


class _BoundaryNode(DataNode):
    def process(self) -> None:
        return None


class _BoundaryGroup(BaseNodeGroup):
    def process(self) -> None:
        return None
