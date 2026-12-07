"""Unit tests for LocalWorkflowExecutor project activation, CLI arguments, and flow input."""

from __future__ import annotations

import os
from argparse import ArgumentParser
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest  # type: ignore[reportMissingImports]

from griptape_nodes.bootstrap.workflow_executors.local_workflow_executor import (
    STORAGE_BACKEND_ENV_VAR,
    LocalExecutorError,
    LocalWorkflowExecutor,
    _find_bundled_library_json,
    _find_publish_target_event_data,
    _read_bundled_publish_target,
)
from griptape_nodes.drivers.storage import StorageBackend
from griptape_nodes.exe_types.node_types import StartNode
from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete
from griptape_nodes.retained_mode.events.base_events import (
    ExecutionEvent,
    ExecutionGriptapeNodeEvent,
)
from griptape_nodes.retained_mode.events.execution_events import ControlFlowResolvedEvent
from griptape_nodes.retained_mode.events.flow_events import (
    CreateFlowRequest,
    CreateFlowResultSuccess,
    GetTopLevelFlowRequest,
    SerializeFlowToCommandsRequest,
)
from griptape_nodes.retained_mode.events.library_events import RegisterLibraryFromFileResultFailure
from griptape_nodes.retained_mode.events.project_events import (
    ActivateWorkspaceProjectRequest,
    ActivateWorkspaceProjectResultFailure,
    ActivateWorkspaceProjectResultSuccess,
    LoadProjectTemplateRequest,
    LoadProjectTemplateResultSuccess,
    SetCurrentProjectResultSuccess,
)
from griptape_nodes.retained_mode.events.workflow_events import (
    PublishWorkflowRegisteredEventData,
    RunWorkflowFromScratchResultSuccess,
    SaveWorkflowFileFromSerializedFlowRequest,
    SaveWorkflowFileFromSerializedFlowResultSuccess,
    WorkflowStatus,
)
from griptape_nodes.retained_mode.managers.library.common import RegisteredEventHandler
from griptape_nodes.retained_mode.runtime.binding import bound_workflow
from griptape_nodes.serialization.values import encode_value

if TYPE_CHECKING:
    from collections.abc import Iterator

    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.events.base_events import RequestPayload, ResultPayload
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

# A Windows path that exceeds the legacy MAX_PATH (260 chars).
# Total length is ~300 characters including the drive letter.
_LONG_WINDOWS_PATH = PureWindowsPath(
    "C:\\Users\\SomeUser\\AppData\\Local\\GriptapeNodes\\Projects\\"
    + "\\".join(["a_rather_long_directory_name_that_pads_length"] * 5)
    + "\\my_project_template.yaml"
)

WINDOWS_MAX_PATH = 260
EXPECTED_REQUEST_COUNT = 2
MODULE_PATH = "griptape_nodes.bootstrap.workflow_executors.local_workflow_executor"


class TestLoadProject:
    """Tests for LocalWorkflowExecutor._load_project."""

    @pytest.mark.asyncio
    async def test_load_project_with_long_windows_path(self) -> None:
        """A Windows path exceeding MAX_PATH (260 chars) should be accepted."""
        assert len(str(_LONG_WINDOWS_PATH)) > WINDOWS_MAX_PATH

        mock_load_result = MagicMock(spec=LoadProjectTemplateResultSuccess)
        mock_load_result.project_id = "test-project-id"

        mock_set_result = MagicMock(spec=SetCurrentProjectResultSuccess)
        mock_set_result.failed.return_value = False

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.ahandle_request = AsyncMock(side_effect=[mock_load_result, mock_set_result])

            executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
            project_path = Path(_LONG_WINDOWS_PATH)
            await executor._load_project(project_path)

        calls = mock_gn.ahandle_request.call_args_list
        assert len(calls) == EXPECTED_REQUEST_COUNT
        # Verify the long path was passed through to LoadProjectTemplateRequest
        load_request = calls[0].args[0]
        assert load_request.project_path == project_path

    @pytest.mark.asyncio
    async def test_load_project_raises_on_load_failure(self) -> None:
        """_load_project should raise LocalExecutorError when loading fails."""
        # Return something that is NOT a LoadProjectTemplateResultSuccess
        mock_load_result = MagicMock(spec=[])

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.ahandle_request = AsyncMock(return_value=mock_load_result)

            executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
            with pytest.raises(LocalExecutorError, match="Attempted to load project template from"):
                await executor._load_project(Path("/some/project.yaml"))

    @pytest.mark.asyncio
    async def test_load_project_raises_on_set_current_failure(self) -> None:
        """_load_project should raise LocalExecutorError when setting current project fails."""
        mock_load_result = MagicMock(spec=LoadProjectTemplateResultSuccess)
        mock_load_result.project_id = "test-project-id"

        mock_set_result = MagicMock()
        mock_set_result.failed.return_value = True

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.ahandle_request = AsyncMock(side_effect=[mock_load_result, mock_set_result])

            executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
            with pytest.raises(LocalExecutorError, match="Attempted to set project"):
                await executor._load_project(Path("/some/project.yaml"))

    @pytest.mark.asyncio
    async def test_load_project_success(self) -> None:
        """_load_project should complete without error on success."""
        mock_load_result = MagicMock(spec=LoadProjectTemplateResultSuccess)
        mock_load_result.project_id = "proj-123"

        mock_set_result = MagicMock(spec=SetCurrentProjectResultSuccess)
        mock_set_result.failed.return_value = False

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.ahandle_request = AsyncMock(side_effect=[mock_load_result, mock_set_result])

            executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
            await executor._load_project(Path("/some/project.yaml"))

        # Verify both requests were made
        assert mock_gn.ahandle_request.call_count == EXPECTED_REQUEST_COUNT

    @pytest.mark.asyncio
    async def test_load_project_activates_by_opaque_id_not_path(self) -> None:
        """The executor must activate by the load result's opaque id, never the file path (internal#110)."""
        # The opaque id the engine echoes back differs from the on-disk path, so a
        # path-based activation would not match it.
        opaque_id = "deadbeef-0000-1111-2222-333344445555"
        mock_load_result = MagicMock(spec=LoadProjectTemplateResultSuccess)
        mock_load_result.project_id = opaque_id

        mock_set_result = MagicMock(spec=SetCurrentProjectResultSuccess)
        mock_set_result.failed.return_value = False

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.ahandle_request = AsyncMock(side_effect=[mock_load_result, mock_set_result])

            executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
            await executor._load_project(Path("/some/project.yaml"))

        set_request = mock_gn.ahandle_request.call_args_list[1].args[0]
        assert set_request.project_id == opaque_id


class TestEnterActivatesProject:
    """`__aenter__` activates a project before broadcasting AppInitializationComplete (#6214)."""

    @staticmethod
    def _executor(project_file_path: Path | None = None) -> LocalWorkflowExecutor:
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._project_file_path = project_file_path
        executor._skip_library_loading = True
        executor._workflows_to_register = []
        return executor

    @staticmethod
    def _broadcasts(mock_gn: MagicMock) -> list[object]:
        return [call.args[0] for call in mock_gn.EventManager.return_value.abroadcast_app_event.call_args_list]

    @pytest.mark.asyncio
    async def test_activates_configured_project_before_app_initialization(self) -> None:
        """Without --project-file-path, the configured project is activated before boot completes."""
        order: list[str] = []
        activated = ActivateWorkspaceProjectResultSuccess(result_details="Activated workspace project: p")

        async def handle_request(request: object) -> object:
            order.append(type(request).__name__)
            return activated

        async def broadcast(event: object) -> None:
            order.append(type(event).__name__)

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.ahandle_request = AsyncMock(side_effect=handle_request)
            mock_gn.EventManager.return_value.abroadcast_app_event = AsyncMock(side_effect=broadcast)

            await self._executor().__aenter__()

        assert order == [ActivateWorkspaceProjectRequest.__name__, AppInitializationComplete.__name__]

    @pytest.mark.asyncio
    async def test_activation_fails_if_project_file_missing(self) -> None:
        """The executor asks for a missing project_file to fail rather than fall back to the workspace project."""
        activated = ActivateWorkspaceProjectResultSuccess(result_details="Activated workspace project: p")

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.ahandle_request = AsyncMock(return_value=activated)
            mock_gn.EventManager.return_value.abroadcast_app_event = AsyncMock()

            await self._executor().__aenter__()

        request = mock_gn.ahandle_request.call_args.args[0]
        assert isinstance(request, ActivateWorkspaceProjectRequest)
        assert request.fail_if_project_file_missing is True

    @pytest.mark.asyncio
    async def test_configured_project_that_fails_to_activate_fails_the_run(self) -> None:
        """A configured project that is denied or broken raises instead of falling back to system defaults."""
        denied = ActivateWorkspaceProjectResultFailure(
            result_details="Attempted to activate workspace project at '/p/griptape-nodes-project.yml'. "
            "Failed because Denied by the license policy."
        )

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.ahandle_request = AsyncMock(return_value=denied)
            mock_gn.EventManager.return_value.abroadcast_app_event = AsyncMock()

            with pytest.raises(LocalExecutorError, match="Denied by the license policy"):
                await self._executor().__aenter__()

            assert self._broadcasts(mock_gn) == []

    @pytest.mark.asyncio
    async def test_no_configured_project_stays_on_system_defaults(self) -> None:
        """With nothing configured the activation is a no-op success and the run proceeds."""
        no_project = ActivateWorkspaceProjectResultSuccess(
            result_details="No workspace project found; system defaults remain active"
        )

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.ahandle_request = AsyncMock(return_value=no_project)
            mock_gn.EventManager.return_value.abroadcast_app_event = AsyncMock()

            executor = self._executor()
            assert await executor.__aenter__() is executor

            broadcasts = self._broadcasts(mock_gn)
            assert len(broadcasts) == 1
            assert isinstance(broadcasts[0], AppInitializationComplete)

    @pytest.mark.asyncio
    async def test_explicit_project_file_path_skips_workspace_activation(self) -> None:
        """--project-file-path is loaded directly; the configured project is not consulted."""
        mock_load_result = MagicMock(spec=LoadProjectTemplateResultSuccess)
        mock_load_result.project_id = "proj-123"
        mock_set_result = MagicMock(spec=SetCurrentProjectResultSuccess)
        mock_set_result.failed.return_value = False

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.ahandle_request = AsyncMock(side_effect=[mock_load_result, mock_set_result])
            mock_gn.EventManager.return_value.abroadcast_app_event = AsyncMock()

            await self._executor(Path("/some/project.yaml")).__aenter__()

        requests = [call.args[0] for call in mock_gn.ahandle_request.call_args_list]
        assert isinstance(requests[0], LoadProjectTemplateRequest)
        assert not any(isinstance(request, ActivateWorkspaceProjectRequest) for request in requests)


class TestPrepareWorkflowForRunStorageBackend:
    """Regression tests for issue #4828.

    Generated workflow files splat the same `**kwargs` into both the
    `LocalWorkflowExecutor(...)` constructor and `executor.arun(...)`, so a
    `storage_backend` forwarded through `execute_workflow(**kwargs)` reaches the
    run path. The run path used to hard-raise on any non-None `storage_backend`,
    turning a valid caller into an error. The backend is applied once at
    construction; the run path must tolerate a forwarded value.
    """

    @pytest.mark.asyncio
    async def test_aprepare_does_not_raise_on_forwarded_storage_backend(self) -> None:
        """A `storage_backend` forwarded into the run path must no longer raise."""
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)

        with (
            patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn,
            patch.object(executor, "_load_flow_for_workflow", return_value="flow-name"),
            patch.object(executor, "_set_input_for_flow", new=AsyncMock()),
        ):
            mock_gn.EventManager.return_value.initialize_queue = MagicMock()

            # storage_backend arrives via **kwargs, exactly like the generated double-splat.
            flow_name = await executor.aprepare_workflow_for_run(
                flow_input={},
                storage_backend=StorageBackend.GTC,
            )

        assert flow_name == "flow-name"

    @pytest.mark.asyncio
    async def test_arun_tolerates_forwarded_storage_backend(self) -> None:
        """`arun` must accept a forwarded storage_backend (base-class run path) and ignore it."""
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._publish_target = None
        executor._workflows_to_register = []

        mock_start_result = MagicMock()
        mock_start_result.failed.return_value = True  # short-circuit before the event loop
        mock_prepare = AsyncMock(return_value="flow-name")

        with (
            patch.object(executor, "aprepare_workflow_for_run", new=mock_prepare),
            patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn,
        ):
            mock_gn.ahandle_request = AsyncMock(return_value=mock_start_result)

            # Reaching LocalExecutorError (not ValueError about deprecation) proves the
            # forwarded storage_backend was tolerated and arun proceeded to start the flow.
            with pytest.raises(LocalExecutorError, match="Failed to start flow"):
                await executor.arun(flow_input={}, storage_backend=StorageBackend.GTC)

        # arun must NOT forward storage_backend down to aprepare_workflow_for_run, in any
        # form. Assert it appears in neither the positional args nor the keyword args of the
        # call (asserting only `not in kwargs` would be tautological, since storage_backend
        # is a named parameter of arun and can never land in arun's own **kwargs).
        mock_prepare.assert_awaited_once()
        await_args = mock_prepare.await_args
        assert await_args is not None
        assert StorageBackend.GTC not in await_args.args
        assert "storage_backend" not in await_args.kwargs


class TestSetStorageBackend:
    """The executor applies a storage backend through the environment, never the user's config file."""

    @pytest.fixture(autouse=True)
    def _clear_storage_backend_env_var(self) -> Iterator[None]:
        # patch.dict restores os.environ afterwards, removing the variable the executor sets.
        # monkeypatch.delenv would not: it records nothing to undo when the variable is absent.
        with patch.dict(os.environ):
            os.environ.pop(STORAGE_BACKEND_ENV_VAR, None)
            yield

    def test_explicit_backend_sets_env_var(self) -> None:
        with patch(f"{MODULE_PATH}.has_current_engine", return_value=False):
            LocalWorkflowExecutor(storage_backend=StorageBackend.GTC)

        assert os.environ[STORAGE_BACKEND_ENV_VAR] == StorageBackend.GTC.value

    def test_no_backend_leaves_env_var_unset(self) -> None:
        with patch(f"{MODULE_PATH}.has_current_engine", return_value=False):
            LocalWorkflowExecutor()

        assert STORAGE_BACKEND_ENV_VAR not in os.environ

    def test_no_backend_keeps_a_user_set_env_var(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(STORAGE_BACKEND_ENV_VAR, StorageBackend.GTC.value)

        with patch(f"{MODULE_PATH}.has_current_engine", return_value=False):
            LocalWorkflowExecutor()

        assert os.environ[STORAGE_BACKEND_ENV_VAR] == StorageBackend.GTC.value

    def test_backend_is_ignored_once_an_engine_exists(self, caplog: pytest.LogCaptureFixture) -> None:
        # The running engine already picked its storage driver; setting the variable now would
        # only reach workers it spawns later, putting them on a different backend.
        with patch(f"{MODULE_PATH}.has_current_engine", return_value=True):
            LocalWorkflowExecutor(storage_backend=StorageBackend.GTC)

        assert STORAGE_BACKEND_ENV_VAR not in os.environ
        assert "Ignored because the engine had already started" in caplog.text


class TestLocalWorkflowExecutorCli:
    """Tests for LocalWorkflowExecutor's CLI surface (issue #4599)."""

    def test_add_cli_arguments_includes_base_flags(self) -> None:
        parser = ArgumentParser()
        LocalWorkflowExecutor.add_cli_arguments(parser)

        args = parser.parse_args([])

        # Base-class flags carry through.
        assert args.storage_backend is None
        assert args.project_file_path is None

    def test_save_on_failure_absent_is_none(self) -> None:
        parser = ArgumentParser()
        LocalWorkflowExecutor.add_cli_arguments(parser)

        args = parser.parse_args([])

        assert args.save_on_failure is None

    def test_save_on_failure_bare_flag_is_empty_string(self) -> None:
        # `--save-on-failure` with no value should hit the `const=""` default,
        # which downstream treats as "use the project's save_failed_workflow situation".
        parser = ArgumentParser()
        LocalWorkflowExecutor.add_cli_arguments(parser)

        args = parser.parse_args(["--save-on-failure"])

        assert args.save_on_failure == ""

    def test_save_on_failure_with_value(self) -> None:
        parser = ArgumentParser()
        LocalWorkflowExecutor.add_cli_arguments(parser)

        args = parser.parse_args(["--save-on-failure", "/var/dump.py"])

        assert args.save_on_failure == "/var/dump.py"

    def test_cli_constructor_kwargs_maps_save_on_failure_to_save_on_failure_path(self) -> None:
        # Inspect the constructor kwargs derived from CLI args directly, since the
        # constructor itself reaches into ConfigManager which is awkward to set up here.
        parser = ArgumentParser()
        LocalWorkflowExecutor.add_cli_arguments(parser)
        args = parser.parse_args(["--save-on-failure", "/var/dump.py"])

        kwargs = LocalWorkflowExecutor._cli_constructor_kwargs(args)

        assert kwargs["save_on_failure_path"] == "/var/dump.py"

    def test_cli_constructor_kwargs_storage_backend_default_is_none(self) -> None:
        # None keeps the configured storage backend instead of forcing local.
        parser = ArgumentParser()
        LocalWorkflowExecutor.add_cli_arguments(parser)
        args = parser.parse_args([])

        kwargs = LocalWorkflowExecutor._cli_constructor_kwargs(args)

        assert kwargs["storage_backend"] is None

    def test_cli_constructor_kwargs_with_gtc_storage_backend(self) -> None:
        parser = ArgumentParser()
        LocalWorkflowExecutor.add_cli_arguments(parser)
        args = parser.parse_args(["--storage-backend", StorageBackend.GTC.value])

        kwargs = LocalWorkflowExecutor._cli_constructor_kwargs(args)

        assert kwargs["storage_backend"] == StorageBackend.GTC

    def test_cli_constructor_kwargs_project_file_path_is_none_when_omitted(self) -> None:
        parser = ArgumentParser()
        LocalWorkflowExecutor.add_cli_arguments(parser)
        args = parser.parse_args([])

        kwargs = LocalWorkflowExecutor._cli_constructor_kwargs(args)

        assert kwargs["project_file_path"] is None

    def test_cli_constructor_kwargs_project_file_path_converted_to_path(self) -> None:
        parser = ArgumentParser()
        LocalWorkflowExecutor.add_cli_arguments(parser)
        args = parser.parse_args(["--project-file-path", "/some/project.yaml"])

        kwargs = LocalWorkflowExecutor._cli_constructor_kwargs(args)

        assert kwargs["project_file_path"] == Path("/some/project.yaml")

    def test_deprecated_pickle_flag_still_parses_and_is_ignored(self) -> None:
        # Workflow files saved by earlier engines seed the default and callers may pass the flag.
        parser = ArgumentParser()
        LocalWorkflowExecutor.add_cli_arguments(parser, pickle_control_flow_result_default=True)
        args = parser.parse_args(["--pickle-control-flow-result"])

        kwargs = LocalWorkflowExecutor._cli_constructor_kwargs(args)

        assert "pickle_control_flow_result" not in kwargs
        LocalWorkflowExecutor(pickle_control_flow_result=True)


class TestSetInputForFlow:
    @pytest.mark.asyncio
    async def test_tagged_input_values_are_decoded(self) -> None:
        """Inputs sent as encoded values, as a subprocess run's are, reach the start node as values."""
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._publish_target = None
        start_node = MagicMock(spec=StartNode)
        flow = MagicMock()
        flow.nodes = {"Start": start_node}
        set_result = MagicMock()
        set_result.failed.return_value = False

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.FlowManager.return_value.get_flow_by_name.return_value = flow
            mock_gn.ahandle_request = AsyncMock(return_value=set_result)
            await executor._set_input_for_flow(
                flow_name="flow", flow_input={"Start": {"pair": encode_value((1, 2)), "text": "plain"}}
            )

        values = {call.args[0].parameter_name: call.args[0].value for call in mock_gn.ahandle_request.await_args_list}
        assert values == {"pair": (1, 2), "text": "plain"}


class TestLoadWorkflowFromPathBindsTheWorkflow:
    """The executor works in the workflow it opens for the rest of its run, as a saved file that pushes itself does."""

    @staticmethod
    def _load_result(workflow: WorkflowRuntime) -> RunWorkflowFromScratchResultSuccess:
        return RunWorkflowFromScratchResultSuccess(
            status=WorkflowStatus.GOOD,
            workflow_id=workflow.workflow_id,
            open_workflow=MagicMock(),
            result_details="loaded",
        )

    @pytest.mark.asyncio
    async def test_the_opened_workflow_is_bound_after_the_load(self, engine: Engine) -> None:
        workflow = engine.open_workflow(engine.workflow_registry.register_unsaved("loaded", listed=False).workflow_id)
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._workflow = None

        with patch(f"{MODULE_PATH}.GriptapeNodes.ahandle_request", AsyncMock(return_value=self._load_result(workflow))):
            await executor._load_workflow_from_path("loaded.py")

        assert bound_workflow.get() is workflow
        assert executor._workflow is workflow

    @pytest.mark.asyncio
    async def test_leaving_the_executor_ends_the_binding(self, engine: Engine) -> None:
        workflow = engine.open_workflow(engine.workflow_registry.register_unsaved("loaded", listed=False).workflow_id)
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._workflow = None
        executor._save_on_failure_path = None
        with patch(f"{MODULE_PATH}.GriptapeNodes.ahandle_request", AsyncMock(return_value=self._load_result(workflow))):
            await executor._load_workflow_from_path("loaded.py")

        await executor.__aexit__(None, None, None)

        assert bound_workflow.get() is None
        assert executor._workflow is None

    @pytest.mark.asyncio
    async def test_a_failed_load_binds_nothing(self, engine: Engine) -> None:  # noqa: ARG002
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._workflow = None
        failure = MagicMock()
        failure.failed.return_value = True

        with (
            patch(f"{MODULE_PATH}.GriptapeNodes.ahandle_request", AsyncMock(return_value=failure)),
            pytest.raises(LocalExecutorError),
        ):
            await executor._load_workflow_from_path("broken.py")

        assert bound_workflow.get() is None


class TestSaveFailedWorkflow:
    """The failed run's workflow is the one the executor opened, else the one its caller bound."""

    @staticmethod
    def _executor(target: Path, workflow: WorkflowRuntime | None = None) -> LocalWorkflowExecutor:
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._save_on_failure_path = str(target)
        executor._workflow = workflow
        return executor

    @pytest.mark.asyncio
    async def test_saves_the_open_workflow_with_every_request_bound_to_it(self, engine: Engine, tmp_path: Path) -> None:
        engine.context_manager.push_workflow(workflow_name="failing")
        workflow = engine.current_workflow()
        created = engine.handle_request(CreateFlowRequest(parent_flow_name=None, flow_name="canvas"))
        assert isinstance(created, CreateFlowResultSuccess), created.result_details
        target = tmp_path / "failing_failed.py"
        sent: list[tuple[RequestPayload, object]] = []

        async def record(request: RequestPayload) -> ResultPayload:
            sent.append((request, bound_workflow.get()))
            if isinstance(request, SaveWorkflowFileFromSerializedFlowRequest):
                # Writing the file is the save handler's own concern, covered by its tests.
                return MagicMock(spec=SaveWorkflowFileFromSerializedFlowResultSuccess, file_path=str(target))
            return await engine.ahandle_request(request)

        with patch(f"{MODULE_PATH}.GriptapeNodes.ahandle_request", side_effect=record):
            await self._executor(target)._save_failed_workflow(RuntimeError("boom"))

        assert [type(request) for request, _ in sent] == [
            GetTopLevelFlowRequest,
            SerializeFlowToCommandsRequest,
            SaveWorkflowFileFromSerializedFlowRequest,
        ]
        assert all(binding is workflow for _, binding in sent)
        save = sent[-1][0]
        assert isinstance(save, SaveWorkflowFileFromSerializedFlowRequest)
        assert save.file_path == str(target)
        assert "boom" in (save.description or "")

    @pytest.mark.asyncio
    async def test_saves_the_workflow_the_executor_opened_even_when_its_caller_is_unbound(
        self, engine: Engine, tmp_path: Path
    ) -> None:
        workflow = engine.open_workflow(engine.workflow_registry.register_unsaved("opened", listed=False).workflow_id)
        sent: list[tuple[RequestPayload, object]] = []

        async def record(request: RequestPayload) -> ResultPayload:
            sent.append((request, bound_workflow.get()))
            return await engine.ahandle_request(request)

        with patch(f"{MODULE_PATH}.GriptapeNodes.ahandle_request", side_effect=record):
            await self._executor(tmp_path / "failed.py", workflow)._save_failed_workflow("boom")

        assert [type(request) for request, _ in sent] == [GetTopLevelFlowRequest]
        assert all(binding is workflow for _, binding in sent)

    @pytest.mark.asyncio
    async def test_skips_the_save_with_no_workflow_bound_even_with_one_open(
        self, engine: Engine, tmp_path: Path
    ) -> None:
        engine.open_workflow(engine.workflow_registry.register_unsaved("open", listed=False).workflow_id)

        with patch(f"{MODULE_PATH}.GriptapeNodes.ahandle_request") as ahandle_request:
            await self._executor(tmp_path / "failed.py")._save_failed_workflow("boom")

        ahandle_request.assert_not_called()

    @pytest.mark.asyncio
    async def test_skips_the_save_for_a_workflow_with_no_flow(self, engine: Engine, tmp_path: Path) -> None:
        engine.context_manager.push_workflow(workflow_name="empty")
        sent: list[RequestPayload] = []

        async def record(request: RequestPayload) -> ResultPayload:
            sent.append(request)
            return await engine.ahandle_request(request)

        with patch(f"{MODULE_PATH}.GriptapeNodes.ahandle_request", side_effect=record):
            await self._executor(tmp_path / "failed.py")._save_failed_workflow("boom")

        assert [type(request) for request in sent] == [GetTopLevelFlowRequest]

    @pytest.mark.asyncio
    async def test_skips_the_save_when_the_flow_cannot_be_serialized(self, engine: Engine, tmp_path: Path) -> None:
        engine.context_manager.push_workflow(workflow_name="unserializable")
        created = engine.handle_request(CreateFlowRequest(parent_flow_name=None, flow_name="canvas"))
        assert isinstance(created, CreateFlowResultSuccess), created.result_details
        sent: list[RequestPayload] = []

        async def record(request: RequestPayload) -> ResultPayload:
            sent.append(request)
            if isinstance(request, SerializeFlowToCommandsRequest):
                return MagicMock()
            return await engine.ahandle_request(request)

        with patch(f"{MODULE_PATH}.GriptapeNodes.ahandle_request", side_effect=record):
            await self._executor(tmp_path / "failed.py")._save_failed_workflow("boom")

        assert [type(request) for request in sent] == [GetTopLevelFlowRequest, SerializeFlowToCommandsRequest]


def _registered_handler(event_data: object) -> RegisteredEventHandler:
    return RegisteredEventHandler(handler=MagicMock(), library_data=MagicMock(), event_data=event_data)


class TestFindPublishTargetEventData:
    """_find_publish_target_event_data resolves the registered target `publish_target` names.

    It does not require that target's Configuration node to be present in the running flow: a
    target's first publish packages the artifact before its Configuration node is created, so
    that artifact's own graph has none yet, and the lookup still has to succeed.
    """

    def test_returns_none_when_publish_target_is_none(self) -> None:
        """A run with no publish target (today's normal case) looks up nothing."""
        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            result = _find_publish_target_event_data(None)

        assert result is None
        mock_gn.LibraryManager.assert_not_called()

    def test_returns_none_when_no_registered_target_matches(self) -> None:
        """No registered library shares this name: behaves identically to before (no regression)."""
        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.LibraryManager.return_value.get_registered_event_handlers.return_value = {}
            result = _find_publish_target_event_data("My Library")

        assert result is None

    def test_returns_the_matching_targets_event_data(self) -> None:
        """A registered library sharing the running artifact's identity resolves its event data.

        No Configuration node needs to exist anywhere for this to work -- this is exactly the
        first-publish case, where the artifact was packaged before its Configuration node existed.
        """
        event_data = PublishWorkflowRegisteredEventData(
            start_flow_node_type="Start",
            start_flow_node_library_name="My Library",
            end_flow_node_type="End",
            end_flow_node_library_name="My Library",
            configuration_node_type="MyTarget",
            configuration_node_library_name="My Library",
        )

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.LibraryManager.return_value.get_registered_event_handlers.return_value = {
                "My Library": _registered_handler(event_data)
            }
            result = _find_publish_target_event_data("My Library")

        assert result is event_data

    def test_ignores_a_different_registered_target(self) -> None:
        """Two registered libraries: only the one matching `publish_target` fires.

        A published artifact for library A must not run library B's hooks just because library B
        is also registered.
        """
        event_data_a = PublishWorkflowRegisteredEventData(
            start_flow_node_type="Start",
            start_flow_node_library_name="Library A",
            end_flow_node_type="End",
            end_flow_node_library_name="Library A",
            configuration_node_type="TargetA",
            configuration_node_library_name="Library A",
        )
        event_data_b = PublishWorkflowRegisteredEventData(
            start_flow_node_type="Start",
            start_flow_node_library_name="Library B",
            end_flow_node_type="End",
            end_flow_node_library_name="Library B",
            configuration_node_type="TargetB",
            configuration_node_library_name="Library B",
        )

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.LibraryManager.return_value.get_registered_event_handlers.return_value = {
                "Library A": _registered_handler(event_data_a),
                "Library B": _registered_handler(event_data_b),
            }
            result = _find_publish_target_event_data("Library B")

        assert result is event_data_b


class TestFindBundledLibraryJson:
    """_find_bundled_library_json locates a bundled library's manifest by its declared name.

    `WorkflowPackager.copy_libraries` names each library's directory after its *repo*, which has
    no fixed relationship to the library's own declared `name` -- so this has to read each
    manifest rather than guess a path from the target's library name.
    """

    def test_returns_none_when_no_libraries_directory(self, tmp_path: Path) -> None:
        result = _find_bundled_library_json(tmp_path, "My Library")

        assert result is None

    def test_returns_none_when_no_manifest_matches(self, tmp_path: Path) -> None:
        other = tmp_path / "libraries" / "some-other-repo"
        other.mkdir(parents=True)
        (other / "griptape_nodes_library.json").write_text('{"name": "Some Other Library"}', encoding="utf-8")

        result = _find_bundled_library_json(tmp_path, "My Library")

        assert result is None

    def test_finds_the_manifest_declaring_the_target_library(self, tmp_path: Path) -> None:
        repo_dir = tmp_path / "libraries" / "my-library-repo"
        repo_dir.mkdir(parents=True)
        manifest_path = repo_dir / "griptape_nodes_library.json"
        manifest_path.write_text('{"name": "My Library"}', encoding="utf-8")

        result = _find_bundled_library_json(tmp_path, "My Library")

        assert result == manifest_path

    def test_skips_a_malformed_manifest_rather_than_raising(self, tmp_path: Path) -> None:
        broken = tmp_path / "libraries" / "broken-repo"
        broken.mkdir(parents=True)
        (broken / "griptape_nodes_library.json").write_text("not json", encoding="utf-8")

        result = _find_bundled_library_json(tmp_path, "My Library")

        assert result is None


class TestReadBundledPublishTarget:
    """_read_bundled_publish_target reads back what WorkflowPackager.write_config wrote.

    Lets a published artifact's run script omit `publish_target` entirely: the packager already
    knows the identity at publish time, so it writes it into the bundle's own config once instead
    of every publisher's own entry-point script baking it in by hand.
    """

    def test_returns_none_when_no_config_file(self, tmp_path: Path) -> None:
        result = _read_bundled_publish_target(tmp_path)

        assert result is None

    def test_returns_none_when_key_is_absent(self, tmp_path: Path) -> None:
        """Packaging that wasn't for a specific publish target wrote no such key at all."""
        (tmp_path / "griptape_nodes_config.json").write_text("{}", encoding="utf-8")

        result = _read_bundled_publish_target(tmp_path)

        assert result is None

    def test_returns_the_library_name_when_present(self, tmp_path: Path) -> None:
        (tmp_path / "griptape_nodes_config.json").write_text(
            '{"publish_target_library_name": "My Library"}', encoding="utf-8"
        )

        result = _read_bundled_publish_target(tmp_path)

        assert result == "My Library"

    def test_raises_for_a_malformed_config_rather_than_silently_skipping_hooks(self, tmp_path: Path) -> None:
        """A present-but-broken config is not the same as a run with no bundled target."""
        (tmp_path / "griptape_nodes_config.json").write_text("not json", encoding="utf-8")

        with pytest.raises(LocalExecutorError):
            _read_bundled_publish_target(tmp_path)


class TestResolvePublishTarget:
    """_resolve_publish_target fills in publish_target from the bundle's own config, as a last resort."""

    @pytest.mark.asyncio
    async def test_an_already_given_publish_target_is_kept(self, tmp_path: Path) -> None:
        """Explicit beats bundled: __init__ or arun already gave a value, so nothing is read."""
        (tmp_path / "griptape_nodes_config.json").write_text(
            '{"publish_target_library_name": "Bundled Library"}', encoding="utf-8"
        )
        workflow_path = tmp_path / "my_workflow.py"
        workflow_path.touch()
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._publish_target = "Given Library"
        executor._workflows_to_register = [str(workflow_path)]

        await executor._resolve_publish_target()

        assert executor._publish_target == "Given Library"

    @pytest.mark.asyncio
    async def test_no_workflows_to_register_leaves_it_none(self) -> None:
        """Nothing to derive a bundle root from: behaves identically to before (no regression)."""
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._publish_target = None
        executor._workflows_to_register = []

        await executor._resolve_publish_target()

        assert executor._publish_target is None

    @pytest.mark.asyncio
    async def test_reads_the_bundled_publish_target_when_none_was_given(self, tmp_path: Path) -> None:
        """The exact gap this exists for: a run script that never passed publish_target at all."""
        (tmp_path / "griptape_nodes_config.json").write_text(
            '{"publish_target_library_name": "Bundled Library"}', encoding="utf-8"
        )
        workflow_path = tmp_path / "my_workflow.py"
        workflow_path.touch()
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._publish_target = None
        executor._workflows_to_register = [str(workflow_path)]

        await executor._resolve_publish_target()

        assert executor._publish_target == "Bundled Library"


class TestEnsurePublishTargetLibraryRegistered:
    """_ensure_publish_target_library_registered registers a first-publish target's own library.

    A standalone run always builds with `skip_library_loading=True`, so it never reads
    `griptape_nodes_config.json` -- a target's first publish packages the artifact before its
    Configuration node exists, so the workflow module's own save-time `RegisterLibraryFromFileRequest`
    calls never learn to register that target's library either. This is the one place that fills
    that gap, by looking in the bundle's own `libraries/` directory `WorkflowPackager` always writes.
    """

    @pytest.mark.asyncio
    async def test_no_publish_target_does_nothing(self) -> None:
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._publish_target = None
        executor._workflows_to_register = []

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            await executor._ensure_publish_target_library_registered()

        mock_gn.LibraryManager.assert_not_called()
        mock_gn.ahandle_request.assert_not_called()

    @pytest.mark.asyncio
    async def test_already_registered_target_does_nothing(self) -> None:
        """The normal case: the library is already loaded (live editor, or a re-publish)."""
        event_data = PublishWorkflowRegisteredEventData(
            start_flow_node_type="Start",
            start_flow_node_library_name="My Library",
            end_flow_node_type="End",
            end_flow_node_library_name="My Library",
            configuration_node_type="MyTarget",
            configuration_node_library_name="My Library",
        )
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._publish_target = "My Library"
        executor._workflows_to_register = ["/some/bundle/workflow.py"]

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.LibraryManager.return_value.get_registered_event_handlers.return_value = {
                "My Library": _registered_handler(event_data)
            }
            await executor._ensure_publish_target_library_registered()

        mock_gn.ahandle_request.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_workflows_to_register_does_nothing(self) -> None:
        """Nothing to derive a bundle root from: behaves identically to before (no regression)."""
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._publish_target = "My Library"
        executor._workflows_to_register = []

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.LibraryManager.return_value.get_registered_event_handlers.return_value = {}
            await executor._ensure_publish_target_library_registered()

        mock_gn.ahandle_request.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_bundled_manifest_matches_does_nothing(self, tmp_path: Path) -> None:
        """Not a bundled run (or the packager wasn't told the target's library): no manifest to find."""
        workflow_path = tmp_path / "my_workflow.py"
        workflow_path.touch()
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._publish_target = "My Library"
        executor._workflows_to_register = [str(workflow_path)]

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.LibraryManager.return_value.get_registered_event_handlers.return_value = {}
            await executor._ensure_publish_target_library_registered()

        mock_gn.ahandle_request.assert_not_called()

    @pytest.mark.asyncio
    async def test_registers_the_bundled_manifest_matching_the_target(self, tmp_path: Path) -> None:
        """The exact gap this exists for: a first publish, found via the bundle's own `libraries/`."""
        workflow_path = tmp_path / "my_workflow.py"
        workflow_path.touch()
        repo_dir = tmp_path / "libraries" / "my-library-repo"
        repo_dir.mkdir(parents=True)
        manifest_path = repo_dir / "griptape_nodes_library.json"
        manifest_path.write_text('{"name": "My Library"}', encoding="utf-8")

        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._publish_target = "My Library"
        executor._workflows_to_register = [str(workflow_path)]

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.LibraryManager.return_value.get_registered_event_handlers.return_value = {}
            mock_gn.ahandle_request = AsyncMock()
            await executor._ensure_publish_target_library_registered()

        mock_gn.ahandle_request.assert_awaited_once()
        await_args = mock_gn.ahandle_request.await_args
        assert await_args is not None
        sent_request = await_args.args[0]
        assert sent_request.file_path == str(manifest_path)

    @pytest.mark.asyncio
    async def test_a_failed_registration_raises_instead_of_running_without_the_library(self, tmp_path: Path) -> None:
        """Silently continuing would surface a misleading 'no library by that name' error later."""
        workflow_path = tmp_path / "my_workflow.py"
        workflow_path.touch()
        repo_dir = tmp_path / "libraries" / "my-library-repo"
        repo_dir.mkdir(parents=True)
        manifest_path = repo_dir / "griptape_nodes_library.json"
        manifest_path.write_text('{"name": "My Library"}', encoding="utf-8")

        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._publish_target = "My Library"
        executor._workflows_to_register = [str(workflow_path)]

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.LibraryManager.return_value.get_registered_event_handlers.return_value = {}
            mock_gn.ahandle_request = AsyncMock(
                return_value=RegisterLibraryFromFileResultFailure(result_details="library JSON is invalid")
            )
            with pytest.raises(LocalExecutorError, match="My Library"):
                await executor._ensure_publish_target_library_registered()


class TestSetInputForFlowPublishTargetHook:
    """library_pre_run_hook massages flow_input before it reaches the Start node(s)."""

    @pytest.mark.asyncio
    async def test_no_publish_target_leaves_input_untouched(self) -> None:
        """A run with no publish_target (today's normal case) behaves identically to before."""
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._publish_target = None
        start_node = MagicMock(spec=StartNode)
        flow = MagicMock()
        flow.nodes = {"Start": start_node}
        set_result = MagicMock()
        set_result.failed.return_value = False

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.FlowManager.return_value.get_flow_by_name.return_value = flow
            mock_gn.ahandle_request = AsyncMock(return_value=set_result)
            await executor._set_input_for_flow(flow_name="flow", flow_input={"Start": {"text": "original"}})

        values = {call.args[0].parameter_name: call.args[0].value for call in mock_gn.ahandle_request.await_args_list}
        assert values == {"text": "original"}

    @pytest.mark.asyncio
    async def test_matching_publish_target_hook_massages_input(self) -> None:
        """A matching registered library's library_pre_run_hook rewrites flow_input before it is set.

        No Configuration node needs to exist anywhere for this to work -- matching is purely by
        registered library name, which is exactly what makes this work on a target's first publish:
        that publish packages the artifact before its Configuration node is created
        (`WorkflowPublishing.on_publish_workflow_request` calls the publisher before
        `_store_configuration`), so the artifact's own graph has no such node yet.
        """
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._publish_target = "My Library"
        start_node = MagicMock(spec=StartNode)
        flow = MagicMock()
        flow.nodes = {"Start": start_node}
        set_result = MagicMock()
        set_result.failed.return_value = False

        async def pre_run_hook(flow_input: dict) -> dict:
            return {"Start": {"text": flow_input["Start"]["text"].upper()}}

        event_data = PublishWorkflowRegisteredEventData(
            start_flow_node_type="Start",
            start_flow_node_library_name="My Library",
            end_flow_node_type="End",
            end_flow_node_library_name="My Library",
            configuration_node_type="MyTarget",
            configuration_node_library_name="My Library",
            library_pre_run_hook=pre_run_hook,
        )

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.FlowManager.return_value.get_flow_by_name.return_value = flow
            mock_gn.LibraryManager.return_value.get_registered_event_handlers.return_value = {
                "My Library": _registered_handler(event_data)
            }
            mock_gn.ahandle_request = AsyncMock(return_value=set_result)
            await executor._set_input_for_flow(flow_name="flow", flow_input={"Start": {"text": "original"}})

        values = {call.args[0].parameter_name: call.args[0].value for call in mock_gn.ahandle_request.await_args_list}
        assert values == {"text": "ORIGINAL"}

    @pytest.mark.asyncio
    async def test_a_different_registered_libraries_hook_does_not_fire(self) -> None:
        """Two registered libraries: a different one's hook must not fire for this publish_target."""
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._publish_target = "Library A"
        start_node = MagicMock(spec=StartNode)
        flow = MagicMock()
        flow.nodes = {"Start": start_node}
        set_result = MagicMock()
        set_result.failed.return_value = False

        other_hook_called = False

        async def other_pre_run_hook(flow_input: dict) -> dict:
            nonlocal other_hook_called
            other_hook_called = True
            return flow_input

        event_data_a = PublishWorkflowRegisteredEventData(
            start_flow_node_type="Start",
            start_flow_node_library_name="Library A",
            end_flow_node_type="End",
            end_flow_node_library_name="Library A",
            configuration_node_type="TargetA",
            configuration_node_library_name="Library A",
            library_pre_run_hook=None,
        )
        event_data_b = PublishWorkflowRegisteredEventData(
            start_flow_node_type="Start",
            start_flow_node_library_name="Library B",
            end_flow_node_type="End",
            end_flow_node_library_name="Library B",
            configuration_node_type="TargetB",
            configuration_node_library_name="Library B",
            library_pre_run_hook=other_pre_run_hook,
        )

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.FlowManager.return_value.get_flow_by_name.return_value = flow
            mock_gn.LibraryManager.return_value.get_registered_event_handlers.return_value = {
                "Library A": _registered_handler(event_data_a),
                "Library B": _registered_handler(event_data_b),
            }
            mock_gn.ahandle_request = AsyncMock(return_value=set_result)
            await executor._set_input_for_flow(flow_name="flow", flow_input={"Start": {"text": "original"}})

        assert other_hook_called is False
        values = {call.args[0].parameter_name: call.args[0].value for call in mock_gn.ahandle_request.await_args_list}
        assert values == {"text": "original"}

    @pytest.mark.asyncio
    async def test_an_unmatched_publish_target_raises_instead_of_running_unmodified(self) -> None:
        """A publish_target naming no registered target must fail the run, not silently skip the hook.

        Running unmodified would be wrong, not merely incomplete: a target that relies on its
        pre-run hook to reshape flow_input (e.g. for a webhook payload) would then run with the
        raw, unreshaped input and could produce a result that looks successful but is wrong.
        """
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._publish_target = "My Library"

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.LibraryManager.return_value.get_registered_event_handlers.return_value = {}
            with pytest.raises(LocalExecutorError, match="My Library"):
                await executor._set_input_for_flow(flow_name="flow", flow_input={"Start": {"text": "original"}})

        mock_gn.FlowManager.assert_not_called()


class TestHandleExecutionEventPublishTargetHook:
    """library_post_run_hook massages flow output after resolution, before it is submitted."""

    @staticmethod
    def _resolved_event() -> ExecutionGriptapeNodeEvent:
        return ExecutionGriptapeNodeEvent(
            wrapped_event=ExecutionEvent(
                payload=ControlFlowResolvedEvent(end_node_name="End", parameter_output_values={})
            )
        )

    @pytest.mark.asyncio
    async def test_no_publish_target_submits_output_unchanged(self) -> None:
        """A run with no publish_target (today's normal case) behaves identically to before."""
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._publish_target = None
        output = {"End": {"text": "original"}}

        with (
            patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn,
            patch.object(executor, "_get_output_for_flow", return_value=output),
        ):
            mock_gn.FlowManager.return_value.get_flow_by_name.return_value = MagicMock(nodes={})
            is_finished, error = await executor._handle_execution_event(self._resolved_event(), flow_name="flow")

        assert is_finished is True
        assert error is None
        assert executor.output == output

    @pytest.mark.asyncio
    async def test_matching_publish_target_hook_massages_output(self) -> None:
        """A matching registered library's library_post_run_hook rewrites the output before submission.

        No Configuration node needs to exist anywhere for this to work -- matching is purely by
        registered library name, which is exactly what makes this work on a target's first publish:
        that publish packages the artifact before its Configuration node is created.
        """
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._publish_target = "My Library"

        async def post_run_hook(output: dict) -> dict:
            return {"End": {"text": output["End"]["text"].upper()}}

        event_data = PublishWorkflowRegisteredEventData(
            start_flow_node_type="Start",
            start_flow_node_library_name="My Library",
            end_flow_node_type="End",
            end_flow_node_library_name="My Library",
            configuration_node_type="MyTarget",
            configuration_node_library_name="My Library",
            library_post_run_hook=post_run_hook,
        )

        with (
            patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn,
            patch.object(executor, "_get_output_for_flow", return_value={"End": {"text": "original"}}),
        ):
            mock_gn.LibraryManager.return_value.get_registered_event_handlers.return_value = {
                "My Library": _registered_handler(event_data)
            }
            is_finished, error = await executor._handle_execution_event(self._resolved_event(), flow_name="flow")

        assert is_finished is True
        assert error is None
        assert executor.output == {"End": {"text": "ORIGINAL"}}

    @pytest.mark.asyncio
    async def test_a_different_registered_libraries_hook_does_not_fire(self) -> None:
        """Two registered libraries: a different one's hook must not fire for this publish_target."""
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._publish_target = "Library A"

        other_hook_called = False

        async def other_post_run_hook(output: dict) -> dict:
            nonlocal other_hook_called
            other_hook_called = True
            return output

        event_data_a = PublishWorkflowRegisteredEventData(
            start_flow_node_type="Start",
            start_flow_node_library_name="Library A",
            end_flow_node_type="End",
            end_flow_node_library_name="Library A",
            configuration_node_type="TargetA",
            configuration_node_library_name="Library A",
            library_post_run_hook=None,
        )
        event_data_b = PublishWorkflowRegisteredEventData(
            start_flow_node_type="Start",
            start_flow_node_library_name="Library B",
            end_flow_node_type="End",
            end_flow_node_library_name="Library B",
            configuration_node_type="TargetB",
            configuration_node_library_name="Library B",
            library_post_run_hook=other_post_run_hook,
        )
        output = {"End": {"text": "original"}}

        with (
            patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn,
            patch.object(executor, "_get_output_for_flow", return_value=output),
        ):
            mock_gn.LibraryManager.return_value.get_registered_event_handlers.return_value = {
                "Library A": _registered_handler(event_data_a),
                "Library B": _registered_handler(event_data_b),
            }
            is_finished, error = await executor._handle_execution_event(self._resolved_event(), flow_name="flow")

        assert other_hook_called is False
        assert is_finished is True
        assert error is None
        assert executor.output == output

    @pytest.mark.asyncio
    async def test_a_raising_hook_is_reported_as_the_run_failing(self) -> None:
        """A post_run_hook that raises must end the run with an error, not hang `arun`'s queue loop."""
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._publish_target = "My Library"

        async def failing_post_run_hook(output: dict) -> dict:  # noqa: ARG001
            msg = "boom"
            raise ValueError(msg)

        event_data = PublishWorkflowRegisteredEventData(
            start_flow_node_type="Start",
            start_flow_node_library_name="My Library",
            end_flow_node_type="End",
            end_flow_node_library_name="My Library",
            configuration_node_type="MyTarget",
            configuration_node_library_name="My Library",
            library_post_run_hook=failing_post_run_hook,
        )

        with (
            patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn,
            patch.object(executor, "_get_output_for_flow", return_value={"End": {"text": "original"}}),
        ):
            mock_gn.LibraryManager.return_value.get_registered_event_handlers.return_value = {
                "My Library": _registered_handler(event_data)
            }
            is_finished, error = await executor._handle_execution_event(self._resolved_event(), flow_name="flow")

        assert is_finished is True
        assert isinstance(error, LocalExecutorError)
        assert isinstance(error.__cause__, ValueError)

    @pytest.mark.asyncio
    async def test_an_unmatched_publish_target_fails_the_run_instead_of_submitting_unmodified_output(self) -> None:
        """Like the raising-hook case above: fail the run rather than hang or submit a wrong result.

        Returning the error (not raising) matters here: raising would hit `arun`'s queue loop's
        broad `except Exception`, which only logs and goes back to `event_queue.get()`, and nothing
        else arrives for a flow that already resolved, so that path would hang the run instead of
        failing it.
        """
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._publish_target = "My Library"

        with patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn:
            mock_gn.LibraryManager.return_value.get_registered_event_handlers.return_value = {}
            is_finished, error = await executor._handle_execution_event(self._resolved_event(), flow_name="flow")

        assert is_finished is True
        assert isinstance(error, LocalExecutorError)
        assert "My Library" in str(error)


class TestArunThreadsPublishTarget:
    """arun stores publish_target before preparing the workflow, and never forwards it as a kwarg."""

    @pytest.mark.asyncio
    async def test_publish_target_is_stored_before_prepare_is_called(self) -> None:
        """_set_input_for_flow (called from aprepare_workflow_for_run) must see the new target."""
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._workflows_to_register = []
        seen_during_prepare: list[str | None] = []

        async def fake_prepare(flow_input: Any, **kwargs: Any) -> str:  # noqa: ARG001
            seen_during_prepare.append(executor._publish_target)
            return "flow-name"

        mock_start_result = MagicMock()
        mock_start_result.failed.return_value = True  # short-circuit before the event loop

        with (
            patch.object(executor, "aprepare_workflow_for_run", new=fake_prepare),
            patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn,
        ):
            mock_gn.ahandle_request = AsyncMock(return_value=mock_start_result)

            with pytest.raises(LocalExecutorError, match="Failed to start flow"):
                await executor.arun(flow_input={}, publish_target="My Library")

        assert seen_during_prepare == ["My Library"]

    @pytest.mark.asyncio
    async def test_publish_target_is_not_forwarded_into_kwargs(self) -> None:
        """publish_target is a named parameter of arun, so it must never reach aprepare's **kwargs."""
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._workflows_to_register = []
        mock_prepare = AsyncMock(return_value="flow-name")
        mock_start_result = MagicMock()
        mock_start_result.failed.return_value = True

        with (
            patch.object(executor, "aprepare_workflow_for_run", new=mock_prepare),
            patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn,
        ):
            mock_gn.ahandle_request = AsyncMock(return_value=mock_start_result)

            with pytest.raises(LocalExecutorError, match="Failed to start flow"):
                await executor.arun(flow_input={}, publish_target="My Library")

        await_args = mock_prepare.await_args
        assert await_args is not None
        assert "publish_target" not in await_args.kwargs
        assert executor._publish_target == "My Library"


class TestArunDoesNotClearAConstructorGivenPublishTarget:
    """arun only overwrites _publish_target when its own publish_target argument is given.

    Codegen's execute_workflow passes the same **kwargs to both LocalWorkflowExecutor(**kwargs) and
    executor.arun(**kwargs), so a caller who only sets publish_target on the executor directly (not
    through execute_workflow's kwargs) must not have arun silently clear it back to None.
    """

    @staticmethod
    def _executor(publish_target: str | None) -> LocalWorkflowExecutor:
        executor = LocalWorkflowExecutor.__new__(LocalWorkflowExecutor)
        executor._publish_target = publish_target
        executor._workflows_to_register = []
        return executor

    @pytest.mark.asyncio
    async def test_arun_with_no_publish_target_argument_keeps_the_constructors_target(self) -> None:
        executor = self._executor("My Library")
        mock_prepare = AsyncMock(return_value="flow-name")
        mock_start_result = MagicMock()
        mock_start_result.failed.return_value = True

        with (
            patch.object(executor, "aprepare_workflow_for_run", new=mock_prepare),
            patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn,
        ):
            mock_gn.ahandle_request = AsyncMock(return_value=mock_start_result)

            with pytest.raises(LocalExecutorError, match="Failed to start flow"):
                await executor.arun(flow_input={})

        assert executor._publish_target == "My Library"

    @pytest.mark.asyncio
    async def test_arun_with_its_own_publish_target_argument_overwrites_the_constructors_target(self) -> None:
        executor = self._executor("Old Library")
        mock_prepare = AsyncMock(return_value="flow-name")
        mock_start_result = MagicMock()
        mock_start_result.failed.return_value = True

        with (
            patch.object(executor, "aprepare_workflow_for_run", new=mock_prepare),
            patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn,
        ):
            mock_gn.ahandle_request = AsyncMock(return_value=mock_start_result)

            with pytest.raises(LocalExecutorError, match="Failed to start flow"):
                await executor.arun(flow_input={}, publish_target="New Library")

        assert executor._publish_target == "New Library"

    @pytest.mark.asyncio
    async def test_arun_with_explicit_none_clears_the_constructors_target(self) -> None:
        """Explicitly passing publish_target=None is a real choice, distinct from leaving it out."""
        executor = self._executor("Old Library")
        mock_prepare = AsyncMock(return_value="flow-name")
        mock_start_result = MagicMock()
        mock_start_result.failed.return_value = True

        with (
            patch.object(executor, "aprepare_workflow_for_run", new=mock_prepare),
            patch(f"{MODULE_PATH}.GriptapeNodes") as mock_gn,
        ):
            mock_gn.ahandle_request = AsyncMock(return_value=mock_start_result)

            with pytest.raises(LocalExecutorError, match="Failed to start flow"):
                await executor.arun(flow_input={}, publish_target=None)

        assert executor._publish_target is None


class TestInitAcceptsPublishTarget:
    """__init__ accepts publish_target too, not just arun.

    Codegen's generated `execute_workflow(input, *, workflow_executor=None, **kwargs)` passes
    every unrecognized kwarg -- `publish_target` included -- to BOTH `LocalWorkflowExecutor(**kwargs)`
    and `executor.arun(**kwargs)` when the caller doesn't supply a pre-built executor. Without this
    parameter on `__init__`, that default path raised TypeError at construction, before `arun` ever
    ran, so `execute_workflow(input=..., publish_target=(...))` with no explicit `workflow_executor`
    never actually worked.
    """

    def test_init_does_not_raise_with_publish_target(self) -> None:
        """The default-executor path codegen takes must not crash before arun runs."""
        executor = LocalWorkflowExecutor(publish_target="My Library")

        assert executor._publish_target == "My Library"

    def test_init_defaults_publish_target_to_none(self) -> None:
        """Every other existing caller of LocalWorkflowExecutor() must see no behavior change."""
        executor = LocalWorkflowExecutor()

        assert executor._publish_target is None
