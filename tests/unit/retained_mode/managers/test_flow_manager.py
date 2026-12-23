"""Tests for FlowManager.on_extract_flow_commands_from_image_metadata."""

import asyncio
import itertools
import json
import logging
from collections.abc import Awaitable, Callable, Generator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, Mock, patch

import pytest
from asyncio_thread_runner import ThreadRunner
from griptape.artifacts import ImageUrlArtifact
from PIL import Image, ImageFile
from PIL.PngImagePlugin import PngInfo

from griptape_nodes.common.loop_body_scope import IterationPass, LoopPass, LoopPassForNode
from griptape_nodes.common.workflow_nesting import ImportedWorkflow, NodeNesting, WorkflowNodeLevel
from griptape_nodes.exe_types.connections import Connections
from griptape_nodes.exe_types.core_types import Parameter, ParameterGroup, ParameterList, ParameterMode
from griptape_nodes.exe_types.flow import ControlFlow
from griptape_nodes.exe_types.node_groups.base_node_group import BaseNodeGroup
from griptape_nodes.exe_types.node_loading import node_loading
from griptape_nodes.exe_types.node_types import NODE_GROUP_FLOW, BaseNode, ControlNode, DataNode, StartNode
from griptape_nodes.exe_types.workflow_node import SUBFLOW_NAME_KEY
from griptape_nodes.machines.dag_builder import DagNodeCategories
from griptape_nodes.node_library.advanced_node_library import AdvancedNodeLibrary
from griptape_nodes.node_library.library_registry import LibraryRegistry
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.base_events import ResultPayload
from griptape_nodes.retained_mode.events.connection_events import (
    CreateConnectionRequest,
    CreateConnectionResultFailure,
    CreateConnectionResultSuccess,
    DeleteConnectionRequest,
    DeleteConnectionResultSuccess,
)
from griptape_nodes.retained_mode.events.execution_events import (
    CancelAllRunsRequest,
    CancelAllRunsResultSuccess,
    CancelRunRequest,
    CancelRunResultFailure,
    CancelRunResultSuccess,
    ListRunsRequest,
    ListRunsResultSuccess,
    ResolveNodeRequest,
    ResolveNodeResultFailure,
    StartFlowFromNodeRequest,
    StartFlowFromNodeResultFailure,
    StartFlowFromNodeResultSuccess,
    StartFlowRequest,
    StartFlowResultFailure,
    StartFlowResultSuccess,
)
from griptape_nodes.retained_mode.events.flow_events import (
    TRANSIENT_KEY,
    CreateFlowRequest,
    CreateFlowResultSuccess,
    DeleteFlowRequest,
    DeleteFlowResultSuccess,
    ExtractFlowCommandsFromImageMetadataRequest,
    ExtractFlowCommandsFromImageMetadataResultFailure,
    ExtractFlowCommandsFromImageMetadataResultSuccess,
    SerializedFlowCommands,
    SerializeFlowToCommandsRequest,
    SerializeFlowToCommandsResultSuccess,
)
from griptape_nodes.retained_mode.events.node_events import BatchSetNodeLockStateRequest, SetLockNodeStateRequest
from griptape_nodes.retained_mode.events.object_events import ClearAllObjectStateRequest
from griptape_nodes.retained_mode.events.parameter_events import (
    AddParameterToNodeRequest,
    AddParameterToNodeResultFailure,
    AddParameterToNodeResultSuccess,
    RemoveParameterFromNodeRequest,
    RemoveParameterFromNodeResultSuccess,
    SetParameterValueRequest,
    SetParameterValueResultFailure,
)
from griptape_nodes.retained_mode.events.validation_events import (
    ValidateFlowDependenciesRequest,
    ValidateFlowDependenciesResultSuccess,
)
from griptape_nodes.retained_mode.file_metadata.workflow_metadata import FLOW_COMMANDS_KEY
from griptape_nodes.retained_mode.managers.flow_manager import StartFlowFromNodeSpec, StartFlowSpec
from griptape_nodes.retained_mode.managers.node_manager import ResolveNodeSpec
from griptape_nodes.retained_mode.managers.run_queue import Run, RunSpec
from griptape_nodes.retained_mode.runtime.flows import WorkflowFlows
from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime
from griptape_nodes.serialization.commands import encode_commands


def _data_parameter(name: str = "value") -> Parameter:
    """A plain data Parameter usable as input, property, and output."""
    return Parameter(
        name=name,
        type="str",
        default_value="",
        tooltip="",
        allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY, ParameterMode.OUTPUT},
    )


def _param(node: BaseNode, name: str) -> Parameter:
    """Fetch a parameter by name, asserting it exists (keeps the type checker happy)."""
    parameter = node.get_parameter_by_name(name)
    assert parameter is not None, f"{node.name} is missing parameter {name!r}"
    return parameter


class _ClassifyStartNode(StartNode):
    """StartNode carrying a passthrough ``value`` for classifier tests."""

    def __init__(self, name: str, metadata: dict | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(_data_parameter())

    def process(self) -> None: ...


class _ClassifyDataNode(DataNode):
    """DataNode carrying a passthrough ``value`` (its control params stay unconnected)."""

    def __init__(self, name: str, metadata: dict | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(_data_parameter())

    def process(self) -> None: ...


class _ClassifyControlNode(ControlNode):
    """ControlNode with exec_in/exec_out plus a passthrough ``value``."""

    def __init__(self, name: str, metadata: dict | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(_data_parameter())

    def process(self) -> None: ...


@pytest.fixture
def image_without_metadata(tmp_path: Path) -> str:
    """A plain PNG with no embedded text chunks."""
    path = tmp_path / "without_metadata.png"
    Image.new("RGB", (4, 4), color="red").save(path, format="PNG")
    return str(path)


@pytest.fixture
def image_with_unrelated_metadata(tmp_path: Path) -> str:
    """A PNG that has metadata but no gtn flow commands key."""
    path = tmp_path / "unrelated_metadata.png"
    info = PngInfo()
    info.add_text("Description", "not a workflow")
    Image.new("RGB", (4, 4), color="green").save(path, format="PNG", pnginfo=info)
    return str(path)


def _image_with_flow_commands_text(text: str, directory: Path) -> str:
    path = directory / "flow_commands.png"
    info = PngInfo()
    info.add_text(FLOW_COMMANDS_KEY, text)
    Image.new("RGB", (4, 4), color="blue").save(path, format="PNG", pnginfo=info)
    return str(path)


@pytest.fixture
def empty_flow_commands(engine: Engine) -> SerializedFlowCommands:
    """Commands for a flow with nothing in it."""
    engine.context_manager.push_workflow(workflow_name="image_metadata_workflow")
    create_result = engine.handle_request(CreateFlowRequest(parent_flow_name=None, set_as_new_context=False))
    assert isinstance(create_result, CreateFlowResultSuccess)
    serialize_result = engine.handle_request(SerializeFlowToCommandsRequest(flow_name=create_result.flow_name))
    assert isinstance(serialize_result, SerializeFlowToCommandsResultSuccess)
    return serialize_result.serialized_flow_commands


@pytest.fixture
def image_with_flow_commands(empty_flow_commands: SerializedFlowCommands, tmp_path: Path) -> str:
    """A PNG whose FLOW_COMMANDS_KEY payload is flow commands encoded as JSON."""
    path = _image_with_flow_commands_text(json.dumps(encode_commands(empty_flow_commands)), tmp_path)
    return path


def _a_workflow(engine: Engine) -> WorkflowRuntime:
    """The open workflow, opening one when none is, for handlers called directly with the workflow they act on."""
    workflow = engine.current_workflow_or_none()
    if workflow is None:
        engine.context_manager.push_workflow(workflow_name="extracting")
        workflow = engine.current_workflow()
    return workflow


class TestExtractFlowCommandsFromImageMetadata:
    """Covers the non-error success paths for images that carry no workflow payload."""

    def test_returns_success_with_none_when_image_has_no_metadata(
        self, engine: Engine, image_without_metadata: str
    ) -> None:
        flow_manager = engine.flow_manager
        request = ExtractFlowCommandsFromImageMetadataRequest(file_url_or_path=image_without_metadata)

        result = flow_manager.serialization.on_extract_flow_commands_from_image_metadata(request, _a_workflow(engine))

        assert isinstance(result, ExtractFlowCommandsFromImageMetadataResultSuccess)
        assert result.serialized_flow_commands is None
        assert result.altered_workflow_state is False

    def test_returns_success_with_none_when_flow_commands_key_missing(
        self, engine: Engine, image_with_unrelated_metadata: str
    ) -> None:
        flow_manager = engine.flow_manager
        request = ExtractFlowCommandsFromImageMetadataRequest(file_url_or_path=image_with_unrelated_metadata)

        result = flow_manager.serialization.on_extract_flow_commands_from_image_metadata(request, _a_workflow(engine))

        assert isinstance(result, ExtractFlowCommandsFromImageMetadataResultSuccess)
        assert result.serialized_flow_commands is None
        assert result.altered_workflow_state is False

    def test_returns_failure_when_file_missing(self, engine: Engine) -> None:
        flow_manager = engine.flow_manager
        request = ExtractFlowCommandsFromImageMetadataRequest(file_url_or_path="/does/not/exist.png")

        result = flow_manager.serialization.on_extract_flow_commands_from_image_metadata(request, _a_workflow(engine))

        assert isinstance(result, ExtractFlowCommandsFromImageMetadataResultFailure)

    def test_deserializing_needs_a_workflow_to_load_into(self, engine: Engine, image_with_flow_commands: str) -> None:
        engine.context_manager.pop_workflow()
        request = ExtractFlowCommandsFromImageMetadataRequest(
            file_url_or_path=image_with_flow_commands, deserialize=True
        )

        result = engine.handle_request(request)

        assert isinstance(result, ExtractFlowCommandsFromImageMetadataResultFailure)
        assert "Failed to deserialize" in str(result.result_details)

    def test_returns_commands_when_flow_commands_key_present(
        self, engine: Engine, image_with_flow_commands: str, empty_flow_commands: SerializedFlowCommands
    ) -> None:
        flow_manager = engine.flow_manager
        request = ExtractFlowCommandsFromImageMetadataRequest(file_url_or_path=image_with_flow_commands)

        result = flow_manager.serialization.on_extract_flow_commands_from_image_metadata(request, _a_workflow(engine))

        assert isinstance(result, ExtractFlowCommandsFromImageMetadataResultSuccess)
        assert result.serialized_flow_commands == empty_flow_commands
        assert result.altered_workflow_state is False

    @pytest.mark.parametrize(
        ("text", "reason"),
        [
            (json.dumps({"sentinel": "flow"}), "not in a layout Griptape Nodes writes"),
            (json.dumps({"version": 1, "commands": {"flow_name": "x"}}), "incomplete or damaged"),
            (json.dumps({"version": 2, "commands": {}}), "saved by a later version"),
            ("not json or base64!", "neither JSON nor base64"),
        ],
    )
    def test_returns_failure_when_flow_commands_are_unreadable(
        self, engine: Engine, text: str, reason: str, tmp_path: Path
    ) -> None:
        path = _image_with_flow_commands_text(text, tmp_path)
        result = engine.flow_manager.serialization.on_extract_flow_commands_from_image_metadata(
            ExtractFlowCommandsFromImageMetadataRequest(file_url_or_path=path), _a_workflow(engine)
        )

        assert isinstance(result, ExtractFlowCommandsFromImageMetadataResultFailure)
        assert reason in str(result.result_details)

    def test_closes_the_image_when_flow_commands_are_damaged(self, engine: Engine, tmp_path: Path) -> None:
        path = _image_with_flow_commands_text(json.dumps({"version": 1, "commands": {"flow_name": "x"}}), tmp_path)
        opened: list[ImageFile.ImageFile] = []
        real_open = Image.open

        def _open(*args: Any, **kwargs: Any) -> ImageFile.ImageFile:
            image = real_open(*args, **kwargs)
            opened.append(image)
            return image

        with patch.object(Image, "open", _open):
            engine.flow_manager.serialization.on_extract_flow_commands_from_image_metadata(
                ExtractFlowCommandsFromImageMetadataRequest(file_url_or_path=path), _a_workflow(engine)
            )

        (image,) = opened
        assert image.fp is None


class TestStartFlowRequestDefaultsToCurrentContext:
    """Tests for StartFlowRequest / StartFlowFromNodeRequest current-context fallback."""

    @pytest.mark.asyncio
    async def test_start_flow_fails_cleanly_when_no_flow_and_no_context(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.execution_events import (
            StartFlowRequest,
            StartFlowResultFailure,
        )

        flow_manager = engine.flow_manager
        engine.handle_request(
            __import__(
                "griptape_nodes.retained_mode.events.object_events",
                fromlist=["ClearAllObjectStateRequest"],
            ).ClearAllObjectStateRequest(i_know_what_im_doing=True)
        )

        engine.context_manager.push_workflow("no_flow_wf")
        assert not engine.context_manager.has_current_flow()

        result = await flow_manager.on_start_flow_request(StartFlowRequest(), engine.current_workflow())

        assert isinstance(result, StartFlowResultFailure)
        # Message should now name a concrete remediation, not the old generic one.
        assert "Current Context" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_start_flow_uses_current_context_flow_when_name_omitted(self, engine: Engine) -> None:
        from unittest.mock import patch

        from griptape_nodes.retained_mode.events.execution_events import (
            StartFlowRequest,
            StartFlowResultFailure,
        )
        from griptape_nodes.retained_mode.events.flow_events import CreateFlowRequest, CreateFlowResultSuccess
        from griptape_nodes.retained_mode.events.object_events import ClearAllObjectStateRequest

        flow_manager = engine.flow_manager
        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
        # Bootstrap manually via push_workflow + CreateFlowRequest so this test does not
        # depend on any sibling MCP-bootstrap PR landing first.
        engine.context_manager.push_workflow("wf")
        create_flow_result = engine.handle_request(
            CreateFlowRequest(parent_flow_name=None, flow_name="flow_in_ctx", set_as_new_context=True)
        )
        assert isinstance(create_flow_result, CreateFlowResultSuccess)

        # Short-circuit get_flow_by_name_in so we can assert on the resolved name without
        # actually running a control flow.
        workflow = engine.current_workflow()
        with patch.object(flow_manager, "get_flow_by_name_in", side_effect=KeyError("stop here")) as get_flow:
            result = await flow_manager.on_start_flow_request(StartFlowRequest(), workflow)

        # The handler should have looked up the current-context flow name, not bailed with
        # the "must provide flow name" error.
        assert isinstance(result, StartFlowResultFailure)
        get_flow.assert_called_once_with(workflow, "flow_in_ctx")

        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))

    @pytest.mark.asyncio
    async def test_start_flow_from_node_fails_cleanly_when_no_node_and_no_context(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.execution_events import (
            StartFlowFromNodeRequest,
            StartFlowFromNodeResultFailure,
        )
        from griptape_nodes.retained_mode.events.object_events import ClearAllObjectStateRequest

        flow_manager = engine.flow_manager
        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))

        engine.context_manager.push_workflow("no_node_wf")
        assert not engine.context_manager.has_current_node()

        result = await flow_manager.on_start_flow_from_node_request(
            StartFlowFromNodeRequest(), engine.current_workflow()
        )

        assert isinstance(result, StartFlowFromNodeResultFailure)
        assert "Current Context" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_start_flow_from_node_uses_current_context_node_and_derives_parent_flow(self, engine: Engine) -> None:
        from unittest.mock import MagicMock, patch

        from griptape_nodes.exe_types.node_types import BaseNode
        from griptape_nodes.retained_mode.events.execution_events import (
            StartFlowFromNodeRequest,
            StartFlowFromNodeResultFailure,
        )
        from griptape_nodes.retained_mode.events.object_events import ClearAllObjectStateRequest

        flow_manager = engine.flow_manager
        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
        # A run waits in its workflow's line, so one has to be open.
        engine.context_manager.push_workflow("wf")

        # Stand in a current node so the handler can fall back to it. The node itself only
        # needs to expose `.name`; we short-circuit object lookup below.
        fake_node = MagicMock(spec=BaseNode)
        fake_node.name = "node_in_ctx"
        workflow = engine.current_workflow()
        ctx = workflow.context
        with (
            patch.object(ctx, "has_current_node", return_value=True),
            patch.object(ctx, "get_current_node", return_value=fake_node),
            patch.object(workflow.objects, "get_as_type", return_value=fake_node),
            patch.object(workflow.nodes, "parent_flow_name", return_value="derived_parent_flow") as get_parent_flow,
            patch.object(flow_manager, "get_flow_by_name_in", side_effect=KeyError("stop here")) as get_flow,
        ):
            result = await flow_manager.on_start_flow_from_node_request(StartFlowFromNodeRequest(), workflow)

        # The handler should have used the current-context node and derived its parent flow,
        # not bailed with the "must provide node name" error.
        assert isinstance(result, StartFlowFromNodeResultFailure)
        get_parent_flow.assert_called_once_with("node_in_ctx")
        get_flow.assert_called_once_with(workflow, "derived_parent_flow")

        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))


class TestStartFlowFailureMessage:
    """A failed run reports which flow failed and why."""

    @pytest.fixture
    def ready_flow_manager(self, engine: Engine) -> Generator[Any, None, None]:
        engine.context_manager.push_workflow(workflow_name="f_workflow")
        flow_manager = engine.flow_manager
        validated = ValidateFlowDependenciesResultSuccess(validation_succeeded=True, exceptions=[], result_details="ok")
        with (
            patch.object(flow_manager, "get_flow_by_name_in", return_value=MagicMock()),
            patch.object(flow_manager, "_flow_is_running", return_value=False),
            patch.object(flow_manager, "get_start_node_queue_in"),
            patch.object(flow_manager, "on_validate_flow_dependencies_request", return_value=validated),
        ):
            yield flow_manager

    @pytest.mark.asyncio
    async def test_start_flow_reports_exception(self, ready_flow_manager: Any, engine: Engine) -> None:
        with patch.object(ready_flow_manager, "start_flow", side_effect=RuntimeError("boom")):
            result = await ready_flow_manager.on_start_flow_request(
                StartFlowRequest(flow_name="f"), _a_workflow(engine)
            )

        assert isinstance(result, StartFlowResultFailure)
        assert str(result.result_details) == "Attempted to run flow 'f'. Failed due to: boom"

    @pytest.mark.asyncio
    async def test_start_flow_reports_resolution_error(self, ready_flow_manager: Any) -> None:
        machine = MagicMock()
        machine.resolution_machine.is_errored.return_value = True
        machine.resolution_machine.get_error_message.return_value = "Node 'n' encountered a problem: boom"
        ready_flow_manager.engine.current_workflow().flows.global_control_flow_machine = machine
        with patch.object(ready_flow_manager, "start_flow"):
            result = await ready_flow_manager.on_start_flow_request(
                StartFlowRequest(flow_name="f"), ready_flow_manager.engine.current_workflow()
            )

        assert isinstance(result, StartFlowResultFailure)
        assert (
            str(result.result_details)
            == "Attempted to run flow 'f'. Failed due to: Node 'n' encountered a problem: boom"
        )

    @pytest.mark.asyncio
    async def test_start_flow_from_node_reports_exception(self, ready_flow_manager: Any, engine: Engine) -> None:
        workflow = engine.current_workflow()
        with (
            patch.object(workflow.objects, "get_as_type", return_value=MagicMock()),
            patch.object(ready_flow_manager, "start_flow", side_effect=RuntimeError("boom")),
        ):
            result = await ready_flow_manager.on_start_flow_from_node_request(
                StartFlowFromNodeRequest(node_name="n", flow_name="f"), workflow
            )

        assert isinstance(result, StartFlowFromNodeResultFailure)
        assert str(result.result_details) == "Attempted to run flow 'f'. Failed due to: boom"


class TestValidateFlowDependenciesLibraryHooks:
    """AdvancedNodeLibrary.validate_flow_before_run() can block a flow from starting."""

    @pytest.fixture
    def flow_name(self, engine: Engine) -> str:
        engine.context_manager.push_workflow(workflow_name="library_hook_workflow")
        create_result = engine.handle_request(CreateFlowRequest(parent_flow_name=None, set_as_new_context=False))
        assert isinstance(create_result, CreateFlowResultSuccess)
        return create_result.flow_name

    @pytest.mark.asyncio
    async def test_no_advanced_library_leaves_validation_unaffected(self, engine: Engine, flow_name: str) -> None:
        with patch.object(LibraryRegistry, "list_libraries", return_value=[]):
            result = await engine.flow_manager.on_validate_flow_dependencies_request(
                ValidateFlowDependenciesRequest(flow_name=flow_name), _a_workflow(engine)
            )

        assert isinstance(result, ValidateFlowDependenciesResultSuccess)
        assert result.validation_succeeded is True
        assert result.exceptions == []

    @pytest.mark.asyncio
    async def test_library_hook_returning_exceptions_blocks_the_flow(self, engine: Engine, flow_name: str) -> None:
        failure = RuntimeError("flow violates a cross-library rule")
        advanced_library = AdvancedNodeLibrary()
        with (
            patch.object(advanced_library, "validate_flow_before_run", return_value=[failure]),
            patch.object(LibraryRegistry, "list_libraries", return_value=["Failing Library"]),
            patch.object(LibraryRegistry, "get_library") as mock_get_library,
        ):
            mock_get_library.return_value.get_advanced_library.return_value = advanced_library
            result = await engine.flow_manager.on_validate_flow_dependencies_request(
                ValidateFlowDependenciesRequest(flow_name=flow_name), _a_workflow(engine)
            )

        assert isinstance(result, ValidateFlowDependenciesResultSuccess)
        assert result.validation_succeeded is False
        # The library's own exception passes through unwrapped, same shape as a node-level failure.
        assert result.exceptions == [failure]

    @pytest.mark.asyncio
    async def test_library_hook_returning_a_bare_exception_is_coerced_to_a_list(
        self, engine: Engine, flow_name: str
    ) -> None:
        """A hook returning one exception instead of a list is an easy typo; it shouldn't crash extend()."""
        failure = RuntimeError("flow violates a cross-library rule")
        advanced_library = AdvancedNodeLibrary()
        with (
            patch.object(advanced_library, "validate_flow_before_run", return_value=failure),
            patch.object(LibraryRegistry, "list_libraries", return_value=["Failing Library"]),
            patch.object(LibraryRegistry, "get_library") as mock_get_library,
        ):
            mock_get_library.return_value.get_advanced_library.return_value = advanced_library
            result = await engine.flow_manager.on_validate_flow_dependencies_request(
                ValidateFlowDependenciesRequest(flow_name=flow_name), _a_workflow(engine)
            )

        assert isinstance(result, ValidateFlowDependenciesResultSuccess)
        assert result.validation_succeeded is False
        assert result.exceptions == [failure]

    @pytest.mark.asyncio
    async def test_library_hook_raising_blocks_the_flow(self, engine: Engine, flow_name: str) -> None:
        failure = RuntimeError("the hook itself blew up")
        advanced_library = AdvancedNodeLibrary()
        with (
            patch.object(advanced_library, "validate_flow_before_run", side_effect=failure),
            patch.object(LibraryRegistry, "list_libraries", return_value=["Failing Library"]),
            patch.object(LibraryRegistry, "get_library") as mock_get_library,
        ):
            mock_get_library.return_value.get_advanced_library.return_value = advanced_library
            result = await engine.flow_manager.on_validate_flow_dependencies_request(
                ValidateFlowDependenciesRequest(flow_name=flow_name), _a_workflow(engine)
            )

        assert isinstance(result, ValidateFlowDependenciesResultSuccess)
        assert result.validation_succeeded is False
        assert result.exceptions == [failure]

    @pytest.mark.asyncio
    async def test_subflow_start_skips_library_hooks(self, engine: Engine, flow_name: str) -> None:
        advanced_library = AdvancedNodeLibrary()
        with (
            patch.object(
                advanced_library, "validate_flow_before_run", return_value=[RuntimeError("should not run")]
            ) as hook,
            patch.object(LibraryRegistry, "list_libraries", return_value=["Some Library"]),
            patch.object(LibraryRegistry, "get_library") as mock_get_library,
        ):
            mock_get_library.return_value.get_advanced_library.return_value = advanced_library
            result = await engine.flow_manager._validate_flow_dependencies(
                _a_workflow(engine), flow_name, None, run_library_validation=False
            )

        assert isinstance(result, ValidateFlowDependenciesResultSuccess)
        assert result.validation_succeeded is True
        hook.assert_not_called()

    @pytest.mark.asyncio
    async def test_every_failing_library_is_collected(self, engine: Engine, flow_name: str) -> None:
        first_failure = RuntimeError("first library failed")
        second_failure = RuntimeError("second library failed")
        first_library = AdvancedNodeLibrary()
        second_library = AdvancedNodeLibrary()
        with (
            patch.object(first_library, "validate_flow_before_run", return_value=[first_failure]) as first_hook,
            patch.object(second_library, "validate_flow_before_run", return_value=[second_failure]) as second_hook,
            patch.object(LibraryRegistry, "list_libraries", return_value=["First Library", "Second Library"]),
            patch.object(LibraryRegistry, "get_library") as mock_get_library,
        ):
            mock_get_library.side_effect = lambda name: {
                "First Library": MagicMock(get_advanced_library=MagicMock(return_value=first_library)),
                "Second Library": MagicMock(get_advanced_library=MagicMock(return_value=second_library)),
            }[name]
            result = await engine.flow_manager.on_validate_flow_dependencies_request(
                ValidateFlowDependenciesRequest(flow_name=flow_name), _a_workflow(engine)
            )

        assert isinstance(result, ValidateFlowDependenciesResultSuccess)
        assert result.validation_succeeded is False
        assert result.exceptions == [first_failure, second_failure]
        first_hook.assert_called_once()
        second_hook.assert_called_once()


class TestNodesWithGroupChildren:
    """FlowManager._nodes_with_group_children expands groups so the library hook sees their children."""

    def test_flat_list_is_returned_unchanged(self) -> None:
        from griptape_nodes.retained_mode.managers.flow_manager import FlowManager

        plain_node = MagicMock(spec=BaseNode)
        assert FlowManager._nodes_with_group_children([plain_node]) == [plain_node]

    def test_group_children_are_included(self) -> None:
        from griptape_nodes.retained_mode.managers.flow_manager import FlowManager

        child_a = MagicMock(spec=BaseNode)
        child_b = MagicMock(spec=BaseNode)
        group = MagicMock(spec=BaseNodeGroup)
        group.nodes = {"a": child_a, "b": child_b}

        expanded = FlowManager._nodes_with_group_children([group])

        assert group in expanded
        assert child_a in expanded
        assert child_b in expanded

    def test_nested_groups_are_walked_to_any_depth(self) -> None:
        from griptape_nodes.retained_mode.managers.flow_manager import FlowManager

        grandchild = MagicMock(spec=BaseNode)
        inner_group = MagicMock(spec=BaseNodeGroup)
        inner_group.nodes = {"grandchild": grandchild}
        outer_group = MagicMock(spec=BaseNodeGroup)
        outer_group.nodes = {"inner": inner_group}

        expanded = FlowManager._nodes_with_group_children([outer_group])

        assert outer_group in expanded
        assert inner_group in expanded
        assert grandchild in expanded


class TestListNodesInFlowRequest:
    """Tests for FlowManager.on_list_nodes_in_flow_request node_types filter."""

    def _make_flow(self, nodes: dict) -> object:
        from unittest.mock import MagicMock

        fake_flow = MagicMock()
        fake_flow.name = "test_flow"
        fake_flow.nodes = nodes
        return fake_flow

    def _run_request(self, engine: Engine, flow: object, request: object) -> object:
        from unittest.mock import patch

        from griptape_nodes.retained_mode.managers.flow_manager import ControlFlow

        flow_manager = engine.flow_manager
        engine.context_manager.push_workflow("wf")
        workflow = engine.current_workflow()
        with patch.object(
            workflow.objects,
            "get_as_type",
            side_effect=lambda _name, typ: flow if typ is ControlFlow else None,
        ):
            return flow_manager.on_list_nodes_in_flow_request(request, workflow)  # type: ignore[arg-type]

    def test_no_filter_returns_all_nodes(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.flow_events import ListNodesInFlowRequest, ListNodesInFlowResultSuccess

        class NoteNode:
            pass

        flow = self._make_flow({"Note_1": NoteNode(), "Note_2": NoteNode()})
        result = self._run_request(engine, flow, ListNodesInFlowRequest(flow_name="test_flow"))

        assert isinstance(result, ListNodesInFlowResultSuccess)
        assert set(result.node_names) == {"Note_1", "Note_2"}

    def test_filter_by_matching_class_name_returns_subset(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.flow_events import ListNodesInFlowRequest, ListNodesInFlowResultSuccess

        class NoteNode:
            pass

        class AgentNode:
            pass

        flow = self._make_flow({"note_1": NoteNode(), "agent_1": AgentNode(), "note_2": NoteNode()})
        result = self._run_request(engine, flow, ListNodesInFlowRequest(flow_name="test_flow", node_types=["NoteNode"]))

        assert isinstance(result, ListNodesInFlowResultSuccess)
        assert set(result.node_names) == {"note_1", "note_2"}

    def test_filter_by_nonexistent_class_name_returns_empty(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.flow_events import ListNodesInFlowRequest, ListNodesInFlowResultSuccess

        class NoteNode:
            pass

        flow = self._make_flow({"note_1": NoteNode()})
        result = self._run_request(
            engine, flow, ListNodesInFlowRequest(flow_name="test_flow", node_types=["NonExistentClass"])
        )

        assert isinstance(result, ListNodesInFlowResultSuccess)
        assert result.node_names == []

    def test_filter_with_empty_list_returns_empty(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.flow_events import ListNodesInFlowRequest, ListNodesInFlowResultSuccess

        class NoteNode:
            pass

        flow = self._make_flow({"note_1": NoteNode()})
        result = self._run_request(engine, flow, ListNodesInFlowRequest(flow_name="test_flow", node_types=[]))

        assert isinstance(result, ListNodesInFlowResultSuccess)
        assert result.node_names == []

    def test_filter_with_multiple_types_returns_union(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.flow_events import ListNodesInFlowRequest, ListNodesInFlowResultSuccess

        class NoteNode:
            pass

        class AgentNode:
            pass

        class OtherNode:
            pass

        flow = self._make_flow({"note_1": NoteNode(), "agent_1": AgentNode(), "other_1": OtherNode()})
        result = self._run_request(
            engine,
            flow,
            ListNodesInFlowRequest(flow_name="test_flow", node_types=["NoteNode", "AgentNode"]),
        )

        assert isinstance(result, ListNodesInFlowResultSuccess)
        assert set(result.node_names) == {"note_1", "agent_1"}


class TestAutoLayoutFlowRequest:
    """Tests for FlowManager.on_auto_layout_flow_request."""

    def _cleanup(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.object_events import ClearAllObjectStateRequest

        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))

    def _bootstrap_workflow_and_flow(self, engine: Engine, workflow: str, flow: str) -> None:
        """Push a workflow + create a flow without depending on any sibling bootstrap PR."""
        from griptape_nodes.retained_mode.events.flow_events import CreateFlowRequest, CreateFlowResultSuccess

        self._cleanup(engine)
        engine.context_manager.push_workflow(workflow)
        result = engine.handle_request(
            CreateFlowRequest(parent_flow_name=None, flow_name=flow, set_as_new_context=True)
        )
        assert isinstance(result, CreateFlowResultSuccess)

    def _bootstrap_graph(self, engine: Engine) -> str:
        """Create a small Workflow + Flow + 3 chained Note nodes (A -> B -> C) for layout tests.

        Uses `Note` from the registered Griptape Nodes Library because it has data params that
        can actually be connected end to end without triggering LLM calls or external deps.
        """
        from griptape_nodes.retained_mode.events.connection_events import CreateConnectionRequest
        from griptape_nodes.retained_mode.events.node_events import CreateNodeRequest, CreateNodeResultSuccess

        self._bootstrap_workflow_and_flow(engine, workflow="layout_wf", flow="layout_flow")

        names = []
        for desired in ("A", "B", "C"):
            result = engine.handle_request(CreateNodeRequest(node_type="Note", node_name=desired))
            assert isinstance(result, CreateNodeResultSuccess)
            names.append(result.node_name)

        # Wire A -> B -> C on the Note node's text parameter.
        for source, target in itertools.pairwise(names):
            conn_result = engine.handle_request(
                CreateConnectionRequest(
                    source_node_name=source,
                    source_parameter_name="note",
                    target_node_name=target,
                    target_parameter_name="note",
                )
            )
            # We don't strictly need this to succeed for layout tests (layout runs even without edges),
            # but the chain is what makes the topological case interesting.
            _ = conn_result

        return "layout_flow"

    @pytest.mark.asyncio
    async def test_fails_cleanly_when_no_flow_in_context_and_no_name(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.flow_events import (
            AutoLayoutFlowRequest,
            AutoLayoutFlowResultFailure,
        )

        self._cleanup(engine)
        engine.context_manager.push_workflow("no_flow_wf")
        flow_manager = engine.flow_manager

        result = await flow_manager.on_auto_layout_flow_request(AutoLayoutFlowRequest(), engine.current_workflow())

        assert isinstance(result, AutoLayoutFlowResultFailure)

    @pytest.mark.asyncio
    async def test_lays_out_linear_chain_into_columns(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.flow_events import (
            AutoLayoutFlowRequest,
            AutoLayoutFlowResultSuccess,
        )

        flow_name = self._bootstrap_graph(engine)
        flow_manager = engine.flow_manager

        result = await flow_manager.on_auto_layout_flow_request(
            AutoLayoutFlowRequest(
                flow_name=flow_name,
                origin_x=10.0,
                origin_y=20.0,
                layer_spacing=100.0,
                row_spacing=50.0,
            ),
            engine.current_workflow(),
        )

        assert isinstance(result, AutoLayoutFlowResultSuccess)

        # A -> B -> C on the single data edge makes them land in three separate columns at y=20.
        positions = {p.node_name: (p.x, p.y) for p in result.positioned_nodes}
        assert positions["A"] == (10.0, 20.0)
        assert positions["B"] == (110.0, 20.0)
        assert positions["C"] == (210.0, 20.0)

        # Metadata was actually written on the live node objects.
        flow = flow_manager.get_flow_by_name(flow_name)
        assert flow.nodes["A"].metadata["position"] == {"x": 10.0, "y": 20.0}
        assert flow.nodes["C"].metadata["position"] == {"x": 210.0, "y": 20.0}

        self._cleanup(engine)

    @pytest.mark.asyncio
    async def test_empty_flow_is_handled_gracefully(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.flow_events import (
            AutoLayoutFlowRequest,
            AutoLayoutFlowResultSuccess,
        )

        self._bootstrap_workflow_and_flow(engine, workflow="empty_wf", flow="empty_flow")

        flow_manager = engine.flow_manager
        result = await flow_manager.on_auto_layout_flow_request(
            AutoLayoutFlowRequest(flow_name="empty_flow"), engine.current_workflow()
        )

        assert isinstance(result, AutoLayoutFlowResultSuccess)
        assert result.positioned_nodes == []

        self._cleanup(engine)


class TestExcludeSubflowGroupChildren:
    """Tests for FlowManager.exclude_subflow_group_children.

    This scope/ownership filter drops nodes owned by a SubflowNodeGroup so they are not seeded
    directly into a DAG (they run inside their group's own subflow). The top-level queue applies
    it to keep group members out of the cross-flow run; the isolated-subflow path deliberately
    does NOT, because within a group's own subflow those members are exactly what must resolve.
    """

    def test_drops_only_subflow_group_children(self, engine: Engine) -> None:
        from unittest.mock import MagicMock

        from griptape_nodes.exe_types.node_groups.subflow_node_group import SubflowNodeGroup
        from griptape_nodes.exe_types.node_types import BaseNode

        flow_manager = engine.flow_manager

        child = MagicMock(spec=BaseNode)
        child.name = "child"
        child.parent_group = MagicMock(spec=SubflowNodeGroup)

        free = MagicMock(spec=BaseNode)
        free.name = "free"
        free.parent_group = None

        # A parent_group that is not a SubflowNodeGroup must not be excluded.
        other_group_child = MagicMock(spec=BaseNode)
        other_group_child.name = "other_group_child"
        other_group_child.parent_group = MagicMock(spec=BaseNode)

        kept = flow_manager.exclude_subflow_group_children([child, free, other_group_child])

        assert [node.name for node in kept] == ["free", "other_group_child"]

    def test_empty_input_returns_empty(self, engine: Engine) -> None:
        flow_manager = engine.flow_manager

        assert flow_manager.exclude_subflow_group_children([]) == []


class TestGetInvolvedNodeNames:
    """Tests for FlowManager.get_involved_node_names.

    A group's children live in the group's own ``nodes`` dict, not the flow's, so the editor --
    which gates a node's run status on involvement -- could never light up the inside of a running
    group. This walk expands groups to any depth so the announcement names every node a viewer can
    see on the canvas.
    """

    def test_expands_group_children_to_any_depth(self, engine: Engine) -> None:
        def plain_node(name: str) -> MagicMock:
            node = MagicMock(spec=BaseNode)
            node.name = name
            return node

        def group(name: str, *children: MagicMock) -> MagicMock:
            node = MagicMock(spec=BaseNodeGroup)
            node.name = name
            node.nodes = {child.name: child for child in children}
            return node

        inner_group = group("inner_group", plain_node("deep_child"))
        outer_group = group("outer_group", plain_node("child"), inner_group)
        flow = MagicMock(spec=ControlFlow)
        flow.nodes = {"loose": plain_node("loose"), "outer_group": outer_group}

        involved = engine.flow_manager.get_involved_node_names(flow)

        assert sorted(involved) == ["child", "deep_child", "inner_group", "loose", "outer_group"]

    def test_a_child_the_flow_still_holds_is_named_once(self, engine: Engine) -> None:
        """A plain group leaves its children in the flow's ``nodes`` too, so the walk meets them twice.

        Only a SubflowNodeGroup relocates its children into a subflow; a plain BaseNodeGroup takes a
        node into its own dict and the flow goes on holding it. That is the ordinary, well-formed
        shape for such a group, and the announcement must not name the child twice because of it.
        """
        child = MagicMock(spec=BaseNode)
        child.name = "child"
        group = MagicMock(spec=BaseNodeGroup)
        group.name = "group"
        group.nodes = {"child": child}
        flow = MagicMock(spec=ControlFlow)
        flow.nodes = {"group": group, "child": child}

        involved = engine.flow_manager.get_involved_node_names(flow)

        assert sorted(involved) == ["child", "group"]

    def test_group_cycle_terminates(self, engine: Engine) -> None:
        """A malformed group that contains itself must not hang the walk."""
        cyclic_group = MagicMock(spec=BaseNodeGroup)
        cyclic_group.name = "cyclic_group"
        cyclic_group.nodes = {"cyclic_group": cyclic_group}
        flow = MagicMock(spec=ControlFlow)
        flow.nodes = {"cyclic_group": cyclic_group}

        assert engine.flow_manager.get_involved_node_names(flow) == ["cyclic_group"]

    def test_empty_flow_returns_empty(self, engine: Engine) -> None:
        flow = MagicMock(spec=ControlFlow)
        flow.nodes = {}

        assert engine.flow_manager.get_involved_node_names(flow) == []


class TestClassifyNodesForDag:
    """Tests for FlowManager.classify_nodes_for_dag_in.

    The classifier is scope-agnostic: it buckets an arbitrary list of nodes into start /
    control-entry / data-sink roles based purely on the connection graph. It backs both the
    top-level queue and isolated subflow seeding, so these tests lock in each branch. Real node
    subclasses and a real Connections object are used so the Parameter/Connection semantics match
    production; only the workflow's connections are swapped for the crafted graph.
    """

    @staticmethod
    def _classify(engine: Engine, nodes: list, connections: Connections) -> DagNodeCategories:
        from unittest.mock import patch

        engine.context_manager.push_workflow("wf")
        workflow = engine.current_workflow()
        with patch.object(workflow.flows, "connections", connections):
            return engine.flow_manager.classify_nodes_for_dag_in(workflow, nodes)

    def test_start_node_is_a_start_node(self, engine: Engine) -> None:
        start = _ClassifyStartNode("Start")
        data = _ClassifyDataNode("Data")
        connections = Connections()
        connections.add_connection(start, _param(start, "value"), data, _param(data, "value"))

        categories = self._classify(engine, [start, data], connections)

        assert [node.name for node in categories.start_nodes] == ["Start"]
        # Data has an incoming data connection and no outgoing one, so it is a terminal sink.
        assert [node.name for node in categories.data_sink_nodes] == ["Data"]
        assert categories.control_nodes == []

    def test_data_node_with_external_outgoing_is_not_a_sink(self, engine: Engine) -> None:
        upstream = _ClassifyDataNode("Upstream")
        downstream = _ClassifyDataNode("Downstream")
        connections = Connections()
        connections.add_connection(upstream, _param(upstream, "value"), downstream, _param(downstream, "value"))

        categories = self._classify(engine, [upstream, downstream], connections)

        # Only the leaf (Downstream) is a sink; Upstream feeds a downstream node so it is skipped.
        assert [node.name for node in categories.data_sink_nodes] == ["Downstream"]
        assert categories.start_nodes == []
        assert categories.control_nodes == []

    def test_control_chain_first_node_is_control_entry(self, engine: Engine) -> None:
        first = _ClassifyControlNode("First")
        second = _ClassifyControlNode("Second")
        connections = Connections()
        connections.add_connection(first, _param(first, "exec_out"), second, _param(second, "exec_in"))

        categories = self._classify(engine, [first, second], connections)

        # First drives the control flow; Second has an external incoming control edge so the
        # forward control walk reaches it and it is not seeded as an entry node.
        assert [node.name for node in categories.control_nodes] == ["First"]
        assert categories.start_nodes == []
        assert categories.data_sink_nodes == []

    def test_control_node_without_control_connections_is_treated_as_data_sink(self, engine: Engine) -> None:
        lone = _ClassifyControlNode("Lone")
        connections = Connections()

        categories = self._classify(engine, [lone], connections)

        # Control params exist but are unused, so the node is a plain data node with no outgoing
        # connection, i.e. a terminal sink.
        assert [node.name for node in categories.data_sink_nodes] == ["Lone"]
        assert categories.control_nodes == []
        assert categories.start_nodes == []

    def test_internal_node_group_outgoing_does_not_disqualify_sink(self, engine: Engine) -> None:
        source = _ClassifyDataNode("Source")
        target = _ClassifyDataNode("Target")
        connections = Connections()
        connections.add_connection(
            source,
            _param(source, "value"),
            target,
            _param(target, "value"),
            is_node_group_internal=True,
        )

        categories = self._classify(engine, [source, target], connections)

        # Internal NodeGroup connections do not count as external outgoing, so both nodes remain
        # terminal sinks.
        assert sorted(node.name for node in categories.data_sink_nodes) == ["Source", "Target"]

    def test_empty_scope_returns_empty_categories(self, engine: Engine) -> None:
        categories = self._classify(engine, [], Connections())

        assert categories.start_nodes == []
        assert categories.control_nodes == []
        assert categories.data_sink_nodes == []


@pytest.fixture
def clean_object_state(engine: Engine) -> Generator[None, None, None]:
    """Clear all object state around a test so leftover flows never bleed across tests.

    Yield-based so the teardown clear runs even when the test body fails.
    """
    engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
    try:
        yield
    finally:
        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))


class TestSerializeFlowSkipsTransientChildFlows:
    """A child flow flagged ``transient`` in its metadata is omitted from serialization.

    Transient flows are runtime-only artifacts (e.g. a subflow a node imports at execution time);
    they must not be baked into the saved workflow, so ``on_serialize_flow_to_commands`` skips them
    while still serializing ordinary child flows.
    """

    @pytest.mark.usefixtures("clean_object_state")
    def test_transient_child_flow_is_not_serialized(self, engine: Engine) -> None:
        engine.context_manager.push_workflow("transient_wf")

        parent = engine.handle_request(
            CreateFlowRequest(parent_flow_name=None, flow_name="parent", set_as_new_context=True)
        )
        assert isinstance(parent, CreateFlowResultSuccess)
        keep = engine.handle_request(
            CreateFlowRequest(parent_flow_name=parent.flow_name, flow_name="child_keep", set_as_new_context=False)
        )
        assert isinstance(keep, CreateFlowResultSuccess)
        transient = engine.handle_request(
            CreateFlowRequest(parent_flow_name=parent.flow_name, flow_name="child_transient", set_as_new_context=False)
        )
        assert isinstance(transient, CreateFlowResultSuccess)

        flow_manager = engine.flow_manager
        flow_manager.get_flow_by_name(transient.flow_name).metadata[TRANSIENT_KEY] = True

        result = flow_manager.serialization.on_serialize_flow_to_commands(
            SerializeFlowToCommandsRequest(flow_name=parent.flow_name, include_create_flow_command=True),
            engine.current_workflow(),
        )
        assert isinstance(result, SerializeFlowToCommandsResultSuccess)

        serialized_child_flows = {sub.flow_name for sub in result.serialized_flow_commands.sub_flows_commands}
        assert keep.flow_name in serialized_child_flows
        assert transient.flow_name not in serialized_child_flows

    @pytest.mark.usefixtures("clean_object_state")
    def test_transient_child_flow_internal_connections_do_not_fail_serialization(self, engine: Engine) -> None:
        """A transient child flow with internal connections must not break the parent save.

        Transient flows are skipped by node serialization, so their nodes never enter the UUID map.
        Their connections must be skipped too — otherwise the connection pass would look up a node
        that isn't in the map and fail the whole save with "node not found in UUID map".
        """
        from griptape_nodes.retained_mode.events.connection_events import CreateConnectionRequest
        from griptape_nodes.retained_mode.events.node_events import CreateNodeRequest, CreateNodeResultSuccess

        engine.context_manager.push_workflow("transient_conn_wf")
        parent = engine.handle_request(
            CreateFlowRequest(parent_flow_name=None, flow_name="parent", set_as_new_context=True)
        )
        assert isinstance(parent, CreateFlowResultSuccess)
        transient = engine.handle_request(
            CreateFlowRequest(parent_flow_name=parent.flow_name, flow_name="child_transient", set_as_new_context=False)
        )
        assert isinstance(transient, CreateFlowResultSuccess)

        flow_manager = engine.flow_manager
        flow_manager.get_flow_by_name(transient.flow_name).metadata[TRANSIENT_KEY] = True

        # Two connected Note nodes INSIDE the transient flow (Note has connectable data params
        # and no external deps). This mirrors a per-iteration loop-body flow's internal wiring.
        with engine.context_manager.flow(transient.flow_name):
            node_names = []
            for desired in ("A", "B"):
                created = engine.handle_request(CreateNodeRequest(node_type="Note", node_name=desired))
                assert isinstance(created, CreateNodeResultSuccess)
                node_names.append(created.node_name)
            engine.handle_request(
                CreateConnectionRequest(
                    source_node_name=node_names[0],
                    source_parameter_name="note",
                    target_node_name=node_names[1],
                    target_parameter_name="note",
                )
            )

        # Serialization must succeed (not fail on the transient flow's internal connection) and
        # must not include the transient flow.
        result = flow_manager.serialization.on_serialize_flow_to_commands(
            SerializeFlowToCommandsRequest(flow_name=parent.flow_name, include_create_flow_command=True),
            engine.current_workflow(),
        )
        assert isinstance(result, SerializeFlowToCommandsResultSuccess), result

        serialized_child_flows = {sub.flow_name for sub in result.serialized_flow_commands.sub_flows_commands}
        assert transient.flow_name not in serialized_child_flows
        # No connection referencing the transient flow's nodes should have been emitted.
        assert result.serialized_flow_commands.serialized_connections == []


class TestDeleteIterationFlows:
    """NodeExecutor._delete_iteration_flows tears down every tracked iteration flow.

    This is the cleanup guarantee for iterative execution: whatever was deserialized must be gone
    once the loop is no longer running, on every exit path. The helper must also tolerate a flow
    that is already gone (e.g. a partially-run iteration cleaned itself up) without erroring.
    """

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("clean_object_state")
    async def test_deletes_all_tracked_flows(self, engine: Engine) -> None:
        from griptape_nodes.common.node_executor import NodeExecutor

        engine.context_manager.push_workflow("cleanup_wf")
        engine.handle_request(CreateFlowRequest(parent_flow_name=None, flow_name="parent", set_as_new_context=True))

        object_manager = engine.object_manager
        deserialized_flows: list[tuple[int, str, dict[str, str]]] = []
        for i in range(3):
            created = engine.handle_request(
                CreateFlowRequest(parent_flow_name="parent", flow_name=f"iter_{i}", set_as_new_context=False)
            )
            assert isinstance(created, CreateFlowResultSuccess)
            deserialized_flows.append((i, created.flow_name, {}))

        # Delete one flow out from under the helper to prove it tolerates an already-gone flow.
        already_gone = deserialized_flows[1][1]
        engine.handle_request(DeleteFlowRequest(flow_name=already_gone))
        assert object_manager.attempt_get_object_by_name(already_gone) is None

        executor = NodeExecutor(engine=engine)
        await executor._delete_iteration_flows(engine.current_workflow(), deserialized_flows, engine.event_manager)

        for _, flow_name, _ in deserialized_flows:
            assert object_manager.attempt_get_object_by_name(flow_name) is None


class TestDeleteFlowByName:
    """Deleting a flow by name leaves no reference to it in the current context."""

    @pytest.mark.usefixtures("clean_object_state")
    def test_deleting_the_current_flow_by_name_leaves_it_current_no_longer(self, engine: Engine) -> None:
        engine.context_manager.push_workflow("delete_by_name_wf")
        created = engine.handle_request(
            CreateFlowRequest(parent_flow_name=None, flow_name="canvas", set_as_new_context=True)
        )
        assert isinstance(created, CreateFlowResultSuccess)

        result = engine.handle_request(DeleteFlowRequest(flow_name=created.flow_name))

        assert isinstance(result, DeleteFlowResultSuccess)
        assert not engine.current_workflow().context.has_current_flow()

    @pytest.mark.usefixtures("clean_object_state")
    def test_deleting_a_flow_by_name_leaves_the_current_flow_current(self, engine: Engine) -> None:
        engine.context_manager.push_workflow("delete_other_by_name_wf")
        canvas = engine.handle_request(
            CreateFlowRequest(parent_flow_name=None, flow_name="canvas", set_as_new_context=True)
        )
        assert isinstance(canvas, CreateFlowResultSuccess)
        child = engine.handle_request(
            CreateFlowRequest(parent_flow_name=canvas.flow_name, flow_name="child", set_as_new_context=False)
        )
        assert isinstance(child, CreateFlowResultSuccess)

        result = engine.handle_request(DeleteFlowRequest(flow_name=child.flow_name))

        assert isinstance(result, DeleteFlowResultSuccess)
        assert engine.current_workflow().context.get_current_flow().name == canvas.flow_name

    @pytest.mark.usefixtures("clean_object_state")
    def test_deleting_a_flow_with_children_leaves_the_current_flow_current(self, engine: Engine) -> None:
        engine.context_manager.push_workflow("delete_parent_by_name_wf")
        canvas = engine.handle_request(
            CreateFlowRequest(parent_flow_name=None, flow_name="canvas", set_as_new_context=True)
        )
        assert isinstance(canvas, CreateFlowResultSuccess)
        parent = engine.handle_request(
            CreateFlowRequest(parent_flow_name=canvas.flow_name, flow_name="parent", set_as_new_context=False)
        )
        assert isinstance(parent, CreateFlowResultSuccess)
        grandchild = engine.handle_request(
            CreateFlowRequest(parent_flow_name=parent.flow_name, flow_name="grandchild", set_as_new_context=False)
        )
        assert isinstance(grandchild, CreateFlowResultSuccess)

        result = engine.handle_request(DeleteFlowRequest(flow_name=parent.flow_name))

        assert isinstance(result, DeleteFlowResultSuccess)
        assert engine.current_workflow().context.get_current_flow().name == canvas.flow_name


class TestGetEnclosingFlow:
    """`get_enclosing_flow` steps up to the owner of an iteration flow, and to the parent for any other flow."""

    @pytest.mark.usefixtures("clean_object_state")
    def test_returns_the_parent_for_an_ordinary_flow(self, engine: Engine) -> None:
        engine.context_manager.push_workflow("enclosing_parent_wf")
        top = engine.handle_request(CreateFlowRequest(parent_flow_name=None, flow_name="top", set_as_new_context=False))
        assert isinstance(top, CreateFlowResultSuccess)
        child = engine.handle_request(
            CreateFlowRequest(parent_flow_name=top.flow_name, flow_name="child", set_as_new_context=False)
        )
        assert isinstance(child, CreateFlowResultSuccess)

        assert engine.flow_manager.get_enclosing_flow(engine.current_workflow(), child.flow_name) == top.flow_name
        assert engine.flow_manager.get_enclosing_flow(engine.current_workflow(), top.flow_name) is None

    @pytest.mark.usefixtures("clean_object_state")
    def test_returns_the_owner_for_an_iteration_flow(self, engine: Engine) -> None:
        engine.context_manager.push_workflow("enclosing_owner_wf")
        top = engine.handle_request(CreateFlowRequest(parent_flow_name=None, flow_name="top", set_as_new_context=False))
        assert isinstance(top, CreateFlowResultSuccess)
        owner = engine.handle_request(
            CreateFlowRequest(parent_flow_name=top.flow_name, flow_name="owner", set_as_new_context=False)
        )
        assert isinstance(owner, CreateFlowResultSuccess)
        iteration = engine.handle_request(
            CreateFlowRequest(parent_flow_name=top.flow_name, flow_name="iteration", set_as_new_context=False)
        )
        assert isinstance(iteration, CreateFlowResultSuccess)

        flow_manager = engine.flow_manager
        flow_manager.record_iteration_flow_owner(engine.current_workflow(), iteration.flow_name, owner.flow_name)

        assert flow_manager.get_enclosing_flow(engine.current_workflow(), iteration.flow_name) == owner.flow_name
        # The parent link is left alone.
        assert flow_manager.get_parent_flow_in(engine.current_workflow(), iteration.flow_name) == top.flow_name

    @pytest.mark.usefixtures("clean_object_state")
    def test_deleting_the_iteration_flow_forgets_its_owner(self, engine: Engine) -> None:
        engine.context_manager.push_workflow("enclosing_delete_wf")
        top = engine.handle_request(CreateFlowRequest(parent_flow_name=None, flow_name="top", set_as_new_context=False))
        assert isinstance(top, CreateFlowResultSuccess)
        iteration = engine.handle_request(
            CreateFlowRequest(parent_flow_name=top.flow_name, flow_name="iteration", set_as_new_context=False)
        )
        assert isinstance(iteration, CreateFlowResultSuccess)
        flow_manager = engine.flow_manager
        flow_manager.record_iteration_flow_owner(engine.current_workflow(), iteration.flow_name, top.flow_name)

        delete_result = engine.handle_request(DeleteFlowRequest(flow_name=iteration.flow_name))

        assert isinstance(delete_result, DeleteFlowResultSuccess), delete_result
        assert iteration.flow_name not in engine.current_workflow().flows.iteration_flow_to_owner_flow_name

    @pytest.mark.usefixtures("clean_object_state")
    def test_ignores_an_owner_that_is_no_longer_a_flow(self, engine: Engine) -> None:
        engine.context_manager.push_workflow("enclosing_stale_wf")
        top = engine.handle_request(CreateFlowRequest(parent_flow_name=None, flow_name="top", set_as_new_context=False))
        assert isinstance(top, CreateFlowResultSuccess)
        iteration = engine.handle_request(
            CreateFlowRequest(parent_flow_name=top.flow_name, flow_name="iteration", set_as_new_context=False)
        )
        assert isinstance(iteration, CreateFlowResultSuccess)
        flow_manager = engine.flow_manager
        flow_manager.record_iteration_flow_owner(engine.current_workflow(), iteration.flow_name, "gone_flow")

        assert flow_manager.get_enclosing_flow(engine.current_workflow(), iteration.flow_name) == top.flow_name

    @pytest.mark.usefixtures("clean_object_state")
    def test_deleting_the_owner_flow_forgets_the_entries_that_point_to_it(self, engine: Engine) -> None:
        engine.context_manager.push_workflow("enclosing_delete_owner_wf")
        top = engine.handle_request(CreateFlowRequest(parent_flow_name=None, flow_name="top", set_as_new_context=False))
        assert isinstance(top, CreateFlowResultSuccess)
        owner = engine.handle_request(
            CreateFlowRequest(parent_flow_name=top.flow_name, flow_name="owner", set_as_new_context=False)
        )
        assert isinstance(owner, CreateFlowResultSuccess)
        iteration = engine.handle_request(
            CreateFlowRequest(parent_flow_name=top.flow_name, flow_name="iteration", set_as_new_context=False)
        )
        assert isinstance(iteration, CreateFlowResultSuccess)
        flow_manager = engine.flow_manager
        flow_manager.record_iteration_flow_owner(engine.current_workflow(), iteration.flow_name, owner.flow_name)

        delete_result = engine.handle_request(DeleteFlowRequest(flow_name=owner.flow_name))

        assert isinstance(delete_result, DeleteFlowResultSuccess), delete_result
        assert iteration.flow_name not in engine.current_workflow().flows.iteration_flow_to_owner_flow_name

    @pytest.mark.usefixtures("clean_object_state")
    def test_renaming_a_flow_renames_it_as_an_iteration_flow_and_as_an_owner(
        self, engine: Engine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine.context_manager.push_workflow("enclosing_rename_wf")
        top = engine.handle_request(CreateFlowRequest(parent_flow_name=None, flow_name="top", set_as_new_context=False))
        assert isinstance(top, CreateFlowResultSuccess)
        flow_manager = engine.flow_manager
        monkeypatch.setattr(
            engine.node_manager, "handle_flow_rename", Mock(spec=engine.node_manager.handle_flow_rename)
        )
        flow_manager.record_iteration_flow_owner(engine.current_workflow(), top.flow_name, "owner_a")
        flow_manager.record_iteration_flow_owner(engine.current_workflow(), "iteration_b", top.flow_name)

        flow_manager.handle_flow_rename(engine.current_workflow(), top.flow_name, "top_renamed")
        try:
            assert engine.current_workflow().flows.iteration_flow_to_owner_flow_name == {
                "top_renamed": "owner_a",
                "iteration_b": "top_renamed",
            }
        finally:
            # Only the manager's maps were renamed, so put the name back for the object cleanup.
            flow_manager.handle_flow_rename(engine.current_workflow(), "top_renamed", top.flow_name)


INNER_IMPORT = ImportedWorkflow(file_path="/workflows/inner.py", file_hash="blake2b-256:00")


def _iteration_pass(loop_node_name: str, index: int, body_node_names: dict[str, str]) -> IterationPass:
    return IterationPass(
        loop_pass=LoopPass(loop_node_name=loop_node_name, index=index, count=3, item=f"item {index}"),
        body_node_names=body_node_names,
    )


class TestLoopPassForNode:
    """`loop_pass_for_node` reads the passes recorded on the flows that run a node, innermost last."""

    @pytest.fixture
    def flows(self, engine: Engine, request: pytest.FixtureRequest) -> dict[str, str]:
        """A canvas flow holding a loop, an iteration flow running its pass, and a flow nested in that pass.

        `node_flows` maps each node to the flow it sits in, standing in for node placement.
        """
        engine.context_manager.push_workflow(f"loop_pass_{request.node.name}")
        names: dict[str, str] = {}
        for key, parent in (("canvas", None), ("outer_iteration", "canvas"), ("inner_iteration", "canvas")):
            created = engine.handle_request(
                CreateFlowRequest(
                    parent_flow_name=names.get(parent) if parent else None, flow_name=key, set_as_new_context=False
                )
            )
            assert isinstance(created, CreateFlowResultSuccess)
            names[key] = created.flow_name
        flow_manager = engine.flow_manager
        workflow = engine.current_workflow()
        flow_manager.record_iteration_flow_owner(workflow, names["outer_iteration"], names["canvas"])
        # The inner loop's node is the outer pass's copy, so its passes are owned by the outer pass's flow.
        flow_manager.record_iteration_flow_owner(workflow, names["inner_iteration"], names["outer_iteration"])
        return names

    @pytest.fixture
    def node_flows(self, engine: Engine, flows: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
        placement = {
            "Body": flows["canvas"],
            "Body_1": flows["outer_iteration"],
            "Body_2": flows["inner_iteration"],
        }
        monkeypatch.setattr(engine.current_workflow().nodes, "parent_flow_name", placement.__getitem__)
        return placement

    @pytest.mark.usefixtures("clean_object_state", "node_flows")
    def test_a_copy_reports_its_pass_and_the_node_it_stands_for(self, engine: Engine, flows: dict[str, str]) -> None:
        workflow = engine.current_workflow()
        engine.flow_manager.record_iteration_flow_pass(
            workflow, flows["outer_iteration"], _iteration_pass("ForEach", 1, {"Body_1": "Body"})
        )

        assert engine.flow_manager.loop_pass_for_node(workflow, "Body_1") == LoopPassForNode(
            placed_node_name="Body",
            passes=(_iteration_pass("ForEach", 1, {}).loop_pass,),
            body_node_names={"Body_1": "Body"},
        )

    @pytest.mark.usefixtures("clean_object_state", "node_flows")
    def test_a_nested_copy_reports_the_outer_pass_first(self, engine: Engine, flows: dict[str, str]) -> None:
        workflow = engine.current_workflow()
        flow_manager = engine.flow_manager
        flow_manager.record_iteration_flow_pass(
            workflow, flows["outer_iteration"], _iteration_pass("Outer", 1, {"Body_1": "Body"})
        )
        flow_manager.record_iteration_flow_pass(
            workflow, flows["inner_iteration"], _iteration_pass("Inner", 2, {"Body_2": "Body"})
        )

        found = flow_manager.loop_pass_for_node(workflow, "Body_2")

        assert found is not None
        assert [(loop_pass.loop_node_name, loop_pass.index) for loop_pass in found.passes] == [
            ("Outer", 1),
            ("Inner", 2),
        ]
        assert found.placed_node_name == "Body"

    @pytest.mark.usefixtures("clean_object_state", "node_flows")
    def test_a_flow_whose_pass_has_ended_reports_no_pass(self, engine: Engine, flows: dict[str, str]) -> None:
        workflow = engine.current_workflow()
        flow_manager = engine.flow_manager
        flow_manager.record_iteration_flow_pass(
            workflow, flows["outer_iteration"], _iteration_pass("ForEach", 0, {"Body_1": "Body"})
        )

        flow_manager.forget_iteration_flow_pass(workflow, flows["outer_iteration"])

        assert flow_manager.loop_pass_for_node(workflow, "Body_1") is None
        assert flows["outer_iteration"] not in workflow.flows.iteration_flow_to_pass

    @pytest.mark.usefixtures("clean_object_state", "node_flows")
    def test_a_node_in_no_pass_or_not_in_its_pass_has_none(self, engine: Engine, flows: dict[str, str]) -> None:
        workflow = engine.current_workflow()
        # The pass names no copy for Body_1, as for the engine's own Start and End nodes.
        engine.flow_manager.record_iteration_flow_pass(
            workflow, flows["outer_iteration"], _iteration_pass("ForEach", 0, {})
        )

        assert engine.flow_manager.loop_pass_for_node(workflow, "Body") is None
        assert engine.flow_manager.loop_pass_for_node(workflow, "Body_1") is None

    @pytest.mark.usefixtures("clean_object_state")
    def test_the_loops_around_a_workflow_node_do_not_reach_its_workflow(
        self, engine: Engine, flows: dict[str, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workflow = engine.current_workflow()
        flow_manager = engine.flow_manager
        names = dict(flows)
        for key, parent in (("referenced", "outer_iteration"), ("referenced_iteration", "referenced")):
            created = engine.handle_request(
                CreateFlowRequest(parent_flow_name=names[parent], flow_name=key, set_as_new_context=False)
            )
            assert isinstance(created, CreateFlowResultSuccess)
            names[key] = created.flow_name
        referenced_flow = workflow.objects.get_as_type(names["referenced"], ControlFlow)
        assert referenced_flow is not None
        workflow.flows.flow_to_referenced_workflow_name[referenced_flow] = "inner_workflow"
        flow_manager.record_iteration_flow_owner(workflow, names["referenced_iteration"], names["referenced"])
        placement = {"Shout": names["referenced"], "Shout_1": names["referenced_iteration"]}
        monkeypatch.setattr(workflow.nodes, "parent_flow_name", placement.__getitem__)
        flow_manager.record_iteration_flow_pass(
            workflow, names["outer_iteration"], _iteration_pass("Outer", 1, {"Shout": "Shout", "Shout_1": "Shout"})
        )
        flow_manager.record_iteration_flow_pass(
            workflow, names["referenced_iteration"], _iteration_pass("InnerLoop", 0, {"Shout_1": "Shout"})
        )

        assert flow_manager.loop_pass_for_node(workflow, "Shout") is None
        found = flow_manager.loop_pass_for_node(workflow, "Shout_1")
        assert found is not None
        assert [loop_pass.loop_node_name for loop_pass in found.passes] == ["InnerLoop"]

    @pytest.mark.usefixtures("clean_object_state")
    def test_deleting_an_iteration_flow_drops_its_pass(self, engine: Engine, flows: dict[str, str]) -> None:
        workflow = engine.current_workflow()
        engine.flow_manager.record_iteration_flow_pass(
            workflow, flows["outer_iteration"], _iteration_pass("ForEach", 0, {"Body_1": "Body"})
        )

        delete_result = engine.handle_request(DeleteFlowRequest(flow_name=flows["outer_iteration"]))

        assert isinstance(delete_result, DeleteFlowResultSuccess), delete_result
        assert flows["outer_iteration"] not in workflow.flows.iteration_flow_to_pass

    @pytest.mark.usefixtures("clean_object_state")
    def test_renaming_an_iteration_flow_moves_its_pass(
        self, engine: Engine, flows: dict[str, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workflow = engine.current_workflow()
        flow_manager = engine.flow_manager
        monkeypatch.setattr(
            engine.node_manager, "handle_flow_rename", Mock(spec=engine.node_manager.handle_flow_rename)
        )
        iteration_pass = _iteration_pass("ForEach", 0, {"Body_1": "Body"})
        flow_manager.record_iteration_flow_pass(workflow, flows["outer_iteration"], iteration_pass)

        flow_manager.handle_flow_rename(workflow, flows["outer_iteration"], "renamed")
        try:
            assert workflow.flows.iteration_flow_to_pass == {"renamed": iteration_pass}
        finally:
            # Only the manager's maps were renamed, so put the name back for the object cleanup.
            flow_manager.handle_flow_rename(workflow, "renamed", flows["outer_iteration"])


class TestNodeNesting:
    """`node_nesting_for` names each node that runs an imported workflow around a node, outermost first."""

    @pytest.fixture
    def flows(self, engine: Engine, request: pytest.FixtureRequest) -> dict[str, ControlFlow]:
        """A canvas flow holding two imports of `inner.py`, one inside the other, and a loop pass in the inner one.

        Nothing marks either import as run by a node: tests add the owning nodes they need.
        """
        engine.context_manager.push_workflow(f"node_nesting_{request.node.name}")
        workflow = engine.current_workflow()
        flows: dict[str, ControlFlow] = {}
        for key, parent in (
            ("canvas", None),
            ("outer_import", "canvas"),
            ("inner_import", "outer_import"),
            ("inner_iteration", "inner_import"),
        ):
            created = engine.handle_request(
                CreateFlowRequest(
                    parent_flow_name=flows[parent].name if parent else None, flow_name=key, set_as_new_context=False
                )
            )
            assert isinstance(created, CreateFlowResultSuccess)
            flow = workflow.objects.get_as_type(created.flow_name, ControlFlow)
            assert flow is not None
            flows[key] = flow
        flow_manager = engine.flow_manager
        for key in ("outer_import", "inner_import"):
            workflow.flows.flow_to_referenced_workflow_name[flows[key]] = "inner"
            flow_manager.record_imported_workflow(workflow, flows[key], INNER_IMPORT)
        flow_manager.record_iteration_flow_owner(workflow, flows["inner_iteration"].name, flows["inner_import"].name)
        return flows

    @pytest.fixture
    def placement(self, engine: Engine, flows: dict[str, ControlFlow], monkeypatch: pytest.MonkeyPatch) -> None:
        """Place `Save` in the inner import and its loop copy `Save_1` in the inner import's loop pass."""
        node_flows = {"Save": flows["inner_import"].name, "Save_1": flows["inner_iteration"].name}
        monkeypatch.setattr(engine.current_workflow().nodes, "parent_flow_name", node_flows.__getitem__)

    @pytest.mark.usefixtures("clean_object_state", "placement")
    def test_a_node_in_imports_no_node_runs_has_no_nesting(self, engine: Engine) -> None:
        """A workflow dropped onto the canvas adds no level, so outside any loop there is nothing to report."""
        assert engine.flow_manager.node_nesting_for(engine.current_workflow(), "Save") is None

    @pytest.mark.usefixtures("clean_object_state", "placement")
    def test_a_loop_in_imports_no_node_runs_reports_only_its_pass(
        self, engine: Engine, flows: dict[str, ControlFlow]
    ) -> None:
        workflow = engine.current_workflow()
        iteration_pass = _iteration_pass("Loop", 1, {"Save_1": "Save"})
        engine.flow_manager.record_iteration_flow_pass(workflow, flows["inner_iteration"].name, iteration_pass)

        assert engine.flow_manager.node_nesting_for(workflow, "Save_1") == NodeNesting(
            node_name="Save", workflow_nodes=(), loop_passes=(iteration_pass.loop_pass,)
        )

    @pytest.mark.usefixtures("clean_object_state", "placement")
    def test_each_node_running_an_import_is_a_level_named_as_its_workflow_names_it(
        self, engine: Engine, flows: dict[str, ControlFlow]
    ) -> None:
        """The canvas node is depth 1. Inside an import, the import's renames are undone."""
        workflow = engine.current_workflow()
        _place_runner(engine, flows["canvas"], "Runner", runs=flows["outer_import"])
        _place_runner(engine, flows["outer_import"], "Again_1", runs=flows["inner_import"])
        workflow.nodes.name_in_imported_workflow.update({"Again_1": "Again", "Save": "Save", "Loop_1": "Loop"})
        iteration_pass = _iteration_pass("Loop_1", 1, {"Save_1": "Save"})
        engine.flow_manager.record_iteration_flow_pass(workflow, flows["inner_iteration"].name, iteration_pass)

        found = engine.flow_manager.node_nesting_for(workflow, "Save_1")

        assert found == NodeNesting(
            node_name="Save",
            workflow_nodes=(
                WorkflowNodeLevel(
                    node_name="Runner",
                    workflow_name="inner",
                    workflow_file_path=INNER_IMPORT.file_path,
                    workflow_file_hash=INNER_IMPORT.file_hash,
                    depth=1,
                    loop_passes=(),
                ),
                WorkflowNodeLevel(
                    node_name="Again",
                    workflow_name="inner",
                    workflow_file_path=INNER_IMPORT.file_path,
                    workflow_file_hash=INNER_IMPORT.file_hash,
                    depth=2,
                    loop_passes=(),
                ),
            ),
            loop_passes=(replace(iteration_pass.loop_pass, loop_node_name="Loop"),),
        )

    @pytest.mark.usefixtures("clean_object_state", "placement")
    def test_a_runner_moved_into_a_group_after_importing_keeps_its_level(
        self, engine: Engine, flows: dict[str, ControlFlow]
    ) -> None:
        """A runner keeps its import when moved, so the walk goes on from the runner's flow, not the import's parent."""
        workflow = engine.current_workflow()
        group = engine.handle_request(
            CreateFlowRequest(parent_flow_name=flows["canvas"].name, flow_name="group", set_as_new_context=False)
        )
        assert isinstance(group, CreateFlowResultSuccess)
        group_flow = workflow.objects.get_as_type(group.flow_name, ControlFlow)
        assert group_flow is not None
        group_pass = _iteration_pass("Group Loop", 2, {"Runner_1": "Runner"})
        engine.flow_manager.record_iteration_flow_pass(workflow, group_flow.name, group_pass)
        _place_runner(engine, group_flow, "Runner_1", runs=flows["outer_import"])
        _place_runner(engine, flows["outer_import"], "Again", runs=flows["inner_import"])

        found = engine.flow_manager.node_nesting_for(workflow, "Save")

        assert found is not None
        assert [(level.node_name, level.depth, level.loop_passes) for level in found.workflow_nodes] == [
            ("Runner", 1, (group_pass.loop_pass,)),
            ("Again", 2, ()),
        ]

    @pytest.mark.usefixtures("clean_object_state", "placement")
    def test_a_runner_inside_the_import_it_runs_ends_the_walk(
        self, engine: Engine, flows: dict[str, ControlFlow], caplog: pytest.LogCaptureFixture
    ) -> None:
        """Runners that each sit inside the other's import would walk round forever, so the node is not nested."""
        workflow = engine.current_workflow()
        _place_runner(engine, flows["inner_import"], "Runner", runs=flows["outer_import"])
        _place_runner(engine, flows["outer_import"], "Again", runs=flows["inner_import"])

        with caplog.at_level(logging.WARNING, logger="griptape_nodes"):
            found = engine.flow_manager.node_nesting_for(workflow, "Save")

        assert found is None
        assert "runs inside itself" in caplog.text


class TestIsImportedWorkflowTopFlow:
    """`is_imported_workflow_top_flow` picks out the top flow of an import from its other flows."""

    @pytest.fixture
    def flows(self, engine: Engine, request: pytest.FixtureRequest) -> dict[str, ControlFlow]:
        """A canvas flow, an imported workflow's flow inside it, and a group's subflow inside that import."""
        engine.context_manager.push_workflow(f"imported_top_flow_{request.node.name}")
        workflow = engine.current_workflow()
        flows: dict[str, ControlFlow] = {}
        for key, parent, metadata in (
            ("canvas", None, {}),
            ("imported", "canvas", {}),
            ("group", "imported", {"flow_type": NODE_GROUP_FLOW}),
        ):
            created = engine.handle_request(
                CreateFlowRequest(
                    parent_flow_name=flows[parent].name if parent else None,
                    flow_name=key,
                    set_as_new_context=False,
                    metadata=metadata,
                )
            )
            assert isinstance(created, CreateFlowResultSuccess)
            flow = workflow.objects.get_as_type(created.flow_name, ControlFlow)
            assert flow is not None
            flows[key] = flow
        # An import tags every flow it creates with the workflow it imported, its groups' subflows too.
        for key in ("imported", "group"):
            workflow.flows.flow_to_referenced_workflow_name[flows[key]] = "inner_workflow"
        return flows

    @pytest.mark.usefixtures("clean_object_state")
    def test_only_the_imported_workflows_own_flow_is_its_top_flow(
        self, engine: Engine, flows: dict[str, ControlFlow]
    ) -> None:
        workflow = engine.current_workflow()
        flow_manager = engine.flow_manager

        assert flow_manager.is_imported_workflow_top_flow(workflow, flows["imported"])
        assert not flow_manager.is_imported_workflow_top_flow(workflow, flows["group"])
        assert not flow_manager.is_imported_workflow_top_flow(workflow, flows["canvas"])


class TestReparentFlow:
    """Moving a Flow under a new parent, which is how a nested group's subflow finds its home.

    When a node group is nested inside another, the inner group's subflow has to become a child of
    the outer group's subflow. Serialization walks parent/child links, so a subflow left parented to
    the top-level flow is written outside its enclosing group and its members vanish on load.
    """

    @pytest.mark.usefixtures("clean_object_state")
    def test_moves_flow_under_new_parent(self, engine: Engine) -> None:
        engine.context_manager.push_workflow("reparent_wf")
        top = engine.handle_request(CreateFlowRequest(parent_flow_name=None, flow_name="top", set_as_new_context=False))
        assert isinstance(top, CreateFlowResultSuccess)
        outer = engine.handle_request(
            CreateFlowRequest(parent_flow_name=top.flow_name, flow_name="outer", set_as_new_context=False)
        )
        assert isinstance(outer, CreateFlowResultSuccess)
        inner = engine.handle_request(
            CreateFlowRequest(parent_flow_name=top.flow_name, flow_name="inner", set_as_new_context=False)
        )
        assert isinstance(inner, CreateFlowResultSuccess)

        flow_manager = engine.flow_manager
        flow_manager.reparent_flow_in(flow_manager.engine.current_workflow(), inner.flow_name, outer.flow_name)

        assert (
            flow_manager.get_parent_flow_in(flow_manager.engine.current_workflow(), inner.flow_name) == outer.flow_name
        )

    @pytest.mark.usefixtures("clean_object_state")
    def test_rejects_unknown_flows(self, engine: Engine) -> None:
        engine.context_manager.push_workflow("reparent_unknown_wf")
        real = engine.handle_request(
            CreateFlowRequest(parent_flow_name=None, flow_name="real", set_as_new_context=False)
        )
        assert isinstance(real, CreateFlowResultSuccess)
        flow_manager = engine.flow_manager

        with pytest.raises(ValueError, match="doesn't exist"):
            flow_manager.reparent_flow_in(flow_manager.engine.current_workflow(), "ghost", real.flow_name)
        with pytest.raises(ValueError, match="doesn't exist"):
            flow_manager.reparent_flow_in(flow_manager.engine.current_workflow(), real.flow_name, "ghost")

    @pytest.mark.usefixtures("clean_object_state")
    def test_rejects_making_a_flow_its_own_parent(self, engine: Engine) -> None:
        engine.context_manager.push_workflow("reparent_self_wf")
        solo = engine.handle_request(
            CreateFlowRequest(parent_flow_name=None, flow_name="solo", set_as_new_context=False)
        )
        assert isinstance(solo, CreateFlowResultSuccess)

        with pytest.raises(ValueError, match="its own parent"):
            engine.flow_manager.reparent_flow_in(engine.current_workflow(), solo.flow_name, solo.flow_name)

    @pytest.mark.usefixtures("clean_object_state")
    def test_rejects_moving_a_flow_inside_its_own_descendant(self, engine: Engine) -> None:
        """That move would detach the branch and leave the ancestor walk with no way out."""
        engine.context_manager.push_workflow("reparent_cycle_wf")
        outer = engine.handle_request(
            CreateFlowRequest(parent_flow_name=None, flow_name="outer", set_as_new_context=False)
        )
        assert isinstance(outer, CreateFlowResultSuccess)
        inner = engine.handle_request(
            CreateFlowRequest(parent_flow_name=outer.flow_name, flow_name="inner", set_as_new_context=False)
        )
        assert isinstance(inner, CreateFlowResultSuccess)

        flow_manager = engine.flow_manager
        with pytest.raises(ValueError, match="already inside"):
            flow_manager.reparent_flow_in(flow_manager.engine.current_workflow(), outer.flow_name, inner.flow_name)

        # The rejected move must leave the hierarchy untouched.
        assert (
            flow_manager.get_parent_flow_in(flow_manager.engine.current_workflow(), inner.flow_name) == outer.flow_name
        )
        assert flow_manager.get_parent_flow_in(flow_manager.engine.current_workflow(), outer.flow_name) is None


@pytest.fixture
def open_workflow(engine: Engine) -> Generator[WorkflowRuntime, None, None]:
    """Open a workflow for a run test: a run waits in, starts and ends in its workflow's line."""
    engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
    engine.context_manager.push_workflow("runs_wf")
    try:
        yield engine.current_workflow()
    finally:
        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))


@dataclass
class _Spec(RunSpec):
    """A run that executes `body`, standing in for a request's run."""

    flow_name: str
    body: Callable[[], Awaitable[Any]]

    async def execute(self, engine: Engine) -> Any:  # noqa: ARG002
        return await self.body()

    def failure(self, details: str) -> Any:
        return StartFlowResultFailure(validation_exceptions=[], result_details=details)


def _ran(name: str) -> StartFlowResultSuccess:
    return StartFlowResultSuccess(result_details=f"{name} ran")


class TestALineOfItsOwn:
    """Another engine's runs wait in a line that belongs to no workflow, since the engine serving them need not open one."""

    @pytest.mark.asyncio
    async def test_a_run_in_a_line_of_its_own_runs_with_no_workflow_open(self, engine: Engine) -> None:
        line = WorkflowFlows()

        run = engine.flow_manager.submit_run(_Spec("a run from engine x", _ran_async("remote")), flows=line)
        result = await asyncio.wait_for(run.outcome, timeout=1.0)

        assert str(result.result_details) == "remote ran"
        assert line.run_in_progress is None

    @pytest.mark.asyncio
    async def test_a_waiting_run_in_a_line_of_its_own_is_cancelled_there(self, engine: Engine) -> None:
        line = WorkflowFlows()
        first_may_end = asyncio.Event()

        async def holds() -> Any:
            await first_may_end.wait()
            return _ran("first")

        first = engine.flow_manager.submit_run(_Spec("first", holds), flows=line)
        second = engine.flow_manager.submit_run(_Spec("second", _ran_async("second")), flows=line)

        assert await engine.flow_manager.cancel_run(second.run_id, flows=line)
        assert "did not start: it was cancelled" in str((await second.outcome).result_details)
        first_may_end.set()
        await asyncio.wait_for(first.outcome, timeout=1.0)


def _ran_async(name: str) -> Callable[[], Awaitable[Any]]:
    async def body() -> Any:
        return _ran(name)

    return body


@pytest.mark.usefixtures("open_workflow")
class TestRunsTakeTurns:
    """A run started while another is in progress waits its turn; a request from inside a run does not."""

    @pytest.mark.asyncio
    async def test_a_run_started_while_another_is_in_progress_starts_once_it_ends(
        self, engine: Engine, open_workflow: WorkflowRuntime
    ) -> None:
        flow_manager = engine.flow_manager
        first_may_end = asyncio.Event()
        order: list[str] = []

        async def first() -> Any:
            order.append("first started")
            await first_may_end.wait()
            order.append("first ended")
            return _ran("first")

        async def second() -> Any:
            order.append("second started")
            return _ran("second")

        running = asyncio.ensure_future(flow_manager.start_run(open_workflow, _Spec("first", first)))
        await asyncio.sleep(0)
        waiting = asyncio.ensure_future(flow_manager.start_run(open_workflow, _Spec("second", second)))
        await asyncio.sleep(0.05)
        assert order == ["first started"]

        first_may_end.set()
        await asyncio.wait_for(asyncio.gather(running, waiting), timeout=1.0)

        assert order == ["first started", "first ended", "second started"]

    @pytest.mark.asyncio
    async def test_a_cancelled_waiting_run_never_executes_and_its_request_says_so(
        self, engine: Engine, open_workflow: WorkflowRuntime
    ) -> None:
        flow_manager = engine.flow_manager
        first_may_end = asyncio.Event()
        executed: list[str] = []

        async def first() -> Any:
            await first_may_end.wait()
            return _ran("first")

        async def second() -> Any:
            executed.append("second")
            return _ran("second")

        running = asyncio.ensure_future(flow_manager.start_run(open_workflow, _Spec("first", first)))
        await asyncio.sleep(0)
        waiting_run = flow_manager.submit_run(_Spec("second", second), flows=open_workflow.flows)

        assert await flow_manager.cancel_run_in(engine.current_workflow(), waiting_run.run_id) is True
        first_may_end.set()
        await asyncio.wait_for(running, timeout=1.0)

        result = await asyncio.wait_for(waiting_run.outcome, timeout=1.0)
        assert "did not start: it was cancelled" in str(result.result_details)
        assert executed == []

    @pytest.mark.asyncio
    async def test_a_request_from_inside_the_run_in_progress_does_not_wait_for_it(
        self, engine: Engine, open_workflow: WorkflowRuntime
    ) -> None:
        flow_manager = engine.flow_manager

        async def nested() -> Any:
            return _ran("nested")

        async def outer() -> Any:
            return await flow_manager.start_run(open_workflow, _Spec("flow", nested))

        result = await asyncio.wait_for(flow_manager.start_run(open_workflow, _Spec("flow", outer)), timeout=1.0)

        assert str(result.result_details) == "nested ran"

    @pytest.mark.asyncio
    async def test_a_task_that_outlives_its_run_waits_like_any_other_request(
        self, engine: Engine, open_workflow: WorkflowRuntime
    ) -> None:
        """A task copies the run it was created in, so its run having ended must not count as being inside one."""
        flow_manager = engine.flow_manager
        later_run_holds = asyncio.Event()
        later_run_may_end = asyncio.Event()
        leftover: list[asyncio.Task] = []

        async def first_run() -> Any:
            leftover.append(asyncio.ensure_future(_after(later_run_holds, flow_manager, open_workflow)))
            return _ran("first")

        async def later_run() -> Any:
            later_run_holds.set()
            await later_run_may_end.wait()
            return _ran("later")

        await flow_manager.start_run(open_workflow, _Spec("first", first_run))
        holding = asyncio.ensure_future(flow_manager.start_run(open_workflow, _Spec("later", later_run)))
        await asyncio.sleep(0.05)

        assert not leftover[0].done(), "a task left over from an ended run skipped the line"
        later_run_may_end.set()
        await asyncio.wait_for(holding, timeout=1.0)
        result = await asyncio.wait_for(leftover[0], timeout=1.0)
        assert str(result.result_details) == "left over ran"


async def _after(event: asyncio.Event, flow_manager: Any, workflow: WorkflowRuntime) -> Any:
    await event.wait()

    async def left_over() -> Any:
        return _ran("left over")

    return await flow_manager.start_run(workflow, _Spec("left over", left_over))


@pytest.mark.usefixtures("open_workflow")
class TestRunsEndCleanly:
    """A run ends once, on the engine's loop, and waiting runs never outlive their workflow."""

    @pytest.mark.asyncio
    async def test_a_run_cancelled_while_it_validates_stops_before_starting_its_flow(
        self, engine: Engine, open_workflow: WorkflowRuntime
    ) -> None:
        """Before its flow starts there is no flow to stop, so the run stops itself where it would start one."""
        flow_manager = engine.flow_manager
        may_start = asyncio.Event()

        async def first() -> Any:
            await may_start.wait()
            try:
                await flow_manager.start_flow(engine.current_workflow(), MagicMock())
            except RuntimeError as e:
                return StartFlowResultFailure(validation_exceptions=[e], result_details=str(e))
            return _ran("first")

        async def second() -> Any:
            return _ran("second")

        first_request = asyncio.ensure_future(flow_manager.start_run(open_workflow, _Spec("flow", first)))
        await asyncio.sleep(0)
        first_run = engine.current_workflow().flows.run_in_progress
        assert first_run is not None
        waiting = asyncio.ensure_future(flow_manager.start_run(open_workflow, _Spec("flow", second)))
        await asyncio.sleep(0)

        assert await flow_manager.cancel_run_in(engine.current_workflow(), first_run.run_id) is True
        may_start.set()

        first_result = await asyncio.wait_for(first_request, timeout=1.0)
        assert "did not start: it was cancelled" in str(first_result.result_details)
        second_result = await asyncio.wait_for(waiting, timeout=1.0)
        assert str(second_result.result_details) == "second ran"

    @pytest.mark.asyncio
    async def test_a_run_cancelled_before_its_driver_runs_never_executes(
        self, engine: Engine, open_workflow: WorkflowRuntime
    ) -> None:
        flow_manager = engine.flow_manager
        executed: list[str] = []

        async def body() -> Any:
            executed.append("body")
            return _ran("body")

        run = flow_manager.submit_run(_Spec("flow", body), flows=open_workflow.flows)
        assert await flow_manager.cancel_run_in(engine.current_workflow(), run.run_id) is True

        result = await asyncio.wait_for(run.outcome, timeout=1.0)
        assert "did not start: it was cancelled" in str(result.result_details)
        assert executed == []

    @pytest.mark.asyncio
    async def test_a_run_submitted_while_all_runs_are_cancelled_is_turned_away_too(
        self, engine: Engine, open_workflow: WorkflowRuntime
    ) -> None:
        flow_manager = engine.flow_manager
        flow_running = {"value": False}
        late: list[Any] = []
        executed: list[str] = []

        async def late_body() -> Any:
            executed.append("late")
            return _ran("late")

        async def stop_the_flow(flows: WorkflowFlows) -> None:
            late.append(flow_manager.submit_run(_Spec("late", late_body), flows=open_workflow.flows))
            flow_running["value"] = False
            flow_manager._finish_run_if_over(flows)

        async def first() -> Any:
            flow_running["value"] = True
            return _ran("first")

        with (
            patch.object(flow_manager, "_flow_is_running", side_effect=lambda _flows: flow_running["value"]),
            patch.object(flow_manager, "_cancel_run", side_effect=stop_the_flow),
        ):
            await flow_manager.start_run(open_workflow, _Spec("flow", first))
            await flow_manager.cancel_all_runs_in(engine.current_workflow())

        result = await asyncio.wait_for(late[0].outcome, timeout=1.0)
        assert "did not start: it was cancelled" in str(result.result_details)
        assert executed == []

    @pytest.mark.asyncio
    async def test_clearing_the_workflows_turns_away_the_run_waiting_behind_a_paused_one(
        self, engine: Engine, open_workflow: WorkflowRuntime
    ) -> None:
        """Clearing cancels the paused run first, which would otherwise start the waiting one against deleted flows."""
        flow_manager = engine.flow_manager
        flow_running = {"value": False}
        executed: list[str] = []

        async def stop_the_flow(flows: WorkflowFlows) -> None:
            flow_running["value"] = False
            flow_manager._finish_run_if_over(flows)

        async def first() -> Any:
            flow_running["value"] = True
            return _ran("first")

        async def second() -> Any:
            executed.append("second")
            return _ran("second")

        with (
            patch.object(flow_manager, "_flow_is_running", side_effect=lambda _flows: flow_running["value"]),
            patch.object(flow_manager, "_cancel_run", side_effect=stop_the_flow),
        ):
            await flow_manager.start_run(open_workflow, _Spec("flow", first))
            waiting = asyncio.ensure_future(flow_manager.start_run(open_workflow, _Spec("flow", second)))
            await asyncio.sleep(0)

            await engine.ahandle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
            result = await asyncio.wait_for(waiting, timeout=1.0)

        assert "did not start: it was cancelled" in str(result.result_details)
        assert executed == []

    @pytest.mark.asyncio
    async def test_the_next_run_starts_on_the_engine_loop_when_the_last_one_ends_on_another(
        self, engine: Engine, open_workflow: WorkflowRuntime
    ) -> None:
        """A synchronous request, such as deleting a flow, runs its async handler on a short-lived loop."""
        flow_manager = engine.flow_manager
        flow_running = {"value": False}

        async def stop_the_flow(flows: WorkflowFlows) -> None:
            flow_running["value"] = False
            flow_manager._finish_run_if_over(flows)

        async def first() -> Any:
            flow_running["value"] = True
            return _ran("first")

        async def second() -> Any:
            await asyncio.sleep(0.05)
            return _ran("second")

        with (
            patch.object(flow_manager, "_flow_is_running", side_effect=lambda _flows: flow_running["value"]),
            patch.object(flow_manager, "_cancel_run", side_effect=stop_the_flow),
        ):
            await flow_manager.start_run(open_workflow, _Spec("flow", first))
            first_run = engine.current_workflow().flows.run_in_progress
            assert first_run is not None
            waiting = asyncio.ensure_future(flow_manager.start_run(open_workflow, _Spec("flow", second)))
            await asyncio.sleep(0)

            with ThreadRunner() as runner:
                runner.run(flow_manager.cancel_run_in(engine.current_workflow(), first_run.run_id))

            result = await asyncio.wait_for(waiting, timeout=1.0)
        assert str(result.result_details) == "second ran"

    @pytest.mark.asyncio
    async def test_a_run_ended_on_another_loop_is_reported_on_the_run_s_own_loop(
        self, engine: Engine, open_workflow: WorkflowRuntime
    ) -> None:
        """A callback that starts a task would otherwise start it on a loop that is about to close."""
        flow_manager = engine.flow_manager
        flow_running = {"value": False}
        reported = asyncio.Event()
        loops: list[asyncio.AbstractEventLoop] = []

        def on_run_ended(_ended: asyncio.Future[None]) -> None:
            loops.append(asyncio.get_running_loop())
            reported.set()

        async def stop_the_flow(flows: WorkflowFlows) -> None:
            flow_running["value"] = False
            flow_manager._finish_run_if_over(flows)

        async def first() -> Any:
            flow_running["value"] = True
            return _ran("first")

        with (
            patch.object(flow_manager, "_flow_is_running", side_effect=lambda _flows: flow_running["value"]),
            patch.object(flow_manager, "_cancel_run", side_effect=stop_the_flow),
        ):
            await flow_manager.start_run(open_workflow, _Spec("flow", first))
            first_run = engine.current_workflow().flows.run_in_progress
            assert first_run is not None
            first_run.ended.add_done_callback(on_run_ended)

            with ThreadRunner() as runner:
                runner.run(flow_manager.cancel_run_in(engine.current_workflow(), first_run.run_id))

            await asyncio.wait_for(reported.wait(), timeout=1.0)
        assert loops == [asyncio.get_running_loop()]


class TestRunSpecs:
    """A queued run looks up what it runs when it starts, so something deleted while it waited fails cleanly."""

    @pytest.mark.asyncio
    async def test_a_flow_run_whose_flow_is_gone_fails(self, engine: Engine) -> None:
        engine.context_manager.push_workflow("wf")
        spec = StartFlowSpec(
            request=StartFlowRequest(flow_name="gone"), workflow=engine.current_workflow(), flow_name="gone"
        )

        result = await spec.execute(engine)

        assert isinstance(result, StartFlowResultFailure)
        assert "Cannot start flow" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_a_run_from_a_node_that_is_gone_fails(self, engine: Engine) -> None:
        engine.context_manager.push_workflow("wf")
        spec = StartFlowFromNodeSpec(
            request=StartFlowFromNodeRequest(node_name="gone"),
            workflow=engine.current_workflow(),
            flow_name="flow",
            node_name="gone",
        )

        result = await spec.execute(engine)

        assert isinstance(result, StartFlowFromNodeResultFailure)
        assert "does not exist" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_a_node_run_whose_node_is_gone_fails(self, engine: Engine) -> None:
        engine.context_manager.push_workflow("wf")
        spec = ResolveNodeSpec(
            request=ResolveNodeRequest(node_name="gone"),
            workflow=engine.current_workflow(),
            flow_name="flow",
            node_name="gone",
        )

        result = await spec.execute(engine)

        assert isinstance(result, ResolveNodeResultFailure)
        assert "does not exist" in str(result.result_details)


@dataclass
class _HearingSpec(_Spec):
    """A run that records what its hooks hear."""

    places: list[int] = field(default_factory=list)
    turned_away: list[str] = field(default_factory=list)

    def on_place_in_line(self, run: Run) -> None:
        self.places.append(run.position)

    def on_turned_away(self, details: str) -> None:
        self.turned_away.append(details)


@pytest.mark.usefixtures("open_workflow")
class TestRunSpecHooks:
    """A run's spec hears its place in line and why it was turned away; the run says when it ended."""

    @pytest.mark.asyncio
    async def test_a_waiting_run_s_spec_hears_its_place_and_when_it_stops_waiting(
        self, engine: Engine, open_workflow: WorkflowRuntime
    ) -> None:
        flow_manager = engine.flow_manager
        first_may_end = asyncio.Event()

        async def first() -> Any:
            await first_may_end.wait()
            return _ran("first")

        async def second() -> Any:
            return _ran("second")

        running = asyncio.ensure_future(flow_manager.start_run(open_workflow, _Spec("first", first)))
        await asyncio.sleep(0)
        spec = _HearingSpec("second", second)
        waiting = asyncio.ensure_future(flow_manager.start_run(open_workflow, spec))
        await asyncio.sleep(0)
        first_may_end.set()
        await asyncio.wait_for(asyncio.gather(running, waiting), timeout=1.0)

        assert spec.places == [1, 0]

    @pytest.mark.asyncio
    async def test_a_run_turned_away_tells_its_spec_why_and_ends(
        self, engine: Engine, open_workflow: WorkflowRuntime
    ) -> None:
        flow_manager = engine.flow_manager
        first_may_end = asyncio.Event()

        async def first() -> Any:
            await first_may_end.wait()
            return _ran("first")

        async def never() -> Any:
            return _ran("never")

        running = asyncio.ensure_future(flow_manager.start_run(open_workflow, _Spec("first", first)))
        await asyncio.sleep(0)
        spec = _HearingSpec("second", never)
        waiting_run = flow_manager.submit_run(spec, flows=open_workflow.flows)

        await flow_manager.cancel_run_in(engine.current_workflow(), waiting_run.run_id)
        await asyncio.wait_for(waiting_run.ended, timeout=1.0)

        assert spec.turned_away == ["The run did not start: it was cancelled."]
        first_may_end.set()
        await asyncio.wait_for(running, timeout=1.0)

    @pytest.mark.asyncio
    async def test_a_paused_run_ends_when_its_flow_stops_not_when_its_request_returns(
        self, engine: Engine, open_workflow: WorkflowRuntime
    ) -> None:
        flow_manager = engine.flow_manager
        flow_running = {"value": False}

        async def pauses() -> Any:
            flow_running["value"] = True
            return _ran("paused")

        flows = engine.current_workflow().flows
        with patch.object(flow_manager, "_flow_is_running", side_effect=lambda _flows: flow_running["value"]):
            await flow_manager.start_run(open_workflow, _Spec("flow", pauses))
            run = flows.run_in_progress
            assert run is not None
            assert run.outcome.done()
            assert not run.ended.done()

            flow_running["value"] = False
            flow_manager._finish_run_if_over(flows)
            await asyncio.wait_for(run.ended, timeout=1.0)


@pytest.mark.usefixtures("open_workflow")
class TestRunRequests:
    """A script can see the runs and withdraw one that waits, through requests."""

    @pytest.mark.asyncio
    async def test_runs_are_listed_in_progress_first_then_waiting_in_order(
        self, engine: Engine, open_workflow: WorkflowRuntime
    ) -> None:
        flow_manager = engine.flow_manager
        first_may_end = asyncio.Event()

        async def first() -> Any:
            await first_may_end.wait()
            return _ran("first")

        async def waits() -> Any:
            return _ran("waiting")

        running = asyncio.ensure_future(flow_manager.start_run(open_workflow, _Spec("first", first)))
        await asyncio.sleep(0)
        waiting = [
            asyncio.ensure_future(flow_manager.start_run(open_workflow, _Spec(name, waits)))
            for name in ("second", "third")
        ]
        await asyncio.sleep(0)

        result = flow_manager.on_list_runs_request(ListRunsRequest(), engine.current_workflow())

        assert isinstance(result, ListRunsResultSuccess)
        assert [(run.flow_name, run.state, run.position) for run in result.runs] == [
            ("first", "running", 0),
            ("second", "queued", 1),
            ("third", "queued", 2),
        ]
        first_may_end.set()
        await asyncio.wait_for(asyncio.gather(running, *waiting), timeout=1.0)

    @pytest.mark.asyncio
    async def test_a_run_waiting_for_another_engine_is_listed_as_a_run_waiting_here_would_be(
        self, engine: Engine, open_workflow: WorkflowRuntime
    ) -> None:
        """Its place is the one that engine last reported, until it stops waiting."""
        flow_manager = engine.flow_manager
        may_end = asyncio.Event()

        async def waits_there() -> Any:
            await may_end.wait()
            return _ran("first")

        running = asyncio.ensure_future(flow_manager.start_run(open_workflow, _Spec("first", waits_there)))
        await asyncio.sleep(0)
        run = engine.current_workflow().flows.run_in_progress
        assert run is not None

        flow_manager.report_run_waiting_for_engine(run.run_id, 2)
        waiting = flow_manager.on_list_runs_request(ListRunsRequest(), engine.current_workflow())
        flow_manager.report_run_waiting_for_engine(run.run_id, 0)
        admitted = flow_manager.on_list_runs_request(ListRunsRequest(), engine.current_workflow())

        assert isinstance(waiting, ListRunsResultSuccess)
        assert isinstance(admitted, ListRunsResultSuccess)
        assert [(r.state, r.position) for r in waiting.runs] == [("queued", 2)]
        assert [(r.state, r.position) for r in admitted.runs] == [("running", 0)]
        may_end.set()
        await asyncio.wait_for(running, timeout=1.0)

    @pytest.mark.asyncio
    async def test_cancelling_a_waiting_run_by_request_withdraws_it(
        self, engine: Engine, open_workflow: WorkflowRuntime
    ) -> None:
        flow_manager = engine.flow_manager
        first_may_end = asyncio.Event()
        executed: list[str] = []

        async def first() -> Any:
            await first_may_end.wait()
            return _ran("first")

        async def second() -> Any:
            executed.append("second")
            return _ran("second")

        running = asyncio.ensure_future(flow_manager.start_run(open_workflow, _Spec("first", first)))
        await asyncio.sleep(0)
        waiting_run = flow_manager.submit_run(_Spec("second", second), flows=open_workflow.flows)

        result = await flow_manager.on_cancel_run_request(
            CancelRunRequest(run_id=waiting_run.run_id), engine.current_workflow()
        )
        first_may_end.set()
        await asyncio.wait_for(running, timeout=1.0)

        assert isinstance(result, CancelRunResultSuccess)
        outcome = await asyncio.wait_for(waiting_run.outcome, timeout=1.0)
        assert "did not start: it was cancelled" in str(outcome.result_details)
        assert executed == []

    @pytest.mark.asyncio
    async def test_cancelling_a_run_that_does_not_exist_fails(self, engine: Engine) -> None:
        result = await engine.flow_manager.on_cancel_run_request(
            CancelRunRequest(run_id="no-such-run"), engine.current_workflow()
        )

        assert isinstance(result, CancelRunResultFailure)
        assert "no run with that id" in str(result.result_details)


@pytest.mark.usefixtures("open_workflow")
class TestRunResultsNameTheirRun:
    """A run request's result says which run it started or joined."""

    @pytest.mark.asyncio
    async def test_a_runs_result_carries_its_run_id(self, engine: Engine, open_workflow: WorkflowRuntime) -> None:
        flow_manager = engine.flow_manager
        seen: list[str | None] = []

        async def body() -> Any:
            run = engine.current_workflow().flows.run_in_progress
            assert run is not None
            seen.append(run.run_id)
            return _ran("run")

        result = await flow_manager.start_run(open_workflow, _Spec("flow", body))

        assert isinstance(result, StartFlowResultSuccess)
        assert result.run_id == seen[0]

    @pytest.mark.asyncio
    async def test_a_request_from_inside_a_run_names_the_run_it_joined(
        self, engine: Engine, open_workflow: WorkflowRuntime
    ) -> None:
        flow_manager = engine.flow_manager
        nested_results: list[Any] = []

        async def nested() -> Any:
            return _ran("nested")

        async def outer() -> Any:
            nested_results.append(await flow_manager.start_run(open_workflow, _Spec("flow", nested)))
            return _ran("outer")

        outer_result = await flow_manager.start_run(open_workflow, _Spec("flow", outer))

        assert isinstance(outer_result, StartFlowResultSuccess)
        assert nested_results[0].run_id == outer_result.run_id

    @pytest.mark.asyncio
    async def test_a_turned_away_runs_failure_names_the_run(
        self, engine: Engine, open_workflow: WorkflowRuntime
    ) -> None:
        flow_manager = engine.flow_manager
        first_may_end = asyncio.Event()

        async def first() -> Any:
            await first_may_end.wait()
            return _ran("first")

        async def second() -> Any:
            return _ran("second")

        running = asyncio.ensure_future(flow_manager.start_run(open_workflow, _Spec("first", first)))
        await asyncio.sleep(0)
        waiting_run = flow_manager.submit_run(_Spec("second", second), flows=open_workflow.flows)

        await flow_manager.cancel_run_in(engine.current_workflow(), waiting_run.run_id)
        first_may_end.set()
        await asyncio.wait_for(running, timeout=1.0)

        failure = await asyncio.wait_for(waiting_run.outcome, timeout=1.0)
        assert isinstance(failure, StartFlowResultFailure)
        assert failure.run_id == waiting_run.run_id

    @pytest.mark.asyncio
    async def test_cancelling_all_runs_turns_away_the_waiting_ones_and_starts_none(
        self, engine: Engine, open_workflow: WorkflowRuntime
    ) -> None:
        flow_manager = engine.flow_manager
        first_may_end = asyncio.Event()
        executed: list[str] = []

        async def first() -> Any:
            await first_may_end.wait()
            return _ran("first")

        async def second() -> Any:
            executed.append("second")
            return _ran("second")

        running = asyncio.ensure_future(flow_manager.start_run(open_workflow, _Spec("first", first)))
        await asyncio.sleep(0)
        waiting = asyncio.ensure_future(flow_manager.start_run(open_workflow, _Spec("second", second)))
        await asyncio.sleep(0)

        result = await flow_manager.on_cancel_all_runs_request(CancelAllRunsRequest(), engine.current_workflow())
        first_may_end.set()
        await asyncio.wait_for(running, timeout=1.0)

        assert isinstance(result, CancelAllRunsResultSuccess)
        turned_away = await asyncio.wait_for(waiting, timeout=1.0)
        assert "did not start: it was cancelled" in str(turned_away.result_details)
        assert executed == []


@pytest.mark.usefixtures("open_workflow")
class TestCancelAllRunsWhenIdle:
    @pytest.mark.asyncio
    async def test_an_idle_engine_has_nothing_to_cancel(self, engine: Engine) -> None:
        flow_manager = engine.flow_manager

        with patch.object(flow_manager, "_cancel_run") as cancel_run:
            await flow_manager.cancel_all_runs_in(engine.current_workflow())

        cancel_run.assert_not_called()


@pytest.mark.usefixtures("open_workflow")
class TestRunsNameTheirRequest:
    @pytest.mark.asyncio
    async def test_a_waiting_run_carries_the_id_of_the_request_that_submitted_it(
        self, engine: Engine, open_workflow: WorkflowRuntime
    ) -> None:
        """A client matches its own waiting run by the id it gave its request, even when another queued the same flow."""
        flow_manager = engine.flow_manager
        first_may_end = asyncio.Event()

        async def first() -> Any:
            await first_may_end.wait()
            return _ran("first")

        async def second() -> Any:
            return _ran("second")

        running = asyncio.ensure_future(flow_manager.start_run(open_workflow, _Spec("flow", first)))
        await asyncio.sleep(0)
        with patch("griptape_nodes.retained_mode.managers.flow_manager.current_request_id", return_value="client-7"):
            waiting_run = flow_manager.submit_run(_Spec("flow", second), flows=open_workflow.flows)

        listed = flow_manager.on_list_runs_request(ListRunsRequest(), engine.current_workflow())

        assert isinstance(listed, ListRunsResultSuccess)
        assert [run.request_id for run in listed.runs if run.run_id == waiting_run.run_id] == ["client-7"]
        first_may_end.set()
        await asyncio.wait_for(asyncio.gather(running, waiting_run.outcome), timeout=1.0)


class _ImageSource(DataNode):
    """Outputs a single image, the element type of `_ImageCollector.items`."""

    def __init__(self, name: str, metadata: dict | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            Parameter(name="image", type="ImageUrlArtifact", tooltip="", allowed_modes={ParameterMode.OUTPUT})
        )

    def process(self) -> None:
        pass


class _ImageCollector(DataNode):
    """Collects images into a ParameterList that starts with no slots, like CreateImageList."""

    def __init__(self, name: str, metadata: dict | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(ParameterList(name="items", type="ImageUrlArtifact", tooltip=""))

    def process(self) -> None:
        pass


class _LimitedImageCollector(DataNode):
    """Collects at most five images, with the limit set when the list is built, as library nodes do."""

    def __init__(self, name: str, metadata: dict | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(ParameterList(name="items", type="ImageUrlArtifact", tooltip="", max_items=5))

    def process(self) -> None:
        pass


class _GroupedLimitedImageCollector(DataNode):
    """The same five-image list, inside a group."""

    def __init__(self, name: str, metadata: dict | None = None) -> None:
        super().__init__(name, metadata)
        with ParameterGroup(name="References") as references:
            ParameterList(name="items", type="ImageUrlArtifact", tooltip="", max_items=5)
        self.add_node_element(references)

    def process(self) -> None:
        pass


class _GrowableListSource(DataNode):
    """Outputs `count` images as one list, so a test can grow it after it was connected."""

    def __init__(self, name: str, metadata: dict | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            Parameter(name="count", type="int", default_value=1, tooltip="", allowed_modes={ParameterMode.PROPERTY})
        )
        self.add_parameter(
            Parameter(name="images", type="list[ImageUrlArtifact]", tooltip="", allowed_modes={ParameterMode.OUTPUT})
        )

    def process(self) -> None:
        count = self.get_parameter_value("count")
        self.parameter_output_values["images"] = [
            ImageUrlArtifact(value=f"https://example.com/{n}.png") for n in range(count)
        ]


class _RecomputingListSource(_GrowableListSource):
    """Rebuilds its list when `count` changes, the way CreateImageList does when an item is added."""

    def after_value_set(self, parameter: Parameter, value: Any) -> None:
        if parameter.name == "count":
            self.parameter_output_values["images"] = [
                ImageUrlArtifact(value=f"https://example.com/{n}.png") for n in range(value)
            ]


class _RowListSource(DataNode):
    """Outputs its rows as one list and rebuilds it whenever the list changes, like CreateImageList."""

    def __init__(self, name: str, metadata: dict | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(ParameterList(name="rows", type="ImageUrlArtifact", tooltip=""))
        self.add_parameter(
            Parameter(name="images", type="list[ImageUrlArtifact]", tooltip="", allowed_modes={ParameterMode.OUTPUT})
        )

    def after_value_set(self, parameter: Parameter, value: Any) -> None:  # noqa: ARG002
        if parameter.name == "rows" or parameter.name.startswith("rows_"):
            self.parameter_output_values["images"] = self.get_parameter_list_value("rows")

    def process(self) -> None:
        pass


class TestConnectingToParameterList:
    """A ParameterList is filled through child slots, so connections target a slot, not the list."""

    @pytest.fixture
    def flow_name(self, engine: Engine) -> Generator[str, None, None]:
        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
        engine.context_manager.push_workflow("param_list_wf")
        result = engine.handle_request(CreateFlowRequest(parent_flow_name=None, set_as_new_context=True))
        assert isinstance(result, CreateFlowResultSuccess)
        workflow = engine.current_workflow()
        for node in (_ImageSource(name="Source"), _ImageCollector(name="Collector")):
            engine.flow_manager.get_flow_by_name_in(workflow, result.flow_name).add_node(node)
            engine.object_manager.add_object_by_name_in(workflow, node.name, node)
            workflow.nodes.name_to_parent_flow_name[node.name] = result.flow_name
        yield result.flow_name
        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))

    def test_connecting_to_the_list_points_at_adding_a_slot(self, engine: Engine, flow_name: str) -> None:
        _ = flow_name
        result = engine.handle_request(
            CreateConnectionRequest(
                source_node_name="Source",
                source_parameter_name="image",
                target_node_name="Collector",
                target_parameter_name="items",
            )
        )

        assert isinstance(result, CreateConnectionResultFailure)
        details = str(result.result_details)
        assert "AddParameterToNodeRequest" in details
        assert 'parent_container_name="items"' in details

    def test_connecting_to_an_added_slot_succeeds(self, engine: Engine, flow_name: str) -> None:
        _ = flow_name
        slot = engine.handle_request(AddParameterToNodeRequest(node_name="Collector", parent_container_name="items"))
        assert isinstance(slot, AddParameterToNodeResultSuccess)

        result = engine.handle_request(
            CreateConnectionRequest(
                source_node_name="Source",
                source_parameter_name="image",
                target_node_name="Collector",
                target_parameter_name=slot.parameter_name,
            )
        )

        assert isinstance(result, CreateConnectionResultSuccess)

    def test_a_list_source_connects_to_the_list_directly(self, engine: Engine, flow_name: str) -> None:
        _ = flow_name
        engine.node_manager.get_node_by_name_in(engine.current_workflow(), "Source").parameter_output_values[
            "image"
        ] = None
        source = engine.node_manager.get_node_by_name_in(engine.current_workflow(), "Source")
        source_param = source.get_parameter_by_name("image")
        assert source_param is not None
        source_param.type = "list[ImageUrlArtifact]"

        result = engine.handle_request(
            CreateConnectionRequest(
                source_node_name="Source",
                source_parameter_name="image",
                target_node_name="Collector",
                target_parameter_name="items",
            )
        )

        assert isinstance(result, CreateConnectionResultSuccess)

    def test_no_slot_hint_when_the_slot_would_reject_the_type_too(self, engine: Engine, flow_name: str) -> None:
        _ = flow_name
        source = engine.node_manager.get_node_by_name_in(engine.current_workflow(), "Source")
        source_param = source.get_parameter_by_name("image")
        assert source_param is not None
        source_param.type = "AudioUrlArtifact"

        result = engine.handle_request(
            CreateConnectionRequest(
                source_node_name="Source",
                source_parameter_name="image",
                target_node_name="Collector",
                target_parameter_name="items",
            )
        )

        assert isinstance(result, CreateConnectionResultFailure)
        assert "AddParameterToNodeRequest" not in str(result.result_details)

    def test_no_slot_hint_when_the_list_is_full(self, engine: Engine, flow_name: str) -> None:
        _ = flow_name
        collector = engine.node_manager.get_node_by_name_in(engine.current_workflow(), "Collector")
        items = collector.get_parameter_by_name("items")
        assert isinstance(items, ParameterList)
        items._max_items = 0

        result = engine.handle_request(
            CreateConnectionRequest(
                source_node_name="Source",
                source_parameter_name="image",
                target_node_name="Collector",
                target_parameter_name="items",
            )
        )

        assert isinstance(result, CreateConnectionResultFailure)
        assert "AddParameterToNodeRequest" not in str(result.result_details)

    def test_connecting_to_a_full_list_fails_and_leaves_no_connection(self, engine: Engine, flow_name: str) -> None:
        _ = flow_name
        workflow = engine.current_workflow()
        collector = engine.node_manager.get_node_by_name_in(workflow, "Collector")
        items = collector.get_parameter_by_name("items")
        assert isinstance(items, ParameterList)
        slot_names = []
        for _index in range(2):
            slot = engine.handle_request(
                AddParameterToNodeRequest(node_name="Collector", parent_container_name="items")
            )
            assert isinstance(slot, AddParameterToNodeResultSuccess)
            slot_names.append(slot.parameter_name)
        collector.parameter_values[slot_names[0]] = ImageUrlArtifact(value="https://example.com/a.png")
        items._max_items = 1
        source = engine.node_manager.get_node_by_name_in(workflow, "Source")
        source.parameter_output_values["image"] = ImageUrlArtifact(value="https://example.com/b.png")

        result = engine.handle_request(
            CreateConnectionRequest(
                source_node_name="Source",
                source_parameter_name="image",
                target_node_name="Collector",
                target_parameter_name=slot_names[1],
            )
        )

        assert isinstance(result, CreateConnectionResultFailure)
        assert "holds at most 1 items" in str(result.result_details)
        assert workflow.flows.connections.get_all_incoming_connections(collector) == []

    def _fill_rows_and_offer_a_list(self, engine: Engine, row_count: int, list_size: int) -> None:
        workflow = engine.current_workflow()
        collector = engine.node_manager.get_node_by_name_in(workflow, "Collector")
        items = collector.get_parameter_by_name("items")
        assert isinstance(items, ParameterList)
        for _index in range(row_count):
            slot = engine.handle_request(
                AddParameterToNodeRequest(node_name="Collector", parent_container_name="items")
            )
            assert isinstance(slot, AddParameterToNodeResultSuccess)
            collector.parameter_values[slot.parameter_name] = ImageUrlArtifact(value="https://example.com/a.png")
        items._max_items = 5
        source = engine.node_manager.get_node_by_name_in(workflow, "Source")
        source_param = source.get_parameter_by_name("image")
        assert source_param is not None
        source_param.type = "list[ImageUrlArtifact]"
        source.parameter_output_values["image"] = [ImageUrlArtifact(value="https://example.com/b.png")] * list_size

    def _connect_list_to_collector(self, engine: Engine) -> ResultPayload:
        return engine.handle_request(
            CreateConnectionRequest(
                source_node_name="Source",
                source_parameter_name="image",
                target_node_name="Collector",
                target_parameter_name="items",
            )
        )

    def test_the_last_slot_that_fits_receives_its_value(self, engine: Engine, flow_name: str) -> None:
        _ = flow_name
        workflow = engine.current_workflow()
        collector = engine.node_manager.get_node_by_name_in(workflow, "Collector")
        items = collector.get_parameter_by_name("items")
        assert isinstance(items, ParameterList)
        items._max_items = 3
        source = engine.node_manager.get_node_by_name_in(workflow, "Source")
        artifact = ImageUrlArtifact(value="https://example.com/b.png")
        source.parameter_output_values["image"] = artifact

        for _index in range(3):
            slot = engine.handle_request(
                AddParameterToNodeRequest(node_name="Collector", parent_container_name="items")
            )
            assert isinstance(slot, AddParameterToNodeResultSuccess)
            result = engine.handle_request(
                CreateConnectionRequest(
                    source_node_name="Source",
                    source_parameter_name="image",
                    target_node_name="Collector",
                    target_parameter_name=slot.parameter_name,
                )
            )
            assert isinstance(result, CreateConnectionResultSuccess)

        assert [collector.parameter_values[row.name] for row in items.get_child_parameters()] == [artifact] * 3

    def test_a_list_that_overruns_max_items_with_the_rows_is_refused(self, engine: Engine, flow_name: str) -> None:
        _ = flow_name
        self._fill_rows_and_offer_a_list(engine, row_count=3, list_size=3)

        result = self._connect_list_to_collector(engine)

        assert isinstance(result, CreateConnectionResultFailure)
        assert "holds at most 5 items" in str(result.result_details)
        assert "Exception" not in str(result.result_details)
        collector = engine.node_manager.get_node_by_name_in(engine.current_workflow(), "Collector")
        assert engine.current_workflow().flows.connections.get_all_incoming_connections(collector) == []

    def test_a_list_source_that_has_not_run_connects_and_is_refused_once_it_delivers(
        self, engine: Engine, flow_name: str
    ) -> None:
        _ = flow_name
        self._fill_rows_and_offer_a_list(engine, row_count=3, list_size=3)
        workflow = engine.current_workflow()
        source = engine.node_manager.get_node_by_name_in(workflow, "Source")
        source.parameter_output_values["image"] = []
        assert isinstance(self._connect_list_to_collector(engine), CreateConnectionResultSuccess)

        result = engine.handle_request(
            SetParameterValueRequest(
                node_name="Collector",
                parameter_name="items",
                value=[ImageUrlArtifact(value="https://example.com/b.png")] * 3,
                incoming_connection_source_node_name="Source",
                incoming_connection_source_parameter_name="image",
            )
        )

        assert isinstance(result, SetParameterValueResultFailure)
        assert "holds at most 5 items" in str(result.result_details)

    def _fill_rows_and_add_an_empty_slot(self, engine: Engine, *, filled_rows: int, max_items: int) -> str:
        """Fill `filled_rows` rows holding one item each, cap the list, then add one free slot and name it."""
        workflow = engine.current_workflow()
        collector = engine.node_manager.get_node_by_name_in(workflow, "Collector")
        items = collector.get_parameter_by_name("items")
        assert isinstance(items, ParameterList)
        for _index in range(filled_rows):
            slot = engine.handle_request(
                AddParameterToNodeRequest(node_name="Collector", parent_container_name="items")
            )
            assert isinstance(slot, AddParameterToNodeResultSuccess)
            collector.parameter_values[slot.parameter_name] = ImageUrlArtifact(value="https://example.com/a.png")
        items._max_items = max_items
        empty = engine.handle_request(AddParameterToNodeRequest(node_name="Collector", parent_container_name="items"))
        assert isinstance(empty, AddParameterToNodeResultSuccess)
        return empty.parameter_name

    def _connect_list_to_slot(self, engine: Engine, slot_name: str, *, item_count: int) -> ResultPayload:
        workflow = engine.current_workflow()
        source = engine.node_manager.get_node_by_name_in(workflow, "Source")
        source_param = source.get_parameter_by_name("image")
        assert source_param is not None
        source_param.type = "list[ImageUrlArtifact]"
        source.parameter_output_values["image"] = [ImageUrlArtifact(value="https://example.com/b.png")] * item_count
        return engine.handle_request(
            CreateConnectionRequest(
                source_node_name="Source",
                source_parameter_name="image",
                target_node_name="Collector",
                target_parameter_name=slot_name,
            )
        )

    def test_a_list_connected_into_a_slot_counts_every_item_it_holds(self, engine: Engine, flow_name: str) -> None:
        """One free slot left, but the list being connected holds two items, so it does not fit."""
        _ = flow_name
        slot = self._fill_rows_and_add_an_empty_slot(engine, filled_rows=13, max_items=14)

        result = self._connect_list_to_slot(engine, slot, item_count=2)

        assert isinstance(result, CreateConnectionResultFailure)
        details = str(result.result_details)
        assert "holds at most 14 items, and this would bring it to 15" in details
        # The slot is named by its list, not by the uuid in its real name.
        assert "ParameterListUniqueParamID" not in details
        assert '"Collector.items"' in details

    @pytest.mark.asyncio
    async def test_a_list_that_grows_after_it_was_connected_fails_the_run(self, engine: Engine, flow_name: str) -> None:
        workflow = engine.current_workflow()
        flow = engine.flow_manager.get_flow_by_name_in(workflow, flow_name)
        growing = _GrowableListSource(name="Growing")
        flow.add_node(growing)
        engine.object_manager.add_object_by_name_in(workflow, growing.name, growing)
        workflow.nodes.name_to_parent_flow_name[growing.name] = flow_name
        self._fill_rows_and_offer_a_list(engine, row_count=3, list_size=0)
        slot = engine.handle_request(AddParameterToNodeRequest(node_name="Collector", parent_container_name="items"))
        assert isinstance(slot, AddParameterToNodeResultSuccess)
        connected = engine.handle_request(
            CreateConnectionRequest(
                source_node_name="Growing",
                source_parameter_name="images",
                target_node_name="Collector",
                target_parameter_name=slot.parameter_name,
            )
        )
        assert isinstance(connected, CreateConnectionResultSuccess)

        fits = await engine.flow_manager.on_start_flow_from_node_request(
            StartFlowFromNodeRequest(node_name="Collector"), workflow
        )
        engine.handle_request(SetParameterValueRequest(node_name="Growing", parameter_name="count", value=3))
        overruns = await engine.flow_manager.on_start_flow_from_node_request(
            StartFlowFromNodeRequest(node_name="Collector"), workflow
        )

        assert isinstance(fits, StartFlowFromNodeResultSuccess), fits
        assert isinstance(overruns, StartFlowFromNodeResultFailure), overruns
        assert "holds at most 5 items" in str(overruns.result_details)
        assert "ParameterListUniqueParamID" not in str(overruns.result_details)

    def _limited_collector_fed_by_a_growing_list(
        self,
        engine: Engine,
        flow_name: str,
        source_type: type[_GrowableListSource] = _RecomputingListSource,
        collector_type: type[DataNode] = _LimitedImageCollector,
    ) -> tuple[BaseNode, str]:
        """A five-item list with three filled rows, and a fourth row connected to a one-image list.

        Returns the collector and the connected row's name.
        """
        workflow = engine.current_workflow()
        flow = engine.flow_manager.get_flow_by_name_in(workflow, flow_name)
        for node in (source_type(name="Growing"), collector_type(name="Limited")):
            flow.add_node(node)
            engine.object_manager.add_object_by_name_in(workflow, node.name, node)
            workflow.nodes.name_to_parent_flow_name[node.name] = flow_name
        limited = engine.node_manager.get_node_by_name_in(workflow, "Limited")
        for _index in range(3):
            row = engine.handle_request(AddParameterToNodeRequest(node_name="Limited", parent_container_name="items"))
            assert isinstance(row, AddParameterToNodeResultSuccess)
            limited.parameter_values[row.parameter_name] = ImageUrlArtifact(value="https://example.com/a.png")
        slot = engine.handle_request(AddParameterToNodeRequest(node_name="Limited", parent_container_name="items"))
        assert isinstance(slot, AddParameterToNodeResultSuccess)
        growing = engine.node_manager.get_node_by_name_in(workflow, "Growing")
        growing.parameter_output_values["images"] = [ImageUrlArtifact(value="https://example.com/0.png")]
        connected = engine.handle_request(
            CreateConnectionRequest(
                source_node_name="Growing",
                source_parameter_name="images",
                target_node_name="Limited",
                target_parameter_name=slot.parameter_name,
            )
        )
        assert isinstance(connected, CreateConnectionResultSuccess)
        return limited, slot.parameter_name

    @staticmethod
    def _over_limit(node: BaseNode) -> dict[str, int] | None:
        items = node.get_parameter_by_name("items")
        assert isinstance(items, ParameterList)
        return items.over_limit

    def test_a_list_within_its_limit_is_not_over_it(self, engine: Engine, flow_name: str) -> None:
        limited, _slot_name = self._limited_collector_fed_by_a_growing_list(engine, flow_name)

        assert self._over_limit(limited) is None

    def test_the_over_limit_state_is_sent_to_the_editor_but_not_saved(self, engine: Engine, flow_name: str) -> None:
        limited, _slot_name = self._limited_collector_fed_by_a_growing_list(engine, flow_name)
        engine.handle_request(SetParameterValueRequest(node_name="Growing", parameter_name="count", value=3))
        items = limited.get_parameter_by_name("items")
        assert isinstance(items, ParameterList)

        assert items.to_dict()["over_limit"] == {"item_count": 6, "max_items": 5}
        assert "over_limit" not in items.save_dict()

    def test_a_list_that_grows_past_the_limit_is_over_it_until_it_fits(self, engine: Engine, flow_name: str) -> None:
        limited, _slot_name = self._limited_collector_fed_by_a_growing_list(engine, flow_name)

        engine.handle_request(SetParameterValueRequest(node_name="Growing", parameter_name="count", value=3))
        when_over = self._over_limit(limited)
        engine.handle_request(SetParameterValueRequest(node_name="Growing", parameter_name="count", value=2))

        assert when_over == {"item_count": 6, "max_items": 5}
        assert self._over_limit(limited) is None

    def test_a_list_inside_a_group_is_marked_over_the_limit_too(self, engine: Engine, flow_name: str) -> None:
        limited, _slot_name = self._limited_collector_fed_by_a_growing_list(
            engine, flow_name, collector_type=_GroupedLimitedImageCollector
        )

        engine.handle_request(SetParameterValueRequest(node_name="Growing", parameter_name="count", value=3))

        assert self._over_limit(limited) == {"item_count": 6, "max_items": 5}

    def test_deleting_the_connection_clears_over_limit(self, engine: Engine, flow_name: str) -> None:
        limited, slot_name = self._limited_collector_fed_by_a_growing_list(engine, flow_name)
        engine.handle_request(SetParameterValueRequest(node_name="Growing", parameter_name="count", value=3))
        assert self._over_limit(limited) is not None

        deleted = engine.handle_request(
            DeleteConnectionRequest(
                source_node_name="Growing",
                source_parameter_name="images",
                target_node_name="Limited",
                target_parameter_name=slot_name,
            )
        )

        assert isinstance(deleted, DeleteConnectionResultSuccess)
        assert self._over_limit(limited) is None

    def test_removing_a_row_to_make_room_clears_over_limit(self, engine: Engine, flow_name: str) -> None:
        limited, slot_name = self._limited_collector_fed_by_a_growing_list(engine, flow_name)
        engine.handle_request(SetParameterValueRequest(node_name="Growing", parameter_name="count", value=3))
        assert self._over_limit(limited) is not None
        items = limited.get_parameter_by_name("items")
        assert isinstance(items, ParameterList)
        plain_row = next(row for row in items.get_child_parameters() if row.name != slot_name)

        removed = engine.handle_request(
            RemoveParameterFromNodeRequest(node_name="Limited", parameter_name=plain_row.name)
        )

        assert isinstance(removed, RemoveParameterFromNodeResultSuccess)
        assert self._over_limit(limited) is None

    @pytest.mark.asyncio
    async def test_a_row_removed_from_a_worker_thread_clears_what_the_loop_set(
        self, engine: Engine, flow_name: str
    ) -> None:
        """The loop thread sets `over_limit`, then a `to_thread` pool thread removes a row.

        Each call recomputes `over_limit` from the list as it is, so the last call leaves it right
        whichever thread made it.
        """
        limited, slot_name = self._limited_collector_fed_by_a_growing_list(engine, flow_name)
        engine.handle_request(SetParameterValueRequest(node_name="Growing", parameter_name="count", value=3))
        assert self._over_limit(limited) is not None
        items = limited.get_parameter_by_name("items")
        assert isinstance(items, ParameterList)
        plain_row = next(row for row in items.get_child_parameters() if row.name != slot_name)

        removed = await asyncio.to_thread(
            engine.handle_request, RemoveParameterFromNodeRequest(node_name="Limited", parameter_name=plain_row.name)
        )

        assert isinstance(removed, RemoveParameterFromNodeResultSuccess)
        assert self._over_limit(limited) is None

    def test_a_loading_source_leaves_the_lists_it_feeds_alone(self, engine: Engine, flow_name: str) -> None:
        """A loading node must leave other nodes alone, so the lists it feeds are refreshed on the next change."""
        limited, _slot_name = self._limited_collector_fed_by_a_growing_list(engine, flow_name)
        workflow = engine.current_workflow()
        growing = engine.node_manager.get_node_by_name_in(workflow, "Growing")
        growing.parameter_output_values["images"] = [
            ImageUrlArtifact(value=f"https://example.com/{index}.png") for index in range(3)
        ]

        with node_loading("Growing"):
            engine.node_manager.refresh_over_limits_fed_by(workflow, growing)
        assert self._over_limit(limited) is None

        engine.node_manager.refresh_over_limits_fed_by(workflow, growing)
        assert self._over_limit(limited) == {"item_count": 6, "max_items": 5}

    def test_refreshing_twice_leaves_over_limit_the_same(self, engine: Engine, flow_name: str) -> None:
        limited, slot_name = self._limited_collector_fed_by_a_growing_list(engine, flow_name)
        engine.handle_request(SetParameterValueRequest(node_name="Growing", parameter_name="count", value=3))
        workflow = engine.current_workflow()
        slot = limited.get_parameter_by_name(slot_name)
        assert slot is not None
        before = self._over_limit(limited)

        engine.node_manager.refresh_over_limit(workflow, limited, slot)
        engine.node_manager.refresh_over_limit(workflow, limited, slot)

        assert self._over_limit(limited) == before

    def test_locking_the_list_clears_over_limit_and_unlocking_sets_it_again(
        self, engine: Engine, flow_name: str
    ) -> None:
        """A locked node doesn't run, so its list is never over the limit while it is locked."""
        limited, _slot_name = self._limited_collector_fed_by_a_growing_list(engine, flow_name)
        engine.handle_request(SetParameterValueRequest(node_name="Growing", parameter_name="count", value=3))

        engine.handle_request(SetLockNodeStateRequest(node_name="Limited", lock=True))
        while_locked = self._over_limit(limited)
        engine.handle_request(BatchSetNodeLockStateRequest(node_names=["Limited"], lock=False))

        assert while_locked is None
        assert self._over_limit(limited) is not None

    @pytest.mark.asyncio
    async def test_running_only_the_source_marks_the_list_over_limit(self, engine: Engine, flow_name: str) -> None:
        """A source that only builds its list when it runs. Running it alone pushes nothing downstream."""
        limited, _slot_name = self._limited_collector_fed_by_a_growing_list(
            engine, flow_name, source_type=_GrowableListSource
        )
        engine.handle_request(SetParameterValueRequest(node_name="Growing", parameter_name="count", value=3))
        before_the_run = self._over_limit(limited)

        ran = await engine.flow_manager.on_start_flow_from_node_request(
            StartFlowFromNodeRequest(node_name="Growing"), engine.current_workflow()
        )

        assert isinstance(ran, StartFlowFromNodeResultSuccess), ran
        assert before_the_run is None
        assert self._over_limit(limited) is not None

    def test_a_loaded_workflow_already_over_the_limit_marks_the_list_over_limit_on_the_first_change(
        self, engine: Engine, flow_name: str
    ) -> None:
        """A saved workflow makes its connections first, then restores values and saved outputs, as `initial_setup`.

        A loading source leaves the lists it feeds alone, so the mark waits for the first change after the load.
        """
        workflow = engine.current_workflow()
        flow = engine.flow_manager.get_flow_by_name_in(workflow, flow_name)
        for node in (_RecomputingListSource(name="Growing"), _LimitedImageCollector(name="Limited")):
            flow.add_node(node)
            engine.object_manager.add_object_by_name_in(workflow, node.name, node)
            workflow.nodes.name_to_parent_flow_name[node.name] = flow_name
        limited = engine.node_manager.get_node_by_name_in(workflow, "Limited")
        slots = [
            engine.handle_request(AddParameterToNodeRequest(node_name="Limited", parent_container_name="items"))
            for _index in range(4)
        ]
        assert all(isinstance(slot, AddParameterToNodeResultSuccess) for slot in slots)
        connected = engine.handle_request(
            CreateConnectionRequest(
                source_node_name="Growing",
                source_parameter_name="images",
                target_node_name="Limited",
                target_parameter_name=cast("AddParameterToNodeResultSuccess", slots[3]).parameter_name,
                initial_setup=True,
            )
        )
        assert isinstance(connected, CreateConnectionResultSuccess)
        for slot in slots[:3]:
            engine.handle_request(
                SetParameterValueRequest(
                    node_name="Limited",
                    parameter_name=cast("AddParameterToNodeResultSuccess", slot).parameter_name,
                    value=ImageUrlArtifact(value="https://example.com/a.png"),
                    initial_setup=True,
                )
            )

        engine.handle_request(
            SetParameterValueRequest(
                node_name="Growing",
                parameter_name="images",
                value=[ImageUrlArtifact(value=f"https://example.com/{n}.png") for n in range(3)],
                is_output=True,
                initial_setup=True,
            )
        )

        assert self._over_limit(limited) is None

        engine.handle_request(
            SetParameterValueRequest(
                node_name="Growing",
                parameter_name="images",
                value=[ImageUrlArtifact(value=f"https://example.com/{n}.png") for n in range(3)],
                is_output=True,
            )
        )

        assert self._over_limit(limited) is not None

    def test_removing_an_item_from_the_source_list_clears_over_limit(self, engine: Engine, flow_name: str) -> None:
        """The source rebuilds its output from its shorter list; the list it feeds must be checked again."""
        workflow = engine.current_workflow()
        flow = engine.flow_manager.get_flow_by_name_in(workflow, flow_name)
        for node in (_RowListSource(name="Rows"), _LimitedImageCollector(name="Limited")):
            flow.add_node(node)
            engine.object_manager.add_object_by_name_in(workflow, node.name, node)
            workflow.nodes.name_to_parent_flow_name[node.name] = flow_name
        limited = engine.node_manager.get_node_by_name_in(workflow, "Limited")
        for _index in range(4):
            row = engine.handle_request(AddParameterToNodeRequest(node_name="Limited", parent_container_name="items"))
            assert isinstance(row, AddParameterToNodeResultSuccess)
        slots = cast("ParameterList", limited.get_parameter_by_name("items")).get_child_parameters()
        for slot in slots[:3]:
            limited.parameter_values[slot.name] = ImageUrlArtifact(value="https://example.com/a.png")
        connected = engine.handle_request(
            CreateConnectionRequest(
                source_node_name="Rows",
                source_parameter_name="images",
                target_node_name="Limited",
                target_parameter_name=slots[3].name,
            )
        )
        assert isinstance(connected, CreateConnectionResultSuccess)
        source_rows = []
        for n in range(3):
            row = engine.handle_request(AddParameterToNodeRequest(node_name="Rows", parent_container_name="rows"))
            assert isinstance(row, AddParameterToNodeResultSuccess)
            source_rows.append(row.parameter_name)
            engine.handle_request(
                SetParameterValueRequest(
                    node_name="Rows",
                    parameter_name=row.parameter_name,
                    value=ImageUrlArtifact(value=f"https://example.com/{n}.png"),
                )
            )
        shown_with_three = self._over_limit(limited) is not None

        removed = engine.handle_request(RemoveParameterFromNodeRequest(node_name="Rows", parameter_name=source_rows[0]))

        assert isinstance(removed, RemoveParameterFromNodeResultSuccess)
        assert shown_with_three
        assert self._over_limit(limited) is None

    def test_removing_an_item_from_the_source_list_makes_room_to_add_one(self, engine: Engine, flow_name: str) -> None:
        """The connected item holds the source's shorter list, so an item can be added in its place."""
        workflow = engine.current_workflow()
        flow = engine.flow_manager.get_flow_by_name_in(workflow, flow_name)
        for node in (_RowListSource(name="Rows"), _LimitedImageCollector(name="Limited")):
            flow.add_node(node)
            engine.object_manager.add_object_by_name_in(workflow, node.name, node)
            workflow.nodes.name_to_parent_flow_name[node.name] = flow_name
        limited = engine.node_manager.get_node_by_name_in(workflow, "Limited")
        for _index in range(3):
            row = engine.handle_request(AddParameterToNodeRequest(node_name="Limited", parent_container_name="items"))
            assert isinstance(row, AddParameterToNodeResultSuccess)
        slots = cast("ParameterList", limited.get_parameter_by_name("items")).get_child_parameters()
        for slot in slots[:2]:
            limited.parameter_values[slot.name] = ImageUrlArtifact(value="https://example.com/a.png")
        connected = engine.handle_request(
            CreateConnectionRequest(
                source_node_name="Rows",
                source_parameter_name="images",
                target_node_name="Limited",
                target_parameter_name=slots[2].name,
            )
        )
        assert isinstance(connected, CreateConnectionResultSuccess)
        source_rows = []
        for n in range(3):
            row = engine.handle_request(AddParameterToNodeRequest(node_name="Rows", parent_container_name="rows"))
            assert isinstance(row, AddParameterToNodeResultSuccess)
            source_rows.append(row.parameter_name)
            engine.handle_request(
                SetParameterValueRequest(
                    node_name="Rows",
                    parameter_name=row.parameter_name,
                    value=ImageUrlArtifact(value=f"https://example.com/{n}.png"),
                )
            )
        full = engine.handle_request(AddParameterToNodeRequest(node_name="Limited", parent_container_name="items"))

        engine.handle_request(RemoveParameterFromNodeRequest(node_name="Rows", parameter_name=source_rows[0]))
        added = engine.handle_request(AddParameterToNodeRequest(node_name="Limited", parent_container_name="items"))

        assert isinstance(full, AddParameterToNodeResultFailure)
        assert len(limited.get_parameter_value(slots[2].name)) == 2  # noqa: PLR2004
        assert isinstance(added, AddParameterToNodeResultSuccess)

    def test_over_limit_leaves_a_badge_the_library_set_on_the_list(self, engine: Engine, flow_name: str) -> None:
        limited, _slot_name = self._limited_collector_fed_by_a_growing_list(engine, flow_name)
        items = limited.get_parameter_by_name("items")
        assert items is not None
        items.set_badge(variant="info", title="Media Upload", message="Uploaded for you.")

        engine.handle_request(SetParameterValueRequest(node_name="Growing", parameter_name="count", value=3))
        engine.handle_request(SetParameterValueRequest(node_name="Growing", parameter_name="count", value=2))

        badge = items.get_badge()
        assert badge is not None
        assert badge.title == "Media Upload"

    def test_a_list_that_fits_with_the_rows_connects(self, engine: Engine, flow_name: str) -> None:
        _ = flow_name
        self._fill_rows_and_offer_a_list(engine, row_count=2, list_size=3)

        result = self._connect_list_to_collector(engine)

        assert isinstance(result, CreateConnectionResultSuccess)

    def test_no_item_can_be_added_when_a_connected_list_fills_the_list(self, engine: Engine, flow_name: str) -> None:
        """An item that could not be filled in is refused when it is asked for, not after it is offered."""
        _ = flow_name
        self._fill_rows_and_offer_a_list(engine, row_count=0, list_size=5)
        assert isinstance(self._connect_list_to_collector(engine), CreateConnectionResultSuccess)

        result = engine.handle_request(AddParameterToNodeRequest(node_name="Collector", parent_container_name="items"))

        assert isinstance(result, AddParameterToNodeResultFailure)
        assert "is full: it holds at most 5 items" in str(result.result_details)

    def test_items_holding_one_value_each_fill_the_list_exactly(self, engine: Engine, flow_name: str) -> None:
        """`max_items` items of one value each still fit, so a plain list behaves as it always did."""
        _ = flow_name
        self._fill_rows_and_offer_a_list(engine, row_count=5, list_size=0)

        result = engine.handle_request(AddParameterToNodeRequest(node_name="Collector", parent_container_name="items"))

        assert isinstance(result, AddParameterToNodeResultFailure)
        assert "is full: it holds at most 5 items" in str(result.result_details)

    def test_an_item_holding_an_empty_list_leaves_room_for_another(self, engine: Engine, flow_name: str) -> None:
        """An empty list counts nothing, so the list still takes a fifth image beside it under max_items=5."""
        _ = flow_name
        self._fill_rows_and_offer_a_list(engine, row_count=4, list_size=0)
        workflow = engine.current_workflow()
        collector = engine.node_manager.get_node_by_name_in(workflow, "Collector")
        empty_list = engine.handle_request(
            AddParameterToNodeRequest(node_name="Collector", parent_container_name="items")
        )
        assert isinstance(empty_list, AddParameterToNodeResultSuccess)
        collector.parameter_values[empty_list.parameter_name] = []

        result = engine.handle_request(AddParameterToNodeRequest(node_name="Collector", parent_container_name="items"))

        assert isinstance(result, AddParameterToNodeResultSuccess)

    def test_an_empty_item_counts_nothing_until_it_has_a_value(self, engine: Engine, flow_name: str) -> None:
        """An item holding a list of 3 counts as 3, and an empty item as nothing, under max_items=5."""
        _ = flow_name
        self._fill_rows_and_offer_a_list(engine, row_count=0, list_size=0)
        workflow = engine.current_workflow()
        collector = engine.node_manager.get_node_by_name_in(workflow, "Collector")
        image = ImageUrlArtifact(value="https://example.com/a.png")
        added = []
        for _index in range(3):
            item = engine.handle_request(
                AddParameterToNodeRequest(node_name="Collector", parent_container_name="items")
            )
            assert isinstance(item, AddParameterToNodeResultSuccess)
            added.append(item.parameter_name)
        collector.parameter_values[added[0]] = [image] * 3
        collector.parameter_values[added[1]] = image
        collector.parameter_values[added[2]] = image

        full = engine.handle_request(AddParameterToNodeRequest(node_name="Collector", parent_container_name="items"))

        assert isinstance(full, AddParameterToNodeResultFailure)
        assert "is full: it holds at most 5 items" in str(full.result_details)


class TestTaskLocalFlowCreationRecord:
    """`task_local_flow_creation_record` collects the flows the current task creates, and nothing else."""

    @pytest.mark.usefixtures("clean_object_state")
    def test_records_only_flows_created_inside_the_block(self, engine: Engine) -> None:
        engine.context_manager.push_workflow("record_wf")
        top = engine.handle_request(CreateFlowRequest(parent_flow_name=None, flow_name="top", set_as_new_context=False))
        assert isinstance(top, CreateFlowResultSuccess)

        with engine.flow_manager.task_local_flow_creation_record() as recorded:
            inside = engine.handle_request(
                CreateFlowRequest(parent_flow_name=top.flow_name, flow_name="inside", set_as_new_context=False)
            )
        assert isinstance(inside, CreateFlowResultSuccess)
        outside = engine.handle_request(
            CreateFlowRequest(parent_flow_name=top.flow_name, flow_name="outside", set_as_new_context=False)
        )
        assert isinstance(outside, CreateFlowResultSuccess)

        assert recorded == [inside.flow_name]

    @pytest.mark.usefixtures("clean_object_state")
    @pytest.mark.asyncio
    async def test_concurrent_recorders_do_not_see_each_others_flows(self, engine: Engine) -> None:
        engine.context_manager.push_workflow("record_concurrent_wf")
        top = engine.handle_request(CreateFlowRequest(parent_flow_name=None, flow_name="top", set_as_new_context=False))
        assert isinstance(top, CreateFlowResultSuccess)
        both_recording = {"a": asyncio.Event(), "b": asyncio.Event()}
        recorded_by_task: dict[str, list[str]] = {}

        async def record(own: str, other: str) -> None:
            with engine.flow_manager.task_local_flow_creation_record() as recorded:
                both_recording[own].set()
                await asyncio.wait_for(both_recording[other].wait(), 5)
                result = engine.handle_request(
                    CreateFlowRequest(parent_flow_name=top.flow_name, flow_name=f"flow_{own}", set_as_new_context=False)
                )
                assert isinstance(result, CreateFlowResultSuccess)
            recorded_by_task[own] = list(recorded)

        await asyncio.gather(record("a", "b"), record("b", "a"))

        assert recorded_by_task == {"a": ["flow_a"], "b": ["flow_b"]}


def _place_runner(engine: Engine, flow: ControlFlow, node_name: str, *, runs: ControlFlow) -> None:
    """Put a stand-in for a node that ran the import `runs` into `flow`, registered as a real node is."""
    workflow = engine.current_workflow()
    runner = ControlNode(node_name, metadata={SUBFLOW_NAME_KEY: runs.name})
    workflow.objects.add(node_name, runner)
    flow.add_node(runner)
    workflow.nodes.name_to_parent_flow_name[node_name] = flow.name
