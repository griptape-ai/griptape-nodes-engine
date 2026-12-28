from __future__ import annotations

import inspect
from dataclasses import dataclass, fields
from typing import TYPE_CHECKING, Any

from pydantic import TypeAdapter

from griptape_nodes.retained_mode.events.base_events import RequestPayload

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from griptape_nodes.exe_types.flow import ControlFlow
    from griptape_nodes.exe_types.node_types import BaseNode
    from griptape_nodes.node_library.library_registry import Library, LibrarySchema
    from griptape_nodes.retained_mode.events.base_events import (
        AppPayload,
        ExecutionPayload,
        ResultPayload,
    )

_BASE_REQUEST_FIELDS = frozenset(field.name for field in fields(RequestPayload))


@dataclass(frozen=True)
class MCPTool:
    """A request type a library exposes as a tool on the engine's MCP server.

    The tool is named after the request type, its description is the request's docstring, and
    its input schema comes from the request's fields.

    Attributes:
        request_type: A request type this library handles, returned from get_request_handlers().
            It must also be registered with @PayloadRegistry.register.
        read_only: Whether the tool only reads state. Clients use this to decide which tools
            need the user's approval and which to offer in read-only modes.
    """

    request_type: type[RequestPayload]
    read_only: bool = False

    def description(self) -> str | None:
        """Return the request's docstring, dedented, or None if the request has none.

        A dataclass without a docstring gets one listing its signature, which names the fields
        every request carries; that counts as none.
        """
        doc = self.request_type.__doc__
        if not doc or doc.startswith(f"{self.request_type.__name__}("):
            return None
        return inspect.cleandoc(doc)

    def input_schema(self) -> dict[str, Any]:
        """Return the JSON schema of the request's fields, which agents fill in to call the tool.

        The schema's own title and description are left out, since they repeat the tool's name and
        description. So are the fields every request carries, such as `request_id`: the server or
        its transport sets them, never an agent.

        Raises pydantic.errors.PydanticUserError if a field's type has no JSON schema.
        """
        schema = TypeAdapter(self.request_type).json_schema()
        trimmed = {key: value for key, value in schema.items() if key not in ("title", "description")}
        trimmed["properties"] = {
            name: value for name, value in schema.get("properties", {}).items() if name not in _BASE_REQUEST_FIELDS
        }
        required = [name for name in schema.get("required", []) if name not in _BASE_REQUEST_FIELDS]
        if required:
            trimmed["required"] = required
        else:
            trimmed.pop("required", None)
        return trimmed


class AdvancedNodeLibrary:
    """Base class for advanced node libraries with callback support.

    Library modules can inherit from this class to provide custom initialization
    and cleanup logic that runs before and after node loading.

    Example usage:
        ```python
        # In your library's advanced library module file:
        from griptape_nodes.node_library.advanced_node_library import AdvancedNodeLibrary

        class MyLibrary(AdvancedNodeLibrary):
            def before_library_nodes_loaded(self, library_data, library):
                # Set up any prerequisites before nodes are loaded
                print(f"About to load nodes for {library_data.name}")

            def after_library_nodes_loaded(self, library_data, library):
                # Perform any cleanup or additional setup after nodes are loaded
                print(f"Finished loading {len(library.get_registered_nodes())} nodes")
        ```
    """

    def before_library_nodes_loaded(self, library_data: LibrarySchema, library: Library) -> None:
        """Called before any nodes are loaded from the library.

        This method is called after the library instance is created but before
        any individual node classes are dynamically loaded and registered.

        Args:
            library_data: The library schema containing metadata and node definitions
            library: The library instance that will contain the loaded nodes
        """

    def after_library_nodes_loaded(self, library_data: LibrarySchema, library: Library) -> None:
        """Called after all nodes have been loaded from the library.

        This method is called after all node classes have been successfully
        loaded and registered with the library.

        Args:
            library_data: The library schema containing metadata and node definitions
            library: The library instance containing the loaded nodes
        """

    def before_library_unregistered(self, library_data: LibrarySchema, library: Library) -> None:
        """Called before the library is unregistered from the engine.

        Called before the engine deregisters any event listeners, pre-dispatch hooks,
        post-dispatch hooks, or request handlers, and before the library is removed
        from LibraryRegistry.
        Use it to release external resources acquired during load — Python bindings,
        GPU contexts, background threads, connection pools, etc.

        Errors raised here are logged and swallowed; unregistration continues
        regardless so a failing teardown cannot leave the engine in a stuck state.

        Args:
            library_data: The library schema containing metadata and node definitions
            library: The library instance being unregistered
        """

    def get_request_handlers(
        self,
    ) -> list[
        tuple[
            type[RequestPayload],
            Callable[[RequestPayload], ResultPayload] | Callable[[RequestPayload], Awaitable[ResultPayload]],
        ]
    ]:
        """Return request/response handlers to register with the engine.

        Each entry is a (request_type, handler) pair. The library must own the
        request_type — it should be a RequestPayload subclass defined within
        this library's package. Each request type maps to exactly one handler
        engine-wide; attempting to register a type that already has a handler
        raises a ValueError, surfaced as a RequestHandlerRegistrationProblem.

        The engine registers all returned handlers after after_library_nodes_loaded()
        and deregisters them automatically when the library is unloaded.

        Both sync and async handler callables are supported.

        **Registered per process.** Every library loads on the orchestrator, so its
        handlers always serve requests dispatched there. A library whose nodes execute
        in a worker also loads in that worker, which registers its own copy; the two
        processes never forward handler requests to each other.

        **Singleton handlers only.** This mechanism is for services where exactly
        one library is the provider (e.g. colour conversion, ML inference). For
        competing-provider scenarios — where multiple libraries can each handle the
        same request type and the caller selects one by name at dispatch time (e.g.
        ``PublishWorkflowRequest``) — use ``LibraryManager.on_register_event_handler()``
        in your ``after_library_nodes_loaded`` callback instead. Unification of the
        two registration systems is tracked as future work.

        **Introspection.** Once a library is loaded, other libraries or nodes can
        discover which request types it registered and inspect their field schemas
        using standard Python APIs::

            from griptape_nodes.node_library.library_registry import LibraryRegistry
            import dataclasses, typing

            library = LibraryRegistry.get_library("My Library Name")
            for request_type in library.get_registered_request_handler_types():
                hints = typing.get_type_hints(request_type)
                fields = dataclasses.fields(request_type)
                # hints: {field_name: type, ...}
                # fields: tuple of dataclasses.Field objects with name/default/metadata

        Example:
            def get_request_handlers(self):
                return [
                    (ConvertColorspaceRequest, self._handle_convert_colorspace),
                ]
        """
        return []

    def get_mcp_tools(self) -> list[MCPTool]:
        """Return the request types to expose as tools on the engine's MCP server.

        Each request type must also be returned from get_request_handlers(), so a library can
        only expose requests it handles itself, and must be registered with
        @PayloadRegistry.register, so the engine's request gates can read it on the wire. A tool
        that breaks either rule is reported as an MCPToolRegistrationProblem and none of the
        library's tools are exposed.

        The engine registers the tools after get_request_handlers() and removes them when the
        library is unloaded.

        **Where the tools appear.** Library tools are kept apart from the engine's own tools, so
        a client only pays for the products it uses. With the server at ``/mcp/``:

        - ``/mcp/libraries/<slug>/`` serves only this library's tools.
        - ``/mcp/?libraries=<slug>,<slug>`` serves the engine's tools plus the named libraries'.

        The slug is the library name in lowercase, with each run of spaces and punctuation
        replaced by one underscore, so "Acme Render Tools" becomes ``acme_render_tools``.

        Example:
            def get_mcp_tools(self):
                return [
                    MCPTool(ListRendersRequest, read_only=True),
                    MCPTool(StartRenderRequest),
                ]
        """
        return []

    def get_post_dispatch_hooks(
        self,
    ) -> list[
        tuple[
            type[RequestPayload],
            Callable[[RequestPayload, ResultPayload], None]
            | Callable[[RequestPayload, ResultPayload], Awaitable[None]],
        ]
    ]:
        """Return post-dispatch hooks to register with the engine.

        Each entry is a (request_type, callback) pair. After the engine's own
        handler for that request type produces a result, the callback is invoked
        with (request, result). Unlike get_request_handlers(), this does not claim
        the request type — any number of libraries may hook the same type, and the
        engine's handler still runs normally.

        The engine registers all returned hooks after after_library_nodes_loaded()
        and deregisters them automatically when the library is unloaded.

        Both sync and async callbacks are supported. Sync callbacks run in a worker
        thread; async callbacks run on the engine's event loop and must not block it.

        **Notification only.** The callback's return value is ignored and it cannot
        alter the result or fail the operation. A callback that raises is logged and
        otherwise ignored.

        **Usually detached.** Whenever the engine has a live event loop the hook is
        scheduled as a detached task, so the result reaches the client without waiting
        for it. Some paths have no such loop — CLI commands, bootstrap workflow runs,
        worker threads — and there the hook runs inline and blocks the caller until it
        returns, on a transient loop rather than the engine's. Keep hooks quick, or move
        slow work off-process, if they may fire on those paths.

        **Both outcomes.** The callback is invoked for successes and failures alike,
        including failures produced by an exception escaping the handler. Branch on
        the result type to filter.

        **Exact type matching.** A hook registered for a request type fires only for
        that exact type, not for its subclasses.

        **Read-only arguments.** Do not mutate the request or the result: both are
        still referenced by the result event the engine is about to serialize. Fields
        marked ``omit_from_result`` have already been cleared on the request the hook
        receives.

        **Do not issue engine requests from a hook.** The engine's operation-depth and
        node-execution state is process-wide, so a request issued from a hook can
        perturb an in-flight operation. Do external work (HTTP, file writes) instead.

        **Registered per process.** Hooks are registered on the event manager of
        whichever process loads the library. A library whose nodes execute in a worker
        loads in both processes, so each copy observes only the requests its own
        process handles.

        **Not durable.** In-flight hooks are abandoned at process exit. Do not use
        them where delivery must be guaranteed.

        Example:
            def get_post_dispatch_hooks(self):
                return [
                    (SaveWorkflowRequest, self._on_workflow_saved),
                ]
        """
        return []

    def get_execution_event_listeners(
        self,
    ) -> list[tuple[type[ExecutionPayload], Callable[[ExecutionPayload], None]]]:
        """Return execution event listeners to register with the engine.

        Each entry is an (event_type, callback) pair. While Griptape Nodes runs a workflow, it
        calls the callback with the event each time one of that type happens. Where
        get_post_dispatch_hooks() reacts to a request the engine handled, these react to what
        happens during a run. ``NodeStartProcessEvent`` and ``NodeFinishProcessEvent`` report
        every node a workflow runs.

        The engine registers all returned listeners after after_library_nodes_loaded()
        and deregisters them automatically when the library is unloaded.

        **Keep it quick.** The workflow waits for the callback to return, so a slow one holds
        it up. Hand slow work (network calls, file writes) to a background thread.

        **Synchronous only.** Async callbacks are rejected and reported as a library problem.

        **Notification only.** The return value is ignored. A callback that raises is logged
        and otherwise ignored, and the workflow carries on.

        **Exact type matching.** A listener registered for an event type fires only for that
        exact type, not for its subclasses.

        **Don't modify the event.** Other listeners receive the same one.

        Example:
            def get_execution_event_listeners(self):
                return [
                    (NodeStartProcessEvent, self._on_node_start),
                    (NodeFinishProcessEvent, self._on_node_finish),
                ]
        """
        return []

    def validate_flow_before_run(self, flow: ControlFlow, nodes: list[BaseNode]) -> list[Exception] | None:
        """Validate a flow, and the nodes about to run, before they start.

        Unlike the other hooks on this class, this one can block: a non-empty return, or a
        raised exception, is reported as a validation failure and stops the run. Every
        library's hook runs and every failure is collected, so fixing one library's rejection
        doesn't require a second attempt just to find the next one. Keep it quick; the run
        waits for this to return.

        Called once per fresh, user-initiated entry point — starting a flow, or resolving a
        single node — not for an automatic continuation of a run already validated at its
        entry point (a subflow or loop-iteration start). `nodes` includes nodes nested inside
        groups, but not a `WorkflowNode`'s subflow, which is only built once it starts running.
        """

    def get_app_event_listeners(
        self,
    ) -> list[
        tuple[
            type[AppPayload],
            Callable[[AppPayload], None] | Callable[[AppPayload], Awaitable[None]],
        ]
    ]:
        """Return app event listeners to register with the engine.

        Each entry is an (event_type, callback) pair. App events are things that happen to
        Griptape Nodes itself, such as a setting or the current project changing. The callback
        is called with the event each time one of that type happens.

        The engine registers all returned listeners after after_library_nodes_loaded()
        and deregisters them automatically when the library is unloaded. Because libraries load
        while Griptape Nodes starts up, a listener for ``AppInitializationComplete`` does not
        hear the startup that loaded the library.

        Both sync and async callbacks are supported. A callback that raises is logged and
        otherwise ignored, and the other listeners still run.

        **Exact type matching.** A listener registered for an event type fires only for that
        exact type, not for its subclasses.

        Example:
            def get_app_event_listeners(self):
                return [
                    (ConfigChanged, self._on_config_changed),
                ]
        """
        return []
