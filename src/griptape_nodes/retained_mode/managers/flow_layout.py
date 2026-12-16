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

When only some nodes are laid out, `anchor_block` moves the laid-out block next to the fixed nodes
it connects to, and below any fixed node that would sit in the way.
"""

from __future__ import annotations

import heapq
import math
import statistics
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, TypeGuard

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

# Height of a node's title bar and padding, used when the editor has not measured the node yet.
HEADER_HEIGHT = 80.0
# Height of one visible parameter row, used when the editor has not measured the node yet.
PARAMETER_ROW_HEIGHT = 50.0
# Upper bound on an estimated height, so a node with dozens of parameters doesn't push the
# rest of its column far down the canvas.
MAX_ESTIMATED_HEIGHT = 1200.0
# Each round is one sweep down the columns and one sweep back up.
ORDERING_ROUNDS = 4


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
class LayoutResult:
    """Positions for the laid-out nodes, ordered by column and then by row."""

    placed: list[PlacedBox]
    layer_count: int
    unordered: list[str]


def layout_nodes(
    boxes: Sequence[NodeBox],
    edges: Iterable[LayoutEdge],
    spacing: LayoutSpacing,
    fixed: Sequence[PlacedBox] = (),
) -> LayoutResult:
    """Lay out `boxes`, keeping clear of the `fixed` boxes.

    With no fixed boxes the layout starts at the spacing's origin. With fixed boxes the block is
    moved by `anchor_block` and the origin is ignored. `edges` may include wires between the boxes
    and fixed nodes; those anchor the block and seed the order of its first column.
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

    assignment = assign_layers(sorted(boxes_by_name), internal_edges)
    seed_keys = _seed_keys_from_fixed(boxes_by_name, fixed, all_edges)
    columns = order_layers(assignment.layer_of, internal_edges, seed_keys)
    placed = place_columns(columns, boxes_by_name, internal_edges, spacing)

    if fixed:
        placed = anchor_block(placed, fixed, all_edges, spacing)

    return LayoutResult(placed=placed, layer_count=len(columns), unordered=assignment.unordered)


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


def anchor_block(
    block: Sequence[PlacedBox],
    fixed: Sequence[PlacedBox],
    edges: Iterable[LayoutEdge],
    spacing: LayoutSpacing,
) -> list[PlacedBox]:
    """Move a laid-out block next to the fixed nodes without covering any of them.

    The block goes one column gap to the right of the rightmost fixed node that feeds it, aligned
    to that node's top. When no fixed node feeds it, it goes to the right of all fixed nodes,
    aligned to the topmost one. While the block, kept a gap away from every fixed node, would
    overlap one, it moves down to just below that node.
    """
    if not block:
        return []
    if not fixed:
        return list(block)

    block_names = {box.name for box in block}
    fixed_by_name = {box.name: box for box in fixed}
    upstream_fixed = {
        fixed_by_name[edge.source] for edge in edges if edge.source in fixed_by_name and edge.target in block_names
    }

    if upstream_fixed:
        anchor = min(upstream_fixed, key=lambda box: (-box.right, box.name))
        left = anchor.right + spacing.layer_spacing
        top = anchor.y
    else:
        left = max(box.right for box in fixed) + spacing.layer_spacing
        top = min(box.y for box in fixed)

    block_left = min(box.x for box in block)
    block_top = min(box.y for box in block)
    block_width = max(box.right for box in block) - block_left
    block_height = max(box.bottom for box in block) - block_top

    keep_clear = sorted(
        (box.inflated(spacing.layer_spacing, spacing.row_spacing) for box in fixed),
        key=lambda box: (box.y, box.name),
    )
    while True:
        footprint = PlacedBox(name="", x=left, y=top, width=block_width, height=block_height)
        blocker = next((box for box in keep_clear if footprint.overlaps(box)), None)
        if blocker is None:
            break
        # The inflated box's bottom is the fixed node's bottom plus one row gap.
        top = blocker.bottom

    dx = left - block_left
    dy = top - block_top
    return [replace(box, x=box.x + dx, y=box.y + dy) for box in block]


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


def _size_from_metadata(metadata_size: object) -> BoxSize | None:
    if not isinstance(metadata_size, dict):
        return None
    width = metadata_size.get("width")
    height = metadata_size.get("height")
    if not _is_positive_number(width) or not _is_positive_number(height):
        return None
    return BoxSize(width=float(width), height=float(height))


def _is_positive_number(value: object) -> TypeGuard[int | float]:
    if isinstance(value, bool):
        return False
    if not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and value > 0


def _seed_keys_from_fixed(
    boxes_by_name: dict[str, NodeBox],
    fixed: Sequence[PlacedBox],
    edges: Sequence[LayoutEdge],
) -> dict[str, float]:
    """For each box fed by a fixed node, the y of its highest fixed upstream node."""
    fixed_by_name = {box.name: box for box in fixed}
    seed_keys: dict[str, float] = {}
    for edge in edges:
        if edge.source not in fixed_by_name or edge.target not in boxes_by_name:
            continue
        source_y = fixed_by_name[edge.source].y
        seed_keys[edge.target] = min(seed_keys.get(edge.target, math.inf), source_y)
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
