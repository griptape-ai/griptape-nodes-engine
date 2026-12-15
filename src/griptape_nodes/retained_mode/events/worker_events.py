from dataclasses import dataclass, field
from typing import Any, Literal

from griptape_nodes.retained_mode.events.base_events import (
    RequestPayload,
    ResultPayloadFailure,
    ResultPayloadSuccess,
    SkipTheLineMixin,
    WorkflowNotAlteredMixin,
)
from griptape_nodes.retained_mode.events.payload_registry import PayloadRegistry
from griptape_nodes.retained_mode.file_metadata.provenance import ProvenanceContent, ProvenanceWriteDetails
from griptape_nodes.retained_mode.managers.artifact_capture import ProvenanceCapturePlan
from griptape_nodes.serialization.values import Value


class WorkerGoneError(Exception):
    """Raised at whatever was awaiting a worker's reply, once that worker will never send one.

    Carries the reason the worker went away, written where it is known -- a library reload and a
    process that stopped are different stories and only their own call sites can tell them. Raised rather than
    cancelling the awaiting task, so a CancelledError keeps its single meaning: the flow was
    cancelled.

    Lives here, with the worker protocol's payloads, because both the manager that raises it and
    the manager that turns it into a node failure import it at runtime, and events are the leaf of
    the import graph.
    """


@dataclass
@PayloadRegistry.register
class StartWorkerRequest(RequestPayload):
    """Internal request to spawn a worker subprocess for a library that requires one.

    Sent by LibraryManager when a worker-delegated library finishes loading on the
    orchestrator. WorkerManager handles this by waiting for an active session then
    spawning the worker subprocess.

    Args:
        library_name: The library the worker will serve, or None for the general-purpose worker,
            which serves no single library and runs the nodes of Isolated Execution groups.
    """

    library_name: str | None
    broadcast_result: bool = field(default=False, kw_only=True)


@dataclass
@PayloadRegistry.register
class StartWorkerResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """Worker spawn was successfully scheduled."""


@dataclass
@PayloadRegistry.register
class StartWorkerResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """Worker spawn could not be scheduled."""


@dataclass
@PayloadRegistry.register
class StartWorkerForEngineRequest(RequestPayload):
    """Sent by the artist's engine to the engine its distribution settings assign a library to.

    That engine starts the library's worker as its own child process, under `worker_engine_id`. It
    carries the worker's traffic to the artist's engine, and reports with
    `ReportRemoteWorkerReadyRequest` once the worker has loaded the library.

    Args:
        library_name: The library the worker will serve.
        worker_engine_id: Names the worker, chosen by the artist's engine so it can recognize the
            worker's reports, and stop it, before this request is answered.
    """

    library_name: str
    worker_engine_id: str
    broadcast_result: bool = field(default=False, kw_only=True)


@dataclass
@PayloadRegistry.register
class StartWorkerForEngineResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The engine started the worker."""


@dataclass
@PayloadRegistry.register
class StartWorkerForEngineResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The engine did not start the worker.

    Args:
        session_unknown: The session that asked registered without naming the library, as after its
            settings changed. It may register and ask again. A session that never registered is
            refused before the request is handled.
        at_capacity: This engine already runs as many workers for other engines as it allows. It may
            ask again later.
    """

    session_unknown: bool = False
    at_capacity: bool = False


@dataclass
@PayloadRegistry.register
class OfferSessionForWorkersRequest(RequestPayload):
    """Sent by the artist's engine to another engine before asking it to start any worker.

    Sent once per session for each engine the distribution settings assign a library to. That
    engine registers the session of the engine that sent it, which the workers it starts for it
    join. It refuses a session whose engine version differs from its own, because the wire shape of
    every event is tied to the engine build, and refuses each library whose version differs or
    that it does not have.

    Args:
        schema_version: The version of the distributed execution contract the artist's engine speaks.
        engine_version: The artist's engine version.
        library_versions: The version of each library the artist's engine will send to that engine.
        static_server_base_url: Where the artist's engine serves the shared workspace, so the asset
            URLs its workers mint are ones the artist's editor can open.
    """

    schema_version: str
    engine_version: str
    library_versions: dict[str, str]
    static_server_base_url: str | None = None
    broadcast_result: bool = field(default=False, kw_only=True)


@dataclass
@PayloadRegistry.register
class OfferSessionForWorkersResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The engine accepted the artist's session.

    Args:
        engine_id: The ID of the engine that accepted it, so the artist's engine can tell it reached
            the engine its distribution settings name.
        refused_libraries: Each library it will not start workers for, with the reason.
    """

    engine_id: str = ""
    refused_libraries: dict[str, str] = field(default_factory=dict)


@dataclass
@PayloadRegistry.register
class OfferSessionForWorkersResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The engine refused the artist's session, and will start no workers for it."""


@dataclass
@PayloadRegistry.register
class WithdrawSessionOfferRequest(RequestPayload):
    """Sent by the artist's engine to each engine it offered its session to, once it is done with them.

    Sent when the artist's engine resets its workers, as when its session ends or it shuts down. The
    other engine forgets every session the sender offered and stops the
    workers it runs for them, as it does when the connection to the sender is lost.
    """

    broadcast_result: bool = field(default=False, kw_only=True)


@dataclass
@PayloadRegistry.register
class WithdrawSessionOfferResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The engine forgot the sender's sessions."""


@dataclass
@PayloadRegistry.register
class StopWorkerForEngineRequest(RequestPayload):
    """Sent by the artist's engine to the engine it asked to start a worker, to stop that worker.

    Sent when the start is withdrawn after it was sent, as when the library is reset while the
    other engine has not answered yet. That engine reports the exit with `ReportWorkerExitedRequest`.

    Args:
        worker_engine_id: The worker to stop, as named in the `StartWorkerForEngineRequest`. Only
            the engine that started it may stop it.
    """

    worker_engine_id: str
    broadcast_result: bool = field(default=False, kw_only=True)


@dataclass
@PayloadRegistry.register
class StopWorkerForEngineResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The engine stopped the worker, or was not running it."""


@dataclass
@PayloadRegistry.register
class StopWorkerForEngineResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The engine could not stop the worker."""


@dataclass
@PayloadRegistry.register
class ReportWorkerExitedRequest(RequestPayload):
    """Sent by an engine to the artist's engine whenever a worker it runs for that artist exits.

    Sent for every exit, whatever ended the worker, so the artist's engine settles a start that
    never registered and removes a registered worker at once.

    Args:
        worker_engine_id: The worker that exited, as named in the `StartWorkerForEngineRequest`.
        exit_code: The worker process's exit code.
        reason: "stopped" when the engine stopped the worker on purpose, as when it shuts down or a
            new start replaces it, so the worker may be started again. "exited" when the worker
            ended on its own, as when it crashes or fails to start.
        details: Why the engine refused the worker once it started, such as an engine version that does
            not match, phrased to follow "Failed because". None when it did not refuse it.
    """

    worker_engine_id: str
    exit_code: int
    reason: Literal["stopped", "exited"]
    details: str | None = None
    broadcast_result: bool = field(default=False, kw_only=True)


@dataclass
@PayloadRegistry.register
class ReportWorkerExitedResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The artist's engine recorded the exit."""


@dataclass
@PayloadRegistry.register
class ReportWorkerExitedResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The exit was reported by an engine other than the one running the worker."""


@dataclass
@PayloadRegistry.register
class AcquireLeaseRequest(RequestPayload):
    """Sent by the artist's engine to the engine whose worker will run a run's nodes, before sending the first of them.

    That engine runs one run at a time, its own and other engines' alike, in the order they asked. It
    answers once the lease holds it: at once while it is free, otherwise when the runs ahead end. While
    the lease waits, it reports its place in line with `ReportPlaceInLineRequest`. The lease holds that
    engine until `ReleaseLeaseRequest` releases it, so the run's later nodes there ask for nothing more.

    Args:
        lease_id: Names this lease, in `ReleaseLeaseRequest`, `ReportPlaceInLineRequest`, and on each
            `ExecuteNodeRequest` sent under it.
        run_id: The run the lease is for, or None for a node run on its own, which has a lease of its own.
    """

    lease_id: str
    run_id: str | None
    broadcast_result: bool = field(default=False, kw_only=True)


@dataclass
@PayloadRegistry.register
class AcquireLeaseResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The lease holds the engine, and nodes may be sent under it."""


@dataclass
@PayloadRegistry.register
class AcquireLeaseResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The engine will not run the run's nodes."""


@dataclass
@PayloadRegistry.register
class ReleaseLeaseRequest(RequestPayload):
    """Sent by the artist's engine once it is done with a lease, so that engine serves the next run.

    Sent when the lease's run ends, or, for a node run on its own, when the node ends, however either
    ends. A lease still waiting in line leaves it.

    Args:
        lease_id: The `lease_id` of the lease's `AcquireLeaseRequest`.
    """

    lease_id: str
    broadcast_result: bool = field(default=False, kw_only=True)


@dataclass
@PayloadRegistry.register
class ReleaseLeaseResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The engine no longer holds itself for the lease."""


@dataclass
@PayloadRegistry.register
class ReportPlaceInLineRequest(RequestPayload):
    """Sent by an engine to the artist's engine while one of its leases waits there, each time its place changes.

    Sent once more with position 0 when the lease stops waiting.

    Args:
        lease_id: The `lease_id` of the waiting lease's `AcquireLeaseRequest`.
        position: The lease's place in line, 1 being next, or 0 once it no longer waits.
    """

    lease_id: str
    position: int
    broadcast_result: bool = field(default=False, kw_only=True)


@dataclass
@PayloadRegistry.register
class ReportPlaceInLineResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The artist's engine passed the place in line on."""


@dataclass
@PayloadRegistry.register
class RemoteWorkerSecretResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The artist's engine's answer to a secret read from a worker another engine runs for it, when its policy decides it.

    Answers a `GetSecretValueRequest`. The engine running the worker turns it into the secret's value.

    Args:
        value: The value, or None for no value.
        from_serving_engine: Use the serving engine's own value for that secret instead.
    """

    value: str | None = field(default=None, repr=False)
    from_serving_engine: bool = False


@dataclass
class LibraryLoadReport:
    """How one library loaded in a worker, as the worker saw it."""

    library_name: str
    fitness: str
    problem_details: str | None = None


@dataclass
class GeneralPurposeWorkerReady:
    """That a general-purpose worker has loaded its libraries, as it told its orchestrator."""


@dataclass
@PayloadRegistry.register
class GetCommittedProjectRequest(RequestPayload):
    """Sent by a library's worker to the engine it works for, to learn which project to be on.

    Answered with the project of that engine's last activation that committed, not one mid-switch.
    """

    broadcast_result: bool = field(default=False, kw_only=True)


@dataclass
@PayloadRegistry.register
class GetCommittedProjectResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The project the engine is on.

    Args:
        project_id: Its opaque id, SYSTEM_DEFAULTS_KEY for system defaults.
    """

    project_id: str


@dataclass
@PayloadRegistry.register
class ReportRemoteWorkerReadyRequest(RequestPayload):
    """Sent by an engine to the artist's engine once a worker it runs for that artist has loaded its library.

    Args:
        worker_engine_id: The worker, as named in the `StartWorkerForEngineRequest`.
        libraries: Every library that loaded in the worker, including the ones its library depends on.
    """

    worker_engine_id: str
    libraries: list[LibraryLoadReport] = field(default_factory=list)
    broadcast_result: bool = field(default=False, kw_only=True)


@dataclass
@PayloadRegistry.register
class ReportRemoteWorkerReadyResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The artist's engine took the worker into service.

    Args:
        records_provenance: Whether the artist's engine records provenance for the files the worker
            saves, which the worker then forwards to it.
    """

    records_provenance: bool = False


@dataclass
@PayloadRegistry.register
class ReportRemoteWorkerReadyResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The artist's engine did not ask for that worker, so the engine running it should stop it."""


@dataclass
@PayloadRegistry.register
class ExecuteNodeOnRemoteWorkerRequest(RequestPayload):
    """Sent by the artist's engine to the engine that runs a library's worker for it, to run one node there.

    That engine runs the node only while the lease it was sent under holds that engine, and answers once
    every event the worker sent while running it has reached the artist's engine.

    Args:
        worker_engine_id: The worker to run it on, as named in the `StartWorkerForEngineRequest`.
        lease_id: The lease, on the engine that runs the worker, the node is sent under.
        execute_node: The `ExecuteNodeRequest`, as the wire envelope a worker's channel carries.
    """

    worker_engine_id: str
    lease_id: str
    execute_node: dict[str, Any]
    broadcast_result: bool = field(default=False, kw_only=True)


@dataclass
@PayloadRegistry.register
class ExecuteNodeOnRemoteWorkerResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The worker answered the node, successfully or not.

    Args:
        result: The worker's result for the `ExecuteNodeRequest`, as the wire carries it.
    """

    result: dict[str, Any]


@dataclass
@PayloadRegistry.register
class ExecuteNodeOnRemoteWorkerResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The node did not reach the worker, or the worker went away before answering it.

    Args:
        worker_gone: The worker is gone, so nothing more sent to it will be answered.
    """

    worker_gone: bool = False


@dataclass
@PayloadRegistry.register
class SendToRemoteWorkerRequest(RequestPayload):
    """Sent by the artist's engine to the engine that runs a library's worker for it, to pass it a request.

    Args:
        worker_engine_id: The worker, as named in the `StartWorkerForEngineRequest`.
        request: The request, as the wire envelope a worker's channel carries.
        await_reply: Whether to answer with the worker's result, rather than once the request is sent.
    """

    worker_engine_id: str
    request: dict[str, Any]
    await_reply: bool = False
    broadcast_result: bool = field(default=False, kw_only=True)


@dataclass
@PayloadRegistry.register
class SendToRemoteWorkerResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The request reached the worker.

    Args:
        result: The worker's result, as the wire carries it, when the reply was awaited.
    """

    result: dict[str, Any] | None = None


@dataclass
@PayloadRegistry.register
class SendToRemoteWorkerResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The request did not reach the worker, or the worker went away before answering it.

    Args:
        worker_gone: The worker is gone, so nothing more sent to it will be answered.
    """

    worker_gone: bool = False


@dataclass
@PayloadRegistry.register
class DeliverWorkerEventsRequest(RequestPayload):
    """Sent by an engine to the artist's engine with what a worker it runs for that artist sent the editor.

    The events go in the order the worker sent them, one batch at a time per worker. The artist's engine
    acts on them as it does on its own worker's.

    Args:
        worker_engine_id: The worker, as named in the `StartWorkerForEngineRequest`.
        events: The worker's one-way channel bodies, as it sent them.
    """

    worker_engine_id: str
    events: list[dict[str, Any]] = field(default_factory=list)
    broadcast_result: bool = field(default=False, kw_only=True)


@dataclass
@PayloadRegistry.register
class DeliverWorkerEventsResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The artist's engine took the events."""


@dataclass
@PayloadRegistry.register
class DeliverWorkerEventsResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The events came from an engine that does not run that worker for this one."""


@dataclass
@PayloadRegistry.register
class DecideWorkerCheckpointRequest(RequestPayload):
    """Sent by an engine to the artist's engine to decide an authorization checkpoint a worker it runs for that artist reached.

    The artist's engine decides it with its own authorization hooks, as for its own worker.

    Args:
        worker_engine_id: The worker, as named in the `StartWorkerForEngineRequest`.
        checkpoint: The `AuthorizationCheckpoint`, as the worker sent it.
    """

    worker_engine_id: str
    checkpoint: dict[str, Any]
    broadcast_result: bool = field(default=False, kw_only=True)


@dataclass
@PayloadRegistry.register
class DecideWorkerCheckpointResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The artist's engine decided the checkpoint.

    Args:
        denial: The `CheckpointDenial`, as the wire carries it, or None when the checkpoint is allowed.
    """

    denial: dict[str, Any] | None = None


@dataclass
@PayloadRegistry.register
class DecideWorkerCheckpointResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The checkpoint came from an engine that does not run that worker for this one, so it is denied."""


@dataclass
@PayloadRegistry.register
class DropLibraryNamedLocalObjectsRequest(RequestPayload, SkipTheLineMixin):
    """Sent to a worker to release what its libraries keep between runs, such as a loaded model.

    Sent by an engine that runs nodes for other engines, as it passes from one engine's run to another's,
    so the incoming run has the GPU to itself. Values the engine parked for a node's parameters stay: a
    later node of the same run may still need them, and nothing could rebuild them.
    """


@dataclass
@PayloadRegistry.register
class DropLibraryNamedLocalObjectsResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The worker released what its libraries kept between runs."""


@dataclass
@PayloadRegistry.register
class DropLibraryNamedLocalObjectsResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The worker failed while releasing what its libraries kept between runs."""


@dataclass
class ForwardedArtifactPath:
    """A file a worker saved, in the forms the engine it works for can turn into a path of its own.

    Args:
        path: The absolute path the worker wrote to, as the worker's computer names it.
        macro_path: The path's macro form, such as `{outputs}/hero.png`, when it is inside a project
            directory. Another computer resolves it to its own path to the same file.
        machine: The network name of the worker's computer, which a record names when the worker is
            on another computer. It never decides whether the worker is: two computers can share a name.
    """

    path: str
    macro_path: str | None
    machine: str


@dataclass
class ForwardedWriteFacts:
    """What a worker's write pipeline knows about a file it saved, as `ArtifactWriteFacts` holds it there.

    Args:
        artifact: The file the worker saved.
        content_hash: The hash of the bytes that landed on disk.
        size_bytes: How many bytes landed.
        host_engine_name: The name of the engine that started the worker, as its hello reply gave
            it when the worker started. For a worker on another computer, that engine is the one a
            record says ran the node.
        extension_coerced_from: The extension the save asked for, when the bytes forced another.
    """

    artifact: ForwardedArtifactPath
    content_hash: str
    size_bytes: int
    host_engine_name: str
    extension_coerced_from: str | None = None


@dataclass
@PayloadRegistry.register
class PlanForwardedCaptureRequest(RequestPayload):
    """Sent by a library's worker before it saves a file, to plan the provenance record for it.

    Handled by the engine the worker works for, which asks its artifact capture hook in the workflow
    the request names. Only that engine's workers may send it.

    Args:
        provenance: What the save's request said about the node that made the file.
        artifact: The file the worker is about to save.
    """

    provenance: ProvenanceContent
    artifact: ForwardedArtifactPath
    broadcast_result: bool = field(default=False, kw_only=True)


@dataclass
@PayloadRegistry.register
class PlanForwardedCaptureResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The plan for the save's record.

    Args:
        plan: The plan, or None when the save records nothing.
    """

    plan: ProvenanceCapturePlan | None


@dataclass
@PayloadRegistry.register
class PlanForwardedCaptureResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The record could not be planned, so the worker fails the save before any bytes move."""


@dataclass
@PayloadRegistry.register
class CaptureForwardedSaveRequest(RequestPayload):
    """Sent by a library's worker once a file it saves is ready to be recorded, to write its provenance record.

    Refused unless the same worker planned `record_id` and it is not yet captured or rolled back. A
    capture that fails removes whatever record it wrote before answering.

    Args:
        record_id: The `record_id` of the plan `PlanForwardedCaptureRequest` answered with.
        provenance: What the save's request said about the node that made the file, as the save
            resolved it for the path it wrote.
        facts: What the worker's write pipeline knows about the file.
        node_values: The parameter values of the worker's copy of the node that made the file, which
            the record uses in place of the older ones on the node in the workflow. None when the
            save names no node, so the record uses the workflow's.
    """

    record_id: str
    provenance: ProvenanceContent
    facts: ForwardedWriteFacts
    node_values: dict[str, Value] | None = None
    broadcast_result: bool = field(default=False, kw_only=True)


@dataclass
@PayloadRegistry.register
class CaptureForwardedSaveResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The save's record was written, or the hook recorded nothing for it.

    Args:
        details: What the record says about the save, or None when nothing was recorded.
    """

    details: ProvenanceWriteDetails | None


@dataclass
@PayloadRegistry.register
class CaptureForwardedSaveResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The record could not be written, so the worker fails the save. `result_details` says why, for the artist.

    The engine has already removed whatever the capture wrote, so the worker's
    `RollbackForwardedCaptureRequest` for this save finds nothing to remove.
    """


@dataclass
@PayloadRegistry.register
class RollbackForwardedCaptureRequest(RequestPayload):
    """Sent by a library's worker when a save whose record was captured does not keep its file, to remove the record.

    Refused when another worker planned `record_id`, and removes nothing when this engine keeps no
    plan for it. A capture still running is waited for, and one not yet handled is refused when it
    arrives, so the record is removed whichever comes first.

    Args:
        record_id: The `record_id` of the plan the capture was made under.
    """

    record_id: str
    broadcast_result: bool = field(default=False, kw_only=True)


@dataclass
@PayloadRegistry.register
class RollbackForwardedCaptureResultSuccess(WorkflowNotAlteredMixin, ResultPayloadSuccess):
    """The record is gone, or was never written."""


@dataclass
@PayloadRegistry.register
class RollbackForwardedCaptureResultFailure(WorkflowNotAlteredMixin, ResultPayloadFailure):
    """The record could not be removed."""
