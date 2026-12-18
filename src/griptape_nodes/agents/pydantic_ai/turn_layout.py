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
import functools
import logging
import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple

from pydantic_ai.toolsets import WrapperToolset

from griptape_nodes.exe_types.flow import ControlFlow
from griptape_nodes.exe_types.node_groups import BaseNodeGroup
from griptape_nodes.exe_types.node_types import BaseNode
from griptape_nodes.retained_mode.events.flow_events import AutoLayoutFlowRequest
from griptape_nodes.retained_mode.events.node_events import SetNodeMetadataRequest
from griptape_nodes.retained_mode.managers.flow.canvas_layout import find_layout_problems, read_canvas_scene
from griptape_nodes.retained_mode.managers.flow_layout import (
    CanvasPoint,
    PlacedBox,
    measured_size,
    nearest_clear_spot,
    point_from_metadata,
)
from griptape_nodes.retained_mode.managers.group_geometry import (
    group_depth,
    node_absolute_position,
    node_canvas_size,
    node_position,
    node_size_is_estimated,
)
from griptape_nodes.retained_mode.runtime.binding import bound_workflow

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence

    from pydantic_ai import RunContext
    from pydantic_ai.toolsets import ToolsetTool

    from griptape_nodes.exe_types.connections import Connections
    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.events.base_events import ResultPayload
    from griptape_nodes.retained_mode.managers.flow_layout import BoxSize
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

logger = logging.getLogger("griptape_nodes")

# Nodes named in the sentence about layout problems; the rest are counted.
MAX_NAMED_NODES = 5
# Space kept free around a replacement that doesn't fit in the old node's spot. Smaller than the
# PLACEMENT_CLEARANCE new nodes get: the replacement goes back into its own spot, and the neighbours
# were already that close to the node it replaces.
REPLACEMENT_CLEARANCE = 24.0
# How long a finished turn keeps watching for the editor's first measurement of the nodes it placed,
# unless the next turn on the workflow starts first.
LISTEN_AFTER_TURN_SECONDS = 30.0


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
        flow_name: The flow's name when the snapshot was taken; None when the workflow had no flow yet, so every
            node in the flow made later is new.
        nodes: Each node's state.
        flow: The flow object itself, so a flow renamed during the turn is still found; None with no flow.
    """

    flow_name: str | None
    nodes: tuple[NodeState, ...]
    flow: ControlFlow | None = None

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


@dataclass(frozen=True)
class _Placement:
    """A node a pass placed, as that pass left it.

    Attributes:
        state: The node where the engine put it, with the wires it had then.
        anchored: Whether it was wired to a node the turn didn't make. One that wasn't went where nothing
            ties it to, so it is placed again once it is wired.
        size_estimated: Whether it was placed by an estimated size, because the editor hadn't measured it.
        earlier_positions: The positions the node had before the engine moved it this turn.
        unpositioned: Whether it had no position before the engine first placed it.
    """

    state: NodeState
    anchored: bool
    size_estimated: bool = False
    earlier_positions: frozenset[CanvasPoint] = field(default_factory=frozenset)
    unpositioned: bool = False


@dataclass(frozen=True)
class _SizeWrite:
    """A metadata write that gave a node the engine placed its first measured size."""

    node: BaseNode
    position: CanvasPoint | None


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
    return FlowSnapshot(flow_name=flow.name, nodes=states, flow=flow)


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
        if box.overlaps(_state_box(state)):
            return False
    return True


def spot_near_old_spot(replacement: Replacement, after: FlowSnapshot, created: Sequence[NodeState]) -> PlacedBox | None:
    """The clear canvas box nearest the removed node's position, for a replacement that doesn't fit there.

    Searched with `flow_layout.nearest_clear_spot`, with the other nodes at the same level as obstacles; the
    other nodes created this time don't count. A spot that keeps REPLACEMENT_CLEARANCE from every neighbour
    wins when it is no further from the old spot than the node grew. Otherwise the nearer of it and the
    nearest spot that only avoids covering a neighbour. The forward and backward rule for new nodes doesn't apply: the
    old spot already says where the node belongs. None when the removed node had no position or no spot
    was found.
    """
    target = old_spot_box(replacement)
    if target is None:
        return None
    group = replacement.created.parent_group
    created_ids = {id(state.node) for state in created}
    neighbours = [
        _state_box(state) for state in after.nodes if state.parent_group is group and id(state.node) not in created_ids
    ]
    roomy = nearest_clear_spot(
        target, [box.inflated(REPLACEMENT_CLEARANCE, REPLACEMENT_CLEARANCE) for box in neighbours]
    )
    # A node that grew by G has to move about G when its neighbours are tight; further than that leaves its column.
    if roomy is not None and _distance(roomy, target) <= max(_growth(replacement), REPLACEMENT_CLEARANCE):
        return roomy
    tight = nearest_clear_spot(target, neighbours)
    if roomy is None:
        return tight
    if tight is None:
        return roomy
    if _distance(tight, target) < _distance(roomy, target):
        return tight
    return roomy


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


def _replacement_position(
    replacement: Replacement, after: FlowSnapshot, created: Sequence[NodeState]
) -> CanvasPoint | None:
    """Where to store the created node's position: the old spot when clear, else the nearest clear spot.

    None when neither works, so the node is arranged like any other new node.
    """
    if old_spot_is_clear(replacement, after, created):
        return replacement.removed.position
    spot = spot_near_old_spot(replacement, after, created)
    if spot is None:
        return None
    return _relative_to_group(spot, replacement.created.parent_group)


def _wired_set(start: NodeState, by_id: Mapping[int, NodeState], members: set[int]) -> list[NodeState]:
    """`start` and the nodes in `members` wired to it, directly or through each other."""
    found: list[NodeState] = []
    seen = {id(start.node)}
    pending = [start]
    while pending:
        state = pending.pop()
        found.append(state)
        for endpoint in (*state.incoming, *state.outgoing):
            node_id = id(endpoint.node)
            if node_id in seen or node_id not in members:
                continue
            seen.add(node_id)
            pending.append(by_id[node_id])
    return found


def _wired_outside(state: NodeState, turn_ids: set[int]) -> bool:
    """Whether `state`'s node is wired to a node outside `turn_ids`, the nodes the turn made."""
    return any(id(endpoint.node) not in turn_ids for endpoint in (*state.incoming, *state.outgoing))


def _growth(replacement: Replacement) -> float:
    """How much bigger the created node is than the one it replaces, in its larger direction; 0 when smaller."""
    width_growth = replacement.created.size.width - replacement.removed.size.width
    height_growth = replacement.created.size.height - replacement.removed.size.height
    return max(width_growth, height_growth, 0.0)


def _distance(spot: PlacedBox, target: PlacedBox) -> float:
    return math.hypot(spot.x - target.x, spot.y - target.y)


def _gap(first: CanvasPoint, second: CanvasPoint) -> float:
    return math.hypot(first.x - second.x, first.y - second.y)


def _state_box(state: NodeState) -> PlacedBox:
    return PlacedBox(
        name=state.node.name,
        x=state.absolute.x,
        y=state.absolute.y,
        width=state.size.width,
        height=state.size.height,
    )


def _relative_to_group(spot: PlacedBox, group: BaseNodeGroup | None) -> CanvasPoint:
    """`spot`'s top-left as a stored position: relative to `group` when there is one, else on the canvas."""
    if group is None:
        return CanvasPoint(x=spot.x, y=spot.y)
    origin = node_absolute_position(group)
    return CanvasPoint(x=spot.x - origin.x, y=spot.y - origin.y)


class TurnLayout:
    """One chat turn's view of a flow, and arranging the nodes the turn adds.

    Each pass arranges what is new since the previous pass, then remembers the flow as it left it. A node
    that replaces one deleted this turn takes the deleted node's spot when it fits there, else the nearest
    clear spot. A node placed before it had wires to the user's nodes is placed again once it has them. The
    turn's last pass places again the new nodes that overlap something, since the editor may have measured
    them after they were placed by an estimated size. A node someone moved after the engine placed it is
    never placed again.
    """

    def __init__(self, engine: Engine, workflow: WorkflowRuntime, start: FlowSnapshot) -> None:
        self._engine = engine
        self._workflow = workflow
        self._start = start
        self._last = start
        # Nodes deleted this turn that no node has replaced yet, by id; holding the state keeps the id unique.
        self._removed: dict[int, NodeState] = {}
        # The nodes this turn placed, by id, as the pass that placed each one left it.
        self._placed: dict[int, _Placement] = {}
        # The replacements this turn placed, by the created node's id, so placing one again aims at the old spot.
        self._replaced: dict[int, Replacement] = {}
        # Tool calls can run in parallel; each pass must see the snapshot the previous one left.
        self._lock = asyncio.Lock()
        # Watching the editor's size writes. One bound method, so removing the hook finds the object added.
        self._hook = self._on_set_node_metadata
        self._loop: asyncio.AbstractEventLoop | None = None
        self._listening = False
        self._stop_timer: asyncio.TimerHandle | None = None
        self._turn_over = False
        # Nodes whose first measured size has been seen, by id.
        self._measured: set[int] = set()
        self._size_writes: list[_SizeWrite] = []
        self._size_worker: asyncio.Task | None = None

    @property
    def start(self) -> FlowSnapshot:
        """The flow as the turn found it."""
        return self._start

    async def arrange_new_nodes(self) -> None:
        """Arrange the nodes added since the previous pass, leaving every other node where it is.

        Does nothing when the flow is gone and nothing is new. A new node that took over the wires of a node
        deleted this turn goes where that node was, or to the nearest clear spot when it would cover a
        neighbour there. Other new nodes inside a group are arranged inside it and the group grows to hold
        them. Every member of a new group is arranged, and the group is fitted to them. New top-level nodes,
        new groups included, are arranged around the nodes already there. A node an earlier pass placed with
        no wires to the user's nodes is arranged again, with the turn's new nodes wired to it, once it has
        such wires, unless it was moved since.
        Never raises: a failure is logged, and the next pass tries those nodes again, so the run's result
        stays what the agent did.
        """
        await self._never_raise(self._arrange, "Attempted to arrange the nodes the chat added.")

    async def rearrange_new_nodes_with_problems(self) -> None:
        """Arrange again the nodes this turn added that overlap another node or stick out of their group.

        For the end of a turn. A node's size is estimated until the editor measures it, and a node placed by
        its estimate can turn out to cover its neighbours. Only nodes still where the engine put them move.
        Never raises, like `arrange_new_nodes`.
        """
        await self._never_raise(self._rearrange_problems, "Attempted to re-arrange the nodes the chat added.")

    def start_listening(self) -> None:
        """Watch the editor's metadata writes for the first measured size of the nodes this turn places.

        Call from the turn's event loop at its start. A first size write can carry the position the editor
        drew the node at before the engine's move reached it; that position is put back to the engine's. Once
        `end_turn` is called, a node that gets its first size and then overlaps something is arranged again.
        """
        if self._listening:
            return
        self._loop = asyncio.get_running_loop()
        self._engine.event_manager.add_post_dispatch_hook(SetNodeMetadataRequest, self._hook)
        self._listening = True

    def end_turn(self) -> None:
        """Mark the turn finished, and stop listening LISTEN_AFTER_TURN_SECONDS from now."""
        self._turn_over = True
        if not self._listening or self._loop is None:
            return
        self._stop_timer = self._loop.call_later(LISTEN_AFTER_TURN_SECONDS, self.stop_listening)

    def stop_listening(self) -> None:
        """Stop watching size writes. A size write already noted is still handled."""
        if not self._listening:
            return
        self._engine.event_manager.remove_post_dispatch_hook(SetNodeMetadataRequest, self._hook)
        self._listening = False
        if self._stop_timer is not None:
            self._stop_timer.cancel()
            self._stop_timer = None

    def layout_problems_note(self) -> str | None:
        """One sentence for the end of the agent's reply when nodes added this turn overlap others or leave their group.

        None when the turn's nodes have no layout problems, the flow is gone, or the check fails (logged).
        """
        try:
            names = self._new_nodes_with_problems()
        except Exception:
            # Same reason as in _never_raise: a failed check must not fail the turn.
            logger.exception("Attempted to check the layout of the nodes the chat added. Failed.")
            return None
        if not names:
            return None
        return describe_layout_problems(names)

    async def _never_raise(self, step: Callable[[], Awaitable[None]], attempt: str) -> None:
        async with self._lock:
            # Arranging is a courtesy on top of what the agent did. Whatever goes wrong in it must not fail the
            # agent's tool call or its turn, so this one place catches everything and logs it.
            try:
                await step()
            except Exception:
                logger.exception("%s Failed; the nodes stay where they are.", attempt)

    async def _on_set_node_metadata(self, request: SetNodeMetadataRequest, result: ResultPayload) -> None:
        """Post-dispatch hook: hand a write carrying a measured size to the turn's loop.

        Runs on whichever loop dispatched the request, so it only reads the request and passes on what it
        needs; the turn's state is touched only on the turn's loop.
        """
        if result.failed() or request.node_name is None:
            return
        # The hook is engine-wide, and each open workflow has its own node names: only this turn's workflow counts.
        # Post-dispatch hooks run bound to the request's workflow.
        if bound_workflow.get() is not self._workflow:
            return
        if measured_size(request.metadata.get("size")) is None:
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        position = point_from_metadata(request.metadata.get("position"))
        loop.call_soon_threadsafe(self._note_size_write, request.node_name, position)

    def _note_size_write(self, node_name: str, position: CanvasPoint | None) -> None:
        """Queue a node's first measured size, if the engine placed it by an estimate, and start handling the queue."""
        placement = self._placement_named(node_name)
        if placement is None or not placement.size_estimated:
            return
        node = placement.state.node
        if id(node) in self._measured:
            return
        self._measured.add(id(node))
        self._size_writes.append(_SizeWrite(node=node, position=position))
        if self._loop is None:
            return
        # Writes that arrive while a batch is handled wait for the next round, so a burst is one pass.
        if self._size_worker is None or self._size_worker.done():
            self._size_worker = self._loop.create_task(self._handle_size_writes())

    async def _handle_size_writes(self) -> None:
        while self._size_writes:
            writes = self._size_writes
            self._size_writes = []
            await self._never_raise(
                functools.partial(self._after_size_writes, writes),
                "Attempted to re-arrange the nodes the chat added after the editor measured them.",
            )

    async def _after_size_writes(self, writes: Sequence[_SizeWrite]) -> None:
        for write in writes:
            await self._keep_engine_position(write)
            await self._retry_replacement_spot(write.node)
        if not self._turn_over:
            # The turn's own end pass re-arranges whatever then overlaps.
            return
        await self._rearrange_problems(only={id(write.node) for write in writes})

    async def _keep_engine_position(self, write: _SizeWrite) -> None:
        """Put the node back where the engine placed it when the size write carried a stale position.

        The editor sends a node's first size together with the position it drew the node at. If it measured
        the node before the engine's move reached it, that is the position from before the move: one the
        node had before the engine placed it this turn, or, for a node that had none, the editor's own pick.
        """
        placement = self._placed.get(id(write.node))
        if placement is None or write.position is None:
            return
        placed = placement.state.position
        if placed is None or write.position == placed:
            return
        if write.position not in placement.earlier_positions and not placement.unpositioned:
            return
        if node_position(write.node) != write.position:
            # Moved again since the write; that move wins.
            return
        result = await self._workflow.ahandle_request(
            SetNodeMetadataRequest(node_name=write.node.name, metadata={"position": {"x": placed.x, "y": placed.y}})
        )
        if result.failed():
            logger.warning(
                "Attempted to put Node '%s' back where the engine placed it. Failed because: %s",
                write.node.name,
                result.result_details,
            )

    async def _retry_replacement_spot(self, node: BaseNode) -> None:
        """Search again near the old spot for a replacement placed elsewhere by its estimated size.

        Moves the node when the spot found with its measured size is nearer the old spot than where it is,
        and only while it is still where the engine put it.
        """
        earlier = self._replaced.get(id(node))
        old_position = earlier.removed.position if earlier is not None else None
        if earlier is None or old_position is None:
            return
        flow = self._flow()
        if flow is None:
            return
        after = take_snapshot(flow, self._workflow.flows.connections)
        state = next((state for state in after.nodes if state.node is node), None)
        if state is None or state.position is None or not self._where_placed(state):
            return
        if state.position == old_position:
            return
        replacement = Replacement(created=state, removed=earlier.removed)
        position = _replacement_position(replacement, after, [state])
        if position is None or _gap(position, old_position) >= _gap(state.position, old_position):
            return
        if not await self._move_to(replacement, position):
            return
        self._replaced[id(node)] = replacement
        self._last = take_snapshot(flow, self._workflow.flows.connections)
        self._remember([state])

    def _placement_named(self, node_name: str) -> _Placement | None:
        """What a pass recorded for the node named `node_name`, if this turn placed that very node."""
        node = self._workflow.objects.get_as_type(node_name, BaseNode)
        if node is None:
            return None
        placement = self._placed.get(id(node))
        if placement is None or placement.state.node is not node:
            return None
        return placement

    async def _arrange(self) -> None:
        flow = self._flow()
        if flow is None:
            return
        connections = self._workflow.flows.connections
        after = take_snapshot(flow, connections)
        removed = dict(self._removed)
        for state in removed_nodes(self._last, after):
            removed[id(state.node)] = state
        new_nodes = created_nodes(self._last, after)
        to_place = [*new_nodes, *self._wired_since_placed(after, new_nodes)]
        if not to_place:
            self._removed = removed
            self._last = after
            return
        if not await self._place(self._flow_name(flow), after, to_place, removed):
            return
        self._removed = removed
        self._last = take_snapshot(flow, connections)
        self._remember(to_place)

    async def _rearrange_problems(self, only: set[int] | None = None) -> None:
        """Arrange again this turn's new nodes with layout problems that are still where placed; `only` limits them by id."""
        flow = self._flow()
        if flow is None:
            return
        names = set(self._new_nodes_with_problems())
        if not names:
            return
        connections = self._workflow.flows.connections
        after = take_snapshot(flow, connections)
        to_place = [
            state
            for state in after.nodes
            if state.node.name in names and self._where_placed(state) and (only is None or id(state.node) in only)
        ]
        if not to_place:
            return
        removed = dict(self._removed)
        for state in to_place:
            replacement = self._replaced.get(id(state.node))
            if replacement is not None:
                removed[id(replacement.removed.node)] = replacement.removed
        if not await self._place(self._flow_name(flow), after, to_place, removed):
            return
        self._removed = {key: state for key, state in removed.items() if key in self._removed}
        self._last = take_snapshot(flow, connections)
        self._remember(to_place)

    async def _place(
        self, flow_name: str, after: FlowSnapshot, to_place: Sequence[NodeState], removed: dict[int, NodeState]
    ) -> bool:
        """Place `to_place`; each replacement near the node it replaces, the rest by layout. False on any failure.

        A removed node whose replacement was placed is taken out of `removed`.
        """
        near_old_spot: list[BaseNode] = []
        succeeded = True
        for replacement in match_replacements(list(removed.values()), to_place, after):
            position = _replacement_position(replacement, after, to_place)
            if position is None:
                continue
            if not await self._move_to(replacement, position):
                succeeded = False
                continue
            near_old_spot.append(replacement.created.node)
            del removed[id(replacement.removed.node)]
            self._replaced[id(replacement.created.node)] = replacement
        rest = [state.node for state in to_place if all(state.node is not node for node in near_old_spot)]
        if not await self._lay_out(flow_name, rest):
            succeeded = False
        return succeeded

    def _wired_since_placed(self, after: FlowSnapshot, new_nodes: Sequence[NodeState]) -> list[NodeState]:
        """Nodes placed earlier with no wires to the user's nodes whose wires changed since, to place again.

        Each comes with the turn's new nodes wired to it, directly or through each other, as long as the set
        is now wired to a node the turn didn't make. Nodes moved since a pass placed them stay out, and the
        set isn't followed through them.
        """
        by_id = {id(state.node): state for state in after.nodes}
        turn_ids = {id(state.node) for state in created_nodes(self._start, after)}
        movable = {node_id for node_id in turn_ids if self._where_placed(by_id[node_id], unplaced=True)}
        new_ids = {id(state.node) for state in new_nodes}

        chosen: list[NodeState] = []
        visited: set[int] = set()
        for placement in self._placed.values():
            state = by_id.get(id(placement.state.node))
            if state is None or placement.anchored or id(state.node) in visited:
                continue
            if id(state.node) not in movable:
                continue
            if state.incoming == placement.state.incoming and state.outgoing == placement.state.outgoing:
                continue
            wired_set = _wired_set(state, by_id, movable)
            visited.update(id(member.node) for member in wired_set)
            if not any(_wired_outside(member, turn_ids) for member in wired_set):
                continue
            chosen.extend(member for member in wired_set if id(member.node) not in new_ids)
        return chosen

    def _where_placed(self, state: NodeState, *, unplaced: bool = False) -> bool:
        """Whether `state`'s node is still where the pass that placed it put it; `unplaced` for never placed."""
        placement = self._placed.get(id(state.node))
        if placement is None:
            return unplaced
        return placement.state.position == state.position

    def _remember(self, placed: Sequence[NodeState]) -> None:
        """Record where the latest pass left the nodes it placed, and whether each is wired to the user's nodes."""
        by_id = {id(state.node): state for state in self._last.nodes}
        turn_ids = {id(state.node) for state in created_nodes(self._start, self._last)}
        for earlier in placed:
            state = by_id.get(id(earlier.node))
            if state is None:
                continue
            previous = self._placed.get(id(state.node))
            earlier_positions: frozenset[CanvasPoint] = frozenset()
            unpositioned = earlier.position is None
            if previous is not None:
                earlier_positions = previous.earlier_positions
                unpositioned = previous.unpositioned
            if earlier.position is not None:
                earlier_positions = earlier_positions | {earlier.position}
            self._placed[id(state.node)] = _Placement(
                state=state,
                anchored=_wired_outside(state, turn_ids),
                size_estimated=not isinstance(state.node, BaseNodeGroup) and node_size_is_estimated(state.node),
                earlier_positions=earlier_positions,
                unpositioned=unpositioned,
            )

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
        start_flow = self._start.flow
        if start_flow is not None:
            # Found by identity, so a flow renamed during the turn still counts and a new flow under the old
            # name doesn't.
            return self._registered(start_flow)
        flow_name = self._start.flow_name
        if flow_name is None:
            flow_name = self._workflow.context.get_current_flow().name
        try:
            return self._engine.flow_manager.get_flow_by_name_in(self._workflow, flow_name)
        except KeyError:
            logger.info("Did not arrange the chat's new nodes because flow '%s' no longer exists.", flow_name)
            return None

    def _flow_name(self, flow: ControlFlow) -> str:
        """The name the workflow holds `flow` under now. A rename changes this but not `flow.name`."""
        for name, obj in self._workflow.objects.get_filtered_subset(type=ControlFlow).items():
            if obj is flow:
                return name
        return flow.name

    def _registered(self, flow: ControlFlow) -> ControlFlow | None:
        """`flow` if the workflow still holds it, under any name; None when it was deleted."""
        for obj in self._workflow.objects.get_filtered_subset(type=ControlFlow).values():
            if obj is flow:
                return flow
        logger.info("Did not arrange the chat's new nodes because flow '%s' no longer exists.", flow.name)
        return None

    async def _move_to(self, replacement: Replacement, position: CanvasPoint) -> bool:
        """Put the created node at `position`; a group holding it grows to fit. False on failure."""
        node = replacement.created.node
        result = await self._workflow.ahandle_request(
            SetNodeMetadataRequest(node_name=node.name, metadata={"position": {"x": position.x, "y": position.y}})
        )
        if result.failed():
            logger.warning(
                "Attempted to put Node '%s' at or near where the Node it replaced was. Failed because: %s",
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
