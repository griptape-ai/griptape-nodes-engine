"""Where a node sits on the canvas and how big it is, read from its metadata.

A grouped node's `metadata["position"]` is relative to its group's top-left corner, the way the
editor stores it, so a node's canvas position is its own position plus every enclosing group's.
The math lives in `flow_layout`; this module only reads nodes.
"""

from __future__ import annotations

from griptape_nodes.exe_types.elements.parameter_types import ParameterMode
from griptape_nodes.exe_types.node_groups.base_node_group import BaseNodeGroup
from griptape_nodes.exe_types.node_types import NODE_DEFAULT_SIZE, BaseNode
from griptape_nodes.retained_mode.managers.flow_layout import (
    BoxSize,
    CanvasPoint,
    GroupInsets,
    PlacedBox,
    estimate_size,
    fit_group_box,
    group_content_origin,
    group_insets_for_wall_rows,
    group_size_from_metadata,
    point_from_metadata,
)

# The editor's box for a group made with nothing selected (useGroupCreation.ts, resolveGroupGeometry).
EMPTY_GROUP_SIZE = BoxSize(width=400.0, height=300.0)
# Metadata keys naming the parameters a group draws down its left and right walls (SubflowNodeGroup).
LEFT_WALL_KEY = "left_parameters"
RIGHT_WALL_KEY = "right_parameters"
# Loop groups the editor gives an extra "add integer" row on the left wall (GroupNode.tsx, ITERATIVE_GROUP_TYPES).
ITERATIVE_GROUP_TYPES = frozenset({"ForLoopGroupNode", "ForEachGroupNode"})


def node_canvas_size(node: BaseNode) -> BoxSize:
    """The size `node` takes on the canvas.

    A group uses the size the editor draws it at. A group without one is as big as the box around its
    members; its parameters say nothing about its size. Any other node uses its measured size, else an
    estimate from its visible parameters.
    """
    if isinstance(node, BaseNodeGroup):
        return _group_canvas_size(node)
    return estimate_size(
        node.metadata.get("size"),
        [parameter.hide for parameter in node.parameters],
        NODE_DEFAULT_SIZE["width"],
    )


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
    """The space `group` leaves around its members: its padding and header, and room for the parameters it draws."""
    return group_insets_for_wall_rows(group_wall_rows(group))


def group_wall_rows(group: BaseNode) -> int:
    """How many rows the taller of `group`'s parameter walls has, as the editor draws them; 0 for a plain group.

    A wall lists the group's visible input and output parameters named in its metadata. The editor adds
    an "add parameter" row to each wall unless `hideaddparameter` is set, and an "add integer" row to a
    loop group's left wall.
    """
    left = _wall_parameter_count(group, LEFT_WALL_KEY)
    right = _wall_parameter_count(group, RIGHT_WALL_KEY)
    if left == 0 and right == 0:
        return 0
    if group.metadata.get("hideaddparameter") is not True:
        left += 1
        right += 1
    node_type = group.metadata.get("node_type") or type(group).__name__
    if node_type in ITERATIVE_GROUP_TYPES:
        left += 1
    return max(left, right)


def group_depth(node: BaseNode) -> int:
    """How many groups enclose `node`."""
    depth = 0
    current = node.parent_group
    while current is not None:
        depth += 1
        current = current.parent_group
    return depth


def _wall_parameter_count(group: BaseNode, metadata_key: str) -> int:
    names = group.metadata.get(metadata_key)
    if not isinstance(names, list):
        return 0
    count = 0
    for name in names:
        if not isinstance(name, str):
            continue
        parameter = group.get_parameter_by_name(name)
        if parameter is None or parameter.hide:
            continue
        if not parameter.allowed_modes & {ParameterMode.INPUT, ParameterMode.OUTPUT}:
            continue
        count += 1
    return count


def _group_canvas_size(group: BaseNodeGroup) -> BoxSize:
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
