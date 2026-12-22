"""A loop node names the value each of its passes works on, for the pass records the executor keeps."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from griptape_nodes.exe_types.base_iterative_nodes import BaseIterativeStartNode
from griptape_nodes.exe_types.node_groups.base_iterative_node_group import BaseIterativeNodeGroup

if TYPE_CHECKING:
    from griptape_nodes.retained_mode.engine import Engine


class _ItemsStart(BaseIterativeStartNode):
    """A Start node with fixed items, or none, standing in for For Each and For loops."""

    items: tuple[Any, ...] = ()
    counted: tuple[int, ...] = ()

    @classmethod
    def _get_compatible_end_classes(cls) -> set[type]:
        return set()

    def _get_parameter_group_name(self) -> str:
        return "Iteration Data"

    def _get_exec_out_display_name(self) -> str:
        return "On Each Item"

    def _get_exec_out_tooltip(self) -> str:
        return "Execute for each item"

    def _get_iteration_items(self) -> list[Any]:
        return list(self.items)

    def _initialize_iteration_data(self) -> None:
        pass

    def _get_current_item_value(self) -> Any:
        return None

    def is_loop_finished(self) -> bool:
        return True

    def _get_total_iterations(self) -> int:
        return len(self.items)

    def _get_current_iteration_count(self) -> int:
        return 0

    def get_current_index(self) -> int:
        return 0

    def _advance_to_next_iteration(self) -> None:
        pass

    def get_all_iteration_values(self) -> list[int]:
        return list(self.counted)


class _ItemsGroup(BaseIterativeNodeGroup):
    def _get_iteration_items(self) -> list[Any]:
        return ["cat.png", "dog.png"]

    def _get_current_item_value(self, iteration_index: int) -> Any:
        return self._get_iteration_items()[iteration_index]


class TestStartNodePassItems:
    def test_a_for_each_loop_passes_work_on_its_items(self, engine: Engine) -> None:  # noqa: ARG002
        start = _ItemsStart(name="For Each Start")
        start.items = ("cat.png", "dog.png")

        assert start.get_pass_items() == ["cat.png", "dog.png"]

    def test_a_for_loop_passes_work_on_the_numbers_it_counts(self, engine: Engine) -> None:  # noqa: ARG002
        start = _ItemsStart(name="For Start")
        start.counted = (0, 5, 10)

        assert start.get_pass_items() == [0, 5, 10]


class TestGroupPassItems:
    def test_a_group_passes_work_on_the_items_it_gives_each_pass(self, engine: Engine) -> None:  # noqa: ARG002
        group = _ItemsGroup(name="For Each Group")
        group._initialize_iteration_data()

        assert group.get_pass_items() == ["cat.png", "dog.png"]
