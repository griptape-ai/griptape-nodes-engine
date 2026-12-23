from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import functools
import inspect
import logging
import threading
import time
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, fields
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Protocol, cast, overload

from asyncio_thread_runner import ThreadRunner
from typing_extensions import TypedDict, TypeVar

from griptape_nodes.common.strict_mode import STRICT_MODE
from griptape_nodes.common.strict_mode_checks import RULES
from griptape_nodes.exe_types.node_loading import loading_node_name
from griptape_nodes.retained_mode.engine import EngineScoped, engine_scope
from griptape_nodes.retained_mode.events import converters
from griptape_nodes.retained_mode.events.app_events import ReportsOpenWorkflow
from griptape_nodes.retained_mode.events.base_events import (
    AppEvent,
    AppPayload,
    BaseEvent,
    BelongsToBoundWorkflow,
    EventRequest,
    EventResultFailure,
    EventResultSuccess,
    ExecutionEvent,
    ExecutionGriptapeNodeEvent,
    ExecutionPayload,
    GraphAccessMixin,
    ProgressEvent,
    RequestPayload,
    RequestSender,
    ResultDetails,
    ResultPayload,
    ResultPayloadFailure,
    StrictModeViolationDetail,
)
from griptape_nodes.retained_mode.events.generic_events import (
    GenericResultFailure,
    WorkflowNotNamedResultFailure,
    WorkflowNotOpenResultFailure,
)
from griptape_nodes.retained_mode.events.payload_registry import PayloadRegistry
from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
    AuthorizationCheckpoint,
    CheckpointDenial,
    CheckpointFailure,
)
from griptape_nodes.retained_mode.request_handlers import (
    ForwardingHandler,
    RequestScope,
    RequiredSender,
    SenderRule,
    handled_request_types,
    scope_from_signature,
    sender_rules,
    takes_workflow_parameter,
)
from griptape_nodes.retained_mode.runtime.binding import NO_WORKFLOW, NoWorkflow, bound_workflow
from griptape_nodes.retained_mode.runtime.read_observer import observe_dispatch
from griptape_nodes.retained_mode.runtime.undo_history import StepStillRunningError
from griptape_nodes.utils.async_utils import call_function, to_thread

if TYPE_CHECKING:
    import types
    from collections.abc import Awaitable, Callable, Hashable, Iterator
    from collections.abc import Set as AbstractSet

    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.managers.artifact_capture import ArtifactCaptureHook
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

    # A post-dispatch hook observes a completed request. It may be sync or async;
    # its return value is ignored because nothing awaits the notification.
    PostDispatchHook = Callable[[Any, ResultPayload], None] | Callable[[Any, ResultPayload], Awaitable[None]]


class RequestGateDecision(NamedTuple):
    """What a request gate decides about one request that reaches this engine without crossing the app's transports.

    `forward` is the envelope to dispatch, possibly rewritten, or None to refuse the request. `denials`
    says why, one entry per refusal.
    """

    forward: dict | None
    denials: list[str]


@dataclass(frozen=True)
class RemoteWorkerSecretAnswer:
    """How this engine answers a secret read from a library's worker another engine runs for it.

    Attributes:
        value: The value to answer with, or None for no value.
        from_serving_engine: Answer with the serving engine's own value for that secret instead of `value`.
    """

    value: str | None = dataclasses.field(default=None, repr=False)
    from_serving_engine: bool = False


@dataclass(frozen=True)
class WorkerOrigin:
    """The library worker of this engine's that sent a request.

    `worker_id` is the worker's engine ID. `host_engine_id` is the engine that runs it for this one,
    when that is another engine, so the worker is on another computer; None for a worker this engine
    started itself, which shares this computer's files.
    """

    worker_id: str
    host_engine_id: str | None = None


class RemoteWorkerRequest(NamedTuple):
    """A request a worker another engine runs for this one sent, admitted to be handled here as this engine's own worker's."""

    request: RequestPayload
    result_context: ResultContext


class WorkerRequestSender(Protocol):
    """How a worker sends a request to the engine it works for and awaits the raw result payload."""

    async def request_from_worker(self, event_request: EventRequest) -> dict[str, Any]: ...


RP = TypeVar("RP", bound=RequestPayload, default=RequestPayload)
AP = TypeVar("AP", bound=AppPayload, default=AppPayload)
EP = TypeVar("EP", bound=ExecutionPayload, default=ExecutionPayload)


_active_request_type: ContextVar[type[RequestPayload] | None] = ContextVar(
    "_event_manager_active_request_type", default=None
)

_active_request_sender: ContextVar[RequestSender | None] = ContextVar(
    "_event_manager_active_request_sender", default=None
)

_active_request_id: ContextVar[str | None] = ContextVar("_event_manager_active_request_id", default=None)
_active_response_topic: ContextVar[str | None] = ContextVar("_event_manager_active_response_topic", default=None)

_active_worker_origin: ContextVar[WorkerOrigin | None] = ContextVar("_event_manager_active_worker_origin", default=None)

# The node the current logical chain is rebuilding as a worker's copy, if any. Per chain rather than
# process-wide, unlike the node-execution refcount: another node's aprocess can run in this process at the
# same time, and its requests still go to the orchestrator while this chain's are answered here.
_rebuilding_node_name: ContextVar[str | None] = ContextVar("_event_manager_rebuilding_node_name", default=None)

# The fields a request names a node in.
_NODE_NAME_FIELDS = ("node_name", "source_node_name", "target_node_name")

# (request_type, callback) pairs for the post-dispatch hooks running above this point
# in the current logical chain. A hook task is created with this marker set, and every
# request the hook issues inherits it, so any hook already running further up the chain
# is skipped on a re-entrant dispatch instead of re-triggering without bound. That covers
# both a hook re-issuing the type it subscribes to and a cycle between hooks on different
# types. The chain is threaded explicitly into `_run_post_dispatch_hook` rather than read
# from the context there, because each hook starts from a *fresh* context (see that
# method) which would otherwise reset the marker to empty and make every generation
# look like the first. Scoped to the chain rather than to the process, so it cannot
# suppress unrelated dispatches and has no state that can leak.
_active_post_dispatch_hooks: ContextVar[tuple[tuple[type[RequestPayload], Any], ...]] = ContextVar(
    "_event_manager_active_post_dispatch_hooks", default=()
)

# The suppressions in effect for the *current logical chain* only, each with the result/payload
# types whose broadcast it hides. EventSuppressionContext writes this; should_suppress_event reads it.
#
# Scoped to the context rather than to the manager on purpose. Suppression exists to hide
# engine-internal bookkeeping -- rebuilding and tearing down the short-lived flows a loop runs
# its body in -- and the types it hides (SetParameterValueResultSuccess,
# CreateConnectionResultSuccess, CreateNodeResultSuccess) are ones an editor also asks for on
# its own behalf. handle_request runs on arbitrary threads and asyncio can interleave another
# task at every await inside a suppression window, so a manager-wide refcount keyed only by type
# would silently swallow a client's own confirmations mid-loop, leaving the editor showing state
# the engine does not have. A ContextVar is inherited by the nested requests a suppressed handler
# dispatches -- which is exactly the lineage meant to be hidden -- and is invisible to any task
# or thread the engine did not spawn from inside the window.
#
# A task spawned inside the window copies the context, and with it this value, and may run on
# long after the window closes. So each suppression ends when its block exits, for every context
# holding it, rather than whenever each context happens to reset the variable.
#
# It fails open: work handed to a thread the engine does not control (a library-internal
# ThreadPoolExecutor) starts from a fresh context and loses the flag, so its results are
# broadcast as they are today. Over-broadcasting is a cosmetic event; over-suppressing desyncs
# the editor. The tuple is replaced, never mutated, because the value object itself is shared
# with every context that copied it.
_event_suppressions: ContextVar[tuple[_Suppression, ...]] = ContextVar("_event_manager_event_suppressions", default=())

# Post-dispatch hooks are deliberately unbounded -- every result gets its own task so a
# notification hook never misses a request. This is purely a "something is wrong" signal
# for a hook that runs slower than requests arrive.
POST_DISPATCH_HOOK_INFLIGHT_WARNING_THRESHOLD = 100


def _suppression_candidates(event: Any) -> list[Any]:
    """The event itself plus anything it wraps, for matching against a suppression set.

    Kept a plain function so both the wrapper and the payload naming conventions live in one
    place: ``EventResultSuccess``/``EventResultFailure`` carry the result payload as ``result``,
    ``ExecutionEvent`` carries it as ``payload``, and ``GriptapeNodeEvent`` /
    ``ExecutionGriptapeNodeEvent`` nest one of those under ``wrapped_event``. Suppression sets are
    written in terms of payload types, so missing one of these attributes means the whole set
    silently matches nothing.
    """
    candidates = [event]
    wrapped_event = getattr(event, "wrapped_event", None)
    if wrapped_event is not None:
        candidates.append(wrapped_event)

    for candidate in list(candidates):
        for attribute_name in ("result", "payload"):
            payload = getattr(candidate, attribute_name, None)
            if payload is not None:
                candidates.append(payload)

    return candidates


def _name_bound_workflow(event: Any) -> None:
    """Name the bound workflow on an event built without `open_workflow_id` that belongs to it.

    Node libraries build events without it, and an event that names no workflow reaches every
    client on the session. One built with `open_workflow_id=None` belongs to no workflow and keeps it.
    """
    envelope = _envelope_naming_workflow(event)
    if envelope is None:
        return
    if "open_workflow_id" in envelope.model_fields_set:
        return
    workflow = bound_workflow.get()
    if workflow is None or workflow is NO_WORKFLOW:
        return
    envelope.open_workflow_id = workflow.workflow_id


def _envelope_naming_workflow(event: Any) -> ExecutionEvent | AppEvent | None:
    """The envelope of `event` that names the workflow it belongs to, or None for an event that belongs to none."""
    if isinstance(event, ExecutionGriptapeNodeEvent):
        return event.wrapped_event
    if (
        isinstance(event, AppEvent)
        and isinstance(event.payload, BelongsToBoundWorkflow)
        and event.payload.belongs_to_bound_workflow()
    ):
        return event
    return None


def _is_async_callable(callback: Any) -> bool:
    """Whether calling `callback` returns a coroutine.

    `inspect.iscoroutinefunction` alone misses callable objects whose `__call__` is
    async, which would otherwise be handed to a thread where the coroutine it returns
    is never awaited.
    """
    if inspect.iscoroutinefunction(callback):
        return True
    if not callable(callback):
        return False
    return inspect.iscoroutinefunction(type(callback).__call__)


def current_request_type() -> type[RequestPayload] | None:
    """Return the request type currently being dispatched on this task, or None.

    Detectors that need to know "what request is the active handler servicing?"
    (e.g. parameter-mutation-during-aprocess, which exempts the sanctioned
    AddParameterToNodeRequest / RemoveParameterFromNodeRequest paths) read
    this ContextVar.
    """
    return _active_request_type.get()


def current_request_sender() -> RequestSender | None:
    """Return the engine that sent the request being dispatched on this task, or None if no other engine did."""
    return _active_request_sender.get()


def current_request_id() -> str | None:
    """Return the id the client gave the request being dispatched on this task, or None if it gave none."""
    return _active_request_id.get()


def current_response_topic() -> str | None:
    """Return the topic the result of the request being dispatched on this task goes to, or None if it names none."""
    return _active_response_topic.get()


def require_worker_origin() -> WorkerOrigin:
    """Return the library worker of this engine's that sent the request being dispatched, in a handler marked to require one.

    Raises:
        RuntimeError: None of this engine's workers sent the request, so the handler was not marked
            with `@handles(..., sender=RequiredSender.WORKER)`.
    """
    worker_origin = _active_worker_origin.get()
    if worker_origin is None:
        msg = (
            "require_worker_origin() was called for a request none of this engine's workers sent; "
            "mark its handler with @handles(..., sender=RequiredSender.WORKER)."
        )
        raise RuntimeError(msg)
    return worker_origin


def require_request_sender() -> RequestSender:
    """Return the engine that sent the request being dispatched, in a handler marked to require one.

    Raises:
        RuntimeError: No other engine sent the request, so the handler was not marked with
            `@handles(..., sender=...)`.
    """
    sender = _active_request_sender.get()
    if sender is None:
        msg = "require_request_sender() was called for a request no other engine sent; mark its handler with @handles(..., sender=...)."
        raise RuntimeError(msg)
    return sender


# Result types that should NOT trigger a flush request.
#
# Add result types to this set if they should never trigger a flush (typically because they ARE
# the flush operation itself, or other internal operations that don't modify workflow state).
RESULT_TYPES_THAT_SKIP_FLUSH = {}


def _running_loop() -> asyncio.AbstractEventLoop | None:
    """Return the currently running event loop, or None if not inside one."""
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


class ResultContext(TypedDict, total=False):
    """Request envelope fields dispatch carries to the result.

    `request_id` and `response_topic` are echoed on the result envelope, and `sender` and
    `origin_engine_id` are not. Its `open_workflow_id` is the workflow the request ran in (see
    `EventManager._result_workflow_id`).
    """

    response_topic: str | None
    request_id: str | None
    sender: RequestSender | None
    open_workflow_id: str | None
    # The engine this request started at, which `sender` relayed. Today that is a remote worker
    # this one runs for the engine that sent it.
    origin_engine_id: str | None
    # The library worker of this engine's that sent this request (see `require_worker_origin`). Not an
    # envelope field: only the channel to a local worker and `WorkerManager.admit_remote_worker_request`
    # set it, so no client can claim it.
    worker_origin: WorkerOrigin | None


def result_context_from_request(event: EventRequest) -> ResultContext:
    """The `ResultContext` for dispatching `event.request`, from every envelope field dispatch carries.

    A transport that reads an `EventRequest` off the wire builds its context here, so a new envelope
    field reaches dispatch without each transport copying it by hand.
    """
    return ResultContext(
        response_topic=event.response_topic,
        request_id=event.request_id,
        sender=event.sender,
        open_workflow_id=event.open_workflow_id,
        origin_engine_id=event.origin_engine_id,
    )


class _RequestWorkflowError(Exception):
    """A request names no workflow its handler can act on, so dispatch answers with `failure` instead."""

    def __init__(self, failure: ResultPayloadFailure) -> None:
        super().__init__(str(failure.result_details))
        self.failure = failure


@dataclass(frozen=True)
class _RequestWorkflow:
    """What dispatch binds while a request runs, and the workflow it hands a handler whose scope takes one."""

    binding: WorkflowRuntime | NoWorkflow | None
    workflow: WorkflowRuntime | None


@dataclass(frozen=True)
class _HandlerCall:
    """What dispatch calls for one request, and the workflow it binds around the call."""

    function: Callable[..., Any]
    request_workflow: _RequestWorkflow


@dataclass(frozen=True)
class _AssignedSenderRule:
    """A request type's `SenderRule`, with its owner lookup bound to the manager that handles it."""

    required: RequiredSender
    owner: Callable[[RequestPayload, RequestSender], str | None] | None


def _why_local_request_is_refused(rule: _AssignedSenderRule | None, worker_origin: WorkerOrigin | None) -> str | None:
    """Why a request no other engine sent must not run its handler, or None if it may."""
    if rule is None:
        return None
    if rule.required is RequiredSender.WORKER:
        if worker_origin is None:
            return "it did not come from one of this engine's library workers"
        return None
    if rule.required in (RequiredSender.ANY_SESSION, RequiredSender.SESSION):
        return "it did not come from another engine's session"
    return "it did not come from another engine"


def _why_engine_request_is_refused(
    rule: _AssignedSenderRule | None,
    request: RequestPayload,
    sender: RequestSender,
    is_registered_session: Callable[[RequestSender], bool] | None,
) -> str | None:
    """Why a request another engine sent must not run its handler, or None if it may."""
    if rule is None:
        return "another engine may not send it"
    if rule.required is RequiredSender.WORKER:
        return "it did not come from one of this engine's library workers"
    needs_session = rule.required in (RequiredSender.ANY_SESSION, RequiredSender.SESSION)
    if needs_session and sender.session_id is None:
        return "it did not come from one of that engine's sessions"
    if rule.required is RequiredSender.SESSION and (is_registered_session is None or not is_registered_session(sender)):
        return "the session it came from has not registered with this engine"
    owner_id = None
    if rule.owner is not None:
        owner_id = rule.owner(request, sender)
    if owner_id is None or owner_id == sender.engine_id:
        return None
    return f"what it names belongs to engine {owner_id}"


# Events that share a `coalesce_key` are sent at most once per this many seconds. Ten a second is
# still smooth for a progress readout, and stops a burst from queueing ahead of a request's result.
COALESCE_INTERVAL_S = 0.1


class EventManager(EngineScoped):
    def __init__(self, *, engine: Engine | None = None) -> None:
        super().__init__(engine)
        # Dictionary to store the SPECIFIC manager for each request type
        self._request_type_to_manager: dict[type[RequestPayload], Callable | ForwardingHandler] = defaultdict(list)  # pyright: ignore[reportAttributeAccessIssue]
        # The request types another engine may send, and which engines. Any other is refused. See `@handles`.
        self._sender_rules: dict[type[RequestPayload], _AssignedSenderRule] = {}
        # Tells whether a sender's session registered with this engine. Until one is given, no session has.
        self._is_registered_session: Callable[[RequestSender], bool] | None = None
        # What each request type acts on, read from its handler's signature. See `RequestScope`.
        self._request_scopes: dict[type[RequestPayload], RequestScope] = {}
        # Dictionary to store ALL SUBSCRIBERS to app events.
        self._app_event_listeners: dict[type[AppPayload], set[Callable]] = {}
        # Libraries subscribe while they load, which runs in asyncio.to_thread, while a broadcast
        # may be iterating a set on the loop's thread, so guard the dict and snapshot a set before
        # iterating.
        self._app_event_listeners_lock = threading.Lock()
        # Dictionary to store ALL SUBSCRIBERS to execution events (the live feed of
        # ExecutionPayloads emitted during a run, e.g. AgentStreamEvent). Lets a node
        # tap the feed while it runs and react (e.g. stream tokens to a parameter).
        # Each listener maps to whether it asked to be called with the event's envelope.
        self._execution_event_listeners: dict[type[ExecutionPayload], dict[Callable, bool]] = {}
        # put_event/aput_event dispatch this feed on whatever thread emitted the event
        # (often a worker thread), while subscribe/unsubscribe happen on the run's
        # thread, so guard the dict and snapshot the target set before iterating.
        self._execution_event_listeners_lock = threading.Lock()
        # Event queue for publishing events
        self._event_queue: asyncio.Queue | None = None
        # Keep track of which thread the event loop runs on
        self._loop_thread_id: int | None = None
        # Keep a reference to the event loop for thread-safe operations
        self._event_loop: asyncio.AbstractEventLoop | None = None
        # State for events put with a `coalesce_key`: when each key last went out, the newest event
        # held back for it, and the timer waiting to send it. Only the event loop thread touches these,
        # so they need no lock: put_event hands every decision to the loop thread (see _enqueue).
        self._coalesce_last_sent_at: dict[Hashable, float] = {}
        self._coalesce_pending_event: dict[Hashable, Any] = {}
        self._coalesce_timers: dict[Hashable, asyncio.TimerHandle] = {}
        # Worker-to-orchestrator forwarding state. Inert until
        # configure_worker_forwarding() is called at worker startup.
        self._worker_forwarding_enabled: bool = False
        self._worker_request_client: WorkerRequestSender | None = None
        self._websocket_event_loop: asyncio.AbstractEventLoop | None = None
        # Node-execution refcount. Incremented on node_execution_scope entry,
        # decremented on exit. Plain instance state guarded by a lock so any thread
        # -- including threads spawned inside third-party libraries (diffusers,
        # transformers, etc.) during node execution -- can observe it via
        # in_node_execution(). ContextVar was tried first and lost the flag when
        # library-internal ThreadPoolExecutors ran node-emitted requests.
        self._node_execution_depth: int = 0
        self._node_execution_lock = threading.Lock()
        # Pre-dispatch hook chain consulted before every request callback. Each
        # hook returns None (fall through) or a ResultPayload (short-circuit the
        # dispatcher). Lets PermissionManager enforce policy without instrumenting
        # every manager.
        self._pre_dispatch_hooks: list[Callable[[RequestPayload, ResultContext], ResultPayload | None]] = []
        # handle_request runs on arbitrary threads, so guard the list and snapshot
        # it before iteration.
        self._pre_dispatch_hooks_lock = threading.Lock()
        # Post-dispatch hooks, keyed by exact request type. Notification-only: they run
        # after the result exists and cannot change it. Lists rather than sets because a
        # callback need not be hashable -- a callable dataclass has
        # __hash__ set to None and would raise on set.add.
        self._post_dispatch_hooks: dict[type[RequestPayload], list[PostDispatchHook]] = {}
        self._post_dispatch_hooks_lock = threading.Lock()
        # Strong references to in-flight hook tasks; asyncio only holds weak ones, so a
        # task that is not retained here can be garbage collected mid-run (also RUF006).
        self._inflight_post_dispatch_hook_tasks: set[asyncio.Task] = set()
        # Thread-local flags: if a hook re-enters an engine operation on this
        # thread, the corresponding chain is skipped so the hook can't keep
        # re-triggering itself into unbounded recursion. `active` guards the
        # pre-dispatch chain; `authorizing` guards the authorization chain.
        self._hook_evaluation = threading.local()
        # Authorization checkpoint hooks. The engine calls
        # evaluate_authorization_checkpoint at privileged operations (library
        # load, node instantiation, ...); a hook returns a CheckpointDenial to
        # block or None to allow. Separate from pre-dispatch hooks because a
        # checkpoint carries a resolved domain subject rather than a raw request.
        # The engine itself registers nothing here; the app installs the policy.
        self._authorization_hooks: list[Callable[[AuthorizationCheckpoint], CheckpointDenial | None]] = []
        self._authorization_hooks_lock = threading.Lock()
        # Screens each request a library's worker process or an MCP tool call makes. See add_request_gate.
        self._request_gates: list[Callable[[dict], RequestGateDecision]] = []
        self._request_gates_lock = threading.Lock()
        # Decides secret reads from workers other engines run for this one. See set_remote_worker_secret_policy.
        self._remote_worker_secret_policy: Callable[[str], RemoteWorkerSecretAnswer | None] | None = None
        # Captures provenance around file writes. See set_artifact_capture_hook.
        self._artifact_capture_hook: ArtifactCaptureHook | None = None
        # Admits the requests a worker another engine runs for this one sends. See admit_remote_worker_requests.
        self._admit_remote_worker_request: (
            Callable[[RequestPayload, ResultContext], Awaitable[RemoteWorkerRequest | ResultPayload]] | None
        ) = None

    @property
    def artifact_capture_hook(self) -> ArtifactCaptureHook | None:
        """The hook installed with `set_artifact_capture_hook`, or None."""
        return self._artifact_capture_hook

    @property
    def event_queue(self) -> asyncio.Queue:
        if self._event_queue is None:
            msg = "Event queue has not been initialized. Please call 'initialize_queue' with an asyncio.Queue instance before accessing the event queue."
            raise ValueError(msg)
        return self._event_queue

    @property
    def event_loop(self) -> asyncio.AbstractEventLoop | None:
        """The event loop that owns request handling, or None before the queue is initialized.

        In-process callers running on another thread (e.g. the bundled MCP server) use this to
        dispatch coroutines onto the engine loop via asyncio.run_coroutine_threadsafe.
        """
        return self._event_loop

    def should_suppress_event(self, event: BaseEvent | ProgressEvent) -> bool:
        """Whether this event must not reach websocket clients.

        Matches the event's own type and the payload it carries, so a suppression set can name
        either a wrapper (``ExecutionGriptapeNodeEvent``) or the thing inside it
        (``InvolvedNodesEvent``, ``CreateNodeResultSuccess``). The payload lives under a different
        attribute depending on the wrapper: request results expose it as ``result``, execution
        events as ``payload``, and both may arrive already wrapped in a ``GriptapeNodeEvent``.

        Matching is by ``isinstance``, so a set may name a base class such as ``ResultPayload``.

        Suppression is scoped to the current context; see ``_event_suppressions``.
        """
        suppressed_types = [
            suppressed_type
            for suppression in _event_suppressions.get()
            if suppression.active
            for suppressed_type in suppression.events
        ]
        if not suppressed_types:
            return False

        return any(
            isinstance(candidate, suppressed_type)
            for candidate in _suppression_candidates(event)
            for suppressed_type in suppressed_types
        )

    def clear_event_suppression(self) -> None:
        """Drop any suppression the current context has in effect.

        A safety valve for a full state reset. Suppression cannot leak past the ``with`` block
        that opened it (``EventSuppressionContext`` restores the previous value on exit) and is
        invisible to other contexts, so this is a no-op in the normal case.
        """
        _event_suppressions.set(())

    def initialize_queue(self, queue: asyncio.Queue | None = None) -> None:
        """Set the event queue for this manager.

        Args:
            queue: The asyncio.Queue to use for events, or None to clear
        """
        if queue is not None:
            self._event_queue = queue
            # Track which thread the event loop is running on and store loop reference
            try:
                self._event_loop = asyncio.get_running_loop()
                self._loop_thread_id = threading.get_ident()
            except RuntimeError:
                self._event_loop = None
                self._loop_thread_id = None
        else:
            try:
                self._event_queue = asyncio.Queue()
                self._event_loop = asyncio.get_running_loop()
                self._loop_thread_id = threading.get_ident()
            except RuntimeError:
                # Defer queue creation until we're in an event loop
                self._event_queue = None
                self._event_loop = None
                self._loop_thread_id = None

    def _is_cross_thread_call(self) -> bool:
        """Check if the current call is from a different thread than the event loop.

        Returns:
            True if we're on a different thread and need thread-safe operations
        """
        current_thread_id = threading.get_ident()
        return (
            self._loop_thread_id is not None
            and current_thread_id != self._loop_thread_id
            and self._event_loop is not None
        )

    def put_event(self, event: Any, *, coalesce_key: Hashable | None = None) -> None:
        """Put event into async queue from sync context (non-blocking).

        Automatically detects if we're in a different thread and uses thread-safe operations.

        Args:
            event: The event to publish to the queue
            coalesce_key: Events with the same key are sent at most once per interval, the newest
                winning, and the newest is always sent when the interval ends. An event without a
                key first sends anything held, so ordering is preserved. Held events are also sent
                when the outermost request finishes.
        """
        if self._event_queue is None:
            return
        # A worker building or discarding its copy of a node changes only its own graph, which no client
        # knows about; publishing that would show clients flows and nodes that don't exist for them.
        if _rebuilding_node_name.get() is not None:
            return
        _name_bound_workflow(event)

        # Suppressed events still reach the engine's own listeners; only the broadcast is skipped.
        if self.should_suppress_event(event):
            self._dispatch_to_execution_listeners(event)
            return

        self._submit_to_loop(event, coalesce_key)
        # Every event reaches the engine's own listeners, even one that is held and later replaced.
        # Dispatch after submitting so a re-entrant emission from a callback lands on the queue
        # after its triggering event.
        self._dispatch_to_execution_listeners(event)

    def flush_coalesced_events(self) -> None:
        """Send every event held back by `coalesce_key`."""
        if self._is_cross_thread_call() and self._event_loop is not None:
            self._event_loop.call_soon_threadsafe(self._flush_all_coalesced)
        else:
            self._flush_all_coalesced()

    async def aput_event(self, event: Any) -> None:
        """Put event into async queue from async context.

        Automatically detects if we're in a different thread and uses thread-safe operations.

        Args:
            event: The event to publish to the queue
        """
        if self._event_queue is None:
            return
        # A worker building or discarding its copy of a node changes only its own graph, which no client
        # knows about; publishing that would show clients flows and nodes that don't exist for them.
        if _rebuilding_node_name.get() is not None:
            return
        _name_bound_workflow(event)

        # Suppressed events still reach the engine's own listeners; only the broadcast is skipped.
        if self.should_suppress_event(event):
            self._dispatch_to_execution_listeners(event)
            return

        self._submit_to_loop(event, None)
        self._dispatch_to_execution_listeners(event)

    def _submit_to_loop(self, event: Any, coalesce_key: Hashable | None) -> None:
        if self._is_cross_thread_call() and self._event_loop is not None:
            self._event_loop.call_soon_threadsafe(self._enqueue, event, coalesce_key)
        else:
            self._enqueue(event, coalesce_key)

    # Everything below runs on the event loop thread, one call at a time, so no two of them overlap.
    def _enqueue(self, event: Any, coalesce_key: Hashable | None) -> None:
        if coalesce_key is None:
            # Anything held goes out first, so a newer event never overtakes an older one.
            self._flush_all_coalesced()
            self._queue_event(event)
            return

        if self._hold_if_too_soon(coalesce_key, event):
            return
        self._queue_event(event)

    def _queue_event(self, event: Any) -> None:
        if self._event_queue is None:
            return
        self._event_queue.put_nowait(event)

    def _hold_if_too_soon(self, key: Hashable, event: Any) -> bool:
        """Hold `event` if `key` went out less than an interval ago. Returns whether it was held."""
        now = time.monotonic()
        last_sent_at = self._coalesce_last_sent_at.get(key)
        is_due = last_sent_at is None or now - last_sent_at >= COALESCE_INTERVAL_S
        if is_due and key not in self._coalesce_pending_event:
            self._coalesce_last_sent_at[key] = now
            return False

        self._coalesce_pending_event[key] = event
        # Without a loop there is nothing to time the flush. The held event still goes out with the
        # next event that has no key, or when the request finishes.
        if key not in self._coalesce_timers and self._event_loop is not None:
            self._coalesce_timers[key] = self._event_loop.call_later(
                COALESCE_INTERVAL_S, self._flush_coalesced_key, key
            )
        return True

    def _flush_coalesced_key(self, key: Hashable) -> None:
        self._coalesce_timers.pop(key, None)
        held_event = self._coalesce_pending_event.pop(key, None)
        if held_event is None:
            return
        self._coalesce_last_sent_at[key] = time.monotonic()
        self._queue_event(held_event)

    def _flush_all_coalesced(self) -> None:
        now = time.monotonic()
        held_events = list(self._coalesce_pending_event.items())
        self._coalesce_pending_event.clear()
        for key, held_event in held_events:
            timer = self._coalesce_timers.pop(key, None)
            if timer is not None:
                timer.cancel()
            self._coalesce_last_sent_at[key] = now
            self._queue_event(held_event)

    def add_pre_dispatch_hook(
        self,
        hook: Callable[[RequestPayload, ResultContext], ResultPayload | None],
    ) -> None:
        """Register a pre-dispatch hook.

        Hooks run in registration order before the request's manager callback.
        Returning a ResultPayload short-circuits the dispatcher with that result;
        returning None lets dispatch continue.

        Hooks should be cheap and sync. A hook that re-enters `handle_request`
        (directly or transitively) is bypassed on the re-entrant call rather
        than recursing, but subscribing to AppPayload events for state is still
        preferred. Registering the same hook twice is a no-op.
        """
        with self._pre_dispatch_hooks_lock:
            if hook not in self._pre_dispatch_hooks:
                self._pre_dispatch_hooks.append(hook)

    def remove_pre_dispatch_hook(
        self,
        hook: Callable[[RequestPayload, ResultContext], ResultPayload | None],
    ) -> None:
        with self._pre_dispatch_hooks_lock:
            try:
                self._pre_dispatch_hooks.remove(hook)
            except ValueError:
                return

    def _run_pre_dispatch_hooks(
        self,
        request: RequestPayload,
        context: ResultContext,
    ) -> ResultPayload | None:
        # Bypass the chain when a hook is already running on this thread. A hook
        # that re-enters handle_request would otherwise re-trigger itself and
        # recurse without bound.
        if getattr(self._hook_evaluation, "active", False):
            return None

        # Snapshot under the lock so concurrent add/remove on another thread
        # cannot mutate the list mid-iteration.
        with self._pre_dispatch_hooks_lock:
            hooks = list(self._pre_dispatch_hooks)

        if not hooks:
            return None

        self._hook_evaluation.active = True
        try:
            for hook in hooks:
                try:
                    short_circuit = hook(request, context)
                except Exception as exc:
                    # Fail closed: the chain is an enforcement boundary, so a
                    # hook that errors denies the request. Return a failure
                    # result rather than raising, so the dispatcher still
                    # delivers an EventResultFailure to the caller instead of
                    # leaving its response future to hang.
                    msg = (
                        f"Attempted to evaluate pre-dispatch hooks for request "
                        f"'{type(request).__name__}'. Failed because hook "
                        f"'{getattr(hook, '__name__', hook)}' raised {type(exc).__name__}: {exc}"
                    )
                    return GenericResultFailure(exception=exc, result_details=msg)
                if short_circuit is not None:
                    return short_circuit
            return None
        finally:
            self._hook_evaluation.active = False

    def add_post_dispatch_hook(self, request_type: type[RP], callback: PostDispatchHook) -> None:
        """Register a callback to run after `request_type`'s handler has produced a result.

        The callback receives `(request, result)`. Whenever the engine has a live event
        loop it is scheduled as a detached task, so it does not delay the result reaching
        the caller and may run as long as it needs. On paths with no live engine loop --
        CLI commands, bootstrap workflow runs, worker threads -- there is nothing to
        detach onto, so the hook runs inline and *does* block the dispatching caller
        until it finishes. Sync and async callbacks are both accepted. Registering the
        same callback object twice for the same request type is a no-op.

        The callback is notification-only -- it cannot alter the result or fail the
        operation, because the result has already been returned. Specifically:

        - It fires for both success and failure results, including when the handler
          raised (in that case the payload is the `GenericResultFailure` synthesized for
          the client).
        - `request` and `result` must be treated as read-only. The same `request` object
          is referenced by the result event still queued for the client, so mutating it
          corrupts what the client sees.
        - Fields marked `omit_from_result` are already `None` on the request the callback
          sees. That scrub exists to keep sensitive and bulky values out of results, so
          it is deliberately not undone for hooks.
        - Matching is on the exact request type; subclasses of `request_type` do not
          fire it.
        - There is no ordering guarantee relative to the result reaching the client, nor
          between separate invocations of the same hook.
        - Hooks run regardless of `request.broadcast_result` or event suppression.
        - A raising callback is logged and ignored; it does not stop sibling callbacks.
        - Callbacks must not issue engine requests. Any hook already running further up
          the same chain is skipped rather than recursing, but requests from a hook also
          perturb operation-depth tracking for concurrent requests.

        Async callbacks run on the engine event loop (or, on the inline path, a transient
        loop that may itself be on another thread) and must not block it. Sync callbacks are handed to a
        worker thread, so blocking in one cannot stall the loop -- but that thread comes
        from the loop's default executor, which is shared with every other `to_thread`
        caller in the engine. Because hook tasks are unbounded, a slow sync hook firing on
        a high-frequency request type can occupy the pool and make unrelated engine work
        that also needs a thread queue behind it. Keep sync callbacks quick.
        """
        with self._post_dispatch_hooks_lock:
            hooks = self._post_dispatch_hooks.setdefault(request_type, [])
            # Identity, not `in`: `in` runs `__eq__`, and a callable `@dataclass` compares
            # by field value, so two separate libraries registering field-equal hook
            # objects would collapse into one silently registered hook.
            if not any(hook is callback for hook in hooks):
                hooks.append(callback)

    def remove_post_dispatch_hook(self, request_type: type[RP], callback: PostDispatchHook) -> None:
        """Unregister a callback previously registered with `add_post_dispatch_hook`.

        Removing a callback that was never registered is a no-op. Because hooks run
        detached, an already-scheduled invocation still runs to completion -- callbacks
        must tolerate firing once after removal.

        Only the object that was registered is removed. `list.remove` would match by
        `__eq__` and could unregister a different, field-equal hook belonging to another
        library.
        """
        with self._post_dispatch_hooks_lock:
            hooks = self._post_dispatch_hooks.get(request_type)
            if hooks is None:
                return
            remaining = [hook for hook in hooks if hook is not callback]
            if len(remaining) == len(hooks):
                return
            if not remaining:
                del self._post_dispatch_hooks[request_type]
                return
            self._post_dispatch_hooks[request_type] = remaining

    def _fire_post_dispatch_hooks(self, request: RequestPayload, result: ResultPayload) -> None:
        """Schedule every hook registered for this request's exact type.

        Hooks run bound as the request ran, except after a request whose result reports the workflow
        open after it (`ReportsOpenWorkflow`): they run bound to that workflow. A workflow the request closed
        leaves them bound to no workflow, so a hook never acts on a closed one.
        """
        request_type = type(request)

        # Snapshot under the lock so a concurrent add/remove on another thread cannot
        # mutate the list mid-iteration.
        with self._post_dispatch_hooks_lock:
            hooks = list(self._post_dispatch_hooks.get(request_type, ()))

        if not hooks:
            return

        active = _active_post_dispatch_hooks.get()
        workflow = bound_workflow.get()
        if isinstance(result, ReportsOpenWorkflow) and result.open_workflow is not None:
            # Not open here when a worker relays the result of an open it forwarded.
            opened = self.engine.open_workflows.find(result.open_workflow.workflow_id)
            if opened is not None:
                workflow = opened
        if workflow is not None and workflow is not NO_WORKFLOW and workflow.closed:
            workflow = NO_WORKFLOW
        for callback in hooks:
            # Identity, not `(request_type, callback) in active`: membership compares with
            # `__eq__`, and a callable `@dataclass` compares by field value, so a hook
            # running up-chain would suppress a *different* field-equal hook belonging to
            # another library. Same reason `add_post_dispatch_hook` dedupes by identity.
            if any(active_type is request_type and active_cb is callback for active_type, active_cb in active):
                logging.getLogger("griptape_nodes").debug(
                    "Skipping post-dispatch hook '%s' for %s: it is already running further up this chain.",
                    getattr(callback, "__name__", callback),
                    request_type.__name__,
                )
                continue
            self._schedule_post_dispatch_hook(request_type, callback, request, result, active, workflow=workflow)

    def _scrub_omitted_request_fields(self, request: RequestPayload) -> None:
        """Null out the request fields marked `omit_from_result`, in place.

        Mutates the request rather than copying it: the result event carries this same
        object, so the scrub has to be visible through every reference to it.
        """
        for request_field in fields(request):
            if request_field.metadata.get("omit_from_result", False):
                setattr(request, request_field.name, None)

    def _schedule_post_dispatch_hook(  # noqa: PLR0913
        self,
        request_type: type[RequestPayload],
        callback: PostDispatchHook,
        request: RequestPayload,
        result: ResultPayload,
        inherited_chain: tuple[tuple[type[RequestPayload], Any], ...],
        *,
        workflow: WorkflowRuntime | NoWorkflow | None,
    ) -> None:
        """Hand one hook to the engine loop, or run it inline if there is no live loop.

        Always targets `self._event_loop` rather than the running loop. The sync
        `handle_request` drives async handlers on a transient `ThreadRunner` side loop
        that stops as soon as the handler returns, so a task detached onto the *running*
        loop can silently never run (see the ThreadRunner regression test in
        tests/unit/app/test_app_worker.py).

        `is_running()` is as load-bearing as `is_closed()`: `create_task` on an open but
        undriven loop succeeds, returns a pending task, and never executes it. Executors
        re-`initialize_queue` per run and nothing ever clears `_event_loop`, so a stale
        loop from a finished `asyncio.run` is a real possibility here.
        """
        loop = self._event_loop
        if loop is not None and not loop.is_closed() and loop.is_running():
            try:
                # call_soon_threadsafe is legal from the loop's own thread as well as
                # from any other, so this is one path instead of two. The task itself is
                # created on the loop thread by _spawn_post_dispatch_hook_task.
                loop.call_soon_threadsafe(
                    self._spawn_post_dispatch_hook_task,
                    loop,
                    request_type,
                    callback,
                    request,
                    result,
                    inherited_chain,
                    workflow,
                )
            except RuntimeError:
                # Lost the race with loop shutdown between the check and the call; fall
                # through and run inline rather than dropping the notification.
                pass
            else:
                return

        self._run_post_dispatch_hook_inline(request_type, callback, request, result, inherited_chain, workflow=workflow)

    def _spawn_post_dispatch_hook_task(  # noqa: PLR0913, PLR0917
        self,
        loop: asyncio.AbstractEventLoop,
        request_type: type[RequestPayload],
        callback: PostDispatchHook,
        request: RequestPayload,
        result: ResultPayload,
        inherited_chain: tuple[tuple[type[RequestPayload], Any], ...],
        workflow: WorkflowRuntime | NoWorkflow | None,
    ) -> None:
        """Create the detached hook task. Runs on `loop`'s own thread."""
        task = loop.create_task(
            self._run_post_dispatch_hook(request_type, callback, request, result, inherited_chain, workflow=workflow),
            context=contextvars.Context(),
        )
        self._inflight_post_dispatch_hook_tasks.add(task)
        task.add_done_callback(self._on_post_dispatch_hook_done)

        inflight = len(self._inflight_post_dispatch_hook_tasks)
        if inflight > POST_DISPATCH_HOOK_INFLIGHT_WARNING_THRESHOLD:
            logging.getLogger("griptape_nodes").warning(
                "%d post-dispatch hooks are still running. Hooks are never dropped, so a hook "
                "that runs slower than requests arrive will keep accumulating. Most recent: '%s' for %s.",
                inflight,
                getattr(callback, "__name__", callback),
                request_type.__name__,
            )

    def _on_post_dispatch_hook_done(self, task: asyncio.Task) -> None:
        """Release the task reference and surface anything the wrapper did not catch."""
        self._inflight_post_dispatch_hook_tasks.discard(task)
        if task.cancelled():
            return
        exception = task.exception()
        if exception is not None:
            logging.getLogger("griptape_nodes").error("Post-dispatch hook task failed.", exc_info=exception)

    async def _run_post_dispatch_hook(  # noqa: PLR0913
        self,
        request_type: type[RequestPayload],
        callback: PostDispatchHook,
        request: RequestPayload,
        result: ResultPayload,
        inherited_chain: tuple[tuple[type[RequestPayload], Any], ...],
        *,
        workflow: WorkflowRuntime | NoWorkflow | None,
    ) -> None:
        """Invoke one hook, isolated from the context that dispatched the request.

        The task is created with a *fresh* context rather than a copy of the caller's, so
        the hook cannot inherit the dispatching task's strict-mode scope stack. That
        stack holds mutable scope objects: a hook that reported a violation into an
        inherited RUNTIME_EXECUTE scope could append to `scope.violations` after (or
        while) the node's own scope is being evaluated, and on a worker an ERROR-severity
        violation promotes a node's success to a failure. A library's telemetry hook must
        not be able to fail a user's node. The fresh context also keeps
        `current_request_type()` from reporting the dispatching request inside the hook.

        A fresh context drops the engine binding too, so it is re-established here from
        the manager's own engine reference. It also drops the workflow binding and the
        re-entrancy marker, which is why the request's workflow and the chain are passed in
        explicitly rather than read from the context here.
        """
        _active_post_dispatch_hooks.set((*inherited_chain, (request_type, callback)))
        bound_workflow.set(workflow)

        with engine_scope(self.engine):
            try:
                if _is_async_callable(callback):
                    await callback(request, result)  # type: ignore[misc]
                else:
                    # Sync callbacks go to a thread: they would otherwise run inline on
                    # the engine loop, where blocking stalls the event queue and every
                    # in-flight request.
                    await to_thread(callback, request, result)
            except Exception:
                # Fail open. The result has already been returned, so there is nothing
                # to fail; the only correct response is to log and move on.
                logging.getLogger("griptape_nodes").exception(
                    "Post-dispatch hook '%s' for %s raised. The request result is unaffected.",
                    getattr(callback, "__name__", callback),
                    request_type.__name__,
                )

    def _run_post_dispatch_hook_inline(  # noqa: PLR0913
        self,
        request_type: type[RequestPayload],
        callback: PostDispatchHook,
        request: RequestPayload,
        result: ResultPayload,
        inherited_chain: tuple[tuple[type[RequestPayload], Any], ...],
        *,
        workflow: WorkflowRuntime | NoWorkflow | None,
    ) -> None:
        """Run a hook synchronously, blocking the caller's thread until it finishes.

        Blocking the caller is the guarantee; running *on* the caller's thread is not. A
        sync callback always lands in a threadpool worker via `to_thread`, and when this
        is reached from inside a running loop the coroutine is driven by a `ThreadRunner`
        on a thread of its own.

        The fallback for paths with no live engine loop -- CLI commands, bootstrap
        workflow runs, worker threads. Blocking is the lesser evil: no editor is waiting
        on those paths, and dropping the hook would make the feature "fires, except
        sometimes."
        """
        coro = self._run_post_dispatch_hook(request_type, callback, request, result, inherited_chain, workflow=workflow)
        try:
            if _running_loop() is not None:
                # Both branches must start the hook from an empty context, for the
                # strict-mode reason in `_run_post_dispatch_hook`. Running on another
                # thread is not enough on its own: ThreadRunner.run hands the coroutine
                # over with `run_coroutine_threadsafe`, which has no `context=` parameter
                # and whose underlying `call_soon_threadsafe` captures
                # `copy_context()` on *this* thread. Entering a fresh context first is
                # what makes the copy it takes an empty one.
                with ThreadRunner() as runner:
                    contextvars.Context().run(runner.run, coro)
            else:
                contextvars.Context().run(asyncio.run, coro)
        except Exception:
            # _run_post_dispatch_hook swallows callback errors, so reaching here means the
            # scheduling machinery itself failed. Still fail open.
            logging.getLogger("griptape_nodes").exception(
                "Failed to run post-dispatch hook '%s' for %s inline.",
                getattr(callback, "__name__", callback),
                request_type.__name__,
            )

    def add_authorization_hook(
        self,
        hook: Callable[[AuthorizationCheckpoint], CheckpointDenial | None],
    ) -> None:
        """Register an authorization-checkpoint hook.

        The engine calls `evaluate_authorization_checkpoint` at privileged
        operations; each registered hook returns a `CheckpointDenial` to block the
        operation or `None` to allow it. Hooks run in registration order and the
        first denial wins. The engine registers nothing itself -- this is how the
        app installs license policy without the engine depending on it.
        Registering the same hook twice is a no-op.
        """
        with self._authorization_hooks_lock:
            if hook not in self._authorization_hooks:
                self._authorization_hooks.append(hook)

    def remove_authorization_hook(
        self,
        hook: Callable[[AuthorizationCheckpoint], CheckpointDenial | None],
    ) -> None:
        with self._authorization_hooks_lock:
            try:
                self._authorization_hooks.remove(hook)
            except ValueError:
                return

    def has_authorization_hook(
        self,
        hook: Callable[[AuthorizationCheckpoint], CheckpointDenial | None],
    ) -> bool:
        """Whether `hook` is registered with `add_authorization_hook`."""
        with self._authorization_hooks_lock:
            return hook in self._authorization_hooks

    def has_request_gates(self) -> bool:
        """Whether any hook is registered with `add_request_gate`."""
        with self._request_gates_lock:
            return bool(self._request_gates)

    def add_request_gate(self, hook: Callable[[dict], RequestGateDecision]) -> None:
        """Register a hook that screens each request reaching this engine without crossing the app's transports.

        Those are the requests a library's worker process sends this engine and the ones an MCP tool
        call makes. Hooks run in registration order, each over the wire envelope
        (`{"type", "topic", "payload"}`) the one before it forwarded, and return the envelope to
        dispatch or None with the denials; the first denial wins. With no hook registered every
        request is allowed, so this is how the app applies its license wire policy to them as it does
        to its transports' traffic. Registering the same hook twice is a no-op.
        """
        with self._request_gates_lock:
            if hook not in self._request_gates:
                self._request_gates.append(hook)

    def remove_request_gate(self, hook: Callable[[dict], RequestGateDecision]) -> None:
        with self._request_gates_lock:
            try:
                self._request_gates.remove(hook)
            except ValueError:
                return

    def set_remote_worker_secret_policy(self, policy: Callable[[str], RemoteWorkerSecretAnswer | None] | None) -> None:
        """Install what decides secret reads from workers other engines run for this one, replacing any before it.

        `policy` gets the secret's name and returns how to answer it, or None to answer it from this
        engine's secrets as a local worker's read is. None removes it.
        """
        self._remote_worker_secret_policy = policy

    def set_artifact_capture_hook(self, hook: ArtifactCaptureHook | None) -> None:
        """Install what captures provenance around file writes, replacing any hook before it. None removes it.

        The engine records no provenance itself; with no hook installed, nothing is captured. This
        is how the app adds capture without the engine depending on it. See
        `retained_mode/managers/artifact_capture.py` for the protocol and which writes reach it.
        """
        self._artifact_capture_hook = hook

    def remote_worker_secret_answer(self, secret_name: str) -> RemoteWorkerSecretAnswer | None:
        """How the installed policy answers `secret_name` for a remote worker. A policy that raises answers no value."""
        policy = self._remote_worker_secret_policy
        if policy is None:
            return None
        try:
            return policy(secret_name)
        except Exception as exc:
            logging.getLogger("griptape_nodes").error(
                "Could not decide a remote worker's secret read: %s", type(exc).__name__
            )
            return RemoteWorkerSecretAnswer()

    def admit_remote_worker_requests(
        self, admit: Callable[[RequestPayload, ResultContext], Awaitable[RemoteWorkerRequest | ResultPayload]]
    ) -> None:
        """Decide the requests another engine relays from a worker it runs for this one, which `ahandle_request` needs.

        `admit` is given a request whose envelope names an `origin_engine_id`, and returns it admitted
        with the context to handle it in, or the result to answer with instead. The manager that asks
        other engines for workers gives it, once.

        Raises:
            ValueError: Another manager already gave one.
        """
        if self._admit_remote_worker_request is not None:
            msg = "Attempted to give the engine a way to admit remote workers' requests. Failed because it already has one."
            raise ValueError(msg)
        self._admit_remote_worker_request = admit

    def evaluate_request_gate(self, envelope: dict) -> RequestGateDecision:
        """Run the registered request gates over `envelope`. Fails closed: a hook that raises denies."""
        with self._request_gates_lock:
            hooks = list(self._request_gates)

        forward = envelope
        denials: list[str] = []
        for hook in hooks:
            try:
                decision = hook(forward)
            except Exception as exc:
                logging.getLogger("griptape_nodes").exception(
                    "Request gate '%s' raised; refusing the request.", getattr(hook, "__name__", hook)
                )
                return RequestGateDecision(
                    forward=None, denials=[f"The license policy could not be evaluated: {type(exc).__name__}: {exc}"]
                )
            denials.extend(decision.denials)
            if decision.forward is None:
                return RequestGateDecision(forward=None, denials=denials)
            forward = decision.forward
        return RequestGateDecision(forward=forward, denials=denials)

    def evaluate_authorization_checkpoint(self, checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
        """Ask registered hooks whether a resolved operation is permitted.

        Returns the first hook's `CheckpointDenial`, or `None` when every hook
        allows (including when none are registered, so an engine with no policy
        installed runs unrestricted). Fails closed: a hook that raises is treated
        as a denial rather than letting the exception escape into the calling
        operation, mirroring the pre-dispatch chain. A re-entrant call on the same
        thread (a hook that triggers another guarded operation) bypasses the chain
        and allows, so the chain cannot recurse without bound.
        """
        # Bypass the chain when a hook is already evaluating on this thread. A
        # hook that re-enters an engine operation guarded by a checkpoint would
        # otherwise re-trigger itself and recurse without bound. Mirrors the
        # pre-dispatch chain's recursion guard. Returning None allows the nested
        # operation unconditionally -- the bypass is coarse and permits a nested
        # checkpoint with a different subject too -- which is acceptable because
        # the policy code itself triggered it; the alternative is the recursion.
        if getattr(self._hook_evaluation, "authorizing", False):
            return None

        with self._authorization_hooks_lock:
            hooks = list(self._authorization_hooks)

        if not hooks:
            return None

        self._hook_evaluation.authorizing = True
        try:
            for hook in hooks:
                try:
                    denial = hook(checkpoint)
                except Exception as exc:
                    logging.getLogger("griptape_nodes").exception(
                        "Authorization hook '%s' raised on checkpoint '%s'; denying.",
                        getattr(hook, "__name__", hook),
                        checkpoint.action,
                    )
                    return CheckpointDenial(
                        failures=(
                            CheckpointFailure(
                                detail=f"Authorization could not be evaluated: {type(exc).__name__}: {exc}"
                            ),
                        )
                    )
                if denial is not None:
                    return denial
            return None
        finally:
            self._hook_evaluation.authorizing = False

    def assign_manager_to_request_type(
        self,
        request_type: type[RP],
        callback: Callable[..., ResultPayload] | Callable[..., Awaitable[ResultPayload]],
        *,
        sender: RequiredSender | None = None,
        owner: Callable[[RP, RequestSender], str | None] | None = None,
        without_workflow: RequestScope | None = RequestScope.HOST,
    ) -> None:
        """Assign a manager to handle a request.

        Args:
            request_type: The type of request to assign the manager to
            callback: Function to be called when event occurs. Its `workflow` parameter declares what
                the request acts on (see `RequestScope`).
            sender: Which other engines may send the request, or None for none: only local clients.
            owner: Given the request and its sender, the one engine allowed to send it, or None when
                the request names nothing an engine owns. Only with `sender`.
            without_workflow: The scope of a callback with no `workflow` parameter. HOST for the
                engine's handlers. None for a library's, which dispatch calls with the request alone,
                bound to the ambient workflow.

        Raises:
            ValueError: The request type already has a handler.
            TypeError: The callback's signature does not say what the request acts on (see
                `scope_from_signature`).
        """
        existing_manager = self._request_type_to_manager.get(request_type)
        if existing_manager is not None:
            msg = f"Attempted to assign an event of type {request_type} to manager {callback.__name__}, but that request is already assigned to manager {existing_manager.__name__}."
            raise ValueError(msg)
        scope = None
        # A library handler that names no `workflow` stays ambient, even one taking *args or **kwargs.
        if without_workflow is not None or takes_workflow_parameter(callback):
            scope = scope_from_signature(callback)
        if scope is None:
            scope = without_workflow
        self._request_type_to_manager[request_type] = callback
        if scope is not None:
            self._request_scopes[request_type] = scope
        if sender is not None:
            self._sender_rules[request_type] = _AssignedSenderRule(
                required=sender,
                owner=cast("Callable[[RequestPayload, RequestSender], str | None] | None", owner),
            )

    def replace_manager_for_request_type(
        self, request_type: type[RP], callback: Callable[..., Any] | ForwardingHandler
    ) -> None:
        """Swap in a callback that wraps the registered handler, keeping its scope and sender rule.

        Dispatch calls the new callback as it called the old one, so a wrapper passes any keyword
        arguments it receives (the `workflow` its scope passes) through to the handler it wraps, and
        its signature must take the same `workflow` the handler's did. A `ForwardingHandler` is
        checked by its `original`.

        Raises:
            ValueError: The request type has no handler to replace.
            TypeError: The callback takes a different `workflow` than the handler it replaces.
        """
        if request_type not in self._request_type_to_manager:
            msg = f"Attempted to replace the handler for {request_type.__name__}. Failed because it has none."
            raise ValueError(msg)
        replaced_scope = self._request_scopes.get(request_type)
        expected_scope = None
        if replaced_scope is RequestScope.WORKFLOW or replaced_scope is RequestScope.OPTIONAL_WORKFLOW:
            expected_scope = replaced_scope
        signature_owner: Callable[..., Any]
        if isinstance(callback, ForwardingHandler):
            signature_owner = callback.original
        else:
            signature_owner = callback
        if scope_from_signature(signature_owner) is not expected_scope:
            msg = (
                f"Attempted to replace the handler for {request_type.__name__}. Failed because the replacement "
                "takes a different `workflow` parameter than the handler it replaces."
            )
            raise TypeError(msg)
        self._request_type_to_manager[request_type] = callback

    def register_request_handlers(self, owner: object) -> None:
        """Assign each `@handles` method on `owner`. An unmarked override keeps its parent's marks."""
        marks: dict[str, tuple[type[RequestPayload], ...]] = {}
        rules: dict[str, dict[type[RequestPayload], SenderRule]] = {}
        for klass in reversed(type(owner).__mro__):
            for name, attr in vars(klass).items():
                request_types = handled_request_types(attr)
                if request_types:
                    marks[name] = request_types
                    rules[name] = sender_rules(attr)
        for name, request_types in marks.items():
            for request_type in request_types:
                rule = rules[name].get(request_type)
                if rule is None:
                    self.assign_manager_to_request_type(request_type, getattr(owner, name))
                    continue
                owner_of = None
                if rule.owner is not None:
                    owner_of = functools.partial(rule.owner, owner)
                self.assign_manager_to_request_type(
                    request_type, getattr(owner, name), sender=rule.required, owner=owner_of
                )

    def recognize_sessions(self, is_registered_session: Callable[[RequestSender], bool]) -> None:
        """Tell whether a sender's session registered with this engine, which `RequiredSender.SESSION` requests need.

        The manager that registers sessions gives it, once.

        Raises:
            ValueError: Another manager already gave one.
        """
        if self._is_registered_session is not None:
            msg = "Attempted to give the engine a way to recognize sessions. Failed because it already has one."
            raise ValueError(msg)
        self._is_registered_session = is_registered_session

    def configure_worker_forwarding(
        self,
        *,
        request_client: WorkerRequestSender,
        websocket_event_loop: asyncio.AbstractEventLoop,
    ) -> None:
        """Enable worker -> orchestrator forwarding for requests originated from node execution.

        Called once at worker startup. Inert on the orchestrator (never called there).

        Forwarding is dispatched onto websocket_event_loop via run_coroutine_threadsafe so the
        sync handle_request path can block its own thread on the result, which is only safe
        when the coroutine runs on another thread's loop.
        """
        self._worker_request_client = request_client
        self._websocket_event_loop = websocket_event_loop
        self._worker_forwarding_enabled = True

    @contextmanager
    def node_execution_scope(self) -> Iterator[None]:
        """Mark this process as actively executing a node.

        Increments a thread-safe refcount on entry and decrements on exit.
        While the refcount is > 0, in_node_execution() returns True. Two
        things read that flag: the worker-side RemoteHandler, to decide
        whether to forward a request to the orchestrator or delegate to the
        original local handler, and ResourceManager, which holds a release
        hook back rather than freeing an object a running node may be using.
        The second applies in-process too, which is why this is opened
        wherever a node runs and not only on a worker.

        The refcount is plain instance state guarded by a lock, so any
        thread -- including threads spawned internally by third-party
        libraries (diffusers, transformers) during node execution --
        observes the same value. A ContextVar was tried first and lost
        the flag when library-internal ThreadPoolExecutors emitted
        requests.

        Opened by NodeManager._hydrate_and_run_node around node.aprocess()
        inside the ExecuteNodeRequest handler. Bootstrap paths and
        AppInitializationComplete fan-out are not wrapped and therefore
        never forward.
        """
        with self._node_execution_lock:
            self._node_execution_depth += 1
        try:
            yield
        finally:
            with self._node_execution_lock:
                self._node_execution_depth -= 1

    def in_node_execution(self) -> bool:
        """Return True when this process is currently inside a node-execution scope."""
        with self._node_execution_lock:
            return self._node_execution_depth > 0

    @contextmanager
    def rebuild_scope(self, node_name: str) -> Iterator[None]:
        """Answer every request in the current chain here while a worker builds or discards its copy of a node.

        The copy is loaded into this process's own graph, so the requests that load it, and any its node's
        code sends while loading, must reach that graph and never the orchestrator's.
        """
        token = _rebuilding_node_name.set(node_name)
        try:
            yield
        finally:
            _rebuilding_node_name.reset(token)

    def rebuilding_node_name(self) -> str | None:
        """The node the current chain is rebuilding, or None outside a rebuild scope."""
        return _rebuilding_node_name.get()

    def get_manager_for_request_type(self, request_type: type[RP]) -> Callable | ForwardingHandler | None:
        """Return the currently-registered handler callback for a request type, or None."""
        return self._request_type_to_manager.get(request_type)

    def get_scope_for_request_type(self, request_type: type[RP]) -> RequestScope | None:
        """Return the scope read from a request type's handler, or None for no scope or no handler."""
        return self._request_scopes.get(request_type)

    def registered_request_types(self) -> list[type[RequestPayload]]:
        """Every request type that currently has a handler.

        A worker uses this to route requests made during node execution to the orchestrator
        by default, rather than maintaining a list of types to forward that silently goes
        stale whenever a new request type is added.
        """
        return list(self._request_type_to_manager.keys())

    async def forward_to_orchestrator(
        self,
        request: RP,
        result_context: ResultContext,
    ) -> EventResultSuccess | EventResultFailure:
        """Forward a worker-originated request to the orchestrator and structure its reply.

        Wraps the request in an EventRequest, awaits the orchestrator's EventResult
        payload, and reconstructs it as an EventResultSuccess/EventResultFailure whose
        shape matches the locally-dispatched path.

        The send is dispatched onto the loop configure_worker_forwarding was given, since the
        sync handle_request path blocks its own thread on the result and can only do so when
        the coroutine runs on another thread's loop.
        """
        response_payload = await self._send_from_worker(request, open_workflow_id=self._bound_worker_workflow_id())
        result_payload = read_forwarded_result(request, response_payload)

        event_cls: type[EventResultSuccess | EventResultFailure]
        event_cls = (
            EventResultSuccess if response_payload.get("event_type", "") == "EventResultSuccess" else EventResultFailure
        )

        return event_cls(
            request=request,
            request_id=result_context.get("request_id"),
            result=result_payload,
            response_topic=result_context.get("response_topic"),
            engine_id=self.engine.get_engine_id(),
        )

    async def request_from_orchestrator(
        self, request: RequestPayload, workflow: WorkflowRuntime | None
    ) -> ResultPayload:
        """Send `request` from this worker to the engine it works for, and return that engine's result.

        The request runs there in the workflow `workflow` stands in for: `workflow` is one of this
        worker's runtimes for that engine's workflows, or None for no workflow.

        Raises:
            ChannelClosedError: The channel to that engine closed before it answered.
            ChannelRequestError: That engine could not handle the request.
            TimeoutError: That engine did not answer in time.
        """
        response_payload = await self._send_from_worker(request, open_workflow_id=self._worker_workflow_id(workflow))
        return read_forwarded_result(request, response_payload)

    async def _send_from_worker(self, request: RequestPayload, *, open_workflow_id: str | None = None) -> dict:
        """Send `request` from this worker to the engine it works for and await the raw reply.

        `open_workflow_id` names the workflow the request runs in on the engine that receives it.
        """
        if self._worker_request_client is None or self._websocket_event_loop is None:
            msg = "Worker forwarding is enabled but not fully configured."
            raise RuntimeError(msg)
        response_future = asyncio.run_coroutine_threadsafe(
            self._worker_request_client.request_from_worker(
                EventRequest(request=request, open_workflow_id=open_workflow_id)
            ),
            self._websocket_event_loop,
        )
        return await asyncio.wrap_future(response_future)

    def _bound_worker_workflow_id(self) -> str | None:
        """The orchestrator workflow id of the worker runtime the current work is bound to, else None.

        A worker keeps its runtime for an orchestrator workflow under that workflow's id, so a request
        forwarded from the node running in it names the workflow the orchestrator binds it to.
        """
        bound = bound_workflow.get()
        if bound is None or bound is NO_WORKFLOW:
            return None
        return self._worker_workflow_id(bound)

    def _worker_workflow_id(self, workflow: WorkflowRuntime | None) -> str | None:
        """The orchestrator workflow id `workflow` is this worker's runtime for, else None."""
        if workflow is None:
            return None
        if self.engine.worker_workflows.find(workflow.workflow_id) is not workflow:
            return None
        return workflow.workflow_id

    def _refusal_for_sender(
        self, request: RequestPayload, result_context: ResultContext
    ) -> GenericResultFailure | None:
        """The failure to answer with instead of running a request's handler, given who sent it, or None if it may run.

        A request from another engine is refused unless its handler admits that engine; one from a
        local client is refused by a handler that admits other engines alone, or this engine's
        workers when no worker sent it.
        """
        rule = self._sender_rules.get(type(request))
        sender = result_context.get("sender")
        if sender is None:
            reason = _why_local_request_is_refused(rule, result_context.get("worker_origin"))
            attempted = f"Attempted to handle a {type(request).__name__}."
        else:
            reason = _why_engine_request_is_refused(rule, request, sender, self._is_registered_session)
            attempted = f"Attempted to handle a {type(request).__name__} from engine {sender.engine_id}."
        if reason is None:
            return None
        return GenericResultFailure(result_details=f"{attempted} Failed because {reason}.")

    def remove_manager_from_request_type(self, request_type: type[RP]) -> None:
        """Unsubscribe the manager from the request of a specific type.

        Args:
            request_type: The type of request to unsubscribe from
        """
        if request_type in self._request_type_to_manager:
            del self._request_type_to_manager[request_type]
        self._sender_rules.pop(request_type, None)
        self._request_scopes.pop(request_type, None)

    def _override_result_log_level(self, result: ResultPayload, level: int) -> None:
        """Override the log level on all result details.

        Args:
            result: The result payload to modify
            level: The new log level to set
        """
        if isinstance(result.result_details, ResultDetails):
            for detail in result.result_details.result_details:
                detail.level = level

    def _log_result_details(self, result: ResultPayload) -> None:
        """Log the result details at their specified levels.

        Strict-mode violations are skipped here because
        ``StrictModeReporter.report`` has already logged them at
        detection time with the scope's ``node=... library=...``
        prefix, which is more informative than the bare message
        repeated here. Without the skip every violation would log
        twice -- once from the reporter and once from this loop.

        A dispatcher-synthesized failure also gets its traceback attached, because nothing else
        logs one: a handler that authors its own failure logs whatever it wants to, and
        attaching frames to those too would duplicate what those call sites already emit.

        Args:
            result: The result payload containing details to log
        """
        if isinstance(result.result_details, ResultDetails):
            logger = logging.getLogger("griptape_nodes")
            exc_info = self._exception_for_logging(result)
            for detail in result.result_details.result_details:
                if isinstance(detail, StrictModeViolationDetail):
                    continue
                logger.log(detail.level, detail.message, exc_info=exc_info)
                exc_info = None

    @staticmethod
    def _is_crash(result: ResultPayload) -> bool:
        """Whether `result` is a failure dispatch built from an exception a handler or hook raised.

        A `GenericResultFailure` without an exception is not one: dispatch also builds those for a
        request that names no workflow it can act on, which is the caller's routine miss.
        """
        return isinstance(result, GenericResultFailure) and result.exception is not None

    @staticmethod
    def _exception_for_logging(result: ResultPayload) -> Exception | None:
        """The exception to attach as `exc_info`, or None to log the message alone.

        Restricted to `GenericResultFailure`, which this manager synthesizes and nothing else
        logs. A handler-authored failure carries an exception too, and several already log it.

        A `ForwardedException` is constructed rather than raised, so `__traceback__` is None and
        `exc_info` would render only "NoneType: None". Its frames survive the wire on the
        `original_traceback` attribute instead, which nothing logs here.
        """
        if not isinstance(result, GenericResultFailure):
            return None
        if result.exception is None or result.exception.__traceback__ is None:
            return None
        return result.exception

    def _handle_request_core(
        self,
        request: RP,
        callback_result: ResultPayload,
        *,
        context: ResultContext,
        request_workflow: _RequestWorkflow | None,
    ) -> EventResultSuccess | EventResultFailure:
        """Core logic for handling requests, shared between sync and async methods.

        `request_workflow` is what dispatch decided the request acts on, or None for a request
        refused before dispatch decided.
        """
        operation_depth_mgr = self.engine.operation_depth_manager
        workflow_mgr = self.engine.workflow_manager

        with operation_depth_mgr as depth_manager:
            # Now see if the WorkflowManager was asking us to squelch altered_workflow_state commands
            # This prevents situations like loading a workflow (which naturally alters the workflow state)
            # from coming in and immediately being flagged as being dirty.
            if workflow_mgr.should_squelch_workflow_altered():
                callback_result.altered_workflow_state = False
            self._record_workflow_altered(callback_result, request_workflow)
            self.engine.report_workflow_details()

            # Override failure log level if requested, except for a crash: `failure_log_level`
            # silences failures its caller EXPECTS, so honoring it for an exception a handler or
            # hook raised would hide a crash behind a level chosen for a routine miss.
            if (
                callback_result.failed()
                and request.failure_log_level is not None
                and not self._is_crash(callback_result)
            ):
                self._override_result_log_level(callback_result, request.failure_log_level)

            # Log result details (after potential level override)
            self._log_result_details(callback_result)

            retained_mode_str = None
            # If request_id exists, that means it's a direct request from the GUI (not internal), and should be echoed by retained mode.
            if depth_manager.is_top_level() and context.get("request_id") is not None:
                retained_mode_str = depth_manager.request_retained_mode_translation(request)

            # Some requests have fields marked as "omit_from_result" which should be removed from the request
            self._scrub_omitted_request_fields(request)
            result_workflow_id = self._result_workflow_id(request_workflow, context)
            if callback_result.succeeded():
                result_event = EventResultSuccess(
                    request=request,
                    request_id=context.get("request_id"),
                    result=callback_result,
                    retained_mode=retained_mode_str,
                    response_topic=context.get("response_topic"),
                    open_workflow_id=result_workflow_id,
                    engine_id=self.engine.get_engine_id(),
                )
            else:
                result_event = EventResultFailure(
                    request=request,
                    request_id=context.get("request_id"),
                    result=callback_result,
                    retained_mode=retained_mode_str,
                    response_topic=context.get("response_topic"),
                    open_workflow_id=result_workflow_id,
                    engine_id=self.engine.get_engine_id(),
                )

        # Fired here rather than in the two dispatch methods because every path that
        # produces a result event -- sync, async, and pre-dispatch short-circuit -- runs
        # through this method. Deliberately outside the operation-depth context above, so
        # a hook that does issue a request nests cleanly instead of inflating the depth.
        self._fire_post_dispatch_hooks(request, callback_result)

        return result_event

    def _record_workflow_altered(self, result: ResultPayload, request_workflow: _RequestWorkflow | None) -> None:
        """Mark the workflow a request acted on as having unsaved changes when its result says it changed it."""
        if not result.altered_workflow_state or request_workflow is None or request_workflow.workflow is None:
            return
        workflow = request_workflow.workflow
        workflow.has_unsaved_changes = True
        self.engine.report_workflow_state(workflow)

    def _result_for_handler_exception(
        self, request: RP, exception: Exception, *, context: ResultContext, request_workflow: _RequestWorkflow
    ) -> EventResultSuccess | EventResultFailure:
        """Build the failure result event for a handler that raised instead of returning one.

        An escaping exception leaves the response future of whoever is waiting on
        `request_id`/`response_topic` unsettled forever. `_handle_request_core` is what addresses
        the result to that caller, and logs it.
        """
        result_details = f"Unhandled exception while processing {type(request).__name__}: {exception}"
        return self._handle_request_core(
            request,
            GenericResultFailure(exception=exception, result_details=result_details),
            context=context,
            request_workflow=request_workflow,
        )

    def _handler_call(
        self, callback: Callable | ForwardingHandler, request: RequestPayload, result_context: ResultContext
    ) -> _HandlerCall:
        """What to call for `request`. A worker's forwarding handler is asked here, once, whether it forwards.

        Asking once keeps the answer from changing between deciding and calling: it comes from a
        process-wide counter, and on the sync path the call runs later on the websocket loop. A
        forwarded call resolves no workflow here; the forward names the caller's.

        Raises:
            _RequestWorkflowError: The call stays here and names no workflow its handler can act on
                (see `_request_workflow`).
        """
        local_callback: Callable
        if isinstance(callback, ForwardingHandler):
            if callback.forwards_now():
                caller_binding = _RequestWorkflow(binding=bound_workflow.get(), workflow=None)
                return _HandlerCall(function=callback.forward, request_workflow=caller_binding)
            local_callback = callback.handle_locally
        else:
            local_callback = callback

        scope = self._request_scopes.get(type(request))
        request_workflow = self._request_workflow(
            request, scope, result_context.get("open_workflow_id"), result_context.get("sender")
        )
        return _HandlerCall(
            function=self._handler_with_workflow(local_callback, scope, request_workflow),
            request_workflow=request_workflow,
        )

    def _request_workflow(
        self,
        request: RequestPayload,
        scope: RequestScope | None,
        open_workflow_id: str | None,
        sender: RequestSender | None,
    ) -> _RequestWorkflow:
        """The workflow a request acts on, by its handler's scope.

        The request names the open workflow its envelope id names. With no envelope id, a request
        from another engine names no workflow: it is host-level and must not act in this engine's
        open workflow. Otherwise it names its caller's binding, if there is one.

        - HOST binds NO_WORKFLOW, whatever the request names, and never checks its envelope id.
        - WORKFLOW binds the workflow the request names and hands it over, and fails when it names
          none.
        - OPTIONAL_WORKFLOW binds the workflow the request names and hands it over, else binds
          NO_WORKFLOW and hands over None.
        - With no scope (a library handler with no `workflow` parameter), the request binds what it
          names and hands over nothing. Naming none, it keeps the caller's binding, or none.

        Raises:
            _RequestWorkflowError: The envelope id names no open workflow, or the caller is bound to
                a workflow that has closed, or a WORKFLOW request names no workflow.
        """
        named: WorkflowRuntime | NoWorkflow | None
        if scope is RequestScope.HOST:
            named = NO_WORKFLOW
        elif open_workflow_id is not None:
            named = self._open_workflow_named_by_envelope(request, open_workflow_id)
        elif sender is not None:
            named = NO_WORKFLOW
        else:
            named = self._caller_workflow(request)

        if scope is None:
            return _RequestWorkflow(binding=named, workflow=None)

        workflow: WorkflowRuntime | None = None
        if scope is RequestScope.OPTIONAL_WORKFLOW:
            workflow = self._optional_workflow(named)
        elif scope is RequestScope.WORKFLOW:
            workflow = self._workflow_for_workflow_request(request, named)
        if workflow is None:
            return _RequestWorkflow(binding=NO_WORKFLOW, workflow=None)
        return _RequestWorkflow(binding=workflow, workflow=workflow)

    @staticmethod
    def _optional_workflow(named: WorkflowRuntime | NoWorkflow | None) -> WorkflowRuntime | None:
        """The workflow an OPTIONAL_WORKFLOW request acts on: the one it names, else None."""
        if named is None or named is NO_WORKFLOW:
            return None
        return named

    def _open_workflow_named_by_envelope(self, request: RequestPayload, open_workflow_id: str) -> WorkflowRuntime:
        """The open workflow an envelope id names.

        Raises:
            _RequestWorkflowError: No open workflow has that id, answered with `WorkflowNotOpenResultFailure`.
        """
        # Looked up once: a workflow closing between a check and a second lookup would otherwise
        # fail the request after it was admitted.
        workflow = self.engine.open_workflows.find(open_workflow_id)
        if workflow is None:
            msg = (
                f"Attempted to handle {type(request).__name__} in workflow '{open_workflow_id}'. "
                "Failed because that workflow isn't open in the engine anymore. Reopen the workflow and try again."
            )
            raise _RequestWorkflowError(self._workflow_not_open_failure(msg))
        return workflow

    def _caller_workflow(self, request: RequestPayload) -> WorkflowRuntime | NoWorkflow | None:
        """The caller's binding, which a request naming no workflow acts on.

        Raises:
            _RequestWorkflowError: The caller is bound to a workflow that has closed, answered with
                `WorkflowNotOpenResultFailure`.
        """
        caller_binding = bound_workflow.get()
        if caller_binding is None or caller_binding is NO_WORKFLOW or not caller_binding.closed:
            return caller_binding
        msg = (
            f"Attempted to handle {type(request).__name__} in workflow '{caller_binding.workflow_id}'. "
            "Failed because that workflow was closed. Reopen the workflow and try again."
        )
        raise _RequestWorkflowError(self._workflow_not_open_failure(msg))

    def _workflow_not_open_failure(self, result_details: str) -> WorkflowNotOpenResultFailure:
        """The failure for a request whose workflow isn't open, listing the ones that are."""
        return WorkflowNotOpenResultFailure(
            open_workflows=self.engine.open_workflow_infos(), result_details=result_details
        )

    def _workflow_for_workflow_request(
        self, request: RequestPayload, named: WorkflowRuntime | NoWorkflow | None
    ) -> WorkflowRuntime:
        """The workflow a WORKFLOW request acts on: the one it names.

        Raises:
            _RequestWorkflowError: The request names no workflow, answered with
                `WorkflowNotNamedResultFailure`. The message says how many workflows are open, so a
                client knows whether to open one or to name one of them.
        """
        request_name = type(request).__name__
        if named is NO_WORKFLOW:
            msg = f"Attempted to run {request_name}. Failed because the request names no workflow."
            raise _RequestWorkflowError(WorkflowNotNamedResultFailure(result_details=msg))
        if named is not None:
            return named

        open_count = len(self.engine.open_workflows.all_open())
        if open_count == 0:
            msg = (
                f"Attempted to run {request_name}. Failed because the request names no workflow and none is open. "
                "Open a workflow, or name one on the request envelope."
            )
        elif open_count == 1:
            msg = (
                f"Attempted to run {request_name}. Failed because the request names no workflow. "
                "Name the open workflow on the request envelope."
            )
        else:
            msg = (
                f"Attempted to run {request_name}. Failed because {open_count} workflows are open and "
                "the request did not name one. Name one on the request envelope."
            )
        raise _RequestWorkflowError(WorkflowNotNamedResultFailure(result_details=msg))

    @staticmethod
    def _handler_with_workflow(
        callback: Callable, scope: RequestScope | None, request_workflow: _RequestWorkflow
    ) -> Callable:
        """What dispatch calls with the request: the handler, given the workflow its scope takes."""
        if scope is RequestScope.WORKFLOW or scope is RequestScope.OPTIONAL_WORKFLOW:
            return functools.partial(callback, workflow=request_workflow.workflow)
        return callback

    @staticmethod
    def _bind_request_workflow(
        request_workflow: _RequestWorkflow,
    ) -> contextvars.Token[WorkflowRuntime | NoWorkflow | None]:
        """Bind what `request_workflow` binds, returning the token to reset."""
        return bound_workflow.set(request_workflow.binding)

    async def ahandle_request(
        self,
        request: RP,
        *,
        result_context: ResultContext | None = None,
    ) -> EventResultSuccess | EventResultFailure:
        """Publish an event to the manager assigned to its type.

        Args:
            request: The request to handle
            result_context: The request envelope's fields: response_topic, request_id, sender, and
                open_workflow_id, the open workflow the request runs in. The handler runs bound to
                that open workflow; one that names no open workflow fails the request. A HOST
                handler ignores open_workflow_id (see `RequestScope`). The result's envelope names
                the workflow the request ran in (see `_result_workflow_id`).
        """
        if result_context is None:
            result_context = ResultContext()

        # Notify the manager of the event type
        request_type = type(request)
        callback = self._handler_for(request_type)
        if not callback:
            msg = f"No manager found to handle request of type '{request_type.__name__}'."
            raise TypeError(msg)
        self._report_graph_access_while_loading(request)

        if result_context.get("origin_engine_id") is not None:
            return await self._ahandle_remote_worker_request(request, result_context)

        refusal = self._refusal_for_sender(request, result_context)
        if refusal is not None:
            return self._handle_request_core(request, refusal, context=result_context, request_workflow=None)

        try:
            handler_call = self._handler_call(callback, request, result_context)
        except _RequestWorkflowError as err:
            return self._handle_request_core(request, err.failure, context=result_context, request_workflow=None)

        # Pre-dispatch hooks (e.g. PermissionManager) may short-circuit before
        # the manager callback runs.
        short_circuit = self._run_pre_dispatch_hooks(request, result_context)
        if short_circuit is not None:
            return self._handle_request_core(
                request,
                short_circuit,
                context=result_context,
                request_workflow=handler_call.request_workflow,
            )

        # Expose the dispatching request type to detectors (see current_request_type).
        is_outermost_request = _active_request_type.get() is None
        token = _active_request_type.set(request_type)
        sender_token = _active_request_sender.set(result_context.get("sender"))
        request_id_token = _active_request_id.set(result_context.get("request_id"))
        response_topic_token = _active_response_topic.set(result_context.get("response_topic"))
        worker_origin_token = _active_worker_origin.set(result_context.get("worker_origin"))
        # Act on the workflow the request names, in the handler and every task it spawns.
        binding_token = self._bind_request_workflow(handler_call.request_workflow)
        try:
            try:
                result_payload = await self._dispatch(
                    handler_call.function,
                    request,
                    handler_call.request_workflow.workflow,
                    outermost=is_outermost_request,
                )
            except Exception as exc:
                return self._result_for_handler_exception(
                    request, exc, context=result_context, request_workflow=handler_call.request_workflow
                )

            return self._handle_request_core(
                request,
                cast("ResultPayload", result_payload),
                context=result_context,
                request_workflow=handler_call.request_workflow,
            )
        finally:
            _active_worker_origin.reset(worker_origin_token)
            _active_response_topic.reset(response_topic_token)
            _active_request_id.reset(request_id_token)
            _active_request_sender.reset(sender_token)
            _active_request_type.reset(token)
            # Before the caller queues the result, so a held progress update can't arrive after it.
            if is_outermost_request:
                self.flush_coalesced_events()
            bound_workflow.reset(binding_token)

    async def _ahandle_remote_worker_request(
        self, request: RequestPayload, result_context: ResultContext
    ) -> EventResultSuccess | EventResultFailure:
        """Handle a request another engine relayed from a worker it runs for this one, once it is admitted.

        Admitted, it is handled as this engine's own worker's request is, in the context `admit` gives.
        """
        admit = self._admit_remote_worker_request
        if admit is None:
            details = (
                f"Attempted to handle a {type(request).__name__} from a worker another engine runs for this one. "
                "Failed because this engine runs no workers on other engines."
            )
            return self._handle_request_core(
                request, GenericResultFailure(result_details=details), context=result_context, request_workflow=None
            )
        admitted = await admit(request, result_context)
        if isinstance(admitted, RemoteWorkerRequest):
            return await self.ahandle_request(admitted.request, result_context=admitted.result_context)
        return self._handle_request_core(request, admitted, context=result_context, request_workflow=None)

    @staticmethod
    def _report_graph_access_while_loading(request: RequestPayload) -> None:
        """Report a request a loading node sends about the graph around it (see ``GraphAccessMixin``).

        A request naming any node but the one loading counts too. One naming no node acts on the current
        context, which while a node loads is that node.
        """
        node_name = loading_node_name()
        if node_name is None:
            return
        named = [getattr(request, field_name, None) for field_name in _NODE_NAME_FIELDS]
        names_another_node = any(name is not None and name != node_name for name in named)
        if not isinstance(request, GraphAccessMixin) and not names_another_node:
            return
        rule = RULES["graph-access-while-loading"]
        STRICT_MODE.report(
            rule_id=rule.rule_id,
            message=rule.render(node_name=node_name, request_type=type(request).__name__),
        )

    def _handler_for(self, request_type: type[RequestPayload]) -> Callable | ForwardingHandler | None:
        """The handler that answers `request_type` in the current chain.

        Inside a rebuild scope that is always this process's own handler: a worker replaces forwarded
        types with a `ForwardingHandler`, which would send the request to the orchestrator.
        """
        callback = self._request_type_to_manager.get(request_type)
        if _rebuilding_node_name.get() is not None and isinstance(callback, ForwardingHandler):
            return callback.original
        return callback

    def handle_request(
        self,
        request: RP,
        *,
        result_context: ResultContext | None = None,
    ) -> EventResultSuccess | EventResultFailure:
        """Publish an event to the manager assigned to its type (sync version).

        Args:
            request: The request to handle
            result_context: The request envelope's fields: response_topic, request_id, sender, and
                open_workflow_id, the open workflow the request runs in. The handler runs bound to
                that open workflow; one that names no open workflow fails the request. A HOST
                handler ignores open_workflow_id (see `RequestScope`). The result's envelope names
                the workflow the request ran in (see `_result_workflow_id`).
        """
        if result_context is None:
            result_context = ResultContext()

        # Notify the manager of the event type
        request_type = type(request)
        callback = self._handler_for(request_type)
        if not callback:
            msg = f"No manager found to handle request of type '{request_type.__name__}'."
            raise TypeError(msg)
        self._report_graph_access_while_loading(request)

        if result_context.get("origin_engine_id") is not None:
            details = (
                f"Attempted to handle a {request_type.__name__} from a worker another engine runs for this one. "
                "Failed because such a request is admitted only by ahandle_request."
            )
            return self._handle_request_core(
                request, GenericResultFailure(result_details=details), context=result_context, request_workflow=None
            )

        refusal = self._refusal_for_sender(request, result_context)
        if refusal is not None:
            return self._handle_request_core(request, refusal, context=result_context, request_workflow=None)

        try:
            handler_call = self._handler_call(callback, request, result_context)
        except _RequestWorkflowError as err:
            return self._handle_request_core(request, err.failure, context=result_context, request_workflow=None)

        # Pre-dispatch hooks (e.g. PermissionManager) may short-circuit before
        # the manager callback runs.
        short_circuit = self._run_pre_dispatch_hooks(request, result_context)
        if short_circuit is not None:
            return self._handle_request_core(
                request,
                short_circuit,
                context=result_context,
                request_workflow=handler_call.request_workflow,
            )

        # Expose the dispatching request type to detectors (see current_request_type).
        is_outermost_request = _active_request_type.get() is None
        request_workflow = handler_call.request_workflow.workflow
        token = _active_request_type.set(request_type)
        sender_token = _active_request_sender.set(result_context.get("sender"))
        request_id_token = _active_request_id.set(result_context.get("request_id"))
        response_topic_token = _active_response_topic.set(result_context.get("response_topic"))
        worker_origin_token = _active_worker_origin.set(result_context.get("worker_origin"))
        # Act on the workflow the request names, in the handler and every task it spawns.
        binding_token = self._bind_request_workflow(handler_call.request_workflow)
        try:
            try:
                result_payload = self._dispatch_from_sync(
                    callback, handler_call.function, request, request_workflow, outermost=is_outermost_request
                )
            except Exception as exc:
                return self._result_for_handler_exception(
                    request, exc, context=result_context, request_workflow=handler_call.request_workflow
                )

            return self._handle_request_core(
                request,
                cast("ResultPayload", result_payload),
                context=result_context,
                request_workflow=handler_call.request_workflow,
            )
        finally:
            _active_worker_origin.reset(worker_origin_token)
            _active_response_topic.reset(response_topic_token)
            _active_request_id.reset(request_id_token)
            _active_request_sender.reset(sender_token)
            _active_request_type.reset(token)
            # Before the caller queues the result, so a held progress update can't arrive after it.
            if is_outermost_request:
                self.flush_coalesced_events()
            bound_workflow.reset(binding_token)

    async def _dispatch(
        self, callback: Callable, request: RequestPayload, workflow: WorkflowRuntime | None, *, outermost: bool
    ) -> ResultPayload:
        """Call a request handler, sync or async, as undo records it (see `UndoManager.dispatch`)."""
        request_type = type(request)
        async with self.engine.undo_manager.dispatch(request, workflow, outermost=outermost) as undo:
            with observe_dispatch(request_type, self._request_scopes.get(request_type), bound_workflow.get()):
                result_payload: ResultPayload = await call_function(callback, request)
            undo.note(result_payload)

            # Queue flush request for async context (unless result type should skip flush)
            with self.engine.operation_depth_manager:
                if type(result_payload) not in RESULT_TYPES_THAT_SKIP_FLUSH:
                    self._flush_tracked_parameter_changes()
        return result_payload

    def _dispatch_from_sync(
        self,
        registered: Callable | ForwardingHandler,
        callback: Callable,
        request: RequestPayload,
        workflow: WorkflowRuntime | None,
        *,
        outermost: bool,
    ) -> ResultPayload:
        """Call a request handler from sync code, as undo records it.

        A request that would have to wait for an undo step to finish is refused instead, since sync
        code cannot wait (see `UndoManager.dispatch_now`).
        """
        request_type = type(request)
        try:
            with self.engine.undo_manager.dispatch_now(request, workflow, outermost=outermost) as undo:
                with observe_dispatch(request_type, self._request_scopes.get(request_type), bound_workflow.get()):
                    result_payload = self._invoke_handler_from_sync(registered, callback, request)
                undo.note(result_payload)

                # Queue flush request for sync context (unless result type should skip flush)
                with self.engine.operation_depth_manager:
                    if type(result_payload) not in RESULT_TYPES_THAT_SKIP_FLUSH:
                        self._flush_tracked_parameter_changes()
        except StepStillRunningError as err:
            return GenericResultFailure(result_details=str(err))
        return result_payload

    def _invoke_handler_from_sync(
        self, registered: Callable | ForwardingHandler, callback: Callable, request: RequestPayload
    ) -> ResultPayload:
        """Call a request handler from sync code, bridging async handlers onto a loop.

        `callback` is what dispatch calls; `registered` is the handler it came from, which decides
        whether the call hops onto the websocket loop.
        """
        # A worker's ForwardingHandler callbacks are async but safe to invoke from any
        # running loop except the WS loop itself: forward_to_orchestrator dispatches onto
        # the WS loop via run_coroutine_threadsafe, which then runs on a different thread
        # than the caller's loop, so no primitives are shared and the #4469 deadlock shape
        # does not apply. A caller on the WS loop would block the loop it waits on.
        # Hop the callback onto the WS loop here and block the caller's thread on the
        # concurrent.futures.Future so the handler itself stays plain async.
        if isinstance(registered, ForwardingHandler):
            running_loop = _running_loop()
            if running_loop is None:
                return asyncio.run(callback(request))
            if self._websocket_event_loop is None:
                msg = (
                    f"Cannot forward '{type(request).__name__}' from a running event loop: "
                    "the websocket event loop is not configured. This indicates a bootstrap order bug."
                )
                raise RuntimeError(msg)
            if running_loop is self._websocket_event_loop:
                msg = (
                    f"Cannot handle '{type(request).__name__}' synchronously on the websocket event loop: "
                    "its handler is dispatched onto that same loop, so blocking on it here would never return. "
                    "Use ahandle_request from code running on this loop."
                )
                raise RuntimeError(msg)
            future = asyncio.run_coroutine_threadsafe(callback(request), self._websocket_event_loop)
            return future.result()

        # Support async callbacks invoked from sync code. If no loop is running
        # (bootstrap, worker threads) asyncio.run drives the coroutine directly.
        # If a loop IS running (pre-#4449 workflow files exec'd from inside the
        # engine loop), dispatch onto a side loop via ThreadRunner. The #4469
        # deadlock shape is specific to callbacks whose coroutines share
        # primitives with the caller's loop; RemoteHandler is the only such case
        # and is handled above via run_coroutine_threadsafe onto the WS loop.
        # For all other async handlers the side-loop path is safe.
        if inspect.iscoroutinefunction(callback):
            if _running_loop() is None:
                return asyncio.run(callback(request))
            with ThreadRunner() as runner:
                return runner.run(callback(request))

        return callback(request)

    def add_listener_to_app_event(
        self, app_event_type: type[AP], callback: Callable[[AP], None] | Callable[[AP], Awaitable[None]]
    ) -> None:
        """Subscribe to an app event raised in this process.

        A listener never sees another process's copy. An app-event listener configures the process it
        lives in, and a peer's payload describes the peer, so acting on it would corrupt the
        receiver. A worker that has something to tell the orchestrator sends it a request.
        """
        with self._app_event_listeners_lock:
            listener_set = self._app_event_listeners.get(app_event_type)
            if listener_set is None:
                listener_set = set()
                self._app_event_listeners[app_event_type] = listener_set

            listener_set.add(callback)

    @overload
    def add_listener_to_execution_event(
        self, execution_event_type: type[EP], callback: Callable[[EP], None], *, with_envelope: Literal[False] = False
    ) -> None: ...

    @overload
    def add_listener_to_execution_event(
        self,
        execution_event_type: type[EP],
        callback: Callable[[ExecutionEvent], None],
        *,
        with_envelope: Literal[True],
    ) -> None: ...

    def add_listener_to_execution_event(
        self,
        execution_event_type: type[EP],
        callback: Callable[[EP], None] | Callable[[ExecutionEvent], None],
        *,
        with_envelope: bool = False,
    ) -> None:
        """Subscribe to a type of execution event on the live event feed.

        Execution events (``ExecutionPayload`` subclasses such as ``AgentStreamEvent``
        and ``AgentToolCallEvent``) are emitted as events flow through
        ``put_event``/``aput_event`` on their way to the UI. This lets a node tap that
        feed while it runs and react in real time -- for example, appending streamed
        agent tokens onto one of its own parameters.

        The callback is invoked synchronously with the payload as each matching event
        is emitted, on whatever thread emitted it. Keep callbacks cheap and non-blocking;
        an exception in a callback is logged and does not interrupt event delivery. Unlike
        ``add_listener_to_app_event``, async callbacks are not supported and are rejected
        here rather than silently dropped at dispatch time.

        Only the exact payload type is matched -- subscribing to a base class such as
        ``ExecutionPayload`` does not receive its subclasses (this mirrors
        ``add_listener_to_app_event``). Execution events reach subscribers even when the
        UI consumer suppresses them (suppression is applied downstream, not here), so
        this feed is deliberately independent of ``should_suppress_event``.

        Several workflows can run at once, and a subscriber hears events from all of them.
        Pass ``with_envelope=True`` to be called with the ``ExecutionEvent`` that wraps the
        payload, the same envelope clients receive. Its ``open_workflow_id`` is the id of
        the open workflow the event belongs to, or None for an event that belongs to no
        workflow, and its ``payload`` is the event itself. Registering a callback again
        replaces its choice.

        Most events carry no run identifier. Within one workflow, a subscriber that only
        wants its own run's events subscribes immediately before it triggers the run and
        unsubscribes as soon as the run returns (see
        ``remove_listener_for_execution_event``). The agent payloads are the exception:
        they carry the ``thread_id`` of their conversation, so a subscriber can filter
        on that instead.

        A library should return its listeners from
        ``AdvancedNodeLibrary.get_execution_event_listeners()`` instead of calling this, so the
        engine removes them when the library unloads.

        Nothing is delivered while the event queue has not been initialized.
        """
        callback_call = type(callback).__call__
        if inspect.iscoroutinefunction(callback) or inspect.iscoroutinefunction(callback_call):
            msg = (
                f"Attempted to subscribe to execution event '{execution_event_type.__name__}'. "
                f"Failed because callback '{getattr(callback, '__name__', callback)}' is a coroutine "
                f"function; execution-event listeners are invoked synchronously on the emitting "
                f"thread and must be plain (non-async) callables."
            )
            raise TypeError(msg)
        with self._execution_event_listeners_lock:
            listeners = self._execution_event_listeners.get(execution_event_type)
            if listeners is None:
                listeners = {}
                self._execution_event_listeners[execution_event_type] = listeners
            listeners[callback] = with_envelope

    def remove_listener_for_execution_event(
        self,
        execution_event_type: type[EP],
        callback: Callable[[EP], None] | Callable[[ExecutionEvent], None],
    ) -> None:
        """Unsubscribe a callback previously registered with ``add_listener_to_execution_event``.

        Because dispatch invokes callbacks outside the lock (a callback may re-enter
        ``put_event``), a callback can still fire once more if a concurrent emission on
        another thread already snapshotted the listener set before this call. Callbacks
        must tolerate a late invocation after they have been removed.
        """
        with self._execution_event_listeners_lock:
            listeners = self._execution_event_listeners.get(execution_event_type)
            if listeners is not None:
                listeners.pop(callback, None)
                if not listeners:
                    del self._execution_event_listeners[execution_event_type]

    def _dispatch_to_execution_listeners(self, event: Any) -> None:
        """Fan a queued execution event out to any subscribers before it reaches the UI.

        Only ``ExecutionGriptapeNodeEvent``s carry an ``ExecutionPayload``; everything
        else on the queue is ignored here. Dispatch is synchronous and best-effort so a
        misbehaving subscriber never blocks or breaks the event queue.

        Runs on the emitting thread (frequently a worker thread), so the listener set is
        snapshotted under the lock and callbacks are invoked outside it -- holding the
        lock across a callback that re-enters ``put_event`` would deadlock.

        A subscriber that asked gets the envelope, which names the workflow even when
        nothing is bound here, as for an event a worker relayed.
        """
        if not isinstance(event, ExecutionGriptapeNodeEvent):
            return
        payload = event.wrapped_event.payload
        with self._execution_event_listeners_lock:
            listeners = self._execution_event_listeners.get(type(payload))
            if not listeners:
                return
            snapshot = list(listeners.items())
        for callback, with_envelope in snapshot:
            try:
                if with_envelope:
                    callback(event.wrapped_event)
                else:
                    callback(payload)
            except Exception:
                logging.getLogger("griptape_nodes").exception(
                    "Execution-event listener for %s raised; continuing event delivery.",
                    type(payload).__name__,
                )

    def remove_listener_for_app_event(
        self, app_event_type: type[AP], callback: Callable[[AP], None] | Callable[[AP], Awaitable[None]]
    ) -> None:
        """Unsubscribe a callback previously registered with ``add_listener_to_app_event``.

        Removing a callback that is not subscribed does nothing, so a library that listed the same
        listener twice still unloads cleanly.
        """
        with self._app_event_listeners_lock:
            listener_set = self._app_event_listeners.get(app_event_type)
            if listener_set is None:
                return
            listener_set.discard(callback)
            if not listener_set:
                del self._app_event_listeners[app_event_type]

    def _app_event_listeners_for(self, app_event_type: type[AppPayload]) -> list[Callable]:
        """A snapshot of the listeners for an app event type, safe to iterate while others subscribe."""
        with self._app_event_listeners_lock:
            return list(self._app_event_listeners.get(app_event_type, ()))

    def broadcast_app_event(self, app_event: AP) -> None:
        """Broadcast an app event to all registered listeners (sync version).

        Args:
            app_event: The app event to broadcast
        """
        listeners = self._app_event_listeners_for(type(app_event))
        if listeners:
            # Support async callbacks for sync method. See the matching comment
            # in handle_request for the ThreadRunner rationale: listeners here
            # are user-supplied callbacks that do not share primitives with the
            # caller's loop, so the side-loop path is safe.
            async def _broadcast_async() -> None:
                async with asyncio.TaskGroup() as tg:
                    for listener_callback in listeners:
                        tg.create_task(self._call_app_event_listener(listener_callback, app_event))

            if _running_loop() is not None:
                with ThreadRunner() as runner:
                    runner.run(_broadcast_async())
            else:
                asyncio.run(_broadcast_async())

    async def abroadcast_app_event(self, app_event: AP) -> None:
        """Broadcast an app event to all registered listeners (async version).

        Args:
            app_event: The app event to broadcast
        """
        listeners = self._app_event_listeners_for(type(app_event))
        if listeners:
            async with asyncio.TaskGroup() as tg:
                for listener_callback in listeners:
                    tg.create_task(self._call_app_event_listener(listener_callback, app_event))

    async def _call_app_event_listener(
        self, listener_callback: Callable[[AP], None] | Callable[[AP], Awaitable[None]], app_event: AP
    ) -> None:
        """Run one app event listener, keeping its failure to itself.

        Listeners are independent subsystems reacting to the same event, and they run as
        siblings in a TaskGroup. A listener that raises would cancel every sibling that
        had not finished yet, so one broken subsystem would silently skip the rest of the
        app's reaction to the event. Broad by design: a listener is an arbitrary callback,
        so there is no narrower type to catch here.

        Args:
            listener_callback: The listener to invoke.
            app_event: The app event to pass to the listener.
        """
        try:
            await call_function(listener_callback, app_event)
        except Exception:
            logging.getLogger("griptape_nodes").exception(
                "App event listener '%s' failed handling '%s'. The remaining listeners still ran.",
                getattr(listener_callback, "__qualname__", listener_callback),
                type(app_event).__name__,
            )

    def _flush_tracked_parameter_changes(self) -> None:
        for node in self.engine.object_manager.take_nodes_with_queued_changes():
            node.emit_parameter_changes()

    @staticmethod
    def _result_workflow_id(request_workflow: _RequestWorkflow | None, context: ResultContext) -> str | None:
        """The open workflow a result's envelope names: the one dispatch ran the request in, or None.

        `request_workflow` is None for a request refused before dispatch decided where it runs, whose
        result echoes the envelope's id. See `EventResult.open_workflow_id`.
        """
        if request_workflow is None:
            return context.get("open_workflow_id")
        binding = request_workflow.binding
        if binding is None or binding is NO_WORKFLOW:
            return None
        return binding.workflow_id


class EventSuppressionContext:
    """Keep engine-internal bookkeeping off the websocket while it happens.

    Wrap work the GUI must not see -- deserializing and deleting the short-lived flows a loop
    runs its body in -- and the listed result/payload types are not broadcast for the duration.
    The operations themselves complete normally: suppression only skips queueing the broadcast,
    and in-process callers still receive every result in full.

    Suppression applies to the current context and to any nested request dispatched from inside
    the block, not to the manager as a whole -- see ``_event_suppressions`` for why that
    distinction is load-bearing. A task spawned inside the block is suppressed only until the block
    exits. Nesting composes: the previous value is restored on exit, so an inner block adding a type
    does not unsuppress what an outer block was already hiding.

    One instance may be entered more than once, whether nested in itself or reused for a later
    block. Tokens are therefore kept on a stack rather than in a single field: with one field, a
    second ``__enter__`` overwrites the outer block's token, and the outer ``__exit__`` has nothing
    left to restore -- so the suppressed set stays in place for the rest of the context. Nothing
    would report it, and it fails in the harmful direction: over-broadcasting is cosmetic, a
    permanently dark event stream desyncs the editor.
    """

    events_to_suppress: AbstractSet[type]

    def __init__(self, manager: EventManager, events_to_suppress: AbstractSet[type]):
        self.manager = manager
        self.events_to_suppress = events_to_suppress
        self._entered: list[tuple[contextvars.Token[tuple[_Suppression, ...]], _Suppression]] = []

    def __enter__(self) -> None:
        suppression = _Suppression(events=frozenset(self.events_to_suppress))
        token = _event_suppressions.set((*_event_suppressions.get(), suppression))
        self._entered.append((token, suppression))

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        exc_traceback: types.TracebackType | None,
    ) -> None:
        if not self._entered:
            return

        token, suppression = self._entered.pop()
        # Ends it for the tasks spawned inside the block too, which still hold it.
        suppression.active = False
        _event_suppressions.reset(token)


@dataclass(eq=False)
class _Suppression:
    """One ``EventSuppressionContext`` block: the types it hides, while it is still open."""

    events: frozenset[type]
    active: bool = True


class EventTranslationContext:
    """Context manager to translate node names in events from packaged to original names.

    Use this to make loop execution events reference the original nodes that the user placed,
    rather than the packaged node copies. This allows the UI to highlight the correct nodes
    during loop execution.
    """

    def __init__(self, manager: EventManager, node_name_mapping: dict[str, str]):
        """Initialize the event translation context.

        Args:
            manager: The EventManager to intercept events from
            node_name_mapping: Dict mapping packaged node names to original node names
        """
        self.manager = manager
        self.node_name_mapping = node_name_mapping
        self.original_put_event: Any = None
        self.original_aput_event: Any = None

    def __enter__(self) -> None:
        """Enter the context and start translating events."""
        self.original_put_event = self.manager.put_event
        self.original_aput_event = self.manager.aput_event
        self.manager.put_event = self._translate_and_put  # type: ignore[method-assign]
        self.manager.aput_event = self._translate_and_aput  # type: ignore[method-assign]

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        exc_traceback: types.TracebackType | None,
    ) -> None:
        """Exit the context and restore original event sending."""
        self.manager.put_event = self.original_put_event  # type: ignore[method-assign]
        self.manager.aput_event = self.original_aput_event  # type: ignore[method-assign]

    def _translate_event(self, event: Any) -> Any:
        """Translate node names in an event.

        Args:
            event: The event to potentially translate

        Returns:
            The translated event, or the original if no translation needed
        """
        # Handle wrapped events (like ExecutionGriptapeNodeEvent)
        wrapped_event = getattr(event, "wrapped_event", None)
        if wrapped_event is not None:
            payload = getattr(wrapped_event, "payload", None)
            if payload is not None:
                translated_payload = self._translate_payload(payload)
                if translated_payload is not payload:
                    # Create a new wrapped event with the translated payload
                    translated_event = self._create_translated_wrapped_event(event, translated_payload)
                    if translated_event is not None:
                        return translated_event

        # Check if event has node_name attribute and needs translation
        if hasattr(event, "node_name"):
            node_name = event.node_name
            if node_name in self.node_name_mapping:
                # Create a copy of the event with the translated node name
                return self._copy_event_with_translated_name(event)

        return event

    def _translate_and_put(self, event: Any, *, coalesce_key: Hashable | None = None) -> None:
        """Translate node names in events and put them in the queue (sync version).

        Args:
            event: The event to potentially translate and send
            coalesce_key: Passed through to `put_event` unchanged
        """
        translated_event = self._translate_event(event)
        self.original_put_event(translated_event, coalesce_key=coalesce_key)

    async def _translate_and_aput(self, event: Any) -> None:
        """Translate node names in events and put them in the queue (async version).

        Args:
            event: The event to potentially translate and send
        """
        translated_event = self._translate_event(event)
        await self.original_aput_event(translated_event)

    def _translate_payload(self, payload: Any) -> Any:
        """Translate node names in a payload.

        Handles both single node_name and involved_nodes list.

        Args:
            payload: The payload to translate

        Returns:
            A new payload with translated names, or the original if no translation needed
        """
        # Handle involved_nodes list (e.g., InvolvedNodesEvent)
        involved_nodes = getattr(payload, "involved_nodes", None)
        if involved_nodes is not None and isinstance(involved_nodes, list):
            translated_nodes: list[str] = []
            any_translated = False
            for node_name in involved_nodes:
                if node_name in self.node_name_mapping:
                    translated_nodes.append(self.node_name_mapping[node_name])
                    any_translated = True
                else:
                    translated_nodes.append(node_name)
            # Only create new payload if something was translated
            if any_translated:
                return self._copy_payload_with_translated_involved_nodes(payload, translated_nodes)

        # Handle single node_name
        node_name = getattr(payload, "node_name", None)
        if node_name is not None and node_name in self.node_name_mapping:
            return self._copy_payload_with_translated_node_name(payload, self.node_name_mapping[node_name])

        return payload

    def _copy_payload_with_translated_involved_nodes(self, payload: Any, translated_nodes: list[str]) -> Any:
        """Create a copy of a payload with translated involved_nodes.

        Args:
            payload: The payload to copy
            translated_nodes: The translated list of node names

        Returns:
            A new payload instance with translated involved_nodes
        """
        payload_class = type(payload)

        if hasattr(payload, "model_dump"):
            payload_dict = payload.model_dump()
        elif hasattr(payload, "__dict__"):
            payload_dict = payload.__dict__.copy()
        else:
            return payload

        payload_dict["involved_nodes"] = translated_nodes

        try:
            return payload_class(**payload_dict)
        except Exception:
            return payload

    def _copy_payload_with_translated_node_name(self, payload: Any, translated_name: str) -> Any:
        """Create a copy of a payload with a translated node_name.

        Args:
            payload: The payload to copy
            translated_name: The translated node name

        Returns:
            A new payload instance with translated node_name
        """
        payload_class = type(payload)

        if hasattr(payload, "model_dump"):
            payload_dict = payload.model_dump()
        elif hasattr(payload, "__dict__"):
            payload_dict = payload.__dict__.copy()
        else:
            return payload

        payload_dict["node_name"] = translated_name

        try:
            return payload_class(**payload_dict)
        except Exception:
            return payload

    def _create_translated_wrapped_event(self, event: Any, translated_payload: Any) -> Any | None:
        """Create a new wrapped event with a translated payload.

        Args:
            event: The original wrapped event (e.g., ExecutionGriptapeNodeEvent)
            translated_payload: The translated payload

        Returns:
            A new wrapped event with the translated payload, or None if creation fails
        """
        wrapped_event = getattr(event, "wrapped_event", None)
        if wrapped_event is None:
            return None

        # A copy keeps which fields were set, so an event built without `open_workflow_id` still
        # gets the bound workflow's (`_name_bound_workflow`).
        new_wrapped = wrapped_event.model_copy(update={"payload": translated_payload})

        # Create new outer event with new wrapped_event
        event_class = type(event)
        try:
            return event_class(wrapped_event=new_wrapped)
        except Exception:
            return None

    def _copy_event_with_translated_name(self, event: Any) -> Any:
        """Create a copy of an event with the node name translated to the original name.

        Args:
            event: The event to copy and translate

        Returns:
            A new event instance with the translated node name
        """
        # Get the original node name from the mapping
        node_name = event.node_name
        original_node_name = self.node_name_mapping[node_name]

        # Get the event class
        event_class = type(event)

        # Create a dict of all event attributes
        if hasattr(event, "model_dump"):
            event_dict = event.model_dump()
        elif hasattr(event, "__dict__"):
            event_dict = event.__dict__.copy()
        else:
            # Can't copy this event, return as-is
            return event

        # Replace the node name with the original name
        event_dict["node_name"] = original_node_name

        # Create a new event instance with the translated name
        try:
            return event_class(**event_dict)
        except Exception:
            # If we can't create a new instance, return the original
            return event


def read_forwarded_result(request: RequestPayload, response_payload: dict) -> ResultPayload:
    """The result payload a forwarded request's raw reply carries."""
    result_type_name = response_payload.get("result_type")
    result_data = response_payload.get("result", {})

    if not result_type_name:
        msg = f"Forwarded response for {type(request).__name__} missing 'result_type'."
        raise RuntimeError(msg)

    resolved_result_type = PayloadRegistry.get_type(result_type_name)
    if resolved_result_type is None:
        msg = f"Forwarded response 'result_type' is not registered: {result_type_name}"
        raise RuntimeError(msg)

    return cast("ResultPayload", converters.engine.structure(result_data, resolved_result_type))
