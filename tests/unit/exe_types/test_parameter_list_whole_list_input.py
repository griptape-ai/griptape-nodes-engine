"""A ParameterList fed by a connection to the list itself yields the incoming list, then its own rows.

Without a connection the list keeps no value of its own: it is built from its child rows, and a whole
list set on it becomes rows.
"""

from collections.abc import Iterator
from typing import Any, ClassVar
from unittest.mock import patch

import pytest

from griptape_nodes.exe_types.core_types import ParameterList, ParameterMode
from griptape_nodes.exe_types.node_loading import node_loading

from .mocks import MockNode


@pytest.fixture
def node() -> MockNode:
    """A node with a single INPUT-only ParameterList named `refs`."""
    node = MockNode()
    node.add_parameter(
        ParameterList(
            name="refs",
            tooltip="t",
            input_types=["ImageUrlArtifact"],
            allowed_modes={ParameterMode.INPUT},
        )
    )
    return node


@pytest.fixture
def connected() -> Iterator[None]:
    """Report every parameter on the node as having an incoming connection."""
    with patch.object(MockNode, "_param_has_incoming_connection", return_value=True):
        yield


@pytest.fixture
def disconnected() -> Iterator[None]:
    """Report every parameter on the node as having no incoming connection."""
    with patch.object(MockNode, "_param_has_incoming_connection", return_value=False):
        yield


class TestWholeListInput:
    @pytest.mark.usefixtures("disconnected")
    def test_without_connection_the_value_becomes_rows(self, node: MockNode) -> None:
        node.set_parameter_value("refs", ["a", "b", "c"])

        refs = node.get_parameter_by_name("refs")
        assert isinstance(refs, ParameterList)
        assert [node.get_parameter_value(row.name) for row in refs.get_child_parameters()] == ["a", "b", "c"]
        assert "refs" not in node.parameter_values

    @pytest.mark.usefixtures("connected")
    def test_connection_delivers_the_whole_list(self, node: MockNode) -> None:
        node.set_parameter_value("refs", ["a", "b", "c"])

        assert node.get_parameter_value("refs") == ["a", "b", "c"]
        assert node.get_parameter_list_value("refs") == ["a", "b", "c"]

    @pytest.mark.usefixtures("disconnected")
    def test_child_rows_still_build_the_list(self, node: MockNode) -> None:
        """The pre-existing per-row path is untouched."""
        refs = node.get_parameter_by_name("refs")
        assert isinstance(refs, ParameterList)
        first = refs.add_child_parameter()
        second = refs.add_child_parameter()
        node.set_parameter_value(first.name, "one")
        node.set_parameter_value(second.name, "two")

        assert node.get_parameter_value("refs") == ["one", "two"]

    @pytest.mark.usefixtures("connected")
    def test_connection_is_followed_by_child_rows(self, node: MockNode) -> None:
        refs = node.get_parameter_by_name("refs")
        assert isinstance(refs, ParameterList)
        child = refs.add_child_parameter()
        node.set_parameter_value(child.name, "manual")
        node.set_parameter_value("refs", ["a", "b"])

        assert node.get_parameter_value("refs") == ["a", "b", "manual"]

    def test_connection_then_mixed_rows_keep_their_order(self) -> None:
        node = MockNode()
        node.add_parameter(
            ParameterList(name="nums", tooltip="t", input_types=["int"], allowed_modes={ParameterMode.INPUT})
        )
        nums = node.get_parameter_by_name("nums")
        assert isinstance(nums, ParameterList)
        rows = [nums.add_child_parameter() for _ in range(4)]
        node.set_parameter_value(rows[0].name, 1)
        node.set_parameter_value(rows[1].name, [2, 3])
        node.set_parameter_value(rows[2].name, 4)
        node.set_parameter_value(rows[3].name, [5, 6])
        with patch.object(MockNode, "_param_has_incoming_connection", return_value=True):
            node.set_parameter_value("nums", [9, 8])

            assert node.get_parameter_value("nums") == [9, 8, 1, 2, 3, 4, 5, 6]

    @pytest.mark.usefixtures("connected")
    @pytest.mark.parametrize("upstream", [[], None])
    def test_a_request_matching_what_the_node_reads_is_still_stored(self, node: MockNode, upstream: Any) -> None:
        """A request that happens to equal what the node reads is a new value, and is stored."""
        refs = node.get_parameter_by_name("refs")
        assert isinstance(refs, ParameterList)
        row = refs.add_child_parameter()
        node.set_parameter_value(row.name, "x")
        node.parameter_values["refs"] = upstream

        assert not node._list_rows.set_as_rows_if_unconnected(refs, ["x"])
        node.set_parameter_value("refs", ["x"])

        assert node.parameter_values["refs"] == ["x"]
        assert node.get_parameter_value("refs") == ["x", "x"]

    @pytest.mark.usefixtures("connected")
    def test_row_edits_on_a_connected_list_run_validators_and_hooks_with_the_combined_list(
        self, node: MockNode
    ) -> None:
        refs = node.get_parameter_by_name("refs")
        assert isinstance(refs, ParameterList)
        validated: list[Any] = []
        refs._validators.append(lambda _param, value: validated.append(value))
        node.set_parameter_value("refs", ["a", "b"])
        row = refs.add_child_parameter()

        node.set_parameter_value(row.name, "manual")

        assert validated[-1] == ["a", "b", "manual"]

        refs.remove_child(row)

        assert validated[-1] == ["a", "b"]

    @pytest.mark.usefixtures("connected")
    def test_a_connected_value_runs_validators_and_hooks_with_the_combined_list(self, node: MockNode) -> None:
        """They see the list the node reads, as they do when a row changes."""
        refs = node.get_parameter_by_name("refs")
        assert isinstance(refs, ParameterList)
        row = refs.add_child_parameter()
        node.set_parameter_value(row.name, "manual")
        validated: list[Any] = []
        refs._validators.append(lambda _param, value: validated.append(value))
        after: list[Any] = []
        with patch.object(
            MockNode,
            "after_value_set",
            side_effect=lambda parameter, value: after.append(value) if parameter is refs else None,
        ):
            node.set_parameter_value("refs", ["a", "b"])

        assert validated == [["a", "b", "manual"]]
        assert after == [["a", "b", "manual"]]
        assert node.parameter_values["refs"] == ["a", "b"]

    @pytest.mark.usefixtures("connected")
    def test_before_value_set_on_a_connected_list_only_sees_what_the_connection_delivers(self, node: MockNode) -> None:
        """Its return is stored as the connected value, so it never gets the rows' items, and a row change skips it."""
        refs = node.get_parameter_by_name("refs")
        assert isinstance(refs, ParameterList)
        row = refs.add_child_parameter()
        node.set_parameter_value(row.name, "manual")
        before: list[Any] = []

        def record_before(parameter: Any, value: Any) -> Any:
            if parameter is refs:
                before.append(value)
            return value

        with patch.object(MockNode, "before_value_set", side_effect=record_before):
            node.set_parameter_value("refs", ["a", "b"])
            node.set_parameter_value(row.name, "edited")
            refs.remove_child(row)

        assert before == [["a", "b"]]

    @pytest.mark.usefixtures("disconnected")
    def test_read_with_rows_leaves_a_list_read_from_its_rows_alone(self, node: MockNode) -> None:
        refs = node.get_parameter_by_name("refs")
        assert isinstance(refs, ParameterList)
        row = refs.add_child_parameter()
        node.set_parameter_value(row.name, "manual")

        assert node._list_rows.read_with_rows(refs, ["manual"]) == ["manual"]

    @pytest.mark.usefixtures("connected")
    def test_saving_a_connected_list_keeps_only_the_connected_items(self, node: MockNode) -> None:
        """Its rows are saved on their own, so saving them in the list too would duplicate them on load."""
        from griptape_nodes.retained_mode.events.node_events import CreateNodeRequest
        from griptape_nodes.retained_mode.managers.node_manager import NodeManager, SerializedParameterValueTracker

        refs = node.get_parameter_by_name("refs")
        assert isinstance(refs, ParameterList)
        row = refs.add_child_parameter()
        node.set_parameter_value(row.name, "manual")
        node.set_parameter_value("refs", ["a", "b"])
        saved: list[Any] = []
        with patch.object(
            NodeManager,
            "_serialize_one_parameter_value_for_save",
            side_effect=lambda *, value, value_kind, **_: saved.append((value_kind, value)),
        ):
            NodeManager.handle_parameter_value_saving(
                refs, node, {}, SerializedParameterValueTracker(), CreateNodeRequest(node_type="T", node_name="n")
            )

        assert ("set", ["a", "b"]) in saved
        node.set_parameter_value("refs", ["a", "b"], initial_setup=True)
        assert node.get_parameter_value("refs") == ["a", "b", "manual"]

    def test_removed_row_value_does_not_resurrect(self, node: MockNode) -> None:
        """An unconnected list keeps no value of its own, so nothing is left behind to read."""
        refs = node.get_parameter_by_name("refs")
        assert isinstance(refs, ParameterList)
        with patch.object(MockNode, "_param_has_incoming_connection", return_value=False):
            child = refs.add_child_parameter()
            node.set_parameter_value(child.name, "manual")
            assert "refs" not in node.parameter_values

            refs.remove_child(child)

            assert node.get_parameter_value("refs") == []

    @pytest.mark.usefixtures("connected")
    def test_non_list_value_falls_through(self, node: MockNode) -> None:
        """A scalar cannot be a whole-list payload, so it must not take the whole-list path."""
        node.set_parameter_value("refs", "not-a-list")

        assert node.get_parameter_value("refs") == []


class TestWholeListWarnings:
    @pytest.mark.usefixtures("connected")
    def test_warns_when_incoming_list_exceeds_max_items(self) -> None:
        node = MockNode()
        node.add_parameter(
            ParameterList(
                name="capped",
                tooltip="t",
                input_types=["str"],
                allowed_modes={ParameterMode.INPUT},
                max_items=2,
            )
        )
        # A value loaded from a saved workflow is not checked, so the node's own read is the last place to warn.
        node.set_parameter_value("capped", ["a", "b", "c"], initial_setup=True)

        with patch("griptape_nodes.exe_types.node_types.logger") as mock_logger:
            value = node.get_parameter_value("capped")

        # The node decides how to truncate; the engine only surfaces the mismatch.
        assert value == ["a", "b", "c"]
        assert mock_logger.warning.called


class TestMaxItemsCountsListsInRows:
    """A list in a row counts as its items unless the list's own items may be lists."""

    @staticmethod
    def _node_with_one_full_row(input_types: list[str], *, max_items: int) -> tuple[MockNode, ParameterList]:
        node = MockNode()
        parameter_list = ParameterList(
            name="refs",
            tooltip="t",
            input_types=input_types,
            allowed_modes={ParameterMode.INPUT},
            max_items=max_items,
        )
        node.add_parameter(parameter_list)
        node.set_parameter_value(parameter_list.add_child_parameter().name, ["a", "b", "c"])
        return node, parameter_list

    @pytest.mark.parametrize(
        "input_types",
        [["ImageUrlArtifact"], ["ImageUrlArtifact", "list", "list[ImageUrlArtifact]"]],
    )
    def test_a_list_in_a_row_counts_as_its_items(self, input_types: list[str]) -> None:
        node, parameter_list = self._node_with_one_full_row(input_types, max_items=4)
        second_row = parameter_list.add_child_parameter()

        with pytest.raises(ValueError, match="would bring it to 5"):
            node.set_parameter_value(second_row.name, ["d", "e"])

    @pytest.mark.parametrize("input_types", [["any"], ["list"], ["str", "any", "list"]])
    def test_a_list_in_a_row_of_a_list_that_holds_lists_is_one_item(self, input_types: list[str]) -> None:
        node, parameter_list = self._node_with_one_full_row(input_types, max_items=2)
        second_row = parameter_list.add_child_parameter()

        node.set_parameter_value(second_row.name, ["d", "e"])

        assert node.get_parameter_value(second_row.name) == ["d", "e"]


class TestMaxItemsCountsWhatTheNodeReads:
    """`max_items` counts the items a node reads with `get_parameter_list_value`, wherever they come from.

    A list of `["ImageUrlArtifact", "list"]` stores a list in a row as its items, so the stored value,
    the read, and the count agree.
    """

    NESTED_ITEM_TYPES: ClassVar[list[str]] = ["ImageUrlArtifact", "list"]

    @staticmethod
    def _node(*, max_items: int) -> tuple[MockNode, ParameterList]:
        node = MockNode()
        parameter_list = ParameterList(
            name="refs",
            tooltip="t",
            input_types=TestMaxItemsCountsWhatTheNodeReads.NESTED_ITEM_TYPES,
            allowed_modes={ParameterMode.INPUT},
            max_items=max_items,
        )
        node.add_parameter(parameter_list)
        return node, parameter_list

    @pytest.mark.usefixtures("disconnected")
    def test_rows_fill_the_limit_exactly_when_the_node_reads_that_many_items(self) -> None:
        limit = 4
        node, parameter_list = self._node(max_items=limit)
        for value in (["a", None, "b"], "c", ["d"]):
            node.set_parameter_value(parameter_list.add_child_parameter().name, value)

        assert len(node.get_parameter_list_value("refs")) == limit
        with pytest.raises(ValueError, match="is full: it holds at most 4 items"):
            node.set_parameter_value(parameter_list.add_child_parameter().name, "e")

    @pytest.mark.usefixtures("connected")
    def test_a_connected_list_counts_its_entries_the_way_rows_count(self) -> None:
        limit = 3
        node, parameter_list = self._node(max_items=limit)
        node.set_parameter_value("refs", ["a", None, ["b", "c"], None])

        assert len(node.get_parameter_list_value("refs")) == limit
        with pytest.raises(ValueError, match="is full: it holds at most 3 items"):
            node.set_parameter_value(parameter_list.add_child_parameter().name, "d")

    @pytest.mark.usefixtures("disconnected")
    def test_lists_nested_inside_a_row_count_every_item_the_node_reads(self) -> None:
        limit = 3
        node, parameter_list = self._node(max_items=limit)
        node.set_parameter_value(parameter_list.add_child_parameter().name, [["a", "b"], "c"])

        assert len(node.get_parameter_list_value("refs")) == limit
        with pytest.raises(ValueError, match="is full: it holds at most 3 items"):
            node.set_parameter_value(parameter_list.add_child_parameter().name, "d")

    @pytest.mark.usefixtures("disconnected")
    def test_the_stored_value_holds_the_items_the_node_reads(self) -> None:
        node, parameter_list = self._node(max_items=5)
        node.set_parameter_value(parameter_list.add_child_parameter().name, [["a", None], "b"])
        node.set_parameter_value(parameter_list.add_child_parameter().name, "c")

        assert node.get_parameter_value("refs") == ["a", "b", "c"]
        assert node.get_parameter_value("refs") == node.get_parameter_list_value("refs")

    @pytest.mark.usefixtures("connected")
    def test_an_item_added_to_a_list_already_past_its_limit_says_the_list_is_full(self) -> None:
        """A count here would disagree with the list's "Too many items" message, which counts what is offered."""
        node, parameter_list = self._node(max_items=3)
        node.parameter_values["refs"] = ["a", "b", "c", "d"]

        with pytest.raises(ValueError, match="is full: it holds at most 3 items") as refused:
            node.set_parameter_value(parameter_list.add_child_parameter().name, "e")

        assert "bring it to" not in str(refused.value)

    @pytest.mark.usefixtures("disconnected")
    def test_a_nested_list_of_only_empty_values_counts_as_no_items(self) -> None:
        limit = 2
        node, parameter_list = self._node(max_items=limit)
        node.set_parameter_value(parameter_list.add_child_parameter().name, [[None, None]])

        node.set_parameter_value(parameter_list.add_child_parameter().name, ["a", "b"])

        assert node.get_parameter_list_value("refs") == ["a", "b"]

    @pytest.mark.usefixtures("disconnected")
    def test_a_list_whose_items_are_lists_counts_each_entry_as_one_item(self) -> None:
        """With `list` alone, a list in a row is one item: the node reads it whole, not flattened."""
        node = MockNode()
        parameter_list = ParameterList(
            name="sets", tooltip="t", input_types=["list"], allowed_modes={ParameterMode.INPUT}, max_items=2
        )
        node.add_parameter(parameter_list)
        node.set_parameter_value(parameter_list.add_child_parameter().name, ["a", "b"])

        node.set_parameter_value(parameter_list.add_child_parameter().name, ["c"])

        assert node.get_parameter_value("sets") == [["a", "b"], ["c"]]

    @pytest.mark.usefixtures("connected")
    def test_the_run_time_warning_counts_items_the_way_the_checks_do(self, caplog: pytest.LogCaptureFixture) -> None:
        """A value that got past the checks, for example one saved before them, is still caught when read."""
        node, parameter_list = self._node(max_items=2)
        row = parameter_list.add_child_parameter()
        node.parameter_values["refs"] = [["a", "b"]]
        node.parameter_values[row.name] = "c"

        with caplog.at_level("WARNING", logger="griptape_nodes"):
            node.get_parameter_value("refs")

        assert "received 3 item(s) but accepts at most 2" in caplog.text

    def test_the_list_tells_the_editor_whether_it_opens_nested_lists(self) -> None:
        _node, typed = self._node(max_items=2)
        whole_entries = ParameterList(
            name="sets", tooltip="t", input_types=["list"], allowed_modes={ParameterMode.INPUT}
        )

        assert typed.to_dict()["opens_nested_lists"] is True
        assert whole_entries.to_dict()["opens_nested_lists"] is False


class TestWhileTheNodeLoads:
    """Mid-load a list's connections may not be made yet, so its value is read without asking about them."""

    @staticmethod
    def _node() -> tuple[MockNode, ParameterList]:
        node = MockNode()
        parameter_list = ParameterList(
            name="refs", tooltip="t", input_types=["ImageUrlArtifact"], allowed_modes={ParameterMode.INPUT}, max_items=3
        )
        node.add_parameter(parameter_list)
        return node, parameter_list

    @pytest.fixture
    def asking_fails(self) -> Iterator[None]:
        with patch.object(MockNode, "_param_has_incoming_connection", side_effect=AssertionError("asked mid-load")):
            yield

    @pytest.mark.usefixtures("asking_fails")
    def test_a_stored_whole_list_is_counted_from_its_rows(self) -> None:
        """A stored value mid-load may be a list saved at its default, whose rows are saved too."""
        node, parameter_list = self._node()
        stored = ["a", "b"]
        node.parameter_values["refs"] = stored

        with node_loading(node.name):
            assert node._list_rows.offered_item_count(parameter_list, {}) == 0
            assert node.get_parameter_value("refs") == stored

    @pytest.mark.usefixtures("asking_fails")
    def test_a_list_with_no_stored_value_is_read_from_its_rows(self) -> None:
        node, parameter_list = self._node()
        node.set_parameter_value(parameter_list.add_child_parameter().name, "a", initial_setup=True)

        with node_loading(node.name):
            assert node._list_rows.offered_item_count(parameter_list, {}) == 1
