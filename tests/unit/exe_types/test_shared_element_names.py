"""A node refuses to take on a parameter or group whose name another element on it already has."""

import pytest

from griptape_nodes.exe_types.core_types import BaseNodeElement, Parameter, ParameterGroup, ParameterMode
from griptape_nodes.exe_types.saved_structure import replaying_saved_structure

from .mocks import MockNode


def _parameter(name: str, parent_element_name: str | None = None) -> Parameter:
    return Parameter(
        name=name,
        type="str",
        tooltip="",
        allowed_modes={ParameterMode.PROPERTY},
        parent_element_name=parent_element_name,
    )


def _names(node: MockNode) -> list[str]:
    return [element.name for element in node.root_ui_element.find_elements_by_type(BaseNodeElement)]


class TestRefusingSharedNames:
    def test_a_parameter_named_like_a_group_is_refused(self) -> None:
        node = MockNode()
        node.add_node_element(ParameterGroup(name="shared"))

        with pytest.raises(ValueError, match="'shared'"):
            node.add_parameter(_parameter("shared"))

        assert _names(node) == ["shared"]

    def test_a_group_named_like_a_parameter_is_refused(self) -> None:
        node = MockNode()
        node.add_parameter(_parameter("shared"))

        with pytest.raises(ValueError, match="'shared'"):
            node.add_node_element(ParameterGroup(name="shared"))

        assert _names(node) == ["shared"]

    def test_a_parameter_added_into_a_group_is_checked_too(self) -> None:
        node = MockNode()
        node.add_node_element(ParameterGroup(name="shared"))
        node.add_node_element(ParameterGroup(name="inner"))

        with pytest.raises(ValueError, match="'shared'"):
            node.add_parameter(_parameter("shared", parent_element_name="inner"))

        assert _names(node) == ["shared", "inner"]

    def test_a_group_is_refused_when_something_inside_it_shares_a_name(self) -> None:
        node = MockNode()
        node.add_parameter(_parameter("shared"))
        with ParameterGroup(name="group") as group:
            _parameter("shared")

        with pytest.raises(ValueError, match="'shared'"):
            node.add_node_element(group)

        assert _names(node) == ["shared"]

    def test_a_group_is_refused_when_it_shares_a_name_with_something_inside_it(self) -> None:
        node = MockNode()
        with ParameterGroup(name="shared") as group:
            _parameter("shared")

        with pytest.raises(ValueError, match="'shared'"):
            node.add_node_element(group)

        assert _names(node) == []

    def test_names_used_once_are_accepted(self) -> None:
        node = MockNode()
        with ParameterGroup(name="group") as group:
            _parameter("inside")
        node.add_node_element(group)
        node.add_parameter(_parameter("outside"))

        assert _names(node) == ["group", "inside", "outside"]

    def test_reordering_keeps_working(self) -> None:
        node = MockNode()
        node.add_node_element(ParameterGroup(name="group"))
        node.add_parameter(_parameter("a"))
        node.add_parameter(_parameter("b"))

        node.reorder_elements(["b", "group", "a"])

        assert [element.name for element in node.root_ui_element.children] == ["b", "group", "a"]


class TestReplayingSavedStructure:
    def test_a_saved_pair_is_kept(self) -> None:
        node = MockNode()
        node.add_node_element(ParameterGroup(name="shared"))

        with replaying_saved_structure(active=True):
            node.add_parameter(_parameter("shared"))

        assert _names(node) == ["shared", "shared"]

    def test_an_inactive_replay_changes_nothing(self) -> None:
        node = MockNode()
        node.add_node_element(ParameterGroup(name="shared"))

        with replaying_saved_structure(active=False), pytest.raises(ValueError, match="'shared'"):
            node.add_parameter(_parameter("shared"))

    def test_the_check_comes_back_after_a_replay(self) -> None:
        node = MockNode()
        node.add_node_element(ParameterGroup(name="shared"))
        with replaying_saved_structure(active=True):
            node.add_parameter(_parameter("shared"))

        node.add_node_element(ParameterGroup(name="other"))

        with pytest.raises(ValueError, match="'other'"):
            node.add_parameter(_parameter("other"))

    def test_a_saved_pair_does_not_block_adding_other_elements(self) -> None:
        node = MockNode()
        node.add_node_element(ParameterGroup(name="shared"))
        with replaying_saved_structure(active=True):
            node.add_parameter(_parameter("shared"))

        node.add_parameter(_parameter("fresh"))

        assert _names(node) == ["shared", "shared", "fresh"]
