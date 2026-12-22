from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from griptape_nodes.node_library.library_registry import DeprecatedNodeNotice
from griptape_nodes.retained_mode.events.base_events import (
    AppPayload,
    RequestPayload,
    ResultPayloadFailure,
    ResultPayloadSuccess,
    SkipTheLineMixin,
    WorkflowNotAlteredMixin,
)
from griptape_nodes.retained_mode.events.payload_registry import PayloadRegistry


class InitializationPhase(StrEnum):
    """Initialization phase types for engine startup."""

    LIBRARIES = "libraries"
    WORKFLOWS = "workflows"


class InitializationStatus(StrEnum):
    """Status types for initialization progress."""

    LOADING = "loading"
    COMPLETE = "complete"
    FAILED = "failed"


@dataclass
class OrganizationInfo:
    """Organization information from Griptape Cloud."""

    id: str
    name: str


class WorkflowRunState(StrEnum):
    """Whether an open workflow has a run in progress."""

    IDLE = "idle"
    # Includes a debug run paused at a breakpoint, which still holds the workflow's line.
    RUNNING = "running"


@dataclass(frozen=True)
class OpenWorkflowState:
    """What an open workflow is doing, as `OpenWorkflowInfo` reports it and `WorkflowStateChangedEvent` announces.

    Args:
        has_unsaved_changes: Whether a request changed the workflow since it opened or its own file
            was last written. A Save As that leaves the workflow on its original file keeps it.
        run_state: Whether a run of the workflow is in progress.
        queued_run_count: Runs waiting for the run in progress to end.
        last_run_error: Why the latest run failed, or None when none failed. Cleared when the next run
            starts, and left None by a run that succeeded or was cancelled.
        undo_label: What `UndoRequest` would take back, such as "Set Parameter Value", or None when
            there is nothing to undo.
        redo_label: What `RedoRequest` would put back, or None when there is nothing to redo.
    """

    has_unsaved_changes: bool = False
    run_state: WorkflowRunState = WorkflowRunState.IDLE
    queued_run_count: int = 0
    last_run_error: str | None = None
    undo_label: str | None = None
    redo_label: str | None = None


@dataclass
class OpenWorkflowInfo:
    """A workflow the engine has open, as the heartbeat reports it.

    Args:
        workflow_id: The workflow's id, which a request envelope's `open_workflow_id` names.
        name: The workflow's name.
        display_name: The name to show for the workflow, such as on an editor tab. Not unique. Never
            empty: a workflow with no name shows its file name, or "Untitled" while unsaved.
        workflow_file_path: Path to the workflow file. None exactly while the workflow is unsaved.
        is_saved: Whether the workflow has a file, for clients that are not sent its path.
        has_active_flow: Whether the workflow has a current flow.
        description: The workflow's description, or None when it has none.
        image: The workflow's thumbnail as its metadata names it: a file name under the
            `save_workflow_thumbnail` situation, or a URL. None when it has none.
        is_template: Whether the workflow is a template.
        state: Its unsaved changes and runs.
    """

    workflow_id: str
    name: str
    display_name: str
    workflow_file_path: str | None
    is_saved: bool
    has_active_flow: bool
    description: str | None
    image: str | None
    is_template: bool
    state: OpenWorkflowState = field(default_factory=OpenWorkflowState)


@runtime_checkable
class ReportsOpenWorkflow(Protocol):
    """A result that reports the workflow open after its request. Post-dispatch hooks run bound to it.

    Args:
        open_workflow: The workflow open after the request: the one it opened, used, or moved to.
            None when there is none.
    """

    open_workflow: OpenWorkflowInfo | None


@dataclass
class UserInfo:
    """User information from Griptape Cloud."""

    id: str
    email: str
    name: str | None = None


@dataclass
@PayloadRegistry.register
class AppStartSessionRequest(RequestPayload):
    """Start a new application session.

    Use when: Initializing client connections, beginning new workflow sessions,
    setting up isolated execution environments, managing session state.

    Results: AppStartSessionResultSuccess (with session ID) | AppStartSessionResultFailure (session creation error)
    """

    # A client that names itself is listed on the session (see SessionClient) so engine
    # discovery can show who is attached. Blank client_id keeps today's anonymous join.
    client_id: str = ""
    client_type: str = ""
    client_label: str = ""


@dataclass
@PayloadRegistry.register
class AppStartSessionResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Session started successfully.

    Args:
        session_id: Unique identifier for the created session
    """

    session_id: str


@dataclass
@PayloadRegistry.register
class AppStartSessionResultFailure(ResultPayloadFailure):
    """Session start failed. Common causes: resource constraints, initialization error."""


@dataclass
@PayloadRegistry.register
class AppGetSessionRequest(RequestPayload):
    """Get the current session information.

    Use when: Checking session status, retrieving session details,
    validating session state, debugging session issues.

    Results: AppGetSessionResultSuccess (with session ID) | AppGetSessionResultFailure (session error)
    """


@dataclass
@PayloadRegistry.register
class AppGetSessionResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Session information retrieved successfully, with the state of the engine holding it.

    A client takes this as its snapshot of the engine when it connects to the session, and again
    when the session heartbeat reports a new run id, since discovery may not list that engine.

    Args:
        session_id: Current session identifier (None if no active session)
        engine_version: Current engine version string
        engine_run_id: Id minted when this engine started, never saved. A new value means the engine restarted.
        engine_os: Platform StrEnum value where the engine is running (windows, darwin, linux)
        is_initializing: Whether the engine is loading libraries and workflows, at startup or on a library reload
    """

    session_id: str | None
    engine_version: str
    engine_run_id: str
    engine_os: str
    is_initializing: bool


@dataclass
@PayloadRegistry.register
class AppGetSessionResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """Session information retrieval failed. Common causes: session not found, access error."""


@dataclass
@PayloadRegistry.register
class AppInitializationComplete(AppPayload):
    """Application initialization completed successfully. All subsystems ready."""

    libraries_to_download: list[str] = field(default_factory=list)
    libraries_to_register: list[str] = field(default_factory=list)
    workflows_to_register: list[str] = field(default_factory=list)
    models_to_download: list[str] = field(default_factory=list)
    skip_library_loading: bool = False
    # When True, this process is a dedicated library worker. The library to load is
    # taken from the first entry in libraries_to_register. Multiple workers can run
    # simultaneously for different libraries.
    is_worker: bool = False
    # Set by short-lived engines (workflow subprocesses and script runs) that can run beside a live
    # orchestrator, which owns any library resets still waiting for a restart.
    defer_pending_library_resets: bool = False
    # When True, this worker serves no single library: it loads every enabled library and runs the
    # nodes the orchestrator routes to it, such as the members of an Isolated Execution group. Only
    # meaningful together with is_worker; libraries_to_register is ignored.
    is_general_purpose_worker: bool = False
    # URL of the static file server the host process runs for this workspace. The engine serves
    # nothing itself, so when unset it assumes the host's default address (see StaticFilesManager).
    static_server_base_url: str | None = None
    # `Engine.engine_run_id` of the engine that sent the event. The event goes out once, at startup,
    # so a client that stays connected while the engine restarts (one on a relay) sees the restart
    # without waiting for a heartbeat. A client whose own connection dropped never receives it and
    # reads the heartbeat instead. The host process forwards a worker's copy too (`is_worker` True)
    # carrying the worker's own id, so clients read it only when `is_worker` is False.
    engine_run_id: str | None = None


@dataclass
@PayloadRegistry.register
class WorkflowOpenedEvent(AppPayload):
    """A workflow opened. Every client gets it, whichever client, script or library opened the workflow.

    A request that loads a file into the workflow it opens sends this once the file has built the
    graph, so a client can read it right away. Until then, `ListOpenWorkflowsRequest` and the
    heartbeat already list the workflow. A build that fails closes it without a
    `WorkflowClosedEvent`, unless closing it fails, which leaves it open and sends this event.

    Args:
        open_workflow: The workflow that opened.
    """

    open_workflow: OpenWorkflowInfo


@dataclass
@PayloadRegistry.register
class WorkflowClosedEvent(AppPayload):
    """An open workflow closed. Requests that name its id now fail with `WorkflowNotOpenResultFailure`.

    Sent only for a workflow that had a `WorkflowOpenedEvent`.

    Args:
        workflow_id: Id of the workflow that closed, as `ListOpenWorkflowsRequest` lists it.
    """

    workflow_id: str


@dataclass
@PayloadRegistry.register
class WorkflowStateChangedEvent(AppPayload):
    """An open workflow's unsaved changes or runs changed. Every client gets it, whichever client made the change.

    Not sent while a workflow is still building: its `WorkflowOpenedEvent` carries its state.

    Args:
        workflow_id: Id of the workflow, as `ListOpenWorkflowsRequest` lists it.
        state: Its state now.
    """

    workflow_id: str
    state: OpenWorkflowState


@dataclass
@PayloadRegistry.register
class WorkflowDetailsChangedEvent(AppPayload):
    """What clients are told of an open workflow, other than its state, changed. Every client gets it.

    Sent for a change to its name, file, description, thumbnail, template flag or whether it has a flow,
    whichever request made it. Not sent while a workflow is still building: its `WorkflowOpenedEvent` carries them.

    Args:
        open_workflow: The workflow as it is now.
    """

    open_workflow: OpenWorkflowInfo


@dataclass
@PayloadRegistry.register
class AppConnectionEstablished(AppPayload):
    """Notification that a connection to the API has been established."""


@dataclass
class LibraryLoadStatus:
    """Load outcome for a single library, used to render the startup status table.

    Carries raw data only; how each fitness value maps to icons, colors, and
    labels is a presentation choice owned by the application layer.

    Args:
        library_name: Library name from metadata, or None if never resolved.
        library_version: Library version string, or None if unknown.
        library_path: Path to the library JSON file or sandbox directory.
        fitness: LibraryFitness value (e.g. "GOOD", "FLAWED", "UNUSABLE").
        disabled: True when the library is disabled in the user's config.
        problems: Collated problem summary, or None when there are none.
        deprecated_nodes: The nodes the library marks deprecated. Not problems: show them as a
            notice. Empty when the library didn't load.
    """

    library_name: str | None
    library_version: str | None
    library_path: str | None
    fitness: str
    disabled: bool
    problems: str | None = None
    deprecated_nodes: list[DeprecatedNodeNotice] = field(default_factory=list)


@dataclass
@PayloadRegistry.register
class EngineReadyEvent(AppPayload):
    """Event signaling the engine finished initialization and can receive events.

    Broadcast by the orchestrator at the end of app initialization and again after
    a library reload, once libraries and workflows have loaded. The application
    layer listens for this to render its library status table and (on initial
    start) its "engine ready" banner; presentation is owned by the app, not the
    engine. Other consumers (the GUI, the desktop app) can react to the same
    event and its structured library data.

    Args:
        libraries: Load outcome for every library attempted this pass.
        is_initial_start: True on first engine startup, False on a reload. The app
            uses this to show the ready banner only on the initial start.
    """

    libraries: list[LibraryLoadStatus] = field(default_factory=list)
    is_initial_start: bool = True


@dataclass
@PayloadRegistry.register
class AppSessionStartedEvent(AppPayload):
    """Notification that a session has started and workers can be spawned."""

    session_id: str


@dataclass
@PayloadRegistry.register
class EngineInitializationProgress(AppPayload):
    """Real-time progress updates during engine initialization (libraries and workflows loading).

    Args:
        phase: Current initialization phase (libraries or workflows)
        item_name: Name of the library or workflow being loaded
        status: Current status of the item (loading, complete, or failed)
        current: Number of items completed so far
        total: Total number of items to load
        error: Error message if status is failed, None otherwise
    """

    phase: InitializationPhase
    item_name: str
    status: InitializationStatus
    current: int
    total: int
    error: str | None = None
    is_worker: bool = False


@dataclass
@PayloadRegistry.register
class LibraryLoadedNotification(AppPayload):
    """Notification that a library has finished loading, including its fitness outcome.

    Raised by the process that owns the library's record, so listeners including the GUI can update
    their view of library health. For a library whose nodes execute in a worker that process is the
    orchestrator, once it has accepted the worker's load report.

    Args:
        library_name: Name of the library that was loaded.
        fitness: Final fitness value (LibraryManager.LibraryFitness string).
        problem_details: Human-readable summary of problems, or None if there are none.
    """

    library_name: str
    fitness: str
    problem_details: str | None = None


@dataclass
@PayloadRegistry.register
class ReportLibraryLoadedResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The orchestrator recorded the worker's load outcome."""


@dataclass
@PayloadRegistry.register
class ReportLibraryLoadedResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The orchestrator had no record of the library the worker reported on."""


@dataclass
@PayloadRegistry.register
class ReportGeneralPurposeWorkerReadyResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The orchestrator recorded that its general-purpose worker is ready."""


@dataclass
@PayloadRegistry.register
class ConfigChanged(AppPayload):
    """Configuration value changed notification.

    Emitted whenever a config value is modified via set_config_value() or
    set_config_category(). Allows managers to respond to specific config changes.

    Args:
        key: The config key that changed (e.g., "workspace_directory").
             Empty string ("") indicates the entire config was replaced.
        old_value: Previous value before the change
        new_value: New value after the change
    """

    key: str
    old_value: Any
    new_value: Any


@dataclass
@PayloadRegistry.register
class SecretChanged(AppPayload):
    """Secret value mutation notification.

    Emitted by the orchestrator's SecretsManager after a secret is set or
    deleted. WorkerManager listens for this and fans out a refresh signal to
    every registered worker so their os.environ shadow picks up the new value
    from the shared .env file.

    The secret value itself is intentionally not carried in this event --
    workers re-read from the shared .env file on the same machine.

    Args:
        key: The secret name (normalized) that changed.
    """

    key: str


@dataclass
@PayloadRegistry.register
class CurrentProjectChanged(AppPayload):
    """Current project switched notification.

    Emitted by the orchestrator's ProjectManager after a post-init project
    activation succeeds. WorkerManager listens for this and fans out an
    ActivateProjectRequest to every registered worker so they adopt the
    orchestrator's project even on a "shallow" switch (same workspace and
    library config) that would not otherwise restart them.

    Emitted on every successful activation that changed the project, including
    during boot: boot activations precede worker spawn, so those emissions fan
    out to zero workers, and a worker registering into that window is sent its
    first activation by the registration handler.

    Args:
        project_id: The opaque id of the new current project (SYSTEM_DEFAULTS_KEY
            for system defaults). A worker boots like the orchestrator, so the
            same registry id resolves in both processes.
    """

    project_id: str


@dataclass
@PayloadRegistry.register
class GetEngineVersionRequest(RequestPayload):
    """Get the engine version information.

    Use when: Checking compatibility, displaying version info,
    debugging engine issues, validating engine capabilities.

    Results: GetEngineVersionResultSuccess (with version numbers) | GetEngineVersionResultFailure (version error)
    """


@dataclass
@PayloadRegistry.register
class GetEngineVersionResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Engine version retrieved successfully.

    Args:
        major: Major version number
        minor: Minor version number
        patch: Patch version number
    """

    major: int
    minor: int
    patch: int


@dataclass
@PayloadRegistry.register
class GetEngineVersionResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """Engine version retrieval failed. Common causes: version not available, system error."""


@dataclass
@PayloadRegistry.register
class AppEndSessionRequest(RequestPayload):
    """End the current application session.

    Use when: Closing client connections, cleaning up session resources,
    terminating workflow sessions, implementing logout functionality.

    Results: AppEndSessionResultSuccess (with session ID) | AppEndSessionResultFailure (cleanup error)
    """


@dataclass
@PayloadRegistry.register
class AppEndSessionResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Session ended successfully.

    Args:
        session_id: Identifier of the ended session (None if no session was active)
    """

    session_id: str | None


@dataclass
@PayloadRegistry.register
class AppEndSessionResultFailure(ResultPayloadFailure):
    """Session end failed. Common causes: session not found, cleanup error."""


@dataclass
@PayloadRegistry.register
class AppJoinSessionRequest(RequestPayload):
    """Join the named session, which must be the active one, and list the client on it.

    Start creates-or-joins without naming a session; Join is for a client that already holds a
    session id, e.g. one restored from storage, and wants the engine to refuse a stale id.
    """

    session_id: str
    client_id: str = ""
    client_type: str = ""
    client_label: str = ""


@dataclass
@PayloadRegistry.register
class AppJoinSessionResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    session_id: str


@dataclass
@PayloadRegistry.register
class AppJoinSessionResultFailure(ResultPayloadFailure):
    """Join failed: no session is active, or the named one is not the active session."""


@dataclass
@PayloadRegistry.register
class AppLeaveSessionRequest(RequestPayload):
    """Delist a client from the active session without ending it."""

    client_id: str


@dataclass
@PayloadRegistry.register
class AppLeaveSessionResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The client is no longer listed; leaving when never listed succeeds too."""


@dataclass
@PayloadRegistry.register
class AppLeaveSessionResultFailure(ResultPayloadFailure):
    """Leave failed because no session is active."""


@dataclass
@PayloadRegistry.register
class SessionHeartbeatRequest(RequestPayload, SkipTheLineMixin):
    """Request clients can use ensure the engine session is still active."""


@dataclass
@PayloadRegistry.register
class SessionHeartbeatResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Session heartbeat successful. Session is active and responsive.

    Also carries the engine state that changes while a client stays connected. A new run id means
    the engine restarted, and the client takes a fresh `AppGetSessionRequest` snapshot.

    Args:
        session_id: The engine's active session. A client that sees another one has lost its own.
        engine_run_id: Id minted when this engine started, never saved. A new value means the engine restarted.
        is_initializing: Whether the engine is loading libraries and workflows, at startup or on a library reload
    """

    session_id: str
    engine_run_id: str
    is_initializing: bool


@dataclass
@PayloadRegistry.register
class SessionHeartbeatResultFailure(ResultPayloadFailure):
    """Session heartbeat failed. Common causes: session inactive, network error, timeout."""


@dataclass
@PayloadRegistry.register
class EngineHeartbeatRequest(RequestPayload, SkipTheLineMixin):
    """Request clients can use to discover active engines and their status.

    A client connected to a session follows the engine with `AppGetSessionRequest` and
    `SessionHeartbeatRequest` instead, since discovery may not list that engine.

    Attributes:
        heartbeat_id: Unique identifier for the heartbeat request, used to correlate requests and responses.

    """

    heartbeat_id: str


@dataclass
class SessionClient:
    """A client registered on the active session: an opaque id the client minted, its kind, and a display label."""

    client_id: str
    client_type: str
    connected_at: str
    client_label: str = ""


@dataclass
@PayloadRegistry.register
class EngineHeartbeatResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Engine heartbeat successful with comprehensive status information.

    Args:
        heartbeat_id: Unique identifier correlating with the request
        engine_version: Current engine version string
        engine_id: Unique engine identifier (None if not set)
        session_id: Current session identifier (None if no session)
        engine_run_id: Id minted when this engine started, never saved. Workflow ids are only
            valid while it stays the same; a new value means the engine restarted.
        timestamp: Heartbeat timestamp
        instance_type: Cloud instance type (None if not applicable)
        instance_region: Cloud instance region (None if not applicable)
        instance_provider: Cloud provider name (None if not applicable)
        deployment_type: Type of deployment (None if not applicable)
        current_workflow: Name of the open workflow when exactly one is open, else None
        workflow_file_path: Path to that workflow's file (None if there is none, or while it is unsaved)
        has_active_flow: Whether that workflow has a current flow (False if there is none)
        open_workflows: Every workflow the engine has open, in the order they were opened
        engine_name: Human-readable engine name
        engine_os: Platform StrEnum value where the engine is running (windows, darwin, linux)
        user: User information including ID, email, and name (None if not logged in)
        user_organization: User's organization information including ID and name (None if not logged in)
        orchestrator_engine_id: Engine id of the orchestrator that spawned this engine as a
            worker process, or None when this engine IS the orchestrator. A discovery client
            treats a non-None value as "this is a worker engine, nest it under that orchestrator".
    """

    heartbeat_id: str
    engine_version: str
    engine_id: str | None
    session_id: str | None
    timestamp: str
    instance_type: str | None
    instance_region: str | None
    instance_provider: str | None
    deployment_type: str | None
    current_workflow: str | None
    workflow_file_path: str | None
    has_active_flow: bool
    engine_name: str
    user: UserInfo | None
    user_organization: OrganizationInfo | None
    # Whether the engine is still running its initialization sequence (loading libraries and
    # workflows). Lets a client connecting mid-startup render a loading state instead of an
    # empty workflow list; the live EngineInitializationProgress stream fills in the detail.
    # Defaulted for backward compatibility with older clients.
    is_initializing: bool = False
    # Set on worker engines to the id of the orchestrator that spawned them; None on the
    # orchestrator itself. A discovery client uses this both to identify a worker engine
    # (worker <=> orchestrator_engine_id is not None) and to nest it under its parent.
    # Defaulted for backward compatibility with older clients.
    orchestrator_engine_id: str | None = None
    # Operating system the engine process is running on, so a client can tell apart several
    # local engines connected from different machines. Same vocabulary as
    # GetWorkflowRunCommandResultSuccess.engine_os -- a Platform value ("windows", "darwin",
    # "linux") for the client to map to a label and icon, not a name to show as-is. An
    # unrecognized platform falls back to `sys.platform`, so the set is open. A live engine
    # always fills this in, so the "" default means the heartbeat came from an engine too old
    # to report it -- a client should show nothing rather than guess.
    engine_os: str = ""
    # Clients that identified themselves to the active session (SessionManager.attach_client),
    # so a discovery client can tell a free engine from one another host is already driving.
    # Entries leave when the host is displaced or the session ends; nothing expires them, so a
    # host that crashed stays listed until then. Defaulted for backward compatibility.
    clients: list[SessionClient] = field(default_factory=list)
    # Every open workflow, oldest first. Defaulted for backward compatibility.
    open_workflows: list[OpenWorkflowInfo] = field(default_factory=list)
    # Changes on every engine restart, unlike session_id. None from an engine too old to report it.
    engine_run_id: str | None = None


@dataclass
@PayloadRegistry.register
class EngineHeartbeatResultFailure(ResultPayloadFailure):
    """Engine heartbeat failed.

    Args:
        heartbeat_id: Unique identifier correlating with the request
    """

    heartbeat_id: str


@dataclass
@PayloadRegistry.register
class SetEngineNameRequest(RequestPayload):
    """Set the human-readable engine name.

    Use when: Customizing engine identification, setting up engine instances,
    implementing engine management, branding engine instances.

    Args:
        engine_name: New name for the engine

    Results: SetEngineNameResultSuccess (with name) | SetEngineNameResultFailure (validation error)
    """

    engine_name: str


@dataclass
@PayloadRegistry.register
class SetEngineNameResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Engine name set successfully.

    Args:
        engine_name: The name that was set for the engine
    """

    engine_name: str


@dataclass
@PayloadRegistry.register
class SetEngineNameResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """Engine name setting failed.

    Args:
        error_message: Detailed error message describing the failure
    """

    error_message: str


@dataclass
@PayloadRegistry.register
class GetEngineNameRequest(RequestPayload):
    """Get the current engine name.

    Use when: Displaying engine information, checking engine identity,
    implementing engine management UIs, debugging engine issues.

    Results: GetEngineNameResultSuccess (with name) | GetEngineNameResultFailure (retrieval error)
    """


@dataclass
@PayloadRegistry.register
class GetEngineNameResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Engine name retrieved successfully.

    Args:
        engine_name: Current engine name
    """

    engine_name: str


@dataclass
@PayloadRegistry.register
class GetEngineNameResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """Engine name retrieval failed.

    Args:
        error_message: Detailed error message describing the failure
    """

    error_message: str


@dataclass
class UITargetInfo:
    """One part of the editor that can be shown, as the editor describes it.

    Args:
        id: Dotted id to give `ShowUITargetRequest`, such as `editor.menu.file.save-as`
        label: What the user sees for it, such as `Save As...`. Blank when the part has no label.
        args: The extra values the id needs, such as the `node` of `editor.canvas.node`
    """

    id: str
    label: str | None = None
    args: dict[str, str] = field(default_factory=dict)


@dataclass
@PayloadRegistry.register
class ShowUITargetRequest(RequestPayload):
    """Open a part of the editor and point at it, so you can show the user where something is.

    Use when: Telling the user where a menu item, setting, panel, node or parameter is. Also say where it is
    in words, since no editor may be connected to see it.
    Sends ShowUITargetEvent to the connected editors and waits up to 10 seconds for one to answer, so the
    result says whether it was shown. When the editor has no such part, the failure lists the ids it does
    have near the one you gave, so retry with one of those. The editor owns the ids, so ask
    ListUITargetsRequest for the exact one, such as `ListUITargetsRequest(under="editor.settings")`.

    Args:
        target: Dotted id of the part to show. It starts with the surface, `editor.`, then the area, such as
            `editor.menu`, `editor.panel`, `editor.sidebar`, `editor.settings` or `editor.canvas`, then the
            part, as in `editor.menu.file.save-as` or `editor.settings.editor.auto-save-enabled`.
            `editor.canvas` is the workflow the request runs in, and `editor.canvas.*` ids point at its nodes
            and parameters. When the user is viewing another workflow, the editor brings this one's tab
            forward first, so show `editor.canvas` to switch them to it when they ask. The show fails when
            that workflow isn't open in their editor.
        args: Extra values some ids take, as strings, such as `{"node": "Text One", "parameter": "text"}`
            for `editor.canvas.node.parameter`. ListUITargetsRequest gives the args each id takes.

    Results: ShowUITargetResultSuccess (an editor showed it) | ShowUITargetResultFailure (no target given, no
        editor answered in time, or the editor has no such part, with the ids near it)
    """

    target: str
    args: dict[str, str] = field(default_factory=dict)


@dataclass
@PayloadRegistry.register
class ShowUITargetResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """An editor reported that it showed the target."""


@dataclass
@PayloadRegistry.register
class ShowUITargetResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """No target was given, no editor answered in time, or the editor has no such part or has not drawn it.

    No answer happens with no editor connected or one that does not report back. Say where the part is in words.
    The same goes for an answer that does not say whether the editor showed it, which is a fault in the editor.

    Args:
        alternatives: Ids the editor has near the one asked for, such as the other items of the same menu.
            Empty when no target was given, no editor answered, or the editor named none.
    """

    alternatives: list[UITargetInfo] = field(default_factory=list)


@dataclass
@PayloadRegistry.register
class ShowUITargetEvent(AppPayload):
    """Ask the connected editors to open a part of the interface and point at it.

    The engine does not check `target`, since the editor owns the ids. The event goes to the editor window
    whose agent made the request, on the envelope's `response_topic`, or to every window on the session when
    the request names none. A client that is not an editor, such as a script that sent the agent request, gets
    it the same way, so it subscribes to its topic and answers, or the request times out. Each window answers
    with ReportUITargetAnswerRequest, naming `ask_id`. The engine
    uses the first answer that says `shown`, and otherwise the first answer. The envelope names no workflow,
    since most targets belong to the editor as a whole. `workflow_id` says which workflow canvas targets are in.

    Args:
        ask_id: Names the question, for the answer
        target: Dotted id of the part to show, such as `editor.menu.file.save-as`
        args: Extra values some ids take, such as the `node` of `editor.canvas.node`
        workflow_id: The open workflow the request ran in, whose canvas a target such as `editor.canvas.node`
            is on. For a canvas target, the editor brings this workflow's tab forward when another is in front.
            None when the request ran in none, which means the workflow in front of the user.
    """

    ask_id: str
    target: str
    args: dict[str, str] = field(default_factory=dict)
    workflow_id: str | None = None


@dataclass
@PayloadRegistry.register
class HideUITargetRequest(RequestPayload):
    """Close a part of the editor that is open, such as one ShowUITargetRequest opened.

    Use when: Tidying up after showing the user something, or clearing a menu, Settings page or popover that
    covers the next thing to show. Sends HideUITargetEvent to the editor and waits up to 10 seconds for it to
    answer.

    Args:
        target: Dotted id of the part to close, as ShowUITargetRequest takes it. Closing a part inside a menu,
            Settings or a popover closes what it is in. Left out, the editor closes everything the agent opened
            that is still open, newest first.

    Results: HideUITargetResultSuccess (the editor closed it, or it was not open) | HideUITargetResultFailure (no
        editor answered in time, or the editor has no such part or cannot close it, with the ids near it)
    """

    target: str | None = None


@dataclass
@PayloadRegistry.register
class HideUITargetResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The editor closed what was asked, or it was not open.

    Args:
        closed: The ids the editor closed. Empty when nothing asked about was open.
    """

    closed: list[str] = field(default_factory=list)


@dataclass
@PayloadRegistry.register
class HideUITargetResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """No editor answered in time, or the editor has no such part or cannot close it.

    Args:
        alternatives: Ids the editor has near the one asked for. Empty when no editor answered or it named none.
    """

    alternatives: list[UITargetInfo] = field(default_factory=list)


@dataclass
@PayloadRegistry.register
class HideUITargetEvent(AppPayload):
    """Ask the editor to close a part of the interface.

    Goes where ShowUITargetEvent goes, and the editor answers with ReportUITargetAnswerRequest, naming `ask_id`
    and setting `closed`. The engine uses the first answer that closed something, and otherwise the first answer.

    Args:
        ask_id: Names the question, for the answer
        target: Dotted id of the part to close, such as `editor.settings`. None closes everything the agent
            opened that is still open.
    """

    ask_id: str
    target: str | None = None


@dataclass
@PayloadRegistry.register
class ListUITargetsRequest(RequestPayload):
    """List the parts of the editor that can be shown right now, to find the id for ShowUITargetRequest.

    Use when: Before ShowUITargetRequest, to find the exact id and the args it takes. The editor lists its
    menus and their items, Settings pages and settings, panels and left rail popovers, and the nodes and
    parameters of the workflow the request runs in while it is in front of the user. Some parts are listed
    only once they are drawn, such as the node rows of a left rail popover while it is open. Ask for a prefix,
    since the whole list is long.
    Sends ListUITargetsEvent to the connected editors and waits up to 10 seconds for one to answer.

    Args:
        under: Dotted id to list beneath, such as `editor.menu.file`. The id itself is included. Left out, every
            part that can be shown.

    Results: ListUITargetsResultSuccess (with the parts) | ListUITargetsResultFailure (no editor answered)
    """

    under: str | None = None


@dataclass
@PayloadRegistry.register
class ListUITargetsResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The editor listed what it can show.

    Args:
        targets: Each part with the id to show it by, what the user sees for it, and any args it needs
    """

    targets: list[UITargetInfo]


@dataclass
@PayloadRegistry.register
class ListUITargetsResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """No editor answered, which happens with none connected or one that does not report back."""


@dataclass
@PayloadRegistry.register
class ListUITargetsEvent(AppPayload):
    """Ask the connected editors which parts of the interface they can show.

    Args:
        ask_id: Names the question, for the answer
        under: Dotted id to list beneath, or None for all
        workflow_id: The open workflow the request ran in, whose nodes and parameters the canvas ids describe.
            The editor lists them only while this workflow is in front. None when the request ran in none,
            which means the workflow in front of the user.
    """

    ask_id: str
    under: str | None = None
    workflow_id: str | None = None


@dataclass
@PayloadRegistry.register
class ReportUITargetAnswerRequest(RequestPayload):
    """An editor's answer to ShowUITargetEvent, HideUITargetEvent or ListUITargetsEvent. Sent by editors, not by agents.

    Args:
        ask_id: The `ask_id` of the question being answered
        shown: For ShowUITargetEvent, whether the editor showed the target. Required there: an answer that
            leaves it out is reported to the agent as a fault in the editor. Left out for the others.
        targets: For ListUITargetsEvent, what the editor can show. For a ShowUITargetEvent or
            HideUITargetEvent it could not act on, the ids it has near the one asked for.
        closed: For HideUITargetEvent, the ids the editor closed, empty when none was open. None when the
            editor has no such part or cannot close it. Left out for the others.

    Results: ReportUITargetAnswerResultSuccess, whether the answer was passed on or nothing was waiting for it
    """

    ask_id: str
    shown: bool | None = None
    targets: list[UITargetInfo] = field(default_factory=list)
    closed: list[str] | None = None


@dataclass
@PayloadRegistry.register
class ReportUITargetAnswerResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The answer was passed to the request that was waiting for it, or was ignored because nothing was.

    Nothing waiting is not a failure, since with two editors open the second answer always finds nothing waiting.
    The result details say which it was.
    """
