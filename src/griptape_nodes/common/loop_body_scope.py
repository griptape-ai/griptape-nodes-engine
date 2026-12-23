"""Which canvas node each copy in a running loop body stands for, and which pass it is running.

A loop runs its body as renamed copies of the canvas nodes, plus a Start and an End node the engine
adds. `NodeExecutor` sets `current_loop_body_scope` around each iteration so the node events it
sends name the canvas node, and so it can leave the engine's own nodes out of them.

`NodeExecutor` also records each pass on the flow that runs it, as an `IterationPass`, so code on
any thread (a provenance capture hook, a library's own worker threads) can ask which pass a node is
running with `GetLoopPassForNodeRequest`. A ContextVar doesn't reach threads a library starts itself.

When a pass delivers its result, `NodeExecutor` keeps what each copy in it held, as a
`LoopPassSnapshot`, in the `LoopPassSnapshots` of the loop node that ran it. The copies are deleted
when the loop ends, so this is how `GetLoopPassSnapshotsRequest` can say what every pass ran with
afterward.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

# Imported at runtime: the event converters read `LoopPass.item`'s annotation to send it as a display
# value, the way events modules import it (pyproject.toml exempts those from TC001).
from griptape_nodes.serialization.values import DisplayValue, JsonValue  # noqa: TC001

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
class IterationPass:
    """The pass a loop iteration flow is running, recorded on the flow by `NodeExecutor`.

    Args:
        loop_pass: The pass, with its loop node named as the artist placed it.
        body_node_names: Maps each copy in the flow to the node the artist placed.
        copied_from: Maps each copy in the flow to the node it was copied from, in the flow the loop
            runs in: the placed node for a loop on the canvas, or the enclosing pass's copy for a
            loop nested in another loop's body. `GetParameterSourcesRequest` follows it to find what
            feeds a copy from outside the pass.
        engine_node_names: Names of the copies the engine added to the flow (its Start and End
            nodes), which stand for no node the artist placed.
    """

    loop_pass: LoopPass
    body_node_names: dict[str, str]
    copied_from: dict[str, str]
    engine_node_names: frozenset[str]


@dataclass(frozen=True)
class LoopPassNodeSnapshot:
    """The values one copy held when its loop pass delivered its result.

    Every copy the pass's result depends on holds the value the pass used, including one resolved in
    an earlier pass and reused. A copy the result doesn't depend on, such as one on a branch the pass
    didn't take, holds whatever it held last, which can be an earlier pass's or the canvas's.

    Args:
        placed_node_name: The node the artist placed that the copy stands for.
        node_commands: The copy as a one-node `SerializedSelectedNodesCommands`, in the plain-data
            layout `encode_commands` writes for copied nodes. `decode_commands` reads it back. Its
            node is named after the copy.
        parameter_values: The value pool the commands' parameter values refer to, by UUID. Each
            value is already encoded, as copied nodes hold them.
        inner_loop_passes: When the copy runs a loop nested in this one (a loop group, or a
            Start/End loop's End node), what each pass of that inner loop ran with during this pass.
            The inner loop's body copies in this pass hold only its last pass's values; these hold
            every one. Empty for any other copy. None when the inner loop's passes ran in another
            process.
        parameters_left_out: Each parameter whose value the copy held but `node_commands` leaves
            out, because the value has no plain-data form (a lock, a socket), so a reader can tell
            the copy is incomplete. A warning names each one. A parameter that opts out of saving
            (`serializable=False`) isn't named, as a saved workflow leaves it out without a warning.
    """

    placed_node_name: str
    node_commands: dict[str, JsonValue]
    parameter_values: dict[str, JsonValue]
    inner_loop_passes: tuple[LoopPassSnapshot, ...] | None
    parameters_left_out: tuple[str, ...]


@dataclass(frozen=True)
class LoopPassSnapshot:
    """What every copy in one loop pass held when the pass delivered its result.

    Which passes are kept is described on `GetLoopPassSnapshotsResultSuccess.passes`.

    Args:
        loop_pass: The pass, with its loop node named as the artist placed it.
        nodes: One entry per copy in the pass, leaving out the Start and End nodes the engine adds.
            A copy that fails to serialize is left out, and a warning names it.
    """

    loop_pass: LoopPass
    nodes: tuple[LoopPassNodeSnapshot, ...]


class LoopPassSnapshots:
    """The passes of a loop's latest run that delivered their result, kept on the loop node until it runs again.

    It lives on the node that runs the loop: a Start/End loop's End node, or the loop group.
    `NodeExecutor` starts a run each time that node runs, before the loop can return early, so an
    empty run or a rerun never shows the passes of an earlier one. Held in memory only.
    """

    def __init__(self) -> None:
        self._by_index: dict[int, LoopPassSnapshot] = {}
        self._ran_in_another_process = False
        self._parameters_warned_of: set[tuple[str, str]] = set()

    def start_run(self) -> None:
        """Forget the passes of the previous run."""
        self._by_index = {}
        self._ran_in_another_process = False
        self._parameters_warned_of = set()

    def first_left_out_this_run(self, placed_node_name: str, parameter_name: str) -> bool:
        """Whether this run's passes haven't yet left out this parameter's value, so it is warned of once per run.

        A loop nested in another runs once per outer pass, so its warning comes once per outer pass.
        """
        key = (placed_node_name, parameter_name)
        if key in self._parameters_warned_of:
            return False
        self._parameters_warned_of.add(key)
        return True

    def mark_ran_in_another_process(self) -> None:
        """Note that this run's passes run in another process, so no copies of them exist here."""
        self._ran_in_another_process = True

    def keep(self, snapshot: LoopPassSnapshot) -> None:
        """Keep a pass that delivered its result. Passes running all at once deliver in any order."""
        self._by_index[snapshot.loop_pass.index] = snapshot

    def passes(self) -> list[LoopPassSnapshot] | None:
        """The latest run's passes in pass order, or None when `mark_ran_in_another_process` was called this run."""
        if self._ran_in_another_process:
            return None
        # Copied first: a capture hook may ask from its own thread while a pass is being kept.
        by_index = self._by_index.copy()
        return [by_index[index] for index in sorted(by_index)]


@dataclass(frozen=True)
class LoopBodyScope:
    """The copies a loop iteration runs, and which of them the artist placed.

    Args:
        canvas_node_names: Maps each copy's name to the name of the canvas node it stands for.
        engine_node_names: Names of the copies the engine added to the body, which stand for no
            node on the canvas.
        copied_from: Maps each copy's name to the node it was copied from, in the flow the loop
            runs in. For a loop on the canvas that is the canvas node; for a loop nested in another
            loop's body, the enclosing pass's copy.
    """

    canvas_node_names: Mapping[str, str]
    engine_node_names: frozenset[str]
    copied_from: Mapping[str, str]

    def canvas_name_for(self, node_name: str) -> str | None:
        """The canvas node a copy stands for, or None when the name isn't a copy in this body."""
        return self.canvas_node_names.get(node_name)

    def is_engine_node(self, node_name: str) -> bool:
        """Whether the node is one the engine added to the body."""
        return node_name in self.engine_node_names


current_loop_body_scope: ContextVar[LoopBodyScope | None] = ContextVar("current_loop_body_scope", default=None)


def loop_body_scope_for(
    node_name_mappings: Mapping[str, str],
    *,
    engine_made_node_names: Collection[str],
    enclosing_scope: LoopBodyScope | None,
) -> LoopBodyScope:
    """Build the scope for one deserialized loop body.

    Args:
        node_name_mappings: Maps each name in the packaged body to the name of its copy.
        engine_made_node_names: Names in the packaged body of the nodes the engine added.
        enclosing_scope: The scope of the loop iteration this loop is nested in, or None for a loop
            on the canvas.

    For a loop on the canvas, the packaged names are the artist's names. For a loop nested in
    another loop's body they are the outer iteration's copies, so they are resolved through the
    enclosing scope. A copy that can't be traced back to the canvas is left out of
    `canvas_node_names`, but still names the node it was copied from in `copied_from`.
    """
    canvas_node_names: dict[str, str] = {}
    engine_node_names: set[str] = set()
    copied_from: dict[str, str] = {}
    for packaged_name, copy_name in node_name_mappings.items():
        if packaged_name in engine_made_node_names:
            engine_node_names.add(copy_name)
            continue
        copied_from[copy_name] = packaged_name
        if enclosing_scope is None:
            canvas_node_names[copy_name] = packaged_name
            continue
        canvas_name = enclosing_scope.canvas_name_for(packaged_name)
        if canvas_name is None:
            continue
        canvas_node_names[copy_name] = canvas_name
    return LoopBodyScope(
        canvas_node_names=canvas_node_names,
        engine_node_names=frozenset(engine_node_names),
        copied_from=copied_from,
    )


@contextmanager
def entered_loop_body_scope(scope: LoopBodyScope) -> Iterator[None]:
    """Name the nodes run inside this block by the canvas nodes they stand for."""
    token = current_loop_body_scope.set(scope)
    try:
        yield
    finally:
        current_loop_body_scope.reset(token)
