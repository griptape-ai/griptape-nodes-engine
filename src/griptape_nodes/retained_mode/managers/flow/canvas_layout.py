"""Answer GetCanvasLayoutRequest: every node's box on the canvas, and the layout problems a person would see.

Reading the boxes touches nodes; finding problems and describing them is pure, so the `view_canvas`
agent tool and the request share both.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from griptape_nodes.exe_types.flow import ControlFlow
from griptape_nodes.exe_types.node_groups import BaseNodeGroup
from griptape_nodes.retained_mode.engine import EngineScoped
from griptape_nodes.retained_mode.events.flow_events import (
    CanvasLayoutBox,
    CanvasLayoutProblem,
    CanvasLayoutProblemKind,
    CanvasLayoutWall,
    GetCanvasLayoutRequest,
    GetCanvasLayoutResultFailure,
    GetCanvasLayoutResultSuccess,
)
from griptape_nodes.retained_mode.managers.flow.summary import walk_nodes
from griptape_nodes.retained_mode.managers.flow_layout import (
    RIGHT_WALL_SUFFIX,
    GroupWalls,
    PlacedBox,
    group_wall_boxes,
)
from griptape_nodes.retained_mode.managers.group_geometry import (
    group_color,
    group_walls,
    node_absolute_position,
    node_canvas_size,
    node_size_is_estimated,
)
from griptape_nodes.retained_mode.request_handlers import handles

if TYPE_CHECKING:
    from collections.abc import Sequence

    from griptape_nodes.exe_types.connections import Connections
    from griptape_nodes.exe_types.node_types import BaseNode
    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.events.base_events import ResultPayload
    from griptape_nodes.retained_mode.managers.event_manager import EventManager
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

# The node type name of the standard library's sticky note.
NOTE_NODE_TYPE = "Note"
# A member may sit this close past its group's edge before it counts as outside, so rounding in
# saved positions doesn't report a problem nobody can see.
OUTSIDE_GROUP_TOLERANCE = 1.0
# Problems spelled out in result_details; the rest are counted.
MAX_DESCRIBED_PROBLEMS = 10


@dataclass(frozen=True)
class CanvasWire:
    """A connection drawn between two boxes, by node name."""

    source: str
    target: str


@dataclass(frozen=True)
class CanvasScene:
    """What a flow's canvas shows: the node boxes and the wires between them."""

    flow_name: str
    boxes: list[CanvasLayoutBox]
    wires: list[CanvasWire]


class CanvasLayoutInspector(EngineScoped):
    """Report every node's canvas box in a flow and the layout problems among them."""

    def __init__(self, event_manager: EventManager, *, engine: Engine | None = None) -> None:
        super().__init__(engine)
        event_manager.register_request_handlers(self)

    @handles(GetCanvasLayoutRequest)
    def on_get_canvas_layout_request(self, request: GetCanvasLayoutRequest, workflow: WorkflowRuntime) -> ResultPayload:
        if request.flow_name is None:
            if not workflow.context.has_current_flow():
                details = "Attempted to check the canvas layout of the Flow in the Current Context. Failed because the Current Context was empty."
                return GetCanvasLayoutResultFailure(result_details=details)
            flow = workflow.context.get_current_flow()
        else:
            flow = workflow.objects.get_as_type(request.flow_name, ControlFlow)
            if flow is None:
                details = f"Attempted to check the canvas layout of Flow '{request.flow_name}'. Failed because no Flow with that name could be found."
                return GetCanvasLayoutResultFailure(result_details=details)

        scene = read_canvas_scene(flow, workflow.flows.connections)
        problems = find_layout_problems(scene.boxes)
        return GetCanvasLayoutResultSuccess(
            flow_name=flow.name,
            boxes=scene.boxes,
            problems=problems,
            result_details=describe_layout_check(flow.name, scene.boxes, problems),
        )


def read_canvas_scene(flow: ControlFlow, connections: Connections) -> CanvasScene:
    """Every node of `flow`, the members of its groups included, as canvas boxes, and the wires between them."""
    boxes: list[CanvasLayoutBox] = []
    names: set[str] = set()
    for node in walk_nodes(flow.nodes):
        if node.name in names:
            continue
        names.add(node.name)
        boxes.append(_canvas_box(node))

    wires: list[CanvasWire] = []
    seen: set[CanvasWire] = set()
    for connection in connections.connections.values():
        wire = CanvasWire(source=connection.source_node.name, target=connection.target_node.name)
        if wire.source not in names or wire.target not in names:
            continue
        if wire.source == wire.target or wire in seen:
            continue
        seen.add(wire)
        wires.append(wire)
    return CanvasScene(flow_name=flow.name, boxes=boxes, wires=wires)


def find_layout_problems(boxes: Sequence[CanvasLayoutBox]) -> list[CanvasLayoutProblem]:
    """Overlapping boxes at the same level, then members reaching past their group's box or covering its parameters."""
    by_name = {box.name: box for box in boxes}
    problems: list[CanvasLayoutProblem] = []

    siblings: dict[str | None, list[CanvasLayoutBox]] = {}
    for box in boxes:
        siblings.setdefault(box.group, []).append(box)
    for group_name, level in siblings.items():
        for index, first in enumerate(level):
            for second in level[index + 1 :]:
                if not placed_box(first).overlaps(placed_box(second)):
                    continue
                problems.append(_overlap_problem(first, second, group_name))

    for box in boxes:
        if box.group is None:
            continue
        group = by_name.get(box.group)
        if group is None:
            continue
        problems.extend(_member_problems(box, group))
    return problems


def _member_problems(member: CanvasLayoutBox, group: CanvasLayoutBox) -> list[CanvasLayoutProblem]:
    """A grouped node reaching past its group's box, and covering the group's own parameter rows."""
    problems: list[CanvasLayoutProblem] = []
    outside = _outside_group_problem(member, group)
    if outside is not None:
        problems.append(outside)
    covering = _covers_parameters_problem(member, group)
    if covering is not None:
        problems.append(covering)
    return problems


def describe_layout_check(
    flow_name: str, boxes: Sequence[CanvasLayoutBox], problems: Sequence[CanvasLayoutProblem]
) -> str:
    """The layout check in a few sentences: what was checked, then each problem."""
    group_count = sum(1 for box in boxes if box.is_group)
    checked = f"Checked the canvas layout of Flow '{flow_name}': {len(boxes)} Nodes, {group_count} of them groups."
    if not problems:
        return f"{checked} No problems found: nothing overlaps and every grouped Node is inside its group."
    lines = [f"{checked} Found {len(problems)} problem(s):"]
    lines.extend(problem_lines(problems, more_hint="see `problems`"))
    return "\n".join(lines)


def problem_lines(problems: Sequence[CanvasLayoutProblem], *, more_hint: str) -> list[str]:
    """One line per problem, at most `MAX_DESCRIBED_PROBLEMS`, then how many more and where to find them.

    A crowded canvas can have hundreds of overlaps, and every line stays in the chat's history.
    """
    lines = [f"- {problem.description}" for problem in problems[:MAX_DESCRIBED_PROBLEMS]]
    hidden_count = len(problems) - MAX_DESCRIBED_PROBLEMS
    if hidden_count > 0:
        lines.append(f"- ... and {hidden_count} more; {more_hint}.")
    return lines


def _canvas_box(node: BaseNode) -> CanvasLayoutBox:
    position = node_absolute_position(node)
    size = node_canvas_size(node)
    node_type = node.metadata.get("node_type", type(node).__name__)
    group_name = None
    if node.parent_group is not None:
        group_name = node.parent_group.name
    walls: list[CanvasLayoutWall] = []
    if isinstance(node, BaseNodeGroup):
        group_box = PlacedBox(name=node.name, x=position.x, y=position.y, width=size.width, height=size.height)
        walls = _canvas_walls(group_box, group_walls(node))
    return CanvasLayoutBox(
        name=node.name,
        type=node_type,
        x=position.x,
        y=position.y,
        width=size.width,
        height=size.height,
        group=group_name,
        is_group=isinstance(node, BaseNodeGroup),
        is_note=node_type == NOTE_NODE_TYPE,
        size_estimated=node_size_is_estimated(node),
        walls=walls,
        color=group_color(node),
    )


def _canvas_walls(group_box: PlacedBox, walls: GroupWalls) -> list[CanvasLayoutWall]:
    """The group's wall columns on the canvas, left wall first."""
    canvas_walls: list[CanvasLayoutWall] = []
    for box in group_wall_boxes(group_box, walls):
        side = "left"
        rows = walls.left.rows
        if box.name.endswith(RIGHT_WALL_SUFFIX):
            side = "right"
            rows = walls.right.rows
        canvas_walls.append(
            CanvasLayoutWall(side=side, x=box.x, y=box.y, width=box.width, height=box.height, rows=rows)
        )
    return canvas_walls


def placed_box(box: CanvasLayoutBox) -> PlacedBox:
    """The box as a `PlacedBox`, for overlap and containment tests."""
    return PlacedBox(name=box.name, x=box.x, y=box.y, width=box.width, height=box.height)


def _overlap_problem(first: CanvasLayoutBox, second: CanvasLayoutBox, group_name: str | None) -> CanvasLayoutProblem:
    where = "at the top level"
    if group_name is not None:
        where = f"inside group '{group_name}'"
    return CanvasLayoutProblem(
        kind=CanvasLayoutProblemKind.OVERLAP,
        node_names=[first.name, second.name],
        group=group_name,
        description=f"{_describe_box(first)} and {_describe_box(second)} overlap {where}.",
    )


def _describe_box(box: CanvasLayoutBox) -> str:
    """The box's name, saying when it is a group or a note, so the reader knows what to move."""
    if box.is_group:
        return f"group '{box.name}'"
    if box.is_note:
        return f"note '{box.name}'"
    return f"'{box.name}'"


def _outside_group_problem(member: CanvasLayoutBox, group: CanvasLayoutBox) -> CanvasLayoutProblem | None:
    # A group with no stored size is sized around its members, but its box is placed at the group's own
    # position, not where the fit put it, so its edges say nothing about whether a member sticks out.
    if group.size_estimated:
        return None
    overflow = {
        "left": group.x - member.x,
        "top": group.y - member.y,
        "right": (member.x + member.width) - (group.x + group.width),
        "bottom": (member.y + member.height) - (group.y + group.height),
    }
    sides = [
        f"{round(distance)} px past the group's {side} edge"
        for side, distance in overflow.items()
        if distance > OUTSIDE_GROUP_TOLERANCE
    ]
    if not sides:
        return None
    return CanvasLayoutProblem(
        kind=CanvasLayoutProblemKind.OUTSIDE_GROUP,
        node_names=[member.name],
        group=group.name,
        description=f"'{member.name}' is in group '{group.name}' but reaches {', '.join(sides)}.",
    )


def _covers_parameters_problem(member: CanvasLayoutBox, group: CanvasLayoutBox) -> CanvasLayoutProblem | None:
    member_box = placed_box(member)
    covered = [wall for wall in group.walls if _wall_box(wall).overlaps(member_box)]
    if not covered:
        return None
    wall = covered[0]
    beside = "right of"
    if wall.side == "right":
        beside = "left of"
    return CanvasLayoutProblem(
        kind=CanvasLayoutProblemKind.COVERS_GROUP_PARAMETERS,
        node_names=[member.name],
        group=group.name,
        description=(
            f"'{member.name}' covers the parameters group '{group.name}' shows down its {wall.side} wall; "
            f"it belongs {beside} them."
        ),
    )


def _wall_box(wall: CanvasLayoutWall) -> PlacedBox:
    return PlacedBox(name=f"{wall.side} wall", x=wall.x, y=wall.y, width=wall.width, height=wall.height)
