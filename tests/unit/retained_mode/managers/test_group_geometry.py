"""The engine sizes a group around its nodes and keeps their positions relative to it.

Runs real requests against a real engine. Group members store `metadata["position"]` relative to the
group's top-left corner, the way the editor reads them, so every check here is in those terms.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from griptape_nodes.exe_types.node_groups.base_node_group import BaseNodeGroup
from griptape_nodes.exe_types.node_groups.subflow_node_group import SubflowNodeGroup
from griptape_nodes.exe_types.node_types import DataNode
from griptape_nodes.node_library.library_registry import LibraryRegistry
from griptape_nodes.retained_mode.events.connection_events import (
    CreateConnectionRequest,
    CreateConnectionResultSuccess,
)
from griptape_nodes.retained_mode.events.node_events import (
    AddNodesToNodeGroupRequest,
    AddNodesToNodeGroupResultSuccess,
    CreateNodeRequest,
    CreateNodeResultSuccess,
    RemoveNodeFromNodeGroupRequest,
    RemoveNodeFromNodeGroupResultSuccess,
    ResetNodeToDefaultsRequest,
    ResetNodeToDefaultsResultSuccess,
    SetNodeMetadataResultSuccess,
)
from griptape_nodes.retained_mode.events.parameter_events import (
    ConversionConfig,
    MigrateParameterRequest,
    MigrateParameterResultSuccess,
)
from griptape_nodes.retained_mode.managers.editor_canvas import NODE_CANVAS_MIN_WIDTH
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
    GROUP_WALL_ROW_HEIGHT,
    GROUP_WALL_TOP,
    BoxSize,
    PlacedBox,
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
from griptape_nodes.retained_mode.managers.workflow.loading import LoadProblemFrame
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
        self.last_create: CreateNodeResultSuccess | None = None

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

    def connect(self, source: str, target: str) -> None:
        result = self.engine.handle_request(
            CreateConnectionRequest(
                source_node_name=source,
                source_parameter_name="value",
                target_node_name=target,
                target_parameter_name="value",
            )
        )
        assert isinstance(result, CreateConnectionResultSuccess), result.result_details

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
        self.last_create = result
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


def _record_broadcast_events(monkeypatch: pytest.MonkeyPatch, engine: Engine) -> list[Any]:
    """Every request and its result the engine broadcasts, in order."""
    broadcast: list[Any] = []
    original = engine.event_manager.put_event

    def recording(event: Any) -> None:
        if hasattr(event.wrapped_event, "result"):
            broadcast.append(event.wrapped_event)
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
        assert scene.last_create is not None
        assert scene.last_create.positions_converted is True

    def test_group_created_with_its_own_size_is_left_as_drawn(self, scene: _Scene) -> None:
        # The editor and saved workflows create a group with its size; they place the members themselves.
        scene.node("A", 50.0, 94.0)
        drawn = {"position": {"x": 3000.0, "y": 3000.0}, "size": {"width": 500.0, "height": 400.0}}

        scene.group("G", drawn, node_names_to_add=["A"])

        assert scene.position("G") == drawn["position"]
        assert scene.size("G") == drawn["size"]
        assert scene.position("A") == {"x": 50.0, "y": 94.0}
        assert scene.last_create is not None
        assert scene.last_create.positions_converted is False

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


class TestMembersPositioned:
    """`CreateNodeRequest.members_positioned` says whether the caller already placed the group's members."""

    def test_true_adds_the_members_as_they_are_even_without_a_size(self, scene: _Scene) -> None:
        scene.node("A", 50.0, 94.0)

        scene.group("G", {"position": {"x": 3000.0, "y": 3000.0}}, node_names_to_add=["A"], members_positioned=True)

        assert scene.position("A") == {"x": 50.0, "y": 94.0}
        assert scene.position("G") == {"x": 3000.0, "y": 3000.0}
        assert "size" not in scene.get("G").metadata
        assert scene.last_create is not None
        assert scene.last_create.positions_converted is False

    def test_false_fits_the_group_even_with_a_size(self, scene: _Scene) -> None:
        scene.node("A", 100.0, 200.0)
        drawn = {"position": {"x": 3000.0, "y": 3000.0}, "size": {"width": 500.0, "height": 400.0}}

        scene.group("G", drawn, node_names_to_add=["A"], members_positioned=False)

        assert scene.position("G") == {"x": 100.0 - GROUP_PADDING_X, "y": 200.0 - GROUP_PADDING_Y - GROUP_HEADER_HEIGHT}
        assert scene.position("A") == INSIDE
        assert scene.last_create is not None
        assert scene.last_create.positions_converted is True

    def test_none_without_a_size_fits_the_group(self, scene: _Scene) -> None:
        scene.node("A", 100.0, 200.0)

        scene.group("G", node_names_to_add=["A"], members_positioned=None)

        assert scene.position("A") == INSIDE
        assert scene.last_create is not None
        assert scene.last_create.positions_converted is True

    def test_none_with_a_size_keeps_the_drawn_group(self, scene: _Scene) -> None:
        scene.node("A", 50.0, 94.0)
        drawn = {"position": {"x": 3000.0, "y": 3000.0}, "size": {"width": 500.0, "height": 400.0}}

        scene.group("G", drawn, node_names_to_add=["A"], members_positioned=None)

        assert scene.position("A") == {"x": 50.0, "y": 94.0}
        assert scene.size("G") == drawn["size"]
        assert scene.last_create is not None
        assert scene.last_create.positions_converted is False


class TestLoadingASavedWorkflow:
    def test_group_saved_without_a_size_keeps_its_members_and_is_not_refitted(self, scene: _Scene) -> None:
        # A group made before the engine sized groups, and never resized in the editor, was saved with no size.
        scene.node("A", 100.0, 200.0)
        scene.node("B", 700.0, 250.0)
        scene.group("G", node_names_to_add=["A", "B"])
        group = scene.get("G")
        group.metadata.pop("size")
        group.metadata.pop("expanded_dimensions")
        before = {name: scene.position(name) for name in ("G", "A", "B")}
        file_path = _save_flow_to_disk(scene.engine, scene.flow_name, scene.tmp_path, "unsized_group")

        _load_through_the_engine(scene.engine, file_path)

        reloaded = scene.get("G")
        assert isinstance(reloaded, BaseNodeGroup)
        assert set(reloaded.nodes) == {"A", "B"}
        assert {name: scene.position(name) for name in ("G", "A", "B")} == before
        assert "size" not in reloaded.metadata


def _load_through_the_engine(engine: Engine, file_path: str) -> None:
    """Tear down the live graph and load the saved file the way opening a workflow does."""
    engine.clear_current_workflow_data()
    engine.context_manager.push_workflow(file_path=file_path)
    result = asyncio.run(engine.workflow_manager.run_workflow(file_path, engine.current_workflow_or_none()))
    assert result.execution_successful, result.execution_details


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

    def test_member_above_the_group_moves_down_into_it_and_the_box_stays(self, scene: _Scene) -> None:
        scene.node("Old", 200.0, 300.0)
        scene.group(
            "G",
            {"position": {"x": 0.0, "y": 0.0}, "size": {"width": 1000.0, "height": 1000.0}},
            node_names_to_add=["Old"],
        )
        scene.node("High", 200.0, -500.0)

        scene.add("G", "High")

        # The user's group keeps its top-left; the joining node moves down to the top of the content area.
        assert scene.position("G") == {"x": 0.0, "y": 0.0}
        assert scene.size("G") == {"width": 1000.0, "height": 1000.0}
        assert scene.position("Old") == {"x": 200.0, "y": 300.0}
        assert scene.position("High") == INSIDE | {"x": 200.0}

    def test_member_left_of_the_group_that_would_overlap_goes_below_the_others(self, scene: _Scene) -> None:
        scene.node("Old", INSIDE["x"], INSIDE["y"])
        scene.group(
            "G",
            {"position": {"x": 0.0, "y": 0.0}, "size": {"width": 1000.0, "height": 1000.0}},
            node_names_to_add=["Old"],
        )
        scene.node("Left", -800.0, INSIDE["y"])

        scene.add("G", "Left")

        assert scene.position("G") == {"x": 0.0, "y": 0.0}
        assert scene.position("Left") == {"x": INSIDE["x"], "y": INSIDE["y"] + NODE_HEIGHT + GROUP_MEMBER_GAP}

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
        result = scene.add("G", "A")

        assert scene.position("A") == {"x": 5000.0, "y": 5000.0}
        assert scene.size("G") == size_before
        assert result.positions_converted is False

    def test_result_says_the_joining_positions_were_converted(self, scene: _Scene) -> None:
        scene.node("A", 100.0, 200.0)
        scene.group("G", node_names_to_add=["A"])
        scene.node("B", 700.0, 250.0)

        result = scene.add("G", "B")

        assert result.positions_converted is True
        assert scene.position("B") == {"x": INSIDE["x"] + 600.0, "y": INSIDE["y"] + 50.0}

    def test_nodes_added_while_a_workflow_loads_keep_their_positions(self, scene: _Scene) -> None:
        # A saved file's positions are already relative to the group, and its box is already saved.
        drawn = {"position": {"x": 3000.0, "y": 3000.0}, "size": {"width": 500.0, "height": 400.0}}
        scene.group("G", drawn)
        scene.node("A", 50.0, 94.0)

        with LoadProblemFrame():
            result = scene.add("G", "A")

        assert result.positions_converted is False
        assert scene.position("A") == {"x": 50.0, "y": 94.0}
        assert scene.position("G") == drawn["position"]
        assert scene.size("G") == drawn["size"]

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

    def test_resetting_a_member_to_defaults_leaves_the_group_and_the_node_where_they_were(self, scene: _Scene) -> None:
        scene.node("A", 1000.0, 1000.0)
        scene.node("B", 1600.0, 1000.0)
        scene.group("G", node_names_to_add=["A", "B"])
        group_box = (scene.position("G"), scene.size("G"))
        position_before = scene.position("A")

        result = scene.engine.handle_request(ResetNodeToDefaultsRequest(node_name="A"))

        assert isinstance(result, ResetNodeToDefaultsResultSuccess), result.result_details
        assert scene.get("A").parent_group is scene.get("G")
        assert scene.position("A") == position_before
        assert scene.size("A") == {"width": NODE_WIDTH, "height": NODE_HEIGHT}
        assert (scene.position("G"), scene.size("G")) == group_box

    def test_a_migration_conversion_node_goes_beside_its_node_instead_of_below_the_members(self, scene: _Scene) -> None:
        scene.node("A", 1000.0, 1000.0)
        scene.node("C", 2000.0, 1000.0)
        scene.group("G", node_names_to_add=["A", "C"])
        # A feeder, so the migration converts the connection instead of copying a value onto the locked node.
        scene.connect("C", "A")
        group_box = (scene.position("G"), scene.size("G"))
        a_position = scene.position("A")

        result = scene.engine.handle_request(
            MigrateParameterRequest(
                source_node_name="A",
                target_node_name="A",
                source_parameter_name="value",
                target_parameter_name="value2",
                input_conversion=ConversionConfig(
                    library=scene.library_name,
                    node_type="RoundTripNode",
                    input_parameter="value",
                    output_parameter="value",
                    offset_side="right",
                    offset_x=100,
                    offset_y=-int(NODE_HEIGHT) // 2,
                ),
            )
        )

        assert isinstance(result, MigrateParameterResultSuccess), result.result_details
        converter = "A_value_input_converter"
        assert scene.get(converter).parent_group is scene.get("G")
        assert scene.position(converter) == {"x": a_position["x"] + NODE_WIDTH + 100, "y": a_position["y"]}
        # The group grows only by what the converter, beside A, reaches past A's bottom edge.
        reaches_past = max(0.0, node_canvas_size(scene.get(converter)).height - NODE_HEIGHT)
        group_position, group_size = group_box
        assert scene.position("G") == group_position
        assert scene.size("G") == {"width": group_size["width"], "height": group_size["height"] + reaches_past}


# Right of a feeder at the content origin, one feeder gap away, top-aligned with it.
BESIDE_FEEDER = {"x": INSIDE["x"] + NODE_WIDTH + GROUP_FEEDER_GAP, "y": INSIDE["y"]}


class TestPlaceBesideFeeder:
    """A node joining a group with no position goes beside the member that feeds it (#6503, S6)."""

    def _sized_group(self, scene: _Scene, width: float, height: float, *members: str) -> None:
        scene.group(
            "G",
            {"position": {"x": 0.0, "y": 0.0}, "size": {"width": width, "height": height}},
            node_names_to_add=list(members),
        )

    def test_added_node_fed_by_a_member_goes_right_of_it_and_the_group_keeps_its_box(self, scene: _Scene) -> None:
        scene.node("Feeder", INSIDE["x"], INSIDE["y"])
        scene.node("Other", INSIDE["x"], INSIDE["y"] + NODE_HEIGHT + GROUP_MEMBER_GAP)
        self._sized_group(scene, 2000.0, 1000.0, "Feeder", "Other")
        scene.node("New")
        scene.connect("Feeder", "New")

        scene.add("G", "New")

        assert scene.position("New") == BESIDE_FEEDER
        assert scene.position("G") == {"x": 0.0, "y": 0.0}
        assert scene.size("G") == {"width": 2000.0, "height": 1000.0}

    def test_without_room_the_group_grows_only_right(self, scene: _Scene) -> None:
        scene.node("Feeder", INSIDE["x"], INSIDE["y"])
        height = INSIDE["y"] + NODE_HEIGHT + GROUP_PADDING_Y
        self._sized_group(scene, 1000.0, height, "Feeder")
        scene.node("New")
        scene.connect("Feeder", "New")

        scene.add("G", "New")

        assert scene.position("New") == BESIDE_FEEDER
        assert scene.position("G") == {"x": 0.0, "y": 0.0}
        assert scene.size("G") == {"width": BESIDE_FEEDER["x"] + NODE_WIDTH + GROUP_PADDING_X, "height": height}

    def test_a_member_in_the_way_sends_it_further_right(self, scene: _Scene) -> None:
        scene.node("Feeder", INSIDE["x"], INSIDE["y"])
        scene.node("Blocker", BESIDE_FEEDER["x"], BESIDE_FEEDER["y"])
        self._sized_group(scene, 3000.0, 1000.0, "Feeder", "Blocker")
        scene.node("New")
        scene.connect("Feeder", "New")

        scene.add("G", "New")

        assert scene.position("New") == {"x": BESIDE_FEEDER["x"] + NODE_WIDTH + GROUP_FEEDER_GAP, "y": INSIDE["y"]}
        assert scene.size("G") == {"width": 3000.0, "height": 1000.0}

    def test_never_lands_above_or_left_of_the_group_content(self, scene: _Scene) -> None:
        # The user dragged the feeder far out past the group's top-left corner.
        scene.node("Seed", INSIDE["x"], INSIDE["y"])
        self._sized_group(scene, 2000.0, 1000.0, "Seed")
        scene.get("Seed").metadata["position"] = {"x": -1500.0, "y": -400.0}
        scene.node("New")
        scene.connect("Seed", "New")

        scene.add("G", "New")

        position = scene.position("New")
        assert position["x"] >= INSIDE["x"]
        assert position["y"] >= INSIDE["y"]
        assert scene.position("G") == {"x": 0.0, "y": 0.0}

    def test_node_created_in_the_group_then_wired_moves_beside_its_feeder(
        self, scene: _Scene, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # S6: the agent creates the node in the group, then wires it. Creating it stacks it below the
        # members and makes the group taller; wiring it puts it beside its feeder and takes that back.
        scene.node("Feeder", INSIDE["x"], INSIDE["y"])
        height = INSIDE["y"] + NODE_HEIGHT + GROUP_PADDING_Y
        self._sized_group(scene, 2000.0, height, "Feeder")
        scene.node("New", parent_group_name="G")
        assert scene.position("New") == {"x": INSIDE["x"], "y": INSIDE["y"] + NODE_HEIGHT + GROUP_MEMBER_GAP}
        assert scene.size("G")["height"] > height
        broadcast = _record_broadcast_events(monkeypatch, scene.engine)

        scene.connect("Feeder", "New")

        assert scene.position("New") == BESIDE_FEEDER
        assert scene.position("G") == {"x": 0.0, "y": 0.0}
        assert scene.size("G") == {"width": 2000.0, "height": height}
        # The editor already drew the node below the others, so it hears the move and the group's new box.
        moved = [r.request.node_name for r in broadcast if isinstance(r.result, SetNodeMetadataResultSuccess)]
        assert sorted(moved) == ["G", "New"]

    def test_wiring_one_of_two_stacked_nodes_restacks_the_other(self, scene: _Scene) -> None:
        scene.node("Feeder", INSIDE["x"], INSIDE["y"])
        height = INSIDE["y"] + NODE_HEIGHT + GROUP_PADDING_Y
        self._sized_group(scene, 2000.0, height, "Feeder")
        scene.node("First", parent_group_name="G")
        scene.node("Second", parent_group_name="G")

        scene.connect("Feeder", "First")

        assert scene.position("First") == BESIDE_FEEDER
        assert scene.position("Second") == {"x": INSIDE["x"], "y": INSIDE["y"] + NODE_HEIGHT + GROUP_MEMBER_GAP}

        scene.connect("First", "Second")

        right_of_first = BESIDE_FEEDER["x"] + NODE_WIDTH + GROUP_FEEDER_GAP
        assert scene.position("Second") == {"x": right_of_first, "y": INSIDE["y"]}
        assert scene.size("G") == {"width": 2000.0, "height": height}

    def test_a_node_the_user_moved_after_it_was_stacked_stays_put(self, scene: _Scene) -> None:
        scene.node("Feeder", INSIDE["x"], INSIDE["y"])
        self._sized_group(scene, 2000.0, 1000.0, "Feeder")
        scene.node("New", parent_group_name="G")
        scene.get("New").metadata["position"] = {"x": 900.0, "y": 600.0}

        scene.connect("Feeder", "New")

        assert scene.position("New") == {"x": 900.0, "y": 600.0}

    def test_a_feeder_outside_the_group_leaves_it_stacked(self, scene: _Scene) -> None:
        scene.node("Feeder", INSIDE["x"], INSIDE["y"])
        self._sized_group(scene, 2000.0, 1000.0, "Feeder")
        scene.node("Outside", 3000.0, 0.0)
        scene.node("New", parent_group_name="G")
        stacked = scene.position("New")

        scene.connect("Outside", "New")

        assert scene.position("New") == stacked

    def test_wiring_a_later_stacked_node_into_an_earlier_one_puts_the_earlier_one_beside_it(
        self, scene: _Scene
    ) -> None:
        scene.node("Seed", INSIDE["x"], INSIDE["y"])
        self._sized_group(scene, 3000.0, 2000.0, "Seed")
        scene.node("B", parent_group_name="G")
        scene.node("A", parent_group_name="G")

        scene.connect("A", "B")

        a = scene.position("A")
        assert scene.position("B") == {"x": a["x"] + NODE_WIDTH + GROUP_FEEDER_GAP, "y": a["y"]}

    def test_added_nodes_go_beside_their_feeders_whatever_order_they_are_added_in(self, scene: _Scene) -> None:
        scene.node("Seed", INSIDE["x"], INSIDE["y"])
        self._sized_group(scene, 3000.0, 2000.0, "Seed")
        scene.node("B")
        scene.node("A")
        scene.connect("A", "B")

        scene.add("G", "B", "A")

        a = scene.position("A")
        assert scene.position("B") == {"x": a["x"] + NODE_WIDTH + GROUP_FEEDER_GAP, "y": a["y"]}


class TestGrowthKeepsClearOfNeighbors:
    """A group never grows into the user's boxes beside it when another spot avoids them (#6503, S6, D28)."""

    def test_node_created_in_a_full_group_grows_it_right_instead_of_down_into_the_group_below(
        self, scene: _Scene
    ) -> None:
        # S6: the members leave no room inside the group, a group the user drew sits below and to the right,
        # and the new node's feeder is outside the group, so nothing moves it beside a member.
        width = 1000.0
        height = 800.0
        scene.node("A", INSIDE["x"], INSIDE["y"])
        scene.node("B", 550.0, INSIDE["y"])
        scene.node("C", 300.0, 400.0)
        scene.group(
            "G",
            {"position": {"x": 0.0, "y": 0.0}, "size": {"width": width, "height": height}},
            node_names_to_add=["A", "B", "C"],
        )
        scene.group("Below", {"position": {"x": 600.0, "y": 900.0}, "size": {"width": 1000.0, "height": 600.0}})
        scene.node("Outside", 300.0, -400.0)
        members_before = {name: dict(scene.position(name)) for name in ("A", "B", "C")}

        scene.node("New", parent_group_name="G")
        scene.connect("Outside", "New")

        assert scene.position("G") == {"x": 0.0, "y": 0.0}
        assert scene.size("G")["height"] == height
        assert scene.size("G")["width"] > width
        assert scene.position("Below") == {"x": 600.0, "y": 900.0}
        assert scene.size("Below") == {"width": 1000.0, "height": 600.0}
        assert {name: scene.position(name) for name in ("A", "B", "C")} == members_before
        group_box = PlacedBox(name="G", x=0.0, y=0.0, width=scene.size("G")["width"], height=height)
        below_box = PlacedBox(name="Below", x=600.0, y=900.0, width=1000.0, height=600.0)
        assert not group_box.overlaps(below_box)
        new = scene.position("New")
        new_box = PlacedBox(name="New", x=new["x"], y=new["y"], width=NODE_WIDTH, height=NODE_HEIGHT)
        for name in ("A", "B", "C"):
            other = scene.position(name)
            assert not new_box.overlaps(
                PlacedBox(name=name, x=other["x"], y=other["y"], width=NODE_WIDTH, height=NODE_HEIGHT)
            )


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

    def test_collapsed_group_is_its_header_not_its_expanded_size(self) -> None:
        group = _PlainGroup(
            "G",
            metadata={
                "collapsed": True,
                "expanded_dimensions": {"width": 900, "height": 700},
                "size": {"width": 900, "height": 700},
            },
        )

        assert node_canvas_size(group) == BoxSize(width=400.0, height=GROUP_HEADER_HEIGHT + GROUP_WALL_BOTTOM)

    def test_collapsed_group_keeps_a_row_per_name_on_its_longer_wall(self) -> None:
        group = _PlainGroup(
            "G",
            metadata={
                "collapsed": True,
                "expanded_dimensions": {"width": 900, "height": 700},
                "left_parameters": ["a", "b", "c"],
                "right_parameters": ["d"],
            },
        )

        assert node_canvas_size(group) == BoxSize(
            width=400.0, height=GROUP_HEADER_HEIGHT + GROUP_WALL_TOP + 3 * GROUP_WALL_ROW_HEIGHT + GROUP_WALL_BOTTOM
        )

    def test_collapsed_group_showing_its_connections_has_a_row_for_them(self) -> None:
        group = _PlainGroup("G", metadata={"collapsed": True, "showConnectionsCollapsed": True})

        assert node_canvas_size(group) == BoxSize(
            width=400.0, height=GROUP_HEADER_HEIGHT + GROUP_WALL_TOP + GROUP_WALL_ROW_HEIGHT + GROUP_WALL_BOTTOM
        )

    def test_unsized_group_fits_a_collapsed_member_group_at_its_collapsed_size(self) -> None:
        inner = _PlainGroup(
            "Inner",
            metadata={
                "position": dict(INSIDE),
                "collapsed": True,
                "expanded_dimensions": {"width": 900, "height": 700},
            },
        )
        outer = _PlainGroup("Outer")
        outer.add_nodes_to_group([inner])

        assert node_canvas_size(outer) == BoxSize(
            width=400.0 + 2 * GROUP_PADDING_X,
            height=GROUP_HEADER_HEIGHT + GROUP_WALL_BOTTOM + 2 * GROUP_PADDING_Y + GROUP_HEADER_HEIGHT,
        )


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
