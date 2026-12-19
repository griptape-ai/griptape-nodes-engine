from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple

from pydantic import BaseModel, Field, field_validator, model_validator

from griptape_nodes.node_library.library_declarations import (
    LibraryDeclaration,
    LifecycleStage,
    LifecycleStageNodeProperty,
    ModelCatalogLibraryProperty,
    NodeDeclaration,
    find_model_catalog,
    resolve_node_models,
)
from griptape_nodes.retained_mode.beta_features import BetaFeature, parse_library_beta_features
from griptape_nodes.retained_mode.managers.fitness_problems.libraries.duplicate_node_registration_problem import (
    DuplicateNodeRegistrationProblem,
)
from griptape_nodes.retained_mode.managers.fitness_problems.libraries.duplicate_widget_registration_problem import (
    DuplicateWidgetRegistrationProblem,
)
from griptape_nodes.retained_mode.managers.resource_components.resource_instance import (
    Requirements,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from griptape_nodes.exe_types.node_types import BaseNode
    from griptape_nodes.node_library.advanced_node_library import AdvancedNodeLibrary, MCPTool
    from griptape_nodes.node_library.library_declarations import ResolvedModel
    from griptape_nodes.retained_mode.managers.event_manager import EventManager
    from griptape_nodes.retained_mode.managers.fitness_problems.libraries.library_problem import LibraryProblem

logger = logging.getLogger("griptape_nodes")

_constructing_node: ContextVar[bool] = ContextVar("_library_registry_constructing_node", default=False)
# Set by ``constructing_node(throwaway=True)``; see there.
_constructing_throwaway_node: ContextVar[bool] = ContextVar(
    "_library_registry_constructing_throwaway_node", default=False
)


class LibraryRegistryError(KeyError):
    """A library or node type could not be registered or resolved.

    Subclasses ``KeyError`` because a failed lookup is what callers already handle, but renders its
    message plainly. ``KeyError.__str__`` reprs its argument, so an artist-facing sentence raised as
    a bare ``KeyError`` reaches a result's details wrapped in quotes.
    """

    def __str__(self) -> str:
        if not self.args:
            return ""
        return str(self.args[0])


class LibraryNameAndVersion(NamedTuple):
    library_name: str
    library_version: str


class Dependencies(BaseModel):
    """Pip packages that need to be installed for this library.

    Dependencies are declared in two sets, because a library needs far less installed to be
    *edited* than to be *run*:

    - ``pip_dependencies`` (edit-time): everything needed to import the library's node modules
      and instantiate its nodes. The orchestrator installs these, so they are what the editor,
      workflow loading, and parameter/trait behavior depend on. Keep this set light.
    - ``pip_dependencies_exec`` (execution-time): the heavy packages only ``process`` needs
      (torch, diffusers, and friends). These are installed into a separate environment and are
      only on ``sys.path`` where nodes actually execute, so they never enter the orchestrator's
      import path and cannot collide with another library's pins there.

    A library that declares no execution dependencies is entirely edit-time, and it runs in
    the orchestrator.

    ``pip_install_flags`` applies to both installs, since flags in practice configure where
    packages come from (index URLs, ``--find-links``, backend selection) rather than which set
    is being installed.
    """

    pip_dependencies: list[str] | None = None
    pip_dependencies_exec: list[str] | None = None
    pip_install_flags: list[str] | None = None


class ResourceRequirements(BaseModel):
    """Resource requirements for a library.

    Specifies what system resources (OS, compute backends) the library needs.
    Example: {"platform": (["linux", "windows"], "has_any"), "arch": "x86_64", "compute": (["cuda", "cpu"], "has_all")}

    ``required`` is the only tier: without it the library cannot run. Execution refuses with the
    reason and editing is unaffected, so a cuda-only library stays fully editable on a laptop.
    """

    required: Requirements | None = None

    @field_validator("required", mode="before")
    @classmethod
    def convert_lists_to_tuples(cls, v: Any) -> Any:
        """Convert list values to tuples for requirements loaded from JSON.

        JSON arrays become Python lists, but the Requirements type expects tuples
        for (value, comparator) pairs.
        """
        if v is None:
            return None

        if not isinstance(v, dict):
            return v

        converted = {}
        comparator_tuple_length = 2
        for key, value in v.items():
            # Check if value is a list with exactly 2 elements where second is a string (comparator)
            if isinstance(value, list) and len(value) == comparator_tuple_length and isinstance(value[1], str):
                converted[key] = tuple(value)
            else:
                converted[key] = value
        return converted


class LibraryMetadata(BaseModel):
    """Metadata that explains details about the library, including versioning and search details."""

    author: str
    description: str
    library_version: str
    engine_version: str
    tags: list[str]
    dependencies: Dependencies | None = None
    # If True, this library will be surfaced to Griptape Nodes customers when listing Node Libraries available to them.
    is_griptape_nodes_searchable: bool = True
    # Resource requirements for this library. If None, library is assumed to work on any platform.
    resources: ResourceRequirements | None = None
    # Declarative properties / capabilities for this library. Applies to all nodes in the library.
    # See griptape_nodes.node_library.library_declarations for the supported types.
    declarations: list[LibraryDeclaration] = Field(default_factory=list)

    @model_validator(mode="after")
    def _reject_multiple_model_catalogs(self) -> LibraryMetadata:
        # Node references and the duplicate-id check assume a single catalog
        # (see library_declarations.find_model_catalog, which returns the first).
        # Two catalogs would let the second one's models go unseen, so reject the
        # ambiguity here where all declarations are visible together.
        catalog_count = sum(1 for d in self.declarations if isinstance(d, ModelCatalogLibraryProperty))
        if catalog_count > 1:
            msg = (
                f"Library declares {catalog_count} 'model_catalog' declarations; at most one is allowed. "
                f"Merge the providers into a single 'model_catalog'."
            )
            raise ValueError(msg)
        return self


class IconVariant(BaseModel):
    """Icon variant for light and dark themes."""

    light: str
    dark: str


class NodeDeprecationReplacement(BaseModel):
    """A node to use in place of a deprecated node. It may live in another library."""

    # Left out when the replacement is in the deprecated node's own library.
    library: str | None = None
    node_type: str

    def library_name(self, deprecated_node_library: str) -> str:
        """The library the replacement is registered in."""
        return self.library or deprecated_node_library


class NodeDeprecationMetadata(BaseModel):
    """Metadata about a deprecated node."""

    deprecation_message: str | None = None
    removal_version: str | None = None
    # Checked once every library has loaded and when one registers or unloads; an unresolved one is a library problem.
    replacements: list[NodeDeprecationReplacement] = Field(default_factory=list)


class DeprecatedNodeNotice(BaseModel):
    """A node its library marks deprecated, reported to clients apart from the library's problems.

    Deprecation isn't a fault in the library, so it travels on its own instead of as a problem that
    clients would show as an error.
    """

    node_type: str
    display_name: str
    deprecation_message: str | None = None
    removal_version: str | None = None
    # As declared in the manifest; a replacement without a library is in the deprecated node's own library.
    replacements: list[NodeDeprecationReplacement] = Field(default_factory=list)


class NodeMetadata(BaseModel):
    """Metadata about each node within the library, which informs where in the hierarchy it sits, details on usage, and tags to assist search."""

    category: str
    description: str
    display_name: str
    tags: list[str] | None = None
    icon: str | IconVariant | None = None
    color: str | None = None
    group: str | None = None
    deprecation: NodeDeprecationMetadata | None = None
    is_node_group: bool | None = None
    # True for node types users should not add from the node library or search, such as a publish
    # target's Configuration node, which the engine creates, or a deprecated node kept only so older
    # workflows still open. The node still loads and works when a workflow already holds it.
    # Nothing reads this yet: the editor does not filter on it, so it currently has no visible effect.
    hidden_from_library: bool | None = None
    # Declarative properties / capabilities for this node.
    # See griptape_nodes.node_library.library_declarations for the supported types.
    declarations: list[NodeDeclaration] = Field(default_factory=list)

    def deprecation_notice(self, node_type: str) -> DeprecatedNodeNotice | None:
        """The node's deprecation, or None when the node isn't deprecated.

        A node is deprecated when its metadata has a `deprecation` entry, which can carry a message
        and removal version, or when it declares its own `lifecycle_stage` of DEPRECATED. A node that
        only inherits a deprecated library's stage isn't: the library's own stage already says so.
        """
        declares_deprecated = any(
            isinstance(declaration, LifecycleStageNodeProperty) and declaration.stage == LifecycleStage.DEPRECATED
            for declaration in self.declarations
        )
        if self.deprecation is None and not declares_deprecated:
            return None

        notice = DeprecatedNodeNotice(node_type=node_type, display_name=self.display_name)
        if self.deprecation is not None:
            notice.deprecation_message = self.deprecation.deprecation_message
            notice.removal_version = self.deprecation.removal_version
            notice.replacements = list(self.deprecation.replacements)
        return notice


class CategoryDefinition(BaseModel):
    """Defines categories within a library, which influences how nodes are organized within an editor."""

    title: str
    description: str
    color: str
    icon: str
    group: str | None = None


class NodeDefinition(BaseModel):
    """Defines a node within a library, including class name and file name and metadata about the node."""

    class_name: str
    file_path: str
    metadata: NodeMetadata


class WorkflowNodeDefinition(BaseModel):
    """Defines a node whose behavior comes from a saved workflow file instead of a Python class.

    The workflow must contain at least one Start Flow node and one End Flow node. Its Start Flow
    parameters become the node's inputs and its End Flow parameters become the node's outputs.
    """

    # Node type name registered in the library, e.g. "ShoutText". This is what CreateNodeRequest
    # takes; there is no Python class in the library for it, so the author names it here.
    node_type: str
    # Path to the saved workflow `.py`, relative to the library JSON (absolute paths also work).
    workflow_path: str
    metadata: NodeMetadata


class Setting(BaseModel):
    """Defines a library-specific setting, which will automatically be injected into the user's Configuration."""

    category: str  # Name of the category in the config
    contents: dict[str, Any]  # The actual settings content
    description: str | None = None  # Optional description for the setting
    json_schema: dict[str, Any] | None = Field(
        default=None, alias="schema"
    )  # JSON schema for the setting (including enums)


class WidgetDefinition(BaseModel):
    """Defines a custom UI widget provided by the library.

    Widgets are pre-built ES module bundles that the frontend
    can dynamically load to render custom parameter UI.
    """

    name: str  # Widget name (e.g., "ColorGradientPicker")
    path: str  # Relative path to widget JS file (e.g., "widgets/ColorGradientPicker.js")
    description: str | None = None  # Optional description for documentation


class LibrarySchema(BaseModel):
    """Schema for a library definition file.

    The schema that defines the structure of a Griptape Nodes library,
    including the nodes and workflows it contains, as well as metadata about the
    library itself.
    """

    # Dependencies.pip_dependencies_exec is optional, so a manifest written against an earlier
    # schema still validates: its absence means every dependency is edit-time. 0.14.0 adds the
    # optional beta_features list, which older engines ignore. 0.15.0 adds the optional
    # documentation_path, which older engines ignore. 0.16.0 adds the optional
    # deprecation.replacements on node metadata, which older engines ignore.
    LATEST_SCHEMA_VERSION: ClassVar[str] = "0.16.0"

    name: str
    library_schema_version: str
    metadata: LibraryMetadata
    categories: list[dict[str, CategoryDefinition]]
    nodes: list[NodeDefinition]
    # Nodes generated from saved workflow files rather than Python classes.
    workflow_nodes: list[WorkflowNodeDefinition] | None = None
    workflows: list[str] | None = None
    scripts: list[str] | None = None
    settings: list[Setting] | None = None
    is_default_library: bool | None = None
    advanced_library_path: str | None = None
    widgets: list[WidgetDefinition] | None = None
    # Beta features this library defines. Kept as raw entries so one bad entry cannot fail the
    # whole manifest. parse_library_beta_features checks each one, and the load reports the
    # dropped ones as library problems.
    beta_features: list[Any] | None = None
    # Folder holding the library's docs, relative to the manifest. None means "docs" next to it.
    # Set it to reach docs outside the manifest's folder, such as "../docs" when the manifest sits
    # in a package subfolder.
    documentation_path: str | None = None

    def deprecated_nodes(self) -> list[DeprecatedNodeNotice]:
        """Every node and workflow node this library marks deprecated, in manifest order."""
        notices: list[DeprecatedNodeNotice] = []
        for node in self.nodes:
            notice = node.metadata.deprecation_notice(node.class_name)
            if notice is not None:
                notices.append(notice)
        for workflow_node in self.workflow_nodes or []:
            notice = workflow_node.metadata.deprecation_notice(workflow_node.node_type)
            if notice is not None:
                notices.append(notice)
        return notices


class LibraryRegistry:
    """Process-global registry of libraries and the node classes they contain.

    Registration imports library modules into `sys.modules` and hands out the resulting
    `type[BaseNode]` classes, so this state is inherently process-wide: every engine in
    the process shares the same imported modules and must share the same registry.
    """

    _libraries: ClassVar[dict[str, Library]] = {}
    _node_aliases: ClassVar[dict[str, Library]] = {}
    _collision_node_names_to_library_names: ClassVar[dict[str, list[str]]] = {}
    # Track registered widgets per library: {library_name: set(widget_names)}
    _registered_widgets: ClassVar[dict[str, set[str]]] = {}

    @classmethod
    def _clear(cls) -> None:
        """Drop every registered library and its tracking state.

        This is the deliberate reset for this process-global registry: `tests/e2e/conftest.py`
        calls it between cases. Centralizes the store list here so renaming a `ClassVar`
        updates this one method rather than silently degrading callers that would otherwise
        clear stores by name.
        """
        cls._libraries.clear()
        cls._node_aliases.clear()
        cls._collision_node_names_to_library_names.clear()
        cls._registered_widgets.clear()

    @classmethod
    def generate_new_library(
        cls,
        library_data: LibrarySchema,
        *,
        mark_as_default_library: bool = False,
        advanced_library: AdvancedNodeLibrary | None = None,
    ) -> Library:
        if library_data.name in cls._libraries:
            msg = f"Library '{library_data.name}' already registered."
            raise LibraryRegistryError(msg)
        library = Library(
            library_data=library_data, is_default_library=mark_as_default_library, advanced_library=advanced_library
        )
        cls._libraries[library_data.name] = library
        return library

    @classmethod
    def unregister_library(cls, library_name: str, *, event_manager: EventManager) -> None:
        if library_name not in cls._libraries:
            msg = f"Library '{library_name}' was requested to be unregistered, but it wasn't registered in the first place."
            raise LibraryRegistryError(msg)

        library = cls._libraries[library_name]
        advanced_library = library.get_advanced_library()

        # Teardown hook — called before any deregistration.
        if advanced_library:
            try:
                advanced_library.before_library_unregistered(library.get_library_data(), library)
            except Exception as err:
                logger.error(
                    "Failed to call before_library_unregistered for library '%s': %s",
                    library_name,
                    err,
                )
                # Continue — a failing teardown must not prevent unregistration.

        cls._deregister_tracked_handlers(library, event_manager=event_manager)

        # Clean up registered widgets for this library
        cls.unregister_widgets_for_library(library_name)

        # Now delete the library from the registry.
        del cls._libraries[library_name]

    @classmethod
    def _deregister_tracked_handlers(cls, library: Library, *, event_manager: EventManager) -> None:  # noqa: C901
        """Remove everything the engine registered on the library's behalf at load time."""
        if library._registered_app_event_listeners:
            for event_type, listener in library._registered_app_event_listeners:
                event_manager.remove_listener_for_app_event(event_type, listener)
            library._registered_app_event_listeners.clear()

        if library._registered_execution_event_listeners:
            for event_type, listener in library._registered_execution_event_listeners:
                event_manager.remove_listener_for_execution_event(event_type, listener)
            library._registered_execution_event_listeners.clear()

        if library._registered_pre_dispatch_hooks:
            for hook in library._registered_pre_dispatch_hooks:
                event_manager.remove_pre_dispatch_hook(hook)
            library._registered_pre_dispatch_hooks.clear()

        if library._registered_post_dispatch_hooks:
            for request_type, hook in library._registered_post_dispatch_hooks:
                event_manager.remove_post_dispatch_hook(request_type, hook)
            library._registered_post_dispatch_hooks.clear()

        if library._registered_request_handler_types:
            for request_type in library._registered_request_handler_types:
                event_manager.remove_manager_from_request_type(request_type)
            library._registered_request_handler_types.clear()

        library._mcp_tools.clear()

    @classmethod
    def get_library(cls, name: str) -> Library:
        if name not in cls._libraries:
            msg = f"Library '{name}' not found"
            raise LibraryRegistryError(msg)
        return cls._libraries[name]

    @classmethod
    def list_libraries(cls) -> list[str]:
        # Put the default libraries first.
        default_libraries = [k for k, v in cls._libraries.items() if v.is_default_library()]
        other_libraries = [k for k, v in cls._libraries.items() if not v.is_default_library()]
        sorted_list = default_libraries + other_libraries
        return sorted_list

    @classmethod
    def register_node_type_from_library(cls, library: Library, node_class_name: str) -> LibraryProblem | None:
        """Register a node type from a library. Returns a LibraryProblem if registration fails."""
        # Does a node class of this name already exist?
        library_collisions = LibraryRegistry.get_libraries_with_node_type(node_class_name)
        if library_collisions:
            library_data = library.get_library_data()
            if library_data.name in library_collisions:
                logger.error(
                    "Attempted to register node class '%s' from library '%s', but a node with that name from that library was already registered",
                    node_class_name,
                    library_data.name,
                )
                return DuplicateNodeRegistrationProblem(class_name=node_class_name, library_name=library_data.name)

        return None

    @classmethod
    def register_widget_from_library(
        cls, library_name: str, widget_name: str
    ) -> DuplicateWidgetRegistrationProblem | None:
        """Register a widget from a library. Returns a LibraryProblem if registration fails."""
        # Initialize the set for this library if needed
        if library_name not in cls._registered_widgets:
            cls._registered_widgets[library_name] = set()

        # Check if widget is already registered for this library
        if widget_name in cls._registered_widgets[library_name]:
            logger.error(
                "Attempted to register widget '%s' from library '%s', but a widget with that name from that library was already registered",
                widget_name,
                library_name,
            )
            return DuplicateWidgetRegistrationProblem(widget_name=widget_name, library_name=library_name)

        # Register the widget
        cls._registered_widgets[library_name].add(widget_name)
        return None

    @classmethod
    def unregister_widgets_for_library(cls, library_name: str) -> None:
        """Unregister all widgets for a library (used during library unload)."""
        if library_name in cls._registered_widgets:
            del cls._registered_widgets[library_name]

    @classmethod
    def get_node_display_name(cls, library_name: str, node_type: str) -> str:
        """The display name of a registered node type, or the node type itself when it isn't registered."""
        library = cls._libraries.get(library_name)
        if library is None or not library.has_node_type(node_type):
            return node_type
        return library.get_node_metadata(node_type).display_name or node_type

    @classmethod
    def get_libraries_with_node_type(cls, node_type: str) -> list[str]:
        libraries = []
        for library_name, library in cls._libraries.items():
            if library.has_node_type(node_type):
                libraries.append(library_name)
        return libraries

    @classmethod
    def get_library_for_node_type(cls, node_type: str, specific_library_name: str | None = None) -> Library:
        if specific_library_name is None:
            # Find its library.
            libraries_with_node_type = LibraryRegistry.get_libraries_with_node_type(node_type)
            if len(libraries_with_node_type) == 1:
                specific_library_name = libraries_with_node_type[0]
                dest_library = cls.get_library(specific_library_name)
            elif len(libraries_with_node_type) > 1:
                msg = f"Attempted to create a node of type '{node_type}' with no library name specified. The following libraries have nodes in them with the same name: {libraries_with_node_type}. In order to disambiguate, specify the library this node should come from."
                raise LibraryRegistryError(msg)
            else:
                msg = f"No node type '{node_type}' could be found in any of the libraries registered."
                raise LibraryRegistryError(msg)
        else:
            # See if the library exists.
            dest_library = cls.get_library(specific_library_name)

        return dest_library

    @classmethod
    def create_node(
        cls,
        node_type: str,
        name: str,
        metadata: dict[Any, Any] | None = None,
        specific_library_name: str | None = None,
    ) -> BaseNode:
        dest_library = cls.get_library_for_node_type(node_type=node_type, specific_library_name=specific_library_name)

        with cls.constructing_node():
            return dest_library.create_node(node_type=node_type, name=name, metadata=metadata)

    @classmethod
    @contextmanager
    def constructing_node(cls, *, throwaway: bool = False) -> Iterator[None]:
        """Mark the enclosed block as a node ``__init__`` running on the calling task.

        Sets the same task-local flag that ``create_node`` sets. Use at
        any direct construction site that bypasses ``create_node``
        (e.g. ``type(node)(name=...)`` or ``node_class(name=...)`` for
        an ephemeral probe / reference node), so:

        the parameter-mutation-during-aprocess detector skips the
        declarative ``add_parameter`` calls inside the constructed node's
        ``__init__`` (otherwise it would fire once per parameter declared
        by the helper instance).

        Pass ``throwaway=True`` for a node no client ever sees, such as the
        serializer's reference copy or a type probe. It sends no element
        events: saving an image serializes the whole flow into its metadata,
        one reference copy per node, so those events grew with nodes times
        saved images.
        """
        token = _constructing_node.set(True)
        throwaway_token = _constructing_throwaway_node.set(True) if throwaway else None
        try:
            yield
        finally:
            if throwaway_token is not None:
                _constructing_throwaway_node.reset(throwaway_token)
            _constructing_node.reset(token)

    @classmethod
    def is_constructing_node(cls) -> bool:
        """Return True if a node ``__init__`` is currently running on the calling task.

        The parameter-mutation-during-aprocess strict-mode detector consults
        this so it can fire from outside ``LibraryRegistry`` without owning
        its own depth counter. The flag is set by ``create_node`` and by
        ``constructing_node()``.
        """
        return _constructing_node.get()

    @classmethod
    def is_constructing_throwaway_node(cls) -> bool:
        """Return True inside ``constructing_node(throwaway=True)``."""
        return _constructing_throwaway_node.get()

    @classmethod
    def get_all_library_schemas(cls) -> dict[str, dict]:
        """Get schemas from all loaded libraries.

        Returns:
            Dictionary mapping category names to their JSON Schema dicts
        """
        schemas = {}

        # Get explicit schemas from loaded libraries
        for library in cls._libraries.values():
            library_data = library.get_library_data()
            if library_data.settings:
                for setting in library_data.settings:
                    if setting.json_schema:
                        schemas[setting.category] = {
                            "type": "object",
                            "properties": setting.json_schema,
                            "title": setting.description or f"{setting.category.title()} Settings",
                        }
                    else:
                        # Create fallback schema for settings without explicit schemas
                        schemas[setting.category] = {
                            "type": "object",
                            "title": setting.description or f"{setting.category.title()} Settings",
                        }

        return schemas


class NodeTypeEntry:
    """A node type registered in a Library, resolved to its class on demand.

    Holds the node's class name plus either an already-imported class (eager
    registration) or a zero-argument loader that imports the class on first
    ``resolve()`` (lazy registration). Either way the resolved class is cached,
    so a node's module is imported at most once. When registered lazily, the
    module is imported the first time the class is actually needed (node
    creation, execution, or introspection) rather than at library load time, so
    startup never pays the import cost of node modules that are never used, and
    an import failure surfaces to whichever caller first resolves the entry.
    """

    def __init__(
        self,
        class_name: str,
        *,
        node_class: type[BaseNode] | None = None,
        loader: Callable[[], type[BaseNode]] | None = None,
    ) -> None:
        self.class_name = class_name
        self._resolved = node_class
        self._loader = loader

    def resolve(self) -> type[BaseNode]:
        """Return the node class, importing its module on first use for a lazy entry.

        Not thread-safe: assumes resolution happens on a single thread (the event loop).
        Concurrent callers could each run the loader (a double import). This holds today
        because lazy entries are only resolved on the event loop -- workers force eager
        loading, so their entries are already resolved before any threaded access.
        """
        if self._resolved is None:
            if self._loader is None:
                msg = f"Node type '{self.class_name}' has neither a resolved class nor a loader."
                raise RuntimeError(msg)
            self._resolved = self._loader()
        return self._resolved


class Library:
    """A collection of nodes curated by library author.

    Handles registration and creation of nodes.
    """

    _library_data: LibrarySchema
    _is_default_library: bool
    # Fast lookup from node class name to its registration entry (which resolves
    # the class on demand -- see NodeTypeEntry) and to its metadata.
    _node_types: dict[str, NodeTypeEntry]
    _node_metadata: dict[str, NodeMetadata]
    # Valid beta features from the manifest, parsed on first use and kept because the manifest
    # can't change while loaded.
    _beta_features: dict[str, BetaFeature] | None
    _advanced_library: AdvancedNodeLibrary | None
    # Tracks handlers registered on behalf of this library so they can be
    # deregistered automatically when the library is unloaded.
    _registered_app_event_listeners: list[tuple[type, Callable]]
    _registered_execution_event_listeners: list[tuple[type, Callable]]
    _registered_pre_dispatch_hooks: list[Callable]
    _registered_post_dispatch_hooks: list[tuple[type, Callable]]
    _registered_request_handler_types: list[type]
    _mcp_tools: list[MCPTool]

    def __init__(
        self,
        library_data: LibrarySchema,
        *,
        is_default_library: bool = False,
        advanced_library: AdvancedNodeLibrary | None = None,
    ) -> None:
        self._library_data = library_data

        # If they didn't make it explicit, allow an override.
        if self._library_data.is_default_library is None:
            self._library_data.is_default_library = is_default_library

        self._is_default_library = self._library_data.is_default_library

        self._node_types = {}
        self._node_metadata = {}
        self._beta_features = None
        self._advanced_library = advanced_library
        self._registered_app_event_listeners = []
        self._registered_execution_event_listeners = []
        self._registered_pre_dispatch_hooks = []
        self._registered_post_dispatch_hooks = []
        self._registered_request_handler_types = []
        self._mcp_tools = []

    def get_beta_features(self) -> dict[str, BetaFeature]:
        """The valid beta features this library declares, keyed by id, including expired ones."""
        if self._beta_features is None:
            self._beta_features = parse_library_beta_features(
                self._library_data.name, self._library_data.beta_features or []
            ).features
        return dict(self._beta_features)

    def get_registered_app_event_listeners(self) -> list[tuple[type, Callable]]:
        return list(self._registered_app_event_listeners)

    def get_registered_execution_event_listeners(self) -> list[tuple[type, Callable]]:
        return list(self._registered_execution_event_listeners)

    def get_registered_pre_dispatch_hooks(self) -> list[Callable]:
        return list(self._registered_pre_dispatch_hooks)

    def get_registered_post_dispatch_hooks(self) -> list[tuple[type, Callable]]:
        """Return the (request_type, callback) pairs this library has registered as post-dispatch hooks.

        The request type is tracked alongside the callback because removal is
        per-request-type. Returns a copy; mutating the returned list has no effect.
        """
        return list(self._registered_post_dispatch_hooks)

    def get_registered_request_handler_types(self) -> list[type]:
        """Return the request payload types whose handlers this library has registered.

        Tracked for two purposes:
        - **Teardown**: the engine calls this during ``unregister_library`` to remove
          all handlers automatically when the library is unloaded.
        - **Introspection**: other libraries or nodes can call this to discover what
          request types this library exposes, then use ``dataclasses.fields()`` and
          ``typing.get_type_hints()`` on each type to inspect its field schema.

        Returns a copy; mutating the returned list has no effect.
        """
        return list(self._registered_request_handler_types)

    def get_mcp_tools(self) -> list[MCPTool]:
        """Return the request types this library exposes on the engine's MCP server.

        Returns a copy; mutating the returned list has no effect.
        """
        return list(self._mcp_tools)

    def register_new_node_type(self, node_class: type[BaseNode], metadata: NodeMetadata) -> LibraryProblem | None:
        """Register a new node type in this library. Returns a LibraryProblem if registration fails, or None if all clear."""
        # We only need to register the name of the node within the library.
        node_class_as_str = node_class.__name__

        # Let the registry know.
        library_problem = LibraryRegistry.register_node_type_from_library(
            library=self, node_class_name=node_class_as_str
        )

        self._node_types[node_class_as_str] = NodeTypeEntry(node_class_as_str, node_class=node_class)
        self._node_metadata[node_class_as_str] = metadata
        return library_problem

    def register_lazy_node_type(
        self, node_class_name: str, metadata: NodeMetadata, loader: Callable[[], type[BaseNode]]
    ) -> LibraryProblem | None:
        """Register a node type without importing its module yet.

        The class is imported on first use via ``loader`` (see ``NodeTypeEntry``),
        so an import failure surfaces when the node is first created rather than
        at library load time. The registry key is the caller-supplied
        ``node_class_name`` (the library JSON's declared class name), since the
        class is not imported here to read its ``__name__``. Returns a
        LibraryProblem if registration fails (e.g. a cross-library name
        collision), or None if all clear.
        """
        library_problem = LibraryRegistry.register_node_type_from_library(library=self, node_class_name=node_class_name)

        self._node_types[node_class_name] = NodeTypeEntry(class_name=node_class_name, loader=loader)
        self._node_metadata[node_class_name] = metadata
        return library_problem

    def unregister_node_type(self, node_class_name: str) -> None:
        """Remove a single node type from this library.

        Exists to support incremental re-registration (e.g. an agent iterates on a sandbox
        node's source code during a session). Does not touch existing node instances of this
        class that are already living in a flow; callers are responsible for deleting and
        recreating them if they want the new class to take effect.
        """
        if node_class_name not in self._node_types:
            msg = (
                f"Node type '{node_class_name}' was requested to be unregistered from library "
                f"'{self._library_data.name}', but it wasn't registered in the first place."
            )
            raise LibraryRegistryError(msg)
        del self._node_types[node_class_name]
        self._node_metadata.pop(node_class_name, None)

    def get_library_data(self) -> LibrarySchema:
        return self._library_data

    def get_models_for_node_type(self, node_type: str) -> list[ResolvedModel]:
        """Resolve the catalog models a node type is declared to use.

        Returns the models referenced by the node's ``model_usage`` /
        ``model_provider_usage`` declarations, resolved against this library's
        ``model_catalog`` declaration. Returns an empty list when the node
        declares no model usage or the library declares no catalog.

        Raises:
            KeyError: if ``node_type`` is not registered in this library.
        """
        node_metadata = self._node_metadata.get(node_type)
        if node_metadata is None:
            msg = f"Node type '{node_type}' not found in library '{self._library_data.name}'"
            raise LibraryRegistryError(msg)
        catalog = find_model_catalog(self._library_data.metadata.declarations)
        if catalog is None:
            return []
        return resolve_node_models(catalog, node_metadata.declarations)

    def create_node(
        self,
        node_type: str,
        name: str,
        metadata: dict[Any, Any] | None = None,
    ) -> BaseNode:
        """Create a new node instance of the specified type."""
        if not self.has_node_type(node_type):
            msg = f"Node type '{node_type}' not found in library '{self._library_data.name}'"
            raise LibraryRegistryError(msg)
        # Resolve the class, importing its module now if it was registered lazily.
        # An import failure propagates to the caller (e.g. the CreateNode handler,
        # which substitutes an Error Proxy node carrying the failure reason).
        node_class = self._node_types[node_type].resolve()
        # Inject the metadata ABOUT the node from the Library
        # into the node's metadata blob.
        if metadata is None:
            metadata = {}
        # Dump to a JSON-safe dict so downstream consumers (and the workflow
        # serializer in particular) only ever see plain literals — no Pydantic
        # models, no StrEnum members. Without this, a NodeMetadata carrying a
        # LifecycleStageNodeProperty would leak through to the generated workflow
        # as a Python repr (e.g. `<LifecycleStage.BETA: 'BETA'>`), which is not
        # valid Python.
        library_node_metadata_model = self._node_metadata.get(node_type)
        if library_node_metadata_model is None:
            metadata["library_node_metadata"] = {}
        else:
            metadata["library_node_metadata"] = library_node_metadata_model.model_dump(mode="json")
        metadata["library"] = self._library_data.name
        metadata["node_type"] = node_type
        node = node_class(name=name, metadata=metadata)
        return node

    def get_registered_nodes(self) -> list[str]:
        """Get a list of all registered node types."""
        return list(self._node_types.keys())

    def has_node_type(self, node_type: str) -> bool:
        return node_type in self._node_types

    def get_node_metadata(self, node_type: str) -> NodeMetadata:
        if node_type not in self._node_metadata:
            msg = f"Node type '{node_type}' not found in library '{self._library_data.name}'"
            raise LibraryRegistryError(msg)
        return self._node_metadata[node_type]

    def get_node_class(self, node_type: str) -> type[BaseNode]:
        """Return the BaseNode subclass registered under `node_type`.

        For callers that need the class itself, e.g. classmethod checks like
        `allow_outgoing_connection_by_class`, rather than an instance produced
        by `create_node`.

        Imports the node's module now if it was registered lazily; the import
        failure propagates to the caller.
        """
        if node_type not in self._node_types:
            msg = f"Node type '{node_type}' not found in library '{self._library_data.name}'"
            raise LibraryRegistryError(msg)
        return self._node_types[node_type].resolve()

    def get_categories(self) -> list[dict[str, CategoryDefinition]]:
        return self._library_data.categories

    def is_default_library(self) -> bool:
        return self._is_default_library

    def get_metadata(self) -> LibraryMetadata:
        return self._library_data.metadata

    def get_advanced_library(self) -> AdvancedNodeLibrary | None:
        """Get the advanced library instance for this library.

        Returns:
            The AdvancedNodeLibrary instance, or None if not set
        """
        return self._advanced_library

    def get_nodes_by_base_type(self, base_type: type) -> list[str]:
        """Get all node types in this library that are subclasses of the specified base type.

        Resolving a lazily-registered node type imports its module, so the first call on a
        lazily-loaded library imports every node module in it (to test each against
        ``base_type``); a node whose module fails to import is skipped rather than aborting
        the scan. Callers on the event loop should be aware this can block on those imports.

        Args:
            base_type: The base class to filter by (e.g., StartNode, ControlNode)

        Returns:
            List of node type names that extend the base type
        """
        matching_nodes = []
        for node_type, entry in self._node_types.items():
            try:
                node_class = entry.resolve()
            except (ImportError, AttributeError, TypeError):
                logger.debug(
                    "Skipping node type '%s' in library '%s' while scanning for base type '%s': module failed to import.",
                    node_type,
                    self._library_data.name,
                    base_type.__name__,
                    exc_info=True,
                )
                continue
            if issubclass(node_class, base_type):
                matching_nodes.append(node_type)
        return matching_nodes


def get_declared_models(node: BaseNode) -> list[ResolvedModel]:
    """Resolve the catalog models a node is declared to use.

    Reads the ``library`` and ``node_type`` that ``Library.create_node`` injects
    into the node's metadata, looks up that library, and resolves the node's
    ``model_usage`` / ``model_provider_usage`` declarations against its
    ``model_catalog``. A node calls this to build its model dropdown from the
    catalog, passing only ``self`` -- it never restates its own library/type,
    nothing is stored on the node, and nothing is serialized.

    The catalog is library-local, so this is an in-process lookup that resolves
    correctly in both the orchestrator and a worker subprocess, including from
    ``__init__``. Each returned ``ResolvedModel`` carries the model descriptor
    (``model.display_name``, ``model.provider_model_id``) the node needs to map
    a dropdown selection back to the provider's model id.

    Returns an empty list when the node declares no model usage, its library
    declares no catalog, or the library/type cannot be resolved (e.g. a node
    constructed outside the normal library path).
    """
    library_name = node.metadata.get("library")
    node_type = node.metadata.get("node_type")
    if not isinstance(library_name, str) or not isinstance(node_type, str):
        return []
    try:
        library = LibraryRegistry.get_library(name=library_name)
        return library.get_models_for_node_type(node_type)
    except KeyError:
        return []
