from __future__ import annotations

import json
import logging
import os
import traceback
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self

from griptape_nodes.bootstrap.workflow_executors.workflow_executor import WorkflowExecutor
from griptape_nodes.common.macro_parser.core import ParsedMacro
from griptape_nodes.common.project_templates.situation import BuiltInSituation
from griptape_nodes.exe_types.node_types import EndNode, StartNode
from griptape_nodes.retained_mode.engine import has_current_engine
from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete
from griptape_nodes.retained_mode.events.base_events import (
    EventRequest,
    ExecutionGriptapeNodeEvent,
)
from griptape_nodes.retained_mode.events.execution_events import StartFlowRequest
from griptape_nodes.retained_mode.events.flow_events import (
    GetTopLevelFlowRequest,
    GetTopLevelFlowResultSuccess,
    SerializeFlowToCommandsRequest,
    SerializeFlowToCommandsResultSuccess,
)
from griptape_nodes.retained_mode.events.library_events import (
    RegisterLibraryFromFileRequest,
    RegisterLibraryFromFileResultFailure,
)
from griptape_nodes.retained_mode.events.parameter_events import SetParameterValueRequest
from griptape_nodes.retained_mode.events.project_events import (
    ActivateWorkspaceProjectRequest,
    GetCurrentProjectRequest,
    GetCurrentProjectResultSuccess,
    GetPathForMacroRequest,
    GetPathForMacroResultSuccess,
    GetSituationRequest,
    GetSituationResultSuccess,
    LoadProjectTemplateRequest,
    LoadProjectTemplateResultSuccess,
    SetCurrentProjectRequest,
)
from griptape_nodes.retained_mode.events.workflow_events import (
    PublishWorkflowRegisteredEventData,
    PublishWorkflowRequest,
    RunWorkflowFromScratchRequest,
    RunWorkflowFromScratchResultSuccess,
    SaveWorkflowFileFromSerializedFlowRequest,
    SaveWorkflowFileFromSerializedFlowResultSuccess,
    WorkflowStatus,
)
from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes
from griptape_nodes.retained_mode.managers.config_manager import ENV_VAR_PREFIX
from griptape_nodes.retained_mode.runtime.binding import bound_workflow
from griptape_nodes.serialization.values import decode_value

if TYPE_CHECKING:
    from argparse import ArgumentParser, Namespace
    from types import TracebackType

    from griptape_nodes.drivers.storage import StorageBackend
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

logger = logging.getLogger(__name__)

STORAGE_BACKEND_ENV_VAR = f"{ENV_VAR_PREFIX}STORAGE_BACKEND"

# Distinguishes "arun's publish_target was not given" from "given as None": codegen's
# execute_workflow only passes publish_target through **kwargs when the published script set it,
# so arun must not clear a publish_target already given to __init__ just because a caller left
# its own argument out.
_PUBLISH_TARGET_NOT_GIVEN = object()


class LocalExecutorError(Exception):
    """Exception raised during local workflow execution."""


def _find_publish_target_event_data(
    publish_target: str | None,
) -> PublishWorkflowRegisteredEventData | None:
    """The registered publish target matching `publish_target`, the library that owns this artifact's target.

    A library registers at most one `PublishWorkflowRequest` handler, keyed by its own name (see
    `LibraryManager.on_register_event_handler`), so the library's name alone already uniquely
    identifies a publish target -- no Configuration node is needed to key on, and nothing about a
    Configuration node's own type name can ever go stale here. Nothing further needs confirming
    against the running flow: a target's first publish packages the artifact before its
    Configuration node is created (`WorkflowPublishing.on_publish_workflow_request` calls the
    publisher before `_store_configuration`), so that artifact's own graph has no such node yet,
    and requiring one here would silently skip every target's first run.
    """
    if publish_target is None:
        return None

    registered_handlers = GriptapeNodes.LibraryManager().get_registered_event_handlers(
        request_type=PublishWorkflowRequest
    )
    registered_handler = registered_handlers.get(publish_target)
    if registered_handler is None:
        return None
    event_data = registered_handler.event_data
    if not isinstance(event_data, PublishWorkflowRegisteredEventData):
        return None
    return event_data


def _missing_publish_target_message(publish_target: str) -> str:
    """Why `publish_target` has no registered match: the library isn't loaded, or it was renamed."""
    return (
        f"This artifact was published for the target registered by library '{publish_target}', but no "
        "library by that name is registered in this run. The library may not be registered, or it may "
        "have been renamed since this artifact was published."
    )


def _find_bundled_library_json(bundle_root: Path, library_name: str) -> Path | None:
    """The `griptape_nodes_library.json` under `bundle_root/libraries/*/` declaring `library_name`.

    `WorkflowPackager` always copies every library it bundles (including a publish target's own,
    when the publisher names it via `publish_target_library_name`) under `bundle_root/libraries/`,
    one directory per library, each holding that library's own `griptape_nodes_library.json`. This
    walks that same layout to find the one declaring `library_name`, rather than assuming a path:
    the directory name is the library's *repo* name, which has no fixed relationship to the
    library's own declared `name`.
    """
    libraries_dir = bundle_root / "libraries"
    if not libraries_dir.is_dir():
        return None
    for manifest_path in libraries_dir.glob("*/griptape_nodes_library.json"):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if manifest.get("name") == library_name:
            return manifest_path
    return None


def _read_bundled_publish_target(bundle_root: Path) -> str | None:
    """The `publish_target_library_name` `WorkflowPackager.write_config` wrote into this bundle, if any.

    Lets a published artifact's run script omit `publish_target` entirely: the packager already
    knows the identity at publish time (a publisher names it via `publish_target_library_name`),
    so it writes it into the bundle's own config once instead of every publisher's own
    entry-point script template baking it in by hand.

    Raises:
        LocalExecutorError: The bundle has a `griptape_nodes_config.json` but it couldn't be read
            or parsed. A missing file is a run with no bundled target, not an error; a present but
            broken one means the run would otherwise silently skip this target's hooks.
    """
    config_path = bundle_root / "griptape_nodes_config.json"
    if not config_path.is_file():
        return None
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        msg = f"Attempted to read this bundle's publish target from '{config_path}'. Failed because: {e}"
        raise LocalExecutorError(msg) from e
    library_name = config.get("publish_target_library_name")
    return library_name if isinstance(library_name, str) else None


class LocalWorkflowExecutor(WorkflowExecutor):
    def __init__(  # noqa: PLR0913
        self,
        storage_backend: StorageBackend | None = None,
        *,
        project_file_path: Path | None = None,
        skip_library_loading: bool = False,
        workflows_to_register: list[str] | None = None,
        save_on_failure_path: str | None = None,
        pickle_control_flow_result: bool = False,  # noqa: ARG002 deprecated and ignored
        publish_target: str | None = None,
    ):
        super().__init__()
        # None keeps the configured storage backend.
        if storage_backend is not None:
            self._set_storage_backend(storage_backend=storage_backend)
        self._project_file_path = project_file_path
        self._skip_library_loading = skip_library_loading
        self._workflows_to_register = workflows_to_register or []
        self._save_on_failure_path = save_on_failure_path
        self._workflow: WorkflowRuntime | None = None
        # codegen's execute_workflow passes the same **kwargs to __init__ and arun.
        self._publish_target: str | None = publish_target

    async def __aenter__(self) -> Self:
        """Async context manager entry: initialize queue and broadcast app initialization."""
        GriptapeNodes.EventManager().initialize_queue()

        # Activate the project BEFORE broadcasting AppInitializationComplete: the
        # user-specified one, else the configured one, so a configured project that
        # can't be activated fails the run instead of falling back to system defaults.
        # At this point ProjectManager._initialization_complete is still False, so the
        # project switch skips the heavy library reload that would otherwise clear the
        # flow/nodes already created at module import time.
        if self._project_file_path is not None:
            await self._load_project(self._project_file_path)
        else:
            await self._activate_workspace_project()

        await GriptapeNodes.EventManager().abroadcast_app_event(
            AppInitializationComplete(
                skip_library_loading=self._skip_library_loading,
                workflows_to_register=self._workflows_to_register,
                defer_pending_library_resets=True,
            )
        )
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Async context manager exit."""
        # TODO: Broadcast shutdown https://github.com/griptape-ai/griptape-nodes-engine/issues/2149
        try:
            if exc_val is not None and self._save_on_failure_path is not None:
                await self._save_failed_workflow(exc_val)
        finally:
            if self._workflow is not None and bound_workflow.get() is self._workflow:
                bound_workflow.set(None)
            self._workflow = None

    def _get_workflow_name(self) -> str:
        """The name a failed workflow's file starts with.

        A saved workflow's registry name. A workflow with no file, such as a library workflow's
        copy, takes the name its first save would (`suggested_file_stem`), since its
        "unsaved:<id>" registry name is not a valid file name; "workflow" if that leaves nothing.
        """
        try:
            workflow = GriptapeNodes.ContextManager().get_current_workflow()
            suggested_file_stem = GriptapeNodes.get_instance().workflow_registry.suggested_file_stem(workflow)
        except Exception as e:
            msg = f"Failed to get current workflow from context manager: {e}"
            logger.exception(msg)
            raise LocalExecutorError(msg) from e
        if workflow.is_saved:
            return workflow.name
        if suggested_file_stem is None:
            return "workflow"
        return suggested_file_stem

    def _load_flow_for_workflow(self) -> str:
        try:
            context_manager = GriptapeNodes.ContextManager()
            return context_manager.get_current_flow().name
        except Exception as e:
            msg = f"Failed to get current flow from context manager: {e}"
            logger.exception(msg)
            raise LocalExecutorError(msg) from e

    def _set_storage_backend(self, storage_backend: StorageBackend) -> None:
        """Apply `storage_backend` to this process via its env var, without writing the user's config.

        Must run before the engine is built, since the engine picks its storage driver then.
        """
        if has_current_engine():
            logger.warning(
                "Attempted to use storage backend '%s' for this workflow run. Ignored because the "
                "engine had already started before the workflow executor was created, so the run "
                "keeps the storage backend the engine started with.",
                storage_backend.value,
            )
            return

        os.environ[STORAGE_BACKEND_ENV_VAR] = storage_backend.value

    async def _load_project(self, project_file_path: Path) -> None:
        """Load a project template and set it as the active project."""
        load_result = await GriptapeNodes.ahandle_request(LoadProjectTemplateRequest(project_path=project_file_path))
        if not isinstance(load_result, LoadProjectTemplateResultSuccess):
            msg = f"Attempted to load project template from {project_file_path}. Failed with result: {load_result}"
            raise LocalExecutorError(msg)

        set_result = await GriptapeNodes.ahandle_request(SetCurrentProjectRequest(project_id=load_result.project_id))
        if set_result.failed():
            msg = f"Attempted to set project {load_result.project_id} as current. Failed with result: {set_result}"
            raise LocalExecutorError(msg)

        logger.info("Loaded and activated project template from %s", project_file_path)

    async def _activate_workspace_project(self) -> None:
        """Activate the configured project, raising LocalExecutorError if it cannot be activated."""
        result = await GriptapeNodes.ahandle_request(ActivateWorkspaceProjectRequest(fail_if_project_file_missing=True))
        if result.failed():
            msg = (
                "Attempted to activate the configured project before running the workflow. "
                f"Failed because: {result.result_details}"
            )
            raise LocalExecutorError(msg)

        logger.debug("Workspace project activation: %s", result.result_details)

    def _submit_output(self, output: dict) -> None:
        self.output = output

    async def _resolve_publish_target(self) -> None:
        """Fill in `self._publish_target` from the bundle's own config, when nothing else gave one.

        A published run's entry-point script never has to pass `publish_target` itself:
        `WorkflowPackager.write_config` already wrote the identity into the bundle's own
        `griptape_nodes_config.json` at publish time. This only fills the gap when neither
        `__init__` nor `arun` was given one explicitly -- either of those stays authoritative.
        """
        if self._publish_target is not None:
            return
        if not self._workflows_to_register:
            return
        bundle_root = Path(self._workflows_to_register[0]).resolve().parent  # noqa: ASYNC240
        self._publish_target = _read_bundled_publish_target(bundle_root)

    async def _ensure_publish_target_library_registered(self) -> None:
        """Register this run's publish target's own library, if it isn't loaded yet.

        A standalone run always builds with `skip_library_loading=True` (see `codegen.py`), so it
        never reads `griptape_nodes_config.json`'s `libraries_to_register` -- only the workflow
        module's own, save-time `RegisterLibraryFromFileRequest` calls run. A workflow's first
        publish to a target packages it before that target's Configuration node exists, so at that
        time nothing in the workflow references the target's library and the generated module
        never learns to register it. Every other run (the live editor, a re-publish once the node
        exists) already has the library loaded by the time this runs, so this is a no-op there; it
        only does anything for a standalone run of a target's first-ever publish.

        Raises:
            LocalExecutorError: Registration failed. Letting the run continue would surface a
                misleading "no library by that name is registered" error later instead of this one.
        """
        if self._publish_target is None:
            return
        if _find_publish_target_event_data(self._publish_target) is not None:
            return
        if not self._workflows_to_register:
            return
        bundle_root = Path(self._workflows_to_register[0]).resolve().parent  # noqa: ASYNC240
        manifest_path = _find_bundled_library_json(bundle_root, self._publish_target)
        if manifest_path is None:
            return
        result = await GriptapeNodes.ahandle_request(RegisterLibraryFromFileRequest(file_path=str(manifest_path)))
        if isinstance(result, RegisterLibraryFromFileResultFailure):
            msg = (
                f"Attempted to register publish target library '{self._publish_target}' from "
                f"'{manifest_path}'. Failed due to {result.result_details}."
            )
            raise LocalExecutorError(msg)

    async def _set_input_for_flow(self, flow_name: str, flow_input: dict[str, dict]) -> None:
        event_data = _find_publish_target_event_data(self._publish_target)
        if self._publish_target is not None and event_data is None:
            raise LocalExecutorError(_missing_publish_target_message(self._publish_target))
        if event_data is not None and event_data.library_pre_run_hook is not None:
            flow_input = await event_data.library_pre_run_hook(flow_input)

        control_flow = GriptapeNodes.FlowManager().get_flow_by_name(flow_name)
        nodes = control_flow.nodes
        for node_name, node in nodes.items():
            if isinstance(node, StartNode):
                param_map: dict | None = flow_input.get(node_name)
                if param_map is not None:
                    for parameter_name, parameter_value in param_map.items():
                        # Decoded here, not where the input arrives, so classes from the flow's
                        # libraries resolve: those libraries are registered by now.
                        set_parameter_value_request = SetParameterValueRequest(
                            parameter_name=parameter_name,
                            value=decode_value(parameter_value),
                            node_name=node_name,
                        )
                        set_parameter_value_result = await GriptapeNodes.ahandle_request(set_parameter_value_request)

                        if set_parameter_value_result.failed():
                            msg = f"Failed to set parameter {parameter_name} for node {node_name}."
                            raise LocalExecutorError(msg)

    def _get_output_for_flow(self, flow_name: str) -> dict:
        control_flow = GriptapeNodes.FlowManager().get_flow_by_name(flow_name)
        nodes = control_flow.nodes
        output = {}
        for node_name, node in nodes.items():
            if isinstance(node, EndNode):
                output[node_name] = node.parameter_values
                # Parameter_output_values should also be included, and should take priority over parameter_values
                output[node_name].update(node.parameter_output_values)

        return output

    async def _load_workflow_from_path(self, workflow_path: str) -> None:
        """Load a workflow from a file path."""

        def _raise_load_error(msg: str) -> None:
            raise LocalExecutorError(msg)

        try:
            # Use the RunWorkflowFromScratchRequest to load the workflow
            request = RunWorkflowFromScratchRequest(file_path=workflow_path)
            result = await GriptapeNodes.ahandle_request(request)

            logger.info("Successfully loaded workflow from %s", workflow_path)
        except Exception as e:
            msg = f"Error loading workflow from path {workflow_path}: {e}"
            logger.exception(msg)
            raise LocalExecutorError(msg) from e

        if result.failed():
            msg = f"Failed to load workflow from path {workflow_path}"
            _raise_load_error(msg)

        # The requests below and `_save_failed_workflow` name no workflow, so bind the one this run opened.
        if isinstance(result, RunWorkflowFromScratchResultSuccess) and result.workflow_id is not None:
            engine = GriptapeNodes.get_instance()
            self._workflow = engine.open_workflows.get(result.workflow_id)
            bound_workflow.set(self._workflow)

        # A FLAWED load succeeded but is missing pieces -- placeholders stand in for nodes whose
        # library would not register. That trade is right in the editor, where an artist can see
        # the placeholders and decide; here there is nobody to see them, so a run would silently
        # produce output from an incomplete graph.
        if isinstance(result, RunWorkflowFromScratchResultSuccess) and result.status is not WorkflowStatus.GOOD:
            msg = (
                f"Loaded workflow from path {workflow_path} with status {result.status}, "
                f"which cannot be executed: {result.result_details}"
            )
            _raise_load_error(msg)

    async def _handle_event_request(self, event: EventRequest) -> None:
        """Handle EventRequest objects by processing them through GriptapeNodes."""
        await GriptapeNodes.ahandle_request(event.request)

    async def _handle_execution_event(
        self, event: ExecutionGriptapeNodeEvent, flow_name: str
    ) -> tuple[bool, Exception | None]:
        """Handle ExecutionGriptapeNodeEvent and return (is_finished, error)."""
        result_event = event.wrapped_event

        if type(result_event.payload).__name__ == "ControlFlowResolvedEvent":
            output = self._get_output_for_flow(flow_name=flow_name)
            event_data = _find_publish_target_event_data(self._publish_target)
            if self._publish_target is not None and event_data is None:
                # Raising here, instead of returning the error like the hook-failure case below,
                # would hit `arun`'s queue loop's broad `except Exception`, which only logs and
                # goes back to `event_queue.get()`: nothing else arrives for a flow that already
                # resolved, so that path hangs the run instead of failing it.
                msg = _missing_publish_target_message(self._publish_target)
                logger.error(msg)
                return True, LocalExecutorError(msg)
            if event_data is not None and event_data.library_post_run_hook is not None:
                try:
                    output = await event_data.library_post_run_hook(output)
                except Exception as e:
                    # A raise here leaves this method and hits `arun`'s queue loop's broad
                    # `except Exception`, which only logs and goes back to `event_queue.get()`.
                    # Nothing else will ever arrive on the queue for a flow that already
                    # resolved, so that path hangs the run instead of failing it.
                    msg = f"The publish target's post-run hook failed: {e}"
                    logger.exception(msg)
                    error = LocalExecutorError(msg)
                    error.__cause__ = e
                    return True, error
            self._submit_output(output)
            logger.info("Workflow finished!")
            return True, None
        if type(result_event.payload).__name__ == "ControlFlowCancelledEvent":
            msg = "Control flow cancelled"
            return True, LocalExecutorError(msg)

        return False, None

    async def aprepare_workflow_for_run(
        self,
        flow_input: Any,
        **kwargs: Any,
    ) -> str:
        """Prepares a local workflow for execution.

        This method sets up the environment for executing a workflow, including
        initializing event listeners, registering libraries, loading the user-defined
        workflow, and preparing the specified workflow for execution.
        Parameters:
            flow_input: Input data for the flow, typically a dictionary.

        Returns:
            str: The name of the prepared flow.
        """
        GriptapeNodes.EventManager().initialize_queue()

        # Load workflow from file if workflow_path is provided
        workflow_path = kwargs.get("workflow_path")
        if workflow_path:
            await self._load_workflow_from_path(workflow_path)

        # Load the flow
        flow_name = self._load_flow_for_workflow()
        # Now let's set the input to the flow
        await self._set_input_for_flow(flow_name=flow_name, flow_input=flow_input)

        return flow_name

    async def _resolve_failure_save_path(self, workflow_name: str) -> str | None:
        """Resolve the user-supplied save-on-failure path to an absolute path string.

        Empty string sentinel means "use project situation"; None means disabled.
        """
        if self._save_on_failure_path is None:
            return None

        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        file_name_base = f"{workflow_name}_failed_{timestamp}"
        workspace = GriptapeNodes.ConfigManager().workspace_path
        fallback = str(workspace / "failures" / f"{file_name_base}.py")

        if self._save_on_failure_path:
            # expanduser is a pure string operation with no I/O; ASYNC240 does not apply here.
            expanded = os.path.expanduser(self._save_on_failure_path)  # noqa: PTH111, ASYNC240
            user_path = Path(expanded)
            if user_path.is_absolute():
                resolved = str(user_path)
            else:
                current_project_result = await GriptapeNodes.ahandle_request(GetCurrentProjectRequest())
                if isinstance(current_project_result, GetCurrentProjectResultSuccess):
                    resolved = str(current_project_result.project_info.project_base_dir / user_path)
                else:
                    resolved = str(workspace / user_path)
            return resolved

        # Empty sentinel — use the save_failed_workflow situation
        situation_result = await GriptapeNodes.ahandle_request(
            GetSituationRequest(situation_name=BuiltInSituation.SAVE_FAILED_WORKFLOW)
        )
        if not isinstance(situation_result, GetSituationResultSuccess):
            logger.warning(
                "Could not find '%s' situation; falling back to workspace root.",
                BuiltInSituation.SAVE_FAILED_WORKFLOW,
            )
            return fallback

        parsed_macro = ParsedMacro(template=situation_result.situation.macro)
        path_result = await GriptapeNodes.ahandle_request(
            GetPathForMacroRequest(
                parsed_macro=parsed_macro,
                variables={"file_name_base": file_name_base, "file_extension": "py"},
            )
        )
        if not isinstance(path_result, GetPathForMacroResultSuccess):
            logger.warning("Could not resolve save_failed_workflow macro; falling back to workspace root.")
            return fallback

        return str(path_result.absolute_path)

    async def _save_failed_workflow(self, error: BaseException | str) -> None:
        """Serialize and save the current flow state to a file for post-mortem debugging.

        Never raises — logs and returns on any internal failure so the original
        workflow exception propagates unchanged.
        """
        if self._save_on_failure_path is None:
            return

        try:
            # Bound again here: the failure may surface in a context the run's binding didn't reach.
            engine = GriptapeNodes.get_instance()
            workflow = self._workflow
            if workflow is None:
                workflow = engine.current_workflow_or_none()
            if workflow is None:
                logger.error("save_failed_workflow: the run is bound to no workflow; skipping save.")
                return
            with engine.bind_workflow(workflow):
                # _get_workflow_name() can fail if the context manager is in a bad state at failure time;
                # fall back to a generic name rather than letting that secondary failure surface.
                try:
                    workflow_name = self._get_workflow_name()
                except Exception:
                    logger.warning("save_failed_workflow: could not retrieve workflow name; using 'workflow'.")
                    workflow_name = "workflow"
                await self._save_workflow_state(workflow_name, error)
        except Exception:
            logger.exception("save_failed_workflow: unexpected error during failure save (original error unchanged).")

    async def _save_workflow_state(self, workflow_name: str, error: BaseException | str) -> None:
        """Save the bound workflow's flow state to the failure path, logging why when it can't."""
        top_level_flow_result = await GriptapeNodes.ahandle_request(GetTopLevelFlowRequest())
        if (
            not isinstance(top_level_flow_result, GetTopLevelFlowResultSuccess)
            or top_level_flow_result.flow_name is None
        ):
            logger.error("save_failed_workflow: could not get top-level flow; skipping save.")
            return

        serialized_flow_result = await GriptapeNodes.ahandle_request(
            SerializeFlowToCommandsRequest(
                flow_name=top_level_flow_result.flow_name,
                include_create_flow_command=True,
            )
        )
        if not isinstance(serialized_flow_result, SerializeFlowToCommandsResultSuccess):
            logger.error("save_failed_workflow: could not serialize flow; skipping save.")
            return
        for value_left_out in serialized_flow_result.values_left_out:
            logger.warning(value_left_out.save_warning())

        target_path = await self._resolve_failure_save_path(workflow_name)
        if target_path is None:
            return

        timestamp = datetime.now(UTC).isoformat()
        if isinstance(error, BaseException):
            error_text = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        else:
            error_text = str(error)
        description = f"Workflow failed at {timestamp}.\n\n{error_text}"

        file_name = Path(target_path).stem
        save_result = await GriptapeNodes.ahandle_request(
            SaveWorkflowFileFromSerializedFlowRequest(
                serialized_flow_commands=serialized_flow_result.serialized_flow_commands,
                file_name=file_name,
                file_path=target_path,
                description=description,
            )
        )
        if not isinstance(save_result, SaveWorkflowFileFromSerializedFlowResultSuccess):
            logger.error("save_failed_workflow: save request failed: %s", save_result)
            return
        logger.info("Saved failed workflow state to %s", save_result.file_path)

    async def arun(
        self,
        flow_input: Any,
        storage_backend: StorageBackend | None = None,  # noqa: ARG002
        *,
        pickle_control_flow_result: bool | None = None,  # noqa: ARG002 deprecated and ignored
        publish_target: str | None = _PUBLISH_TARGET_NOT_GIVEN,  # type: ignore[assignment]
        **kwargs: Any,
    ) -> None:
        """Executes a local workflow.

        Executes a workflow by setting up event listeners, registering libraries,
        loading the user-defined workflow, and running the specified workflow.

        Parameters:
            workflow_name: The name of the workflow to execute.
            flow_input: Input data for the flow, typically a dictionary.
            storage_backend: Accepted for compatibility with the base-class run path,
                but ignored here: the storage backend is applied once at construction
                via `_set_storage_backend`. Passing it to the run path has no effect.
            pickle_control_flow_result: Deprecated and ignored.
            publish_target: The name of the library providing this artifact's publish target, if
                it has one. Left unset, a publish_target already given to __init__ is kept rather
                than cleared, and if neither gave one, it is read back from the bundle's own
                config (see `_resolve_publish_target`).

        Returns:
            None
        """
        if publish_target is not _PUBLISH_TARGET_NOT_GIVEN:
            self._publish_target = publish_target
        await self._resolve_publish_target()
        await self._ensure_publish_target_library_registered()

        flow_name = await self.aprepare_workflow_for_run(
            flow_input=flow_input,
            **kwargs,
        )

        # Now send the run command to actually execute it
        start_flow_request = StartFlowRequest(flow_name=flow_name)
        start_flow_result = await GriptapeNodes.ahandle_request(start_flow_request)

        if start_flow_result.failed():
            msg = f"Failed to start flow {flow_name}"
            raise LocalExecutorError(msg)

        logger.info("Workflow started!")

        # Wait for the control flow to finish
        is_flow_finished = False
        error: Exception | None = None

        event_queue = GriptapeNodes.EventManager().event_queue
        while not is_flow_finished:
            try:
                event = await event_queue.get()

                if isinstance(event, EventRequest):
                    await self._handle_event_request(event)
                elif isinstance(event, ExecutionGriptapeNodeEvent):
                    is_flow_finished, error = await self._handle_execution_event(event, flow_name)

                event_queue.task_done()

            except Exception as e:
                msg = f"Error handling queue event: {e}"
                logger.info(msg)

        if error is not None:
            raise error

    @classmethod
    def add_cli_arguments(
        cls,
        parser: ArgumentParser,
        *,
        pickle_control_flow_result_default: bool = False,
    ) -> None:
        super().add_cli_arguments(parser, pickle_control_flow_result_default=pickle_control_flow_result_default)
        cls._add_save_on_failure_argument(parser)

    @classmethod
    def _add_save_on_failure_argument(cls, parser: ArgumentParser) -> None:
        parser.add_argument(
            "--save-on-failure",
            nargs="?",
            const="",
            default=None,
            help=(
                "On failure, save the current workflow state as a .py file. "
                "With no value: uses the project 'save_failed_workflow' situation. "
                "With a value: absolute or project-relative path."
            ),
        )

    @classmethod
    def _cli_constructor_kwargs(cls, args: Namespace) -> dict[str, Any]:
        kwargs = super()._cli_constructor_kwargs(args)
        kwargs["save_on_failure_path"] = args.save_on_failure
        return kwargs
