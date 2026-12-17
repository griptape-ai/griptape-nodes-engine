"""GetCanvasLayoutRequest reports every node's canvas box and the layout problems among them."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from griptape_nodes.exe_types.node_groups import BaseNodeGroup
from griptape_nodes.exe_types.node_types import ControlNode
from griptape_nodes.node_library.library_registry import LibraryMetadata, LibraryRegistry, LibrarySchema, NodeMetadata
from griptape_nodes.retained_mode.events.connection_events import (
    CreateConnectionRequest,
    CreateConnectionResultSuccess,
)
from griptape_nodes.retained_mode.events.flow_events import (
    CanvasLayoutBox,
    CanvasLayoutProblemKind,
    CreateFlowRequest,
    CreateFlowResultSuccess,
    GetCanvasLayoutRequest,
    GetCanvasLayoutResultFailure,
    GetCanvasLayoutResultSuccess,
)
from griptape_nodes.retained_mode.events.node_events import (
    AddNodesToNodeGroupRequest,
    AddNodesToNodeGroupResultSuccess,
    CreateNodeRequest,
    CreateNodeResultSuccess,
)
from griptape_nodes.retained_mode.events.object_events import ClearAllObjectStateRequest
from griptape_nodes.retained_mode.managers.flow.canvas_layout import (
    CanvasWire,
    _canvas_walls,
    find_layout_problems,
    read_canvas_scene,
)
from griptape_nodes.retained_mode.managers.flow_layout import (
    GroupWall,
    GroupWalls,
    PlacedBox,
    group_insets_for_walls,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from griptape_nodes.retained_mode.engine import Engine

_LIBRARY_NAME = "Canvas Layout Library"
_SIZE = {"width": 300, "height": 200}


class _Box(ControlNode):
    def process(self) -> None:
        pass


class _Frame(BaseNodeGroup):
    def process(self) -> None:
        pass


@pytest.fixture
def layout_flow(engine: Engine) -> Iterator[None]:
    """Nodes "a" at (0, 0) and "b" at (500, 0), 300x200 each, in a fresh flow named "main"."""
    engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
    LibraryRegistry._clear()
    schema = LibrarySchema(
        name=_LIBRARY_NAME,
        library_schema_version=LibrarySchema.LATEST_SCHEMA_VERSION,
        metadata=LibraryMetadata(
            author="test", description="test", library_version="0.1.0", engine_version="0.0.0", tags=[]
        ),
        categories=[],
        nodes=[],
    )
    library = LibraryRegistry.generate_new_library(schema)
    library.register_new_node_type(_Box, NodeMetadata(category="test", description="d", display_name="Box"))
    library.register_new_node_type(_Frame, NodeMetadata(category="test", description="d", display_name="Frame"))
    engine.context_manager.push_workflow(workflow_name="canvas_layout_wf")
    flow = engine.handle_request(CreateFlowRequest(parent_flow_name=None, flow_name="main"))
    assert isinstance(flow, CreateFlowResultSuccess), flow
    for name, x in (("a", 0), ("b", 500)):
        _create(engine, name, x, 0)
    try:
        yield
    finally:
        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
        LibraryRegistry._clear()


def _create(engine: Engine, name: str, x: float, y: float) -> None:
    created = engine.handle_request(
        CreateNodeRequest(
            node_type="_Box", node_name=name, metadata={"position": {"x": x, "y": y}, "size": dict(_SIZE)}
        )
    )
    assert isinstance(created, CreateNodeResultSuccess), created


def _group(engine: Engine, name: str, members: list[str]) -> BaseNodeGroup:
    created = engine.handle_request(CreateNodeRequest(node_type="_Frame", node_name=name))
    assert isinstance(created, CreateNodeResultSuccess), created
    added = engine.handle_request(AddNodesToNodeGroupRequest(node_names=members, node_group_name=name))
    assert isinstance(added, AddNodesToNodeGroupResultSuccess), added
    group = engine.object_manager.attempt_get_object_by_name_as_type(name, BaseNodeGroup)
    assert group is not None
    return group


def _check(engine: Engine) -> GetCanvasLayoutResultSuccess:
    result = engine.handle_request(GetCanvasLayoutRequest())
    assert isinstance(result, GetCanvasLayoutResultSuccess), result
    return result


def _set_position(engine: Engine, name: str, x: float, y: float) -> None:
    node = engine.object_manager.attempt_get_object_by_name_as_type(name, ControlNode)
    assert node is not None
    node.metadata["position"] = {"x": x, "y": y}


@pytest.mark.usefixtures("layout_flow")
class TestGetCanvasLayout:
    def test_clean_layout_reports_no_problems(self, engine: Engine) -> None:
        _group(engine, "frame", ["b"])

        result = _check(engine)

        assert result.problems == []
        assert "No problems found" in str(result.result_details)
        assert [box.name for box in result.boxes] == ["a", "frame", "b"]

    def test_grouped_boxes_are_in_canvas_coordinates(self, engine: Engine) -> None:
        group = _group(engine, "frame", ["b"])
        relative = group.nodes["b"].metadata["position"]

        boxes = {box.name: box for box in _check(engine).boxes}

        frame = boxes["frame"]
        member = boxes["b"]
        assert member.group == "frame"
        assert frame.is_group is True
        assert (member.x, member.y) == (frame.x + relative["x"], frame.y + relative["y"])
        assert (member.x, member.y) == (500, 0)
        assert (member.width, member.height) == (300, 200)
        assert member.size_estimated is False

    def test_overlapping_top_level_nodes_are_reported(self, engine: Engine) -> None:
        _set_position(engine, "b", 100, 50)

        result = _check(engine)

        assert [(problem.kind, problem.node_names, problem.group) for problem in result.problems] == [
            (CanvasLayoutProblemKind.OVERLAP, ["a", "b"], None)
        ]
        assert "'a' and 'b' overlap at the top level" in str(result.result_details)

    def test_member_outside_its_group_is_reported(self, engine: Engine) -> None:
        group = _group(engine, "frame", ["b"])
        relative = group.nodes["b"].metadata["position"]
        # 1000 px to the right of where it fitted: 950 px past the edge, beyond the 50 px padding.
        _set_position(engine, "b", relative["x"] + 1000, relative["y"])

        result = _check(engine)

        outside = [problem for problem in result.problems if problem.kind == CanvasLayoutProblemKind.OUTSIDE_GROUP]
        assert [(problem.node_names, problem.group) for problem in outside] == [(["b"], "frame")]
        assert "950 px past the group's right edge" in outside[0].description

    def test_members_overlapping_inside_a_group_are_reported(self, engine: Engine) -> None:
        group = _group(engine, "frame", ["a", "b"])
        a_position = group.nodes["a"].metadata["position"]
        _set_position(engine, "b", a_position["x"] + 10, a_position["y"] + 10)

        result = _check(engine)

        overlaps = [problem for problem in result.problems if problem.kind == CanvasLayoutProblemKind.OVERLAP]
        assert [(problem.node_names, problem.group) for problem in overlaps] == [(["a", "b"], "frame")]

    def test_unknown_flow_fails_naming_it(self, engine: Engine) -> None:
        result = engine.handle_request(GetCanvasLayoutRequest(flow_name="nope"))

        assert isinstance(result, GetCanvasLayoutResultFailure)
        assert "'nope'" in str(result.result_details)

    def test_scene_has_one_wire_per_connected_pair(self, engine: Engine) -> None:
        for _ in range(2):
            connected = engine.handle_request(
                CreateConnectionRequest(
                    source_node_name="a",
                    source_parameter_name="exec_out",
                    target_node_name="b",
                    target_parameter_name="exec_in",
                )
            )
            assert isinstance(connected, CreateConnectionResultSuccess), connected
        workflow = engine.current_workflow()
        flow = workflow.context.get_current_flow()

        scene = read_canvas_scene(flow, workflow.flows.connections)

        assert scene.wires == [CanvasWire(source="a", target="b")]


def _box(  # noqa: PLR0913 - one keyword per box property
    name: str,
    x: float,
    y: float,
    *,
    width: float = 300,
    height: float = 200,
    group: str | None = None,
    is_group: bool = False,
    is_note: bool = False,
    walls: GroupWalls | None = None,
) -> CanvasLayoutBox:
    canvas_walls = []
    if walls is not None:
        canvas_walls = _canvas_walls(PlacedBox(name=name, x=x, y=y, width=width, height=height), walls)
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
        walls=canvas_walls,
    )


def _overlaps(boxes: list[CanvasLayoutBox]) -> list[str]:
    return [
        problem.description
        for problem in find_layout_problems(boxes)
        if problem.kind == CanvasLayoutProblemKind.OVERLAP
    ]


class TestFindLayoutProblems:
    """Groups and notes are boxes like any other: covering a neighbour is a problem, holding a member is not."""

    def test_two_groups_overlapping_are_reported(self) -> None:
        boxes = [
            _box("Inputs", 0, 0, width=800, height=600, is_group=True),
            _box("Outputs", 600, 100, width=800, height=600, is_group=True),
        ]

        assert _overlaps(boxes) == ["group 'Inputs' and group 'Outputs' overlap at the top level."]

    def test_group_overlapping_a_top_level_node_is_reported(self) -> None:
        boxes = [_box("Inputs", 0, 0, width=800, height=600, is_group=True), _box("Save", 700, 500)]

        assert _overlaps(boxes) == ["group 'Inputs' and 'Save' overlap at the top level."]

    def test_note_overlapping_a_node_is_reported(self) -> None:
        boxes = [_box("Gen", 0, 0), _box("Note_1", 100, 100, is_note=True)]

        assert _overlaps(boxes) == ["'Gen' and note 'Note_1' overlap at the top level."]

    def test_top_level_note_drawn_over_a_grouped_node_is_reported_against_the_group(self) -> None:
        boxes = [
            _box("Inputs", 0, 0, width=800, height=600, is_group=True),
            _box("Gen", 50, 94, group="Inputs"),
            _box("Note_1", 60, 100, is_note=True),
        ]

        assert _overlaps(boxes) == ["group 'Inputs' and note 'Note_1' overlap at the top level."]

    def test_a_group_holding_its_members_is_not_a_problem(self) -> None:
        boxes = [
            _box("Inputs", 0, 0, width=800, height=600, is_group=True),
            _box("Gen", 50, 94, group="Inputs"),
            _box("Note_1", 400, 94, is_note=True, group="Inputs"),
        ]

        assert find_layout_problems(boxes) == []


_WALLS = GroupWalls(left=GroupWall(rows=4, width=150.0), right=GroupWall(rows=2, width=100.0))


class TestGroupParameterRows:
    """A subflow or loop group draws its own parameters down its walls; a member there covers them."""

    def test_member_at_the_plain_content_origin_covers_the_left_wall(self) -> None:
        boxes = [
            _box("Loop", 0, 0, width=1200, height=600, is_group=True, walls=_WALLS),
            _box("Writer", 50, 94, group="Loop"),
        ]

        problems = find_layout_problems(boxes)

        assert [problem.kind for problem in problems] == [CanvasLayoutProblemKind.COVERS_GROUP_PARAMETERS]
        assert problems[0].node_names == ["Writer"]
        assert "'Loop'" in problems[0].description
        assert "left wall" in problems[0].description
        assert "right of them" in problems[0].description

    def test_member_over_the_right_wall_is_told_to_move_left(self) -> None:
        boxes = [
            _box("Loop", 0, 0, width=1200, height=600, is_group=True, walls=_WALLS),
            _box("Saver", 900, 94, group="Loop"),
        ]

        problems = find_layout_problems(boxes)

        assert [problem.kind for problem in problems] == [CanvasLayoutProblemKind.COVERS_GROUP_PARAMETERS]
        assert "right wall" in problems[0].description
        assert "left of them" in problems[0].description

    def test_member_beside_the_walls_is_fine(self) -> None:
        insets = group_insets_for_walls(_WALLS)
        boxes = [
            _box("Loop", 0, 0, width=1200, height=800, is_group=True, walls=_WALLS),
            _box("Writer", insets.left, insets.top, group="Loop"),
        ]

        assert find_layout_problems(boxes) == []

    def test_group_without_rows_has_no_parameter_area(self) -> None:
        boxes = [
            _box("Plain", 0, 0, width=800, height=600, is_group=True),
            _box("Writer", 50, 94, group="Plain"),
        ]

        assert find_layout_problems(boxes) == []
