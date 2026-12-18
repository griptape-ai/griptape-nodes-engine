"""Where a node sits on the canvas and how big it is, read from its metadata.

A grouped node's `metadata["position"]` is relative to its group's top-left corner, the way the
editor stores it, so a node's canvas position is its own position plus every enclosing group's.
The math lives in `flow_layout`; this module only reads nodes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from griptape_nodes.exe_types.elements.parameter_types import ParameterMode
from griptape_nodes.exe_types.node_groups.base_node_group import BaseNodeGroup
from griptape_nodes.retained_mode.managers.flow_layout import (
    NO_WALLS,
    NODE_CANVAS_MIN_WIDTH,
    BoxSize,
    CanvasPoint,
    GroupInsets,
    GroupWall,
    GroupWalls,
    PlacedBox,
    collapsed_group_size,
    estimate_size,
    fit_group_box,
    group_content_origin,
    group_insets_for_walls,
    group_size_from_metadata,
    group_wall_width,
    measured_size,
    point_from_metadata,
)

if TYPE_CHECKING:
    from griptape_nodes.exe_types.node_types import BaseNode

# The editor's box for a group made with nothing selected (useGroupCreation.ts, resolveGroupGeometry).
EMPTY_GROUP_SIZE = BoxSize(width=400.0, height=300.0)
# Metadata keys naming the parameters a group draws down its left and right walls (SubflowNodeGroup).
LEFT_WALL_KEY = "left_parameters"
RIGHT_WALL_KEY = "right_parameters"
# Metadata keys for a group drawn collapsed, and for showing its connection handles while it is.
COLLAPSED_KEY = "collapsed"
SHOW_CONNECTIONS_COLLAPSED_KEY = "showConnectionsCollapsed"
# Labels of the rows the editor adds to the walls (GroupNode.tsx: renderAddParameter, renderAddIntegerButton).
ADD_PARAMETER_LABEL = "Add parameter"
ADD_INTEGER_LABEL = "Add Integer"
# Loop groups the editor gives an extra "add integer" row on the left wall (GroupNode.tsx, ITERATIVE_GROUP_TYPES).
ITERATIVE_GROUP_TYPES = frozenset({"ForLoopGroupNode", "ForEachGroupNode"})


def node_canvas_size(node: BaseNode) -> BoxSize:
    """The size `node` takes on the canvas.

    A collapsed group is its header and wall rows, as the editor draws it; an expanded group is
    `group_expanded_size`. A node that is not a group uses its measured size, else an estimate from its
    visible parameters.
    """
    if isinstance(node, BaseNodeGroup):
        if node.metadata.get(COLLAPSED_KEY) is True:
            return _collapsed_size(node)
        return group_expanded_size(node)
    return estimate_size(
        node.metadata.get("size"),
        [parameter.hide for parameter in node.parameters],
        NODE_CANVAS_MIN_WIDTH,
    )


def node_size_is_estimated(node: BaseNode) -> bool:
    """Whether `node_canvas_size(node)` is a guess rather than the size the editor drew or measured.

    A group with no stored size is sized around its members; any other node without a measured size
    is estimated from its visible parameters.
    """
    if isinstance(node, BaseNodeGroup):
        stored = group_size_from_metadata(node.metadata.get("expanded_dimensions"), node.metadata.get("size"))
        return stored is None
    return measured_size(node.metadata.get("size")) is None


def node_position(node: BaseNode) -> CanvasPoint | None:
    """The position stored on `node`, relative to its group when it has one; None when it has none."""
    return point_from_metadata(node.metadata.get("position"))


def node_absolute_position(node: BaseNode) -> CanvasPoint:
    """Where `node`'s top-left corner is on the canvas, adding up the positions of its enclosing groups.

    A missing position counts as the origin of whatever it is relative to.
    """
    x = 0.0
    y = 0.0
    current: BaseNode | None = node
    while current is not None:
        position = node_position(current)
        if position is not None:
            x += position.x
            y += position.y
        current = current.parent_group
    return CanvasPoint(x=x, y=y)


def group_insets(group: BaseNode) -> GroupInsets:
    """The space `group` leaves around its members: its padding and header, and room beside the walls it draws."""
    return group_insets_for_walls(group_walls(group))


def group_walls(group: BaseNode) -> GroupWalls:
    """The parameter rows down `group`'s left and right walls, as the editor draws them; none for a plain group.

    A wall lists the group's visible input and output parameters named in its metadata. The editor adds
    an "add parameter" row to each wall unless `hideaddparameter` is set, and an "add integer" row to a
    loop group's left wall.
    """
    left_labels = _wall_labels(group, LEFT_WALL_KEY)
    right_labels = _wall_labels(group, RIGHT_WALL_KEY)
    if not left_labels and not right_labels:
        return NO_WALLS
    if group.metadata.get("hideaddparameter") is not True:
        left_labels.append(ADD_PARAMETER_LABEL)
        right_labels.append(ADD_PARAMETER_LABEL)
    node_type = group.metadata.get("node_type") or type(group).__name__
    if node_type in ITERATIVE_GROUP_TYPES:
        left_labels.append(ADD_INTEGER_LABEL)
    return GroupWalls(left=_wall(left_labels), right=_wall(right_labels))


def group_wall_rows(group: BaseNode) -> int:
    """How many rows the taller of `group`'s parameter walls has; 0 for a plain group."""
    return group_walls(group).rows


def group_depth(node: BaseNode) -> int:
    """How many groups enclose `node`."""
    depth = 0
    current = node.parent_group
    while current is not None:
        depth += 1
        current = current.parent_group
    return depth


def group_color(node: BaseNode) -> str | None:
    """The color the editor draws a group in (`metadata["color"]`); None for other nodes or no color set."""
    if not isinstance(node, BaseNodeGroup):
        return None
    color = node.metadata.get("color")
    if not isinstance(color, str) or not color:
        return None
    return color


def _collapsed_size(group: BaseNodeGroup) -> BoxSize:
    # The editor counts every name on each wall here, not just the parameters it can draw.
    rows = max(_wall_name_count(group, LEFT_WALL_KEY), _wall_name_count(group, RIGHT_WALL_KEY))
    return collapsed_group_size(rows, shows_connections=group.metadata.get(SHOW_CONNECTIONS_COLLAPSED_KEY) is True)


def _wall_name_count(group: BaseNode, metadata_key: str) -> int:
    names = group.metadata.get(metadata_key)
    if not isinstance(names, list):
        return 0
    return len(names)


def _wall(labels: list[str]) -> GroupWall:
    if not labels:
        return GroupWall(rows=0, width=0.0)
    return GroupWall(rows=len(labels), width=group_wall_width(max(len(label) for label in labels)))


def _wall_labels(group: BaseNode, metadata_key: str) -> list[str]:
    """The labels of the parameter rows `group` draws on the wall named by `metadata_key`."""
    names = group.metadata.get(metadata_key)
    if not isinstance(names, list):
        return []
    labels: list[str] = []
    for name in names:
        if not isinstance(name, str):
            continue
        parameter = group.get_parameter_by_name(name)
        if parameter is None or parameter.hide:
            continue
        if not parameter.allowed_modes & {ParameterMode.INPUT, ParameterMode.OUTPUT}:
            continue
        labels.append(parameter.display_name or name)
    return labels


def group_expanded_size(group: BaseNodeGroup) -> BoxSize:
    """The size the editor draws `group` at when expanded, which its members are placed in.

    That is its stored size, else the box around its members; its parameters say nothing about its size.
    """
    stored = group_size_from_metadata(group.metadata.get("expanded_dimensions"), group.metadata.get("size"))
    if stored is not None:
        return stored
    member_boxes = []
    insets = group_insets(group)
    default_position = group_content_origin(insets)
    for member in group.nodes.values():
        position = node_position(member)
        if position is None:
            position = default_position
        size = node_canvas_size(member)
        member_boxes.append(
            PlacedBox(name=member.name, x=position.x, y=position.y, width=size.width, height=size.height)
        )
    fitted = fit_group_box(group.name, member_boxes, insets)
    if fitted is None:
        return EMPTY_GROUP_SIZE
    return BoxSize(width=fitted.width, height=fitted.height)
