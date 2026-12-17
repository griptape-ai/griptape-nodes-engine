"""Tests for the pure layout math behind AutoLayoutFlowRequest."""

from __future__ import annotations

import itertools

from griptape_nodes.retained_mode.managers.flow_layout import (
    HEADER_HEIGHT,
    MAX_ESTIMATED_HEIGHT,
    PARAMETER_ROW_HEIGHT,
    BoxSize,
    LayoutEdge,
    LayoutSpacing,
    NodeBox,
    PlacedBox,
    anchor_block,
    assign_layers,
    count_crossings,
    estimate_size,
    layout_nodes,
)

SPACING = LayoutSpacing(origin_x=0.0, origin_y=0.0, layer_spacing=250.0, row_spacing=150.0)


def _box(name: str, height: float = 200.0, width: float = 400.0) -> NodeBox:
    return NodeBox(name=name, width=width, height=height)


def _columns_from_positions(placed: list[PlacedBox]) -> list[list[str]]:
    """Rebuild the column/row order from final positions, the way a viewer reads the canvas."""
    columns: dict[float, list[PlacedBox]] = {}
    for box in placed:
        columns.setdefault(box.x, []).append(box)
    return [[box.name for box in sorted(columns[x], key=lambda box: box.y)] for x in sorted(columns)]


def _assert_no_overlap(boxes: list[PlacedBox]) -> None:
    for first, second in itertools.combinations(boxes, 2):
        assert not first.overlaps(second), f"{first} overlaps {second}"


class TestOrdering:
    def test_crossed_pair_is_untangled(self) -> None:
        # Name order puts A over B and X over Y, so A->Y and B->X would cross.
        boxes = [_box("A"), _box("B"), _box("X"), _box("Y")]
        edges = [LayoutEdge("A", "Y"), LayoutEdge("B", "X")]

        result = layout_nodes(boxes, edges, SPACING)

        columns = _columns_from_positions(result.placed)
        assert count_crossings(columns, edges) == 0

    def test_crossed_fan_in_follows_target_ports(self) -> None:
        # A feeds C's second input and B feeds C's first, so name order crosses the two wires.
        boxes = [_box("A"), _box("B"), _box("C")]
        edges = [LayoutEdge("A", "C", target_port=1), LayoutEdge("B", "C", target_port=0)]
        assert count_crossings([["A", "B"], ["C"]], edges) == 1

        result = layout_nodes(boxes, edges, SPACING)

        columns = _columns_from_positions(result.placed)
        assert columns == [["B", "A"], ["C"]]
        assert count_crossings(columns, edges) == 0

    def test_fan_out_follows_source_ports(self) -> None:
        # S's first output goes to Z and its second to Y; Z should sit above Y despite the names.
        boxes = [_box("S"), _box("Y"), _box("Z")]
        edges = [LayoutEdge("S", "Z", source_port=0), LayoutEdge("S", "Y", source_port=1)]

        result = layout_nodes(boxes, edges, SPACING)

        assert _columns_from_positions(result.placed) == [["S"], ["Z", "Y"]]

    def test_cycle_nodes_go_to_the_first_column(self) -> None:
        edges = [LayoutEdge("A", "B"), LayoutEdge("B", "A"), LayoutEdge("Start", "Other")]

        assignment = assign_layers(["A", "B", "Other", "Start"], edges)

        assert assignment.layer_of == {"A": 0, "B": 0, "Other": 1, "Start": 0}
        assert assignment.unordered == ["A", "B"]


class TestCoordinates:
    def test_mixed_heights_never_overlap_and_keep_the_gaps(self) -> None:
        boxes = [
            _box("Source", height=300),
            _box("Short", height=50),
            _box("Tall", height=900),
            _box("Medium", height=400, width=600),
            _box("Sink", height=700),
        ]
        edges = [
            LayoutEdge("Source", "Short", source_port=0),
            LayoutEdge("Source", "Tall", source_port=1),
            LayoutEdge("Source", "Medium", source_port=2),
            LayoutEdge("Tall", "Sink"),
            LayoutEdge("Medium", "Sink"),
        ]

        result = layout_nodes(boxes, edges, SPACING)

        _assert_no_overlap(result.placed)
        by_name = {box.name: box for box in result.placed}
        column = sorted((by_name[name] for name in ("Short", "Tall", "Medium")), key=lambda box: box.y)
        for upper, lower in itertools.pairwise(column):
            assert lower.y - upper.bottom >= SPACING.row_spacing
        # Columns are a gap apart from the widest node of the column before.
        assert by_name["Short"].x == by_name["Source"].right + SPACING.layer_spacing
        assert by_name["Sink"].x == by_name["Medium"].right + SPACING.layer_spacing

    def test_single_downstream_node_is_centered_on_its_inputs(self) -> None:
        boxes = [_box("A", height=100), _box("B", height=100), _box("C", height=100)]
        edges = [LayoutEdge("A", "C"), LayoutEdge("B", "C")]

        result = layout_nodes(boxes, edges, SPACING)

        by_name = {box.name: box for box in result.placed}
        upstream_middle = (by_name["A"].y + 50 + by_name["B"].y + 50) / 2
        assert by_name["C"].y + 50 == upstream_middle

    def test_layout_starts_at_origin(self) -> None:
        spacing = LayoutSpacing(origin_x=10.0, origin_y=20.0, layer_spacing=100.0, row_spacing=50.0)

        result = layout_nodes([_box("A"), _box("B")], [LayoutEdge("A", "B")], spacing)

        assert [(box.name, box.x, box.y) for box in result.placed] == [("A", 10.0, 20.0), ("B", 510.0, 20.0)]

    def test_same_input_in_any_order_gives_the_same_layout(self) -> None:
        boxes = [_box(name, height=100 + index * 37) for index, name in enumerate("ABCDEFG")]
        edges = [
            LayoutEdge("A", "D", source_port=1),
            LayoutEdge("B", "D"),
            LayoutEdge("C", "E"),
            LayoutEdge("A", "F"),
            LayoutEdge("D", "G"),
            LayoutEdge("E", "G", target_port=2),
            LayoutEdge("F", "G", target_port=1),
        ]
        expected = layout_nodes(boxes, edges, SPACING)

        for shift in range(1, len(boxes)):
            shuffled_boxes = boxes[shift:] + boxes[:shift]
            shuffled_edges = list(reversed(edges))
            assert layout_nodes(shuffled_boxes, shuffled_edges, SPACING) == expected


class TestAnchorBlock:
    def test_block_goes_right_of_its_upstream_node_aligned_to_its_top(self) -> None:
        upstream = PlacedBox(name="Existing", x=100.0, y=300.0, width=400.0, height=200.0)
        unrelated = PlacedBox(name="FarLeft", x=-900.0, y=-500.0, width=400.0, height=200.0)

        result = layout_nodes([_box("New")], [LayoutEdge("Existing", "New")], SPACING, fixed=[upstream, unrelated])

        (new,) = result.placed
        assert new.x == upstream.right + SPACING.layer_spacing
        assert new.y == upstream.y

    def test_block_jumps_below_a_fixed_node_in_the_way(self) -> None:
        upstream = PlacedBox(name="Existing", x=0.0, y=0.0, width=400.0, height=200.0)
        in_the_way = PlacedBox(name="Downstream", x=650.0, y=0.0, width=400.0, height=500.0)
        fixed = [upstream, in_the_way]

        result = layout_nodes(
            [_box("New", height=300), _box("Newer", height=100)],
            [LayoutEdge("Existing", "New"), LayoutEdge("New", "Newer")],
            SPACING,
            fixed=fixed,
        )

        _assert_no_overlap(result.placed + fixed)
        for box in result.placed:
            for other in fixed:
                assert not box.overlaps(other.inflated(SPACING.layer_spacing, SPACING.row_spacing))
        new = next(box for box in result.placed if box.name == "New")
        assert new.x == upstream.right + SPACING.layer_spacing
        assert new.y == in_the_way.bottom + SPACING.row_spacing

    def test_block_without_upstream_goes_right_of_all_fixed_nodes(self) -> None:
        fixed = [
            PlacedBox(name="Top", x=0.0, y=-100.0, width=400.0, height=200.0),
            PlacedBox(name="Wide", x=200.0, y=400.0, width=800.0, height=200.0),
        ]

        placed = anchor_block([PlacedBox(name="New", x=0.0, y=0.0, width=400.0, height=200.0)], fixed, [], SPACING)

        assert placed == [PlacedBox(name="New", x=1000.0 + SPACING.layer_spacing, y=-100.0, width=400.0, height=200.0)]


class TestExtendingAHandLayout:
    """Placement that already reads well and must not change."""

    def test_node_fed_by_the_last_node_of_a_chain_lands_one_gap_right_of_it(self) -> None:
        fixed = [
            PlacedBox(name="A", x=0.0, y=0.0, width=400.0, height=200.0),
            PlacedBox(name="B", x=650.0, y=0.0, width=400.0, height=300.0),
            PlacedBox(name="C", x=1300.0, y=40.0, width=400.0, height=200.0),
        ]
        edges = [LayoutEdge("A", "B"), LayoutEdge("B", "C"), LayoutEdge("C", "New")]

        result = layout_nodes([_box("New")], edges, SPACING, fixed=fixed)

        (new,) = result.placed
        assert new.x == fixed[2].right + SPACING.layer_spacing
        assert new.y == fixed[2].y
        _assert_no_overlap(result.placed + fixed)

    def test_chain_without_upstream_goes_right_of_everything_top_aligned(self) -> None:
        fixed = [
            PlacedBox(name="A", x=0.0, y=-50.0, width=400.0, height=200.0),
            PlacedBox(name="B", x=650.0, y=100.0, width=400.0, height=600.0),
        ]
        edges = [LayoutEdge("A", "B"), LayoutEdge("New", "Newer")]

        result = layout_nodes([_box("New"), _box("Newer")], edges, SPACING, fixed=fixed)

        boxes = {box.name: box for box in result.placed}
        assert boxes["New"].x == fixed[1].right + SPACING.layer_spacing
        assert boxes["New"].y == fixed[0].y
        assert boxes["Newer"].x == boxes["New"].right + SPACING.layer_spacing
        _assert_no_overlap(result.placed + fixed)


class TestEstimateSize:
    def test_measured_size_wins(self) -> None:
        size = estimate_size({"width": 512, "height": 780}, [False] * 30, default_width=400.0)

        assert size == BoxSize(width=512.0, height=780.0)

    def test_visible_parameters_set_the_height_when_unmeasured(self) -> None:
        size = estimate_size(None, [False, True, False, True, False], default_width=400.0)

        assert size == BoxSize(width=400.0, height=HEADER_HEIGHT + 3 * PARAMETER_ROW_HEIGHT)

    def test_unusable_measured_size_falls_back_to_parameters(self) -> None:
        expected = BoxSize(width=400.0, height=HEADER_HEIGHT + 2 * PARAMETER_ROW_HEIGHT)

        for metadata_size in ({"width": 0, "height": 300}, {"width": 300}, {"width": True, "height": 300}, "big"):
            assert estimate_size(metadata_size, [False, False], default_width=400.0) == expected

    def test_estimate_is_capped(self) -> None:
        size = estimate_size(None, [False] * 500, default_width=400.0)

        assert size.height == MAX_ESTIMATED_HEIGHT
