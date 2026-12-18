"""Layout math for AutoLayoutFlowRequest.

Boxes and edges go in, positions come out. Nothing here touches the engine, so the handler in
`FlowManager` gathers node sizes and connections and this module decides where each node goes.

The layout is a small layered (Sugiyama-style) drawing:

1. Layering: each node's column is the longest path to it from a node with no inputs.
2. Ordering: rows within a column start from the order of the upstream output ports, then a
   fixed number of median sweeps down and up the columns reduce crossing wires.
3. Coordinates: columns and rows are running sums of real node sizes plus the requested gaps, so
   tall nodes never overlap their neighbors. A node moves down to line up with the median of its
   upstream nodes when there is room.

When only some nodes are laid out, the others are fixed and never move. The laid-out nodes are split
into groups that are wired to each other, and each group is placed on its own by `anchor_block`:

1. Direction: wires between the fixed nodes the group attaches to and their neighbors decide
   whether that part of the flow reads left to right or top to bottom. Left to right wins ties and
   is the default when there are no such wires. A top-to-bottom group is laid out turned on its side.
2. Target: one gap past the fixed nodes that feed the group, one gap before the fixed nodes it
   feeds, or between the two when it has both. A group with neither goes past every fixed node.
3. Free spot: when the target would come within PLACEMENT_CLEARANCE of a fixed node or an already
   placed group, the nearest clear spot in any direction is used instead, preferring spots that
   keep the group after its feeders and before the nodes it feeds. Only a capped number of
   spots is tried; when none of them is clear, the group slides down from the target until it is.

Group boxes are fitted here too. A group member's position is relative to the group's top-left
corner, so `fit_group_box` and `grow_group_box` work on members' absolute boxes and
`to_relative` / `to_absolute` convert between the two.
"""

from __future__ import annotations

import heapq
import itertools
import math
import statistics
from dataclasses import dataclass, replace
from enum import Enum, IntEnum
from typing import TYPE_CHECKING, TypeGuard

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

# Width the editor draws a node at, at least, before and after it measures it: the editor floors every
# regular node's width at its NODE_MIN_WIDTH (griptape-vsl-gui src/constants/nodeLayout.ts). Estimating
# narrower packed nodes and group walls closer than the editor then draws them.
NODE_CANVAS_MIN_WIDTH = 600.0
# Height of a node's title bar and padding, used when the editor has not measured the node yet.
HEADER_HEIGHT = 80.0
# Height of one visible parameter row, used when the editor has not measured the node yet.
PARAMETER_ROW_HEIGHT = 50.0
# Upper bound on an estimated height, so a node with dozens of parameters doesn't push the
# rest of its column far down the canvas.
MAX_ESTIMATED_HEIGHT = 1200.0
# Each round is one sweep down the columns and one sweep back up.
ORDERING_ROUNDS = 4
# Space kept free around fixed nodes when placing new nodes among them. Smaller than the layout
# gaps so new nodes can fit into a hand-made layout instead of going around it.
PLACEMENT_CLEARANCE = 60.0
# Number of x and of y positions tried around the target when looking for a free spot, so at most
# this many squared spots are checked before falling back to sliding down.
PLACEMENT_SEARCH_COORDINATES = 32

# Space a group leaves around its members, matching the editor's group creation
# (griptape-vsl-gui src/hooks/useGroupCreation.ts, resolveGroupGeometry): 50 on the left and
# right, 50 above and below, and a 44 header above the members.
GROUP_PADDING_X = 50.0
GROUP_PADDING_Y = 50.0
GROUP_HEADER_HEIGHT = 44.0
# Gap between members the engine stacks below the others because they had no position.
GROUP_MEMBER_GAP = 50.0
# Gap between a member and the member feeding it when the engine places it beside its feeder. Matches
# AutoLayoutFlowRequest's default layer_spacing, so a later auto layout keeps the column where it is.
GROUP_FEEDER_GAP = 250.0
# A subflow or loop group draws its own parameters as rows down its left and right walls, under the
# header, matching the editor's group node (griptape-vsl-gui src/components/GroupNode.tsx and
# GroupNodeWallParameter.tsx: wall rows of 32, starting 16 below the header and ending 8 above the
# bottom edge, 12 in from the edge, at most 240 wide). A row is a 20 wide handle cell, the label, and
# another 20 wide handle cell, 4 apart; the inner handle is the one the members' wires attach to.
GROUP_WALL_TOP = 16.0
GROUP_WALL_BOTTOM = 8.0
GROUP_WALL_ROW_HEIGHT = 32.0
GROUP_WALL_INSET = 12.0
GROUP_WALL_MAX_WIDTH = 240.0
GROUP_WALL_HANDLE_CELLS_WIDTH = 2 * 20.0 + 2 * 4.0
# Width of one label character in the editor's 14 px wall font, rounded up so the estimate is not short.
GROUP_WALL_LABEL_CHAR_WIDTH = 8.0
# Space between a wall and the members beside it. Narrower than the layout's column gap, which
# spaces whole nodes: this only has to let a wire leave a wall handle and reach a member's input.
GROUP_WALL_GAP = 120.0
# A collapsed group is drawn this wide with only its header and wall rows, whatever its stored size
# (griptape-vsl-gui src/constructors/ConstructNode.ts): the wall rows get the walls' top and bottom
# padding, and a group with empty walls that shows its connections gets one row for those handles.
COLLAPSED_GROUP_WIDTH = 400.0


@dataclass(frozen=True)
class GroupInsets:
    """Space a group leaves between its edges and its members, and the least height its walls need."""

    left: float
    top: float
    right: float
    bottom: float
    min_height: float = 0.0


@dataclass(frozen=True)
class GroupWall:
    """The parameter rows down one wall of a group: how many, and how wide the widest is."""

    rows: int
    width: float


@dataclass(frozen=True)
class GroupWalls:
    """A group's left wall (its inputs) and right wall (its outputs)."""

    left: GroupWall
    right: GroupWall

    @property
    def rows(self) -> int:
        """Rows on the taller wall."""
        return max(self.left.rows, self.right.rows)


# Endings of the names `group_wall_boxes` gives its boxes.
LEFT_WALL_SUFFIX = "left wall"
RIGHT_WALL_SUFFIX = "right wall"

NO_WALL = GroupWall(rows=0, width=0.0)
NO_WALLS = GroupWalls(left=NO_WALL, right=NO_WALL)


# A group that draws no parameters: the padding and the header.
DEFAULT_GROUP_INSETS = GroupInsets(
    left=GROUP_PADDING_X,
    top=GROUP_PADDING_Y + GROUP_HEADER_HEIGHT,
    right=GROUP_PADDING_X,
    bottom=GROUP_PADDING_Y,
)


class FlowDirection(Enum):
    """Which way data reads in a part of the flow."""

    LEFT_TO_RIGHT = "left_to_right"
    TOP_TO_BOTTOM = "top_to_bottom"


@dataclass(frozen=True)
class NodeBox:
    """A node to lay out, with the size it takes on the canvas."""

    name: str
    width: float
    height: float


@dataclass(frozen=True)
class BoxSize:
    """Width and height of a node on the canvas."""

    width: float
    height: float


@dataclass(frozen=True)
class LayoutEdge:
    """A wire from one node's output port to another node's input port.

    Ports are indexes into each node's parameter list, so wires leaving the same node can be
    ordered top to bottom the way the editor draws them.
    """

    source: str
    target: str
    source_port: int = 0
    target_port: int = 0


@dataclass(frozen=True)
class PlacedBox:
    """A node with a position: either one this module placed, or a fixed node it must avoid."""

    name: str
    x: float
    y: float
    width: float
    height: float

    @property
    def right(self) -> float:
        return self.x + self.width

    @property
    def bottom(self) -> float:
        return self.y + self.height

    def overlaps(self, other: PlacedBox) -> bool:
        """True when the two boxes share interior area. Touching edges don't count."""
        if self.right <= other.x or other.right <= self.x:
            return False
        return not (self.bottom <= other.y or other.bottom <= self.y)

    def inflated(self, horizontal: float, vertical: float) -> PlacedBox:
        """This box grown by `horizontal` on the left and right and `vertical` on the top and bottom."""
        return PlacedBox(
            name=self.name,
            x=self.x - horizontal,
            y=self.y - vertical,
            width=self.width + 2 * horizontal,
            height=self.height + 2 * vertical,
        )


@dataclass(frozen=True)
class CanvasPoint:
    """A position on the canvas, or relative to a group's top-left corner."""

    x: float
    y: float


@dataclass(frozen=True)
class LayoutSpacing:
    """Where the layout starts and the gaps it leaves between node edges."""

    origin_x: float
    origin_y: float
    layer_spacing: float
    row_spacing: float


@dataclass(frozen=True)
class LayerAssignment:
    """Column index per node, plus the nodes that sit in or behind a cycle."""

    layer_of: dict[str, int]
    unordered: list[str]


@dataclass(frozen=True)
class LayoutBoundary:
    """The members of a group wired to the group's own ports, for laying the members out inside it.

    The group's inputs are drawn on its left wall and its outputs on its right wall, so a member fed by
    an input heads the first column, in the order of the inputs, and a member feeding an output goes in
    the last column.
    """

    # Member name to the index of the first group input feeding it.
    fed_by_inputs: dict[str, int]
    # Members feeding one of the group's outputs.
    feeding_outputs: frozenset[str]


@dataclass(frozen=True)
class LayoutResult:
    """Positions for the laid-out nodes.

    With no fixed boxes, `placed` is ordered by column and then by row. With fixed boxes it comes
    one connected group at a time, each ordered by column then row in that group's own direction
    (for a top-to-bottom group, its columns are on-screen rows).
    """

    placed: list[PlacedBox]
    layer_count: int
    unordered: list[str]


def layout_nodes(  # noqa: PLR0913
    boxes: Sequence[NodeBox],
    edges: Iterable[LayoutEdge],
    spacing: LayoutSpacing,
    fixed: Sequence[PlacedBox] = (),
    boundary: LayoutBoundary | None = None,
    *,
    growth: GroupGrowth | None = None,
) -> LayoutResult:
    """Lay out `boxes`, keeping clear of the `fixed` boxes.

    With no fixed boxes the layout starts at the spacing's origin and reads left to right. With
    fixed boxes the origin is ignored: each group of boxes wired to each other is laid out on its
    own and placed by `anchor_block`. `edges` may include wires between the boxes and fixed nodes,
    which anchor the groups, and wires between fixed nodes, which set each group's direction. A `boundary`
    names the boxes wired to the enclosing group's own ports, for a layout inside a group, and a
    `growth` the boxes beside that group its growth should keep clear of (see `anchor_block`).
    """
    if not boxes:
        return LayoutResult(placed=[], layer_count=0, unordered=[])

    all_edges = list(edges)
    boxes_by_name = {box.name: box for box in boxes}
    internal_edges = [
        edge
        for edge in all_edges
        if edge.source in boxes_by_name and edge.target in boxes_by_name and edge.source != edge.target
    ]

    if not fixed:
        return _lay_out_group(
            boxes_by_name,
            internal_edges,
            all_edges,
            fixed,
            spacing,
            direction=FlowDirection.LEFT_TO_RIGHT,
            boundary=boundary,
        )

    placed: list[PlacedBox] = []
    unordered: list[str] = []
    layer_count = 0
    for group in connected_groups(sorted(boxes_by_name), internal_edges):
        group_boxes = {name: boxes_by_name[name] for name in group}
        group_edges = [edge for edge in internal_edges if edge.source in group_boxes]
        direction = local_direction(group, fixed, all_edges)
        group_layout = _lay_out_group(
            group_boxes, group_edges, all_edges, fixed, spacing, direction=direction, boundary=boundary
        )
        placed.extend(
            anchor_block(
                group_layout.placed, fixed, all_edges, spacing, direction=direction, avoid=placed, growth=growth
            )
        )
        unordered.extend(group_layout.unordered)
        layer_count = max(layer_count, group_layout.layer_count)

    return LayoutResult(placed=placed, layer_count=layer_count, unordered=sorted(unordered))


def connected_groups(names: Sequence[str], edges: Sequence[LayoutEdge]) -> list[list[str]]:
    """Split `names` into groups joined by `edges`, ignoring wire direction.

    Each group is sorted, and groups are ordered by their first name.
    """
    neighbors: dict[str, set[str]] = {name: set() for name in names}
    for edge in edges:
        if edge.source not in neighbors or edge.target not in neighbors:
            continue
        neighbors[edge.source].add(edge.target)
        neighbors[edge.target].add(edge.source)

    groups: list[list[str]] = []
    seen: set[str] = set()
    for name in sorted(names):
        if name in seen:
            continue
        group: list[str] = []
        pending = [name]
        seen.add(name)
        while pending:
            current = pending.pop()
            group.append(current)
            for neighbor in neighbors[current] - seen:
                seen.add(neighbor)
                pending.append(neighbor)
        groups.append(sorted(group))
    return groups


def local_direction(group: Iterable[str], fixed: Sequence[PlacedBox], edges: Iterable[LayoutEdge]) -> FlowDirection:
    """The direction the fixed nodes around `group` read in.

    Looks at wires between fixed nodes where at least one end is a fixed node wired to the group.
    When there are none, looks at every wire between fixed nodes. Each wire counts as top to bottom
    when its ends are further apart vertically than horizontally, measured center to center, and
    as left to right otherwise. Top to bottom needs a strict majority; anything else, including no
    wires at all, is left to right.
    """
    group_names = set(group)
    fixed_by_name = {box.name: box for box in fixed}
    all_edges = list(edges)

    attached: set[str] = set()
    fixed_pairs: set[tuple[str, str]] = set()
    for edge in all_edges:
        if edge.source in fixed_by_name and edge.target in group_names:
            attached.add(edge.source)
        elif edge.target in fixed_by_name and edge.source in group_names:
            attached.add(edge.target)
        elif edge.source in fixed_by_name and edge.target in fixed_by_name and edge.source != edge.target:
            fixed_pairs.add((edge.source, edge.target))

    nearby_pairs = {pair for pair in fixed_pairs if pair[0] in attached or pair[1] in attached}
    if nearby_pairs:
        fixed_pairs = nearby_pairs

    top_to_bottom_count = 0
    left_to_right_count = 0
    for source_name, target_name in fixed_pairs:
        source = fixed_by_name[source_name]
        target = fixed_by_name[target_name]
        dx = abs(_center_x(target) - _center_x(source))
        dy = abs(_center_y(target) - _center_y(source))
        if dy > dx:
            top_to_bottom_count += 1
        else:
            left_to_right_count += 1

    if top_to_bottom_count > left_to_right_count:
        return FlowDirection.TOP_TO_BOTTOM
    return FlowDirection.LEFT_TO_RIGHT


def assign_layers(names: Sequence[str], edges: Sequence[LayoutEdge]) -> LayerAssignment:
    """Give each node the length of the longest path reaching it from a node with no inputs.

    Nodes in a cycle, and nodes only reachable through one, can't be ordered; they go in column 0.
    """
    outgoing: dict[str, set[str]] = {name: set() for name in names}
    in_degree: dict[str, int] = dict.fromkeys(names, 0)
    for edge in edges:
        if edge.target in outgoing[edge.source]:
            continue
        outgoing[edge.source].add(edge.target)
        in_degree[edge.target] += 1

    layer_of: dict[str, int] = dict.fromkeys(names, 0)
    ready = [name for name in names if in_degree[name] == 0]
    heapq.heapify(ready)
    visited: set[str] = set()
    while ready:
        name = heapq.heappop(ready)
        visited.add(name)
        for child in sorted(outgoing[name]):
            layer_of[child] = max(layer_of[child], layer_of[name] + 1)
            in_degree[child] -= 1
            if in_degree[child] == 0:
                heapq.heappush(ready, child)

    unordered = [name for name in names if name not in visited]
    for name in unordered:
        layer_of[name] = 0
    return LayerAssignment(layer_of=layer_of, unordered=unordered)


def order_layers(
    layer_of: dict[str, int],
    edges: Sequence[LayoutEdge],
    seed_keys: dict[str, float] | None = None,
) -> list[list[str]]:
    """Order the nodes within each column to keep wires from crossing.

    The first column is ordered by `seed_keys` (lower first), then by name. Each later column
    starts in the order of the upstream ports feeding it. A fixed number of median sweeps then
    reorders the columns, and the ordering with the fewest crossings seen is returned.
    """
    if not layer_of:
        return []

    layer_count = max(layer_of.values()) + 1
    columns: list[list[str]] = [[] for _ in range(layer_count)]
    for name in sorted(layer_of):
        columns[layer_of[name]].append(name)

    keys = seed_keys or {}
    columns[0].sort(key=lambda name: (keys.get(name, math.inf), name))
    port_scale = _port_scale(edges)
    for layer_index in range(1, layer_count):
        _sort_by_upstream(columns, layer_index, layer_of, edges, port_scale, use_first_port=True)

    best = [list(column) for column in columns]
    best_crossings = count_crossings(best, edges)
    for _ in range(ORDERING_ROUNDS):
        if best_crossings == 0:
            break
        for layer_index in range(1, layer_count):
            _sort_by_upstream(columns, layer_index, layer_of, edges, port_scale, use_first_port=False)
        for layer_index in range(layer_count - 2, -1, -1):
            _sort_by_downstream(columns, layer_index, layer_of, edges, port_scale)
        crossings = count_crossings(columns, edges)
        if crossings < best_crossings:
            best = [list(column) for column in columns]
            best_crossings = crossings

    return best


def count_crossings(columns: Sequence[Sequence[str]], edges: Sequence[LayoutEdge]) -> int:
    """Count pairs of wires that cross between the same two columns.

    A wire's ends are placed at the node's row plus a fraction for its port, so two wires leaving
    one node from different ports cross when their targets are in the opposite order. Wires that
    span different pairs of columns are not compared.
    """
    layer_of: dict[str, int] = {}
    rank_of: dict[str, int] = {}
    for layer_index, column in enumerate(columns):
        for rank, name in enumerate(column):
            layer_of[name] = layer_index
            rank_of[name] = rank

    port_scale = _port_scale(edges)
    by_span: dict[tuple[int, int], list[tuple[float, float]]] = {}
    for edge in edges:
        if edge.source not in layer_of or edge.target not in layer_of:
            continue
        span = (layer_of[edge.source], layer_of[edge.target])
        source_position = rank_of[edge.source] + edge.source_port / port_scale
        target_position = rank_of[edge.target] + edge.target_port / port_scale
        by_span.setdefault(span, []).append((source_position, target_position))

    crossings = 0
    for wires in by_span.values():
        for index, (source_a, target_a) in enumerate(wires):
            for source_b, target_b in wires[index + 1 :]:
                if (source_a - source_b) * (target_a - target_b) < 0:
                    crossings += 1
    return crossings


def place_columns(
    columns: Sequence[Sequence[str]],
    boxes_by_name: dict[str, NodeBox],
    edges: Sequence[LayoutEdge],
    spacing: LayoutSpacing,
) -> list[PlacedBox]:
    """Turn ordered columns into positions.

    A column starts `layer_spacing` to the right of the widest node in the column before it. A
    node starts `row_spacing` below the node above it, or lower to center it on the median of its
    upstream nodes when that leaves room.
    """
    upstream: dict[str, set[str]] = {}
    for edge in edges:
        upstream.setdefault(edge.target, set()).add(edge.source)

    placed: list[PlacedBox] = []
    placed_by_name: dict[str, PlacedBox] = {}
    column_x = spacing.origin_x
    for column in columns:
        next_free_y = spacing.origin_y
        for name in column:
            box = boxes_by_name[name]
            y = next_free_y
            centered_y = _centered_on_upstream(box, upstream.get(name, set()), placed_by_name)
            if centered_y is not None and centered_y > y:
                y = centered_y
            placed_box = PlacedBox(name=name, x=column_x, y=y, width=box.width, height=box.height)
            placed.append(placed_box)
            placed_by_name[name] = placed_box
            next_free_y = placed_box.bottom + spacing.row_spacing
        widest = max((boxes_by_name[name].width for name in column), default=0.0)
        column_x += widest + spacing.layer_spacing
    return placed


def anchor_block(  # noqa: PLR0913
    block: Sequence[PlacedBox],
    fixed: Sequence[PlacedBox],
    edges: Iterable[LayoutEdge],
    spacing: LayoutSpacing,
    *,
    direction: FlowDirection = FlowDirection.LEFT_TO_RIGHT,
    avoid: Sequence[PlacedBox] = (),
    growth: GroupGrowth | None = None,
) -> list[PlacedBox]:
    """Move a laid-out group next to the fixed nodes it is wired to, without covering any of them.

    Reading left to right, the target spot is:

    - fed by fixed nodes only: one column gap right of the rightmost of them, aligned to its top;
    - feeding fixed nodes only: one column gap left of the leftmost of them, aligned to its top;
    - both: one column gap right of the rightmost feeder, or centered between it and the leftmost
      node fed when there isn't that much room, and centered between the two vertically;
    - neither: one column gap right of every fixed node, aligned to the topmost one.

    Top to bottom swaps the axes, and uses the row gap where left to right uses the column gap.
    If the group's bounding box comes within PLACEMENT_CLEARANCE of a fixed box or a box in `avoid`
    there, it goes to the nearest clear spot in any direction, preferring spots that keep it after
    its feeders and before the nodes it feeds (see `nearest_clear_spot`). Inside a group, a `growth`
    makes spots whose growth would run into the group's neighbors a last resort the same way. Fixed
    boxes never move; only the group's boxes are returned.
    """
    if not block:
        return []
    if not fixed:
        return list(block)

    if direction is FlowDirection.TOP_TO_BOTTOM:
        turned = _anchor_left_to_right(
            [_turned(box) for box in block],
            [_turned(box) for box in fixed],
            edges,
            _turned_spacing(spacing),
            [_turned(box) for box in avoid],
            growth=_turned_growth(growth),
        )
        return [_turned(box) for box in turned]
    return _anchor_left_to_right(block, fixed, edges, spacing, avoid, growth=growth)


def nearest_clear_spot(
    target: PlacedBox,
    obstacles: Sequence[PlacedBox],
    *,
    earliest_left: float = -math.inf,
    latest_right: float = math.inf,
    growth: GroupGrowth | None = None,
) -> PlacedBox | None:
    """The spot closest to `target` where a box its size overlaps none of `obstacles`.

    A nearest spot always has each coordinate either at the target's or touching an obstacle, so
    those are the only positions tried: the PLACEMENT_SEARCH_COORDINATES nearest on each axis, in
    order of straight-line distance. Spots that start left of `earliest_left` or end right of
    `latest_right` would make wires run backwards, so they are only used when no other tried spot
    is clear. With a `growth`, the target is a member of that group: spots whose growth fits the
    group's neighbors better (see `GrowthFit`) come first, and spots that grow the group right up to
    a neighbor are tried too. Returns None when none of them is clear.
    """
    xs = {target.x}
    ys = {target.y}
    for obstacle in obstacles:
        xs.update((obstacle.right, obstacle.x - target.width))
        ys.update((obstacle.bottom, obstacle.y - target.height))
    if growth is not None:
        xs.update(growth.edge_xs(target.width))
        ys.update(growth.edge_ys(target.height))
    nearest_xs = sorted(xs, key=lambda x: (abs(x - target.x), x))[:PLACEMENT_SEARCH_COORDINATES]
    nearest_ys = sorted(ys, key=lambda y: (abs(y - target.y), y))[:PLACEMENT_SEARCH_COORDINATES]

    def growth_fit(x: float, y: float) -> GrowthFit:
        if growth is None:
            return GrowthFit.CLEAR
        return growth.fit(replace(target, x=x, y=y))

    candidates = sorted(
        itertools.product(nearest_xs, nearest_ys),
        key=lambda spot: (
            growth_fit(spot[0], spot[1]),
            spot[0] < earliest_left or spot[0] + target.width > latest_right,
            math.hypot(spot[0] - target.x, spot[1] - target.y),
            spot[0],
            spot[1],
        ),
    )
    for x, y in candidates:
        spot = replace(target, x=x, y=y)
        if not any(spot.overlaps(obstacle) for obstacle in obstacles):
            return spot
    return None


def estimate_size(metadata_size: object, parameters_hidden: Iterable[bool], default_width: float) -> BoxSize:
    """The size a node takes on the canvas.

    Uses the size the editor measured (`metadata["size"]`) when it has a positive width and height.
    Otherwise estimates the height from the title bar plus one row per parameter that isn't
    hidden, capped at MAX_ESTIMATED_HEIGHT, with `default_width` as the width.

    Args:
        metadata_size: The node's `metadata["size"]`, or None when it has none.
        parameters_hidden: Each parameter's `hide` flag, in any order.
        default_width: Width to use when the editor hasn't measured the node.
    """
    measured = _size_from_metadata(metadata_size)
    if measured is not None:
        return measured
    visible_count = sum(1 for hidden in parameters_hidden if not hidden)
    estimated_height = HEADER_HEIGHT + visible_count * PARAMETER_ROW_HEIGHT
    return BoxSize(width=default_width, height=min(estimated_height, MAX_ESTIMATED_HEIGHT))


def group_size_from_metadata(expanded_dimensions: object, metadata_size: object) -> BoxSize | None:
    """A group's size as the editor draws it expanded: `expanded_dimensions` first, then `size`; None when neither is set.

    A collapsed group is drawn at `collapsed_group_size` instead.
    """
    expanded = _size_from_metadata(expanded_dimensions)
    if expanded is not None:
        return expanded
    return _size_from_metadata(metadata_size)


def measured_size(metadata_size: object) -> BoxSize | None:
    """The size the editor measured (`metadata["size"]`); None when it has no positive width and height."""
    return _size_from_metadata(metadata_size)


def collapsed_group_size(wall_rows: int, *, shows_connections: bool) -> BoxSize:
    """The size the editor draws a collapsed group at, with `wall_rows` rows on its longer wall.

    `shows_connections` is the group's "show connections when collapsed" setting; it adds a row for the
    connection handles only when both walls are empty.
    """
    rows = wall_rows
    if rows <= 0:
        rows = 1 if shows_connections else 0
    height = GROUP_HEADER_HEIGHT + GROUP_WALL_BOTTOM
    if rows > 0:
        height += GROUP_WALL_TOP + rows * GROUP_WALL_ROW_HEIGHT
    return BoxSize(width=COLLAPSED_GROUP_WIDTH, height=height)


def point_from_metadata(metadata_position: object) -> CanvasPoint | None:
    """The `metadata["position"]` value as a point; None when it is missing or not two finite numbers."""
    if not isinstance(metadata_position, dict):
        return None
    x = metadata_position.get("x")
    y = metadata_position.get("y")
    if not _is_finite_number(x) or not _is_finite_number(y):
        return None
    return CanvasPoint(x=float(x), y=float(y))


def group_insets_for_walls(walls: GroupWalls) -> GroupInsets:
    """A group's insets with `walls`: its members sit beside the walls, one gap clear of the inner handles.

    The walls are columns, so the members start at the top, under the header, and the group is at least
    as tall as its taller wall so every row shows.
    """
    if walls.rows <= 0:
        return DEFAULT_GROUP_INSETS
    return GroupInsets(
        left=_beside_wall(walls.left),
        top=DEFAULT_GROUP_INSETS.top,
        right=_beside_wall(walls.right),
        bottom=DEFAULT_GROUP_INSETS.bottom,
        min_height=group_wall_area_height(walls.rows) + GROUP_WALL_BOTTOM,
    )


def group_wall_width(label_chars: int) -> float:
    """How wide a wall is whose longest label has `label_chars` characters, as the editor draws it."""
    return min(GROUP_WALL_MAX_WIDTH, GROUP_WALL_HANDLE_CELLS_WIDTH + label_chars * GROUP_WALL_LABEL_CHAR_WIDTH)


def _beside_wall(wall: GroupWall) -> float:
    """Inset from a group edge for members beside `wall`: the padding alone when the wall has no rows."""
    if wall.rows <= 0:
        return GROUP_PADDING_X
    return max(GROUP_PADDING_X, GROUP_WALL_INSET + wall.width + GROUP_WALL_GAP)


def group_wall_area_height(wall_rows: int) -> float:
    """How far below the group's top edge its parameter rows reach; 0 with no rows."""
    if wall_rows <= 0:
        return 0.0
    return GROUP_HEADER_HEIGHT + GROUP_WALL_TOP + wall_rows * GROUP_WALL_ROW_HEIGHT


def group_wall_boxes(group: PlacedBox, walls: GroupWalls) -> list[PlacedBox]:
    """The columns down `group`'s left and right walls where it draws its own parameter rows; none for a wall without rows."""
    top = group.y + GROUP_HEADER_HEIGHT + GROUP_WALL_TOP
    boxes: list[PlacedBox] = []
    if walls.left.rows > 0:
        boxes.append(
            PlacedBox(
                name=f"{group.name} {LEFT_WALL_SUFFIX}",
                x=group.x + GROUP_WALL_INSET,
                y=top,
                width=walls.left.width,
                height=walls.left.rows * GROUP_WALL_ROW_HEIGHT,
            )
        )
    if walls.right.rows > 0:
        boxes.append(
            PlacedBox(
                name=f"{group.name} {RIGHT_WALL_SUFFIX}",
                x=group.right - GROUP_WALL_INSET - walls.right.width,
                y=top,
                width=walls.right.width,
                height=walls.right.rows * GROUP_WALL_ROW_HEIGHT,
            )
        )
    return boxes


def fit_group_box(
    name: str, member_boxes: Sequence[PlacedBox], insets: GroupInsets = DEFAULT_GROUP_INSETS
) -> PlacedBox | None:
    """The box a group needs to surround `member_boxes` with `insets` (the editor's padding and header by default).

    Member boxes are absolute; so is the returned box. None when there are no members.
    """
    if not member_boxes:
        return None
    left = min(box.x for box in member_boxes)
    top = min(box.y for box in member_boxes)
    right = max(box.right for box in member_boxes)
    bottom = max(box.bottom for box in member_boxes)
    return PlacedBox(
        name=name,
        x=left - insets.left,
        y=top - insets.top,
        width=right - left + insets.left + insets.right,
        height=max(insets.min_height, bottom - top + insets.top + insets.bottom),
    )


def grow_group_box(
    current: PlacedBox, member_boxes: Sequence[PlacedBox], insets: GroupInsets = DEFAULT_GROUP_INSETS
) -> PlacedBox:
    """`current` grown right and down just enough to also hold the fitted box of `member_boxes`.

    Never smaller than `current`, and its top-left never moves: a group someone placed stays where they
    put it. A member above or left of the box is not reached; callers place new members inside the
    group's content area (see `GroupContent`).
    """
    fitted = fit_group_box(current.name, member_boxes, insets)
    if fitted is None:
        return current
    right = max(current.right, fitted.right)
    bottom = max(current.bottom, fitted.bottom)
    return PlacedBox(name=current.name, x=current.x, y=current.y, width=right - current.x, height=bottom - current.y)


@dataclass(frozen=True)
class GroupContent:
    """Where in a group the engine may put a member it places, on the canvas.

    `left` and `top` are the content origin, the edge no placed member crosses so the group never has to
    grow up or left. `right` and `bottom` are the inner edges of the group's current box, the room it has
    without growing. Each is None when there is no such limit: a group fitted from scratch can move and
    grow any way.
    """

    left: float | None = None
    top: float | None = None
    right: float | None = None
    bottom: float | None = None

    def holds(self, box: PlacedBox) -> bool:
        """True when `box` fits in the content area without the group growing."""
        if self.left is not None and box.x < self.left:
            return False
        if self.top is not None and box.y < self.top:
            return False
        if self.right is not None and box.right > self.right:
            return False
        return not (self.bottom is not None and box.bottom > self.bottom)

    def clamp(self, point: CanvasPoint) -> CanvasPoint:
        """`point` moved right and down, as little as needed, so it is not above or left of the content origin."""
        x = point.x
        if self.left is not None:
            x = max(x, self.left)
        y = point.y
        if self.top is not None:
            y = max(y, self.top)
        return CanvasPoint(x=x, y=y)


NO_GROUP_LIMITS = GroupContent()


def group_content(box: PlacedBox, insets: GroupInsets = DEFAULT_GROUP_INSETS) -> GroupContent:
    """The content area of a group whose canvas box is `box`: inside its padding, header and walls."""
    return GroupContent(
        left=box.x + insets.left,
        top=box.y + insets.top,
        right=box.right - insets.right,
        bottom=box.bottom - insets.bottom,
    )


class GrowthFit(IntEnum):
    """How well a spot for a group's new member suits the boxes beside the group. Lower is better."""

    # The group doesn't grow, or grows on one side without coming near anything beside it.
    CLEAR = 0
    # The group grows both right and down, without coming near anything beside it.
    TWO_SIDES = 1
    # The group's growth comes within PLACEMENT_CLEARANCE of a box beside it, or the spot is above or left
    # of the content area, where the member would be moved anyway.
    BLOCKED = 2


@dataclass(frozen=True)
class GroupGrowth:
    """A group the engine places a member in, and the boxes beside it that its growth must keep clear of.

    The engine never moves the user's boxes, and a group only grows right and down (see `grow_group_box`),
    so a member placed past the group's right or bottom edge sweeps a strip beside the group. A spot whose
    strip would reach one of `neighbors` (the nodes, groups and notes at the group's own level) is
    `GrowthFit.BLOCKED`. `box`, `neighbors` and the spots are all in the members' frame.
    """

    box: PlacedBox
    insets: GroupInsets
    neighbors: Sequence[PlacedBox]

    def fit(self, spot: PlacedBox) -> GrowthFit:
        """How well `spot`, a member's box or a block of members' footprint, suits the group's neighbors.

        With no neighbors every spot is `GrowthFit.CLEAR`, so placement is the same as without them.
        """
        if not self.neighbors:
            return GrowthFit.CLEAR
        if spot.x < self.box.x + self.insets.left or spot.y < self.box.y + self.insets.top:
            return GrowthFit.BLOCKED
        grown = grow_group_box(self.box, [spot], self.insets)
        strips: list[PlacedBox] = []
        if grown.right > self.box.right:
            strips.append(
                PlacedBox(name="", x=self.box.right, y=grown.y, width=grown.right - self.box.right, height=grown.height)
            )
        if grown.bottom > self.box.bottom:
            strips.append(
                PlacedBox(
                    name="", x=grown.x, y=self.box.bottom, width=grown.width, height=grown.bottom - self.box.bottom
                )
            )
        for strip in strips:
            padded = strip.inflated(PLACEMENT_CLEARANCE, PLACEMENT_CLEARANCE)
            if any(padded.overlaps(neighbor) for neighbor in self.neighbors):
                return GrowthFit.BLOCKED
        if len(strips) > 1:
            return GrowthFit.TWO_SIDES
        return GrowthFit.CLEAR

    def turned(self) -> GroupGrowth:
        """This growth mirrored across the diagonal, for a layout turned on its side (see `_turned`)."""
        return GroupGrowth(
            box=_turned(self.box),
            insets=GroupInsets(
                left=self.insets.top, top=self.insets.left, right=self.insets.bottom, bottom=self.insets.right
            ),
            neighbors=[_turned(neighbor) for neighbor in self.neighbors],
        )

    def edge_xs(self, width: float) -> list[float]:
        """Left edges for a spot `width` wide that grow the group right up to the clearance before a neighbor."""
        return [neighbor.x - PLACEMENT_CLEARANCE - self.insets.right - width for neighbor in self.neighbors]

    def edge_ys(self, height: float) -> list[float]:
        """Top edges for a spot `height` tall that grow the group down up to the clearance above a neighbor."""
        return [neighbor.y - PLACEMENT_CLEARANCE - self.insets.bottom - height for neighbor in self.neighbors]


def keep_clear_of_neighbors(
    box: PlacedBox,
    members: Sequence[PlacedBox],
    growth: GroupGrowth | None,
    *,
    earliest_left: float = -math.inf,
) -> PlacedBox:
    """`box`, or the nearest spot where the group's growth keeps clearer of its neighbors (see `GroupGrowth`).

    `box` is where the engine would put a member in a group without looking beside it. When the group's
    growth for it is `GrowthFit.CLEAR`, or no spot that keeps `GROUP_MEMBER_GAP` clear of `members` does
    better, `box` is returned unchanged. Spots that start left of `earliest_left` are used only when no
    other spot does as well.
    """
    if growth is None:
        return box
    fit = growth.fit(box)
    if fit is GrowthFit.CLEAR:
        return box
    obstacles = [member.inflated(GROUP_MEMBER_GAP, GROUP_MEMBER_GAP) for member in members]
    spot = nearest_clear_spot(box, obstacles, earliest_left=earliest_left, growth=growth)
    if spot is None or growth.fit(spot) >= fit:
        return box
    return spot


def stack_below(
    placed: Sequence[PlacedBox],
    unplaced: Sequence[NodeBox],
    default_origin: CanvasPoint,
    content: GroupContent = NO_GROUP_LIMITS,
) -> list[PlacedBox]:
    """Put `unplaced` boxes in a column under the `placed` ones, `GROUP_MEMBER_GAP` apart.

    The column lines up with the leftmost placed box and starts one gap below the lowest one.
    With nothing placed it starts at `default_origin`. It never starts above or left of `content`'s origin.
    """
    if placed:
        start = CanvasPoint(x=min(box.x for box in placed), y=max(box.bottom for box in placed) + GROUP_MEMBER_GAP)
    else:
        start = default_origin
    start = content.clamp(start)
    x = start.x
    y = start.y
    stacked: list[PlacedBox] = []
    for box in unplaced:
        stacked.append(PlacedBox(name=box.name, x=x, y=y, width=box.width, height=box.height))
        y += box.height + GROUP_MEMBER_GAP
    return stacked


def place_beside_feeders(
    box: NodeBox,
    feeders: Sequence[PlacedBox],
    members: Sequence[PlacedBox],
    content: GroupContent = NO_GROUP_LIMITS,
) -> PlacedBox:
    """Where `box` goes in a group: one `GROUP_FEEDER_GAP` right of its rightmost feeder, top-aligned with it.

    When that spot overlaps a member, the search goes right along the feeder's row, then down a row at a
    time, for the first free spot that fits in the group's current box. When no spot fits, `box` goes in
    the feeder's row right of every member there, so the group only grows right. It never goes above or
    left of `content`'s origin, and keeps `GROUP_MEMBER_GAP` clear of every member.
    """
    feeder = max(feeders, key=lambda candidate: (candidate.right, -candidate.y))
    start = content.clamp(CanvasPoint(x=feeder.right + GROUP_FEEDER_GAP, y=feeder.y))
    columns = sorted(
        {start.x} | {member.right + GROUP_FEEDER_GAP for member in members if member.right + GROUP_FEEDER_GAP > start.x}
    )
    rows = sorted(
        {start.y}
        | {member.bottom + GROUP_MEMBER_GAP for member in members if member.bottom + GROUP_MEMBER_GAP > start.y}
    )

    for y in rows:
        for x in columns:
            candidate = PlacedBox(name=box.name, x=x, y=y, width=box.width, height=box.height)
            if content.holds(candidate) and _is_clear(candidate, members):
                return candidate

    # The last column is right of every member, so the row always has a free spot.
    for x in columns:
        candidate = PlacedBox(name=box.name, x=x, y=start.y, width=box.width, height=box.height)
        if _is_clear(candidate, members):
            return candidate
    return PlacedBox(name=box.name, x=columns[-1], y=start.y, width=box.width, height=box.height)


def keep_inside_content(
    placed: Sequence[PlacedBox], fixed: Sequence[PlacedBox], origin: CanvasPoint, gap: float
) -> list[PlacedBox]:
    """`placed`, moved as a block so none of it is above or left of `origin`; unchanged when none of it is.

    A block moved right or down that would then overlap a `fixed` box goes below all of them instead,
    `gap` under the lowest, so a group that only grows right and down still holds every member.
    """
    if not placed:
        return list(placed)
    left = min(box.x for box in placed)
    top = min(box.y for box in placed)
    dx = max(0.0, origin.x - left)
    dy = max(0.0, origin.y - top)
    if dx == 0.0 and dy == 0.0:
        return list(placed)
    shifted = [replace(box, x=box.x + dx, y=box.y + dy) for box in placed]
    if not any(box.inflated(gap, gap).overlaps(other) for box in shifted for other in fixed):
        return shifted
    below = max(box.bottom for box in fixed) + gap
    dx = origin.x - left
    dy = below - top
    return [replace(box, x=box.x + dx, y=box.y + dy) for box in placed]


def _is_clear(candidate: PlacedBox, members: Sequence[PlacedBox]) -> bool:
    """True when `candidate` stays `GROUP_MEMBER_GAP` away from every member."""
    padded = candidate.inflated(GROUP_MEMBER_GAP, GROUP_MEMBER_GAP)
    return not any(padded.overlaps(member) for member in members)


def group_content_origin(insets: GroupInsets = DEFAULT_GROUP_INSETS) -> CanvasPoint:
    """Where a group's first member goes, relative to the group's top-left: inside the padding, under the header."""
    return CanvasPoint(x=insets.left, y=insets.top)


def to_relative(point: CanvasPoint, origin: CanvasPoint) -> CanvasPoint:
    """`point` measured from `origin` instead of the canvas origin."""
    return CanvasPoint(x=point.x - origin.x, y=point.y - origin.y)


def to_absolute(point: CanvasPoint, origin: CanvasPoint) -> CanvasPoint:
    """A `point` measured from `origin`, back on the canvas."""
    return CanvasPoint(x=point.x + origin.x, y=point.y + origin.y)


def _size_from_metadata(metadata_size: object) -> BoxSize | None:
    if not isinstance(metadata_size, dict):
        return None
    width = metadata_size.get("width")
    height = metadata_size.get("height")
    if not _is_positive_number(width) or not _is_positive_number(height):
        return None
    return BoxSize(width=float(width), height=float(height))


def _is_finite_number(value: object) -> TypeGuard[int | float]:
    if isinstance(value, bool):
        return False
    if not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)


def _is_positive_number(value: object) -> TypeGuard[int | float]:
    if isinstance(value, bool):
        return False
    if not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and value > 0


def _lay_out_group(  # noqa: PLR0913
    boxes_by_name: dict[str, NodeBox],
    internal_edges: Sequence[LayoutEdge],
    all_edges: Sequence[LayoutEdge],
    fixed: Sequence[PlacedBox],
    spacing: LayoutSpacing,
    *,
    direction: FlowDirection,
    boundary: LayoutBoundary | None = None,
) -> LayoutResult:
    """Layer, order, and place `boxes_by_name` from the spacing's origin, reading in `direction`."""
    assignment = assign_layers(sorted(boxes_by_name), internal_edges)
    seed_keys = _seed_keys_from_fixed(boxes_by_name, fixed, all_edges, direction)
    if boundary is not None:
        _apply_boundary(assignment.layer_of, internal_edges, seed_keys, boundary)
    columns = order_layers(assignment.layer_of, internal_edges, seed_keys)

    if direction is FlowDirection.TOP_TO_BOTTOM:
        turned_boxes = {
            name: NodeBox(name=name, width=box.height, height=box.width) for name, box in boxes_by_name.items()
        }
        turned = place_columns(columns, turned_boxes, internal_edges, _turned_spacing(spacing))
        placed = [_turned(box) for box in turned]
    else:
        placed = place_columns(columns, boxes_by_name, internal_edges, spacing)

    return LayoutResult(placed=placed, layer_count=len(columns), unordered=assignment.unordered)


def _anchor_left_to_right(  # noqa: PLR0913
    block: Sequence[PlacedBox],
    fixed: Sequence[PlacedBox],
    edges: Iterable[LayoutEdge],
    spacing: LayoutSpacing,
    avoid: Sequence[PlacedBox],
    *,
    growth: GroupGrowth | None,
) -> list[PlacedBox]:
    block_names = {box.name for box in block}
    fixed_by_name = {box.name: box for box in fixed}
    feeders: list[PlacedBox] = []
    consumers: list[PlacedBox] = []
    for edge in edges:
        if edge.source in fixed_by_name and edge.target in block_names:
            feeders.append(fixed_by_name[edge.source])
        elif edge.target in fixed_by_name and edge.source in block_names:
            consumers.append(fixed_by_name[edge.target])

    footprint = _footprint(block)
    target = _target_spot(footprint, feeders, consumers, fixed, spacing)
    obstacles = [box.inflated(PLACEMENT_CLEARANCE, PLACEMENT_CLEARANCE) for box in (*fixed, *avoid)]
    # Behind the feeders or past the consumers, wires would run backwards.
    earliest_left = max((box.right for box in feeders), default=-math.inf)
    latest_right = min((box.x for box in consumers), default=math.inf)
    spot = nearest_clear_spot(target, obstacles, earliest_left=earliest_left, latest_right=latest_right, growth=growth)
    if spot is None:
        spot = _slide_down_until_clear(target, obstacles)

    dx = spot.x - footprint.x
    dy = spot.y - footprint.y
    return [replace(box, x=box.x + dx, y=box.y + dy) for box in block]


def _target_spot(
    footprint: PlacedBox,
    feeders: Sequence[PlacedBox],
    consumers: Sequence[PlacedBox],
    fixed: Sequence[PlacedBox],
    spacing: LayoutSpacing,
) -> PlacedBox:
    """Where a group's bounding box would go, ignoring anything in the way. See `anchor_block`."""
    if not feeders and not consumers:
        left = max(box.right for box in fixed) + spacing.layer_spacing
        top = min(box.y for box in fixed)
        return replace(footprint, x=left, y=top)

    if not consumers:
        feeder = min(feeders, key=lambda box: (-box.right, box.name))
        return replace(footprint, x=feeder.right + spacing.layer_spacing, y=feeder.y)

    if not feeders:
        consumer = min(consumers, key=lambda box: (box.x, box.name))
        return replace(footprint, x=consumer.x - spacing.layer_spacing - footprint.width, y=consumer.y)

    feeder = min(feeders, key=lambda box: (-box.right, box.name))
    consumer = min(consumers, key=lambda box: (box.x, box.name))
    centered_offset = (consumer.x - feeder.right - footprint.width) / 2
    left = feeder.right + min(spacing.layer_spacing, centered_offset)
    middle = (_center_y(feeder) + _center_y(consumer)) / 2
    return replace(footprint, x=left, y=middle - footprint.height / 2)


def _slide_down_until_clear(target: PlacedBox, obstacles: Sequence[PlacedBox]) -> PlacedBox:
    """Move `target` straight down until it overlaps none of `obstacles`."""
    spot = target
    ordered = sorted(obstacles, key=lambda box: (box.y, box.name))
    while True:
        blocker = next((box for box in ordered if spot.overlaps(box)), None)
        if blocker is None:
            return spot
        spot = replace(spot, y=blocker.bottom)


def _footprint(block: Sequence[PlacedBox]) -> PlacedBox:
    """The bounding box of `block`."""
    left = min(box.x for box in block)
    top = min(box.y for box in block)
    return PlacedBox(
        name="",
        x=left,
        y=top,
        width=max(box.right for box in block) - left,
        height=max(box.bottom for box in block) - top,
    )


def _turned(box: PlacedBox) -> PlacedBox:
    """`box` mirrored across the diagonal, so x and y swap. Turning twice gives back `box`."""
    return PlacedBox(name=box.name, x=box.y, y=box.x, width=box.height, height=box.width)


def _turned_growth(growth: GroupGrowth | None) -> GroupGrowth | None:
    if growth is None:
        return None
    return growth.turned()


def _turned_spacing(spacing: LayoutSpacing) -> LayoutSpacing:
    """`spacing` for a turned layout, so horizontal and vertical gaps keep their meaning on screen."""
    return LayoutSpacing(
        origin_x=spacing.origin_y,
        origin_y=spacing.origin_x,
        layer_spacing=spacing.row_spacing,
        row_spacing=spacing.layer_spacing,
    )


def _center_x(box: PlacedBox) -> float:
    return box.x + box.width / 2


def _center_y(box: PlacedBox) -> float:
    return box.y + box.height / 2


def _apply_boundary(
    layer_of: dict[str, int],
    edges: Sequence[LayoutEdge],
    seed_keys: dict[str, float],
    boundary: LayoutBoundary,
) -> None:
    """Order the first column by the group inputs feeding it, and move members feeding the outputs to the last column.

    A member that also feeds another member stays where it is, so wires inside the group still run left to right.
    """
    for name, port in boundary.fed_by_inputs.items():
        if name in layer_of and name not in seed_keys:
            seed_keys[name] = float(port)
    if not layer_of:
        return
    last_layer = max(layer_of.values())
    has_downstream = {edge.source for edge in edges}
    for name in boundary.feeding_outputs:
        if name in layer_of and name not in has_downstream:
            layer_of[name] = last_layer


def _seed_keys_from_fixed(
    boxes_by_name: dict[str, NodeBox],
    fixed: Sequence[PlacedBox],
    edges: Sequence[LayoutEdge],
    direction: FlowDirection,
) -> dict[str, float]:
    """For each box fed by a fixed node, where its first fixed upstream node sits across the flow.

    That is the highest upstream node's y reading left to right, and the leftmost one's x reading
    top to bottom.
    """
    fixed_by_name = {box.name: box for box in fixed}
    seed_keys: dict[str, float] = {}
    for edge in edges:
        if edge.source not in fixed_by_name or edge.target not in boxes_by_name:
            continue
        source = fixed_by_name[edge.source]
        if direction is FlowDirection.TOP_TO_BOTTOM:
            across = source.x
        else:
            across = source.y
        seed_keys[edge.target] = min(seed_keys.get(edge.target, math.inf), across)
    return seed_keys


def _port_scale(edges: Sequence[LayoutEdge]) -> int:
    """One more than the highest port index, so `port / scale` stays below one row."""
    highest = 0
    for edge in edges:
        highest = max(highest, edge.source_port, edge.target_port)
    return highest + 1


def _sort_by_upstream(  # noqa: PLR0913
    columns: list[list[str]],
    layer_index: int,
    layer_of: dict[str, int],
    edges: Sequence[LayoutEdge],
    port_scale: int,
    *,
    use_first_port: bool,
) -> None:
    """Reorder one column by where its wires come from in earlier columns.

    With `use_first_port` each node is keyed by its highest incoming wire, which seeds the order
    from the upstream output ports. Otherwise it is keyed by the median of its incoming wires.
    A node with no incoming wire keeps its current row as its key.
    """
    rank_of = _rank_of(columns)
    positions: dict[str, list[float]] = {}
    for edge in edges:
        if layer_of.get(edge.target) != layer_index or layer_of.get(edge.source, layer_index) >= layer_index:
            continue
        position = rank_of[edge.source] + edge.source_port / port_scale
        positions.setdefault(edge.target, []).append(position)

    def key(name: str) -> tuple[float, str]:
        incoming = positions.get(name)
        if not incoming:
            return (float(rank_of[name]), name)
        if use_first_port:
            return (min(incoming), name)
        return (statistics.median(incoming), name)

    columns[layer_index].sort(key=key)


def _sort_by_downstream(
    columns: list[list[str]],
    layer_index: int,
    layer_of: dict[str, int],
    edges: Sequence[LayoutEdge],
    port_scale: int,
) -> None:
    """Reorder one column by the median of where its wires go in later columns."""
    rank_of = _rank_of(columns)
    positions: dict[str, list[float]] = {}
    for edge in edges:
        if layer_of.get(edge.source) != layer_index or layer_of.get(edge.target, layer_index) <= layer_index:
            continue
        position = rank_of[edge.target] + edge.target_port / port_scale
        positions.setdefault(edge.source, []).append(position)

    def key(name: str) -> tuple[float, str]:
        outgoing = positions.get(name)
        if not outgoing:
            return (float(rank_of[name]), name)
        return (statistics.median(outgoing), name)

    columns[layer_index].sort(key=key)


def _rank_of(columns: Sequence[Sequence[str]]) -> dict[str, int]:
    return {name: rank for column in columns for rank, name in enumerate(column)}


def _centered_on_upstream(box: NodeBox, sources: set[str], placed_by_name: dict[str, PlacedBox]) -> float | None:
    """The y that centers `box` on the median center of its already-placed upstream nodes."""
    centers = [
        placed_by_name[name].y + placed_by_name[name].height / 2 for name in sorted(sources) if name in placed_by_name
    ]
    if not centers:
        return None
    return statistics.median(centers) - box.height / 2
