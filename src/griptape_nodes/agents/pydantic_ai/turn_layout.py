"""Arrange the nodes a chat agent adds to a workflow, leaving every other node where it is.

A snapshot records each node in the flow by identity: the object itself, compared with `is`, so a node
deleted and recreated under the same name counts as new. It also keeps where the node sat, its size,
its group, and what it was wired to. Diffing two snapshots says which nodes a turn added.

The snapshot and its diffs are pure. `TurnLayout` holds one turn's snapshots and asks the engine to arrange
what is new.

Lives beside the other agent toolsets rather than in `agent_manager.py`: it is the agent's view of what a
turn changed, and keeping it here leaves the manager to run turns.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple

from griptape_nodes.exe_types.node_groups import BaseNodeGroup
from griptape_nodes.retained_mode.events.flow_events import AutoLayoutFlowRequest
from griptape_nodes.retained_mode.managers.group_geometry import (
    group_depth,
    node_absolute_position,
    node_canvas_size,
    node_position,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from griptape_nodes.exe_types.connections import Connections
    from griptape_nodes.exe_types.flow import ControlFlow
    from griptape_nodes.exe_types.node_types import BaseNode
    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.managers.flow_layout import BoxSize, CanvasPoint
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

logger = logging.getLogger("griptape_nodes")


class Endpoint(NamedTuple):
    """One end of a wire: a node and the name of its parameter. Nodes compare by identity."""

    node: BaseNode
    parameter: str


@dataclass(frozen=True)
class NodeState:
    """A node as a snapshot saw it.

    Attributes:
        node: The node itself. Holding it keeps it alive, so two states compare by identity.
        position: The stored position, relative to the node's group when it has one; None when it has none.
        absolute: Where the node's top-left corner is on the canvas.
        size: The size it takes on the canvas.
        parent_group: The group it is in, or None at the top level.
        incoming: The far ends of the wires feeding it.
        outgoing: The far ends of the wires it feeds.
    """

    node: BaseNode
    position: CanvasPoint | None
    absolute: CanvasPoint
    size: BoxSize
    parent_group: BaseNodeGroup | None
    incoming: frozenset[Endpoint]
    outgoing: frozenset[Endpoint]


@dataclass(frozen=True)
class FlowSnapshot:
    """The nodes of one flow, the members of its groups included, at one moment.

    Attributes:
        flow_name: The flow; None when the workflow had no flow yet, so every node in the flow made later is new.
        nodes: Each node's state.
    """

    flow_name: str | None
    nodes: tuple[NodeState, ...]

    def contains(self, node: BaseNode) -> bool:
        """Whether this exact node object is in the snapshot; another node with its name doesn't count."""
        return any(state.node is node for state in self.nodes)


def take_snapshot(flow: ControlFlow, connections: Connections) -> FlowSnapshot:
    """The nodes of `flow` and, at any depth, the members of its groups, with the wires among them."""
    nodes = nodes_with_group_members(flow.nodes)
    node_ids = {id(node) for node in nodes}
    incoming: dict[int, set[Endpoint]] = {}
    outgoing: dict[int, set[Endpoint]] = {}
    for connection in connections.connections.values():
        source = connection.source_node
        target = connection.target_node
        if id(source) not in node_ids or id(target) not in node_ids:
            continue
        incoming.setdefault(id(target), set()).add(Endpoint(source, connection.source_parameter.name))
        outgoing.setdefault(id(source), set()).add(Endpoint(target, connection.target_parameter.name))

    states = tuple(
        NodeState(
            node=node,
            position=node_position(node),
            absolute=node_absolute_position(node),
            size=node_canvas_size(node),
            parent_group=_parent_group(node),
            incoming=frozenset(incoming.get(id(node), ())),
            outgoing=frozenset(outgoing.get(id(node), ())),
        )
        for node in nodes
    )
    return FlowSnapshot(flow_name=flow.name, nodes=states)


def created_nodes(before: FlowSnapshot, after: FlowSnapshot) -> list[NodeState]:
    """The nodes in `after` that `before` does not hold, by identity."""
    return [state for state in after.nodes if not before.contains(state.node)]


def removed_nodes(before: FlowSnapshot, after: FlowSnapshot) -> list[NodeState]:
    """The nodes in `before` that `after` no longer holds, by identity, as `before` last saw them."""
    return [state for state in before.nodes if not after.contains(state.node)]


def nodes_with_group_members(nodes: Mapping[str, BaseNode]) -> list[BaseNode]:
    """`nodes` plus, at any depth, the members of the groups among them, each once.

    A subflow group's members live in the group's own subflow, so a flow's `nodes` alone misses them.
    """
    found: list[BaseNode] = []
    seen: set[int] = set()
    pending = list(nodes.values())
    while pending:
        node = pending.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        found.append(node)
        if isinstance(node, BaseNodeGroup):
            pending.extend(node.nodes.values())
    return found


def _parent_group(node: BaseNode) -> BaseNodeGroup | None:
    group = node.parent_group
    if isinstance(group, BaseNodeGroup):
        return group
    return None


class TurnLayout:
    """One chat turn's view of a flow: what it held when the turn started, and arranging what the turn added."""

    def __init__(self, engine: Engine, workflow: WorkflowRuntime, start: FlowSnapshot) -> None:
        self._engine = engine
        self._workflow = workflow
        self._start = start

    @property
    def start(self) -> FlowSnapshot:
        """The flow as the turn found it."""
        return self._start

    async def arrange_new_nodes(self) -> None:
        """Arrange the nodes added since the turn started, leaving every other node where it is.

        Does nothing when the flow is gone or no node is new. New nodes inside a group are arranged inside it
        and the group grows to hold them. Every member of a new group is arranged, and the group is fitted to
        them. New top-level nodes, new groups included, are arranged around the nodes already there.
        A layout failure is only logged: the run's result stays what the agent did.
        """
        flow = self._flow()
        if flow is None:
            return
        after = take_snapshot(flow, self._workflow.flows.connections)
        new_nodes = created_nodes(self._start, after)
        if not new_nodes:
            return
        await self._lay_out(flow.name, [state.node for state in new_nodes])

    def _flow(self) -> ControlFlow | None:
        """The flow the turn works in: the one it started in, else the current one; None when there is none."""
        if not self._workflow.context.has_current_flow():
            return None
        flow_name = self._start.flow_name
        if flow_name is None:
            flow_name = self._workflow.context.get_current_flow().name
        try:
            return self._engine.flow_manager.get_flow_by_name_in(self._workflow, flow_name)
        except KeyError:
            logger.info("Did not arrange the chat's new nodes because flow '%s' no longer exists.", flow_name)
            return None

    async def _lay_out(self, flow_name: str, new_nodes: Iterable[BaseNode]) -> None:
        """Arrange `new_nodes`: inside their groups first, deepest group first, then at the top level."""
        # Each group gets its final size before the boxes holding it are arranged. A group made this turn
        # gets every member arranged, existing nodes the agent grouped included: they still sit where the
        # old flow had them, spread across columns that belonged to other nodes.
        names_by_group: dict[str, set[str]] = {}
        groups: dict[str, BaseNodeGroup] = {}
        top_level_names: list[str] = []
        for node in new_nodes:
            group = _parent_group(node)
            if group is None:
                top_level_names.append(node.name)
            else:
                groups[group.name] = group
                names_by_group.setdefault(group.name, set()).add(node.name)
            if isinstance(node, BaseNodeGroup) and node.nodes:
                groups[node.name] = node
                names_by_group.setdefault(node.name, set()).update(node.nodes)
        for group in sorted(groups.values(), key=lambda group: (-group_depth(group), group.name)):
            names = sorted(names_by_group[group.name])
            member_flow_name = self._workflow.nodes.name_to_parent_flow_name.get(names[0], flow_name)
            await self._request_layout(member_flow_name, names)

        # A new group is one box, and its members move with it because their positions are relative to it.
        if top_level_names:
            await self._request_layout(flow_name, sorted(top_level_names))

    async def _request_layout(self, flow_name: str, node_names: Sequence[str]) -> None:
        """Ask for `node_names` in `flow_name` to be arranged; a failure is only logged."""
        result = await self._workflow.ahandle_request(
            AutoLayoutFlowRequest(flow_name=flow_name, node_names=list(node_names))
        )
        if result.failed():
            logger.warning(
                "Attempted to arrange the nodes the chat added to flow '%s'. Failed because: %s",
                flow_name,
                result.result_details,
            )

    @classmethod
    def begin(cls, engine: Engine, workflow: WorkflowRuntime | None) -> TurnLayout | None:
        """Snapshot `workflow`'s current flow at the start of a turn; None when the turn has no workflow."""
        if workflow is None:
            return None
        if not workflow.context.has_current_flow():
            return cls(engine, workflow, FlowSnapshot(flow_name=None, nodes=()))
        flow = workflow.context.get_current_flow()
        return cls(engine, workflow, take_snapshot(flow, workflow.flows.connections))
