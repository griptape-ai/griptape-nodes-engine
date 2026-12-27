"""FlowManager answers GetParameterSourcesRequest: the node and parameter each data wire into an input came from."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest

from griptape_nodes.common.loop_body_scope import IterationPass, LoopBodyScope, LoopPass
from griptape_nodes.exe_types.core_types import Parameter, ParameterList, ParameterMode
from griptape_nodes.exe_types.node_groups import SubflowNodeGroup
from griptape_nodes.exe_types.node_types import DataNode
from griptape_nodes.node_library.library_registry import LibraryMetadata, LibraryRegistry, LibrarySchema, NodeMetadata
from griptape_nodes.retained_mode.events.connection_events import (
    CreateConnectionRequest,
    CreateConnectionResultSuccess,
    DeleteConnectionRequest,
    DeleteConnectionResultSuccess,
    GetParameterSourcesRequest,
    GetParameterSourcesResultFailure,
    GetParameterSourcesResultSuccess,
    ParameterSource,
    ProxyHop,
)
from griptape_nodes.retained_mode.events.flow_events import CreateFlowRequest, CreateFlowResultSuccess
from griptape_nodes.retained_mode.events.node_events import (
    AddNodesToNodeGroupRequest,
    AddNodesToNodeGroupResultSuccess,
    CreateNodeRequest,
    CreateNodeResultSuccess,
)
from griptape_nodes.retained_mode.events.object_events import ClearAllObjectStateRequest

if TYPE_CHECKING:
    from collections.abc import Iterator

    from griptape_nodes.retained_mode.engine import Engine

_LIBRARY_NAME = "Parameter Sources Library"


class _Node(DataNode):
    """Takes `prompt` and `other` in and gives `out`."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata=metadata)
        for parameter_name in ("prompt", "other"):
            self.add_parameter(
                Parameter(
                    name=parameter_name,
                    type="str",
                    input_types=["str"],
                    tooltip="",
                    allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
                )
            )
        self.add_parameter(Parameter(name="out", type="str", tooltip="", allowed_modes={ParameterMode.OUTPUT}))

    def process(self) -> None:
        pass


class _GroupNode(SubflowNodeGroup):
    """A group whose boundary wires cross through proxy parameters."""

    async def aprocess(self) -> None:
        await self.execute_subflow()

    def process(self) -> None:
        pass


class _CollectingGroupNode(_GroupNode):
    """A group with a parameter of its own that a member is wired into, as a loop's new item to add is."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata=metadata)
        self.add_parameter(
            Parameter(
                name="collected",
                type="str",
                input_types=["str"],
                output_type="str",
                tooltip="",
                allowed_modes={ParameterMode.INPUT, ParameterMode.OUTPUT},
            )
        )


class _ForwardingGroupNode(_CollectingGroupNode):
    """A group that passes its own "collected" parameter through, so it counts as a proxy."""

    def is_proxy_parameter(self, parameter: Parameter) -> bool:
        if parameter.name == "collected":
            return True
        return super().is_proxy_parameter(parameter)


class _ListingGroupNode(_GroupNode):
    """A group with a list of its own, whose one row a member is wired into."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata=metadata)
        listed = ParameterList(name="listed", input_types=["str"], tooltip="")
        self.add_parameter(listed)
        listed.add_child_parameter()


@pytest.fixture
def library(engine: Engine) -> Iterator[None]:
    """The test node classes, registered, in a fresh workflow with a "main" flow."""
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
    registered = LibraryRegistry.generate_new_library(schema)
    for node_class in (_Node, _GroupNode, _CollectingGroupNode, _ForwardingGroupNode, _ListingGroupNode):
        registered.register_new_node_type(node_class, NodeMetadata(category="test", description="d", display_name="n"))
    engine.context_manager.push_workflow(workflow_name="parameter_sources_wf")
    flow = engine.handle_request(CreateFlowRequest(parent_flow_name=None, flow_name="main", set_as_new_context=True))
    assert isinstance(flow, CreateFlowResultSuccess), flow
    try:
        yield
    finally:
        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
        LibraryRegistry._clear()


def _node(engine: Engine, name: str, node_type: str = "_Node", flow_name: str | None = None) -> None:
    created = engine.handle_request(
        CreateNodeRequest(node_type=node_type, node_name=name, override_parent_flow_name=flow_name)
    )
    assert isinstance(created, CreateNodeResultSuccess), created
    assert created.node_name == name


def _connect(
    engine: Engine, source: str, target: str, source_parameter: str = "out", target_parameter: str = "prompt"
) -> None:
    result = engine.handle_request(
        CreateConnectionRequest(
            source_node_name=source,
            source_parameter_name=source_parameter,
            target_node_name=target,
            target_parameter_name=target_parameter,
        )
    )
    assert isinstance(result, CreateConnectionResultSuccess), result


def _group(engine: Engine, group_name: str, member_names: list[str], node_type: str = "_GroupNode") -> None:
    _node(engine, group_name, node_type)
    result = engine.handle_request(AddNodesToNodeGroupRequest(node_names=member_names, node_group_name=group_name))
    assert isinstance(result, AddNodesToNodeGroupResultSuccess), result


def _sources(engine: Engine, node_name: str, parameter_name: str | None = "prompt") -> list[ParameterSource]:
    result = engine.handle_request(GetParameterSourcesRequest(node_name=node_name, parameter_name=parameter_name))
    assert isinstance(result, GetParameterSourcesResultSuccess), result
    return result.sources


def _proxy_feeding(engine: Engine, group_name: str, member_name: str, member_parameter: str = "prompt") -> str:
    """The name of the proxy on the group that feeds the member's parameter from outside."""
    connections = engine.current_workflow().flows.connections
    member = engine.node_manager.get_node_by_name(member_name)
    parameter = member.get_parameter_by_name(member_parameter)
    assert parameter is not None
    (connection,) = connections.get_incoming_connections_to_parameter(member, parameter)
    assert connection.source_node.name == group_name
    return connection.source_parameter.name


def _source(
    source_node_name: str,
    *,
    target_parameter_name: str = "prompt",
    source_parameter_name: str = "out",
    value_set_on_proxy: bool = False,
    via_proxies: list[ProxyHop] | None = None,
) -> ParameterSource:
    return ParameterSource(
        target_parameter_name=target_parameter_name,
        source_node_name=source_node_name,
        source_parameter_name=source_parameter_name,
        placed_source_node_name=None,
        value_set_on_proxy=value_set_on_proxy,
        via_proxies=via_proxies or [],
    )


@pytest.mark.usefixtures("library")
class TestWiresAndProxies:
    def test_a_plain_wire_names_its_source(self, engine: Engine) -> None:
        _node(engine, "a")
        _node(engine, "b")
        _connect(engine, "a", "b")

        assert _sources(engine, "b") == [_source("a")]

    def test_an_input_with_no_wire_has_no_source(self, engine: Engine) -> None:
        _node(engine, "b")

        assert _sources(engine, "b") == []

    def test_a_wire_into_a_group_resolves_through_the_proxy(self, engine: Engine) -> None:
        _node(engine, "a")
        _node(engine, "b")
        _connect(engine, "a", "b")
        _group(engine, "G", ["b"])
        proxy = _proxy_feeding(engine, "G", "b")

        assert _sources(engine, "b") == [
            _source("a", via_proxies=[ProxyHop(group_node_name="G", parameter_name=proxy, placed_group_node_name=None)])
        ]

    def test_nested_groups_list_each_proxy_nearest_first(self, engine: Engine) -> None:
        _node(engine, "a")
        _node(engine, "b")
        _group(engine, "Inner", ["b"])
        _group(engine, "Outer", ["Inner"])
        # Wired across both boundaries at once, which routes it through a proxy on each group.
        _connect(engine, "a", "b")
        inner_proxy = _proxy_feeding(engine, "Inner", "b")
        outer_proxy = _proxy_feeding(engine, "Outer", "Inner", inner_proxy)

        assert _sources(engine, "b") == [
            _source(
                "a",
                via_proxies=[
                    ProxyHop(group_node_name="Inner", parameter_name=inner_proxy, placed_group_node_name=None),
                    ProxyHop(group_node_name="Outer", parameter_name=outer_proxy, placed_group_node_name=None),
                ],
            )
        ]

    def test_a_wire_out_of_a_group_resolves_to_the_member(self, engine: Engine) -> None:
        _node(engine, "a")
        _node(engine, "b")
        _connect(engine, "a", "b")
        _group(engine, "G", ["a"])

        (found,) = _sources(engine, "b")

        assert found.source_node_name == "a"
        assert found.source_parameter_name == "out"
        assert [hop.group_node_name for hop in found.via_proxies] == ["G"]
        assert found.value_set_on_proxy is False

    def test_a_proxy_with_no_wire_into_it_is_the_source_with_its_value(self, engine: Engine) -> None:
        _node(engine, "a")
        _node(engine, "b")
        _connect(engine, "a", "b")
        _group(engine, "G", ["b"])
        proxy = _proxy_feeding(engine, "G", "b")
        deleted = engine.handle_request(
            DeleteConnectionRequest(
                source_node_name="a",
                source_parameter_name="out",
                target_node_name="G",
                target_parameter_name=proxy,
            )
        )
        assert isinstance(deleted, DeleteConnectionResultSuccess), deleted

        assert _sources(engine, "b") == [_source("G", source_parameter_name=proxy, value_set_on_proxy=True)]

    def test_a_groups_own_parameter_wired_from_inside_is_not_a_proxy(self, engine: Engine) -> None:
        _node(engine, "member")
        _node(engine, "after")
        _group(engine, "Collect", ["member"], node_type="_CollectingGroupNode")
        _connect(engine, "member", "Collect", target_parameter="collected")
        _connect(engine, "Collect", "after", source_parameter="collected")

        # The group makes "collected" itself, so the group is the source, not the member wired into it.
        assert _sources(engine, "after") == [_source("Collect", source_parameter_name="collected")]

    def test_a_group_that_counts_its_own_parameter_as_a_proxy_resolves_through_it(self, engine: Engine) -> None:
        _node(engine, "member")
        _node(engine, "after")
        _group(engine, "Forward", ["member"], node_type="_ForwardingGroupNode")
        _connect(engine, "member", "Forward", target_parameter="collected")
        _connect(engine, "Forward", "after", source_parameter="collected")

        assert _sources(engine, "after") == [
            _source(
                "member",
                via_proxies=[
                    ProxyHop(group_node_name="Forward", parameter_name="collected", placed_group_node_name=None)
                ],
            )
        ]

    def test_every_input_of_a_group_leaves_out_its_proxies(self, engine: Engine) -> None:
        _node(engine, "a")
        _node(engine, "member")
        _connect(engine, "a", "member")
        _group(engine, "Collect", ["member"], node_type="_CollectingGroupNode")
        _connect(engine, "member", "Collect", target_parameter="collected")

        assert _sources(engine, "Collect", parameter_name=None) == [
            _source("member", target_parameter_name="collected")
        ]

    def test_every_input_of_a_group_includes_the_rows_of_its_own_list(self, engine: Engine) -> None:
        _node(engine, "member")
        _group(engine, "Listing", ["member"], node_type="_ListingGroupNode")
        group = engine.node_manager.get_node_by_name("Listing")
        listed = group.get_parameter_by_name("listed")
        assert isinstance(listed, ParameterList)
        (row,) = listed.get_child_parameters()
        _connect(engine, "member", "Listing", target_parameter=row.name)

        assert _sources(engine, "Listing", parameter_name=None) == [_source("member", target_parameter_name=row.name)]

    def test_every_input_of_a_node_lists_each_wire_under_its_input(self, engine: Engine) -> None:
        _node(engine, "a")
        _node(engine, "c")
        _node(engine, "b")
        _connect(engine, "a", "b")
        _connect(engine, "c", "b", target_parameter="other")

        assert _sources(engine, "b", parameter_name=None) == [
            _source("a"),
            _source("c", target_parameter_name="other"),
        ]

    def test_two_groups_whose_proxies_feed_each_other_end_the_walk(self, engine: Engine) -> None:
        _node(engine, "a")
        _node(engine, "b")
        _node(engine, "c")
        _node(engine, "d")
        _connect(engine, "a", "b")
        _connect(engine, "c", "d")
        _group(engine, "G1", ["b"])
        _group(engine, "G2", ["d"])
        g1_proxy = _proxy_feeding(engine, "G1", "b")
        g2_proxy = _proxy_feeding(engine, "G2", "d")
        for source_node, target_node, proxy in (("a", "G1", g1_proxy), ("c", "G2", g2_proxy)):
            deleted = engine.handle_request(
                DeleteConnectionRequest(
                    source_node_name=source_node,
                    source_parameter_name="out",
                    target_node_name=target_node,
                    target_parameter_name=proxy,
                )
            )
            assert isinstance(deleted, DeleteConnectionResultSuccess), deleted
        _connect(engine, "G2", "G1", source_parameter=g2_proxy, target_parameter=g1_proxy)
        _connect(engine, "G1", "G2", source_parameter=g1_proxy, target_parameter=g2_proxy)

        assert _sources(engine, "b") == []

    def test_an_unknown_node_fails_naming_it(self, engine: Engine) -> None:
        result = engine.handle_request(GetParameterSourcesRequest(node_name="missing", parameter_name="prompt"))

        assert isinstance(result, GetParameterSourcesResultFailure), result
        assert "'missing'" in str(result.result_details)

    def test_an_unknown_parameter_fails_naming_it(self, engine: Engine) -> None:
        _node(engine, "b")

        result = engine.handle_request(GetParameterSourcesRequest(node_name="b", parameter_name="missing"))

        assert isinstance(result, GetParameterSourcesResultFailure), result
        assert "'missing'" in str(result.result_details)


def _iteration_flow(engine: Engine, name: str, owner_flow_name: str) -> str:
    created = engine.handle_request(
        CreateFlowRequest(parent_flow_name=owner_flow_name, flow_name=name, set_as_new_context=False)
    )
    assert isinstance(created, CreateFlowResultSuccess), created
    engine.flow_manager.record_iteration_flow_owner(engine.current_workflow(), created.flow_name, owner_flow_name)
    return created.flow_name


def _record_pass(
    engine: Engine, flow_name: str, loop_node_name: str, copied_from: dict[str, str], engine_node_names: set[str]
) -> None:
    engine.flow_manager.record_iteration_flow_pass(
        engine.current_workflow(),
        flow_name,
        IterationPass(
            loop_pass=LoopPass(loop_node_name=loop_node_name, index=1, count=2, item="item 1"),
            scope=LoopBodyScope(
                canvas_node_names=copied_from,
                engine_node_names=frozenset(engine_node_names),
                copied_from=copied_from,
            ),
        ),
    )


@pytest.mark.usefixtures("library")
class TestLoopPasses:
    """A pass runs copies of the loop's body in an iteration flow; its Start node feeds them values from outside."""

    def test_a_copy_fed_by_the_passes_start_node_resolves_to_what_feeds_the_canvas_node(self, engine: Engine) -> None:
        _node(engine, "Upstream")
        _node(engine, "Body")
        _connect(engine, "Upstream", "Body")
        iteration = _iteration_flow(engine, "iteration", "main")
        _node(engine, "Start_1", flow_name=iteration)
        _node(engine, "Body_1", flow_name=iteration)
        _connect(engine, "Start_1", "Body_1")
        _record_pass(engine, iteration, "ForEach", {"Body_1": "Body"}, {"Start_1"})

        assert _sources(engine, "Body_1") == [_source("Upstream")]

    def test_a_copy_fed_by_another_copy_names_the_placed_node(self, engine: Engine) -> None:
        iteration = _iteration_flow(engine, "iteration", "main")
        _node(engine, "Prompt_1", flow_name=iteration)
        _node(engine, "Body_1", flow_name=iteration)
        _connect(engine, "Prompt_1", "Body_1")
        _record_pass(engine, iteration, "ForEach", {"Prompt_1": "Prompt", "Body_1": "Body"}, set())

        assert _sources(engine, "Body_1") == [replace(_source("Prompt_1"), placed_source_node_name="Prompt")]

    def test_a_nested_copy_resolves_out_through_each_pass(self, engine: Engine) -> None:
        _node(engine, "Upstream")
        _node(engine, "Body")
        _connect(engine, "Upstream", "Body")
        outer = _iteration_flow(engine, "outer", "main")
        _node(engine, "Start_1", flow_name=outer)
        _node(engine, "Body_1", flow_name=outer)
        _connect(engine, "Start_1", "Body_1")
        _record_pass(engine, outer, "Outer", {"Body_1": "Body"}, {"Start_1"})
        inner = _iteration_flow(engine, "inner", outer)
        _node(engine, "Start_2", flow_name=inner)
        _node(engine, "Body_2", flow_name=inner)
        _connect(engine, "Start_2", "Body_2")
        _record_pass(engine, inner, "Inner", {"Body_2": "Body_1"}, {"Start_2"})

        assert _sources(engine, "Body_2") == [_source("Upstream")]

    def test_a_copy_whose_original_is_gone_keeps_the_start_node_and_warns(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        iteration = _iteration_flow(engine, "iteration", "main")
        _node(engine, "Start_1", flow_name=iteration)
        _node(engine, "Body_1", flow_name=iteration)
        _connect(engine, "Start_1", "Body_1")
        _record_pass(engine, iteration, "ForEach", {"Body_1": "Body"}, {"Start_1"})

        with caplog.at_level(logging.WARNING):
            found = _sources(engine, "Body_1")

        assert found == [_source("Start_1")]
        assert "'Body', which it was copied from, no longer exists" in caplog.text

    def test_a_copy_the_pass_names_no_original_for_keeps_the_start_node_and_warns(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        iteration = _iteration_flow(engine, "iteration", "main")
        _node(engine, "Start_1", flow_name=iteration)
        _node(engine, "Body_1", flow_name=iteration)
        _connect(engine, "Start_1", "Body_1")
        _record_pass(engine, iteration, "ForEach", {}, {"Start_1"})

        with caplog.at_level(logging.WARNING):
            found = _sources(engine, "Body_1")

        assert found == [_source("Start_1")]
        assert "the pass names no node it was copied from" in caplog.text

    def test_a_copy_whose_original_lacks_the_input_keeps_the_start_node_and_warns(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The original is a group, which has no "prompt" input of its own.
        _node(engine, "Body", node_type="_GroupNode")
        iteration = _iteration_flow(engine, "iteration", "main")
        _node(engine, "Start_1", flow_name=iteration)
        _node(engine, "Body_1", flow_name=iteration)
        _connect(engine, "Start_1", "Body_1")
        _record_pass(engine, iteration, "ForEach", {"Body_1": "Body"}, {"Start_1"})

        with caplog.at_level(logging.WARNING):
            found = _sources(engine, "Body_1")

        assert found == [_source("Start_1")]
        assert "'Body', which it was copied from, has no such parameter" in caplog.text
