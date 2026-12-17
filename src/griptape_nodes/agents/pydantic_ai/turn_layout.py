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

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple

from pydantic_ai.toolsets import WrapperToolset

from griptape_nodes.exe_types.node_groups import BaseNodeGroup
from griptape_nodes.retained_mode.events.flow_events import AutoLayoutFlowRequest
from griptape_nodes.retained_mode.events.node_events import SetNodeMetadataRequest
from griptape_nodes.retained_mode.managers.flow.canvas_layout import find_layout_problems, read_canvas_scene
from griptape_nodes.retained_mode.managers.flow_layout import PlacedBox
from griptape_nodes.retained_mode.managers.group_geometry import (
    group_depth,
    node_absolute_position,
    node_canvas_size,
    node_position,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from pydantic_ai import RunContext
    from pydantic_ai.toolsets import ToolsetTool

    from griptape_nodes.exe_types.connections import Connections
    from griptape_nodes.exe_types.flow import ControlFlow
    from griptape_nodes.exe_types.node_types import BaseNode
    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.managers.flow_layout import BoxSize, CanvasPoint
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

logger = logging.getLogger("griptape_nodes")

# Nodes named in the sentence about layout problems; the rest are counted.
MAX_NAMED_NODES = 5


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


@dataclass(frozen=True)
class Replacement:
    """A node created to take the place of one that was deleted, wired where the deleted one was."""

    created: NodeState
    removed: NodeState


class _Peer(NamedTuple):
    """The far end of one wire, and whether the node feeds it (True) or is fed by it (False)."""

    feeds: bool
    endpoint: Endpoint


@dataclass(frozen=True)
class _Candidate:
    replacement: Replacement
    shared: int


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


def match_replacements(
    removed: Sequence[NodeState], created: Sequence[NodeState], after: FlowSnapshot
) -> list[Replacement]:
    """Pair each removed node with the created node that took over its wires, if one did.

    A created node replaces a removed one when both sit in the same group, or both at the top level, and the
    created node is wired to at least one of the same parameters of nodes still in `after`. Pairs are made by
    how many wires they share, most first, so the order nodes were deleted and created in doesn't matter.
    Groups are never paired.
    """
    candidates: list[_Candidate] = []
    for old in removed:
        if isinstance(old.node, BaseNodeGroup):
            continue
        old_peers = _peers(old, after)
        if not old_peers:
            continue
        for new in created:
            if isinstance(new.node, BaseNodeGroup) or new.parent_group is not old.parent_group:
                continue
            shared = len(old_peers & _peers(new, after))
            if shared == 0:
                continue
            candidates.append(_Candidate(shared=shared, replacement=Replacement(created=new, removed=old)))

    candidates.sort(key=lambda c: (-c.shared, c.replacement.removed.node.name, c.replacement.created.node.name))
    paired: list[Replacement] = []
    used: set[int] = set()
    for candidate in candidates:
        replacement = candidate.replacement
        if id(replacement.removed.node) in used or id(replacement.created.node) in used:
            continue
        used.add(id(replacement.removed.node))
        used.add(id(replacement.created.node))
        paired.append(replacement)
    return paired


def old_spot_box(replacement: Replacement) -> PlacedBox | None:
    """The canvas box the created node takes at the removed node's position; None when that node had no position.

    The position is kept relative to the group, so a group that moved since takes the spot with it.
    """
    position = replacement.removed.position
    if position is None:
        return None
    origin_x = 0.0
    origin_y = 0.0
    group = replacement.created.parent_group
    if group is not None:
        group_origin = node_absolute_position(group)
        origin_x = group_origin.x
        origin_y = group_origin.y
    size = replacement.created.size
    return PlacedBox(
        name=replacement.created.node.name,
        x=origin_x + position.x,
        y=origin_y + position.y,
        width=size.width,
        height=size.height,
    )


def old_spot_is_clear(replacement: Replacement, after: FlowSnapshot, created: Sequence[NodeState]) -> bool:
    """Whether the created node fits at the removed node's position without covering a node already there.

    Only nodes at the same level count: the ones in the same group, or at the top level. The other nodes
    created this time don't count; they are arranged around it afterwards.
    """
    box = old_spot_box(replacement)
    if box is None:
        return False
    group = replacement.created.parent_group
    for state in after.nodes:
        if state.parent_group is not group:
            continue
        if any(state.node is new.node for new in created):
            continue
        neighbour = PlacedBox(
            name=state.node.name,
            x=state.absolute.x,
            y=state.absolute.y,
            width=state.size.width,
            height=state.size.height,
        )
        if box.overlaps(neighbour):
            return False
    return True


def describe_layout_problems(node_names: Sequence[str]) -> str:
    """The sentence added to the agent's reply when nodes it added still overlap others or leave their group."""
    shown = ", ".join(node_names[:MAX_NAMED_NODES])
    hidden_count = len(node_names) - MAX_NAMED_NODES
    if hidden_count > 0:
        shown = f"{shown} and {hidden_count} more"
    return (
        f"Some of the nodes I added still overlap other nodes or stick out of their group on the canvas ({shown}), "
        "so you may want to move them."
    )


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


def _peers(state: NodeState, after: FlowSnapshot) -> set[_Peer]:
    """The far ends of `state`'s wires that are still in `after`, each marked with the wire's direction."""
    peers = {_Peer(feeds=False, endpoint=endpoint) for endpoint in state.incoming}
    peers.update(_Peer(feeds=True, endpoint=endpoint) for endpoint in state.outgoing)
    return {peer for peer in peers if after.contains(peer.endpoint.node)}


class TurnLayout:
    """One chat turn's view of a flow, and arranging the nodes the turn adds.

    Each pass arranges what is new since the previous pass, then remembers the flow as it left it. A node
    that replaces one deleted this turn takes the deleted node's spot when it fits there.
    """

    def __init__(self, engine: Engine, workflow: WorkflowRuntime, start: FlowSnapshot) -> None:
        self._engine = engine
        self._workflow = workflow
        self._start = start
        self._last = start
        # Nodes deleted this turn that no node has replaced yet, by id; holding the state keeps the id unique.
        self._removed: dict[int, NodeState] = {}
        # Tool calls can run in parallel; each pass must see the snapshot the previous one left.
        self._lock = asyncio.Lock()

    @property
    def start(self) -> FlowSnapshot:
        """The flow as the turn found it."""
        return self._start

    async def arrange_new_nodes(self) -> None:
        """Arrange the nodes added since the previous pass, leaving every other node where it is.

        Does nothing when the flow is gone or no node is new. A new node that took over the wires of a node
        deleted this turn goes where that node was, unless it would cover a neighbour there. Other new nodes
        inside a group are arranged inside it and the group grows to hold them. Every member of a new group
        is arranged, and the group is fitted to them. New top-level nodes, new groups included, are arranged
        around the nodes already there.
        Never raises: a failure is logged, and the next pass tries those nodes again, so the run's result
        stays what the agent did.
        """
        async with self._lock:
            # Arranging is a courtesy on top of what the agent did. Whatever goes wrong in it must not fail the
            # agent's tool call or its turn, so this one place catches everything and logs it.
            try:
                await self._arrange()
            except Exception:
                logger.exception("Attempted to arrange the nodes the chat added. Failed; they stay where they are.")

    def layout_problems_note(self) -> str | None:
        """One sentence for the end of the agent's reply when nodes added this turn overlap others or leave their group.

        None when the turn's nodes have no layout problems, the flow is gone, or the check fails (logged).
        """
        try:
            names = self._new_nodes_with_problems()
        except Exception:
            # Same reason as in arrange_new_nodes: a failed check must not fail the turn.
            logger.exception("Attempted to check the layout of the nodes the chat added. Failed.")
            return None
        if not names:
            return None
        return describe_layout_problems(names)

    async def _arrange(self) -> None:
        flow = self._flow()
        if flow is None:
            return
        after = take_snapshot(flow, self._workflow.flows.connections)
        removed = dict(self._removed)
        for state in removed_nodes(self._last, after):
            removed[id(state.node)] = state
        new_nodes = created_nodes(self._last, after)
        if not new_nodes:
            self._removed = removed
            self._last = after
            return

        in_old_spot: list[BaseNode] = []
        succeeded = True
        for replacement in match_replacements(list(removed.values()), new_nodes, after):
            if not old_spot_is_clear(replacement, after, new_nodes):
                continue
            if not await self._move_to_old_spot(replacement):
                succeeded = False
                continue
            in_old_spot.append(replacement.created.node)
            del removed[id(replacement.removed.node)]
        rest = [state.node for state in new_nodes if all(state.node is not node for node in in_old_spot)]
        if not await self._lay_out(flow.name, rest):
            succeeded = False
        if not succeeded:
            return
        self._removed = removed
        self._last = take_snapshot(flow, self._workflow.flows.connections)

    def _new_nodes_with_problems(self) -> list[str]:
        """Names of the nodes added this turn that the canvas layout check finds a problem with."""
        flow = self._flow()
        if flow is None:
            return []
        connections = self._workflow.flows.connections
        new_names = {state.node.name for state in created_nodes(self._start, take_snapshot(flow, connections))}
        problems = find_layout_problems(read_canvas_scene(flow, connections).boxes)
        involved: set[str] = set()
        for problem in problems:
            involved.update(name for name in problem.node_names if name in new_names)
        return sorted(involved)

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

    async def _move_to_old_spot(self, replacement: Replacement) -> bool:
        """Put the created node at the removed node's position; a group holding it grows to fit. False on failure."""
        position = replacement.removed.position
        if position is None:
            return False
        node = replacement.created.node
        result = await self._workflow.ahandle_request(
            SetNodeMetadataRequest(node_name=node.name, metadata={"position": {"x": position.x, "y": position.y}})
        )
        if result.failed():
            logger.warning(
                "Attempted to put Node '%s' where the Node it replaced was. Failed because: %s",
                node.name,
                result.result_details,
            )
            return False
        group = replacement.created.parent_group
        if group is not None:
            self._engine.node_manager.fit_group(self._workflow, group)
        return True

    async def _lay_out(self, flow_name: str, new_nodes: Iterable[BaseNode]) -> bool:
        """Arrange `new_nodes`: inside their groups first, deepest group first, then at the top level.

        Returns False when a layout request failed.
        """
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
        succeeded = True
        for group in sorted(groups.values(), key=lambda group: (-group_depth(group), group.name)):
            names = sorted(names_by_group[group.name])
            member_flow_name = self._workflow.nodes.name_to_parent_flow_name.get(names[0], flow_name)
            if not await self._request_layout(member_flow_name, names):
                succeeded = False

        # A new group is one box, and its members move with it because their positions are relative to it.
        if top_level_names and not await self._request_layout(flow_name, sorted(top_level_names)):
            succeeded = False
        return succeeded

    async def _request_layout(self, flow_name: str, node_names: Sequence[str]) -> bool:
        """Ask for `node_names` in `flow_name` to be arranged; a failure is logged and returns False."""
        result = await self._workflow.ahandle_request(
            AutoLayoutFlowRequest(flow_name=flow_name, node_names=list(node_names))
        )
        if result.failed():
            logger.warning(
                "Attempted to arrange the nodes the chat added to flow '%s'. Failed because: %s",
                flow_name,
                result.result_details,
            )
            return False
        return True

    @classmethod
    def begin(cls, engine: Engine, workflow: WorkflowRuntime | None) -> TurnLayout | None:
        """Snapshot `workflow`'s current flow at the start of a turn; None when the turn has no workflow."""
        if workflow is None:
            return None
        if not workflow.context.has_current_flow():
            return cls(engine, workflow, FlowSnapshot(flow_name=None, nodes=()))
        flow = workflow.context.get_current_flow()
        return cls(engine, workflow, take_snapshot(flow, workflow.flows.connections))


@dataclass
class ArrangeAfterCallsToolset(WrapperToolset[Any]):
    """Wraps the engine's tools so the nodes each call adds are arranged as soon as it returns.

    The agent's next layout check or `view_canvas` then sees the layout the user will see, and can fix what it
    caused. A call that adds nothing sends no layout request. A call that fails still has the nodes it made
    before failing arranged.
    """

    turn_layout: TurnLayout

    async def call_tool(
        self, name: str, tool_args: dict[str, Any], ctx: RunContext[Any], tool: ToolsetTool[Any]
    ) -> Any:
        try:
            result = await self.wrapped.call_tool(name, tool_args, ctx, tool)
        except Exception:
            await self.turn_layout.arrange_new_nodes()
            raise
        await self.turn_layout.arrange_new_nodes()
        return result
