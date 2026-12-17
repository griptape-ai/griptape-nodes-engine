"""The engine sizes a group around its nodes and keeps their positions relative to it.

Runs real requests against a real engine. Group members store `metadata["position"]` relative to the
group's top-left corner, the way the editor reads them, so every check here is in those terms.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from griptape_nodes.exe_types.node_groups.base_node_group import BaseNodeGroup
from griptape_nodes.exe_types.node_groups.subflow_node_group import SubflowNodeGroup
from griptape_nodes.exe_types.node_types import DataNode
from griptape_nodes.node_library.library_registry import LibraryRegistry
from griptape_nodes.retained_mode.events.node_events import (
    AddNodesToNodeGroupRequest,
    AddNodesToNodeGroupResultSuccess,
    CreateNodeRequest,
    CreateNodeResultSuccess,
    RemoveNodeFromNodeGroupRequest,
    RemoveNodeFromNodeGroupResultSuccess,
    SetNodeMetadataResultSuccess,
)
from griptape_nodes.retained_mode.managers.flow_layout import (
    DEFAULT_GROUP_INSETS,
    GROUP_HEADER_HEIGHT,
    GROUP_MEMBER_GAP,
    GROUP_PADDING_X,
    GROUP_PADDING_Y,
    GROUP_WALL_BOTTOM,
    GROUP_WALL_GAP,
    GROUP_WALL_INSET,
    NODE_CANVAS_MIN_WIDTH,
    BoxSize,
    group_wall_area_height,
    group_wall_width,
)
from griptape_nodes.retained_mode.managers.group_geometry import (
    EMPTY_GROUP_SIZE,
    group_insets,
    group_wall_rows,
    group_walls,
    node_canvas_size,
)
from tests.unit.retained_mode.managers.test_workflow_save_load_roundtrip import (
    _fresh_flow,
    _reload_from_disk,
    _save_flow_to_disk,
)

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from griptape_nodes.exe_types.node_types import BaseNode
    from griptape_nodes.retained_mode.engine import Engine

NODE_WIDTH = 400.0
NODE_HEIGHT = 200.0
INSIDE = {"x": GROUP_PADDING_X, "y": GROUP_PADDING_Y + GROUP_HEADER_HEIGHT}


@pytest.fixture(autouse=True)
def _clear_library_registry_state() -> Generator[None, None, None]:
    """The fixture library registered per test lives in the process-global LibraryRegistry; keep it from leaking."""
    LibraryRegistry._clear()
    yield
    LibraryRegistry._clear()


class _Scene:
    """A flow in a real engine with the round-trip fixture library registered."""

    def __init__(self, engine: Engine, tmp_path: Path) -> None:
        self.engine = engine
        self.tmp_path = tmp_path
        self.flow_name, self.library_name = _fresh_flow(engine, "group_geometry_workflow", tmp_path)

    def node(self, name: str, x: float | None = None, y: float | None = None, **request: Any) -> str:
        metadata: dict[str, Any] = {"size": {"width": NODE_WIDTH, "height": NODE_HEIGHT}}
        if x is not None and y is not None:
            metadata["position"] = {"x": x, "y": y}
        return self._create("RoundTripNode", name, metadata, **request)

    def group(self, name: str, metadata: dict[str, Any] | None = None, **request: Any) -> str:
        return self._create("RoundTripGroupNode", name, metadata, **request)

    def add(self, group_name: str, *names: str) -> AddNodesToNodeGroupResultSuccess:
        result = self.engine.handle_request(
            AddNodesToNodeGroupRequest(node_names=list(names), node_group_name=group_name)
        )
        assert isinstance(result, AddNodesToNodeGroupResultSuccess), result.result_details
        return result

    def get(self, name: str) -> BaseNode:
        return self.engine.node_manager.get_node_by_name(name)

    def position(self, name: str) -> dict[str, float]:
        return self.get(name).metadata["position"]

    def size(self, name: str) -> dict[str, float]:
        return self.get(name).metadata["size"]

    def _create(self, node_type: str, name: str, metadata: dict[str, Any] | None, **request: Any) -> str:
        result = self.engine.handle_request(
            CreateNodeRequest(
                node_type=node_type,
                specific_library_name=self.library_name,
                node_name=name,
                override_parent_flow_name=self.flow_name,
                metadata=metadata,
                **request,
            )
        )
        assert isinstance(result, CreateNodeResultSuccess), result.result_details
        return result.node_name


@pytest.fixture
def scene(engine: Engine, tmp_path: Path) -> _Scene:
    """A fresh flow with the fixture library registered."""
    return _Scene(engine, tmp_path)


def _record_broadcasts(monkeypatch: pytest.MonkeyPatch, engine: Engine) -> list[Any]:
    """Every result the engine broadcasts, in order."""
    broadcast: list[Any] = []
    original = engine.event_manager.put_event

    def recording(event: Any) -> None:
        broadcast.append(event.wrapped_event.result)
        original(event)

    monkeypatch.setattr(engine.event_manager, "put_event", recording)
    return broadcast


class TestCreateGroupWithNodes:
    def test_group_surrounds_its_nodes_and_their_positions_become_relative(self, scene: _Scene) -> None:
        scene.node("A", 100.0, 200.0)
        scene.node("B", 700.0, 250.0)

        scene.group("G", node_names_to_add=["A", "B"])

        # Members span x 100..1100 and y 200..450, plus padding and the header.
        assert scene.position("G") == {"x": 50.0, "y": 200.0 - GROUP_PADDING_Y - GROUP_HEADER_HEIGHT}
        expected_size = {
            "width": 1000.0 + 2 * GROUP_PADDING_X,
            "height": 250.0 + 2 * GROUP_PADDING_Y + GROUP_HEADER_HEIGHT,
        }
        assert scene.size("G") == expected_size
        assert scene.get("G").metadata["expanded_dimensions"] == expected_size
        assert scene.position("A") == INSIDE
        assert scene.position("B") == {"x": INSIDE["x"] + 600.0, "y": INSIDE["y"] + 50.0}

    def test_group_created_with_its_own_size_is_left_as_drawn(self, scene: _Scene) -> None:
        # The editor and saved workflows create a group with its size; they place the members themselves.
        scene.node("A", 50.0, 94.0)
        drawn = {"position": {"x": 3000.0, "y": 3000.0}, "size": {"width": 500.0, "height": 400.0}}

        scene.group("G", drawn, node_names_to_add=["A"])

        assert scene.position("G") == drawn["position"]
        assert scene.size("G") == drawn["size"]
        assert scene.position("A") == {"x": 50.0, "y": 94.0}

    def test_editor_hears_the_group_box_then_the_add(self, scene: _Scene, monkeypatch: pytest.MonkeyPatch) -> None:
        scene.node("A", 100.0, 200.0)
        broadcast = _record_broadcasts(monkeypatch, scene.engine)

        scene.group("G", node_names_to_add=["A"])

        adds = [result for result in broadcast if isinstance(result, AddNodesToNodeGroupResultSuccess)]
        assert [(add.node_group_name, add.node_names_added) for add in adds] == [("G", ["A"])]
        metadata_writes = [result for result in broadcast if isinstance(result, SetNodeMetadataResultSuccess)]
        # Only the group's box is broadcast; the member's relative position is stored quietly.
        assert len(metadata_writes) == 1
        assert broadcast.index(metadata_writes[0]) < broadcast.index(adds[0])

    def test_relative_positions_survive_save_and_reload(self, scene: _Scene) -> None:
        scene.node("A", 100.0, 200.0)
        scene.node("B", 700.0, 250.0)
        scene.group("G", node_names_to_add=["A", "B"])
        before = {name: (scene.position(name), scene.size(name)) for name in ("G", "A", "B")}

        file_path = _save_flow_to_disk(scene.engine, scene.flow_name, scene.tmp_path, "group_geometry")
        _reload_from_disk(scene.engine, file_path)

        group = scene.get("G")
        assert isinstance(group, BaseNodeGroup)
        assert set(group.nodes) == {"A", "B"}
        assert {name: (scene.position(name), scene.size(name)) for name in ("G", "A", "B")} == before


class TestAddNodesToGroup:
    def test_sized_group_grows_but_never_shrinks(self, scene: _Scene) -> None:
        # Created with its size and a member, as the editor does, so it is not empty when nodes join.
        scene.node("Seed", 100.0, 100.0)
        scene.group(
            "G",
            {"position": {"x": 0.0, "y": 0.0}, "size": {"width": 2000.0, "height": 2000.0}},
            node_names_to_add=["Seed"],
        )
        scene.node("Inside", 100.0, 300.0)
        scene.node("Outside", 2500.0, 300.0)

        scene.add("G", "Inside")

        assert scene.position("G") == {"x": 0.0, "y": 0.0}
        assert scene.size("G") == {"width": 2000.0, "height": 2000.0}
        assert scene.position("Inside") == {"x": 100.0, "y": 300.0}

        scene.add("G", "Outside")

        assert scene.position("G") == {"x": 0.0, "y": 0.0}
        assert scene.size("G") == {"width": 2500.0 + NODE_WIDTH + GROUP_PADDING_X, "height": 2000.0}
        assert scene.position("Outside") == {"x": 2500.0, "y": 300.0}

    def test_empty_sized_group_is_fitted_to_its_first_nodes(self, scene: _Scene) -> None:
        # An agent made the group empty with a size, the turn-end layout moved it far away, then nodes joined.
        scene.group("G", {"position": {"x": 5000.0, "y": -3000.0}, "size": {"width": 400.0, "height": 300.0}})
        scene.node("A", 100.0, 200.0)

        scene.add("G", "A")

        assert scene.position("G") == {"x": 50.0, "y": 200.0 - GROUP_PADDING_Y - GROUP_HEADER_HEIGHT}
        assert scene.size("G") == {
            "width": NODE_WIDTH + 2 * GROUP_PADDING_X,
            "height": NODE_HEIGHT + 2 * GROUP_PADDING_Y + GROUP_HEADER_HEIGHT,
        }
        assert scene.position("A") == INSIDE

    def test_member_above_the_group_moves_the_box_and_keeps_others_in_place(self, scene: _Scene) -> None:
        scene.node("Old", 200.0, 300.0)
        scene.group(
            "G",
            {"position": {"x": 0.0, "y": 0.0}, "size": {"width": 1000.0, "height": 1000.0}},
            node_names_to_add=["Old"],
        )
        scene.node("High", 200.0, -500.0)

        scene.add("G", "High")

        new_top = -500.0 - GROUP_PADDING_Y - GROUP_HEADER_HEIGHT
        assert scene.position("G") == {"x": 0.0, "y": new_top}
        # Same canvas position as before, measured from the group's new top.
        assert scene.position("Old") == {"x": 200.0, "y": 300.0 - new_top}
        assert scene.position("High") == INSIDE | {"x": 200.0}

    def test_nested_group_growth_grows_the_outer_group(self, scene: _Scene) -> None:
        scene.node("Seed", INSIDE["x"], INSIDE["y"])
        scene.group(
            "Inner",
            {"position": {"x": 100.0, "y": 100.0}, "size": {"width": 600.0, "height": 500.0}},
            node_names_to_add=["Seed"],
        )
        scene.group(
            "Outer",
            {"position": {"x": 0.0, "y": 0.0}, "size": {"width": 1000.0, "height": 1000.0}},
            node_names_to_add=["Inner"],
        )
        assert scene.position("Inner") == {"x": 100.0, "y": 100.0}
        scene.node("Far", 1500.0, 200.0)

        scene.add("Inner", "Far")

        # Inner reaches from canvas x 100 to Far's right edge plus padding, and Outer grows to hold it.
        inner_right = 1500.0 + NODE_WIDTH + GROUP_PADDING_X
        assert scene.size("Inner")["width"] == inner_right - 100.0
        assert scene.position("Far") == {"x": 1400.0, "y": 100.0}
        assert scene.size("Outer")["width"] == inner_right + GROUP_PADDING_X
        assert scene.position("Outer") == {"x": 0.0, "y": 0.0}

    def test_reconfirming_members_changes_nothing(self, scene: _Scene) -> None:
        scene.node("A", 100.0, 200.0)
        scene.group("G", node_names_to_add=["A"])
        size_before = scene.size("G")
        scene.get("A").metadata["position"] = {"x": 5000.0, "y": 5000.0}

        # The editor re-sends every member after creating a group or loading a workflow.
        scene.add("G", "A")

        assert scene.position("A") == {"x": 5000.0, "y": 5000.0}
        assert scene.size("G") == size_before

    def test_subflow_group_members_are_fitted_from_their_own_flow(self, scene: _Scene) -> None:
        group = _SubflowGroup("Loop")
        _place_in_flow(scene, group)
        scene.node("A", 300.0, 400.0)

        scene.add("Loop", "A")

        assert scene.engine.current_workflow().nodes.name_to_parent_flow_name["A"] != scene.flow_name
        # A subflow group draws its own parameters down its walls, so its members start beside them.
        insets = group_insets(group)
        assert insets.left > GROUP_PADDING_X
        assert insets.top == GROUP_PADDING_Y + GROUP_HEADER_HEIGHT
        assert scene.position("Loop") == {"x": 300.0 - insets.left, "y": 400.0 - insets.top}
        assert scene.position("A") == {"x": insets.left, "y": insets.top}


class TestCreateNodeInGroup:
    def test_node_without_a_position_goes_below_the_members(self, scene: _Scene) -> None:
        scene.node("A", 100.0, 200.0)
        scene.group("G", node_names_to_add=["A"])
        height_before = scene.size("G")["height"]

        scene.node("Later", parent_group_name="G")

        below = INSIDE["y"] + NODE_HEIGHT + GROUP_MEMBER_GAP
        assert scene.position("Later") == {"x": INSIDE["x"], "y": below}
        assert scene.size("G")["height"] == height_before + NODE_HEIGHT + GROUP_MEMBER_GAP


class TestRemoveNodesFromGroup:
    def test_removed_node_stays_where_it_was_and_the_group_keeps_its_box(self, scene: _Scene) -> None:
        scene.node("A", 1050.0, 1100.0)
        scene.node("B", 1600.0, 1100.0)
        scene.group("G", node_names_to_add=["A", "B"])
        group_box = (scene.position("G"), scene.size("G"))

        result = scene.engine.handle_request(RemoveNodeFromNodeGroupRequest(node_names=["B"], node_group_name="G"))

        assert isinstance(result, RemoveNodeFromNodeGroupResultSuccess), result.result_details
        assert scene.get("B").parent_group is None
        assert scene.position("B") == {"x": 1600.0, "y": 1100.0}
        assert (scene.position("G"), scene.size("G")) == group_box


class _SubflowGroup(SubflowNodeGroup):
    """A subflow group with nothing to run; its members move into its own subflow."""

    async def aprocess(self) -> None:
        return


def _place_in_flow(scene: _Scene, node: BaseNode) -> None:
    """Put a node made outside the library registry into the scene's flow."""
    engine = scene.engine
    workflow = engine.current_workflow()
    engine.flow_manager.get_flow_by_name_in(workflow, scene.flow_name).add_node(node)
    engine.object_manager.add_object_by_name_in(workflow, node.name, node)
    workflow.nodes.name_to_parent_flow_name[node.name] = scene.flow_name


class _Plain(DataNode):
    def process(self) -> None:
        return None


class _PlainGroup(BaseNodeGroup):
    def process(self) -> None:
        return None


class TestGroupCanvasSize:
    """A group's box for layout is its drawn size, else the box around its members; never its parameters."""

    def test_drawn_size_wins(self) -> None:
        group = _PlainGroup("G", metadata={"size": {"width": 900, "height": 700}})

        assert node_canvas_size(group) == BoxSize(width=900.0, height=700.0)

    def test_unsized_group_is_as_big_as_its_members(self) -> None:
        group = _PlainGroup("G")
        size = {"width": NODE_WIDTH, "height": NODE_HEIGHT}
        group.add_nodes_to_group(
            [
                _Plain("A", metadata={"position": dict(INSIDE), "size": size}),
                _Plain("B", metadata={"position": {"x": INSIDE["x"] + 600, "y": INSIDE["y"] + 50}, "size": size}),
            ]
        )

        assert node_canvas_size(group) == BoxSize(
            width=1000.0 + 2 * GROUP_PADDING_X,
            height=250.0 + 2 * GROUP_PADDING_Y + GROUP_HEADER_HEIGHT,
        )

    def test_empty_unsized_group_uses_the_editor_default(self) -> None:
        assert node_canvas_size(_PlainGroup("G")) == EMPTY_GROUP_SIZE


class TestNodeCanvasSize:
    def test_unmeasured_node_is_as_wide_as_the_editor_draws_it(self) -> None:
        # The editor never draws a regular node narrower than its minimum width, measured or not.
        assert node_canvas_size(_Plain("A")).width == NODE_CANVAS_MIN_WIDTH

    def test_measured_size_wins(self) -> None:
        node = _Plain("A", metadata={"size": {"width": 720, "height": 410}})

        assert node_canvas_size(node) == BoxSize(width=720.0, height=410.0)


class TestGroupWallRows:
    """A group that draws parameters on its walls keeps its members below them; a plain group does not."""

    def test_plain_group_has_no_wall_rows(self) -> None:
        group = _PlainGroup("G")

        assert group_wall_rows(group) == 0
        assert group_insets(group) == DEFAULT_GROUP_INSETS

    def test_subflow_group_counts_its_wall_parameters_and_the_add_row(self) -> None:
        group = _SubflowGroup("Sub")
        left = [name for name in group.metadata["left_parameters"] if group.get_parameter_by_name(name)]
        right = [name for name in group.metadata["right_parameters"] if group.get_parameter_by_name(name)]

        walls = group_walls(group)
        assert walls.left.rows == len(left) + 1
        assert walls.right.rows == len(right) + 1
        assert group_wall_rows(group) == max(len(left), len(right)) + 1
        insets = group_insets(group)
        assert insets.left == GROUP_WALL_INSET + walls.left.width + GROUP_WALL_GAP
        assert insets.min_height == group_wall_area_height(group_wall_rows(group)) + GROUP_WALL_BOTTOM

    def test_wall_width_follows_the_longest_label(self) -> None:
        group = _SubflowGroup("Sub")
        width_before = group_walls(group).left.width
        name = group.metadata["left_parameters"][-1]
        parameter = group.get_parameter_by_name(name)
        assert parameter is not None
        parameter.ui_options = {"display_name": "a much longer parameter label"}

        assert group_walls(group).left.width == group_wall_width(len("a much longer parameter label"))
        assert group_walls(group).left.width > width_before

    def test_hidden_parameters_and_the_hidden_add_row_take_no_space(self) -> None:
        group = _SubflowGroup("Sub")
        rows_before = group_wall_rows(group)
        group.metadata["hideaddparameter"] = True

        assert group_wall_rows(group) == rows_before - 1

    def test_names_without_a_parameter_take_no_row(self) -> None:
        group = _SubflowGroup("Sub")
        walls_before = group_walls(group)
        group.metadata["left_parameters"] = [*group.metadata["left_parameters"], "missing", 7]

        # Names the group has no parameter for, or that are not names, take no row.
        assert group_walls(group) == walls_before
