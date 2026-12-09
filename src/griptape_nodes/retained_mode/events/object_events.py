from dataclasses import dataclass, field
from enum import StrEnum

from griptape_nodes.retained_mode.events.base_events import (
    RequestPayload,
    ResultPayloadFailure,
    ResultPayloadSuccess,
    WorkflowAlteredMixin,
    WorkflowNotAlteredMixin,
)
from griptape_nodes.retained_mode.events.execution_events import FrameMode
from griptape_nodes.retained_mode.events.payload_registry import PayloadRegistry


@dataclass
@PayloadRegistry.register
class RenameObjectRequest(RequestPayload):
    """Rename an object (node, flow, etc.) in the system.

    Use when: Organizing workflows, fixing naming conflicts, implementing rename features,
    improving readability. Can automatically find alternative names if requested name is taken.

    Args:
        object_name: Current name of the object to rename
        requested_name: New name for the object
        allow_next_closest_name_available: Whether to use alternative name if requested name is taken

    Results: RenameObjectResultSuccess (with final name) | RenameObjectResultFailure (rename failed)
    """

    object_name: str
    requested_name: str
    allow_next_closest_name_available: bool = False


@dataclass
@PayloadRegistry.register
class RenameObjectResultSuccess(WorkflowAlteredMixin, ResultPayloadSuccess):
    """Object renamed successfully.

    Args:
        final_name: The actual name assigned (may differ from requested if auto-naming was used)
    """

    final_name: str  # May not be the same as what was requested, if that bool was set


@dataclass
@PayloadRegistry.register
class RenameObjectResultFailure(ResultPayloadFailure):
    """Object rename failed.

    Args:
        next_available_name: Suggested alternative name (None if not available)
    """

    next_available_name: str | None = None


@dataclass
@PayloadRegistry.register
class ClearAllObjectStateRequest(RequestPayload):
    """WARNING: Clear all object state - wipes all flows, nodes, connections, everything!

    Use when: Resetting to clean state, recovering from corruption, starting fresh,
    implementing reset functionality. Requires explicit confirmation.

    Closes every open workflow, whatever the envelope's `open_workflow_id` names. To close one
    workflow and leave the others open, use CloseWorkflowRequest.

    Args:
        i_know_what_im_doing: Confirmation flag that must be set to True to proceed

    Results: ClearAllObjectStateResultSuccess | ClearAllObjectStateResultFailure (clear failed)
    """

    i_know_what_im_doing: bool = False


@dataclass
@PayloadRegistry.register
class ClearAllObjectStateResultSuccess(WorkflowAlteredMixin, ResultPayloadSuccess):
    """All object state cleared successfully. System is now in clean state."""


@dataclass
@PayloadRegistry.register
class ClearAllObjectStateResultFailure(ResultPayloadFailure):
    """Object state clearing failed. Common causes: confirmation not provided, clear operation failed."""


class SelectionMode(StrEnum):
    REPLACE = "replace"
    ADD = "add"
    DESELECT = "deselect"
    TOGGLE = "toggle"
    CLEAR = "clear"


@dataclass
@PayloadRegistry.register
class SetSelectionRequest(RequestPayload):
    """Change the ordered selection of nodes in the open workflow.

    Use when: Selecting nodes from the editor or a script, targeting later operations at the selection.

    Args:
        names: Node names, or wildcard patterns where * matches any run of characters and ? any one character,
            such as "node*". Brackets are not special: "Image [2]" means exactly that name
        type_name: Select every node of this class name, such as "Agent". The bare class name, so subclasses
            do not match and the same name in two libraries matches both unless library_name narrows it
        library_name: Select every node from this library. With type_name, only that class from this library
        mode: replace (default), add, deselect, toggle, or clear. Replace with no names, type_name or
            library_name clears the selection, as an editor does when the canvas is clicked. Clear ignores them
        notify_clients: Send SelectionChangedEvent so open editors follow. An editor reporting its own
            canvas selection sets this False to avoid an echo. False silences every follower, which is
            fine while the editor is the only one

    A name with no * or ? that matches no node, or a type_name and library_name that match none, fails the whole
    request and changes nothing. A wildcard that matches nothing is not an error.

    Results: SetSelectionResultSuccess (with the new selection) | SetSelectionResultFailure
    """

    names: list[str] = field(default_factory=list)
    type_name: str | None = None
    library_name: str | None = None
    mode: SelectionMode = SelectionMode.REPLACE
    notify_clients: bool = True


@dataclass
@PayloadRegistry.register
class SetSelectionResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Selection changed.

    Args:
        selection: The selected node names, in selection order
    """

    selection: list[str]


@dataclass
@PayloadRegistry.register
class SetSelectionResultFailure(ResultPayloadFailure):
    """Selection could not be changed. A name matched no node, or no workflow is open."""


@dataclass
@PayloadRegistry.register
class GetSelectionRequest(RequestPayload):
    """Get the ordered selection of nodes in the open workflow.

    The selection is a copy of what the user has selected on the canvas, kept for scripts and agents. It
    is advisory: deleting or renaming a node, or undoing an edit, can change it without an event, so do
    not build a follower on events alone. Read it again when it matters.

    Results: GetSelectionResultSuccess (with the selection) | GetSelectionResultFailure
    """


@dataclass
@PayloadRegistry.register
class GetSelectionResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Selection retrieved.

    Args:
        selection: The selected node names, in selection order
    """

    selection: list[str]


@dataclass
@PayloadRegistry.register
class GetSelectionResultFailure(ResultPayloadFailure):
    """Selection could not be retrieved."""


@dataclass
@PayloadRegistry.register
class FrameNodesRequest(RequestPayload):
    """Bring nodes into view in the editor.

    Use when: Showing the user nodes you created or selected, or a script wants the canvas to follow along.
    Sends FrameNodesEvent to open editors, and succeeds even when none is connected.

    Args:
        node_names: The nodes to show. Left out or empty, the current selection
        mode: fit (zoom to show them all, default) or center (pan to them at the current zoom)

    Results: FrameNodesResultSuccess | FrameNodesResultFailure (no nodes to show, or a name is not a node)
    """

    node_names: list[str] | None = None
    mode: FrameMode = FrameMode.FIT


@dataclass
@PayloadRegistry.register
class FrameNodesResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Editors were asked to show the nodes.

    Args:
        node_names: The nodes framed, in order
    """

    node_names: list[str]


@dataclass
@PayloadRegistry.register
class FrameNodesResultFailure(ResultPayloadFailure):
    """No nodes to show, or a name is not a node in the open workflow."""
