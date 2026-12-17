"""End-to-end tests for the behaviors a heavy library needs when it executes in a worker.

The minimal fixtures proved routing and isolation. These prove the things a real library
(diffusers, advanced media) actually does all day, each of which has its own way of breaking
across a process boundary:

- saving media and handing back a URL that outlives the worker that wrote it
- reading engine state through requests rather than local managers
- streaming progress and using the yield-a-callable pattern
- chaining serializable values across several nodes, each hop crossing the boundary
- converters, validators, and dynamic parameters, which run on the orchestrator's real class

Run against the ``worker_behavior_library`` fixture, in both roles: the orchestrator (where
nodes are instantiated and edited) and a worker (where ``process`` runs). The worker is a second
engine in this process (``tests.simulated_worker``): the orchestrator's node is sent to it the way
a real worker is sent one, it loads a copy into its own graph, and the requests the copy makes while
it runs are forwarded back.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from PIL import Image, PngImagePlugin

from griptape_nodes.common.macro_parser import ParsedMacro
from griptape_nodes.exe_types.local_objects import is_reference
from griptape_nodes.files.file import File
from griptape_nodes.files.file_sequence import FileSequenceDestination
from griptape_nodes.node_library.library_registry import LibraryRegistry
from griptape_nodes.retained_mode.engine import current_engine
from griptape_nodes.retained_mode.events import converters
from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete
from griptape_nodes.retained_mode.events.artifact_events import (
    RegisterArtifactProviderRequest,
    RegisterArtifactProviderResultSuccess,
)
from griptape_nodes.retained_mode.events.base_events import EventRequest, ResultPayloadFailure
from griptape_nodes.retained_mode.events.config_events import GetConfigValueRequest, GetConfigValueResultSuccess
from griptape_nodes.retained_mode.events.connection_events import (
    CreateConnectionRequest,
    CreateConnectionResultSuccess,
)
from griptape_nodes.retained_mode.events.execution_events import (
    ContinueExecutionStepRequest,
    ContinueExecutionStepResultSuccess,
    ExecuteNodeRequest,
    ExecuteNodeResultSuccess,
    ResolveNodeRequest,
    ResolveNodeResultSuccess,
    StartFlowFromNodeRequest,
    StartFlowFromNodeResultSuccess,
    StartFlowRequest,
    StartFlowResultSuccess,
)
from griptape_nodes.retained_mode.events.flow_events import (
    CreateFlowRequest,
    CreateFlowResultSuccess,
    ExtractFlowCommandsFromImageMetadataRequest,
    ExtractFlowCommandsFromImageMetadataResultSuccess,
    SerializedFlowCommands,
    SerializeFlowToCommandsRequest,
)
from griptape_nodes.retained_mode.events.library_events import (
    RegisterLibraryFromFileRequest,
    RegisterLibraryFromFileResultSuccess,
)
from griptape_nodes.retained_mode.events.node_events import CreateNodeRequest, CreateNodeResultSuccess
from griptape_nodes.retained_mode.events.os_events import ReadFileRequest, WriteFileRequest
from griptape_nodes.retained_mode.events.parameter_events import (
    AddParameterToNodeRequest,
    AddParameterToNodeResultSuccess,
    RemoveParameterFromNodeRequest,
    SetParameterValueRequest,
    SetParameterValueResultSuccess,
)
from griptape_nodes.retained_mode.events.project_events import ActivateWorkspaceProjectRequest, MacroPath
from griptape_nodes.retained_mode.file_metadata.workflow_metadata import collect_workflow_metadata
from griptape_nodes.retained_mode.managers.artifact_providers.image import ImageArtifactProvider
from griptape_nodes.retained_mode.managers.event_manager import WorkerRequestGateDecision
from griptape_nodes.servers.static import ORCHESTRATOR_STATIC_SERVER_BASE_URL_ENV
from griptape_nodes.testing.libraries import WORKER_BEHAVIOR_LIBRARY_NAME, materialize_worker_behavior_library
from tests.simulated_worker import SimulatedWorker, sent_from_open_workflow, simulated_worker

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from griptape_nodes.exe_types.node_types import BaseNode
    from griptape_nodes.retained_mode.engine import Engine


_CANVAS_FLOW_NAME = "worker_behavior_canvas"


@pytest.fixture(autouse=True)
def _register_library(tmp_path: Path) -> None:
    library_json = materialize_worker_behavior_library(tmp_path)
    result = current_engine().handle_request(RegisterLibraryFromFileRequest(file_path=str(library_json)))
    assert isinstance(result, RegisterLibraryFromFileResultSuccess), getattr(result, "result_details", result)


@pytest.fixture
def worker() -> Iterator[SimulatedWorker]:
    """A worker, with an engine of its own, that every node of the library this engine runs is sent to."""
    with simulated_worker(current_engine(), WORKER_BEHAVIOR_LIBRARY_NAME) as simulated:
        yield simulated


def _make(node_type: str, name: str) -> BaseNode:
    """Create a node directly, for tests that only execute it."""
    node = LibraryRegistry.create_node(
        node_type=node_type, name=name, specific_library_name=WORKER_BEHAVIOR_LIBRARY_NAME
    )
    if not current_engine().context_manager.has_current_workflow():
        current_engine().context_manager.push_workflow(workflow_name=f"wf_{name}")
    current_engine().object_manager.add_object_by_name_in(current_engine().current_workflow(), name, node)
    return node


def _make_in_flow(node_type: str, name: str) -> BaseNode:
    """Create a node inside a real flow, the one canvas every node of a test shares.

    Editing a parameter unresolves downstream nodes, which needs a parent flow, so anything
    exercising value hooks has to go through the normal creation path.
    """
    engine = current_engine()
    if not engine.context_manager.has_current_workflow():
        engine.context_manager.push_workflow(workflow_name="worker_behavior_workflow")
    if engine.object_manager.attempt_get_object_by_name(_CANVAS_FLOW_NAME) is None:
        flow_result = engine.handle_request(
            CreateFlowRequest(parent_flow_name=None, flow_name=_CANVAS_FLOW_NAME, set_as_new_context=False)
        )
        assert isinstance(flow_result, CreateFlowResultSuccess), flow_result
    create_result = engine.handle_request(
        CreateNodeRequest(
            node_type=node_type,
            specific_library_name=WORKER_BEHAVIOR_LIBRARY_NAME,
            node_name=name,
            override_parent_flow_name=_CANVAS_FLOW_NAME,
        )
    )
    assert isinstance(create_result, CreateNodeResultSuccess), getattr(create_result, "result_details", create_result)
    return engine.node_manager.get_node_by_name(create_result.node_name)


def _make_nested_writer(engine: Engine) -> str:
    flow = engine.handle_request(CreateFlowRequest(parent_flow_name=_CANVAS_FLOW_NAME, flow_name="Nested"))
    assert isinstance(flow, CreateFlowResultSuccess), flow.result_details
    created = engine.handle_request(
        CreateNodeRequest(
            node_type="WriteWorkflowPngNode",
            specific_library_name=WORKER_BEHAVIOR_LIBRARY_NAME,
            node_name="NestedWriter",
            override_parent_flow_name=flow.flow_name,
        )
    )
    assert isinstance(created, CreateNodeResultSuccess), created.result_details
    return flow.flow_name


async def _execute(node_type: str, name: str, **parameter_values: object) -> ExecuteNodeResultSuccess:
    engine = current_engine()
    request = ExecuteNodeRequest(
        node_name=name,
        parameter_values=dict(parameter_values),
        node_metadata={"node_type": node_type, "library": WORKER_BEHAVIOR_LIBRARY_NAME},
    )
    result = await engine.current_workflow().ahandle_request(sent_from_open_workflow(request, engine))
    assert isinstance(result, ExecuteNodeResultSuccess), getattr(result, "result_details", result)
    return result


class TestMediaFromAWorker:
    """Where a worker's asset URLs point, which decides whether they survive the worker.

    Both branches below reach the same place, and BOTH are needed. An earlier version of this
    class tested only the env-var branch, with a payload carrying no URL -- a state the real
    host never produces, because it starts a static server for every role and announces it.
    So the assertion passed while a live worker still advertised its own ephemeral port. A
    precondition no caller can produce proves nothing about the caller.
    """

    @pytest.mark.asyncio
    async def test_worker_adopts_the_url_the_host_announces(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The live path: the host resolves the orchestrator's server and rides it on the payload."""
        monkeypatch.delenv(ORCHESTRATOR_STATIC_SERVER_BASE_URL_ENV, raising=False)
        orchestrator_url = "http://localhost:8124"
        static_files_manager = current_engine().static_files_manager
        static_files_manager._static_server_base_url = None
        static_files_manager.on_app_initialization_complete(
            AppInitializationComplete(is_worker=True, static_server_base_url=orchestrator_url)
        )

        assert static_files_manager.static_server_base_url == orchestrator_url

    @pytest.mark.asyncio
    async def test_worker_falls_back_to_the_spawn_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The fallback: a host that spawns a worker without announcing a server.

        WorkerManager puts the orchestrator's URL on the spawn environment, so a worker whose
        host stays silent still has somewhere durable to point.
        """
        # Deliberately NOT the static server's default port: an earlier version of this test
        # used 8124, and a broken adoption gate passed it anyway because the fallback branch
        # produced the same default URL by coincidence.
        orchestrator_url = "http://localhost:18125"
        monkeypatch.setenv(ORCHESTRATOR_STATIC_SERVER_BASE_URL_ENV, orchestrator_url)
        static_files_manager = current_engine().static_files_manager
        static_files_manager._static_server_base_url = None
        static_files_manager.on_app_initialization_complete(AppInitializationComplete(is_worker=True))

        assert static_files_manager.static_server_base_url == orchestrator_url

    def test_without_the_env_var_or_a_host_url_the_default_address_is_assumed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The engine serves nothing itself, so with no source it points where the host listens by default."""
        monkeypatch.delenv(ORCHESTRATOR_STATIC_SERVER_BASE_URL_ENV, raising=False)
        static_files_manager = current_engine().static_files_manager
        static_files_manager._static_server_base_url = None
        static_files_manager.on_app_initialization_complete(AppInitializationComplete())

        assert static_files_manager.static_server_base_url.startswith("http://")

    @pytest.mark.asyncio
    async def test_the_spawn_environment_outranks_the_hosts_own_announcement(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Both sources present, different values: the parent's durable server must win.

        This is the ordering, and it is load-bearing. The host announces a URL for every role, so
        checking the payload first made the environment branch unreachable -- leaving one repo's
        code as the only thing preventing a worker from advertising its own ephemeral port. With
        only one source set at a time, flipping the branches back passes.
        """
        orchestrator_url = "http://localhost:8124"
        worker_own_url = "http://localhost:59999"
        monkeypatch.setenv(ORCHESTRATOR_STATIC_SERVER_BASE_URL_ENV, orchestrator_url)
        static_files_manager = current_engine().static_files_manager
        static_files_manager._static_server_base_url = None
        static_files_manager.on_app_initialization_complete(
            AppInitializationComplete(is_worker=True, static_server_base_url=worker_own_url)
        )

        assert static_files_manager.static_server_base_url == orchestrator_url

    @pytest.mark.asyncio
    async def test_a_leaked_environment_variable_does_not_redirect_an_orchestrator(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The env var only means something in a worker the orchestrator spawned.

        An orchestrator started from a shell where the variable leaked (an export left over
        from debugging, a stale wrapper script) must not silently point every asset URL it
        mints at an address nothing in this process controls.
        """
        monkeypatch.setenv(ORCHESTRATOR_STATIC_SERVER_BASE_URL_ENV, "http://localhost:4444")
        static_files_manager = current_engine().static_files_manager
        static_files_manager._static_server_base_url = None
        static_files_manager.on_app_initialization_complete(
            AppInitializationComplete(static_server_base_url="http://localhost:8124")
        )

        assert static_files_manager.static_server_base_url == "http://localhost:8124"

    @pytest.mark.asyncio
    async def test_media_bytes_are_written_and_a_url_returned(self) -> None:
        """Bytes stay local (they cannot cross the boundary); the URL is what travels."""
        _make("SaveMediaNode", "Media")

        result = await _execute("SaveMediaNode", "Media")

        url = result.parameter_output_values["url"]
        assert isinstance(url, str)
        assert url  # a real URL, not an empty default
        assert "Media.png" in url

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("worker")
    async def test_media_bytes_are_written_from_inside_a_worker(self) -> None:
        """The same save, in the role that actually performs it.

        Saving is the one capability a worker keeps local, and the storage driver reaches the
        workspace path to do it. The manager guard that stops NODE code reading divergent state
        must not fire on that: a worker shares the workspace on disk, so the read is correct, and
        refusing it left every worker unable to write a single file.
        """
        _make_in_flow("SaveMediaNode", "WorkerMedia")

        result = await _execute("SaveMediaNode", "WorkerMedia")

        assert "WorkerMedia.png" in result.parameter_output_values["url"]


class TestStateAccessFromAWorker:
    @pytest.mark.asyncio
    async def test_config_read_through_a_request_succeeds_in_a_worker(self, worker: SimulatedWorker) -> None:
        """The request path resolves for a node running in a worker, and the orchestrator answers it.

        The transport is stood in for; that forwarding works over the real wire is covered by
        test_worker_forwarding_reentrancy.py and by the real two-process verification.
        """
        _make_in_flow("ReadConfigNode", "Reader")

        result = await _execute("ReadConfigNode", "Reader", config_key="workspace_directory")

        # A real value came back, which means the request resolved rather than being blocked.
        assert result.parameter_output_values["config_value"]
        assert any(isinstance(request, GetConfigValueRequest) for request in worker.forwarded)

    def test_config_getter_forwards_from_a_worker(self) -> None:
        """Config and secrets must forward; file I/O must NOT.

        Config and secrets can differ between the two processes -- a worker's environment is
        frozen when it spawns -- so the guardrail's advice to use a request is only true if the
        request reaches the orchestrator.

        Files are the opposite, and the reason is concrete rather than philosophical. The
        workspace is shared on disk, so the local answer is already right; and forwarding
        actively corrupted it, because `content` is `str | bytes` and the wire form base64s
        bytes into a JSON string that cattrs resolves back to `str`. A path carrying macro
        variables could not be structured at all.
        """
        from griptape_nodes.app.worker_routing import LOCAL_ONLY_REQUEST_TYPES
        from griptape_nodes.retained_mode.events.config_events import GetConfigValueRequest
        from griptape_nodes.retained_mode.events.os_events import ReadFileRequest, WriteFileRequest
        from griptape_nodes.retained_mode.events.secrets_events import GetSecretValueRequest

        for request_type in (GetConfigValueRequest, GetSecretValueRequest):
            assert request_type not in LOCAL_ONLY_REQUEST_TYPES, request_type.__name__
        for request_type in (ReadFileRequest, WriteFileRequest):
            assert request_type in LOCAL_ONLY_REQUEST_TYPES, request_type.__name__

    def test_forwarding_a_file_write_would_corrupt_the_bytes(self) -> None:
        """Pin the mechanism, so nobody moves file I/O back into the forwarded set.

        This is the round trip `forward_to_orchestrator` performs on a result: unstructure to
        JSON, structure back. `content` is `str | bytes`, and the union resolves to `str`, so the
        bytes come back as mojibake rather than raising -- which is why the corruption was silent.
        """
        from griptape_nodes.retained_mode.events.os_events import WriteFileRequest

        converter = converters.engine

        original = b"\x89PNG\r\n\x1a\n\x00\xff\xfe"
        sent = json.loads(json.dumps(converter.unstructure(WriteFileRequest(file_path="x.png", content=original))))
        round_tripped = converter.structure(sent, WriteFileRequest).content

        assert round_tripped != original, "if this now round-trips, file I/O could safely forward"
        assert isinstance(round_tripped, str)


class TestStreamingAndAsyncResult:
    @pytest.mark.asyncio
    async def test_streaming_node_yields_work_and_accumulates_output(self) -> None:
        """The AsyncResult yield pattern (24 standard-library files use it) works here."""
        _make("StreamingNode", "Streamer")

        result = await _execute("StreamingNode", "Streamer")

        assert result.parameter_output_values["stream"] == "alphabetagamma"

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("worker")
    async def test_streaming_works_in_a_worker_too(self) -> None:
        _make_in_flow("StreamingNode", "WorkerStreamer")

        result = await _execute("StreamingNode", "WorkerStreamer")

        assert result.parameter_output_values["stream"] == "alphabetagamma"


class TestMultiHopChain:
    @pytest.mark.asyncio
    @pytest.mark.usefixtures("worker")
    async def test_three_hops_of_serializable_values(self) -> None:
        """Each hop's value round-trips through the orchestrator, as per-node dispatch requires."""
        for node_type, name in (
            ("ChainStartNode", "Start"),
            ("ChainMiddleNode", "Middle"),
            ("ChainEndNode", "End"),
        ):
            _make_in_flow(node_type, name)

        start = await _execute("ChainStartNode", "Start")
        middle = await _execute("ChainMiddleNode", "Middle", in_value=start.parameter_output_values["out"])
        end = await _execute("ChainEndNode", "End", in_value=middle.parameter_output_values["out"])

        assert end.parameter_output_values["final"] == "start->middle->end"


class TestSuccessFailureNodeRoutingInAWorker:
    """A `SuccessFailureNode` run in a worker must route like one run in-process.

    Regression test: `_execution_succeeded` is a plain attribute, not a parameter, so it never
    traveled back from the worker's copy. The orchestrator's copy stayed at the pre-run
    placeholder `validate_before_node_run` leaves it at and always routed down Failed, dead-ending
    the run whenever only Succeeded was wired.
    """

    @staticmethod
    def _wire_segment_to_next(engine: Engine, *, source_parameter_name: str) -> None:
        _make_in_flow("SucceedsNode", "Segment")
        _make_in_flow("ChainEndNode", "Next")
        connect_result = engine.handle_request(
            CreateConnectionRequest(
                source_node_name="Segment",
                source_parameter_name=source_parameter_name,
                target_node_name="Next",
                target_parameter_name="exec_in",
            )
        )
        assert isinstance(connect_result, CreateConnectionResultSuccess), connect_result

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("worker")
    async def test_succeeded_output_wired_runs_the_next_node(self) -> None:
        """A node that succeeds in a worker must still follow Succeeded, not dead-end on Failed."""
        engine = current_engine()
        self._wire_segment_to_next(engine, source_parameter_name="exec_out")

        with engine.context_manager.flow(_CANVAS_FLOW_NAME):
            run_result = await engine.ahandle_request(
                StartFlowRequest(flow_name=_CANVAS_FLOW_NAME, flow_node_name="Segment")
            )

        assert isinstance(run_result, StartFlowResultSuccess), run_result.result_details
        next_node = engine.node_manager.get_node_by_name("Next")
        assert next_node.parameter_output_values.get("final") == "->end"

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("worker")
    async def test_failed_output_wired_does_not_run_the_next_node(self) -> None:
        """A node that succeeds in a worker must not also follow Failed when only Failed is wired."""
        engine = current_engine()
        self._wire_segment_to_next(engine, source_parameter_name="failure")

        with engine.context_manager.flow(_CANVAS_FLOW_NAME):
            run_result = await engine.ahandle_request(
                StartFlowRequest(flow_name=_CANVAS_FLOW_NAME, flow_node_name="Segment")
            )

        assert isinstance(run_result, StartFlowResultSuccess), run_result.result_details
        next_node = engine.node_manager.get_node_by_name("Next")
        assert "final" not in next_node.parameter_output_values


class TestResultsReportedWithTheSetter:
    """`set_parameter_value` on an output is how plenty of libraries report a result.

    Only produced values travel back from a worker, so a result the setter recorded nowhere else was
    left behind and the output read empty on the orchestrator. What decides whether the setter also
    records one is whether the parameter has an OUTPUT to publish on, not whether OUTPUT is the only
    mode it allows.
    """

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("worker")
    async def test_a_worker_ships_a_result_the_setter_stored(self) -> None:
        _make_in_flow("ReportsWithSetterNode", "SetterReporter")

        result = await _execute("ReportsWithSetterNode", "SetterReporter")

        assert result.parameter_output_values["status"] == "reported-readback"

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("worker")
    async def test_a_worker_ships_a_result_on_a_parameter_the_editor_can_also_type_into(self) -> None:
        """Allowing PROPERTY as well does not stop the parameter publishing, so the result travels."""
        _make_in_flow("ReportsWithSetterNode", "SetterDisplayReporter")

        result = await _execute("ReportsWithSetterNode", "SetterDisplayReporter")

        assert result.parameter_output_values["on_display"] == "shown"

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("worker")
    async def test_a_worker_ships_a_result_on_a_parameter_that_declared_no_modes(self) -> None:
        """The default is every mode, and that is most of the parameters a library declares."""
        _make_in_flow("ReportsWithSetterNode", "SetterDefaultReporter")

        result = await _execute("ReportsWithSetterNode", "SetterDefaultReporter")

        assert result.parameter_output_values["defaulted"] == "defaulted-result"

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("worker")
    async def test_a_parameter_with_no_output_is_left_behind(self) -> None:
        """With no OUTPUT there is no port to publish on, so a run's write to it is scratch."""
        _make_in_flow("ReportsWithSetterNode", "SetterScratchReporter")

        result = await _execute("ReportsWithSetterNode", "SetterScratchReporter")

        assert "scratch" not in result.parameter_output_values

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("worker")
    async def test_the_node_reads_back_what_it_just_set(self) -> None:
        """A library that sets then reads through the same API has to see its own write."""
        _make_in_flow("ReportsWithSetterNode", "SetterReadbackReporter")

        result = await _execute("ReportsWithSetterNode", "SetterReadbackReporter")

        assert result.parameter_output_values["status"] == "reported-readback"

    @pytest.mark.asyncio
    async def test_the_same_node_reports_the_same_way_on_the_orchestrator(self) -> None:
        current_engine().library_manager._is_worker = False
        _make("ReportsWithSetterNode", "LocalSetterReporter")

        result = await _execute("ReportsWithSetterNode", "LocalSetterReporter")

        assert result.parameter_output_values["status"] == "reported-readback"
        assert result.parameter_output_values["on_display"] == "shown"
        assert result.parameter_output_values["defaulted"] == "defaulted-result"
        assert "scratch" not in result.parameter_output_values


class TestAnOutputListGrownWhileRunning:
    """Split Video's shape: an output-only `ParameterList` whose children are set as the node runs.

    The children are rebuilt into the list by `handle_container_parameter`, which reads them raw, so
    they stay authored and only the rebuilt list is a result.
    """

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("worker")
    async def test_a_worker_ships_the_whole_list(self) -> None:
        _make_in_flow("GrowsAnOutputListNode", "ListGrower")

        result = await _execute("GrowsAnOutputListNode", "ListGrower")

        assert result.parameter_output_values["clips"] == ["clip0", "clip1"]

    @pytest.mark.asyncio
    async def test_the_same_node_on_the_orchestrator(self) -> None:
        current_engine().library_manager._is_worker = False
        node = _make("GrowsAnOutputListNode", "LocalListGrower")

        await _execute("GrowsAnOutputListNode", "LocalListGrower")

        assert node.get_parameter_value("clips") == ["clip0", "clip1"]


class TestAnInputListFilledInTheEditor:
    """A list the artist filled row by row, then edited, run where its library runs."""

    @pytest.mark.parametrize("in_a_worker", [False, True])
    @pytest.mark.asyncio
    async def test_the_node_reads_the_rows_it_has_now(
        self, request: pytest.FixtureRequest, caplog: pytest.LogCaptureFixture, *, in_a_worker: bool
    ) -> None:
        node = _make_in_flow("ReadsAnInputListNode", f"InputLister{in_a_worker}")
        rows = []
        for value in ("a", "b", "c"):
            added = current_engine().handle_request(
                AddParameterToNodeRequest(node_name=node.name, parent_container_name="items")
            )
            assert isinstance(added, AddParameterToNodeResultSuccess)
            current_engine().handle_request(
                SetParameterValueRequest(node_name=node.name, parameter_name=added.parameter_name, value=value)
            )
            rows.append(added.parameter_name)
        current_engine().handle_request(RemoveParameterFromNodeRequest(node_name=node.name, parameter_name=rows[1]))
        if in_a_worker:
            request.getfixturevalue("worker")

        with caplog.at_level(logging.WARNING, logger="griptape_nodes"):
            result = await _execute("ReadsAnInputListNode", node.name)

        assert result.parameter_output_values["echo"] == ["a", "c"]
        assert "which it does not have" not in caplog.text

    @pytest.mark.parametrize("in_a_worker", [False, True])
    @pytest.mark.asyncio
    async def test_a_list_set_whole_by_request(self, request: pytest.FixtureRequest, *, in_a_worker: bool) -> None:
        """How an MCP client or a script sets a list."""
        node = _make_in_flow("ReadsAnInputListNode", f"WholeLister{in_a_worker}")
        current_engine().handle_request(
            SetParameterValueRequest(node_name=node.name, parameter_name="items", value=["a", "b"])
        )
        if in_a_worker:
            request.getfixturevalue("worker")

        result = await _execute("ReadsAnInputListNode", node.name)

        assert result.parameter_output_values["echo"] == ["a", "b"]


class TestEditorTimeBehaviorOnRealNodes:
    """These are exactly what a schema stub would have dropped."""

    def test_converter_runs_on_the_orchestrator(self) -> None:
        node = _make_in_flow("EditorBehaviorNode", "Editor")

        current_engine().handle_request(
            SetParameterValueRequest(node_name="Editor", parameter_name="mode", value="expand")
        )

        # The converter uppercased the value; a stub would have stored it verbatim.
        assert node.get_parameter_value("mode") == "EXPAND"

    def test_validator_runs_on_the_orchestrator(self) -> None:
        _make_in_flow("EditorBehaviorNode", "Validated")

        result = current_engine().handle_request(
            SetParameterValueRequest(node_name="Validated", parameter_name="mode", value="forbidden")
        )

        # The validator rejected it; a stub carries no validators at all.
        assert result.failed()

    def test_dynamic_parameter_grows_and_shrinks_from_a_value_hook(self) -> None:
        """after_value_set mutating the parameter set, which diffusers relies on heavily."""
        node = _make_in_flow("EditorBehaviorNode", "Dynamic")
        assert node.get_parameter_by_name("dynamic_extra") is None

        current_engine().handle_request(
            SetParameterValueRequest(node_name="Dynamic", parameter_name="mode", value="expand")
        )
        assert node.get_parameter_by_name("dynamic_extra") is not None

        current_engine().handle_request(
            SetParameterValueRequest(node_name="Dynamic", parameter_name="mode", value="plain")
        )
        assert node.get_parameter_by_name("dynamic_extra") is None


class TestUnshippableOutputsAreKept:
    """A value the author declared unserializable stays in the worker and a reference travels."""

    @pytest.mark.asyncio
    async def test_a_worker_keeps_an_unserializable_output_and_ships_a_reference(self, worker: SimulatedWorker) -> None:
        _make_in_flow("UnshippableOutputNode", "Unshippable")

        result = await _execute("UnshippableOutputNode", "Unshippable")

        sent = result.parameter_output_values["live_handle"]
        assert is_reference(sent), sent
        # The object itself never left the worker. Its copy of the node is gone after the run, so the
        # entry is held under the identity the orchestrator's node lent it.
        entry = worker.engine.resource_manager.entry_for(sent["key"])
        assert entry is not None
        assert not isinstance(entry.value, str)

    @pytest.mark.asyncio
    async def test_the_same_node_is_fine_on_the_orchestrator(self) -> None:
        """Nothing crosses a boundary in-process, so the value is legal there.

        This is what keeps the guardrail from being a blanket ban on unserializable outputs:
        they are only a problem when they have to travel.
        """
        current_engine().library_manager._is_worker = False
        _make("UnshippableOutputNode", "LocalHandle")

        result = await _execute("UnshippableOutputNode", "LocalHandle")

        assert result.parameter_output_values["summary"] == "handle-1"


class TestSecretsFromAWorker:
    @pytest.mark.asyncio
    @pytest.mark.usefixtures("worker")
    async def test_secret_read_through_a_request_reaches_the_engine(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Almost every real node needs an API key, and this is the path it must take.

        A worker's environment is frozen when it spawns, so a manager read can answer from a
        stale copy; the request is what reaches the process that owns the secret.
        """
        monkeypatch.setenv("GTN_WORKER_FIXTURE_SECRET", "fixture-secret-value")
        _make_in_flow("ReadSecretNode", "SecretReader")

        result = await _execute("ReadSecretNode", "SecretReader")

        assert result.parameter_output_values["secret_value"] == "fixture-secret-value"  # noqa: S105

    def test_the_secret_getter_is_forwarded_from_a_worker(self) -> None:
        """The request has to be forwarded, or the read answers locally and the advice is false."""
        from griptape_nodes.app.worker_routing import LOCAL_ONLY_REQUEST_TYPES
        from griptape_nodes.retained_mode.events.secrets_events import GetSecretValueRequest

        assert GetSecretValueRequest not in LOCAL_ONLY_REQUEST_TYPES


class TestProjectReadsStayLocalInAWorker:
    """A worker answers project questions itself rather than forwarding them.

    A worker already adopts the orchestrator's project and a project's base directory is shared
    on-disk state, so the local answer is correct and a round trip buys nothing on a path as hot
    as writing sidecar metadata for every saved file.

    Forwarding also corrupts the answer: GetCurrentProjectResultSuccess annotates
    `project_info: ProjectInfo` under TYPE_CHECKING to break an import cycle, and cattrs cannot
    resolve that name, so its NameError fallback hands the raw dict to the constructor.
    isinstance() passes while `.project_info` is a dict.

    This asserts the routing decision, which is what an in-process test can reach. That the
    sidecar file actually lands is checked by the real two-process verification, since the
    corruption only happens when a result crosses the wire.
    """

    def test_get_current_project_is_not_forwarded(self) -> None:
        from griptape_nodes.app.worker_routing import LOCAL_ONLY_REQUEST_TYPES
        from griptape_nodes.retained_mode.events.project_events import GetCurrentProjectRequest

        assert GetCurrentProjectRequest in LOCAL_ONLY_REQUEST_TYPES


def _register_png_provider(engine: Engine) -> None:
    result = engine.handle_request(RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider))
    assert isinstance(result, RegisterArtifactProviderResultSuccess), result.result_details


def _red_png(text: PngImagePlugin.PngInfo | None = None) -> bytes:
    with BytesIO() as buffer, Image.new("RGB", (4, 4), "red") as image:
        image.save(buffer, format="PNG", pnginfo=text)
        return buffer.getvalue()


def _check_workflow_png(engine: Engine, path: Path, flow_name: str, node_names: set[str]) -> SerializedFlowCommands:
    with Image.open(path) as image:
        pixels = image.tobytes()
        assert image.format == "PNG"
        assert image.mode == "RGB"
        assert image.size == (4, 4)
        assert pixels == bytes((255, 0, 0)) * 16
        assert image.info.get("gtn_flow_name") == flow_name

    extracted = engine.handle_request(ExtractFlowCommandsFromImageMetadataRequest(file_url_or_path=str(path)))
    assert isinstance(extracted, ExtractFlowCommandsFromImageMetadataResultSuccess), extracted.result_details
    commands = extracted.serialized_flow_commands
    assert commands is not None, extracted.result_details
    assert {item.create_node_command.node_name for item in commands.serialized_node_commands} == node_names
    return commands


@pytest.mark.parametrize("route", ["in_process", "worker"])
@pytest.mark.parametrize("nested", [False, True], ids=["top_level", "nested"])
@pytest.mark.asyncio
async def test_png_embeds_the_active_flow(
    engine: Engine, request: pytest.FixtureRequest, route: str, *, nested: bool
) -> None:
    """Embedding uses the active nested flow or the top-level fallback on either route."""
    # Given a writer and, for the nested case, a distinct node on the main canvas.
    top_node = _make_in_flow("WriteWorkflowPngNode", "TopWriter")
    flow_name = _CANVAS_FLOW_NAME
    node_name = top_node.name
    if nested:
        flow_name = _make_nested_writer(engine)
        node_name = "NestedWriter"

    simulated = None
    if route == "worker":
        simulated = request.getfixturevalue("worker")
        _register_png_provider(simulated.engine)
    else:
        _register_png_provider(engine)

    # When the writer runs with this flow active.
    with engine.context_manager.flow(flow_name) if nested else nullcontext():
        result = await _execute("WriteWorkflowPngNode", node_name)

    # Then the PNG can recover that flow and the worker has kept the write local.
    path = Path(result.parameter_output_values["path"])
    _check_workflow_png(engine, path, flow_name, {node_name})
    if simulated is not None:
        assert not any(isinstance(forwarded, WriteFileRequest) for forwarded in simulated.forwarded)
        assert [
            forwarded.flow_name
            for forwarded in simulated.forwarded
            if isinstance(forwarded, SerializeFlowToCommandsRequest)
        ] == [flow_name]


@pytest.mark.parametrize("route", ["in_process", "worker"])
@pytest.mark.parametrize("entry", ["start_flow", "start_from_node", "resolve", "join_resolve", "debug_continue"])
@pytest.mark.asyncio
async def test_run_request_embeds_the_nested_canvas(
    engine: Engine, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, route: str, entry: str
) -> None:
    """Public run requests select the nested canvas on either route."""
    # Given distinct canvases with a writer in each.
    top = _make_in_flow("WriteWorkflowPngNode", "TopWriter")
    nested = _make_nested_writer(engine)
    writer_engine = engine if route == "in_process" else request.getfixturevalue("worker").engine
    _register_png_provider(writer_engine)

    # When the client runs the nested writer without a Python flow block.
    if entry == "start_flow":
        result = await engine.ahandle_request(StartFlowRequest(flow_name=nested, flow_node_name="NestedWriter"))
        assert isinstance(result, StartFlowResultSuccess), result.result_details
    elif entry == "start_from_node":
        result = await engine.ahandle_request(StartFlowFromNodeRequest(flow_name=nested, node_name="NestedWriter"))
        assert isinstance(result, StartFlowFromNodeResultSuccess), result.result_details
    elif entry == "debug_continue":
        paused = await engine.ahandle_request(
            StartFlowFromNodeRequest(flow_name=nested, node_name="NestedWriter", debug_mode=True)
        )
        assert isinstance(paused, StartFlowFromNodeResultSuccess), paused.result_details
        result = await engine.ahandle_request(ContinueExecutionStepRequest(flow_name=nested))
        assert isinstance(result, ContinueExecutionStepResultSuccess), result.result_details
    elif entry == "resolve":
        result = await engine.ahandle_request(ResolveNodeRequest(node_name="NestedWriter"))
        assert isinstance(result, ResolveNodeResultSuccess), result.result_details
    else:
        await _resolve_writer_while_another_is_running(engine, monkeypatch, top, "NestedWriter")

    # Then the image contains the nested graph, with no node from the other canvas.
    node = engine.node_manager.get_node_by_name("NestedWriter")
    _check_workflow_png(engine, Path(node.parameter_output_values["path"]), nested, {"NestedWriter"})


@pytest.mark.asyncio
async def test_worker_png_handle_carries_only_its_live_origin(
    engine: Engine, worker: SimulatedWorker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain thread inherits only the origin carried by the active write handle."""
    top = _make_in_flow("WriteWorkflowPngNode", "TopWriter")
    nested = _make_nested_writer(engine)
    _register_png_provider(worker.engine)
    top_started = asyncio.Event()
    nested_saved = asyncio.Event()
    content = _red_png()

    paths: dict[str, Path] = {}
    captured: File | None = None
    with ThreadPoolExecutor(max_workers=1) as pool:

        async def save(node: BaseNode) -> None:
            nonlocal captured
            loop = asyncio.get_running_loop()
            if node.name == top.name:
                captured = File("captured.png")
                top_started.set()
                if not nested_saved.is_set():
                    await nested_saved.wait()
                paths["top"] = await loop.run_in_executor(pool, captured.write_bytes, content)
            else:
                sequence = FileSequenceDestination(MacroPath(ParsedMacro("{workspace_dir}/sequence/####.png"), {}))
                assert captured is not None
                paths["sequence"] = await loop.run_in_executor(
                    pool, lambda: Path(sequence.entry(1).write_bytes(content).resolve())
                )
                workflow = worker.engine.current_workflow()
                paths["prepared"] = await loop.run_in_executor(
                    pool, lambda: File("prepared.png", workflow=workflow).write_bytes(content)
                )
                if nested_saved.is_set():
                    paths["reused"] = await captured.awrite_bytes(content)
                nested_saved.set()

        monkeypatch.setattr(type(top), "aprocess", save)
        top_run = asyncio.create_task(_execute("WriteWorkflowPngNode", top.name))
        try:
            await asyncio.wait_for(top_started.wait(), timeout=10)
            with engine.context_manager.flow(nested):
                await asyncio.wait_for(_execute("WriteWorkflowPngNode", "NestedWriter"), timeout=10)
        finally:
            nested_saved.set()
            await asyncio.wait_for(top_run, timeout=10)

        _check_workflow_png(engine, paths["top"], _CANVAS_FLOW_NAME, {top.name})
        _check_workflow_png(engine, paths["sequence"], nested, {"NestedWriter"})
        with Image.open(paths["prepared"]) as image:
            assert "gtn_flow_commands" not in image.info
        assert captured is not None
        stale_path = await asyncio.get_running_loop().run_in_executor(pool, captured.write_bytes, content)
        with Image.open(stale_path) as image:
            assert "gtn_flow_commands" not in image.info

        with engine.context_manager.flow(nested):
            await _execute("WriteWorkflowPngNode", "NestedWriter")
    _check_workflow_png(engine, paths["reused"], nested, {"NestedWriter"})


@pytest.mark.asyncio
async def test_async_worker_save_yields_and_cancels_while_waiting_for_graph(
    engine: Engine, worker: SimulatedWorker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another request can finish while a graph reply is pending, and the save can cancel."""
    node = _make_in_flow("WriteWorkflowPngNode", "Writer")
    _register_png_provider(worker.engine)
    worker_loop = asyncio.get_running_loop()
    requested = asyncio.Event()
    reply_finished = asyncio.Event()
    reply_pending = threading.Event()
    request_from_worker = worker.request_from_worker
    target = engine.config_manager.workspace_path / "cancelled.png"

    async def hold_graph_reply(event: EventRequest) -> dict:
        if not isinstance(event.request, SerializeFlowToCommandsRequest):
            return await request_from_worker(event)
        reply_pending.set()
        worker_loop.call_soon_threadsafe(requested.set)
        try:
            # Bound the reply so a blocking sync call fails the test instead of hanging it.
            await asyncio.wait_for(asyncio.Future(), timeout=2)
        finally:
            reply_pending.clear()
            worker_loop.call_soon_threadsafe(reply_finished.set)
        return await request_from_worker(event)

    async def save(_node: BaseNode) -> None:
        await File(str(target)).awrite_bytes(_red_png())

    monkeypatch.setattr(worker, "request_from_worker", hold_graph_reply)
    monkeypatch.setattr(type(node), "aprocess", save)
    saving = asyncio.create_task(_execute("WriteWorkflowPngNode", node.name))
    try:
        await asyncio.wait_for(requested.wait(), timeout=10)
        answered = await worker.engine.ahandle_request(GetConfigValueRequest(category_and_key="log_level"))
        was_pending = reply_pending.is_set()
        assert isinstance(answered, GetConfigValueResultSuccess), answered.result_details
    finally:
        saving.cancel()
        with pytest.raises(asyncio.CancelledError):
            await saving
    await asyncio.wait_for(reply_finished.wait(), timeout=10)
    assert was_pending
    assert not reply_pending.is_set()
    assert not target.exists()


@pytest.mark.parametrize("refresh", ["denied_tagged", "denied_fresh", "successful"])
@pytest.mark.asyncio
async def test_worker_png_refresh_keeps_workflow_fields_together(
    engine: Engine, worker: SimulatedWorker, monkeypatch: pytest.MonkeyPatch, refresh: str
) -> None:
    """A refresh replaces the workflow fields together or leaves the source block intact."""
    source = _make_in_flow("WriteWorkflowPngNode", "OriginalWriter")
    destination = _make_nested_writer(engine)
    _register_png_provider(worker.engine)
    original = {}
    if refresh != "denied_fresh":
        original = collect_workflow_metadata(engine, engine.current_workflow())
        original.update(gtn_node_name=source.name, gtn_param_old="old", gtn_workflow_description="old description")
    text = PngImagePlugin.PngInfo()
    for key, value in {**original, "Comment": "keep this"}.items():
        text.add_text(key, value)
    content = _red_png(text)

    def evaluate(envelope: dict) -> WorkerRequestGateDecision:
        if refresh.startswith("denied") and envelope["payload"]["request_type"] == "SerializeFlowToCommandsRequest":
            return WorkerRequestGateDecision(forward=None, denials=["Test denied the graph request"])
        return WorkerRequestGateDecision(forward=envelope, denials=[])

    def save(node: BaseNode) -> None:
        node.parameter_output_values["path"] = str(File("refreshed.png").write_bytes(content))

    engine.event_manager.add_worker_request_gate(evaluate)
    monkeypatch.setattr(type(source), "process", save)
    with engine.context_manager.flow(destination):
        result = await _execute("WriteWorkflowPngNode", "NestedWriter")
    path = Path(result.parameter_output_values["path"])

    if refresh.startswith("denied"):
        written = await asyncio.to_thread(path.read_bytes)
        assert written == content
    with Image.open(path) as image:
        pixels = image.tobytes()
        assert pixels == bytes((255, 0, 0)) * 16
        assert image.info["Comment"] == "keep this"
        if refresh.startswith("denied"):
            assert {
                key: value for key, value in image.info.items() if isinstance(key, str) and key.startswith("gtn_")
            } == original
        else:
            assert "gtn_node_name" not in image.info
            assert "gtn_param_old" not in image.info
            assert "gtn_workflow_description" not in image.info

    if refresh == "successful":
        _check_workflow_png(engine, path, destination, {"NestedWriter"})
    elif refresh == "denied_tagged":
        _check_workflow_png(engine, path, _CANVAS_FLOW_NAME, {source.name})
    else:
        extracted = engine.handle_request(ExtractFlowCommandsFromImageMetadataRequest(file_url_or_path=str(path)))
        assert isinstance(extracted, ExtractFlowCommandsFromImageMetadataResultSuccess), extracted.result_details
        assert extracted.serialized_flow_commands is None


@pytest.mark.parametrize("route", ["in_process", "worker"])
@pytest.mark.asyncio
async def test_png_recovers_inputs_and_connections_without_previous_outputs(
    engine: Engine, request: pytest.FixtureRequest, route: str
) -> None:
    """Restored nodes can run with their saved inputs and connections."""
    writer = _make_in_flow("WriteWorkflowPngNode", "Writer")
    producer = _make_in_flow("ChainMiddleNode", "Producer")
    consumer = _make_in_flow("ChainEndNode", "Consumer")
    writer_engine = engine if route == "in_process" else request.getfixturevalue("worker").engine
    _register_png_provider(writer_engine)
    connected = engine.handle_request(
        CreateConnectionRequest(
            source_node_name=producer.name,
            source_parameter_name="out",
            target_node_name=consumer.name,
            target_parameter_name="in_value",
        )
    )
    assert isinstance(connected, CreateConnectionResultSuccess), connected.result_details
    updated = engine.handle_request(
        SetParameterValueRequest(node_name=producer.name, parameter_name="in_value", value="saved input")
    )
    assert isinstance(updated, SetParameterValueResultSuccess), updated.result_details
    generated = await engine.ahandle_request(ResolveNodeRequest(node_name=consumer.name))
    assert isinstance(generated, ResolveNodeResultSuccess), generated.result_details
    producer.parameter_output_values["out"] = "x" * (8 * 1024 * 1024)
    propagated = engine.handle_request(
        SetParameterValueRequest(
            node_name=consumer.name,
            parameter_name="in_value",
            value=producer.parameter_output_values["out"],
            incoming_connection_source_node_name=producer.name,
            incoming_connection_source_parameter_name="out",
        )
    )
    assert isinstance(propagated, SetParameterValueResultSuccess), propagated.result_details

    saved = await _execute("WriteWorkflowPngNode", writer.name)
    path = Path(saved.parameter_output_values["path"])
    with Image.open(path) as image:
        assert len(image.info["gtn_flow_commands"]) < 1024 * 1024

    engine.context_manager.pop_workflow()
    engine.context_manager.push_workflow(workflow_name="Recovered workflow")
    created = engine.handle_request(CreateFlowRequest(flow_name="Recovered", parent_flow_name=None))
    assert isinstance(created, CreateFlowResultSuccess), created.result_details
    recovered = engine.handle_request(
        ExtractFlowCommandsFromImageMetadataRequest(file_url_or_path=str(path), deserialize=True)
    )
    assert isinstance(recovered, ExtractFlowCommandsFromImageMetadataResultSuccess), recovered.result_details
    assert recovered.node_name_mappings is not None
    restored_producer = engine.node_manager.get_node_by_name(recovered.node_name_mappings[producer.name])
    restored_consumer = engine.node_manager.get_node_by_name(recovered.node_name_mappings[consumer.name])
    assert restored_producer.get_parameter_value("in_value") == "saved input"
    assert "out" not in restored_producer.parameter_output_values

    ran = await engine.ahandle_request(ResolveNodeRequest(node_name=restored_consumer.name))
    assert isinstance(ran, ResolveNodeResultSuccess), ran.result_details
    assert restored_consumer.parameter_output_values["final"] == "saved input->middle->end"


async def _resolve_writer_while_another_is_running(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, top: BaseNode, writer_name: str
) -> None:
    engine.config_manager.set_config_value("workflow_execution_mode", "parallel")
    engine.config_manager.set_config_value("max_nodes_in_parallel", 2)
    top_started = asyncio.Event()
    nested_saved = asyncio.Event()
    release_top = asyncio.Event()
    aprocess = type(top).aprocess

    async def save(node: BaseNode) -> None:
        if node.name == top.name:
            top_started.set()
            await release_top.wait()
        await aprocess(node)
        if node.name == writer_name:
            nested_saved.set()

    monkeypatch.setattr(type(top), "aprocess", save)
    top_run = asyncio.create_task(engine.ahandle_request(ResolveNodeRequest(node_name=top.name)))
    try:
        await asyncio.wait_for(top_started.wait(), timeout=10)
        joined = await asyncio.wait_for(engine.ahandle_request(ResolveNodeRequest(node_name=writer_name)), timeout=10)
        assert isinstance(joined, ResolveNodeResultSuccess), joined.result_details
        await asyncio.wait_for(nested_saved.wait(), timeout=10)
    finally:
        release_top.set()
        finished = await asyncio.wait_for(top_run, timeout=10)
    assert isinstance(finished, ResolveNodeResultSuccess), finished.result_details
    assert finished.run_id is not None
    assert joined.run_id == finished.run_id


@pytest.fixture(params=["in_process", "worker"])
def png_worker(engine: Engine, request: pytest.FixtureRequest) -> SimulatedWorker | None:
    """Register the provider in the engine that will write the PNG."""
    if request.param == "in_process":
        _register_png_provider(engine)
        return None
    simulated = request.getfixturevalue("worker")
    _register_png_provider(simulated.engine)
    return simulated


@pytest.fixture
def make_png_loop(
    engine: Engine, tmp_path: Path, materialize_library: Callable[..., Path]
) -> Callable[[str], BaseNode]:
    """Build the same loop and body writer on either canvas."""
    fixture_dir = Path(__file__).parent / "fixtures" / "iterative_group_library"
    loop_library = "Griptape Nodes Library"
    library_json = materialize_library(
        tmp_path / "loop_library",
        template=fixture_dir / "griptape_nodes_library.json",
        node_file=fixture_dir / "iterative_group_nodes.py",
        name=loop_library,
    )
    registered = engine.handle_request(RegisterLibraryFromFileRequest(file_path=str(library_json)))
    assert isinstance(registered, RegisterLibraryFromFileResultSuccess), registered.result_details

    def make(canvas: str) -> BaseNode:
        group = engine.handle_request(
            CreateNodeRequest(
                node_type="ProbeForEachGroupNode",
                node_name="Loop",
                specific_library_name=loop_library,
                override_parent_flow_name=canvas,
            )
        )
        assert isinstance(group, CreateNodeResultSuccess), group.result_details
        with engine.context_manager.flow(canvas):
            body = engine.handle_request(
                CreateNodeRequest(
                    node_type="WriteWorkflowPngNode",
                    node_name="BodyWriter",
                    specific_library_name=WORKER_BEHAVIOR_LIBRARY_NAME,
                    parent_group_name=group.node_name,
                )
            )
        assert isinstance(body, CreateNodeResultSuccess), body.result_details
        for source, output, target, input_name in (
            (group.node_name, "on_each", body.node_name, "exec_in"),
            (body.node_name, "exec_out", group.node_name, "loop_complete"),
        ):
            connected = engine.handle_request(
                CreateConnectionRequest(
                    source_node_name=source,
                    source_parameter_name=output,
                    target_node_name=target,
                    target_parameter_name=input_name,
                )
            )
            assert isinstance(connected, CreateConnectionResultSuccess), connected.result_details
        return engine.node_manager.get_node_by_name(body.node_name)

    return make


def _check_loop_workflow_png(engine: Engine, path: Path, canvas: str, marker_name: str, body: BaseNode) -> None:
    group = body.parent_group
    assert group is not None
    graph = _check_workflow_png(engine, path, canvas, {marker_name, group.name})
    assert len(graph.sub_flows_commands) == 1
    subflow = graph.sub_flows_commands[0]
    assert subflow.flow_name == engine.current_workflow().nodes.parent_flow_name(body.name)
    assert {node.create_node_command.node_name for node in subflow.serialized_node_commands} == {body.name}
    assert not subflow.sub_flows_commands
    node_names = {
        node.node_uuid: node.create_node_command.node_name
        for node in graph.serialized_node_commands + subflow.serialized_node_commands
    }
    connections = {
        (
            node_names[edge.source_node_uuid],
            edge.source_parameter_name,
            node_names[edge.target_node_uuid],
            edge.target_parameter_name,
        )
        for edge in graph.serialized_connections + subflow.serialized_connections
    }
    assert (group.name, "on_each", body.name, "exec_in") in connections
    assert (body.name, "exec_out", group.name, "loop_complete") in connections


@pytest.mark.parametrize("entry", ["resolve", "join_resolve", "start_inferred", "start_explicit", "debug_continue"])
@pytest.mark.asyncio
async def test_direct_run_of_a_loop_body_embeds_the_nested_canvas(
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    make_png_loop: Callable[[str], BaseNode],
    png_worker: SimulatedWorker | None,
    entry: str,
) -> None:
    """A group member runs in its physical body but saves the enclosing artist canvas."""
    top = _make_in_flow("WriteWorkflowPngNode", "TopWriter")
    nested = _make_nested_writer(engine)
    body = make_png_loop(nested)
    workflow = engine.current_workflow()
    body_flow = workflow.nodes.parent_flow_name(body.name)
    assert body_flow not in {_CANVAS_FLOW_NAME, nested}

    execution_flows: dict[str, str] = {}
    executor = engine.flow_manager.node_executor
    execute = executor.execute

    async def record_execution_flow(node: BaseNode) -> None:
        flow = workflow.context.execution_flow_or_none()
        assert flow is not None
        execution_flows[node.name] = flow.name
        await execute(node)

    monkeypatch.setattr(executor, "execute", record_execution_flow)
    if entry == "join_resolve":
        await _resolve_writer_while_another_is_running(engine, monkeypatch, top, body.name)
        assert execution_flows[top.name] == _CANVAS_FLOW_NAME
    elif entry == "resolve":
        resolved = await engine.ahandle_request(ResolveNodeRequest(node_name=body.name))
        assert isinstance(resolved, ResolveNodeResultSuccess), resolved.result_details
    else:
        flow_name = None if entry == "start_inferred" else body_flow
        started = await engine.ahandle_request(
            StartFlowFromNodeRequest(flow_name=flow_name, node_name=body.name, debug_mode=entry == "debug_continue")
        )
        assert isinstance(started, StartFlowFromNodeResultSuccess), started.result_details
        if entry == "debug_continue":
            run = workflow.flows.run_in_progress
            assert run is not None
            assert run.run_id == started.run_id
            assert run.flow_name == body_flow
            assert run.state == "paused"
            assert body.name not in execution_flows
            continued = await engine.ahandle_request(ContinueExecutionStepRequest(flow_name=body_flow))
            assert isinstance(continued, ContinueExecutionStepResultSuccess), continued.result_details

    assert execution_flows[body.name] == body_flow
    assert "path" in body.parameter_output_values, "Body writer did not save a PNG"
    if png_worker is not None:
        assert not any(isinstance(forwarded, WriteFileRequest) for forwarded in png_worker.forwarded)
        expected_flows = [nested]
        if entry == "join_resolve":
            expected_flows.append(_CANVAS_FLOW_NAME)
        assert [
            forwarded.flow_name
            for forwarded in png_worker.forwarded
            if isinstance(forwarded, SerializeFlowToCommandsRequest)
        ] == expected_flows
    _check_loop_workflow_png(engine, Path(body.parameter_output_values["path"]), nested, "NestedWriter", body)


@pytest.mark.usefixtures("png_worker")
@pytest.mark.asyncio
async def test_png_from_a_loop_body_embeds_the_enclosing_flow(
    engine: Engine, make_png_loop: Callable[[str], BaseNode]
) -> None:
    """A packaged loop iteration still embeds the artist's enclosing graph."""
    marker = _make_in_flow("WriteWorkflowPngNode", "CanvasWriter")
    body = make_png_loop(_CANVAS_FLOW_NAME)
    group = body.parent_group
    assert group is not None

    with engine.context_manager.flow(_CANVAS_FLOW_NAME):
        ran = await engine.ahandle_request(StartFlowRequest(flow_name=_CANVAS_FLOW_NAME, flow_node_name=group.name))
    assert isinstance(ran, StartFlowResultSuccess), ran.result_details

    paths = sorted(engine.config_manager.workspace_path.rglob("*BodyWriter*-workflow.png"))
    assert paths
    for path in paths:
        _check_loop_workflow_png(engine, path, _CANVAS_FLOW_NAME, marker.name, body)


class TestBinaryFileWritesFromAWorker:
    """A node's file output must survive being written from a worker.

    The worker here has the RemoteHandlers a real worker installs, so a WriteFileRequest that
    forwarded would be answered by the orchestrator's engine. The wire corruption itself is guarded
    by the membership and converter tests above and by tests/unit/app/test_worker_routing_filesystem.py.
    """

    @pytest.mark.asyncio
    async def test_binary_survives_a_write_from_a_worker(self, worker: SimulatedWorker) -> None:
        _make_in_flow("WriteBytesNode", "WorkerBytes")

        result = await _execute("WriteBytesNode", "WorkerBytes")

        # `bytes_survived` is the oracle: the node compares what it read against what it wrote,
        # in the one process where both values exist. The count guards against that comparison
        # passing over two empty reads.
        assert result.parameter_output_values["bytes_survived"] is True
        assert result.parameter_output_values["byte_count"] > 0
        assert not any(isinstance(request, WriteFileRequest | ReadFileRequest) for request in worker.forwarded)

    @pytest.mark.asyncio
    async def test_binary_survives_a_write_on_the_orchestrator(self) -> None:
        current_engine().library_manager._is_worker = False
        _make("WriteBytesNode", "OrchestratorBytes")

        result = await _execute("WriteBytesNode", "OrchestratorBytes")

        assert result.parameter_output_values["bytes_survived"] is True

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("worker")
    async def test_a_parameter_a_value_hook_added_by_request_reaches_the_worker_copy(self) -> None:
        """EditorBehaviorNode's hook adds its dynamic parameter with AddParameterToNodeRequest as it is edited.

        The request lands on the orchestrator's node, and the worker's copy is loaded from that node's
        structure, so the parameter exists on the copy that runs process() too.
        """
        node = _make_in_flow("EditorBehaviorNode", "RequestPathNode")
        current_engine().handle_request(
            SetParameterValueRequest(node_name=node.name, parameter_name="mode", value="expand")
        )

        result = await _execute("EditorBehaviorNode", node.name)

        assert node.get_parameter_by_name("dynamic_extra") is not None
        assert result.parameter_output_values["dynamic_visible_in_process"] is True
        assert result.parameter_output_values["observed_mode"] == "EXPAND"


class TestTheRebuildBeforeARun:
    """A worker loads its copy without running value hooks, and the rebuild ends before process() runs.

    Requests made during the rebuild are answered by the worker's own graph, so running process() inside it
    would answer the node's questions about connections and other nodes from a graph that has neither.
    """

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("worker")
    async def test_loading_the_copy_runs_no_value_hook_and_process_runs_outside_the_rebuild(self) -> None:
        node = _make_in_flow("ReportsHydrationNode", "Rebuilt")
        current_engine().handle_request(
            SetParameterValueRequest(node_name=node.name, parameter_name="trigger", value="set")
        )

        result = await _execute("ReportsHydrationNode", node.name)

        assert result.parameter_output_values["hook_ran"] is False
        assert result.parameter_output_values["process_saw_rebuild"] is False


class TestStructureDerivedFromValuesReachesTheWorker:
    """A worker's copy has the structure the orchestrator's node has, however that structure was made.

    The copy is loaded the way a saved workflow loads: created from its class, given the parameters and
    alterations the node has beyond that, then given its values. No value hook runs on the copy, so a
    parameter derived by a hook arrives as structure rather than being derived again.
    """

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("worker")
    async def test_a_parameter_derived_by_a_value_hook_reaches_the_copy_with_its_value(self) -> None:
        node = _make_in_flow("DerivedStructureNode", "DerivedOnce")
        for parameter_name, value in (("shape", "expanded"), ("derived_in", "payload")):
            current_engine().handle_request(
                SetParameterValueRequest(node_name=node.name, parameter_name=parameter_name, value=value)
            )

        result = await _execute("DerivedStructureNode", node.name)

        assert result.parameter_output_values["echo"] == "payload"

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("worker")
    async def test_a_chain_of_derived_parameters_reaches_the_copy(self) -> None:
        """`shape` derives `derived_in`, whose own hook derives `derived_deep`: both levels arrive."""
        node = _make_in_flow("DerivedStructureNode", "DerivedChain")
        for parameter_name, value in (("shape", "expanded"), ("derived_in", "deeper"), ("derived_deep", "bottom")):
            current_engine().handle_request(
                SetParameterValueRequest(node_name=node.name, parameter_name=parameter_name, value=value)
            )

        result = await _execute("DerivedStructureNode", node.name)

        assert result.parameter_output_values["echo"] == "deeper"
        assert result.parameter_output_values["deep_echo"] == "bottom"

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("worker")
    async def test_a_parameter_the_user_added_reaches_the_copy_with_its_value(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A parameter added in the editor is part of the node's structure, so the copy has it too."""
        node = _make_in_flow("DerivedStructureNode", "UserAdded")
        added = current_engine().handle_request(
            AddParameterToNodeRequest(
                node_name=node.name, parameter_name="user_note", type="str", default_value="", tooltip="Added by hand"
            )
        )
        assert isinstance(added, AddParameterToNodeResultSuccess), added
        current_engine().handle_request(
            SetParameterValueRequest(node_name=node.name, parameter_name="user_note", value="kept")
        )

        with caplog.at_level(logging.WARNING, logger="griptape_nodes"):
            await _execute("DerivedStructureNode", node.name)

        assert "user_note" not in caplog.text


class TestProjectSavesFromAWorker:
    """A node saving through the project system works in a worker, and stays portable.

    `ProjectFileDestination` is how a node emits a user-visible output, and it is the case the
    manager guard raises the most questions about: the guard refuses `GriptapeNodes.OSManager()`
    during node execution in a worker, so the obvious reading is that saving a file is refused
    too. It is not -- the destination composes four requests, and a request is exactly what the
    guard's message directs authors to.

    Asserting on the macro rather than just the bytes: mapping the written path back to
    `{outputs}/...` is what lets a saved workflow reopen somewhere else, and it is the step that
    degrades quietly. If the project reads stopped being answered, the save would still succeed
    and still round-trip its bytes, while every reference stored in the workflow silently became
    an absolute path from the machine that ran it.
    """

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("worker")
    async def test_project_save_works_and_stays_portable_in_a_worker(self) -> None:
        activation = current_engine().handle_request(ActivateWorkspaceProjectRequest())
        assert not isinstance(activation, ResultPayloadFailure), getattr(activation, "result_details", activation)
        _make_in_flow("WriteProjectFileNode", "WorkerProjectSave")

        result = await _execute("WriteProjectFileNode", "WorkerProjectSave")

        assert result.parameter_output_values["bytes_survived"] is True
        assert result.parameter_output_values["saved_as"].startswith("{outputs}")

    @pytest.mark.asyncio
    async def test_project_save_works_the_same_on_the_orchestrator(self) -> None:
        activation = current_engine().handle_request(ActivateWorkspaceProjectRequest())
        assert not isinstance(activation, ResultPayloadFailure), getattr(activation, "result_details", activation)
        current_engine().library_manager._is_worker = False
        _make("WriteProjectFileNode", "OrchestratorProjectSave")

        result = await _execute("WriteProjectFileNode", "OrchestratorProjectSave")

        assert result.parameter_output_values["bytes_survived"] is True
        assert result.parameter_output_values["saved_as"].startswith("{outputs}")
