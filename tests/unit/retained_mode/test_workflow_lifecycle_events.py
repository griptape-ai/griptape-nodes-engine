"""`WorkflowOpenedEvent` and `WorkflowClosedEvent`, and the workflow open and close results name.

An open or close request runs in no workflow, so its result's envelope names none: clients learn
which workflow opened or closed from these events.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
from griptape_nodes.retained_mode.events.app_events import (
    OpenWorkflowInfo,
    WorkflowClosedEvent,
    WorkflowOpenedEvent,
)
from griptape_nodes.retained_mode.events.base_events import (
    AppEvent,
    EventResult,
    EventResultFailure,
    EventResultSuccess,
    GriptapeNodeEvent,
    RequestPayload,
    ResultPayload,
    ResultPayloadFailure,
)
from griptape_nodes.retained_mode.events.context_events import (
    CloseWorkflowRequest,
    EnsureWorkflowAndFlowRequest,
    EnsureWorkflowAndFlowResultSuccess,
    SetWorkflowContextRequest,
    SetWorkflowContextSuccess,
)
from griptape_nodes.retained_mode.events.library_events import ReloadAllLibrariesRequest
from griptape_nodes.retained_mode.events.object_events import ClearAllObjectStateRequest
from griptape_nodes.retained_mode.events.project_events import (
    LoadProjectTemplateRequest,
    LoadProjectTemplateResultSuccess,
    SetCurrentProjectRequest,
)
from griptape_nodes.retained_mode.events.workflow_events import (
    RunWorkflowFromRegistryRequest,
    RunWorkflowFromRegistryResultFailure,
    RunWorkflowFromRegistryResultSuccess,
    RunWorkflowFromScratchRequest,
    RunWorkflowFromScratchResultFailure,
    RunWorkflowFromScratchResultSuccess,
    RunWorkflowWithCurrentStateRequest,
    RunWorkflowWithCurrentStateResultFailure,
    RunWorkflowWithCurrentStateResultSuccess,
    SaveWorkflowRequest,
    SaveWorkflowResultSuccess,
    WorkflowStatus,
)
from griptape_nodes.retained_mode.managers.context_manager import ContextManager
from griptape_nodes.retained_mode.managers.event_manager import ResultContext
from griptape_nodes.retained_mode.managers.mcp_tool_policy import ENGINE_MCP_SERVER
from griptape_nodes.retained_mode.managers.workflow.running import WorkflowExecutionResult, WorkflowRunner
from griptape_nodes.retained_mode.runtime.binding import NO_WORKFLOW, bound_workflow
from griptape_nodes.retained_mode.runtime.open_workflow_set import OpenWorkflowError
from griptape_nodes.servers.mcp import (
    ENGINE_TOOLS,
    ServedTool,
    ToolCall,
    ToolCallSender,
    _handle_request_on_engine_loop,
)
from tests.workflow_context import the_open_workflow

if TYPE_CHECKING:
    from collections.abc import Iterator

    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

LifecycleEvent = WorkflowOpenedEvent | WorkflowClosedEvent

PEER_ID = "00000000000000000000000000000abc"


@dataclass(kw_only=True)
class _RelayedOpenRequest(RequestPayload):
    pass


@pytest.fixture
def queue(engine: Engine) -> asyncio.Queue:
    """The engine's outgoing event queue, which clients read."""
    events: asyncio.Queue = asyncio.Queue()
    engine.event_manager.initialize_queue(events)
    return events


def _drain(queue: asyncio.Queue) -> list[object]:
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    return events


def _lifecycle_events(events: list[object]) -> list[LifecycleEvent]:
    """The workflow lifecycle events among `events`, in the order clients get them."""
    return [
        event.payload
        for event in events
        if isinstance(event, AppEvent) and isinstance(event.payload, (WorkflowOpenedEvent, WorkflowClosedEvent))
    ]


def _result_events_for(events: list[object], request_type: type[RequestPayload]) -> list[EventResult]:
    """The result events among `events` for requests of `request_type`, leaving out the requests they sent."""
    return [
        event.wrapped_event
        for event in events
        if isinstance(event, GriptapeNodeEvent) and isinstance(event.wrapped_event.request, request_type)
    ]


def _send(
    engine: Engine, request: RequestPayload, open_workflow_id: str | None
) -> EventResultSuccess | EventResultFailure:
    """Dispatch `request` as a client would, with its envelope naming `open_workflow_id`."""
    return engine.event_manager.handle_request(request, result_context=ResultContext(open_workflow_id=open_workflow_id))


async def _send_async(
    engine: Engine, request: RequestPayload, open_workflow_id: str | None
) -> EventResultSuccess | EventResultFailure:
    return await engine.event_manager.ahandle_request(
        request, result_context=ResultContext(open_workflow_id=open_workflow_id)
    )


def _open_new_workflow(engine: Engine, display_name: str) -> WorkflowRuntime:
    """Open a new workflow with its flow the way a client does, which announces it."""
    result = engine.handle_request(EnsureWorkflowAndFlowRequest(display_name=display_name))
    assert isinstance(result, EnsureWorkflowAndFlowResultSuccess), result.result_details
    assert result.workflow_id is not None
    return engine.open_workflows.get(result.workflow_id)


def _use_default_project(engine: Engine, workspace: Path) -> None:
    project_yml = workspace / "project_template.yml"
    project_yml.write_text(DEFAULT_PROJECT_TEMPLATE.to_overlay_yaml(DEFAULT_PROJECT_TEMPLATE))
    load_result = engine.handle_request(LoadProjectTemplateRequest(project_path=project_yml))
    assert isinstance(load_result, LoadProjectTemplateResultSuccess)
    engine.handle_request(SetCurrentProjectRequest(project_id=load_result.project_id))
    engine.config_manager.workspace_path = workspace


@pytest.fixture
def saved_workflow_name(engine: Engine, tmp_path: Path) -> Iterator[str]:
    """A saved workflow file in a fresh workspace, closed again."""
    workspace = tmp_path.resolve() / "workspace"
    workspace.mkdir()
    _use_default_project(engine, workspace)
    opened = engine.handle_request(EnsureWorkflowAndFlowRequest(display_name="saved"))
    assert isinstance(opened, EnsureWorkflowAndFlowResultSuccess), opened.result_details
    saved = asyncio.run(the_open_workflow(engine).ahandle_request(SaveWorkflowRequest()))
    assert isinstance(saved, SaveWorkflowResultSuccess), saved.result_details
    engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
    yield saved.workflow_name
    engine.handle_request(SetCurrentProjectRequest(project_id=None))


def _saved_file_path(engine: Engine, saved_workflow_name: str) -> str:
    file_path = engine.workflow_registry.get_workflow_by_name(saved_workflow_name).file_path
    assert file_path is not None
    return file_path


class TestSetWorkflowContext:
    def test_announces_the_workflow_it_opened_and_names_it_on_the_result(
        self, engine: Engine, queue: asyncio.Queue
    ) -> None:
        result_event = _send(engine, SetWorkflowContextRequest(display_name="new"), None)

        assert isinstance(result_event.result, SetWorkflowContextSuccess)
        opened = result_event.result.open_workflow
        assert opened is not None
        assert _lifecycle_events(_drain(queue)) == [WorkflowOpenedEvent(open_workflow=opened)]
        assert result_event.open_workflow_id is None

    def test_opens_beside_another_open_workflow_and_announces_only_its_own(
        self, engine: Engine, queue: asyncio.Queue
    ) -> None:
        open_workflow = _open_new_workflow(engine, "open")
        _drain(queue)

        result_event = _send(engine, SetWorkflowContextRequest(display_name="next"), open_workflow.workflow_id)

        assert isinstance(result_event.result, SetWorkflowContextSuccess), result_event.result.result_details
        opened = result_event.result.open_workflow
        assert opened is not None
        assert not open_workflow.closed
        assert _lifecycle_events(_drain(queue)) == [WorkflowOpenedEvent(open_workflow=opened)]


class TestEnsureWorkflowAndFlow:
    def test_announces_the_workflow_it_opened_once_with_its_flow(self, engine: Engine, queue: asyncio.Queue) -> None:
        bound_in_hook: list[object] = []

        def record_binding(_request: EnsureWorkflowAndFlowRequest, _result: ResultPayload) -> None:
            bound_in_hook.append(bound_workflow.get())

        engine.event_manager.add_post_dispatch_hook(EnsureWorkflowAndFlowRequest, record_binding)
        try:
            result_event = _send(engine, EnsureWorkflowAndFlowRequest(display_name="new", flow_name="canvas"), None)
        finally:
            engine.event_manager.remove_post_dispatch_hook(EnsureWorkflowAndFlowRequest, record_binding)

        assert isinstance(result_event.result, EnsureWorkflowAndFlowResultSuccess), result_event.result.result_details
        assert result_event.result.flow_name == "canvas"
        opened = result_event.result.open_workflow
        assert opened is not None
        assert opened.has_active_flow
        assert _lifecycle_events(_drain(queue)) == [WorkflowOpenedEvent(open_workflow=opened)]
        assert result_event.open_workflow_id is None
        assert bound_in_hook == [engine.open_workflows.get(opened.workflow_id)]

    def test_announces_nothing_when_the_flow_cannot_be_created(self, engine: Engine, queue: asyncio.Queue) -> None:
        failure = ResultPayloadFailure(result_details="no flow")

        with patch.object(ContextManager, "_create_top_level_flow", return_value=failure):
            result_event = _send(engine, EnsureWorkflowAndFlowRequest(display_name="new"), None)

        assert isinstance(result_event, EventResultFailure)
        assert engine.open_workflows.all_open() == []
        assert _lifecycle_events(_drain(queue)) == []

    def test_announces_the_workflow_a_failed_close_leaves_open(self, engine: Engine, queue: asyncio.Queue) -> None:
        failure = ResultPayloadFailure(result_details="no flow")

        with (
            patch.object(ContextManager, "_create_top_level_flow", return_value=failure),
            patch.object(engine, "close_workflow", side_effect=OpenWorkflowError("stuck")),
        ):
            result_event = _send(engine, EnsureWorkflowAndFlowRequest(display_name="new"), None)

        assert isinstance(result_event, EventResultFailure)
        [left_open] = engine.open_workflows.all_open()
        assert _lifecycle_events(_drain(queue)) == [
            WorkflowOpenedEvent(open_workflow=engine.open_workflow_info(left_open))
        ]

    def test_reusing_the_open_workflow_announces_nothing(self, engine: Engine, queue: asyncio.Queue) -> None:
        workflow = _open_new_workflow(engine, "open")
        _drain(queue)

        result_event = _send(engine, EnsureWorkflowAndFlowRequest(), workflow.workflow_id)

        assert isinstance(result_event.result, EnsureWorkflowAndFlowResultSuccess), result_event.result.result_details
        assert result_event.result.open_workflow == engine.open_workflow_info(workflow)
        assert _lifecycle_events(_drain(queue)) == []
        assert result_event.open_workflow_id == workflow.workflow_id


class TestRunWorkflowFromRegistry:
    def test_announces_the_workflow_once_its_file_has_built_it(
        self, engine: Engine, saved_workflow_name: str, queue: asyncio.Queue
    ) -> None:
        result_event = asyncio.run(
            _send_async(engine, RunWorkflowFromRegistryRequest(workflow_name=saved_workflow_name), None)
        )

        assert isinstance(result_event.result, RunWorkflowFromRegistryResultSuccess), result_event.result.result_details
        opened = result_event.result.open_workflow
        assert opened is not None
        assert _lifecycle_events(_drain(queue)) == [WorkflowOpenedEvent(open_workflow=opened)]
        # Built: the file's flow is in place when clients hear of the workflow.
        assert opened.has_active_flow
        assert result_event.open_workflow_id is None

    def test_announces_neither_open_nor_close_for_a_load_that_fails(
        self, engine: Engine, saved_workflow_name: str, queue: asyncio.Queue
    ) -> None:
        failed_run = WorkflowExecutionResult(
            execution_successful=False, execution_details="broken file", status=WorkflowStatus.UNUSABLE
        )

        with patch.object(WorkflowRunner, "run_workflow", return_value=failed_run):
            result_event = asyncio.run(
                _send_async(engine, RunWorkflowFromRegistryRequest(workflow_name=saved_workflow_name), None)
            )

        assert isinstance(result_event.result, RunWorkflowFromRegistryResultFailure)
        assert engine.open_workflows.all_open() == []
        assert _lifecycle_events(_drain(queue)) == []

    def test_a_clean_slate_load_leaves_the_open_workflow_open_and_announces_its_own(
        self, engine: Engine, saved_workflow_name: str, queue: asyncio.Queue
    ) -> None:
        other = _open_new_workflow(engine, "other")
        _drain(queue)
        request = RunWorkflowFromRegistryRequest(workflow_name=saved_workflow_name, run_with_clean_slate=True)

        result_event = asyncio.run(_send_async(engine, request, other.workflow_id))

        assert isinstance(result_event.result, RunWorkflowFromRegistryResultSuccess), result_event.result.result_details
        opened = result_event.result.open_workflow
        assert opened is not None
        assert not other.closed
        assert _lifecycle_events(_drain(queue)) == [WorkflowOpenedEvent(open_workflow=opened)]
        assert result_event.open_workflow_id is None


class TestRunWorkflowFromFile:
    def test_from_scratch_leaves_the_open_workflow_open_and_announces_the_file(
        self, engine: Engine, saved_workflow_name: str, queue: asyncio.Queue
    ) -> None:
        other = _open_new_workflow(engine, "other")
        _drain(queue)
        request = RunWorkflowFromScratchRequest(file_path=_saved_file_path(engine, saved_workflow_name))

        result_event = asyncio.run(_send_async(engine, request, other.workflow_id))

        assert isinstance(result_event.result, RunWorkflowFromScratchResultSuccess), result_event.result.result_details
        opened = result_event.result.open_workflow
        assert opened is not None
        assert not other.closed
        assert _lifecycle_events(_drain(queue)) == [WorkflowOpenedEvent(open_workflow=opened)]
        assert result_event.open_workflow_id is None

    def test_with_current_state_announces_the_file_it_opened(
        self, engine: Engine, saved_workflow_name: str, queue: asyncio.Queue
    ) -> None:
        request = RunWorkflowWithCurrentStateRequest(file_path=_saved_file_path(engine, saved_workflow_name))

        result_event = asyncio.run(_send_async(engine, request, None))

        assert isinstance(result_event.result, RunWorkflowWithCurrentStateResultSuccess), (
            result_event.result.result_details
        )
        opened = result_event.result.open_workflow
        assert opened is not None
        assert _lifecycle_events(_drain(queue)) == [WorkflowOpenedEvent(open_workflow=opened)]
        assert result_event.open_workflow_id is None


class TestRunWorkflowFromFileThatFails:
    @pytest.fixture
    def broken_file_path(self, engine: Engine, saved_workflow_name: str) -> str:
        """A saved workflow file that raises once it has been opened."""
        file_path = _saved_file_path(engine, saved_workflow_name)
        complete_file_path = Path(engine.workflow_registry.get_complete_file_path(relative_file_path=file_path))
        with complete_file_path.open("a", encoding="utf-8") as file:
            file.write("\nraise RuntimeError('broken')\n")
        return file_path

    def test_from_scratch_closes_the_workflow_it_opened(
        self, engine: Engine, broken_file_path: str, queue: asyncio.Queue
    ) -> None:
        result_event = asyncio.run(_send_async(engine, RunWorkflowFromScratchRequest(file_path=broken_file_path), None))

        assert isinstance(result_event.result, RunWorkflowFromScratchResultFailure)
        assert engine.open_workflows.all_open() == []
        assert _lifecycle_events(_drain(queue)) == []

    def test_with_current_state_closes_the_workflow_it_opened(
        self, engine: Engine, broken_file_path: str, queue: asyncio.Queue
    ) -> None:
        request = RunWorkflowWithCurrentStateRequest(file_path=broken_file_path)

        result_event = asyncio.run(_send_async(engine, request, None))

        assert isinstance(result_event.result, RunWorkflowWithCurrentStateResultFailure)
        assert engine.open_workflows.all_open() == []
        assert _lifecycle_events(_drain(queue)) == []

    def test_announces_the_workflow_a_failed_close_leaves_open(
        self, engine: Engine, broken_file_path: str, queue: asyncio.Queue
    ) -> None:
        with patch.object(engine, "close_workflow", side_effect=OpenWorkflowError("stuck")):
            result_event = asyncio.run(
                _send_async(engine, RunWorkflowFromScratchRequest(file_path=broken_file_path), None)
            )

        assert isinstance(result_event.result, RunWorkflowFromScratchResultFailure)
        [left_open] = engine.open_workflows.all_open()
        assert _lifecycle_events(_drain(queue)) == [
            WorkflowOpenedEvent(open_workflow=engine.open_workflow_info(left_open))
        ]

    def test_with_current_state_keeps_the_workflow_it_built_into(
        self, engine: Engine, broken_file_path: str, queue: asyncio.Queue
    ) -> None:
        result = engine.handle_request(SetWorkflowContextRequest(display_name="target"))
        assert isinstance(result, SetWorkflowContextSuccess), result.result_details
        assert result.workflow_id is not None
        target = engine.open_workflows.get(result.workflow_id)
        _drain(queue)

        result_event = asyncio.run(
            _send_async(engine, RunWorkflowWithCurrentStateRequest(file_path=broken_file_path), target.workflow_id)
        )

        assert isinstance(result_event.result, RunWorkflowWithCurrentStateResultFailure)
        assert engine.open_workflows.all_open() == [target]
        assert _lifecycle_events(_drain(queue)) == []


class TestClosing:
    def test_close_announces_the_workflow_it_closed_and_names_none_on_the_result(
        self, engine: Engine, queue: asyncio.Queue
    ) -> None:
        workflow = _open_new_workflow(engine, "closing")
        _drain(queue)

        result_event = asyncio.run(
            _send_async(engine, CloseWorkflowRequest(workflow_id=workflow.workflow_id), workflow.workflow_id)
        )

        assert result_event.succeeded(), result_event.result.result_details
        assert _lifecycle_events(_drain(queue)) == [WorkflowClosedEvent(workflow_id=workflow.workflow_id)]
        assert result_event.open_workflow_id is None
        # An unsaved workflow's entry goes with it, after the result and event above were built.
        assert engine.workflow_registry.find_by_id(workflow.workflow_id) is None

    def test_an_mcp_close_announces_the_workflow_it_closed(self, engine: Engine, queue: asyncio.Queue) -> None:
        workflow = _open_new_workflow(engine, "closing")
        _drain(queue)

        result = asyncio.run(
            _handle_request_on_engine_loop(
                ToolCall(
                    served=ServedTool(tool=ENGINE_TOOLS["CloseWorkflowRequest"], server=ENGINE_MCP_SERVER),
                    arguments={"workflow_id": workflow.workflow_id},
                    undo_group="close",
                ),
                ToolCallSender(header_workflow_id=workflow.workflow_id),
            )
        )

        assert result["result_type"] == "CloseWorkflowResultSuccess", result
        events = _drain(queue)
        assert _lifecycle_events(events) == [WorkflowClosedEvent(workflow_id=workflow.workflow_id)]
        close_results = _result_events_for(events, CloseWorkflowRequest)
        assert [event.open_workflow_id for event in close_results] == [None]

    def test_clear_all_announces_each_workflow_it_closed_and_names_none(
        self, engine: Engine, queue: asyncio.Queue
    ) -> None:
        workflow = _open_new_workflow(engine, "cleared")
        _drain(queue)

        result_event = asyncio.run(
            _send_async(engine, ClearAllObjectStateRequest(i_know_what_im_doing=True), workflow.workflow_id)
        )

        assert result_event.succeeded(), result_event.result.result_details
        assert _lifecycle_events(_drain(queue)) == [WorkflowClosedEvent(workflow_id=workflow.workflow_id)]
        assert result_event.open_workflow_id is None

    def test_a_library_reload_announces_the_workflow_it_closed(self, engine: Engine, queue: asyncio.Queue) -> None:
        workflow = _open_new_workflow(engine, "reloaded")
        _drain(queue)

        _send(engine, ReloadAllLibrariesRequest(), workflow.workflow_id)

        assert engine.open_workflows.all_open() == []
        assert WorkflowClosedEvent(workflow_id=workflow.workflow_id) in _lifecycle_events(_drain(queue))

    def test_a_project_switch_to_another_workspace_announces_the_workflow_it_closed(
        self, engine: Engine, queue: asyncio.Queue
    ) -> None:
        workflow = _open_new_workflow(engine, "switched")
        _drain(queue)

        failure = asyncio.run(
            engine.project_manager._reload_after_project_switch(
                "another-project", close_workflows=True, workspace_changed=True, library_config_changed=False
            )
        )

        assert failure is None
        assert _lifecycle_events(_drain(queue)) == [WorkflowClosedEvent(workflow_id=workflow.workflow_id)]

    def test_hooks_after_a_close_act_on_no_workflow(self, engine: Engine) -> None:
        workflow = _open_new_workflow(engine, "closing")
        bound_in_hook: list[object] = []

        def record_binding(_request: CloseWorkflowRequest, _result: ResultPayload) -> None:
            bound_in_hook.append(bound_workflow.get())

        engine.event_manager.add_post_dispatch_hook(CloseWorkflowRequest, record_binding)
        try:
            result_event = asyncio.run(
                _send_async(engine, CloseWorkflowRequest(workflow_id=workflow.workflow_id), workflow.workflow_id)
            )
        finally:
            engine.event_manager.remove_post_dispatch_hook(CloseWorkflowRequest, record_binding)

        assert result_event.succeeded(), result_event.result.result_details
        assert bound_in_hook == [NO_WORKFLOW]

    def test_a_workflow_closed_while_it_opens_closes_without_an_event(
        self, engine: Engine, queue: asyncio.Queue
    ) -> None:
        workflow_id = engine.workflow_registry.register_unsaved("quiet", listed=False).workflow_id

        with engine.opening_workflow(workflow_id) as opening:
            engine.close_workflow(opening.workflow)

        assert engine.open_workflows.all_open() == []
        assert _lifecycle_events(_drain(queue)) == []


class TestOpensOutsideARequest:
    """A script or library opens through `ContextManager.push_workflow`, which every client hears of too."""

    def test_a_pushed_workflow_is_announced_and_so_is_its_pop(self, engine: Engine, queue: asyncio.Queue) -> None:
        engine.context_manager.push_workflow("scripted")
        (workflow,) = engine.open_workflows.all_open()
        opened = engine.open_workflow_info(workflow)
        opened_events = _lifecycle_events(_drain(queue))

        with engine.bind_workflow(workflow):
            engine.context_manager.pop_workflow()

        assert opened_events == [WorkflowOpenedEvent(open_workflow=opened)]
        assert _lifecycle_events(_drain(queue)) == [WorkflowClosedEvent(workflow_id=opened.workflow_id)]


class TestOpeningWorkflow:
    """`Engine.opening_workflow` tells clients of a workflow once the block that builds it ends."""

    def test_announces_the_workflow_once_the_block_ends(self, engine: Engine, queue: asyncio.Queue) -> None:
        workflow_id = engine.workflow_registry.register_unsaved("built", listed=False).workflow_id

        with engine.opening_workflow(workflow_id) as opening:
            events_while_building = _lifecycle_events(_drain(queue))

        assert events_while_building == []
        assert _lifecycle_events(_drain(queue)) == [
            WorkflowOpenedEvent(open_workflow=engine.open_workflow_info(opening.workflow))
        ]

    def test_an_abandoned_workflow_closes_without_an_event(self, engine: Engine, queue: asyncio.Queue) -> None:
        workflow_id = engine.workflow_registry.register_unsaved("abandoned", listed=False).workflow_id

        with engine.opening_workflow(workflow_id) as opening:
            opening.abandon()

        assert opening.workflow.closed
        assert engine.open_workflows.all_open() == []
        assert _lifecycle_events(_drain(queue)) == []

    def test_a_block_that_raises_closes_the_workflow_without_an_event(
        self, engine: Engine, queue: asyncio.Queue
    ) -> None:
        workflow_id = engine.workflow_registry.register_unsaved("broken", listed=False).workflow_id

        def build_that_raises() -> None:
            with engine.opening_workflow(workflow_id):
                msg = "broken"
                raise RuntimeError(msg)

        with pytest.raises(RuntimeError, match="broken"):
            build_that_raises()

        assert engine.open_workflows.all_open() == []
        assert _lifecycle_events(_drain(queue)) == []

    def test_announces_an_abandoned_workflow_that_fails_to_close(self, engine: Engine, queue: asyncio.Queue) -> None:
        workflow_id = engine.workflow_registry.register_unsaved("stuck", listed=False).workflow_id

        with (
            patch.object(engine, "close_workflow", side_effect=OpenWorkflowError("stuck")),
            engine.opening_workflow(workflow_id) as opening,
        ):
            opening.abandon()

        assert engine.open_workflows.all_open() == [opening.workflow]
        assert _lifecycle_events(_drain(queue)) == [
            WorkflowOpenedEvent(open_workflow=engine.open_workflow_info(opening.workflow))
        ]


class TestSavingAWorkflow:
    def test_a_save_as_that_continues_in_the_copy_announces_nothing(
        self, engine: Engine, queue: asyncio.Queue, saved_workflow_name: str
    ) -> None:
        """The tab's workflow is the same workflow under a new name, so nothing opens or closes."""
        loaded = asyncio.run(engine.ahandle_request(RunWorkflowFromRegistryRequest(workflow_name=saved_workflow_name)))
        assert isinstance(loaded, RunWorkflowFromRegistryResultSuccess), loaded.result_details
        _drain(queue)

        copy = asyncio.run(
            _send_async(engine, SaveWorkflowRequest(file_name="the_copy", continue_in_copy=True), loaded.workflow_id)
        )

        assert isinstance(copy.result, SaveWorkflowResultSuccess), copy.result.result_details
        assert copy.result.workflow_id == loaded.workflow_id
        assert copy.open_workflow_id == loaded.workflow_id
        assert _lifecycle_events(_drain(queue)) == []


class TestWorkers:
    @pytest.fixture
    def worker_engine(self, engine: Engine) -> Engine:
        engine.library_manager._is_worker = True
        return engine

    def test_a_workflow_a_worker_keeps_for_its_orchestrator_is_never_announced(
        self, worker_engine: Engine, queue: asyncio.Queue
    ) -> None:
        workflow = worker_engine.context_manager.adopt_orchestrator_workflow(PEER_ID, None, None, None)
        with worker_engine.run_in_worker_workflow(workflow):
            pass

        worker_engine.close_worker_workflow(workflow)

        assert _lifecycle_events(_drain(queue)) == []

    def test_a_worker_relaying_an_open_result_announces_nothing(
        self, worker_engine: Engine, queue: asyncio.Queue
    ) -> None:
        worker_engine.context_manager.adopt_orchestrator_workflow(PEER_ID, None, None, None)
        relayed = OpenWorkflowInfo(
            workflow_id=PEER_ID,
            name="peer",
            display_name="peer",
            workflow_file_path=None,
            is_saved=False,
            has_active_flow=True,
            description=None,
            image=None,
            is_template=False,
        )

        def relay_open(_request: _RelayedOpenRequest) -> ResultPayload:
            return SetWorkflowContextSuccess(workflow_id=PEER_ID, open_workflow=relayed, result_details="opened")

        worker_engine.event_manager.assign_manager_to_request_type(_RelayedOpenRequest, relay_open)

        result_event = _send(worker_engine, _RelayedOpenRequest(), None)

        assert result_event.succeeded()
        assert _lifecycle_events(_drain(queue)) == []
