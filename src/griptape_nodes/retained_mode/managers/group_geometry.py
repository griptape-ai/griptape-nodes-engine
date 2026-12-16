"""Where a node sits on the canvas and how big it is, read from its metadata.

A grouped node's `metadata["position"]` is relative to its group's top-left corner, the way the
editor stores it, so a node's canvas position is its own position plus every enclosing group's.
The math lives in `flow_layout`; this module only reads nodes.
"""

from __future__ import annotations

from griptape_nodes.exe_types.node_groups.base_node_group import BaseNodeGroup
from griptape_nodes.exe_types.node_types import NODE_DEFAULT_SIZE, BaseNode
from griptape_nodes.retained_mode.managers.flow_layout import (
    BoxSize,
    CanvasPoint,
    PlacedBox,
    estimate_size,
    fit_group_box,
    group_content_origin,
    group_size_from_metadata,
    point_from_metadata,
)

# The editor's box for a group made with nothing selected (useGroupCreation.ts, resolveGroupGeometry).
EMPTY_GROUP_SIZE = BoxSize(width=400.0, height=300.0)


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


def group_depth(node: BaseNode) -> int:
    """How many groups enclose `node`."""
    depth = 0
    current = node.parent_group
    while current is not None:
        depth += 1
        current = current.parent_group
    return depth


def _group_canvas_size(group: BaseNodeGroup) -> BoxSize:
    stored = group_size_from_metadata(group.metadata.get("expanded_dimensions"), group.metadata.get("size"))
    if stored is not None:
        return stored
    member_boxes = []
    default_position = group_content_origin()
    for member in group.nodes.values():
        position = node_position(member)
        if position is None:
            position = default_position
        size = node_canvas_size(member)
        member_boxes.append(
            PlacedBox(name=member.name, x=position.x, y=position.y, width=size.width, height=size.height)
        )
    fitted = fit_group_box(group.name, member_boxes)
    if fitted is None:
        return EMPTY_GROUP_SIZE
    return BoxSize(width=fitted.width, height=fitted.height)
