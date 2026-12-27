"""The Engine: the object graph that owns every manager.

``Engine`` is a plain class. Construct as many as you like -- each one owns its own
``EventManager``, ``FlowManager``, ``ObjectManager``, and so on, with no shared state
between instances. This is what makes isolated tests and multiple in-process engines
possible.

Exactly one piece of global state lives here: the process-wide root engine, resolved by
``current_engine()``. The ``GriptapeNodes`` facade in ``griptape_nodes.py`` is the only
thing that should read it. Everything else receives its dependencies.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import semver

from griptape_nodes.exe_types.flow import ControlFlow
from griptape_nodes.node_library.workflow_registry import _WorkflowRegistry
from griptape_nodes.retained_mode.engine_lifecycle import EngineLifecycle
from griptape_nodes.retained_mode.engine_transports import EngineNotFoundError
from griptape_nodes.retained_mode.events.app_events import (
    AppGetSessionRequest,
    AppGetSessionResultSuccess,
    AppInitializationComplete,
    EngineHeartbeatRequest,
    EngineHeartbeatResultFailure,
    EngineHeartbeatResultSuccess,
    GetEngineVersionRequest,
    GetEngineVersionResultFailure,
    GetEngineVersionResultSuccess,
    HideUITargetEvent,
    HideUITargetRequest,
    HideUITargetResultFailure,
    HideUITargetResultSuccess,
    ListUITargetsEvent,
    ListUITargetsRequest,
    ListUITargetsResultFailure,
    ListUITargetsResultSuccess,
    OpenWorkflowInfo,
    OpenWorkflowState,
    ReportUITargetAnswerRequest,
    ReportUITargetAnswerResultSuccess,
    SessionHeartbeatRequest,
    SessionHeartbeatResultFailure,
    SessionHeartbeatResultSuccess,
    ShowUITargetEvent,
    ShowUITargetRequest,
    ShowUITargetResultFailure,
    ShowUITargetResultSuccess,
    WorkflowClosedEvent,
    WorkflowDetailsChangedEvent,
    WorkflowOpenedEvent,
    WorkflowStateChangedEvent,
)
from griptape_nodes.retained_mode.events.base_events import (
    AppEvent,
    GriptapeNodeEvent,
    ResultPayloadFailure,
)
from griptape_nodes.retained_mode.events.execution_events import (
    CancelAllRunsRequest,
)
from griptape_nodes.retained_mode.events.flow_events import (
    DeleteFlowRequest,
)
from griptape_nodes.retained_mode.request_handlers import handles
from griptape_nodes.retained_mode.runtime.binding import (
    NO_WORKFLOW,
    NoWorkflow,
    WorkflowNotOpenError,
    bound_workflow,
)
from griptape_nodes.retained_mode.runtime.conversation_workflows import ConversationWorkflows
from griptape_nodes.retained_mode.runtime.open_workflow_set import (
    NoOpenWorkflowError,
    OpenWorkflowError,
    OpenWorkflowSet,
)
from griptape_nodes.retained_mode.runtime.read_observer import observe_read_without_workflow
from griptape_nodes.retained_mode.runtime.worker_workflow_set import WorkerWorkflowSet
from griptape_nodes.retained_mode.ui_asks import PendingUIAsks
from griptape_nodes.utils.version_utils import engine_version

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from griptape_nodes.retained_mode.engine_transports import EngineTransports
    from griptape_nodes.retained_mode.events.app_events import UITargetInfo
    from griptape_nodes.retained_mode.events.base_events import (
        AppPayload,
        RequestPayload,
        ResultPayload,
    )
    from griptape_nodes.retained_mode.managers.access_manager import AccessManager
    from griptape_nodes.retained_mode.managers.agent_manager import AgentManager
    from griptape_nodes.retained_mode.managers.arbitrary_code_exec_manager import (
        ArbitraryCodeExecManager,
    )
    from griptape_nodes.retained_mode.managers.artifact_manager import ArtifactManager
    from griptape_nodes.retained_mode.managers.budget_manager import BudgetManager
    from griptape_nodes.retained_mode.managers.config_manager import ConfigManager
    from griptape_nodes.retained_mode.managers.context_manager import ContextManager
    from griptape_nodes.retained_mode.managers.diagnostics_manager import DiagnosticsManager
    from griptape_nodes.retained_mode.managers.engine_identity_manager import EngineIdentityManager
    from griptape_nodes.retained_mode.managers.event_manager import EventManager, ResultContext
    from griptape_nodes.retained_mode.managers.flow_manager import FlowManager
    from griptape_nodes.retained_mode.managers.library_manager import LibraryManager
    from griptape_nodes.retained_mode.managers.manifest_manager import ManifestManager
    from griptape_nodes.retained_mode.managers.mcp_manager import MCPManager
    from griptape_nodes.retained_mode.managers.model_manager import ModelManager
    from griptape_nodes.retained_mode.managers.node_manager import NodeManager
    from griptape_nodes.retained_mode.managers.object_manager import ObjectManager
    from griptape_nodes.retained_mode.managers.operation_manager import (
        OperationDepthManager,
    )
    from griptape_nodes.retained_mode.managers.os_manager import OSManager
    from griptape_nodes.retained_mode.managers.project_manager import ProjectManager
    from griptape_nodes.retained_mode.managers.provenance_query_manager import ProvenanceQueryManager
    from griptape_nodes.retained_mode.managers.resource_manager import ResourceManager
    from griptape_nodes.retained_mode.managers.secrets_manager import SecretsManager
    from griptape_nodes.retained_mode.managers.session_manager import SessionManager
    from griptape_nodes.retained_mode.managers.static_files_manager import (
        StaticFilesManager,
    )
    from griptape_nodes.retained_mode.managers.sync_manager import SyncManager
    from griptape_nodes.retained_mode.managers.undo.manager import UndoManager
    from griptape_nodes.retained_mode.managers.user_manager import UserManager
    from griptape_nodes.retained_mode.managers.variable_manager import (
        VariablesManager,
    )
    from griptape_nodes.retained_mode.managers.version_compatibility_manager import (
        VersionCompatibilityManager,
    )
    from griptape_nodes.retained_mode.managers.voice_manager import VoiceManager
    from griptape_nodes.retained_mode.managers.worker_manager import WorkerManager
    from griptape_nodes.retained_mode.managers.workflow_manager import WorkflowManager
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime


logger = logging.getLogger("griptape_nodes")

# How many ids near a missing one a failure message spells out. All of them are in the result.
_NEARBY_IDS_SHOWN = 20

# Scoped override of the root engine. Set by `engine_scope`; `None` means "use the
# process root". A ContextVar rather than a plain global so a test (or an embedder
# running two engines) can rebind for a block and have asyncio tasks created inside
# that block inherit the binding.
_scoped_engine: ContextVar[Engine | None] = ContextVar("griptape_nodes_scoped_engine", default=None)

# The process root engine, created on first `current_engine()` call. Deliberately not a
# ContextVar: lazy creation can happen inside an arbitrary task, and a ContextVar set
# there would evaporate when that task finished.
_root_engine: Engine | None = None

# Serializes the lazy build so two threads racing the first `current_engine()` cannot each
# construct an engine and leave one of them orphaned mid-use. Reentrant so a nested call on
# the building thread reaches the guard in `current_engine` instead of deadlocking.
_root_engine_lock = threading.RLock()
_root_engine_building = False


@dataclass(frozen=True)
class WorkerProcess:
    """What makes an engine a library's worker process. Set only by the worker's entry point.

    Attributes:
        engine_id: The ID the engine that started this worker minted for the spawn. Held in memory
            only, and not an address: nothing reaches the worker by it.
        read_secret: Reads a secret from that engine, which answers every secret the worker asks for.
            The worker's own environment and `.env` files are never read.
    """

    engine_id: str
    read_secret: Callable[[str], str | None]


@dataclass
class OpeningWorkflow:
    """A workflow `Engine.opening_workflow` opened to build into, which clients hear of once it is built."""

    workflow: WorkflowRuntime
    abandoned: bool = False

    def abandon(self) -> None:
        """Close the workflow when the block ends, instead of telling clients it opened."""
        self.abandoned = True


class EngineScoped:
    """Base for objects that belong to a single `Engine`.

    Managers reach their peers through `self.engine` rather than through process-wide
    state, so an engine's object graph is self-contained.

    `engine` is optional only so a unit test can build a manager on its own without
    standing up a whole engine. `Engine` always injects itself, so the fallback to
    `current_engine()` never runs in production. It is the one implicit global read left
    outside the `GriptapeNodes` facade; make `engine` required once no test constructs a
    manager bare.
    """

    def __init__(self, engine: Engine | None = None) -> None:
        self._engine = engine

    @property
    def engine(self) -> Engine:
        if self._engine is None:
            return current_engine()
        return self._engine


class Engine:
    """Owns one complete set of managers.

    Managers are created here and hold a reference back to this engine, so they resolve
    peers through `self._engine` rather than reaching for process-wide state.
    """

    _event_manager: EventManager
    _os_manager: OSManager
    _config_manager: ConfigManager
    _secrets_manager: SecretsManager
    _object_manager: ObjectManager
    _node_manager: NodeManager
    _flow_manager: FlowManager
    _context_manager: ContextManager
    _library_manager: LibraryManager
    _model_manager: ModelManager
    _access_manager: AccessManager
    _workflow_manager: WorkflowManager
    _workflow_variables_manager: VariablesManager
    _arbitrary_code_exec_manager: ArbitraryCodeExecManager
    _operation_depth_manager: OperationDepthManager
    _static_files_manager: StaticFilesManager
    _agent_manager: AgentManager
    _voice_manager: VoiceManager
    _version_compatibility_manager: VersionCompatibilityManager
    _session_manager: SessionManager
    _engine_identity_manager: EngineIdentityManager
    _mcp_manager: MCPManager
    _resource_manager: ResourceManager
    _sync_manager: SyncManager
    _user_manager: UserManager
    _project_manager: ProjectManager
    _artifact_manager: ArtifactManager
    _provenance_query_manager: ProvenanceQueryManager
    _manifest_manager: ManifestManager
    _budget_manager: BudgetManager
    _diagnostics_manager: DiagnosticsManager
    _undo_manager: UndoManager
    _worker_manager: WorkerManager
    _lifecycle: EngineLifecycle
    _workflow_registry: _WorkflowRegistry
    _open_workflows: OpenWorkflowSet
    _conversation_workflows: ConversationWorkflows
    _worker_workflows: WorkerWorkflowSet

    def __init__(self, *, worker: WorkerProcess | None = None) -> None:  # noqa: PLR0915
        """Build an engine and its managers.

        Args:
            worker: Set only by a library's worker process. See `WorkerProcess`.
        """
        from griptape_nodes.retained_mode.managers.access_manager import AccessManager
        from griptape_nodes.retained_mode.managers.agent_manager import AgentManager
        from griptape_nodes.retained_mode.managers.arbitrary_code_exec_manager import (
            ArbitraryCodeExecManager,
        )
        from griptape_nodes.retained_mode.managers.artifact_manager import ArtifactManager
        from griptape_nodes.retained_mode.managers.budget_manager import BudgetManager
        from griptape_nodes.retained_mode.managers.config_manager import ConfigManager
        from griptape_nodes.retained_mode.managers.context_manager import ContextManager
        from griptape_nodes.retained_mode.managers.diagnostics_manager import DiagnosticsManager
        from griptape_nodes.retained_mode.managers.engine_identity_manager import EngineIdentityManager
        from griptape_nodes.retained_mode.managers.event_manager import EventManager
        from griptape_nodes.retained_mode.managers.flow_manager import FlowManager
        from griptape_nodes.retained_mode.managers.library_manager import LibraryManager
        from griptape_nodes.retained_mode.managers.manifest_manager import ManifestManager
        from griptape_nodes.retained_mode.managers.mcp_manager import MCPManager
        from griptape_nodes.retained_mode.managers.node_manager import NodeManager
        from griptape_nodes.retained_mode.managers.object_manager import ObjectManager
        from griptape_nodes.retained_mode.managers.operation_manager import (
            OperationDepthManager,
        )
        from griptape_nodes.retained_mode.managers.os_manager import OSManager
        from griptape_nodes.retained_mode.managers.project_manager import ProjectManager
        from griptape_nodes.retained_mode.managers.provenance_query_manager import ProvenanceQueryManager
        from griptape_nodes.retained_mode.managers.read_through_secrets_manager import ReadThroughSecretsManager
        from griptape_nodes.retained_mode.managers.resource_manager import ResourceManager
        from griptape_nodes.retained_mode.managers.secrets_manager import SecretsManager
        from griptape_nodes.retained_mode.managers.session_manager import SessionManager
        from griptape_nodes.retained_mode.managers.static_files_manager import (
            StaticFilesManager,
        )
        from griptape_nodes.retained_mode.managers.sync_manager import SyncManager
        from griptape_nodes.retained_mode.managers.undo.manager import UndoManager
        from griptape_nodes.retained_mode.managers.user_manager import UserManager
        from griptape_nodes.retained_mode.managers.variable_manager import (
            VariablesManager,
        )
        from griptape_nodes.retained_mode.managers.version_compatibility_manager import (
            VersionCompatibilityManager,
        )
        from griptape_nodes.retained_mode.managers.voice_manager import VoiceManager
        from griptape_nodes.retained_mode.managers.worker_manager import WorkerManager
        from griptape_nodes.retained_mode.managers.workflow_manager import (
            WorkflowManager,
        )

        # Workflow ids live only as long as this engine, so clients compare this to notice a
        # restart and drop the ids they kept. Never saved; unlike session_id it does not survive one.
        self._engine_run_id = uuid.uuid4().hex
        # Questions put to the editors, such as where a part of the interface is, until one answers.
        self._ui_asks = PendingUIAsks()
        self._open_workflows = OpenWorkflowSet(self)
        self._conversation_workflows = ConversationWorkflows()
        # Each open workflow still being built, which clients have not been told of, set once its
        # build ends. See `opening_workflow`.
        self._opening_workflows: dict[WorkflowRuntime, asyncio.Event] = {}
        # Always empty on the orchestrator. See `run_in_worker_workflow`.
        self._worker_workflows = WorkerWorkflowSet(self)
        self._event_manager = EventManager(engine=self)
        self._resource_manager = ResourceManager(self._event_manager, engine=self)
        self._config_manager = ConfigManager(self._event_manager, engine=self)
        # Before OSManager, which resolves the Griptape Cloud credential through it as it builds.
        if worker is None:
            self._secrets_manager = SecretsManager(self._config_manager, self._event_manager)
        else:
            self._secrets_manager = ReadThroughSecretsManager(
                self._config_manager, self._event_manager, read_secret=worker.read_secret
            )
        # `huggingface_hub` reads its environment variables once, at import, so the `.env` files
        # the secrets manager loads must be in `os.environ` before this import.
        from griptape_nodes.retained_mode.managers.model_manager import ModelManager

        self._os_manager = OSManager(self._event_manager, engine=self)
        self._workflow_registry = _WorkflowRegistry(self._config_manager, is_workflow_open=self._holds_workflow)
        self._object_manager = ObjectManager(self._event_manager, engine=self)
        self._node_manager = NodeManager(self._event_manager, engine=self)
        self._flow_manager = FlowManager(self._event_manager, engine=self)
        self._context_manager = ContextManager(self._event_manager, engine=self)
        self._worker_manager = WorkerManager(engine=self, event_manager=self._event_manager)
        self._library_manager = LibraryManager(self._event_manager, worker_manager=self._worker_manager, engine=self)
        self._model_manager = ModelManager(self._event_manager, engine=self)
        self._access_manager = AccessManager(self._event_manager, engine=self)
        self._workflow_manager = WorkflowManager(self._event_manager, engine=self)
        self._workflow_variables_manager = VariablesManager(self._event_manager, engine=self)
        self._arbitrary_code_exec_manager = ArbitraryCodeExecManager(self._event_manager)
        self._operation_depth_manager = OperationDepthManager(self._config_manager)
        self._static_files_manager = StaticFilesManager(
            self._config_manager, self._secrets_manager, self._event_manager, engine=self
        )
        self._agent_manager = AgentManager(self._static_files_manager, self._event_manager, engine=self)
        self._voice_manager = VoiceManager(self._event_manager, engine=self)
        self._version_compatibility_manager = VersionCompatibilityManager(self._event_manager, engine=self)
        self._engine_identity_manager = EngineIdentityManager(
            self._event_manager, worker_engine_id=worker.engine_id if worker else None
        )
        self._session_manager = SessionManager(
            self._engine_identity_manager, self._event_manager, worker=worker is not None
        )
        self._mcp_manager = MCPManager(self._event_manager, self._config_manager)
        self._sync_manager = SyncManager(self._event_manager, self._config_manager, engine=self)
        self._user_manager = UserManager(self._secrets_manager)
        self._project_manager = ProjectManager(
            self._event_manager, self._config_manager, self._secrets_manager, engine=self
        )
        self._artifact_manager = ArtifactManager(self._event_manager, engine=self)
        self._provenance_query_manager = ProvenanceQueryManager(self._event_manager, engine=self)
        self._manifest_manager = ManifestManager(self._event_manager, engine=self)
        self._budget_manager = BudgetManager(self._event_manager, engine=self)
        self._diagnostics_manager = DiagnosticsManager(self._event_manager, engine=self)
        self._undo_manager = UndoManager(self._event_manager, engine=self)
        # Attached by the app; None while this engine cannot reach other engines.
        self._engine_transports: EngineTransports | None = None
        self._lifecycle = EngineLifecycle(self)
        self._event_manager.add_listener_to_app_event(
            AppInitializationComplete, self._lifecycle.on_app_initialization_complete
        )

        # Assign handlers now that these are created.
        self._event_manager.register_request_handlers(self)

    @property
    def event_manager(self) -> EventManager:
        return self._event_manager

    @property
    def os_manager(self) -> OSManager:
        return self._os_manager

    @property
    def config_manager(self) -> ConfigManager:
        return self._config_manager

    @property
    def secrets_manager(self) -> SecretsManager:
        return self._secrets_manager

    @property
    def object_manager(self) -> ObjectManager:
        return self._object_manager

    @property
    def node_manager(self) -> NodeManager:
        return self._node_manager

    @property
    def flow_manager(self) -> FlowManager:
        return self._flow_manager

    @property
    def context_manager(self) -> ContextManager:
        return self._context_manager

    @property
    def library_manager(self) -> LibraryManager:
        return self._library_manager

    @property
    def model_manager(self) -> ModelManager:
        return self._model_manager

    @property
    def access_manager(self) -> AccessManager:
        return self._access_manager

    @property
    def workflow_manager(self) -> WorkflowManager:
        return self._workflow_manager

    @property
    def variables_manager(self) -> VariablesManager:
        return self._workflow_variables_manager

    @property
    def arbitrary_code_exec_manager(self) -> ArbitraryCodeExecManager:
        return self._arbitrary_code_exec_manager

    @property
    def operation_depth_manager(self) -> OperationDepthManager:
        return self._operation_depth_manager

    @property
    def static_files_manager(self) -> StaticFilesManager:
        return self._static_files_manager

    @property
    def agent_manager(self) -> AgentManager:
        return self._agent_manager

    @property
    def voice_manager(self) -> VoiceManager:
        return self._voice_manager

    @property
    def version_compatibility_manager(self) -> VersionCompatibilityManager:
        return self._version_compatibility_manager

    @property
    def session_manager(self) -> SessionManager:
        return self._session_manager

    @property
    def engine_identity_manager(self) -> EngineIdentityManager:
        return self._engine_identity_manager

    @property
    def mcp_manager(self) -> MCPManager:
        return self._mcp_manager

    @property
    def resource_manager(self) -> ResourceManager:
        return self._resource_manager

    @property
    def sync_manager(self) -> SyncManager:
        return self._sync_manager

    @property
    def user_manager(self) -> UserManager:
        return self._user_manager

    @property
    def project_manager(self) -> ProjectManager:
        return self._project_manager

    @property
    def artifact_manager(self) -> ArtifactManager:
        return self._artifact_manager

    @property
    def provenance_query_manager(self) -> ProvenanceQueryManager:
        return self._provenance_query_manager

    @property
    def manifest_manager(self) -> ManifestManager:
        return self._manifest_manager

    @property
    def budget_manager(self) -> BudgetManager:
        return self._budget_manager

    @property
    def diagnostics_manager(self) -> DiagnosticsManager:
        return self._diagnostics_manager

    @property
    def undo_manager(self) -> UndoManager:
        return self._undo_manager

    @property
    def worker_manager(self) -> WorkerManager:
        return self._worker_manager

    @property
    def lifecycle(self) -> EngineLifecycle:
        return self._lifecycle

    @property
    def workflow_registry(self) -> _WorkflowRegistry:
        return self._workflow_registry

    @property
    def open_workflows(self) -> OpenWorkflowSet:
        return self._open_workflows

    @property
    def conversation_workflows(self) -> ConversationWorkflows:
        return self._conversation_workflows

    @property
    def worker_workflows(self) -> WorkerWorkflowSet:
        return self._worker_workflows

    @property
    def engine_run_id(self) -> str:
        """Id minted when this engine started, never saved. A new one means workflow ids from before name nothing."""
        return self._engine_run_id

    # Node libraries and saved workflows do `app = GriptapeNodes()` and then call these
    # PascalCase accessors on the result. `GriptapeNodes()` hands back an `Engine`, so
    # the compat surface has to live here. Engine-internal code uses the snake_case
    # properties above; nothing in this repo should call these.

    def EventManager(self) -> EventManager:
        return self._event_manager

    def LibraryManager(self) -> LibraryManager:
        return self._library_manager

    def ModelManager(self) -> ModelManager:
        return self._model_manager

    def AccessManager(self) -> AccessManager:
        return self._access_manager

    def ObjectManager(self) -> ObjectManager:
        return self._object_manager

    def FlowManager(self) -> FlowManager:
        return self._flow_manager

    def NodeManager(self) -> NodeManager:
        return self._node_manager

    def ContextManager(self) -> ContextManager:
        return self._context_manager

    def WorkflowManager(self) -> WorkflowManager:
        return self._workflow_manager

    def ArbitraryCodeExecManager(self) -> ArbitraryCodeExecManager:
        return self._arbitrary_code_exec_manager

    def ConfigManager(self) -> ConfigManager:
        return self._config_manager

    def OSManager(self) -> OSManager:
        return self._os_manager

    def SecretsManager(self) -> SecretsManager:
        return self._secrets_manager

    def OperationDepthManager(self) -> OperationDepthManager:
        return self._operation_depth_manager

    def StaticFilesManager(self) -> StaticFilesManager:
        return self._static_files_manager

    def AgentManager(self) -> AgentManager:
        return self._agent_manager

    def VersionCompatibilityManager(self) -> VersionCompatibilityManager:
        return self._version_compatibility_manager

    def SessionManager(self) -> SessionManager:
        return self._session_manager

    def MCPManager(self) -> MCPManager:
        return self._mcp_manager

    def EngineIdentityManager(self) -> EngineIdentityManager:
        return self._engine_identity_manager

    def ResourceManager(self) -> ResourceManager:
        return self._resource_manager

    def SyncManager(self) -> SyncManager:
        return self._sync_manager

    def VariablesManager(self) -> VariablesManager:
        return self._workflow_variables_manager

    def UserManager(self) -> UserManager:
        return self._user_manager

    def ProjectManager(self) -> ProjectManager:
        return self._project_manager

    def ArtifactManager(self) -> ArtifactManager:
        return self._artifact_manager

    def ManifestManager(self) -> ManifestManager:
        return self._manifest_manager

    def BudgetManager(self) -> BudgetManager:
        return self._budget_manager

    def DiagnosticsManager(self) -> DiagnosticsManager:
        return self._diagnostics_manager

    def WorkerManager(self) -> WorkerManager:
        return self._worker_manager

    def get_instance(self) -> Engine:
        """Back-compat for callers that reach for the instance through an instance."""
        return self

    def handle_request(self, request: RequestPayload) -> ResultPayload:
        """Synchronous request handler."""
        event_mgr = self._event_manager

        try:
            result_event = event_mgr.handle_request(request=request)
            # Only queue result event if broadcasting is enabled and not suppressed
            if request.broadcast_result and not event_mgr.should_suppress_event(result_event):
                event_mgr.put_event(GriptapeNodeEvent(wrapped_event=result_event))
        except Exception as e:
            # Log the type and ID, never the request itself: its repr includes every field, and a
            # SetSecretValueRequest carries the secret value. The traceback says what failed.
            logger.exception(
                "Unhandled exception while processing request of type %s (request_id: %s). "
                "Consider saving your work and restarting the engine if issues persist.",
                type(request).__name__,
                request.request_id,
            )
            return ResultPayloadFailure(
                exception=e, result_details=f"Unhandled exception while processing {type(request).__name__}: {e}"
            )
        else:
            return result_event.result

    async def ahandle_request(
        self, request: RequestPayload, *, result_context: ResultContext | None = None
    ) -> ResultPayload:
        """Asynchronous request handler.

        Args:
            request: The request payload to handle.
            result_context: The request envelope's fields, such as the `open_workflow_id` it runs
                in (see `EventManager.ahandle_request`).
        """
        event_mgr = self._event_manager

        try:
            result_event = await event_mgr.ahandle_request(request=request, result_context=result_context)
            # Only queue result event if broadcasting is enabled and not suppressed
            if request.broadcast_result and not event_mgr.should_suppress_event(result_event):
                await event_mgr.aput_event(GriptapeNodeEvent(wrapped_event=result_event))
        except Exception as e:
            # Same as handle_request: the request's repr can include a secret value.
            logger.exception(
                "Unhandled exception while processing async request of type %s (request_id: %s). "
                "Consider saving your work and restarting the engine if issues persist.",
                type(request).__name__,
                request.request_id,
            )
            return ResultPayloadFailure(
                exception=e, result_details=f"Unhandled exception while processing async {type(request).__name__}: {e}"
            )
        else:
            return result_event.result

    def broadcast_app_event(self, app_event: AppPayload) -> None:
        self._event_manager.broadcast_app_event(app_event)

    async def abroadcast_app_event(self, app_event: AppPayload) -> None:
        await self._event_manager.abroadcast_app_event(app_event)

    def get_session_id(self) -> str | None:
        return self._session_manager.active_session_id

    def get_engine_id(self) -> str | None:
        return self._engine_identity_manager.active_engine_id

    @property
    def can_reach_other_engines(self) -> bool:
        """Whether the app gave this engine a way to reach other engines."""
        return self._engine_transports is not None

    def attach_engine_transports(self, engine_transports: EngineTransports) -> None:
        """Give this engine the app's transport to other engines. The app attaches it at startup."""
        self._engine_transports = engine_transports
        engine_transports.on_engine_lost(self._on_engine_lost)

    async def request(
        self,
        engine_id: str,
        request: RequestPayload,
        *,
        timeout_s: float | None,
        open_workflow_id: str | None = None,
        origin_engine_id: str | None = None,
    ) -> ResultPayload:
        """Send `request` to the engine `engine_id`, wherever it runs, and return its result.

        The app finds that engine and chooses how to reach it. `open_workflow_id` and
        `origin_engine_id` go on the request's envelope (see `EngineTransports.request`).

        Raises:
            EngineNotFoundError: The engine cannot be reached, did not answer within `timeout_s`,
                or this engine has no way to reach other engines.
        """
        if self._engine_transports is None:
            msg = f"Attempted to reach engine {engine_id}. Failed because this engine has no connections to other engines."
            raise EngineNotFoundError(msg)
        return await self._engine_transports.request(
            engine_id,
            request,
            timeout_s=timeout_s,
            open_workflow_id=open_workflow_id,
            origin_engine_id=origin_engine_id,
        )

    @contextmanager
    def bind_workflow(self, workflow: WorkflowRuntime | NoWorkflow) -> Iterator[None]:
        """Act on `workflow`, or on no workflow, for the duration of the block and in tasks it spawns."""
        token = bound_workflow.set(workflow)
        try:
            yield
        finally:
            bound_workflow.reset(token)

    @contextmanager
    def run_in_worker_workflow(self, workflow: WorkflowRuntime) -> Iterator[None]:
        """Run a worker's node in the runtime it keeps for the node's orchestrator workflow.

        Binds `workflow` for the block, so the node's context, paths and imports resolve against the
        workflow the orchestrator has open, and keeps `sweep_worker_workflows` from closing it while
        the node runs.
        """
        with self._worker_workflows.running(workflow), self.bind_workflow(workflow):
            yield

    def close_worker_workflow(self, workflow: WorkflowRuntime) -> None:
        """Forget a runtime this worker kept for an orchestrator workflow, and the registry entry made for it.

        Only an unlisted entry was made for it; a listed one came from this engine's scan and stays.
        Does nothing for a runtime already forgotten.
        """
        if not self._worker_workflows.close(workflow):
            return
        entry = self._workflow_registry.find_by_id(workflow.workflow_id)
        if entry is not None and not entry.listed:
            self._workflow_registry.remove(workflow.workflow_id)

    def sweep_worker_workflows(self, workflow_id: str | None = None) -> int:
        """Close the runtimes this worker keeps that no node is running in, and return how many.

        For when the orchestrator tears a workflow down: only the runtime kept for `workflow_id`,
        or, when it names none, every idle runtime. A node still running keeps its runtime until a
        later sweep.
        """
        idle = self._worker_workflows.idle()
        if workflow_id is not None:
            idle = [workflow for workflow in idle if workflow.workflow_id == workflow_id]
        for workflow in idle:
            self.close_worker_workflow(workflow)
        return len(idle)

    def current_workflow(self) -> WorkflowRuntime:
        """The open workflow the current work acts on, for writes and runs that need one.

        The workflow the current work is bound to. Edges that open a workflow bind it
        (`ContextManager.push_workflow`, the workflow executors).

        Raises:
            NoOpenWorkflowError: The work is bound to no workflow, or is unbound.
            WorkflowNotOpenError: The work is bound to a workflow that has closed.
        """
        workflow = self.current_workflow_or_none()
        if workflow is None:
            msg = (
                "Attempted to change the open workflow. Failed because the work is not bound to a workflow. "
                "Open or create a workflow first, or name one on the request."
            )
            raise NoOpenWorkflowError(msg)
        return workflow

    def current_workflow_or_none(self) -> WorkflowRuntime | None:
        """Like `current_workflow`, but None when there is none, for reads that find nothing without one.

        A worker opens no workflow, so unbound work there finds none: its node work is bound to the
        runtime it keeps for the node's workflow (`run_in_worker_workflow`).

        Raises:
            WorkflowNotOpenError: The work is bound to a workflow that has closed.
        """
        bound = bound_workflow.get()
        if bound is NO_WORKFLOW:
            observe_read_without_workflow(self, "read the current workflow")
            return None
        if bound is not None and bound.closed:
            msg = (
                f"Attempted to act on workflow '{bound.workflow_id}'. Failed because the workflow was closed. "
                "Reopen the workflow and try again."
            )
            raise WorkflowNotOpenError(msg)
        return bound

    def bound_live_workflow_or_none(self) -> WorkflowRuntime | None:
        """The workflow the current work is bound to, while it is still open here or kept by this worker.

        Unlike `current_workflow_or_none`, it never raises: a binding to a workflow closed since it
        was made finds none.
        """
        bound = bound_workflow.get()
        if bound is None or bound is NO_WORKFLOW:
            return None
        if self._open_workflows.is_open(bound.workflow_id) and self._open_workflows.get(bound.workflow_id) is bound:
            return bound
        if self._worker_workflows.find(bound.workflow_id) is bound:
            return bound
        return None

    def open_workflow(self, workflow_id: str) -> WorkflowRuntime:
        """Open the registered workflow with this id, tell every client, and return its empty runtime.

        To build into the workflow before clients hear of it, open it with `opening_workflow`.

        Raises:
            OpenWorkflowError: That workflow, or another one, is already open.
        """
        with self.opening_workflow(workflow_id) as opening:
            pass
        return opening.workflow

    @contextmanager
    def opening_workflow(self, workflow_id: str) -> Iterator[OpeningWorkflow]:
        """Open the registered workflow with this id to build into, telling every client once the block ends.

        Every open goes through here, and every close through `_tear_down_workflow`, so clients hear of
        each workflow with one `WorkflowOpenedEvent` and one `WorkflowClosedEvent`. Clients hear of
        the workflow once the block ends, so none reads it half built. A block that raises, or calls
        `OpeningWorkflow.abandon`, closes the workflow again, and clients never hear of it. If that
        close fails, the workflow stays open as it is, and clients are told of it. Until the block
        ends, another open of the workflow waits for its build with `wait_for_opening`.

        Raises:
            OpenWorkflowError: That workflow, or another one, is already open.
        """
        opening = OpeningWorkflow(workflow=self._open_workflows.open(workflow_id))
        self._opening_workflows[opening.workflow] = asyncio.Event()
        try:
            yield opening
        except BaseException:
            self._finish_opening(opening.workflow, keep=False)
            raise
        self._finish_opening(opening.workflow, keep=not opening.abandoned)

    def is_opening(self, workflow: WorkflowRuntime) -> bool:
        """Whether an `opening_workflow` block is still building `workflow`."""
        return workflow in self._opening_workflows

    async def wait_for_opening(self, workflow: WorkflowRuntime) -> None:
        """Wait until the `opening_workflow` block building `workflow` ends, if one is under way."""
        build_ended = self._opening_workflows.get(workflow)
        if build_ended is not None:
            await build_ended.wait()

    def open_workflow_infos(self) -> list[OpenWorkflowInfo]:
        """What clients are told of every open workflow, in the order they were opened.

        Leaves out a workflow still building, which clients hear of once its build ends.
        """
        return [
            self.open_workflow_info(workflow)
            for workflow in self._open_workflows.all_open()
            if not self.is_opening(workflow)
        ]

    def open_workflow_info(self, workflow: WorkflowRuntime) -> OpenWorkflowInfo:
        """What clients are told of an open workflow."""
        entry = self.workflow_registry.get(workflow.workflow_id)
        file_path = None
        if entry.absolute_path is not None:
            file_path = str(entry.absolute_path)
        # Every client shows `display_name`, so a workflow with no name gets one here, not in each client.
        display_name = (entry.metadata.name or "").strip()
        if not display_name and entry.absolute_path is not None:
            display_name = entry.absolute_path.stem
        if not display_name:
            display_name = "Untitled"
        return OpenWorkflowInfo(
            workflow_id=workflow.workflow_id,
            name=entry.name,
            display_name=display_name,
            workflow_file_path=file_path,
            is_saved=file_path is not None,
            has_active_flow=workflow.context.has_current_flow(),
            description=entry.metadata.description,
            image=entry.metadata.image,
            is_template=bool(entry.metadata.is_template),
            state=workflow.state(),
        )

    def report_workflow_details(self) -> None:
        """Tell every client of each open workflow whose details changed since they were last told.

        Details are everything `open_workflow_info` reports but the state, which
        `report_workflow_state` reports. The event manager calls this after every request, since
        requests that change them, such as a save, a rename or `SetWorkflowMetadataRequest`, need not
        name the workflow they change. Says nothing of a workflow still building, which its
        `WorkflowOpenedEvent` will report, or of one with no registry entry to report from.
        """
        for workflow in self._open_workflows.all_open():
            if self.is_opening(workflow):
                continue
            # Runs after every request, so a missing entry must not fail the request that ran.
            if self.workflow_registry.find_by_id(workflow.workflow_id) is None:
                continue
            info = self.open_workflow_info(workflow)
            details = replace(info, state=OpenWorkflowState())
            if details == workflow.reported_details:
                continue
            workflow.reported_details = details
            self._event_manager.put_event(AppEvent(payload=WorkflowDetailsChangedEvent(open_workflow=info)))

    def report_workflow_state(self, workflow: WorkflowRuntime) -> None:
        """Tell every client of `workflow`'s state if it changed since they were last told.

        Call after anything that can change it. Says nothing of a workflow that is closed or still
        building, which its `WorkflowOpenedEvent` will report, or that an undo or redo is rebuilding,
        which reports the workflow once it is done.
        """
        if self._open_workflows.find(workflow.workflow_id) is not workflow or self.is_opening(workflow):
            return
        if workflow.undo.restoring:
            return
        state = workflow.state()
        if state == workflow.reported_state:
            return
        workflow.reported_state = state
        self._event_manager.put_event(
            AppEvent(payload=WorkflowStateChangedEvent(workflow_id=workflow.workflow_id, state=state))
        )

    def close_workflow(self, workflow: WorkflowRuntime) -> None:
        """Close an open workflow, tearing down everything it holds, here and in the workers.

        Cancels its run and resets its run state, deletes its flows (and with them their nodes)
        through the normal delete path, then forgets its runtime, which takes its context stack and
        queued UI changes with it, forgets an unsaved workflow's registry entry, and releases the
        held objects this process kept for it. The workers hold their own: this is sync, so telling
        them is scheduled on the engine loop
        (`WorkerManager.schedule_local_object_teardown`). `aclose_workflow` awaits it instead.

        The flows are deleted while the workflow is still open, because deleting one enters its
        context. A teardown that raises leaves the workflow open, rather than dropping live nodes
        without deleting them. The workers are told either way, as nothing retries the close.

        Raises:
            OpenWorkflowError: That runtime is not open, or its teardown failed.
        """
        self._raise_if_not_open(workflow)
        try:
            self._tear_down_workflow(workflow)
        finally:
            self._worker_manager.schedule_local_object_teardown(workflow.workflow_id)

    async def aclose_workflow(self, workflow: WorkflowRuntime) -> None:
        """Close an open workflow like `close_workflow`, awaiting its run's cancel and the workers' release.

        Raises:
            OpenWorkflowError: That runtime is not open, or its teardown failed.
        """
        self._raise_if_not_open(workflow)
        try:
            await self._cancel_workflow_runs(workflow)
            self._tear_down_workflow(workflow)
        finally:
            await self._worker_manager.broadcast_local_object_teardown(workflow.workflow_id)

    async def aclose_all_workflows(self) -> None:
        """Close every open workflow, release the held objects kept for no workflow, and tell the workers to release everything.

        Raises:
            OpenWorkflowError: A workflow's teardown failed. It and the ones after it stay open.
        """
        try:
            for workflow in self._open_workflows.all_open():
                await self._cancel_workflow_runs(workflow)
                self._tear_down_workflow(workflow)
            dropped = self._resource_manager.drop_all_local_objects()
            if dropped:
                logger.debug("Released %d held object(s) kept for no workflow while closing every workflow.", dropped)
        finally:
            await self._worker_manager.broadcast_local_object_teardown(None)

    def clear_current_workflow_data(self) -> None:
        """Close the workflow the current work is bound to (see `close_workflow`).

        Raises:
            RuntimeError: The work is bound to no workflow.
        """
        workflow = self.current_workflow_or_none()
        if workflow is None:
            msg = "Cannot clear current workflow data without a bound workflow."
            raise RuntimeError(msg)
        self.close_workflow(workflow)

    def _raise_if_not_open(self, workflow: WorkflowRuntime) -> None:
        if self._open_workflows.get(workflow.workflow_id) is not workflow:
            msg = f"Attempted to close workflow '{workflow.workflow_id}'. Failed because it is not open."
            raise OpenWorkflowError(msg)

    async def _cancel_workflow_runs(self, workflow: WorkflowRuntime) -> None:
        """Turn away `workflow`'s waiting runs and cancel its run in progress, awaiting its nodes.

        Best-effort: a node that refuses to cancel must not block the teardown. A driver still
        parked holds its machine until it wakes and abandons the run; harmless, because the
        teardown drops the machine it holds.
        """
        # Bound while nodes cancel, since their own cancellation code reads the bound workflow.
        with self.bind_workflow(workflow):
            try:
                await self._flow_manager.cancel_all_runs_in(workflow)
            except Exception as e:
                # Cancelling the run in progress awaits its nodes' own cancellation, which can raise anything.
                logger.warning("Could not cancel the running workflow before closing it. Continuing anyway: %s", e)

    def _tear_down_workflow(self, workflow: WorkflowRuntime) -> None:
        """Stop `workflow`'s run, delete its flows, close it, and release the held objects kept for it.

        Raises:
            OpenWorkflowError: A flow could not be deleted, or objects remained after its flows were.
                The workflow stays open.
        """
        with self.bind_workflow(workflow):
            # Runs still waiting or going (a sync close, or an async cancel that failed) are cancelled
            # here, the waiting ones first so none starts against the flows being deleted. The reset
            # after it drops the run's bookkeeping, so it must not run ahead of the cancel: the flow
            # would look idle and the cancel would be skipped.
            self.handle_request(CancelAllRunsRequest())
            self._flow_manager.reset_global_execution_state_in(workflow)
            self._delete_workflow_flows(workflow)
        if len(workflow.objects) > 0:
            msg = (
                f"Attempted to close workflow '{workflow.workflow_id}'. Failed because {len(workflow.objects)} "
                "object(s) remained after its flows were deleted."
            )
            raise OpenWorkflowError(msg)
        self._open_workflows.close(workflow)
        if workflow not in self._opening_workflows:
            self._event_manager.put_event(AppEvent(payload=WorkflowClosedEvent(workflow_id=workflow.workflow_id)))

        # An unsaved workflow's graph lived only in the runtime just closed, so there is nothing left to reopen.
        entry = self._workflow_registry.find_by_id(workflow.workflow_id)
        if entry is not None and not entry.is_saved:
            self._workflow_registry.remove(workflow.workflow_id)

        # Every key referring to a held object kept for it lived on a node just deleted, so each entry
        # would hold what it holds -- a multi-gigabyte pipeline -- until something else cleared it.
        dropped = self._resource_manager.drop_objects_for_workflow(workflow.workflow_id)
        if dropped:
            logger.debug("Released %d held object(s) while closing the workflow.", dropped)

    def _finish_opening(self, workflow: WorkflowRuntime, *, keep: bool) -> None:
        """End `opening_workflow`'s block, then wake anything waiting for the build of `workflow`.

        Without `keep`, closes it unannounced. Tells clients of it if it is still open after that. A
        workflow already closed, such as by the file building it, is left as it is.
        """
        try:
            if not keep and not workflow.closed:
                self.close_workflow(workflow)
        except OpenWorkflowError as err:
            logger.warning(
                "Attempted to close workflow '%s' after it failed to build. Failed, so it stays open: %s",
                workflow.workflow_id,
                err,
            )
        finally:
            build_ended = self._opening_workflows.pop(workflow)
            if not workflow.closed:
                # What the block built, its file's graph or a new workflow's flow, is where its changes start.
                workflow.has_unsaved_changes = False
                opened_event = WorkflowOpenedEvent(open_workflow=self.open_workflow_info(workflow))
                workflow.reported_state = opened_event.open_workflow.state
                workflow.reported_details = replace(opened_event.open_workflow, state=OpenWorkflowState())
                self._event_manager.put_event(AppEvent(payload=opened_event))
            build_ended.set()

    def _delete_workflow_flows(self, workflow: WorkflowRuntime) -> None:
        """Delete `workflow`'s flows, which deletes their nodes.

        Deletes a flow with no parent until none is left; `on_delete_flow_request` cascades into
        its children and nodes. `ListFlowsInCurrentContextRequest` can't be used: the workflow may
        have no current flow, and that request requires one.

        Raises:
            OpenWorkflowError: A flow could not be deleted.
        """
        flow_manager = self._flow_manager
        deleted: set[str] = set()
        while True:
            flows = workflow.objects.get_filtered_subset(type=ControlFlow)
            orphan = next((name for name in flows if not flow_manager.get_parent_flow_in(workflow, name)), None)
            if orphan is None:
                return
            failure = None
            if orphan in deleted:
                failure = "it was still there after it was deleted"
            else:
                result = workflow.handle_request(DeleteFlowRequest(flow_name=orphan))
                if result.failed():
                    failure = str(result.result_details)
            if failure is not None:
                msg = f"Attempted to close the workflow. Failed because flow '{orphan}' could not be deleted: {failure}"
                raise OpenWorkflowError(msg)
            deleted.add(orphan)

    @handles(GetEngineVersionRequest)
    def handle_engine_version_request(self, request: GetEngineVersionRequest) -> ResultPayload:  # noqa: ARG002
        try:
            engine_ver = semver.VersionInfo.parse(engine_version)
            return GetEngineVersionResultSuccess(
                major=engine_ver.major,
                minor=engine_ver.minor,
                patch=engine_ver.patch,
                result_details="Engine version retrieved successfully.",
            )
        except Exception as err:
            details = f"Attempted to get engine version. Failed due to '{err}'."
            return GetEngineVersionResultFailure(result_details=details)

    @handles(EngineHeartbeatRequest)
    def handle_engine_heartbeat_request(self, request: EngineHeartbeatRequest) -> ResultPayload:
        """Handle engine heartbeat requests.

        Returns engine status information including version, session state, and system metrics.
        """
        try:
            # Get instance information based on environment variables
            instance_info = self._get_instance_info()

            # Get current workflow information
            workflow_info = self._get_current_workflow_info()

            # Get engine name
            engine_name = self._engine_identity_manager.engine_name

            # Get user and organization
            user = self._user_manager.user
            user_organization = self._user_manager.user_organization

            return EngineHeartbeatResultSuccess(
                heartbeat_id=request.heartbeat_id,
                engine_version=engine_version,
                engine_name=engine_name,
                engine_os=self._os_manager.platform_name(),
                engine_id=self._engine_identity_manager.active_engine_id,
                session_id=self._session_manager.active_session_id,
                clients=self._session_manager.clients,
                engine_run_id=self._engine_run_id,
                timestamp=datetime.now(tz=UTC).isoformat(),
                user=user,
                user_organization=user_organization,
                is_initializing=self._lifecycle.is_initializing(),
                # Set on worker processes (injected at spawn by WorkerManager), unset on the
                # orchestrator. Lets a discovery client tell workers apart and nest them.
                orchestrator_engine_id=os.getenv("GTN_ORCHESTRATOR_ENGINE_ID"),
                result_details="Engine heartbeat successful",
                **instance_info,
                **workflow_info,
            )
        except Exception as err:
            details = f"Failed to handle engine heartbeat: {err}"
            return EngineHeartbeatResultFailure(heartbeat_id=request.heartbeat_id, result_details=details)

    @handles(AppGetSessionRequest)
    def handle_get_session_request(self, request: AppGetSessionRequest) -> ResultPayload:  # noqa: ARG002
        """Report the active session and a snapshot of this engine for the client connecting to it."""
        return AppGetSessionResultSuccess(
            session_id=self._session_manager.active_session_id,
            engine_version=engine_version,
            engine_run_id=self._engine_run_id,
            engine_os=self._os_manager.platform_name(),
            is_initializing=self._lifecycle.is_initializing(),
            result_details="Session ID retrieved successfully.",
        )

    @handles(ShowUITargetRequest)
    async def handle_show_ui_target_request(
        self, request: ShowUITargetRequest, workflow: WorkflowRuntime | None = None
    ) -> ResultPayload:
        """Ask the editors to show a part of the interface, and say what the one that owns it did.

        The id is not checked here, since each editor knows its own. An editor that does not own it ignores it.
        The event names `workflow`, so the editor finds a canvas target such as a node in the caller's workflow.
        Two editors can both own an id, such as two windows of the same editor, and one may lack the workflow the
        target is in. An editor that showed it wins over one that could not.
        """
        workflow_id = workflow.workflow_id if workflow is not None else None
        target = request.target.strip()
        if not target:
            details = "Attempted to show a part of the editor. Failed because no target was given."
            return ShowUITargetResultFailure(result_details=details)
        answer = await self._ui_asks.ask(
            self._event_manager,
            lambda ask_id: ShowUITargetEvent(ask_id=ask_id, target=target, args=request.args, workflow_id=workflow_id),
            settles=lambda reply: reply.shown is True,
        )
        if answer is None:
            details = (
                f"Attempted to show '{target}' in the editor. Failed because no editor answered in time. None may "
                "be connected, or the one that is does not report back. Tell the user where it is in words."
            )
            return ShowUITargetResultFailure(result_details=details)
        if answer.shown is None:
            details = (
                f"Attempted to show '{target}' in the editor. Failed because the editor's answer did not say "
                "whether it showed it, which is a fault in the editor. Tell the user where it is in words."
            )
            return ShowUITargetResultFailure(result_details=details)
        if not answer.shown:
            details = (
                f"Attempted to show '{target}' in the editor. Failed because the editor has no such part, or has "
                f"not drawn it. {self._nearby_ids(answer.targets)}"
            )
            return ShowUITargetResultFailure(alternatives=answer.targets, result_details=details)
        return ShowUITargetResultSuccess(result_details=f"The editor showed '{target}'.")

    @handles(HideUITargetRequest)
    async def handle_hide_ui_target_request(self, request: HideUITargetRequest) -> ResultPayload:
        """Ask the editor to close a part of the interface, or everything the agent opened, and say what it closed.

        Two editors can both answer, such as two windows of the same editor, and only one may have had the part
        open. An editor that closed something wins over one that had nothing to close.
        """
        target = None
        if request.target is not None and request.target.strip():
            target = request.target.strip()
        answer = await self._ui_asks.ask(
            self._event_manager,
            lambda ask_id: HideUITargetEvent(ask_id=ask_id, target=target),
            settles=lambda reply: bool(reply.closed),
        )
        what = "what the agent opened"
        if target is not None:
            what = f"'{target}'"
        if answer is None:
            details = (
                f"Attempted to close {what} in the editor. Failed because no editor answered in time. None may be "
                "connected, or the one that is does not report back."
            )
            return HideUITargetResultFailure(result_details=details)
        if answer.closed is None:
            details = (
                f"Attempted to close {what} in the editor. Failed because the editor has no such part, or cannot "
                f"close it. {self._nearby_ids(answer.targets)}"
            )
            return HideUITargetResultFailure(alternatives=answer.targets, result_details=details)
        if not answer.closed:
            details = "Nothing was closed, because nothing the agent opened is still open."
            if target is not None:
                details = f"Nothing was closed, because {what} was not open."
            return HideUITargetResultSuccess(closed=[], result_details=details)
        return HideUITargetResultSuccess(
            closed=answer.closed, result_details=f"The editor closed {', '.join(answer.closed)}."
        )

    @handles(ListUITargetsRequest)
    async def handle_list_ui_targets_request(
        self, request: ListUITargetsRequest, workflow: WorkflowRuntime | None = None
    ) -> ResultPayload:
        """List what the editors can show, as the one that answers first describes it.

        The event names `workflow`, so the editor lists the nodes and parameters of the caller's workflow.
        """
        workflow_id = workflow.workflow_id if workflow is not None else None
        under = request.under.strip() if request.under else None
        answer = await self._ui_asks.ask(
            self._event_manager,
            lambda ask_id: ListUITargetsEvent(ask_id=ask_id, under=under or None, workflow_id=workflow_id),
        )
        if answer is None:
            details = (
                "Attempted to list the parts of the editor that can be shown. Failed because no editor answered in "
                "time. None may be connected, or the one that is does not report back."
            )
            return ListUITargetsResultFailure(result_details=details)
        return ListUITargetsResultSuccess(
            targets=answer.targets, result_details=f"The editor can show {len(answer.targets)} parts."
        )

    @handles(ReportUITargetAnswerRequest)
    def handle_report_ui_target_answer_request(self, request: ReportUITargetAnswerRequest) -> ResultPayload:
        """Pass an editor's answer to the request that is waiting for it.

        Nothing waiting is not a failure. Every editor that owns the id answers, so with two windows open the
        second answer usually arrives with nothing waiting, and an editor's failure result is shown to its user
        as an error.
        """
        if not self._ui_asks.answer(request):
            details = (
                f"Nothing is waiting for question '{request.ask_id}', so the answer was ignored. That happens when "
                "it came after the wait ended or another editor answered first."
            )
            return ReportUITargetAnswerResultSuccess(result_details=details)
        return ReportUITargetAnswerResultSuccess(result_details="Recorded the editor's answer.")

    @staticmethod
    def _nearby_ids(targets: list[UITargetInfo]) -> str:
        """The ids an editor named near a missing one, for a message the agent reads."""
        if not targets:
            return "It named no ids near it. Ask ListUITargetsRequest for what is there."
        shown = [
            f"{target.id} ({target.label})" if target.label else target.id for target in targets[:_NEARBY_IDS_SHOWN]
        ]
        more = len(targets) - len(shown)
        suffix = f", and {more} more" if more > 0 else ""
        return f"Ids near it: {', '.join(shown)}{suffix}."

    @handles(SessionHeartbeatRequest)
    def handle_session_heartbeat_request(self, request: SessionHeartbeatRequest) -> ResultPayload:  # noqa: ARG002
        """Confirm the session is active and report the engine state that changes while a client stays connected."""
        session_id = self._session_manager.active_session_id
        if session_id is None:
            return SessionHeartbeatResultFailure(
                result_details="Attempted to check the session. Failed because no session is active."
            )
        return SessionHeartbeatResultSuccess(
            session_id=session_id,
            engine_run_id=self._engine_run_id,
            is_initializing=self._lifecycle.is_initializing(),
            result_details=f"Session heartbeat successful for session: {session_id}",
        )

    async def _on_engine_lost(self, engine_id: str) -> None:
        """Settle what a lost engine left behind, on the engine loop.

        The transport reports a lost connection from its own loop, but the worker state this changes is
        written by request handlers on the engine loop.
        """
        engine_loop = self._event_manager.event_loop
        if engine_loop is None:
            await self._worker_manager.on_engine_lost(engine_id)
            return
        await asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(self._worker_manager.on_engine_lost(engine_id), engine_loop)
        )

    def _holds_workflow(self, workflow_id: str) -> bool:
        """Whether the workflow with this id is open here, or is one a worker keeps a runtime for.

        The registry protects these entries from rescans and reindexing.
        """
        return self._open_workflows.is_open(workflow_id) or self._worker_workflows.holds(workflow_id)

    def _get_instance_info(self) -> dict[str, str | None]:
        """Get instance information from environment variables.

        Returns instance type, region, provider, and public IP information if available.
        """
        instance_info: dict[str, str | None] = {
            "instance_type": os.getenv("GTN_INSTANCE_TYPE"),
            "instance_region": os.getenv("GTN_INSTANCE_REGION"),
            "instance_provider": os.getenv("GTN_INSTANCE_PROVIDER"),
        }

        # Determine deployment type based on presence of instance environment variables
        instance_info["deployment_type"] = "griptape_hosted" if any(instance_info.values()) else "local"

        return instance_info

    def _get_current_workflow_info(self) -> dict[str, Any]:
        """The heartbeat's workflow fields: every open workflow, and the current one when exactly one is open.

        What the engine has open, not the current workflow: the heartbeat is a host request bound
        to no workflow, and a worker's runtimes never show here. With several open, none of them is
        the current one, as in the app's engine registry record and the diagnostics.
        """
        workflow_info: dict[str, Any] = {
            "current_workflow": None,
            "workflow_file_path": None,
            "has_active_flow": False,
            "open_workflows": [],
        }

        try:
            open_workflows = self.open_workflow_infos()
        except Exception as err:
            logger.warning("Failed to get current workflow info: %s", err)
            return workflow_info
        workflow_info["open_workflows"] = open_workflows
        if len(open_workflows) != 1:
            return workflow_info

        (current,) = open_workflows
        workflow_info["current_workflow"] = current.name
        workflow_info["workflow_file_path"] = current.workflow_file_path
        workflow_info["has_active_flow"] = current.has_active_flow
        return workflow_info


def current_engine() -> Engine:
    """Return the engine bound to this context, creating the process root on first use.

    Prefer an injected `Engine` reference. Reach for this only where no reference can be
    threaded through -- the `GriptapeNodes` facade, saved workflow files, and node
    libraries.
    """
    scoped = _scoped_engine.get()
    if scoped is not None:
        return scoped
    if _root_engine is not None:
        return _root_engine

    with _root_engine_lock:
        # Another thread may have finished the build while this one waited for the lock.
        if _root_engine is not None:
            return _root_engine
        if _root_engine_building:
            msg = (
                "Something asked for the current engine while that engine was still being built. "
                "A manager's constructor is reaching for the engine instead of using the one "
                "passed to it."
            )
            raise RuntimeError(msg)
        return _build_root_engine(Engine)


def build_root_engine(*, worker: WorkerProcess) -> Engine:
    """Build the process root engine with options a lazily built one cannot take.

    For a process entry point that must configure its engine before anything uses it, such as a
    library's worker process. Raises if the root engine already exists.
    """
    with _root_engine_lock:
        if _root_engine is not None or _root_engine_building:
            msg = "Attempted to build the process root engine. Failed because it was already built."
            raise RuntimeError(msg)
        return _build_root_engine(lambda: Engine(worker=worker))


def _build_root_engine(build: Callable[[], Engine]) -> Engine:
    """Build and store the root engine with `build`. Caller holds `_root_engine_lock`."""
    global _root_engine, _root_engine_building  # noqa: PLW0603

    _root_engine_building = True
    try:
        engine = build()
    finally:
        _root_engine_building = False
    _root_engine = engine
    return engine


def has_current_engine() -> bool:
    """Whether an engine exists yet, without creating one.

    Lets boot-time and broadcast code skip work when no engine has been built, which is
    the normal state in unit tests that construct managers on their own.
    """
    return _scoped_engine.get() is not None or _root_engine is not None


@contextmanager
def engine_scope(engine: Engine | None = None) -> Iterator[Engine]:
    """Bind `engine` (or a fresh one) as the current engine for the duration of the block.

    Tests use this to get a clean object graph without mutating process-wide state.
    asyncio tasks created inside the block inherit the binding.
    """
    if engine is None:
        engine = Engine()
    token = _scoped_engine.set(engine)
    try:
        yield engine
    finally:
        _scoped_engine.reset(token)


def reset_root_engine() -> None:
    """Drop the process root engine so the next `current_engine()` builds a fresh one.

    Test-only. Lets a test suite hand each test a clean object graph without paying to
    construct an engine the test may never touch. Prefer `engine_scope` when a test wants
    an engine it can hold.
    """
    global _root_engine  # noqa: PLW0603

    with _root_engine_lock:
        _root_engine = None
