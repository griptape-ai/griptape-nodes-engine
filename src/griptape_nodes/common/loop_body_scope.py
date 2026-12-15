"""Which canvas node each copy in a running loop body stands for, and which pass it is running.

A loop runs its body as renamed copies of the canvas nodes, plus a Start and an End node the engine
adds. `NodeExecutor` enters a `LoopBodyScope` around each pass with `entered_loop_body_scope`, which
does two things for the length of the pass:

- sets `current_loop_body_scope`, so the node events the pass sends name the canvas node, and leave
  the engine's own nodes out;
- registers each copy in a `LoopPassRegistry`, so code on any thread (a provenance capture hook, a
  library's own worker threads) can ask which pass a node is running with
  `GetLoopPassForNodeRequest`. A ContextVar doesn't reach threads a library starts itself.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

# Imported at runtime: the event converters read `LoopPass.item`'s annotation to send it as a display
# value, the way events modules import it (pyproject.toml exempts those from TC001).
from griptape_nodes.serialization.values import DisplayValue  # noqa: TC001

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator, Mapping


@dataclass(frozen=True)
class LoopPass:
    """One pass of one loop.

    Args:
        loop_node_name: The loop node the artist placed: the group node of a loop group, or the
            Start node of a Start/End loop.
        index: The pass's position, starting at 0. It is not the value a For loop counts with.
        count: How many passes the loop is set to run, or None for a While loop, which doesn't know
            until it stops. A Break can end the loop before it runs them all.
        item: The value the pass works on: the For Each item, or the number a For loop is on. None
            for a While loop. It can be any value a node outputs, so a client receives it as a
            display value: an item with no plain-data form arrives as its text. It is left out of
            the hash, so a pass over dict or list items can still be a set member or dict key.
    """

    loop_node_name: str
    index: int
    count: int | None
    item: DisplayValue = field(hash=False)


@dataclass(frozen=True)
class LoopPassForNode:
    """The loop pass a node is running in.

    Args:
        placed_node_name: The node the artist placed that the running node is a copy of.
        passes: The pass of each loop the node is in, outermost loop first.
        body_node_names: Maps the name of each copy in the pass to the node the artist placed.
    """

    placed_node_name: str
    passes: tuple[LoopPass, ...]
    body_node_names: dict[str, str]


@dataclass(frozen=True)
class LoopBodyScope:
    """The copies one loop pass runs, which of them the artist placed, and which pass it is.

    Args:
        canvas_node_names: Maps each copy's name to the name of the canvas node it stands for.
        engine_node_names: Names of the copies the engine added to the body, which stand for no
            node on the canvas.
        passes: The pass of each loop this body runs in, outermost loop first.
    """

    canvas_node_names: Mapping[str, str]
    engine_node_names: frozenset[str]
    passes: tuple[LoopPass, ...]

    def canvas_name_for(self, node_name: str) -> str | None:
        """The canvas node a copy stands for, or None when the name isn't a copy in this body."""
        return self.canvas_node_names.get(node_name)

    def is_engine_node(self, node_name: str) -> bool:
        """Whether the node is one the engine added to the body."""
        return node_name in self.engine_node_names

    def loop_pass_for(self, node_name: str) -> LoopPassForNode | None:
        """The pass a copy in this body is running, or None when the name isn't a placed node's copy."""
        placed_node_name = self.canvas_name_for(node_name)
        if placed_node_name is None:
            return None
        return LoopPassForNode(
            placed_node_name=placed_node_name,
            passes=self.passes,
            body_node_names=dict(self.canvas_node_names),
        )


class LoopPassAlreadyRunningError(RuntimeError):
    """A pass tried to register a copy that another pass has registered and not yet removed."""


class LoopPassRegistry:
    """The loop pass each running copy belongs to, readable from any thread.

    Keyed by workflow id and copy name. The lock lets threads a node library starts itself read it
    while the event loop adds and removes passes. Entries are added and removed only by
    `entered_loop_body_scope`.
    """

    def __init__(self) -> None:
        self._scopes: dict[tuple[str, str], LoopBodyScope] = {}
        self._lock = threading.Lock()

    def loop_pass_for(self, workflow_id: str, node_name: str) -> LoopPassForNode | None:
        """The pass the node is running in, or None when it isn't running in a loop pass."""
        with self._lock:
            scope = self._scopes.get((workflow_id, node_name))
        if scope is None:
            return None
        return scope.loop_pass_for(node_name)

    def add_pass(self, workflow_id: str, scope: LoopBodyScope) -> None:
        """Register every copy the pass runs. Registers none of them if any is already registered.

        Raises:
            LoopPassAlreadyRunningError: If a copy is registered to a pass still running. A copy can
                only stand in one pass at a time; recording a save against the wrong pass is worse
                than failing the pass.
        """
        with self._lock:
            for node_name in scope.canvas_node_names:
                if (workflow_id, node_name) in self._scopes:
                    current_pass = scope.passes[-1]
                    msg = (
                        f"Attempted to run pass {current_pass.index + 1} of '{current_pass.loop_node_name}'. "
                        f"Failed because node '{node_name}' is already running in another pass."
                    )
                    raise LoopPassAlreadyRunningError(msg)
            for node_name in scope.canvas_node_names:
                self._scopes[(workflow_id, node_name)] = scope

    def remove_pass(self, workflow_id: str, scope: LoopBodyScope) -> None:
        """Remove every copy the pass registered, leaving any registered by another pass."""
        with self._lock:
            for node_name in scope.canvas_node_names:
                key = (workflow_id, node_name)
                if self._scopes.get(key) is scope:
                    del self._scopes[key]


current_loop_body_scope: ContextVar[LoopBodyScope | None] = ContextVar("current_loop_body_scope", default=None)


def loop_body_scope_for(
    node_name_mappings: Mapping[str, str],
    *,
    engine_made_node_names: Collection[str],
    loop_pass: LoopPass,
    enclosing_scope: LoopBodyScope | None,
) -> LoopBodyScope:
    """Build the scope for one pass of a deserialized loop body.

    Args:
        node_name_mappings: Maps each name in the packaged body to the name of its copy.
        engine_made_node_names: Names in the packaged body of the nodes the engine added.
        loop_pass: The pass, with its loop node named as it is where the loop runs.
        enclosing_scope: The scope of the loop pass this loop is nested in, or None for a loop on
            the canvas.

    For a loop on the canvas, the packaged names and the loop node's name are the artist's names.
    For a loop nested in another loop's body they are the outer pass's copies, so they are resolved
    through the enclosing scope. A copy that can't be traced back to the canvas is left out.
    """
    canvas_node_names: dict[str, str] = {}
    engine_node_names: set[str] = set()
    for packaged_name, copy_name in node_name_mappings.items():
        if packaged_name in engine_made_node_names:
            engine_node_names.add(copy_name)
            continue
        if enclosing_scope is None:
            canvas_node_names[copy_name] = packaged_name
            continue
        canvas_name = enclosing_scope.canvas_name_for(packaged_name)
        if canvas_name is None:
            continue
        canvas_node_names[copy_name] = canvas_name

    enclosing_passes: tuple[LoopPass, ...] = ()
    placed_loop_pass = loop_pass
    if enclosing_scope is not None:
        enclosing_passes = enclosing_scope.passes
        # A loop node the enclosing pass can't trace has no placed name; its own name is the
        # nearest one there is.
        canvas_loop_node_name = enclosing_scope.canvas_name_for(loop_pass.loop_node_name)
        if canvas_loop_node_name is not None:
            placed_loop_pass = replace(loop_pass, loop_node_name=canvas_loop_node_name)

    return LoopBodyScope(
        canvas_node_names=canvas_node_names,
        engine_node_names=frozenset(engine_node_names),
        passes=(*enclosing_passes, placed_loop_pass),
    )


@contextmanager
def entered_loop_body_scope(scope: LoopBodyScope, *, registry: LoopPassRegistry, workflow_id: str) -> Iterator[None]:
    """Run one loop pass: name its nodes by the canvas nodes they stand for, and register its copies.

    Both last exactly as long as the block, including a pass that fails or is cancelled.

    Raises:
        LoopPassAlreadyRunningError: If one of the pass's copies is registered to a pass still running.
    """
    registry.add_pass(workflow_id, scope)
    token = current_loop_body_scope.set(scope)
    try:
        yield
    finally:
        current_loop_body_scope.reset(token)
        registry.remove_pass(workflow_id, scope)
