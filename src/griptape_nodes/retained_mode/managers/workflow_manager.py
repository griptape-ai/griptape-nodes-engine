from __future__ import annotations

import asyncio
import contextvars
import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple, TypeVar

import anyio
import semver
from rich.box import HEAVY_EDGE
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from griptape_nodes.files.path_utils import (
    canonicalize_for_identity,
    derive_registry_key,
)
from griptape_nodes.node_library.workflow_registry import (
    Workflow,
    WorkflowAddressError,
    WorkflowMetadata,
    WorkflowMetadataError,
    WorkflowMetadataFileError,
    WorkflowMetadataMissingTableError,
    WorkflowMetadataSchemaError,
    WorkflowMetadataSectionCountError,
    WorkflowMetadataTomlError,
    WorkflowShape,
    read_workflow_metadata,
)
from griptape_nodes.retained_mode.engine import EngineScoped
from griptape_nodes.retained_mode.events.app_events import (
    EngineInitializationProgress,
    InitializationPhase,
    InitializationStatus,
)

# Runtime imports for ResultDetails since it's used at runtime
from griptape_nodes.retained_mode.events.base_events import AppEvent, ResultDetails
from griptape_nodes.retained_mode.events.library_events import (
    GetLibraryMetadataRequest,
    GetLibraryMetadataResultSuccess,
    ListRegisteredLibrariesRequest,
    ListRegisteredLibrariesResultSuccess,
)
from griptape_nodes.retained_mode.events.workflow_events import (
    GetWorkflowShapeRequest,
    GetWorkflowShapeResultFailure,
    GetWorkflowShapeResultSuccess,
    ImportWorkflowRequest,
    ImportWorkflowResultFailure,
    ImportWorkflowResultSuccess,
    LoadWorkflowMetadata,
    LoadWorkflowMetadataResultFailure,
    LoadWorkflowMetadataResultSuccess,
    RefreshWorkflowRegistryRequest,
    RefreshWorkflowRegistryResultFailure,
    RefreshWorkflowRegistryResultSuccess,
    RegisterWorkflowRequest,
    RegisterWorkflowResultFailure,
    RegisterWorkflowResultSuccess,
    RegisterWorkflowsFromConfigRequest,
    RegisterWorkflowsFromConfigResultFailure,
    RegisterWorkflowsFromConfigResultSuccess,
    WorkflowDependencyInfo,
    WorkflowDependencyStatus,
    WorkflowStatus,
)
from griptape_nodes.retained_mode.managers.fitness_problems.workflows import (
    InvalidDependencyVersionStringProblem,
    InvalidLibraryVersionStringProblem,
    InvalidMetadataSchemaProblem,
    InvalidMetadataSectionCountProblem,
    InvalidTomlFormatProblem,
    LibraryNotRegisteredProblem,
    LibraryVersionBelowRequiredProblem,
    LibraryVersionLargeDifferenceProblem,
    LibraryVersionMajorMismatchProblem,
    LibraryVersionMinorDifferenceProblem,
    MissingCreationDateProblem,
    MissingLastModifiedDateProblem,
    MissingTomlSectionProblem,
    WorkflowNotFoundProblem,
)
from griptape_nodes.retained_mode.managers.settings import WORKFLOWS_TO_REGISTER_KEY
from griptape_nodes.retained_mode.managers.workflow.branching import WorkflowBranching
from griptape_nodes.retained_mode.managers.workflow.catalog import WorkflowCatalog
from griptape_nodes.retained_mode.managers.workflow.codegen import WORKFLOW_METADATA_HEADER, WorkflowCodeGenerator
from griptape_nodes.retained_mode.managers.workflow.file_operations import WorkflowFileOperations
from griptape_nodes.retained_mode.managers.workflow.loading import EPOCH_START
from griptape_nodes.retained_mode.managers.workflow.publishing import WorkflowPublishing
from griptape_nodes.retained_mode.managers.workflow.referenced_dependencies import (
    ReferencedWorkflowDependencies,
    collect_referenced_workflow_dependencies,
)
from griptape_nodes.retained_mode.managers.workflow.referenced_import import ReferencedWorkflowImport
from griptape_nodes.retained_mode.managers.workflow.running import WorkflowRunner, collate_problems_by_type
from griptape_nodes.retained_mode.managers.workflow.saving import (
    WorkflowSaver,
)
from griptape_nodes.retained_mode.managers.workflow.shape import extract_workflow_shape
from griptape_nodes.retained_mode.managers.workflow.variable_substitution import VariableSubstitution
from griptape_nodes.retained_mode.request_handlers import handles
from griptape_nodes.utils.file_utils import find_files_recursive

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from contextvars import Token
    from types import TracebackType

    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.events.base_events import ResultPayload
    from griptape_nodes.retained_mode.events.flow_events import SerializedFlowCommands
    from griptape_nodes.retained_mode.managers.event_manager import EventManager
    from griptape_nodes.retained_mode.managers.fitness_problems.workflows.workflow_problem import WorkflowProblem
    from griptape_nodes.retained_mode.managers.workflow.running import WorkflowExecutionResult
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime


T = TypeVar("T")

logger = logging.getLogger("griptape_nodes")

_SCAN_PROGRESS_COALESCE_KEY = "workflow_scan_progress"

# How many squelch contexts the current context is inside of; see `WorkflowManager.WorkflowSquelchContext`.
#
# Scoped to the context rather than to the manager because a squelch belongs to the load that
# entered it, not to a workflow: a load closes the workflow it starts from and opens the one it
# loads. A ContextVar is inherited by the requests the load dispatches, the tasks it spawns, and
# `asyncio.to_thread` work, so edits made from any other task are still reported as edits.
_squelch_workflow_altered_depth: contextvars.ContextVar[int] = contextvars.ContextVar(
    "_squelch_workflow_altered_depth", default=0
)


class WorkflowRegistrationResult(NamedTuple):
    """Result of processing workflows for registration."""

    succeeded: list[str]
    failed: list[str]
    # Ids of the entries the files were registered under, or found already registered under.
    workflow_ids: list[str]


class WorkflowCandidate(NamedTuple):
    """What the registration scan's first pass learned about one `.py` file.

    `is_workflow` is False for files that were never workflows (no metadata header, or
    unreadable); those stay out of the load report entirely. When it is True, `metadata` is
    the parsed header, or None if the header is malformed and the second pass should re-read
    the file to report exactly how.
    """

    is_workflow: bool
    metadata: WorkflowMetadata | None


class WorkflowManager(EngineScoped):
    WORKFLOW_METADATA_HEADER: ClassVar[str] = WORKFLOW_METADATA_HEADER
    MAX_MINOR_VERSION_DEVIATION: ClassVar[int] = (
        100  # TODO: https://github.com/griptape-ai/griptape-nodes-engine/issues/1219 <- make the versioning enforcement softer after we get a release going
    )

    WorkflowStatus = WorkflowStatus
    WorkflowDependencyStatus = WorkflowDependencyStatus
    WorkflowDependencyInfo = WorkflowDependencyInfo

    @dataclass
    class WorkflowInfo:
        """Information about a workflow that was attempted to be loaded."""

        status: WorkflowStatus
        workflow_path: str
        workflow_name: str | None = None
        workflow_dependencies: list[WorkflowDependencyInfo] = field(default_factory=list)
        problems: list[WorkflowProblem] = field(default_factory=list)

    _workflow_file_path_to_info: dict[str, WorkflowInfo]
    # FlowManager reads the top of this stack to tag each new flow with the workflow being imported.
    # A ContextVar keeps concurrent imports apart (Workflow nodes in PARALLEL mode run as separate
    # tasks), and it lives on the instance so each engine has its own. A balanced set/reset removes
    # the entry from the Context that set it.
    _referenced_workflow_stack: contextvars.ContextVar[tuple[str, ...]]

    # Track how many contexts we have that intend to squelch (set to False) altered_workflow_state event values.
    class WorkflowSquelchContext:
        """Context manager to squelch workflow altered events."""

        def __init__(self, manager: WorkflowManager):
            self.manager = manager
            self._token: Token[int] | None = None

        def __enter__(self) -> None:
            self._token = _squelch_workflow_altered_depth.set(_squelch_workflow_altered_depth.get() + 1)

        def __exit__(
            self,
            exc_type: type[BaseException] | None,
            exc_value: BaseException | None,
            exc_traceback: TracebackType | None,
        ) -> None:
            if self._token is not None:
                _squelch_workflow_altered_depth.reset(self._token)

    def __init__(self, event_manager: EventManager, *, engine: Engine | None = None) -> None:
        super().__init__(engine)
        self._workflow_file_path_to_info = {}
        self._referenced_workflow_stack = contextvars.ContextVar("referenced_workflow_stack", default=())
        # Initialize as set: before refresh_workflow_registry has run, the registry
        # is simply empty. Handlers invoked during library load (e.g. from a node
        # __init__ that issues a workflow query) should return an empty result
        # rather than block on an event that's waiting on the same call stack to
        # unwind. refresh_workflow_registry clears this while it mutates the registry.
        self._workflows_loading_complete = asyncio.Event()
        self._workflows_loading_complete.set()

        self.codegen = WorkflowCodeGenerator(engine)
        self.variable_substitution = VariableSubstitution(event_manager, engine=engine)
        self.runner = WorkflowRunner(event_manager, engine=engine)
        self.saver = WorkflowSaver(event_manager, engine=engine)
        self.branching = WorkflowBranching(event_manager, engine=engine)
        self.file_operations = WorkflowFileOperations(event_manager, engine=engine)
        self.catalog = WorkflowCatalog(event_manager, engine=engine)
        self.publishing = WorkflowPublishing(event_manager, engine=engine)
        self.referenced_import = ReferencedWorkflowImport(event_manager, engine=engine)
        event_manager.register_request_handlers(self)

    def has_current_referenced_workflow(self) -> bool:
        """Check if there is currently a referenced workflow context active."""
        return len(self._referenced_workflow_stack.get()) > 0

    def get_current_referenced_workflow(self) -> str:
        """Get the current workflow source path from the context stack.

        Raises:
            IndexError: If no referenced workflow context is active.
        """
        return self._referenced_workflow_stack.get()[-1]

    async def refresh_workflow_registry(self, workflows_to_register: list[str] | None = None) -> None:
        """Rescan for workflow files and bring the registry up to date, in place.

        A file found again keeps its entry and its id, and takes its freshly read metadata. Saved
        entries the scan did not find (files deleted, moved, or made unreadable outside the
        engine, and an unloaded library's workflows) are removed once the scan has finished.
        If the scan raises, nothing is removed. Unsaved workflows stay, and so do entries whose path
        changed while the scan ran (registered, saved for the first time, or moved), since the scan
        listed the files before that. Each refresh tracks only what its own scan found, so
        overlapping refreshes share no state.
        """
        registry = self.engine.workflow_registry
        # Names are derived workspace-relative, so after a workspace change (e.g. a project
        # switch) a name kept from before would be wrong.
        registry.reindex_workflows()
        paths_before_scan = {
            workflow_id: registry.get(workflow_id).absolute_path for workflow_id in registry.workflow_ids()
        }
        found_workflow_ids: set[str] = set()

        # Discover workflows from libraries, config, and workspace.
        self._workflows_loading_complete.clear()

        try:
            default_workflow_section = "app_events.on_app_initialization_complete.workflows_to_register"
            config_mgr = self.engine.config_manager

            if workflows_to_register is None:
                # Library-declared workflows go first, then the workflows behind library workflow
                # nodes, which keep the metadata the first ones read for a file both list.
                library_workflow_files = await self.engine.library_manager.collect_library_workflow_files()
                library_result = await self._process_workflows_for_registration(library_workflow_files)
                found_workflow_ids.update(library_result.workflow_ids)
                found_workflow_ids.update(
                    self.engine.library_manager.register_library_workflow_node_workflows(
                        found_workflow_ids=found_workflow_ids
                    )
                )

                workflows_to_register = []

                # Add from config
                config_workflows = config_mgr.get_config_value(default_workflow_section, default=[])
                workflows_to_register.extend(config_workflows)

                # Add from workspace (avoiding duplicates)
                workspace_path = config_mgr.workspace_path
                workflows_to_register.extend([str(workspace_path)])

            # Register all discovered workflows at once if any were found
            scan_result = await self._process_workflows_for_registration(workflows_to_register)
            found_workflow_ids.update(scan_result.workflow_ids)

            changed_during_scan = {
                workflow_id
                for workflow_id in registry.workflow_ids()
                if registry.get(workflow_id).absolute_path != paths_before_scan.get(workflow_id)
            }
            registry.remove_saved_workflows_except(found_workflow_ids | changed_during_scan)

            # Now remove any workflows that were missing files.
            paths_to_remove = set()
            for workflow_path, workflow_info in self._workflow_file_path_to_info.items():
                if workflow_info.status == WorkflowManager.WorkflowStatus.MISSING:
                    # Remove this file path from the config.
                    paths_to_remove.add(workflow_path.lower())

            if paths_to_remove:
                workflows_to_register = config_mgr.get_config_value(default_workflow_section)
                if workflows_to_register:
                    workflows_to_register = [
                        workflow for workflow in workflows_to_register if workflow.lower() not in paths_to_remove
                    ]
                    config_mgr.set_config_value(default_workflow_section, workflows_to_register)
        finally:
            self._workflows_loading_complete.set()

    def print_workflow_load_status(self, min_status: WorkflowStatus = WorkflowStatus.FLAWED) -> None:
        workflow_file_paths = self.get_workflows_attempted_to_load()
        workflow_infos = []
        for workflow_file_path in workflow_file_paths:
            workflow_info = self.get_workflow_info_for_attempted_load(workflow_file_path)
            workflow_infos.append(workflow_info)

        # Filter workflows to only show those at or worse than min_status
        all_statuses = list(self.WorkflowStatus)
        min_status_index = all_statuses.index(min_status)
        filtered_workflow_infos = [
            wf_info for wf_info in workflow_infos if all_statuses.index(wf_info.status) >= min_status_index
        ]

        # Sort workflows by severity (worst to best)
        filtered_workflow_infos.sort(key=lambda wf: all_statuses.index(wf.status), reverse=True)

        console = Console()

        # Check if the list is empty
        if not filtered_workflow_infos:
            empty_message = Text("No workflow information available", style="italic")
            panel = Panel(empty_message, title="Workflow Information", border_style="blue")
            console.print(panel)
            return

        # Add filter message if not showing all workflows
        if min_status != self.WorkflowStatus.GOOD:
            statuses_shown = all_statuses[min_status_index:]
            status_names = ", ".join(s.value for s in statuses_shown)
            filter_message = Text(
                f"Only displaying workflows with a fitness of {status_names}",
                style="italic yellow",
            )
            console.print(filter_message)
            console.print()

        # Create a table with three columns and row dividers
        table = Table(show_header=True, box=HEAVY_EDGE, show_lines=True, expand=True)
        table.add_column("Workflow", style="green", ratio=2)
        table.add_column("Problems", style="yellow", ratio=3)
        table.add_column("Dependencies", style="magenta", ratio=2)

        # Status emojis mapping
        status_emoji = {
            self.WorkflowStatus.GOOD: "[green]OK[/green]",
            self.WorkflowStatus.FLAWED: "[yellow]![/yellow]",
            self.WorkflowStatus.UNUSABLE: "[red]X[/red]",
            self.WorkflowStatus.MISSING: "[red]?[/red]",
        }

        # Status text mapping (colored)
        status_text = {
            self.WorkflowStatus.GOOD: "[green](GOOD)[/green]",
            self.WorkflowStatus.FLAWED: "[yellow](FLAWED)[/yellow]",
            self.WorkflowStatus.UNUSABLE: "[red](UNUSABLE)[/red]",
            self.WorkflowStatus.MISSING: "[red](MISSING)[/red]",
        }

        dependency_status_emoji = {
            self.WorkflowDependencyStatus.PERFECT: "[green]OK[/green]",
            self.WorkflowDependencyStatus.GOOD: "[green]GOOD[/green]",
            self.WorkflowDependencyStatus.CAUTION: "[yellow]CAUTION[/yellow]",
            self.WorkflowDependencyStatus.BAD: "[red]BAD[/red]",
            self.WorkflowDependencyStatus.MISSING: "[red]MISSING[/red]",
            self.WorkflowDependencyStatus.UNKNOWN: "[red]UNKNOWN[/red]",
        }

        # Add rows for each workflow info
        for wf_info in filtered_workflow_infos:
            # Workflow name column with emoji, name, colored status, and file path underneath
            emoji = status_emoji.get(wf_info.status, "ERR: Unknown/Unexpected Workflow Status")
            colored_status = status_text.get(wf_info.status, "(UNKNOWN)")
            name = wf_info.workflow_name or "*UNKNOWN*"
            file_path = wf_info.workflow_path
            workflow_name_with_path = Text.from_markup(
                f"{emoji} - {name} {colored_status}\n[cyan dim]{file_path}[/cyan dim]"
            )
            workflow_name_with_path.overflow = "fold"

            # Problems column - collate by type
            if not wf_info.problems:
                problems = "No problems detected."
            else:
                collated_strings = collate_problems_by_type(wf_info.problems)

                # Format for display
                if len(collated_strings) == 1:
                    problems = collated_strings[0]
                else:
                    problems = "\n".join([f"{j + 1}. {problem}" for j, problem in enumerate(collated_strings)])

            # Dependencies column
            if wf_info.status == self.WorkflowStatus.MISSING or (
                wf_info.status == self.WorkflowStatus.UNUSABLE and not wf_info.workflow_dependencies
            ):
                dependencies = "[red]?[/red] UNKNOWN"
            else:
                dependencies = (
                    "\n".join(
                        f"{dependency_status_emoji.get(dep.status, '?')} - {dep.library_name} ({dep.version_requested}): {dep.status.value}"
                        for dep in wf_info.workflow_dependencies
                    )
                    if wf_info.workflow_dependencies
                    else "No dependencies"
                )

            table.add_row(
                workflow_name_with_path,
                problems,
                dependencies,
            )

        # Wrap the table in a panel
        panel = Panel(table, title="Workflow Information", border_style="blue")
        console.print(panel)

    def get_workflows_attempted_to_load(self) -> list[str]:
        return list(self._workflow_file_path_to_info.keys())

    def get_workflow_info_for_attempted_load(self, workflow_file_path: str) -> WorkflowInfo:
        return self._workflow_file_path_to_info[workflow_file_path]

    def find_workflow_info_for_attempted_load(self, workflow_file_path: str) -> WorkflowInfo | None:
        return self._workflow_file_path_to_info.get(workflow_file_path)

    async def wait_for_workflows_loaded(self) -> None:
        """Wait until any registry refresh in progress has finished."""
        await self._workflows_loading_complete.wait()

    @contextmanager
    def referenced_workflow(self, workflow_name: str) -> Iterator[None]:
        """Track `workflow_name` as the referenced workflow being imported for the `with` block.

        Enter and exit must run in the same asyncio task, as a plain `with` inside one coroutine does,
        because `ContextVar.reset` rejects a token from another Context.
        """
        token = self._referenced_workflow_stack.set((*self._referenced_workflow_stack.get(), workflow_name))
        try:
            yield
        finally:
            self._referenced_workflow_stack.reset(token)

    def squelch_workflow_altered(self) -> WorkflowSquelchContext:
        """Suppress workflow-altered events for the duration of the `with` block."""
        return self.WorkflowSquelchContext(self)

    def render_workflow_file_content(
        self,
        *,
        serialized_flow_commands: SerializedFlowCommands,
        file_name: str,
        workflow: WorkflowRuntime | None,
        creation_date: datetime | None = None,
    ) -> str:
        """Render the workflow .py text for `serialized_flow_commands`, without writing or registering anything.

        `workflow` supplies the settings a save bakes into the file, such as variable
        substitution; None bakes in the defaults. The header carries only the name, the
        dates and the engine version, not a save's display name, description, image or
        workflow shape, so the text is not byte-identical to a saved file. No version
        stamps roll. The .py format is the engine's versioned, migration-supported
        container, so the text loads in later engines.

        Raises:
            TypeError: If the engine version cannot be determined.
            ValueError: If the metadata header cannot be generated.
        """
        if creation_date is None:
            creation_date = datetime.now(tz=UTC)
        workflow_metadata = self.codegen.generate_workflow_metadata_from_commands(
            serialized_flow_commands=serialized_flow_commands,
            file_name=file_name,
            creation_date=creation_date,
        )
        return self.codegen.generate_workflow_file_content(
            serialized_flow_commands=serialized_flow_commands,
            workflow_metadata=workflow_metadata,
            workflow=workflow,
        )

    def should_squelch_workflow_altered(self) -> bool:
        return _squelch_workflow_altered_depth.get() > 0

    def persist_external_workflow_registration(self, full_path: str) -> None:
        """Persist an out-of-workspace workflow path to global config so it survives restarts.

        Self-guarding: paths inside the workspace are discovered by directory scan and need
        no config entry, so this is a no-op for them.
        """
        config_manager = self.engine.config_manager
        try:
            canonicalize_for_identity(full_path).relative_to(canonicalize_for_identity(config_manager.workspace_path))
        except ValueError:
            existing_workflows = config_manager.get_config_value(WORKFLOWS_TO_REGISTER_KEY)
            if not existing_workflows:
                existing_workflows = []
            if full_path not in existing_workflows:
                existing_workflows.append(full_path)
            config_manager.set_config_value(WORKFLOWS_TO_REGISTER_KEY, existing_workflows)

    @handles(RegisterWorkflowRequest)
    def on_register_workflow_request(self, request: RegisterWorkflowRequest) -> ResultPayload:
        # The registry key is derived from the file path (minus extension), independent of the display name.
        registry_key = derive_registry_key(request.file_name)
        try:
            if isinstance(request.metadata, dict):
                request.metadata = WorkflowMetadata(**request.metadata)

            request.metadata.name = self._repair_path_shaped_display_name(
                display_name=request.metadata.name, registry_key=registry_key
            )

            workflow = self.engine.workflow_registry.register_file(request.file_name, request.metadata)
        except Exception as e:
            details = f"Failed to register workflow with name '{request.metadata.name}'. Error: {e}"
            return RegisterWorkflowResultFailure(result_details=details)
        return RegisterWorkflowResultSuccess(
            workflow_name=workflow.name,
            workflow_id=workflow.workflow_id,
            result_details=ResultDetails(
                message=f"Successfully registered workflow: {workflow.name}",
                level=logging.DEBUG,
            ),
        )

    def _repair_path_shaped_display_name(self, *, display_name: str, registry_key: str) -> str:
        """Repair a display name that an older branch/merge/reset wrote as a registry key.

        Those three sites used to write the path-derived registry key straight into ``metadata.name``,
        so a branch of "Shot 010 Comp" living under ``shots/sh010/`` loaded as
        "shots/sh010/comp_branch_1" everywhere the editor shows a workflow title. Files written by
        those versions are still on disk, and they carry the *current* schema version -- the bug was
        never a schema change -- so there is no version to gate on. We key on the damage itself.

        Exact equality with the registry key is the fingerprint: a title someone actually typed does
        not coincide with its own file path. Everything else is left alone, including a name that
        merely happens to contain a separator, which may well be deliberate.

        In-memory only. Rewriting headers during load would touch a pile of user files, churning
        mtimes and git diffs for a cosmetic label; the repaired name persists on its own the next
        time the workflow is saved for any other reason.
        """
        if display_name != registry_key:
            return display_name
        if "/" not in registry_key:
            # A workspace-root workflow whose title matches its file stem. Nothing path-shaped here,
            # and nothing the three sites broke -- they only read badly with directories in the key.
            return display_name

        repaired_name = PurePosixPath(registry_key).name
        logger.debug(
            "Workflow '%s' carries its registry key as its display name (written by a pre-fix branch, "
            "merge, or reset). Showing it as '%s'; the file keeps the old name until its next save.",
            registry_key,
            repaired_name,
        )
        return repaired_name

    @handles(ImportWorkflowRequest)
    async def on_import_workflow_request(self, request: ImportWorkflowRequest) -> ResultPayload:
        # First, attempt to load metadata from the file
        load_metadata_request = LoadWorkflowMetadata(file_name=request.file_path)
        load_metadata_result = await self.on_load_workflow_metadata_request(load_metadata_request)

        if not isinstance(load_metadata_result, LoadWorkflowMetadataResultSuccess):
            return ImportWorkflowResultFailure(result_details=load_metadata_result.result_details)

        # Check if the file is already registered. A file registered only because it was opened
        # is registered below, which lists it.
        existing = self.engine.workflow_registry.find_by_path(request.file_path)
        if existing is not None and existing.listed:
            return ImportWorkflowResultSuccess(
                workflow_name=existing.name,
                workflow_id=existing.workflow_id,
                result_details=f"Workflow '{existing.name}' already exists - no need to re-import.",
            )

        # Now register the workflow with the extracted metadata
        register_request = RegisterWorkflowRequest(metadata=load_metadata_result.metadata, file_name=request.file_path)
        register_result = self.on_register_workflow_request(register_request)

        if not isinstance(register_result, RegisterWorkflowResultSuccess):
            return ImportWorkflowResultFailure(result_details=register_result.result_details)

        # Persist external workflows to global config so they survive restarts and appear in all projects.
        # Workspace workflows are discovered by directory scan and don't need an explicit entry.
        full_path = self.engine.workflow_registry.get_complete_file_path(request.file_path)
        self.persist_external_workflow_registration(full_path)

        return ImportWorkflowResultSuccess(
            workflow_name=register_result.workflow_name,
            workflow_id=register_result.workflow_id,
            result_details=ResultDetails(
                message=f"Successfully imported workflow: {register_result.workflow_name}", level=logging.INFO
            ),
        )

    @handles(LoadWorkflowMetadata)
    async def on_load_workflow_metadata_request(self, request: LoadWorkflowMetadata) -> ResultPayload:
        """Load a workflow's metadata, reporting every way it can be flawed or unusable."""
        complete_file_path = self.engine.config_manager.workspace_path.joinpath(request.file_name)
        str_path = str(complete_file_path)

        # The editor can send LoadWorkflowMetadata before library registration finishes
        # (observed on Windows, engine cold start). Without this gate, the dependency
        # check below would race LibraryRegistry and return LibraryNotRegisteredProblem
        # for libraries that are milliseconds from being registered.
        await self.engine.library_manager._libraries_loading_complete.wait()
        # Let us go into the darkness.
        if not await anyio.Path(complete_file_path).is_file():
            self._workflow_file_path_to_info[str(str_path)] = WorkflowManager.WorkflowInfo(
                status=WorkflowManager.WorkflowStatus.MISSING,
                workflow_path=str_path,
                workflow_name=None,
                workflow_dependencies=[],
                problems=[WorkflowNotFoundProblem()],
            )
            details = f"Attempted to load workflow metadata for a file at '{complete_file_path}. Failed because no file could be found at that path."
            return LoadWorkflowMetadataResultFailure(result_details=details)

        # Find the metadata block.
        metadata_or_failure = self._read_workflow_metadata_for_request(complete_file_path, str_path)
        if isinstance(metadata_or_failure, LoadWorkflowMetadataResultFailure):
            return metadata_or_failure
        workflow_metadata = metadata_or_failure

        return await self._evaluate_workflow_metadata(str_path, workflow_metadata, registered_libraries=None)

    async def _evaluate_workflow_metadata(  # noqa: C901, PLR0912, PLR0915
        self,
        str_path: str,
        workflow_metadata: WorkflowMetadata,
        *,
        registered_libraries: list[str] | None,
    ) -> ResultPayload:
        """Validate a parsed workflow's dependencies and version compatibility, and record the result.

        Shared by the bus handler (`on_load_workflow_metadata_request`) and the bulk registration
        scan (`_process_single_workflow_file`), which already has the metadata and the registered-
        library list in hand and skips straight here.

        Args:
            str_path: The workflow file's path, as recorded in `_workflow_file_path_to_info`.
            workflow_metadata: The workflow's already-parsed metadata header.
            registered_libraries: Registered library names, or None to fetch them here.
        """
        # We have valid dependencies, etc.
        # TODO: validate schema versions, engine versions: https://github.com/griptape-ai/griptape-nodes-engine/issues/617
        problems = []
        had_critical_error = False

        # Confirm dates are correct.
        if workflow_metadata.creation_date is None:
            # Assign it to the epoch start and flag it as a warning.
            workflow_metadata.creation_date = EPOCH_START
            problems.append(MissingCreationDateProblem(default_date=str(EPOCH_START)))
        if workflow_metadata.last_modified_date is None:
            # Assign it to the epoch start and flag it as a warning.
            workflow_metadata.last_modified_date = EPOCH_START
            problems.append(MissingLastModifiedDateProblem(default_date=str(EPOCH_START)))

        if registered_libraries is None:
            list_libraries_result = await self.engine.ahandle_request(
                ListRegisteredLibrariesRequest(broadcast_result=False)
            )

            if not isinstance(list_libraries_result, ListRegisteredLibrariesResultSuccess):
                registered_libraries = []
            else:
                registered_libraries = list_libraries_result.libraries

        # A workflow's header names only the libraries its own nodes need. The libraries behind a
        # referenced sub-workflow live in that sub-workflow's header, so check them too -- otherwise
        # a sub-workflow that has since changed which libraries it needs leaves this check reporting
        # on the wrong set, and silent about a library the load is about to require.
        referenced_dependencies = self.collect_referenced_workflow_dependencies(workflow_metadata)
        problems.extend(referenced_dependencies.problems)

        libraries_to_check = list(workflow_metadata.node_libraries_referenced)
        directly_referenced_names = {lib.library_name for lib in libraries_to_check}
        libraries_to_check.extend(
            lib for lib in referenced_dependencies.libraries if lib.library_name not in directly_referenced_names
        )

        dependency_infos = []
        for node_library_referenced in libraries_to_check:
            library_name = node_library_referenced.library_name
            desired_version_str = node_library_referenced.library_version
            try:
                desired_version = semver.VersionInfo.parse(desired_version_str)
            except Exception:
                had_critical_error = True
                problems.append(
                    InvalidDependencyVersionStringProblem(library_name=library_name, version_string=desired_version_str)
                )
                dependency_infos.append(
                    WorkflowManager.WorkflowDependencyInfo(
                        library_name=library_name,
                        version_requested=desired_version_str,
                        version_present=None,
                        status=WorkflowManager.WorkflowDependencyStatus.UNKNOWN,
                    )
                )
                # SKIP IT.
                continue
            # See how our desired version compares against the actual library we (may) have.
            # Check if library is registered (silent check - no error logging)
            if library_name not in registered_libraries:
                # Library not registered. Recoverable, not critical: the workflow opens with
                # ErrorProxyNode placeholders standing in for that library's nodes, so calling it
                # UNUSABLE would contradict what the editor is about to show (issue #5505). The
                # version-mismatch and malformed-metadata problems below stay critical.
                problems.append(LibraryNotRegisteredProblem(library_name=library_name))
                dependency_infos.append(
                    WorkflowManager.WorkflowDependencyInfo(
                        library_name=library_name,
                        version_requested=desired_version_str,
                        version_present=None,
                        status=WorkflowManager.WorkflowDependencyStatus.MISSING,
                    )
                )
                # SKIP IT.
                continue

            # Get library metadata (we know library is registered, so no error logging)
            library_metadata_request = GetLibraryMetadataRequest(library=library_name)
            library_metadata_result = self.engine.library_manager.catalog.get_library_metadata_request(
                library_metadata_request
            )

            if not isinstance(library_metadata_result, GetLibraryMetadataResultSuccess):
                # Should not happen since we verified library is registered, but handle gracefully.
                # Recoverable for the same reason as the unregistered case above: the library IS
                # in the registry, so its nodes still construct -- only its version is unknown.
                problems.append(LibraryNotRegisteredProblem(library_name=library_name))
                dependency_infos.append(
                    WorkflowManager.WorkflowDependencyInfo(
                        library_name=library_name,
                        version_requested=desired_version_str,
                        version_present=None,
                        status=WorkflowManager.WorkflowDependencyStatus.MISSING,
                    )
                )
                # SKIP IT.
                continue

            # Attempt to parse out the version string.
            library_metadata = library_metadata_result.metadata
            library_version_str = library_metadata.library_version
            try:
                library_version = semver.VersionInfo.parse(library_version_str)
            except Exception:
                had_critical_error = True
                problems.append(
                    InvalidLibraryVersionStringProblem(library_name=library_name, version_string=library_version_str)
                )
                dependency_infos.append(
                    WorkflowManager.WorkflowDependencyInfo(
                        library_name=library_name,
                        version_requested=desired_version_str,
                        version_present=None,
                        status=WorkflowManager.WorkflowDependencyStatus.UNKNOWN,
                    )
                )
                # SKIP IT.
                continue
            # How does it compare?
            major_matches = library_version.major == desired_version.major
            minor_matches = library_version.minor == desired_version.minor
            patch_matches = library_version.patch == desired_version.patch
            if major_matches and minor_matches and patch_matches:
                status = WorkflowManager.WorkflowDependencyStatus.PERFECT
            elif major_matches and minor_matches:
                status = WorkflowManager.WorkflowDependencyStatus.GOOD
            elif major_matches:
                # Let's see if the dependency is ahead and within our tolerance.
                delta = library_version.minor - desired_version.minor
                if delta < 0:
                    problems.append(
                        LibraryVersionBelowRequiredProblem(
                            library_name=library_name,
                            current_version=str(library_version),
                            required_version=str(desired_version),
                        )
                    )
                    status = WorkflowManager.WorkflowDependencyStatus.BAD
                    had_critical_error = True
                elif delta > WorkflowManager.MAX_MINOR_VERSION_DEVIATION:
                    problems.append(
                        LibraryVersionLargeDifferenceProblem(
                            library_name=library_name,
                            workflow_version=str(desired_version),
                            current_version=str(library_version),
                        )
                    )
                    status = WorkflowManager.WorkflowDependencyStatus.BAD
                    had_critical_error = True
                else:
                    problems.append(
                        LibraryVersionMinorDifferenceProblem(
                            library_name=library_name,
                            workflow_version=str(desired_version),
                            current_version=str(library_version),
                        )
                    )
                    status = WorkflowManager.WorkflowDependencyStatus.CAUTION
            else:
                problems.append(
                    LibraryVersionMajorMismatchProblem(
                        library_name=library_name,
                        workflow_version=str(desired_version),
                        current_version=str(library_version),
                    )
                )
                status = WorkflowManager.WorkflowDependencyStatus.BAD
                had_critical_error = True

            # Append the latest info for this dependency.
            dependency_infos.append(
                WorkflowManager.WorkflowDependencyInfo(
                    library_name=library_name,
                    version_requested=str(desired_version),
                    version_present=str(library_version),
                    status=status,
                )
            )

        # Check for workflow version-based compatibility issues and add to problems
        workflow_version_issues = await self.engine.version_compatibility_manager.check_workflow_version_compatibility(
            workflow_metadata, registered_libraries=registered_libraries
        )
        for issue in workflow_version_issues:
            problems.append(issue.problem)
            if issue.severity == WorkflowManager.WorkflowStatus.UNUSABLE:
                had_critical_error = True

        # OK, we have all of our dependencies together. Let's look at the overall scenario.
        if had_critical_error:
            overall_status = WorkflowManager.WorkflowStatus.UNUSABLE
        elif problems:
            overall_status = WorkflowManager.WorkflowStatus.FLAWED
        else:
            overall_status = WorkflowManager.WorkflowStatus.GOOD

        self._workflow_file_path_to_info[str(str_path)] = WorkflowManager.WorkflowInfo(
            status=overall_status,
            workflow_path=str_path,
            workflow_name=workflow_metadata.name,
            workflow_dependencies=dependency_infos,
            problems=problems,
        )
        return LoadWorkflowMetadataResultSuccess(
            metadata=workflow_metadata, result_details="Workflow metadata loaded successfully."
        )

    def _read_workflow_metadata_for_request(
        self, workflow_file_path: Path, workflow_path: str
    ) -> WorkflowMetadata | LoadWorkflowMetadataResultFailure:
        """Read a workflow's metadata header, turning each way it can fail into a reportable problem.

        The parsing itself lives in `read_workflow_metadata` so the library loader and this handler
        read headers the same way. What this adds is the editor's per-stage reporting: each failure
        becomes the specific problem the workflow-load report displays for it.
        """
        try:
            return read_workflow_metadata(workflow_file_path)
        except WorkflowMetadataFileError as err:
            return self._record_workflow_metadata_failure(
                workflow_path,
                status=WorkflowManager.WorkflowStatus.MISSING,
                problem=WorkflowNotFoundProblem(),
                error=err,
            )
        except WorkflowMetadataSectionCountError as err:
            return self._record_workflow_metadata_failure(
                workflow_path,
                status=WorkflowManager.WorkflowStatus.UNUSABLE,
                problem=InvalidMetadataSectionCountProblem(section_name=err.section_name, count=err.count),
                error=err,
            )
        except WorkflowMetadataTomlError as err:
            return self._record_workflow_metadata_failure(
                workflow_path,
                status=WorkflowManager.WorkflowStatus.UNUSABLE,
                problem=InvalidTomlFormatProblem(error_message=err.error_message),
                error=err,
            )
        except WorkflowMetadataMissingTableError as err:
            return self._record_workflow_metadata_failure(
                workflow_path,
                status=WorkflowManager.WorkflowStatus.UNUSABLE,
                problem=MissingTomlSectionProblem(section_path=err.section_path),
                error=err,
            )
        except WorkflowMetadataSchemaError as err:
            return self._record_workflow_metadata_failure(
                workflow_path,
                status=WorkflowManager.WorkflowStatus.UNUSABLE,
                problem=InvalidMetadataSchemaProblem(section_path=err.section_path, error_message=err.error_message),
                error=err,
            )

    def _record_workflow_metadata_failure(
        self,
        workflow_path: str,
        *,
        status: WorkflowManager.WorkflowStatus,
        problem: WorkflowProblem,
        error: WorkflowMetadataError,
    ) -> LoadWorkflowMetadataResultFailure:
        """Record why a workflow's metadata header could not be read, and fail the request."""
        self._workflow_file_path_to_info[workflow_path] = WorkflowManager.WorkflowInfo(
            status=status,
            workflow_path=workflow_path,
            workflow_name=None,
            workflow_dependencies=[],
            problems=[problem],
        )
        return LoadWorkflowMetadataResultFailure(result_details=str(error))

    async def register_workflows_from_config(self, config_section: str) -> None:
        workflows_to_register = self.engine.config_manager.get_config_value(config_section)
        if workflows_to_register:
            await self.register_list_of_workflows(workflows_to_register)

    async def register_list_of_workflows(self, workflows_to_register: list[str]) -> None:
        await self._process_workflows_for_registration(workflows_to_register)

    def refresh_workflow_file(self, file_path: str, metadata: WorkflowMetadata) -> Workflow:
        """Register a workflow file a scan or a publish found, or refresh the entry it already has.

        Repairs the display name the way `RegisterWorkflowRequest` does, then hands the file to
        the registry's `refresh_file`, which keeps an existing entry and its id.

        Raises:
            ValueError: The file is not on disk.
            WorkflowPathTakenError: The file is new, and another entry holds the name derived from it.
        """
        metadata.name = self._repair_path_shaped_display_name(
            display_name=metadata.name, registry_key=derive_registry_key(file_path)
        )
        return self.engine.workflow_registry.refresh_file(file_path, metadata)

    async def run_workflow(self, relative_file_path: str, workflow: WorkflowRuntime | None) -> WorkflowExecutionResult:
        """Run the workflow file at `relative_file_path`. See `WorkflowRunner.run_workflow`.

        Builds into `workflow`, else opens the file as one. Node libraries that call it must pass `workflow`
        (None to open the file as a new one).
        """
        return await self.runner.run_workflow(relative_file_path, workflow)

    def collect_referenced_workflow_dependencies(
        self, workflow_metadata: WorkflowMetadata
    ) -> ReferencedWorkflowDependencies:
        """Libraries declared by the workflows `workflow_metadata` references. See `referenced_dependencies`."""
        return collect_referenced_workflow_dependencies(self.engine.workflow_registry, workflow_metadata)

    def extract_workflow_shape(self, workflow_name: str, flow_name: str | None = None) -> dict[str, Any]:
        """Extracts the input and output shape of the workflow the caller is bound to. See `shape.extract_workflow_shape`.

        Edge method for code not handed a workflow (node library publishers); engine code calls
        `extract_workflow_shape_in`.

        Raises:
            KeyError: The caller is bound to no workflow and `flow_name` names a flow, or no flow has that name.
            ValueError: The caller is bound to no workflow and no flow is named, or the flow has no Start or End node.
        """
        workflow = self.engine.current_workflow_or_none()
        if workflow is None and flow_name is not None:
            details = f"Flow with name {flow_name} doesn't exist"
            raise KeyError(details)
        if workflow is None:
            details = f"Workflow '{workflow_name}' does not have a top-level flow."
            raise ValueError(details)
        return self.extract_workflow_shape_in(workflow, workflow_name, flow_name)

    def extract_workflow_shape_in(
        self, workflow: WorkflowRuntime, workflow_name: str, flow_name: str | None = None
    ) -> dict[str, Any]:
        """Extracts the input and output shape of `workflow`. See `shape.extract_workflow_shape`."""
        return extract_workflow_shape(self.engine.flow_manager, workflow, workflow_name, flow_name)

    @handles(GetWorkflowShapeRequest)
    def on_get_workflow_shape_request(
        self, request: GetWorkflowShapeRequest, workflow: WorkflowRuntime
    ) -> ResultPayload:
        """Read the shape of `workflow`'s flow the request names. Its workflow names only label messages."""
        workflow_name = request.workflow_name
        if request.workflow_id is not None:
            try:
                workflow_name = self.engine.workflow_registry.resolve_address(
                    workflow_id=request.workflow_id,
                    workflow_name=request.workflow_name,
                    action="read the inputs and outputs of",
                ).name
            except WorkflowAddressError as err:
                return GetWorkflowShapeResultFailure(result_details=str(err))
        if workflow_name is None:
            details = "Attempted to read the inputs and outputs of a workflow. Failed because the request names no workflow. Pass workflow_id."
            return GetWorkflowShapeResultFailure(result_details=details)

        try:
            shape = self.extract_workflow_shape_in(workflow, workflow_name, flow_name=request.flow_name)
        except (ValueError, KeyError) as err:
            details = (
                f"Attempted to read the inputs and outputs of workflow '{workflow_name}'. Failed because: {err.args[0]}"
            )
            return GetWorkflowShapeResultFailure(result_details=details)

        return GetWorkflowShapeResultSuccess(
            workflow_shape=WorkflowShape(inputs=shape["input"], outputs=shape["output"]),
            result_details=f"Read the inputs and outputs of workflow '{workflow_name}'.",
        )

    def _walk_object_tree(
        self, obj: Any, process_class_fn: Callable[[type, Any], None], visited: set[int] | None = None
    ) -> None:
        """Kept for node libraries that call it. See `WorkflowCodeGenerator.walk_object_tree`."""
        self.codegen.walk_object_tree(obj, process_class_fn, visited)

    @handles(RefreshWorkflowRegistryRequest)
    async def on_refresh_workflow_registry_request(self, _request: RefreshWorkflowRegistryRequest) -> ResultPayload:
        try:
            await self.refresh_workflow_registry()
        except Exception as e:
            return RefreshWorkflowRegistryResultFailure(result_details=f"Failed to refresh workflow registry: {e!s}")
        return RefreshWorkflowRegistryResultSuccess(result_details="Workflow registry refreshed successfully.")

    @handles(RegisterWorkflowsFromConfigRequest)
    async def on_register_workflows_from_config_request(
        self, request: RegisterWorkflowsFromConfigRequest
    ) -> ResultPayload:
        """Register workflows from a configuration section."""
        try:
            workflows_to_register = self.engine.config_manager.get_config_value(request.config_section)
            if not workflows_to_register:
                details = f"No workflows found in configuration section '{request.config_section}'"
                return RegisterWorkflowsFromConfigResultSuccess(
                    succeeded_workflows=[], failed_workflows=[], result_details=details
                )

            # Process all workflows and track results
            registration_result = await self._process_workflows_for_registration(workflows_to_register)
            succeeded = registration_result.succeeded
            failed = registration_result.failed

        except Exception as e:
            details = f"Failed to register workflows from configuration section '{request.config_section}': {e!s}"
            return RegisterWorkflowsFromConfigResultFailure(result_details=details)
        else:
            return RegisterWorkflowsFromConfigResultSuccess(
                succeeded_workflows=succeeded,
                failed_workflows=failed,
                result_details=ResultDetails(
                    message=f"Successfully processed workflows: {len(succeeded)} succeeded, {len(failed)} failed.",
                    level=logging.INFO,
                ),
            )

    async def _process_workflows_for_registration(  # noqa: C901
        self, workflows_to_register: list[str]
    ) -> WorkflowRegistrationResult:
        """Process a list of workflow paths for registration.

        Returns:
            WorkflowRegistrationResult with succeeded and failed workflow names
        """
        succeeded = []
        failed = []
        workflow_ids = []

        # Build the set of registered-library roots (excluding sandbox) so their bundled
        # workflow files are skipped during the workspace scan. Library-declared workflows
        # (listed in griptape_nodes_library.json) are registered separately via
        # LibraryManager.collect_library_workflow_files before this scan runs. Sandbox
        # libraries are intentionally left scannable so in-development workflows appear.
        # Held as normalized string prefixes so each directory check is a single `startswith`. A
        # trailing separator keeps `lib2/` from matching `lib/`, and normcase keeps the match
        # case-insensitive on Windows.
        library_exclusion_prefixes: list[str] = []
        for library_info in self.engine.library_manager._library_file_path_to_info.values():
            if library_info.is_sandbox:
                continue
            root = os.path.normcase(str(Path(library_info.library_path).parent.resolve()))
            library_exclusion_prefixes.append(root if root.endswith(os.sep) else root + os.sep)
        library_exclusion_prefix_tuple = tuple(library_exclusion_prefixes)

        def is_library_directory(directory: Path) -> bool:
            if not library_exclusion_prefix_tuple:
                return False
            # Resolved, so a library reached through a symlink is still skipped.
            resolved_directory = os.path.normcase(str(directory.resolve()))
            return (resolved_directory + os.sep).startswith(library_exclusion_prefix_tuple)

        # First pass: collect all workflow files to determine total count
        all_workflow_files: set[Path] = set()
        # Files whose metadata already parsed cleanly in this pass, so pass 2 doesn't have
        # to re-read and re-parse them from disk. Files whose header is malformed are left
        # out here (even though they're still added to all_workflow_files) so pass 2's
        # existing per-failure-type error reporting runs unchanged for them.
        parsed_metadata_by_file: dict[Path, WorkflowMetadata] = {}

        def try_parse_workflow_metadata(workflow_file: Path) -> None:
            candidate = self._classify_workflow_candidate(workflow_file)
            if not candidate.is_workflow:
                return
            all_workflow_files.add(workflow_file)
            if candidate.metadata is not None:
                parsed_metadata_by_file[workflow_file] = candidate.metadata

        async def collect_workflow_files(path: Path) -> None:
            """Collect workflow files from a path."""
            apath = anyio.Path(path)
            if not await apath.exists():
                return
            if await apath.is_dir():
                # find_files_recursive skips hidden directories (.venv, .git) and
                # bounds recursion depth, so a deep or symlink-looped tree can't stall
                # the boot scan.
                for workflow_file in await find_files_recursive(
                    path,
                    "*.py",
                    max_depth=self.engine.config_manager.discovery_max_depth,
                    skip_directory=is_library_directory,
                ):
                    # Unsaved workflows are ephemeral; any file with this prefix is a
                    # leak from a pre-fix save and cannot be registered (the registry
                    # rejects unsaved keys paired with a file path).
                    if workflow_file.name.startswith(self.engine.workflow_registry.UNSAVED_KEY_PREFIX):
                        continue
                    try_parse_workflow_metadata(workflow_file)
            elif path.suffix == ".py":
                try_parse_workflow_metadata(path)

        # Collect all workflow files first
        for workflow_to_register in workflows_to_register:
            await collect_workflow_files(Path(workflow_to_register))

        # Track progress
        total_workflows = len(all_workflow_files)

        # The registered-library set can't change mid-scan, so fetch it once here instead of
        # once per file. Every caller reaches this scan after library loading has already
        # completed, so this wait doesn't block.
        await self.engine.library_manager._libraries_loading_complete.wait()
        list_libraries_result = await self.engine.ahandle_request(
            ListRegisteredLibrariesRequest(broadcast_result=False)
        )
        if isinstance(list_libraries_result, ListRegisteredLibrariesResultSuccess):
            registered_libraries = list_libraries_result.libraries
        else:
            # A failed fetch becomes [], so every workflow in the scan reports
            # LibraryNotRegisteredProblem for each library it references.
            registered_libraries = []

        # Second pass: process each workflow file with progress events
        for current_index, workflow_file in enumerate(all_workflow_files, start=1):
            workflow_name = str(workflow_file.name)

            self._emit_scan_progress(workflow_name, InitializationStatus.LOADING, current_index, total_workflows)

            # Process the workflow
            workflow = await self._process_single_workflow_file(
                workflow_file,
                pre_parsed_metadata=parsed_metadata_by_file.get(workflow_file),
                registered_libraries=registered_libraries,
            )
            if workflow is not None:
                succeeded.append(workflow.name)
                workflow_ids.append(workflow.workflow_id)
                self._emit_scan_progress(workflow_name, InitializationStatus.COMPLETE, current_index, total_workflows)
            else:
                failed.append(str(workflow_file))
                self._emit_scan_progress(
                    workflow_name,
                    InitializationStatus.FAILED,
                    current_index,
                    total_workflows,
                    error="Failed to process workflow file",
                )

        return WorkflowRegistrationResult(succeeded=succeeded, failed=failed, workflow_ids=workflow_ids)

    def _emit_scan_progress(
        self,
        item_name: str,
        status: InitializationStatus,
        current: int,
        total: int,
        *,
        error: str | None = None,
    ) -> None:
        # Failures and the final event are sent as they happen: clients list the failures and end
        # their loading state on the final event. The rest are coalesced to one per interval.
        is_final = current >= total and status != InitializationStatus.LOADING
        must_send = is_final or status == InitializationStatus.FAILED
        coalesce_key = None if must_send else _SCAN_PROGRESS_COALESCE_KEY
        self.engine.event_manager.put_event(
            AppEvent(
                payload=EngineInitializationProgress(
                    phase=InitializationPhase.WORKFLOWS,
                    item_name=item_name,
                    status=status,
                    current=current,
                    total=total,
                    error=error,
                )
            ),
            coalesce_key=coalesce_key,
        )

    async def _process_single_workflow_file(
        self,
        workflow_file: Path,
        *,
        pre_parsed_metadata: WorkflowMetadata | None = None,
        registered_libraries: list[str] | None = None,
    ) -> Workflow | None:
        """Process a single workflow file for registration.

        Returns:
            The entry the file is registered under, new or kept from before, or None if its
            metadata is invalid or it could not be registered.
        """
        # Parse metadata once and use it for both registration check and actual registration.
        # With cached metadata in hand, skip straight to evaluation instead of going through
        # the bus handler, which would re-gate on library loading and re-read the file.
        if pre_parsed_metadata is not None:
            complete_file_path = self.engine.config_manager.workspace_path.joinpath(str(workflow_file))
            load_metadata_result = await self._evaluate_workflow_metadata(
                str(complete_file_path), pre_parsed_metadata, registered_libraries=registered_libraries
            )
        else:
            load_metadata_request = LoadWorkflowMetadata(file_name=str(workflow_file))
            load_metadata_result = await self.on_load_workflow_metadata_request(load_metadata_request)

        if not isinstance(load_metadata_result, LoadWorkflowMetadataResultSuccess):
            logger.debug("Skipping workflow with invalid metadata: %s", workflow_file)
            return None

        # Convert to relative path if the workflow is under workspace_path before checking registry
        config_mgr = self.engine.config_manager
        workspace_path = config_mgr.workspace_path

        if workflow_file.is_relative_to(workspace_path):
            relative_path = workflow_file.relative_to(workspace_path)
            file_path_to_register = str(relative_path)
        else:
            file_path_to_register = str(workflow_file)

        # Hand the already-parsed metadata to the registry so the file's TOML header is read
        # once per workflow rather than twice. A file already registered keeps its entry.
        try:
            return self.refresh_workflow_file(file_path_to_register, load_metadata_result.metadata)
        except ValueError as err:
            logger.error("Error attempting to register workflow '%s': %s. SKIPPING IT.", file_path_to_register, err)
            return None

    def _classify_workflow_candidate(self, workflow_file: Path) -> WorkflowCandidate:
        """Decide whether a `.py` file is a workflow, keeping its metadata if it parsed.

        The registration scan's first pass calls this for every file it finds. Returning the
        parsed metadata is what lets the second pass register the workflow without reading
        and parsing the same file again.
        """
        try:
            metadata = read_workflow_metadata(workflow_file)
        except (WorkflowMetadataFileError, WorkflowMetadataSectionCountError) as err:
            # No metadata header (or more than one), or the file couldn't be read: not a
            # workflow, so it doesn't belong in the load report.
            logger.debug("Skipping non-workflow file %s: %s", workflow_file, err)
            return WorkflowCandidate(is_workflow=False, metadata=None)
        except (
            WorkflowMetadataTomlError,
            WorkflowMetadataMissingTableError,
            WorkflowMetadataSchemaError,
        ):
            # One header, but it doesn't parse: a real workflow that needs reporting. The
            # second pass re-reads it to produce the problem specific to this failure.
            return WorkflowCandidate(is_workflow=True, metadata=None)
        except Exception as e:
            logger.debug("Skipping workflow file %s due to error: %s", workflow_file, e)
            return WorkflowCandidate(is_workflow=False, metadata=None)

        return WorkflowCandidate(is_workflow=True, metadata=metadata)
