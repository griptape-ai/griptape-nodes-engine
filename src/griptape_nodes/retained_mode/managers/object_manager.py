import logging
import re
from re import Pattern
from typing import Any

from griptape_nodes.exe_types.core_types import (
    BaseNodeElement,
    Parameter,
)
from griptape_nodes.exe_types.flow import ControlFlow
from griptape_nodes.exe_types.node_types import BaseNode
from griptape_nodes.retained_mode.engine import Engine, EngineScoped
from griptape_nodes.retained_mode.events.base_events import (
    ResultDetails,
    ResultPayload,
)
from griptape_nodes.retained_mode.events.execution_events import FrameNodesEvent, SelectionChangedEvent
from griptape_nodes.retained_mode.events.node_events import (
    DeleteNodeRequest,
)
from griptape_nodes.retained_mode.events.object_events import (
    ClearAllObjectStateRequest,
    ClearAllObjectStateResultFailure,
    ClearAllObjectStateResultSuccess,
    FrameNodesRequest,
    FrameNodesResultFailure,
    FrameNodesResultSuccess,
    GetSelectionRequest,
    GetSelectionResultSuccess,
    RenameObjectRequest,
    RenameObjectResultFailure,
    RenameObjectResultSuccess,
    SelectionMode,
    SetSelectionRequest,
    SetSelectionResultFailure,
    SetSelectionResultSuccess,
)
from griptape_nodes.retained_mode.events.parameter_events import (
    RemoveParameterFromNodeRequest,
)
from griptape_nodes.retained_mode.managers.event_manager import EventManager
from griptape_nodes.retained_mode.request_handlers import handles
from griptape_nodes.retained_mode.runtime.binding import bound_workflow
from griptape_nodes.retained_mode.runtime.objects import WorkflowObjects
from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

logger = logging.getLogger("griptape_nodes")


class ObjectManager(EngineScoped):
    """The front for the open workflow's objects, which its runtime holds.

    Lookups find nothing when no workflow is open. Adding, removing or renaming an object needs an
    open workflow to hold it.
    """

    def __init__(self, _event_manager: EventManager, *, engine: Engine | None = None) -> None:
        super().__init__(engine)
        _event_manager.register_request_handlers(self)

    @handles(RenameObjectRequest)
    def on_rename_object_request(self, request: RenameObjectRequest, workflow: WorkflowRuntime) -> ResultPayload:
        # Does the source object exist?
        if request.object_name == request.requested_name:
            unchanged = RenameObjectResultSuccess(
                final_name=request.requested_name,
                result_details=f"Object '{request.requested_name}' already has the requested name",
            )
            # Nothing changed, so this is not an edit: it must not dirty the workflow or consume an
            # undo slot that would replay as a no-op.
            unchanged.altered_workflow_state = False
            return unchanged
        source_obj = workflow.objects.get(request.object_name)
        if source_obj is None:
            details = f"Attempted to rename object '{request.object_name}', but no object of that name could be found."
            return RenameObjectResultFailure(next_available_name=None, result_details=details)

        # Is there a collision?
        requested_name_obj = workflow.objects.get(request.requested_name)
        if requested_name_obj is None:
            final_name = request.requested_name
        else:
            # Collision. Decide what to do.
            next_name = workflow.objects.generate_name(
                type_name=source_obj.__class__.__name__, requested_name=request.requested_name
            )

            # Will the requester allow us to use the next closest name available?
            if not request.allow_next_closest_name_available:
                # Not allowed to use it :(
                # Fail it but be nice and offer the next name that WOULD HAVE been available.
                details = f"Attempted to rename object '{request.object_name}' to '{request.requested_name}'. Failed because another object of that name exists. Next available name would have been '{next_name}'."
                return RenameObjectResultFailure(next_available_name=next_name, result_details=details)
            # We'll use the next available name.
            final_name = next_name

            # Let the object's manager know. TODO: https://github.com/griptape-ai/griptape-nodes-engine/issues/869
        match source_obj:
            case ControlFlow():
                self.engine.flow_manager.handle_flow_rename(workflow, old_name=request.object_name, new_name=final_name)
            case BaseNode():
                self.engine.node_manager.handle_node_rename(workflow, old_name=request.object_name, new_name=final_name)
            case _:
                details = f"Attempted to rename an object named '{request.object_name}', but that object wasn't of a type supported for rename."
                return RenameObjectResultFailure(next_available_name=None, result_details=details)

        # Update the object table.
        workflow.objects.rename(request.object_name, final_name)

        details = f"Successfully renamed object '{request.object_name}' to '{final_name}'."
        log_level = logging.DEBUG
        if final_name != request.requested_name:
            details += f" Originally requested the name '{request.requested_name}', but that was taken."
            log_level = logging.WARNING
        if log_level == logging.WARNING:
            result_details = ResultDetails(message=details, level=logging.WARNING)
        else:
            result_details = details
        return RenameObjectResultSuccess(final_name=final_name, result_details=result_details)

    @handles(ClearAllObjectStateRequest)
    async def on_clear_all_object_state_request(self, request: ClearAllObjectStateRequest) -> ResultPayload:
        """Close every open workflow, and release the held objects kept for any workflow or none, here and in every worker."""
        if not request.i_know_what_im_doing:
            details = "Attempted to clear all object state and delete everything. Failed because they didn't know what they were doing."
            return ClearAllObjectStateResultFailure(result_details=details)

        try:
            await self.engine.aclose_all_workflows()
        except Exception as e:
            details = f"Attempted to clear all object state and delete everything. Failed with exception: {e}"
            return ClearAllObjectStateResultFailure(result_details=details)

        # Clear all event suppression
        self.engine.event_manager.clear_event_suppression()

        details = "Successfully cleared all object state (deleted everything)."
        return ClearAllObjectStateResultSuccess(result_details=details)

    @handles(SetSelectionRequest)
    def on_set_selection_request(self, request: SetSelectionRequest, workflow: WorkflowRuntime) -> ResultPayload:
        try:
            selection = self.update_selection(
                workflow.objects,
                request.names,
                request.mode,
                type_name=request.type_name,
                library_name=request.library_name,
            )
        except ValueError as e:
            return SetSelectionResultFailure(result_details=str(e))
        if request.notify_clients:
            self.engine.event_manager.put_event(workflow.execution_event(SelectionChangedEvent(selection=selection)))
        return SetSelectionResultSuccess(selection=selection, result_details="Selection updated.")

    @handles(FrameNodesRequest)
    def on_frame_nodes_request(self, request: FrameNodesRequest, workflow: WorkflowRuntime) -> ResultPayload:
        # An empty list means the same as none, as an agent may send either.
        node_names = request.node_names or workflow.objects.selection
        if not node_names:
            details = (
                "Attempted to frame nodes in the editor. Failed because no nodes were named and none are selected."
            )
            return FrameNodesResultFailure(result_details=details)
        for name in node_names:
            if workflow.objects.get_as_type(name, BaseNode) is None:
                details = (
                    f"Attempted to frame node '{name}' in the editor. Failed because no node with that name exists."
                )
                return FrameNodesResultFailure(result_details=details)
        self.engine.event_manager.put_event(
            workflow.execution_event(FrameNodesEvent(node_names=node_names, mode=request.mode))
        )
        return FrameNodesResultSuccess(node_names=node_names, result_details="Asked the editor to show the nodes.")

    @handles(GetSelectionRequest)
    def on_get_selection_request(self, _request: GetSelectionRequest, workflow: WorkflowRuntime) -> ResultPayload:
        return GetSelectionResultSuccess(selection=workflow.objects.selection, result_details="Retrieved selection.")

    def get_filtered_subset[T](
        self,
        name: str | Pattern | None = None,
        type: type[T] | None = None,  # noqa: A002
    ) -> dict[str, T]:
        """Filter a dictionary by key pattern and/or value type.

        Args:
            name: A regex pattern string or compiled pattern to match keys
            type: A type to match values

        Returns:
            A new filtered dictionary containing only matching key-value pairs
        """
        return self._objects_or_empty().get_filtered_subset(name=name, type=type)

    def update_selection(
        self,
        objects: WorkflowObjects,
        patterns: list[str],
        mode: SelectionMode,
        *,
        type_name: str | None = None,
        library_name: str | None = None,
    ) -> list[str]:
        """Change the open workflow's selection and return it.

        A pattern that is the name of a node selects that node, whatever characters the name has.
        Any other pattern is a case-sensitive wildcard where `*` matches any run of characters and `?` any
        one character, like "node*". Nothing else is special, so brackets match themselves. With no patterns, `type_name` alone
        selects every node of that class name, `library_name` alone every node from that library, and both
        the nodes of that class name from that library. With neither, the selection is replaced by nothing.

        Raises:
            ValueError: A pattern with no `*` or `?` matches no node, or `type_name` and `library_name` match none.
        """
        if mode == SelectionMode.CLEAR:
            objects.replace_selection([])
            return objects.selection

        # Only nodes can be selected, not flows.
        all_objects = objects.get_filtered_subset(type=BaseNode)
        names = []
        for pattern in patterns:
            if pattern in all_objects:
                names.append(pattern)
                continue
            if "*" not in pattern and "?" not in pattern:
                msg = f"Attempted to select '{pattern}'. Failed because no node with that name exists."
                raise ValueError(msg)
            wildcard = self._wildcard_regex(pattern)
            names.extend(n for n in all_objects if wildcard.fullmatch(n))
        if type_name is not None or library_name is not None:
            matching = [
                n
                for n, o in all_objects.items()
                if (type_name is None or type(o).__name__ == type_name)
                and (library_name is None or o.metadata.get("library") == library_name)
            ]
            if not matching:
                msg = self._no_node_for_type_and_library_message(type_name, library_name)
                raise ValueError(msg)
            names.extend(matching)

        match mode:
            case SelectionMode.ADD:
                objects.add_to_selection(names)
            case SelectionMode.DESELECT:
                objects.remove_from_selection(names)
            case SelectionMode.TOGGLE:
                objects.toggle_selection(names)
            case _:
                objects.replace_selection(names)
        return objects.selection

    @staticmethod
    def _wildcard_regex(pattern: str) -> re.Pattern[str]:
        """A regex for a wildcard pattern where only `*` and `?` are special, unlike fnmatch, which reads `[...]` as a set."""
        parts = []
        for char in pattern:
            if char == "*":
                parts.append(".*")
            elif char == "?":
                parts.append(".")
            else:
                parts.append(re.escape(char))
        return re.compile("".join(parts), re.DOTALL)

    @staticmethod
    def _no_node_for_type_and_library_message(type_name: str | None, library_name: str | None) -> str:
        if type_name is not None and library_name is not None:
            return f"Attempted to select nodes of type '{type_name}' in library '{library_name}'. Failed because no node matches."
        if type_name is not None:
            return f"Attempted to select nodes of type '{type_name}'. Failed because no node has that type."
        return f"Attempted to select nodes in library '{library_name}'. Failed because no node is in that library."

    def generate_name_for_object(self, type_name: str, requested_name: str | None = None) -> str:
        return self._objects_or_empty().generate_name(type_name=type_name, requested_name=requested_name)

    def add_object_by_name_in(self, workflow: WorkflowRuntime, name: str, obj: object) -> None:
        objects = workflow.objects
        objects.add(name, obj)
        if isinstance(obj, ControlFlow):
            obj._set_workflow(workflow)
        if isinstance(obj, BaseNode):
            # The one place a node joins a workflow, so every node in `workflow.objects` knows it.
            obj._set_workflow(workflow)
            # The workflow holding the node queues its changes, so they go when it closes.
            obj.set_change_listener(objects.note_queued_changes)

    def get_object_by_name(self, name: str) -> object:
        obj = self._objects_or_empty().get(name)
        if obj is None:
            raise KeyError(name)
        return obj

    def has_object_with_name(self, name: str) -> bool:
        return self._objects_or_empty().has(name)

    def attempt_get_object_by_name(self, name: str) -> Any | None:
        return self._objects_or_empty().get(name)

    def attempt_get_object_by_name_as_type[T](self, name: str, cast_type: type[T]) -> T | None:
        return self._objects_or_empty().get_as_type(name, cast_type)

    def del_obj_by_name_in(self, workflow: WorkflowRuntime, name: str) -> None:
        objects = workflow.objects
        # Does the object have any children? delete those
        obj = objects.get(name)
        if obj is None:
            raise KeyError(name)
        if isinstance(obj, BaseNodeElement):
            children = obj.find_elements_by_type(BaseNodeElement)
            for child in children:
                obj.remove_child(child)
                if isinstance(child, BaseNode):
                    workflow.handle_request(DeleteNodeRequest(child.name))
                    return
                if isinstance(child, Parameter) and isinstance(obj, BaseNode):
                    workflow.handle_request(RemoveParameterFromNodeRequest(child.name, obj.name))
                    return
        if isinstance(obj, BaseNode):
            obj.set_change_listener(None)
            objects.forget_queued_changes(obj)
        objects.remove(name)

    def take_nodes_with_queued_changes(self) -> list[BaseNode]:
        """Return the nodes with queued UI changes, in queue order, and forget them.

        The bound workflow's nodes. Work bound to no workflow runtime takes those of every open
        workflow, or on a worker of every runtime it keeps, so it never has to choose one. A closed
        workflow's queued changes went with it.
        """
        bound = bound_workflow.get()
        if isinstance(bound, WorkflowRuntime):
            return bound.objects.take_nodes_with_queued_changes()

        nodes: list[BaseNode] = []
        for workflow in [*self.engine.open_workflows.all_open(), *self.engine.worker_workflows.all_kept()]:
            nodes.extend(workflow.objects.take_nodes_with_queued_changes())
        return nodes

    def _objects_or_empty(self) -> WorkflowObjects:
        """The open workflow's objects for a lookup, which finds none when no workflow is open.

        Only lookups read through here. Adding or removing an object needs a workflow to hold it.
        """
        workflow = self.engine.current_workflow_or_none()
        if workflow is None:
            return WorkflowObjects()
        return workflow.objects
