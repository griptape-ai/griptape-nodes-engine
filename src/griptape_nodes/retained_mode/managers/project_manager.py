"""ProjectManager - Manages project templates and file save situations."""

from __future__ import annotations

import json
import logging
import os
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import anyio
from pydantic import ValidationError

from griptape_nodes.common.macro_parser import (
    SEQUENCE_VARIABLE_NAME,
    MacroMatchFailure,
    MacroMatchFailureReason,
    MacroResolutionError,
    MacroResolutionFailureReason,
    MacroVariables,
    ParsedMacro,
    ParsedStaticValue,
    ParsedVariable,
    SequenceFormat,
)
from griptape_nodes.common.macro_parser.resolution import partial_resolve
from griptape_nodes.common.project_templates import (
    DEFAULT_PROJECT_TEMPLATE,
    DirectoryDefinition,
    PerPlatformProjectPath,
    ProjectOverlayData,
    ProjectTemplate,
    ProjectValidationInfo,
    ProjectValidationProblemSeverity,
    ProjectValidationStatus,
    ProjectVariableDef,
    ResolvedProjectPath,
    SituationTemplate,
    active_platform,
    default_template_for_version,
    load_partial_project_template,
    resolve_project_path_field,
    schema_major_or_none,
    select_project_path,
)
from griptape_nodes.common.project_templates.situation import BuiltInSituation
from griptape_nodes.common.workflow_context_handoff import WorkflowContextSnapshot
from griptape_nodes.files.derivation import DERIVATION_RULES, apply_derivation_rules
from griptape_nodes.files.file import File, FileWriteError
from griptape_nodes.files.media_variables import MEDIA_VARIABLE_DESCRIPTIONS
from griptape_nodes.files.path_utils import (
    canonicalize_for_identity,
    canonicalize_for_identity_preserving_symlinks,
    resolve_file_path,
    resolve_path_safely,
)
from griptape_nodes.retained_mode.engine import EngineScoped
from griptape_nodes.retained_mode.events.app_events import (
    AppInitializationComplete,
    CurrentProjectChanged,
    WorkflowRunState,
)
from griptape_nodes.retained_mode.events.base_events import AppEvent
from griptape_nodes.retained_mode.events.library_events import (
    ReloadAllLibrariesRequest,
    ReloadAllLibrariesResultFailure,
)
from griptape_nodes.retained_mode.events.object_events import ClearAllObjectStateRequest
from griptape_nodes.retained_mode.events.os_events import ReadFileRequest, ReadFileResultSuccess
from griptape_nodes.retained_mode.events.project_events import (
    ActivateWorkspaceProjectRequest,
    ActivateWorkspaceProjectResultFailure,
    ActivateWorkspaceProjectResultSuccess,
    AttemptMapAbsolutePathToProjectRequest,
    AttemptMapAbsolutePathToProjectResultFailure,
    AttemptMapAbsolutePathToProjectResultSuccess,
    AttemptMatchPathAgainstMacroRequest,
    AttemptMatchPathAgainstMacroResultFailure,
    AttemptMatchPathAgainstMacroResultSuccess,
    ExportProjectRequest,
    ExportProjectResultFailure,
    ExportProjectResultSuccess,
    GetAllSituationsForProjectRequest,
    GetAllSituationsForProjectResultFailure,
    GetAllSituationsForProjectResultSuccess,
    GetCurrentProjectRequest,
    GetCurrentProjectResultFailure,
    GetCurrentProjectResultSuccess,
    GetPathForMacroRequest,
    GetPathForMacroResultFailure,
    GetPathForMacroResultSuccess,
    GetProjectTemplateRequest,
    GetProjectTemplateResultFailure,
    GetProjectTemplateResultSuccess,
    GetSituationRequest,
    GetSituationResultFailure,
    GetSituationResultSuccess,
    GetStateForMacroRequest,
    GetStateForMacroResultFailure,
    GetStateForMacroResultSuccess,
    ImportProjectRequest,
    ImportProjectResultFailure,
    ImportProjectResultSuccess,
    ListMediaVariablesRequest,
    ListMediaVariablesResultSuccess,
    ListProjectTemplatesRequest,
    ListProjectTemplatesResultSuccess,
    LoadProjectTemplateRequest,
    LoadProjectTemplateResultFailure,
    LoadProjectTemplateResultSuccess,
    MacroPath,
    MediaVariableInfo,
    PathResolutionFailureReason,
    PreviewImportProjectRequest,
    PreviewImportProjectResultFailure,
    PreviewImportProjectResultSuccess,
    ProjectTemplateInfo,
    RefreshProjectTemplatesRequest,
    RefreshProjectTemplatesResultSuccess,
    ResolveProjectWorkspaceRequest,
    ResolveProjectWorkspaceResultSuccess,
    SaveProjectTemplateRequest,
    SaveProjectTemplateResultFailure,
    SaveProjectTemplateResultSuccess,
    SetCurrentProjectRequest,
    SetCurrentProjectResultFailure,
    SetCurrentProjectResultSuccess,
    UnregisterProjectTemplateRequest,
    UnregisterProjectTemplateResultFailure,
    UnregisterProjectTemplateResultSuccess,
    UnresolvedSequenceSlotBehavior,
    UpgradeProjectSchemaRequest,
    UpgradeProjectSchemaResultFailure,
    UpgradeProjectSchemaResultSuccess,
    ValidateProjectTemplateRequest,
    ValidateProjectTemplateResultSuccess,
)
from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
    AuthorizationCheckpoint,
    CheckpointAction,
    CheckpointAttribute,
    CheckpointSubjectType,
)
from griptape_nodes.retained_mode.managers.settings import (
    LIBRARIES_DIRECTORY_KEY,
    LIBRARIES_TO_DOWNLOAD_KEY,
    LIBRARIES_TO_REGISTER_KEY,
    PROJECTS_TO_REGISTER_KEY,
    REQUIRES_ENGINE_KEY,
)
from griptape_nodes.retained_mode.publishing.project_packager import (
    extract_archive,
    is_manifest_schema_compatible,
    package_project_to_zip,
    read_manifest,
    rename_project_template,
)
from griptape_nodes.retained_mode.request_handlers import handles
from griptape_nodes.retained_mode.variable_types import FlowVariable, VariableLayer, VariablePermission
from griptape_nodes.utils.dict_utils import get_dot_value
from griptape_nodes.utils.file_utils import find_files_recursive
from griptape_nodes.utils.version_utils import engine_version, engine_version_failure_detail

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from griptape_nodes.common.macro_parser.segments import ParsedSegment
    from griptape_nodes.common.project_templates.directory import PerPlatformPathMacro
    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.events.base_events import ResultPayload
    from griptape_nodes.retained_mode.managers.config_manager import ConfigManager
    from griptape_nodes.retained_mode.managers.event_manager import EventManager
    from griptape_nodes.retained_mode.managers.secrets_manager import SecretsManager
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

logger = logging.getLogger("griptape_nodes")

# Type alias for project identifiers.
#
# A ProjectID is an opaque, unique-per-engine identifier. The UI sets a GUID by
# default, but a user may set any unique string. Consumers must NOT parse or
# construct it (e.g. by canonicalizing it as a path): it is matched verbatim
# against the registry. Legacy projects that predate the explicit `id` field use
# the canonicalized project file path string as their id (the legacy bridge), so
# the id-space is mixed (GUID/custom ids, legacy path-string ids, and the
# synthetic SYSTEM_DEFAULTS_KEY). The on-disk file path is a separate locator.
# ProjectID lives in project_events (payloads annotate with it and pydantic needs the name
# resolvable at runtime); re-exported here because this module is where most callers look.
from griptape_nodes.retained_mode.events.project_events import ProjectID  # noqa: E402

# Synthetic identifier for the system default project template
SYSTEM_DEFAULTS_KEY: ProjectID = "<system-defaults>"

# Filename for workspace-level project template overrides
WORKSPACE_PROJECT_FILE = "griptape-nodes-project.yml"

# Builtin variable name constants
BUILTIN_PROJECT_DIR = "project_dir"
BUILTIN_PROJECT_NAME = "project_name"
BUILTIN_WORKSPACE_DIR = "workspace_dir"
BUILTIN_WORKFLOW_NAME = "workflow_name"
BUILTIN_WORKFLOW_DIR = "workflow_dir"
BUILTIN_STATIC_FILES_DIR = "static_files_dir"

# Stands in for the filename when resolving `save_workflow` purely to learn its folder. Never
# reaches disk: only the parent of the resolved path is read. Carries no path separator, so it
# cannot add a level the real filename would not have.
_SAVE_DIR_PROBE_STEM = "workflow"
_SAVE_DIR_PROBE_EXTENSION = "py"


@dataclass(frozen=True)
class BuiltinVariableInfo:
    """Metadata about a builtin variable.

    Attributes:
        name: The variable name (e.g., "project_dir")
        is_directory: Whether this variable represents a directory path
    """

    name: str
    is_directory: bool


# Builtin variable definitions with metadata
_BUILTIN_VARIABLE_DEFINITIONS = [
    BuiltinVariableInfo(name=BUILTIN_PROJECT_DIR, is_directory=True),
    BuiltinVariableInfo(name=BUILTIN_PROJECT_NAME, is_directory=False),
    BuiltinVariableInfo(name=BUILTIN_WORKSPACE_DIR, is_directory=True),
    BuiltinVariableInfo(name=BUILTIN_WORKFLOW_NAME, is_directory=False),
    BuiltinVariableInfo(name=BUILTIN_WORKFLOW_DIR, is_directory=True),
    BuiltinVariableInfo(name=BUILTIN_STATIC_FILES_DIR, is_directory=False),
]

# Map of variable name to metadata
_BUILTIN_VARIABLE_INFO: dict[str, BuiltinVariableInfo] = {var.name: var for var in _BUILTIN_VARIABLE_DEFINITIONS}

# Builtin variables available in all macros (read-only)
BUILTIN_VARIABLES = frozenset(var.name for var in _BUILTIN_VARIABLE_DEFINITIONS)

# Variable names produced by derivation rules. These are only computed in the
# situation-macro path (on_get_path_for_macro_request runs apply_derivation_rules
# before resolution); the directory/env resolver below never runs derivation, so a
# derived token there can only ever be unresolved. Used to raise an explanatory
# error instead of a bare MISSING_REQUIRED_VARIABLES.
DERIVED_VARIABLE_NAMES = frozenset(rule.name for rule in DERIVATION_RULES)


class MacroNeedsWorkflowError(RuntimeError):
    """A macro uses `{workflow_dir}` or `{workflow_name}`, and the request has no workflow to answer it."""

    def __init__(self, builtin_name: str) -> None:
        self.builtin_name = builtin_name
        super().__init__(f"it uses {{{builtin_name}}} and the request has no workflow")


def _project_selection_failure(project_id: str | None) -> str:
    """Explain why project_info_for_request returned None, in request terms.

    ``None`` failed means the *current* project isn't usable; an explicit id failed
    means that id isn't loaded. Callers embed this in their Failure result_details.
    """
    if project_id is None:
        return "no current project is set or its template is not loaded"
    return f"project '{project_id}' is not loaded"


def _substitutable_stored_values(stored_values: dict[str, Any]) -> dict[str, str | int]:
    """Filter stored project variables to values that can fill a {VAR} token (str/int, not bool).

    Shared by macro path resolution and state analysis so both agree on which stored
    entries count as satisfiable.
    """
    return {
        name: value
        for name, value in stored_values.items()
        if isinstance(value, (str, int)) and not isinstance(value, bool)
    }


@dataclass
class ProjectVariableResolver:
    """Recursive resolver for project directory path_macros and environment values.

    Both directories and env vars may contain macros that reference builtins, other
    directories, other env vars, or shell env vars. Resolution walks those references
    transitively, caches results per name, and detects cycles. References that hit
    none of the known sources and are absent from shell env are left unresolved so
    the underlying ParsedMacro.resolve raises MISSING_REQUIRED_VARIABLES.

    Construct via `ProjectManager._build_variable_resolver`. Cycle detection and caches
    are instance-scoped so resolvers are single-use per call site.
    """

    template: ProjectTemplate
    get_builtin: Callable[[str], str]
    secrets_manager: SecretsManager
    builtins_cache: dict[str, str] = field(default_factory=dict)
    env_resolved: dict[str, str] = field(default_factory=dict)
    directories_resolved: dict[str, str] = field(default_factory=dict)
    in_progress: set[str] = field(default_factory=set)

    def resolve_computed_variable(self, name: str) -> FlowVariable:
        """Resolve a builtin or template directory to a READ_ONLY snapshot FlowVariable.

        Raises ValueError when the name isn't a computed name.
        """
        if name in BUILTIN_VARIABLES:
            value = self._get_builtin(name)
        elif name in self.template.directories:
            value = self.resolve_directory(name)
        else:
            msg = f"Unknown computed project variable '{name}'"
            raise ValueError(msg)
        return FlowVariable(
            name=name, owning_flow_name=None, type="str", value=value, permission=VariablePermission.READ_ONLY
        )

    def resolve_directory(self, name: str) -> str:
        if name in self.directories_resolved:
            return self.directories_resolved[name]
        path_macro = self.template.directories[name].path_macro
        selected = self._select_platform_macro(name, path_macro)
        resolved = self._resolve_macro_string("directory", name, selected)
        self.directories_resolved[name] = resolved
        return resolved

    @staticmethod
    def _select_platform_macro(name: str, path_macro: str | PerPlatformPathMacro) -> str:
        """Pick the platform-specific path macro string from a directory definition.

        For string-form `path_macro`, returns it unchanged. For the per-platform
        mapping form, picks the active platform's value, falling back to `default`.
        Raises MacroResolutionError if neither the active platform key nor `default`
        is set.
        """
        if isinstance(path_macro, str):
            return path_macro
        selected = path_macro.select()
        if selected is None:
            msg = (
                f"Directory '{name}' has no path_macro for the current platform and no 'default' fallback was provided"
            )
            raise MacroResolutionError(
                msg,
                failure_reason=MacroResolutionFailureReason.MISSING_REQUIRED_VARIABLES,
                variable_name=name,
            )
        return selected

    def resolve_env(self, name: str) -> str:
        if name in self.env_resolved:
            return self.env_resolved[name]
        resolved = self._resolve_macro_string("environment variable", name, self.template.environment[name])
        self.env_resolved[name] = resolved
        return resolved

    def _get_builtin(self, name: str) -> str:
        if name not in self.builtins_cache:
            self.builtins_cache[name] = self.get_builtin(name)
        return self.builtins_cache[name]

    def _resolve_macro_string(self, owner_kind: str, owner_name: str, raw_value: str) -> str:
        token = f"{owner_kind}:{owner_name}"
        if token in self.in_progress:
            cycle = " -> ".join([*sorted(self.in_progress), token])
            msg = f"Cycle detected while resolving {owner_kind} '{owner_name}': {cycle}"
            raise MacroResolutionError(
                msg,
                failure_reason=MacroResolutionFailureReason.MISSING_REQUIRED_VARIABLES,
                variable_name=owner_name,
            )
        self.in_progress.add(token)
        try:
            parsed = ParsedMacro(raw_value)
            bag: MacroVariables = {}
            for var_info in parsed.get_variables():
                ref = var_info.name
                if ref in BUILTIN_VARIABLES:
                    try:
                        bag[ref] = self._get_builtin(ref)
                    except (RuntimeError, NotImplementedError) as e:
                        # An optional reference (e.g. `{workflow_dir?:/}`) degrades cleanly:
                        # leave it out of the bag so parsed.resolve() drops it, mirroring the
                        # situation-macro path in on_get_path_for_macro_request. A required
                        # builtin that can't resolve is a genuine error.
                        if not var_info.is_required:
                            # Logged because the degraded result is a PLAUSIBLE path, not an
                            # obviously broken one: dropping `{workflow_dir}` from
                            # `{workflow_dir?:/}outputs` silently relocates writes and reads
                            # from the workflow's folder to the workspace root. Without this
                            # line the only symptom is media that resolves to a file which was
                            # never written there.
                            logger.warning(
                                "Optional builtin '%s' could not be resolved while resolving %s '%s'; "
                                "dropping it from the path (%s)",
                                ref,
                                owner_kind,
                                owner_name,
                                e,
                            )
                            continue
                        msg = (
                            f"Cannot resolve {owner_kind} '{owner_name}': "
                            f"builtin '{ref}' unavailable in current context ({e})"
                        )
                        raise MacroResolutionError(
                            msg,
                            failure_reason=MacroResolutionFailureReason.MISSING_REQUIRED_VARIABLES,
                            variable_name=ref,
                        ) from e
                elif ref in self.template.directories:
                    bag[ref] = self.resolve_directory(ref)
                elif ref in self.template.environment:
                    bag[ref] = self.resolve_env(ref)
                else:
                    shell_value = os.environ.get(ref)
                    if shell_value is not None:
                        bag[ref] = shell_value
                    elif ref in DERIVED_VARIABLE_NAMES and var_info.is_required:
                        # Derived variables are only computed in the situation-macro path
                        # (apply_derivation_rules runs there, not here). A required derived
                        # token in a directory/env macro can never resolve, so raise an
                        # explanatory error instead of a bare MISSING_REQUIRED_VARIABLES.
                        # The optional form (e.g. `{file_extension_directory?:/}`) is left
                        # unresolved and degrades cleanly via parsed.resolve().
                        msg = (
                            f"Cannot resolve {owner_kind} '{owner_name}': '{ref}' is a derived macro "
                            f"variable that is only available in situation macros (resolved per-file at "
                            f"write time), not in directory or environment path_macros. Move it to a "
                            f"situation's filename macro, e.g. `{{{ref}?:/}}`."
                        )
                        raise MacroResolutionError(
                            msg,
                            failure_reason=MacroResolutionFailureReason.MISSING_REQUIRED_VARIABLES,
                            variable_name=ref,
                        )
                    # else: leave unresolved; parsed.resolve() will raise MISSING_REQUIRED_VARIABLES
            resolved = parsed.resolve(bag, self.secrets_manager)
        finally:
            self.in_progress.discard(token)
        return resolved


@dataclass
class ProjectInfo:
    """Consolidated information about a loaded project.

    Stores all project-related data including template, validation,
    file paths, and cached parsed macros.
    """

    project_id: ProjectID
    project_file_path: Path | None  # None for system defaults or non-file sources
    project_base_dir: Path  # Directory for resolving relative paths ({project_dir})
    template: ProjectTemplate
    validation: ProjectValidationInfo

    # Cached parsed macros (populated during load for performance)
    parsed_situation_schemas: dict[str, ParsedMacro]  # situation_name -> ParsedMacro
    parsed_directory_schemas: dict[str, ParsedMacro]  # directory_name -> ParsedMacro

    # Computed variable names (builtins + template directories), derived once at
    # construction. Names are stable per template load; values stay volatile and are
    # resolved on demand (see resolve_project_variable).
    computed_variable_names: frozenset[str] = field(init=False)

    def __post_init__(self) -> None:
        self.computed_variable_names = BUILTIN_VARIABLES | frozenset(self.template.directories.keys())


@dataclass(frozen=True)
class _ResolvedAncestor:
    """A parent project read and merged during a parent-chain walk, awaiting registration.

    Held rather than registered on the spot because the walk runs before its caller has
    decided anything: a child can still be rejected as unusable or denied by the
    LOAD_PROJECT checkpoint after inheriting successfully, and such a child must not leave
    its ancestors in the registry.
    """

    project_id: ProjectID
    project_file_path: Path
    template: ProjectTemplate
    validation: ProjectValidationInfo


@dataclass(frozen=True)
class ProjectChainEntry:
    """One project in a resolved ancestry chain: its id and best-effort name.

    `id` is the canonical registry key. `name` is the cached template name when the
    project's template has loaded, otherwise None. Consumers that gate on the chain
    (e.g. a project-scoped license policy) read `id` to match a project and `name`
    for display; both mirror the facts a single-project authorization surfaces.
    """

    id: ProjectID
    name: str | None = None


class _ProjectActivationOutcome(NamedTuple):
    """Result of establishing a project's config/workspace/env layers and reloading.

    `failure` is the reload failure (None on success). `closed_workflows` reports
    whether the activation closed the open workflows, so the caller can flag
    `altered_workflow_state` on the success result.
    """

    failure: SetCurrentProjectResultFailure | None
    closed_workflows: bool


class _BuiltinResolutionResult(NamedTuple):
    """Outcome of merging project-derived builtins into a caller-supplied variable bag.

    `conflicts` are names where the caller already had a value AND it disagreed with
    the resolved builtin (per the project's "no silent override of builtins" policy).
    `unavailable` maps each unavailable builtin name to the exception that explains
    why (e.g. MacroNeedsWorkflowError). Callers decide separately whether
    unavailability of a *required* builtin is fatal; when they raise, they should
    surface the exception text so users can tell which precondition is missing.
    """

    conflicts: set[str]
    unavailable: dict[str, Exception]


class WorkspaceDecision(NamedTuple):
    """The workspace dir a project resolves to, plus whether activation pins it.

    `workspace_dir` is the directory whose griptape_nodes_config.json supplies the
    workspace config layer. `apply_override` is True only when activation calls
    set_workspace_override(workspace_dir): the project_workspaces mapping, the
    parent-chain inheritance, and the global-default branches. It is False when env
    vars or the project-adjacent config supply workspace_directory, because activation
    then leaves the override unset so the workspace config layer can re-point it.

    `blocked_reason` is set when the parent-chain walk found an ancestor whose DECLARED
    workspace_dir cannot be resolved (a FLAWED ancestor). The carried workspace_dir is then the
    fallback the ladder would otherwise use -- callers that only display may show nothing, but
    activation must refuse rather than apply it, or a child would adopt a workspace its chain never
    named. Environmental chain breaks (moved/unreadable ancestor files, cycles) do NOT set this;
    those keep the long-standing warn-and-fall-back behavior.

    `pin_supplied_by_config` distinguishes the two kinds of pin, for `set_workspace_override`.
    Branch 5 reads `workspace_directory` out of the user (or default) config layer and pins that
    value back, so the config layer is still the owner and a settings write to it decides what the
    next activation pins. Branches 0, 1 and 4 pin a value no config layer supplies (a project
    template's field, a `project_workspaces` mapping, an ancestor's workspace).
    """

    workspace_dir: Path
    apply_override: bool
    blocked_reason: str | None = None
    pin_supplied_by_config: bool = False


class LibrariesRootDecision(NamedTuple):
    """The libraries root a project resolves to from disk, or why no answer can be trusted.

    `libraries_root` is the project's own or nearest ancestor's declared libraries_dir, or None when
    nothing in the chain declares one (callers fall back to the workspace-relative default).
    `blocked_reason` is set when an ancestor DECLARES a libraries_dir that cannot be resolved (a
    FLAWED ancestor): the chain names a location the engine cannot honor, so activation refuses the
    descendant instead of installing into the fallback -- the exact substitution the load-time
    validation exists to prevent. Environmental chain breaks (moved/unreadable ancestor files,
    cycles) do NOT set this and keep the warn-and-fall-back behavior.
    """

    libraries_root: Path | None
    blocked_reason: str | None = None


class AncestorValueLookup(NamedTuple):
    """Outcome of walking a project's parent chain for the nearest declared value.

    Three states, and keeping the last two apart is the whole point of this type:

    - `value` set: an ancestor declares one, and this is it.
    - `value` None, `incomplete_reason` None: the chain was walked to its root and nothing in it
      declares a value. The caller may confidently fall back to its default.
    - `value` None, `incomplete_reason` set: the walk did NOT come away with a complete picture --
      the chain could not be seen to its root, because an ancestor's YAML is unreadable, an ancestor
      declares a path field that cannot be resolved, a declared parent is missing, or the chain
      cycles. A usable value may be hiding behind that break, so the caller logs the fall-through
      rather than treating "nothing declared" as established.

    `unresolvable_declaration` further splits the incomplete state. True means an ancestor DECLARED
    a value the engine cannot resolve (a FLAWED ancestor, e.g. an unset variable) -- the value the
    chain would supply is known to exist and known to be broken, so activation refuses the
    descendant rather than substitute a fallback for it. False covers the environmental breaks (a
    moved or unreadable ancestor file, a missing parent, a cycle), where activation keeps the
    long-standing warn-and-fall-back behavior: it has to pick something to run with, and the break
    is not a declaration being dishonored.

    Attributes:
        value: The nearest ancestor's resolved value, or None if there was no hit.
        incomplete_reason: Artist-readable phrase describing why the walk came away incomplete, or
            None when the whole chain was seen and nothing in it declared a value.
        unresolvable_declaration: True when the break is an ancestor's declared-but-unresolvable
            path field, the one incomplete state activation must refuse rather than fall back from.
    """

    value: str | None
    incomplete_reason: str | None
    unresolvable_declaration: bool = False


class ParentLinkLookup(NamedTuple):
    """Outcome of reducing a stored `parent_project_path` to a registry key.

    Carries the reason alongside the miss because a `parent_project_path` can fail to resolve in
    several distinct ways (an unset variable, a macro token, a relative value with nowhere to anchor,
    a reference cycle) and the callers report that failure to a user. Collapsing them to a bare
    `None` forces the caller to guess which one happened, and a guess printed as a diagnosis is worse
    than no diagnosis.

    Attributes:
        path: Canonical path string usable as a registry key, or None when it could not be resolved.
        reason: Artist-readable phrase describing the miss, or None when `path` is set.
    """

    path: str | None
    reason: str | None


class EffectiveProjectPaths(NamedTuple):
    """The two paths a project activates with, as reported on the project listing.

    A path is None when the project DECLARES it but the declaration cannot currently be resolved (a
    FLAWED load -- e.g. an unset environment variable in workspace_dir/libraries_dir). The listing
    shows "unknown" for it and the entry's validation problems say why; activation refuses such a
    project, so no real path exists to report. A resolvable project always gets absolute paths:
    each resolution ladder bottoms out in an unconditional default. libraries_root is also None
    when it is undeclared AND workspace_dir is unresolvable, because the workspace-relative default
    cannot be computed without a workspace decision.
    """

    workspace_dir: Path | None
    libraries_root: Path | None


class _ProvisioningConfigDirs(NamedTuple):
    """The two directories that determine a project's merged provisioning config.

    `project_dir` holds the project-adjacent griptape_nodes_config.json;
    `workspace_dir` is the directory whose config supplies the workspace layer
    (decided read-only by decide_workspace). `apply_override` carries that
    decision's pin bit so the preview applies the workspace_directory override
    exactly when (and only when) activation would. The provisioning preview feeds
    all three into ConfigManager.compute_project_provisioning_config so the plan it
    shows matches what activation would reconcile.
    """

    project_dir: Path
    workspace_dir: Path
    apply_override: bool


class _ManifestValidation(NamedTuple):
    """Outcome of reading and schema-checking a project package's manifest.

    On success `manifest` is the parsed dict and `failure_reason` is None. On
    failure `manifest` is None and `failure_reason` holds the user-facing reason
    fragment (no "Attempted to ..." prefix), so each handler can prepend its own
    preview/import wording.
    """

    manifest: dict | None
    failure_reason: str | None


def _find_unresolved_sequence_segment(
    segments: list[ParsedSegment], resolution_bag: MacroVariables
) -> ParsedVariable | None:
    """Return the REQUIRED sequence-slot ``ParsedVariable`` if the macro has one that isn't bound.

    A "sequence slot" is any variable carrying a ``SequenceFormat`` in its
    format specs — emitted by ``{###}`` / ``{###?}`` shorthand. Parsing already
    enforces at most one sequence slot per macro. Optional slots (``{###?}``)
    are intentionally skipped: the standard resolver already omits them when
    unbound, so ``UnresolvedSequenceSlotBehavior`` only fires on required
    slots. Returns ``None`` when the macro has no required sequence slot or
    the slot's value is already bound.
    """
    for segment in segments:
        if not isinstance(segment, ParsedVariable):
            continue
        if not segment.info.is_required:
            continue
        if segment.info.name in resolution_bag:
            continue
        if any(isinstance(spec, SequenceFormat) for spec in segment.format_specs):
            return segment
    return None


class ProjectManager(EngineScoped):
    """Manages project templates, validation, and file path resolution.

    Responsibilities:
    - Load and cache project templates (system defaults + user customizations)
    - Track validation status for all load attempts (including MISSING files)
    - Parse and cache macro schemas for performance
    - Resolve file paths using situation templates and variable substitution
    - Manage current project selection
    - Handle project.yml file I/O via OSManager events

    State tracking uses two dicts:
    - registered_template_status: ALL load attempts (Path -> ProjectValidationInfo)
    - successful_templates: Only usable templates (Path -> ProjectTemplate)

    This allows UI to query validation status even when template failed to load.
    """

    def __init__(
        self,
        event_manager: EventManager,
        config_manager: ConfigManager,
        secrets_manager: SecretsManager,
        *,
        engine: Engine | None = None,
    ) -> None:
        """Initialize the ProjectManager.

        Args:
            event_manager: The EventManager instance to use for event handling
            config_manager: ConfigManager instance for accessing configuration
            secrets_manager: SecretsManager instance for macro resolution
            engine: The owning Engine, injected by Engine.__init__.
        """
        super().__init__(engine)
        self._event_manager = event_manager
        self._config_manager = config_manager
        self._secrets_manager = secrets_manager

        # Consolidated project information storage
        self._successfully_loaded_project_templates: dict[ProjectID, ProjectInfo] = {}
        # Always populated. SYSTEM_DEFAULTS_KEY is the rest state when no user project
        # is selected. Any code path that previously cleared this to None now routes
        # back to system defaults via SetCurrentProjectRequest's default value.
        self._current_project_id: ProjectID = SYSTEM_DEFAULTS_KEY
        # The last activation that fully SUCCEEDED. `_current_project_id` is assigned before
        # activation's fallible steps, so reading it mid-switch can observe a project about to be
        # rolled back, and a worker registering in that window would adopt an abandoned one.
        # A worker asking which project to be on gets this instead.
        self._committed_project_id: ProjectID = SYSTEM_DEFAULTS_KEY
        # Set to True at end of on_app_initialization_complete. Guards workspace switch
        # logic so expensive reloads don't fire during startup.
        self._initialization_complete: bool = False
        # Set while `_resolve_default_workflow_save_dir` is resolving `save_workflow` to learn
        # where an unsaved workflow would be saved. That resolution can reach `workflow_dir`
        # again, directly or through a directory such as `{outputs}`, and each re-entry builds
        # its own resolver, so the resolver's own cycle guard never sees the loop.
        self._resolving_default_workflow_save_dir: bool = False

        # Track validation status for ALL load attempts (including MISSING/UNUSABLE)
        # This allows UI to query why a project failed to load
        self._registered_template_status: dict[Path, ProjectValidationInfo] = {}

        # Serializes RefreshProjectTemplatesRequest. Discovery shares the boot id-index and clears it
        # when it finishes, so two overlapping refreshes would clear it under each other.
        self._refresh_project_templates_lock = anyio.Lock()

        # Snapshot of os.environ entries mutated by the currently-active project.
        # Maps env var name -> original value (or None if the var was not set before).
        # Restored on project switch so each project's env is isolated.
        self._applied_env_snapshot: dict[str, str | None] = {}

        # Transient id -> file path index used during boot to resolve id-based
        # parents whose child may load before the parent. Built by
        # _build_boot_id_index (before the seed and again in _load_registered_projects)
        # and consulted by _resolve_parent_chain; empty (and ignored) outside boot,
        # where the live registry suffices. `_boot_id_index_built` guards against
        # re-reading every overlay when the index is legitimately empty (registered
        # files exist but none declare an id).
        self._boot_id_to_file_path: dict[str, Path] = {}
        self._boot_id_index_built: bool = False

        # Register event handlers
        event_manager.register_request_handlers(self)

        # Register app initialization listener
        event_manager.add_listener_to_app_event(
            AppInitializationComplete,
            self.on_app_initialization_complete,
        )

        # Load system defaults eagerly so project-aware requests work before
        # AppInitializationComplete fires. Workflow scripts run in CLI mode
        # construct nodes at module import time, before the event is broadcast.
        self._load_system_defaults()
        self._current_project_id = SYSTEM_DEFAULTS_KEY

    @handles(LoadProjectTemplateRequest)
    async def on_load_project_template_request(
        self, request: LoadProjectTemplateRequest
    ) -> LoadProjectTemplateResultSuccess | LoadProjectTemplateResultFailure:
        """Load user's project.yml and merge with system defaults.

        Thin wrapper over _load_and_cache_project_template. Explicit loads
        persist the path so the project survives engine restarts.
        """
        return await self._load_and_cache_project_template(request.project_path, persist_path=True)

    async def _load_and_cache_project_template(
        self, project_path: Path, *, persist_path: bool
    ) -> LoadProjectTemplateResultSuccess | LoadProjectTemplateResultFailure:
        """Load a project.yml, merge with system defaults, and cache the result.

        Flow:
        1. Issue ReadFileRequest to OSManager (for proper Windows long path handling)
        2. Parse YAML and load partial template (overlay) using load_partial_project_template()
        3. Resolve the parent chain (if any) into a base ProjectTemplate
        4. Merge the overlay onto that base using ProjectTemplate.merge()
        5. Cache validation in registered_template_status
        6. If usable, cache template in successful_templates
        7. If persist_path, append the path to projects_to_register config
        8. Return LoadProjectTemplateResultSuccess or LoadProjectTemplateResultFailure

        persist_path is False for directory-discovered project files: the
        directory entry stays in config and is re-scanned each startup, so the
        individual files must not be persisted alongside it.
        """
        # Expand ~/env vars and resolve to absolute so the same file is always
        # located the same way regardless of how the caller spelled the path
        # (relative vs absolute, ~/ prefix, symlinks, etc.). The canonical path
        # is the file locator; _registered_template_status is keyed by it.
        project_file_path = canonicalize_for_identity(project_path)

        read_load = await self._read_overlay(project_file_path)
        if isinstance(read_load, LoadProjectTemplateResultFailure):
            return read_load
        validation, overlay = read_load

        # Derive the project id (the registry key). An explicit overlay id wins;
        # a legacy project with no id falls back to the canonical file path
        # string so it keeps a stable identity without a file rewrite. From here
        # on the id identifies the project and the path is only a locator.
        project_id = overlay.id if overlay.id is not None else str(project_file_path)

        # Fail closed on an id collision: a *different* file already holds this
        # id. Reloading the same file (same id, same path) is a no-op refresh and
        # must not collide.
        existing = self._successfully_loaded_project_templates.get(project_id)
        if existing is not None and existing.project_file_path != project_file_path:
            validation.add_error(
                field_path="id",
                message=(
                    f"Project id '{project_id}' is already used by a different project at "
                    f"'{existing.project_file_path}'. Project ids must be unique per engine."
                ),
            )
            self._registered_template_status[project_file_path] = validation
            return LoadProjectTemplateResultFailure(
                validation=validation,
                result_details=(
                    f"Attempted to load project template from '{project_file_path}'. "
                    f"Failed because its id '{project_id}' is already used by a different project at "
                    f"'{existing.project_file_path}'."
                ),
            )

        # Resolve the parent chain (if declared) into a base ProjectTemplate.
        # Cycle detection seeds the visited set with the current project's path
        # so a self-reference also fails fast.
        resolved_ancestors: list[_ResolvedAncestor] = []
        base_template = await self._resolve_parent_chain(
            overlay=overlay,
            project_file_path=project_file_path,
            validation=validation,
            visited={project_file_path},
            resolved_ancestors=resolved_ancestors,
        )
        if base_template is None:
            # _resolve_parent_chain records the specific cause (e.g. an
            # unregistered parent_project_id, or a cycle) on validation before
            # returning None. Surface that detail in result_details so the boot
            # warning names it, matching the collision case above.
            parent_chain_errors = [
                problem.message
                for problem in validation.problems
                if problem.severity == ProjectValidationProblemSeverity.ERROR
            ]
            failure_detail = "Failed because parent chain could not be resolved"
            if parent_chain_errors:
                failure_detail = f"{failure_detail}: {parent_chain_errors[-1]}"
            self._registered_template_status[project_file_path] = validation
            return LoadProjectTemplateResultFailure(
                validation=validation,
                result_details=f"Attempted to load project template from '{project_file_path}'. {failure_detail}",
            )

        template = ProjectTemplate.merge(base_template, overlay, validation)

        project_base_dir = project_file_path.parent

        # Parse all macros BEFORE creating ProjectInfo - collect ALL errors
        situation_schemas = self._parse_situation_macros(template.situations, validation)
        directory_schemas = self._parse_directory_macros(template.directories, validation)

        self._warn_shadowed_variables(template, validation)

        # Now check if validation is usable after collecting all errors
        if not validation.is_usable():
            self._registered_template_status[project_file_path] = validation
            return LoadProjectTemplateResultFailure(
                validation=validation,
                result_details=f"Attempted to load project template from '{project_file_path}'. Failed because template is not usable (status: {validation.status})",
            )

        # License-policy checkpoint: gate loading this project on its resolved
        # identity. A denial blocks the load -- the project is not cached as usable
        # and the failure carries the missing permissions -- so a project the policy
        # forbids never enters the engine, whether reached by explicit load or
        # directory discovery. Mirrors the activation gate, which resolves the same
        # facts; the name is passed in because the project is not cached yet.
        load_denial = self._event_manager.evaluate_authorization_checkpoint(
            AuthorizationCheckpoint(
                action=CheckpointAction.LOAD_PROJECT,
                subject_type=CheckpointSubjectType.PROJECT,
                subject_id=project_id,
                attributes=self._project_checkpoint_attributes(project_id, name=template.name),
            )
        )
        if load_denial is not None:
            reason = load_denial.reason()
            validation.add_error(field_path="permission", message=reason)
            self._registered_template_status[project_file_path] = validation
            return LoadProjectTemplateResultFailure(
                validation=validation,
                result_details=(
                    f"Attempted to load project template from '{project_file_path}'. Failed because: {reason}"
                ),
            )

        # Create consolidated ProjectInfo with fully populated macro caches
        project_info = ProjectInfo(
            project_id=project_id,
            project_file_path=project_file_path,
            project_base_dir=project_base_dir,
            template=template,
            validation=validation,
            parsed_situation_schemas=situation_schemas,
            parsed_directory_schemas=directory_schemas,
        )

        # Store in new consolidated dict
        self._successfully_loaded_project_templates[project_id] = project_info

        # Install the template's declared variables as the project's stored layer.
        # Load/reload replaces the whole layer (the template is the source of truth
        # at load time); runtime writes to READ_WRITE entries mutate the layer and
        # persist back through the save-overlay path.
        self._install_project_variables(project_id, template)

        # Only now that this project is cached: an ancestor the walk read is registered on
        # behalf of a project that actually loaded, never one this method turned away.
        self._commit_resolved_ancestors(resolved_ancestors)

        # Track validation status for all load attempts (for UI display)
        self._registered_template_status[project_file_path] = validation

        # Persist the file path (the locator) so the project survives engine
        # restarts. PROJECTS_TO_REGISTER_KEY stores paths, not ids: boot reloads
        # each file by path and re-derives its id. Skipped for directory-discovered
        # files, which are covered by their directory entry.
        if persist_path:
            self._register_project_path(str(project_file_path))

        return LoadProjectTemplateResultSuccess(
            project_id=project_id,
            template=template,
            validation=validation,
            result_details=f"Template loaded successfully with status: {validation.status}",
        )

    async def _read_overlay(
        self, project_file_path: Path, *, record_status: bool = True
    ) -> tuple[ProjectValidationInfo, ProjectOverlayData] | LoadProjectTemplateResultFailure:
        """Read a project YAML and parse it into an overlay.

        Returns either (validation, overlay) on success or a fully formed
        LoadProjectTemplateResultFailure for the caller to return as-is.

        When record_status is True (the default, used by the load/boot flows) a failed read
        records the failure in _registered_template_status, which ListProjectTemplatesRequest
        surfaces as failed_to_load. Read-only probes (e.g. resolve_workspace_dir_for_project_id)
        pass record_status=False so a transient lookup does not inject phantom failed-load entries.

        This is also where declared path fields are validated (_validate_declared_path_fields).
        Every consumer funnels through here -- the boot load, activation, the offline ancestor walks
        and the read-only probes -- so one check means they cannot disagree about what is broken. A
        broken parent_project_path refuses the overlay (nothing coherent can be merged without the
        base); a broken workspace_dir/libraries_dir is recorded as a recoverable FLAWED problem and
        the read proceeds, so the project stays loadable and editable. The refusal to substitute a
        different location behind the user's back moves to the consumers: the activation gate
        (the top of _activate_project), the provisioning preview, and the ancestor walks
        each check `is_unresolvable` before falling through to another source.
        """
        read_request = ReadFileRequest(
            file_path=str(project_file_path),
            encoding="utf-8",
            workspace_only=False,
        )
        read_result = await self.engine.ahandle_request(read_request)

        if read_result.failed():
            return self._overlay_read_failure(
                project_file_path,
                ProjectValidationInfo(status=ProjectValidationStatus.MISSING),
                "file not found",
                record_status=record_status,
            )

        if not isinstance(read_result, ReadFileResultSuccess):
            return self._overlay_read_failure(
                project_file_path,
                ProjectValidationInfo(status=ProjectValidationStatus.UNUSABLE),
                "file read returned unexpected result type",
                record_status=record_status,
            )

        yaml_text = read_result.content
        if not isinstance(yaml_text, str):
            return self._overlay_read_failure(
                project_file_path,
                ProjectValidationInfo(status=ProjectValidationStatus.UNUSABLE),
                "template must be text, got binary content",
                record_status=record_status,
            )

        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        overlay = load_partial_project_template(yaml_text, validation)
        if overlay is None:
            return self._overlay_read_failure(
                project_file_path, validation, "YAML could not be parsed", record_status=record_status
            )

        unresolvable_fields = self._validate_declared_path_fields(overlay, project_file_path, validation)
        if not validation.is_usable():
            # Only parent_project_path lands here: without the parent there is no base to merge, so
            # the overlay is genuinely unrepresentable. A broken workspace_dir/libraries_dir is
            # recorded as a recoverable (FLAWED) problem instead and the read proceeds -- the project
            # stays loadable and editable while activation refuses it, so the user can fix the bad
            # value in the app rather than hand-editing YAML.
            return self._overlay_read_failure(
                project_file_path,
                validation,
                (
                    f"these declared paths could not be resolved: {', '.join(unresolvable_fields)}. "
                    f"See the project's validation problems for the reason and line number of each."
                ),
                record_status=record_status,
            )

        return validation, overlay

    def _overlay_read_failure(
        self,
        project_file_path: Path,
        validation: ProjectValidationInfo,
        reason: str,
        *,
        record_status: bool,
    ) -> LoadProjectTemplateResultFailure:
        """Build the failure result for an overlay that could not be read, and record it if asked.

        Recording is what makes the entry show up in ListProjectTemplatesRequest's failed_to_load, so
        the read-only probes pass record_status=False to keep a transient lookup from inventing one.
        """
        if record_status:
            self._registered_template_status[project_file_path] = validation
        return LoadProjectTemplateResultFailure(
            validation=validation,
            result_details=f"Attempted to load project template from '{project_file_path}'. Failed because {reason}",
        )

    def _validate_declared_path_fields(
        self, overlay: ProjectOverlayData, project_file_path: Path, validation: ProjectValidationInfo
    ) -> list[str]:
        """Record an error for every declared path field that cannot produce a path.

        A field that is ABSENT is not this method's business: the resolution ladders fall through to
        the next source, which is the documented behavior. A field that is PRESENT but cannot produce
        a path -- an unset `${VAR}` / `%VAR%`, a `{macro}` token, or a per-platform mapping with no
        entry for this OS and no `default` -- is an error, because the only alternative is to discard
        what the user wrote and put their workspace or their libraries somewhere else.

        The error's blast radius differs by field. A broken `parent_project_path` is UNUSABLE: the
        template cannot be merged with a base that cannot be found, so there is nothing coherent to
        load. A broken `workspace_dir` or `libraries_dir` is a RECOVERABLE error (FLAWED): the
        template itself is perfectly representable, only activation must refuse it
        (the gate at the top of _activate_project). Keeping such a project loadable is what lets the
        user see the problem in the app and fix the bad value there, instead of hand-editing the
        YAML and restarting the engine.

        All three fields are checked even after the first error, so one load reports every broken
        field instead of making the user fix them one restart at a time.

        Anchoring uses the DECLARING file's directory. That is correct for all three: workspace_dir
        and libraries_dir are own-node fields (ProjectTemplate.merge takes them from the overlay and
        never inherits them from the base), and parent_project_path is by definition relative to the
        file that names it.

        Returns the names of the fields that failed, in declaration order; empty means the overlay's
        paths are all resolvable.
        """
        declarations: dict[str, str | PerPlatformProjectPath | None] = {
            "workspace_dir": overlay.workspace_dir,
            "libraries_dir": overlay.libraries_dir,
            "parent_project_path": overlay.parent_project_path,
        }

        unresolvable_fields: list[str] = []
        for field_name, declared in declarations.items():
            message = self._declared_path_field_problem(field_name, declared, project_file_path)
            if message is None:
                continue

            unresolvable_fields.append(field_name)
            if field_name == "parent_project_path":
                validation.add_error(
                    field_path=field_name,
                    message=message,
                    line_number=overlay.line_info.get_line(field_name),
                )
            else:
                validation.add_recoverable_error(
                    field_path=field_name,
                    message=message,
                    line_number=overlay.line_info.get_line(field_name),
                )

        return unresolvable_fields

    def _declared_path_field_problem(
        self, field_name: str, declared: str | PerPlatformProjectPath | None, project_file_path: Path
    ) -> str | None:
        """Phrase why a DECLARED path field cannot produce a path, or None when it can (or is unset).

        The single check behind every consumer that must refuse an unresolvable declaration rather
        than substitute another source: load-time validation (_validate_declared_path_fields), the
        activation gate, and the provisioning preview (via unresolvable_declared_path_messages) all
        call this, so they cannot disagree about what counts as broken. Resolves fresh on every call
        -- the environment can change between load and activation, so a load-time verdict is not
        reusable.
        """
        if declared is None:
            return None

        selected = select_project_path(declared)
        if selected is None:
            return self._platform_gap_message(field_name)

        resolution = resolve_project_path_field(selected, project_file_path.parent)
        if resolution.path is None:
            return self._unresolvable_field_message(field_name, selected, resolution)
        return None

    def unresolvable_declared_path_messages(self, project_info: ProjectInfo) -> list[str]:
        """Phrase every workspace_dir/libraries_dir declaration that cannot currently be resolved.

        Empty means the project's own declared paths all resolve (or it declares none) and it is
        safe to activate or preview. Non-empty is the activation gate's and provisioning preview's
        refusal reason: a FLAWED project (or one whose environment changed since load) must not have
        its declared locations silently replaced with fallbacks. parent_project_path is not checked
        here because a project with a broken parent link never loads (UNUSABLE), so no ProjectInfo
        exists to hand in.
        """
        if project_info.project_file_path is None:
            return []

        declarations: dict[str, str | PerPlatformProjectPath | None] = {
            "workspace_dir": project_info.template.workspace_dir,
            "libraries_dir": project_info.template.libraries_dir,
        }
        messages: list[str] = []
        for field_name, declared in declarations.items():
            message = self._declared_path_field_problem(field_name, declared, project_info.project_file_path)
            if message is not None:
                messages.append(message)
        return messages

    async def _resolve_parent_chain(  # noqa: C901, PLR0911
        self,
        overlay: ProjectOverlayData,
        project_file_path: Path,
        validation: ProjectValidationInfo,
        visited: set[Path],
        resolved_ancestors: list[_ResolvedAncestor],
    ) -> ProjectTemplate | None:
        """Resolve the parent chain declared by an overlay into a base ProjectTemplate.

        Parent links have two forms, checked in this precedence order:

        1. `parent_project_id` (preferred, portable): the parent is located via the
           engine registry (id -> file path), so the link survives moving the file
           between machines. If the id is not registered on this engine, resolution
           fails closed (records an error and returns None). `parent_project_path` is
           ignored entirely when an id is present.
        2. `parent_project_path` (legacy, back-compat): the parent YAML is located by
           filesystem path. A relative path resolves against the directory of
           `project_file_path` so a child can name its parent with a relative path
           (e.g. `parent_project_path: ../base/griptape-nodes-project.yml`). A
           per-platform mapping is reduced to the active OS's path first; a mapping
           with no key for this OS and no `default` names no parent this engine can
           find, which is an error like any other unresolvable path field.
        3. Neither set: the base is `DEFAULT_PROJECT_TEMPLATE`.

        Once the parent file path is located, the parent YAML is read, recursively
        resolved, merged onto its own ancestors, and returned as the base for the
        caller. Macro tokens are rejected by the loader; only absolute or relative
        paths reach the path-based branch.

        Cycle detection: `visited` carries the canonical Paths of every project file
        that is currently being resolved further down the chain. A cycle records an
        error on `validation` and returns None.

        Errors during parent resolution (missing file, unregistered id, unparsable
        YAML, cycle) are recorded on the child's `validation` and surfaced to the
        caller as a None return.

        Every ancestor the walk resolves is appended to `resolved_ancestors` instead of
        being registered here, because whether they should be registered depends on what
        the caller does next. A caller that goes on to cache its own project passes the
        list to `_commit_resolved_ancestors`; a caller that bails, or only needed a merge
        base, discards it.
        """
        # Precedence: an explicit parent_project_id (portable, registry-located)
        # wins and the path is ignored. parent_project_path is the legacy
        # fallback only when no id is present.
        if overlay.parent_project_id is not None:
            parent_link_field = "parent_project_id"
            parent_label = overlay.parent_project_id
            parent_file_path = self._locate_parent_file_path_by_id(overlay.parent_project_id)
            if parent_file_path is None:
                validation.add_error(
                    field_path=parent_link_field,
                    message=(
                        f"Parent project id '{overlay.parent_project_id}' is not registered on this engine. "
                        "Register the parent project before loading this child."
                    ),
                    line_number=overlay.line_info.get_line(parent_link_field),
                )
                return None
        elif overlay.parent_project_path is not None:
            parent_link_field = "parent_project_path"
            # Reduce the (possibly per-platform) value to a single string for the active platform.
            # A mapping with no key for this OS and no `default` names no parent we can locate; it
            # is an error, not "no parent here", because the child would otherwise load against the
            # system defaults and quietly lose everything the parent was supposed to supply.
            # _read_overlay already refuses such an overlay, so both failure branches below are
            # defense in depth. They borrow their wording from the reachable copy in
            # _validate_declared_path_fields rather than phrasing it again -- an unreachable message
            # is an untested message, and two spellings of one condition drift.
            selected_parent = select_project_path(overlay.parent_project_path)
            if selected_parent is None:
                validation.add_error(
                    field_path=parent_link_field,
                    message=self._platform_gap_message(parent_link_field),
                    line_number=overlay.line_info.get_line(parent_link_field),
                )
                return None
            parent_label = selected_parent
            # Expand `~` / shell env vars BEFORE deciding relative-vs-absolute, so an absolute
            # variable value is not anchored under this project's directory and an unset variable
            # cannot bake a literal `${NAME}` into the parent link.
            parent_resolution = resolve_project_path_field(selected_parent, project_file_path.parent)
            if parent_resolution.path is None:
                validation.add_error(
                    field_path=parent_link_field,
                    message=self._unresolvable_field_message(parent_link_field, selected_parent, parent_resolution),
                    line_number=overlay.line_info.get_line(parent_link_field),
                )
                return None
            parent_file_path = parent_resolution.path
        else:
            return default_template_for_version(overlay.project_template_schema_version)

        if parent_file_path in visited:
            cycle = " -> ".join(str(p) for p in [*sorted(visited, key=str), parent_file_path])
            validation.add_error(
                field_path=parent_link_field,
                message=f"Cycle detected in project parent chain: {cycle}",
                line_number=overlay.line_info.get_line(parent_link_field),
            )
            return None

        parent_load = await self._read_overlay(parent_file_path)
        if isinstance(parent_load, LoadProjectTemplateResultFailure):
            # Surface the parent's failure as a child-level error pointing at the link.
            parent_status = parent_load.validation.status
            validation.add_error(
                field_path=parent_link_field,
                message=(f"Parent project '{parent_label}' could not be loaded (status: {parent_status})"),
                line_number=overlay.line_info.get_line(parent_link_field),
            )
            return None
        parent_validation, parent_overlay = parent_load

        if not parent_validation.is_usable():
            validation.add_error(
                field_path=parent_link_field,
                message=(f"Parent project '{parent_label}' has validation errors (status: {parent_validation.status})"),
                line_number=overlay.line_info.get_line(parent_link_field),
            )
            return None

        ancestor_base = await self._resolve_parent_chain(
            overlay=parent_overlay,
            project_file_path=parent_file_path,
            validation=validation,
            visited={*visited, parent_file_path},
            resolved_ancestors=resolved_ancestors,
        )
        if ancestor_base is None:
            return None

        # Merge the parent overlay onto its own ancestor base into the PARENT's own validation
        # record, never the child's: the parent's overrides are not the child's problems, and an
        # ancestor registered from this walk is listed with this record, so it has to carry
        # everything _read_overlay found (above all the recoverable workspace_dir/libraries_dir
        # errors that make a project FLAWED) and not just the merge. merge_problem_start marks
        # where the merge's own problems begin, so only those propagate to the child below.
        merge_problem_start = len(parent_validation.problems)
        parent_template = ProjectTemplate.merge(ancestor_base, parent_overlay, parent_validation)
        if not parent_validation.is_usable():
            for problem in parent_validation.problems[merge_problem_start:]:
                validation.add_error(
                    field_path=f"{parent_link_field}.{problem.field_path}",
                    message=f"Parent '{parent_label}': {problem.message}",
                    line_number=overlay.line_info.get_line(parent_link_field),
                )
            return None

        resolved_ancestors.append(
            _ResolvedAncestor(
                project_id=parent_overlay.id if parent_overlay.id is not None else str(parent_file_path),
                project_file_path=parent_file_path,
                template=parent_template,
                validation=parent_validation,
            )
        )
        return parent_template

    def _commit_resolved_ancestors(self, resolved_ancestors: list[_ResolvedAncestor]) -> None:
        """Cache ancestors resolved during a parent-chain walk as loaded projects.

        A parent named only by `parent_project_path` is read and merged by the walk but
        would otherwise never enter the registry. The listing reports each entry's parent
        by id, so an unregistered parent leaves `_reduce_parent_link_to_id` nothing to map
        and it emits the parent's canonical path string instead -- a value no id-keyed
        lookup resolves, which is what makes `GetProjectTemplateRequest` fail for a parent
        the child inherited from successfully.

        Call this only after the load that walked the chain has cached its own project. A
        child rejected as unusable or denied by the LOAD_PROJECT checkpoint must leave no
        ancestors behind, or a one-line child naming a forbidden parent would be enough to
        put that parent in the registry.

        The ancestors themselves are not gated on LOAD_PROJECT: access to a child does not
        require access to its parent, and a child that reached this point already carries
        the parent's merged content.

        Registers in memory only. Ancestor paths are never appended to projects_to_register,
        so inheriting from a parent does not mutate the user's persisted project list.
        """
        for ancestor in resolved_ancestors:
            # An id already present is left untouched, whether it is this same file (already
            # loaded, so its entry is at least as complete as this one) or a different file (a
            # collision that a child's load has no business resolving by eviction).
            if ancestor.project_id in self._successfully_loaded_project_templates:
                continue

            # Problems land on the ancestor's own validation record, which the child's merge
            # never reads, so an ancestor whose macros do not parse is skipped here without
            # changing the outcome of the load that walked through it.
            situation_schemas = self._parse_situation_macros(ancestor.template.situations, ancestor.validation)
            directory_schemas = self._parse_directory_macros(ancestor.template.directories, ancestor.validation)
            self._warn_shadowed_variables(ancestor.template, ancestor.validation)
            if not ancestor.validation.is_usable():
                continue

            self._successfully_loaded_project_templates[ancestor.project_id] = ProjectInfo(
                project_id=ancestor.project_id,
                project_file_path=ancestor.project_file_path,
                project_base_dir=ancestor.project_file_path.parent,
                template=ancestor.template,
                validation=ancestor.validation,
                parsed_situation_schemas=situation_schemas,
                parsed_directory_schemas=directory_schemas,
            )
            self._install_project_variables(ancestor.project_id, ancestor.template)

    def _warn_shadowed_variables(self, template: ProjectTemplate, validation: ProjectValidationInfo) -> None:
        """Warn for each declared variable that a computed name shadows.

        A declared variable that collides with a computed name (builtin or directory) is legal
        but shadowed: computed wins within the PROJECT tier, so the stored value is unreachable
        until the collision is removed. Warn, don't fail.
        """
        computed_names = BUILTIN_VARIABLES | set(template.directories.keys())
        for var_name in template.variables:
            if var_name in computed_names:
                validation.add_warning(
                    field_path=f"variables.{var_name}",
                    message=(
                        f"Variable '{var_name}' collides with a builtin or directory name. "
                        f"The builtin/directory value wins; this variable will never resolve."
                    ),
                )

    def get_loaded_project_dir(self, project_id: str) -> Path | None:
        """Return the directory of a loaded, file-backed project, or None.

        The directory holds the project YAML and its adjacent
        griptape_nodes_config.json. Returns None when the project is not loaded
        or has no backing file (e.g. system defaults), so callers can treat both
        as "no project-adjacent config to read".
        """
        project_info = self._successfully_loaded_project_templates.get(project_id)
        if project_info is None:
            return None
        if project_info.project_file_path is None:
            return None
        return project_info.project_file_path.parent

    def _locate_parent_file_path_by_id(self, parent_project_id: str) -> Path | None:
        """Locate a parent project's file path from its opaque id.

        Checks the live registry first (the parent is normally already loaded at
        runtime), then the transient boot index built by _build_boot_id_index
        (during seed activation and registered-project loading) for the
        child-before-parent case during startup. Returns None when the id is not
        registered on this engine, which the caller treats as fail-closed.
        """
        existing = self._successfully_loaded_project_templates.get(parent_project_id)
        if existing is not None and existing.project_file_path is not None:
            return existing.project_file_path
        return self._boot_id_to_file_path.get(parent_project_id)

    @handles(GetProjectTemplateRequest)
    def on_get_project_template_request(
        self, request: GetProjectTemplateRequest
    ) -> GetProjectTemplateResultSuccess | GetProjectTemplateResultFailure:
        """Get cached template for a project ID."""
        project_info = self._successfully_loaded_project_templates.get(request.project_id)

        if project_info is None:
            return GetProjectTemplateResultFailure(
                result_details=f"Attempted to get project template for '{request.project_id}'. Failed because template not loaded yet",
            )

        return GetProjectTemplateResultSuccess(
            template=project_info.template,
            validation=project_info.validation,
            result_details=f"Successfully retrieved project template for '{request.project_id}'. Status: {project_info.validation.status}",
        )

    @handles(ResolveProjectWorkspaceRequest)
    async def on_resolve_project_workspace_request(
        self, request: ResolveProjectWorkspaceRequest
    ) -> ResolveProjectWorkspaceResultSuccess:
        """Resolve the workspace dir a project would use, without loading or activating it.

        A None resolution (the id maps to no readable project file) is a success carrying
        workspace_dir=None, matching resolve_workspace_dir_for_project_id's "nothing to resolve"
        contract; the GUI treats null as "no hint to show".
        """
        resolved = await self.resolve_workspace_dir_for_project_id(request.project_id)
        return ResolveProjectWorkspaceResultSuccess(
            workspace_dir=str(resolved) if resolved is not None else None,
            result_details=f"Resolved workspace for '{request.project_id}': {resolved}",
        )

    @handles(ListProjectTemplatesRequest)
    async def on_list_project_templates_request(
        self, request: ListProjectTemplatesRequest
    ) -> ListProjectTemplatesResultSuccess:
        """List all project templates that have been loaded or attempted to load.

        Returns separate lists for successfully loaded and failed templates.

        Async because each loaded entry reports the workspace and libraries root it activates with,
        which walks its parent chain from disk. The id -> path index that walk needs is built ONCE
        here and shared by every entry, so a listing of N projects costs one scan of
        projects_to_register rather than N.
        """
        successfully_loaded: list[ProjectTemplateInfo] = []
        failed_to_load: list[ProjectTemplateInfo] = []

        # Map each loaded project's canonical file path to its id so a legacy
        # child's parent_project_path can be resolved to the parent's actual id
        # (the registry key), and so the failed-templates pass can correlate
        # Path-keyed status entries against the id-keyed registry by path.
        file_path_to_id: dict[Path, ProjectID] = {
            info.project_file_path: pid
            for pid, info in self._successfully_loaded_project_templates.items()
            if info.project_file_path is not None
        }

        id_index = await self._build_unloaded_id_index()

        # Gather successfully loaded templates from _successfully_loaded_project_templates
        for project_id, project_info in self._successfully_loaded_project_templates.items():
            # Skip system builtins unless requested
            if not request.include_system_builtins and project_id == SYSTEM_DEFAULTS_KEY:
                continue

            successfully_loaded.append(
                await self._build_loaded_template_info(project_id, project_info, file_path_to_id, id_index)
            )

        # Gather failed templates from _registered_template_status.
        # These are tracked by Path, so correlate against the id-keyed registry
        # by file path rather than by string-casting the path to an id.
        for template_path, validation in self._registered_template_status.items():
            # Skip if already loaded successfully (status might be FLAWED but still loaded)
            if template_path in file_path_to_id:
                continue

            project_id = str(template_path)

            # Skip system builtins unless requested
            if not request.include_system_builtins and project_id == SYSTEM_DEFAULTS_KEY:
                continue

            # Only include if status indicates failure (UNUSABLE or MISSING)
            if not validation.is_usable():
                failed_to_load.append(ProjectTemplateInfo(project_id=project_id, validation=validation))

        return ListProjectTemplatesResultSuccess(
            successfully_loaded=successfully_loaded,
            failed_to_load=failed_to_load,
            result_details=f"Successfully listed project templates. Loaded: {len(successfully_loaded)}, Failed: {len(failed_to_load)}",
        )

    @handles(ListMediaVariablesRequest)
    def on_list_media_variables_request(self, _request: ListMediaVariablesRequest) -> ListMediaVariablesResultSuccess:
        """List the `media.*` save-path variables, built from `MediaInfo` so it matches what saves fill in."""
        variables = [
            MediaVariableInfo(name=name, description=description)
            for name, description in MEDIA_VARIABLE_DESCRIPTIONS.items()
        ]
        return ListMediaVariablesResultSuccess(
            variables=variables,
            result_details=f"Successfully listed media variables. Count: {len(variables)}",
        )

    @handles(RefreshProjectTemplatesRequest)
    async def on_refresh_project_templates_request(
        self, _request: RefreshProjectTemplatesRequest
    ) -> RefreshProjectTemplatesResultSuccess:
        """Re-run registered-project discovery so projects that became reachable after boot load.

        Failure statuses that discovery will revisit are dropped first, so whatever is still
        unreachable is recorded again and whatever now loads stops being listed as failed. That is
        every unloaded entry at or under a registered path. A directory entry that was unmounted at
        boot was recorded as a missing file under the directory's own path, which a successful scan
        never overwrites. Each registered path is matched both with and without following links,
        since a path recorded before its drive mounted may resolve elsewhere once it has.
        Failures discovery doesn't revisit, such as a boot project or an unregistered path loaded
        by hand, are kept.
        """
        async with self._refresh_project_templates_lock:
            newly_loaded = await self._refresh_registered_projects()

        return RefreshProjectTemplatesResultSuccess(
            result_details=f"Re-checked registered project paths. Newly loaded: {newly_loaded}",
        )

    async def _refresh_registered_projects(self) -> int:
        """Drop the failure statuses discovery will revisit, re-run it, and return how many projects newly loaded."""
        registered_entries: list[str | dict | PerPlatformProjectPath] = (
            self._config_manager.get_config_value(PROJECTS_TO_REGISTER_KEY, default=[]) or []
        )
        selected_paths = self._select_registered_entry_paths(registered_entries)
        registered_roots: set[Path] = set()
        for path_str in selected_paths:
            registered_roots.add(canonicalize_for_identity(path_str))
            registered_roots.add(canonicalize_for_identity_preserving_symlinks(path_str))
        loaded_paths = {
            info.project_file_path
            for info in self._successfully_loaded_project_templates.values()
            if info.project_file_path is not None
        }
        stale_paths = [
            path
            for path, validation in self._registered_template_status.items()
            if path not in loaded_paths
            and not validation.is_usable()
            and any(path.is_relative_to(root) for root in registered_roots)
        ]
        for stale_path in stale_paths:
            del self._registered_template_status[stale_path]

        loaded_before = len(self._successfully_loaded_project_templates)
        await self._load_registered_projects(selected_paths)
        return len(self._successfully_loaded_project_templates) - loaded_before

    async def _build_loaded_template_info(
        self,
        project_id: ProjectID,
        project_info: ProjectInfo,
        file_path_to_id: dict[Path, ProjectID],
        id_index: dict[str, Path],
    ) -> ProjectTemplateInfo:
        """Build the ProjectTemplateInfo for a successfully loaded template.

        Resolves the parent's id, the project-adjacent engine-version
        compatibility, and the workspace + libraries root this project activates
        with, for the listing emitted to the GUI.
        """
        # Emit the parent's id so the GUI can reconstruct the hierarchy by
        # matching it against another entry's project_id. An explicit
        # parent_project_id is already an id and is emitted as-is. A legacy
        # parent_project_path is resolved to a canonical path, then mapped to
        # the parent's actual id via the registry; if the parent is not
        # registered, its id is its canonical path string (the legacy bridge),
        # so the canonical string is the correct fallback. Per-platform
        # mappings are reduced to the active platform's value first.
        resolved_parent_id = self._reduce_parent_link_to_id(
            project_info.template, project_info.project_file_path, file_path_to_id
        )

        # Read the project-adjacent config's requires_engine specifier without
        # merging it into the live config, so the GUI can disable activation
        # for a project the running engine can't satisfy. A project with no
        # backing file (or no specifier) is compatible by default.
        required_engine_version: str | None = None
        if project_info.project_file_path is not None:
            config_path = project_info.project_file_path.parent / "griptape_nodes_config.json"
            required_engine_version = self._config_manager.read_config_file_value(
                config_path, REQUIRES_ENGINE_KEY, default=None
            )
        engine_version_reason = engine_version_failure_detail(required_engine_version)

        # Where this project's files and libraries actually land. Both stay None for an entry with no
        # backing file (the system defaults), which declares nothing and is never activated. A path
        # is also None when the project declares it but the declaration cannot be resolved (a FLAWED
        # load) -- the validation problems on this entry carry the reason.
        workspace_dir: str | None = None
        libraries_root: str | None = None
        if project_info.project_file_path is not None:
            effective_paths = await self._effective_paths_for_project(
                project_info.project_file_path, project_info.template, id_index
            )
            if effective_paths.workspace_dir is not None:
                workspace_dir = str(effective_paths.workspace_dir)
            if effective_paths.libraries_root is not None:
                libraries_root = str(effective_paths.libraries_root)

        return ProjectTemplateInfo(
            project_id=project_id,
            validation=project_info.validation,
            name=project_info.template.name,
            project_file_path=(
                str(project_info.project_file_path) if project_info.project_file_path is not None else None
            ),
            parent_project_id=resolved_parent_id,
            engine_version_compatible=engine_version_reason is None,
            required_engine_version=required_engine_version,
            current_engine_version=engine_version,
            engine_version_reason=engine_version_reason,
            workspace_dir=workspace_dir,
            libraries_root=libraries_root,
        )

    @handles(GetSituationRequest)
    def on_get_situation_request(
        self, request: GetSituationRequest
    ) -> GetSituationResultSuccess | GetSituationResultFailure:
        """Get the complete situation template for a specific situation.

        Returns the full SituationTemplate including macro and policy.

        Flow:
        1. Select the project (request.project_id; None = current)
        2. Get template from the selected project
        3. Get situation from template
        4. Return complete SituationTemplate
        """
        project_info = self.project_info_for_request(request.project_id)
        if project_info is None:
            return GetSituationResultFailure(
                result_details=f"Attempted to get situation '{request.situation_name}'. Failed because {_project_selection_failure(request.project_id)}",
            )

        template = project_info.template

        situation = template.situations.get(request.situation_name)
        if situation is None:
            return GetSituationResultFailure(
                result_details=f"Attempted to get situation '{request.situation_name}'. Failed because situation not found",
            )

        return GetSituationResultSuccess(
            situation=situation,
            result_details=f"Successfully retrieved situation '{request.situation_name}'. Macro: {situation.macro}, Policy: create_dirs={situation.policy.create_dirs}, on_collision={situation.policy.on_collision}",
        )

    @handles(GetPathForMacroRequest)
    def on_get_path_for_macro_request(
        self, request: GetPathForMacroRequest, workflow: WorkflowRuntime | None = None
    ) -> GetPathForMacroResultSuccess | GetPathForMacroResultFailure:
        """Resolve the request's macro for `workflow`, which `{workflow_dir}` and `{workflow_name}` need."""
        return self._resolve_path_for_macro(request, workflow)

    def get_path_for_macro_in(self, workflow: WorkflowRuntime | None, request: GetPathForMacroRequest) -> ResultPayload:
        """Resolve `request` through dispatch for `workflow`, for engine code that holds the workflow it resolves for.

        Dispatched, so the request's `failure_log_level` and the pre-dispatch hooks apply. With no
        workflow, the request is unaddressed and resolves for its caller's workflow, if any.
        """
        if workflow is None:
            return self.engine.handle_request(request)
        return workflow.handle_request(request)

    def _resolve_path_for_macro(  # noqa: C901, PLR0911, PLR0912, PLR0915
        self, request: GetPathForMacroRequest, workflow: WorkflowRuntime | None
    ) -> GetPathForMacroResultSuccess | GetPathForMacroResultFailure:
        """Resolve ANY macro schema with variables to final Path.

        `{workflow_dir}` and `{workflow_name}` answer for `workflow`, and cannot resolve when there is
        none.

        Flow:
        1. Select the project (request.project_id; None = current)
        2. Apply derivation rules to inject derived variables (e.g. file_extension_directory)
        3. Get variables from ParsedMacro.get_variables()
        4. For each variable:
           - If in directories dict → resolve directory, add to resolution bag
           - Else if in user_supplied_vars → use user value
           - If in BOTH → ERROR: RESERVED_NAME_COLLISION
           - Else → collect as missing
        5. If any missing → ERROR: MISSING_REQUIRED_VARIABLES
        6. Resolve macro with complete variable bag
        7. Return resolved Path
        """
        project_info = self.project_info_for_request(request.project_id)
        if project_info is None:
            return GetPathForMacroResultFailure(
                failure_reason=PathResolutionFailureReason.MACRO_RESOLUTION_ERROR,
                result_details=f"Attempted to resolve macro path. Failed because {_project_selection_failure(request.project_id)}",
            )

        template = project_info.template

        # Apply derivation rules centrally so every caller of GetPathForMacroRequest
        # gets derived variables (e.g. file_extension_directory) without duplicating
        # the pre-pass at each call site. Rules that can't fire (missing inputs,
        # unreferenced output) abstain silently, so plain macros pass through unchanged.
        resolved_macro_path = apply_derivation_rules(
            MacroPath(request.parsed_macro, request.variables),
            DERIVATION_RULES,
            lambda nested_request: self._resolve_path_for_macro(nested_request, workflow),
        )
        effective_variables: MacroVariables = resolved_macro_path.variables

        variable_infos = request.parsed_macro.get_variables()
        directory_names = set(template.directories.keys())
        user_provided_names = set(effective_variables.keys())

        # Check for directory/user variable name conflicts
        conflicting = directory_names & user_provided_names
        if conflicting:
            return GetPathForMacroResultFailure(
                failure_reason=PathResolutionFailureReason.RESERVED_NAME_COLLISION,
                conflicting_variables=conflicting,
                result_details=f"Attempted to resolve macro path. Failed because variables conflict with directory names: {', '.join(sorted(conflicting))}",
            )

        resolution_bag: MacroVariables = {}
        # Directories and project env vars may reference each other, builtins, or shell
        # env vars via inner macros (e.g. `watch_output: "{watch_folder}/outputs"`).
        # A shared resolver caches results across both sources so nested references
        # don't re-parse or re-evaluate the same path_macro twice per request.
        resolver = self._build_variable_resolver(template, project_info, workflow)

        for var_info in variable_infos:
            var_name = var_info.name

            if var_name in directory_names:
                try:
                    resolution_bag[var_name] = resolver.resolve_directory(var_name)
                except MacroResolutionError as e:
                    return GetPathForMacroResultFailure(
                        failure_reason=PathResolutionFailureReason.MACRO_RESOLUTION_ERROR,
                        missing_variables=e.missing_variables,
                        result_details=f"Attempted to resolve macro path. Failed to resolve directory '{var_name}': {e}",
                    )
            elif var_name in user_provided_names:
                resolution_bag[var_name] = effective_variables[var_name]

        # Merge builtins for every referenced builtin name. Shared helper enforces
        # the "no silent override of builtins" policy: caller-supplied values that
        # conflict with project-derived builtins are reported as conflicts.
        referenced_names = {vi.name for vi in variable_infos}
        builtin_resolution = self._resolve_builtins_into_bag(resolution_bag, referenced_names, project_info, workflow)
        # A required builtin we couldn't resolve is a hard failure; an optional
        # one is silently skipped (the macro won't render it). Surface the
        # underlying exception text so users can tell which precondition is missing.
        for var_info in variable_infos:
            unavailable_reason = builtin_resolution.unavailable.get(var_info.name)
            if unavailable_reason is None:
                continue
            if var_info.is_required:
                return GetPathForMacroResultFailure(
                    failure_reason=PathResolutionFailureReason.MACRO_RESOLUTION_ERROR,
                    result_details=f"Attempted to resolve macro path. Failed because builtin variable '{var_info.name}' cannot be resolved: {unavailable_reason}",
                )
            # Logged for the same reason as the equivalent degradation in
            # ProjectVariableResolver._resolve_macro_string: the degraded result is a
            # PLAUSIBLE path, not an obviously broken one. Dropping `{workflow_dir}` from
            # `{workflow_dir?:/}outputs` relocates writes and reads from the workflow's folder
            # to the workspace root, and without this line the only symptom is media that
            # resolves to a file which was never written there.
            logger.warning(
                "Optional builtin '%s' could not be resolved while resolving macro '%s'; "
                "dropping it from the path (%s)",
                var_info.name,
                request.parsed_macro.template,
                unavailable_reason,
            )
        if builtin_resolution.conflicts:
            return GetPathForMacroResultFailure(
                failure_reason=PathResolutionFailureReason.RESERVED_NAME_COLLISION,
                conflicting_variables=builtin_resolution.conflicts,
                result_details=f"Attempted to resolve macro path. Failed because cannot override builtin variables: {', '.join(sorted(builtin_resolution.conflicts))}",
            )

        # Project env vars fill any remaining referenced variable names. Precedence (high to
        # low): builtins > directories > caller-supplied > project env > shell env. Project
        # env values are recursively resolved (may reference builtins, directories, other
        # project env vars, or shell env vars) before being placed into the resolution bag.
        # Env keys that collide with a directory name or builtin AND are referenced by this
        # macro are rejected as RESERVED_NAME_COLLISION so users don't silently shadow core
        # resolution state.
        referenced_var_names = {v.name for v in variable_infos}
        project_env = template.environment
        env_collisions = set(project_env) & (directory_names | BUILTIN_VARIABLES) & referenced_var_names
        if env_collisions:
            return GetPathForMacroResultFailure(
                failure_reason=PathResolutionFailureReason.RESERVED_NAME_COLLISION,
                conflicting_variables=env_collisions,
                result_details=f"Attempted to resolve macro path. Failed because project environment variables collide with directory or builtin names: {', '.join(sorted(env_collisions))}",
            )
        # Stored project variables (user-defined, from the project definition) fill
        # referenced names not already claimed. Precedence (high to low): builtins >
        # directories > caller-supplied > stored project variables > project env >
        # shell env. Computed names can't appear here (creation reserves them), so no
        # collision pass is needed — an earlier claim in the bag simply wins. Only
        # consulted when a referenced name is still unclaimed.
        unclaimed_names = {v.name for v in variable_infos if v.name not in resolution_bag}
        if unclaimed_names:
            stored_substitutable = _substitutable_stored_values(
                self.engine.variables_manager.stored_project_variable_values(project_info.project_id)
            )
            for var_name in unclaimed_names & set(stored_substitutable):
                resolution_bag[var_name] = stored_substitutable[var_name]

        env_needed = {v.name for v in variable_infos if v.name not in resolution_bag and v.name in project_env}
        for var_name in env_needed:
            try:
                resolution_bag[var_name] = resolver.resolve_env(var_name)
            except MacroResolutionError as e:
                return GetPathForMacroResultFailure(
                    failure_reason=PathResolutionFailureReason.MACRO_RESOLUTION_ERROR,
                    missing_variables=e.missing_variables,
                    result_details=f"Attempted to resolve macro path. Failed to resolve project environment variable '{var_name}': {e}",
                )

        # Shell environment is the final fallback, below project env. Lets authors reference
        # any var set in their shell ({HOME}, {USER}, etc.) without declaring it in project.yml.
        # Reserved names (builtins/directories) silently win: shells have hundreds of vars and
        # we can't police accidental shadowing.
        for var_info in variable_infos:
            var_name = var_info.name
            if var_name in resolution_bag:
                continue
            shell_value = os.environ.get(var_name)
            if shell_value is not None:
                resolution_bag[var_name] = shell_value

        # Apply the caller's unresolved-sequence-slot behavior BEFORE the
        # required-vars check, since START_AT_ZERO / START_AT_ONE / RENDER_SEQUENCE_PATTERN
        # all satisfy an otherwise-missing required `{###}` slot. The write path
        # (default FAIL) is untouched — a missing sequence slot falls through
        # to MISSING_REQUIRED_VARIABLES so `on_write_file_request`'s seed step
        # can auto-allocate the first index.
        sequence_segment = _find_unresolved_sequence_segment(request.parsed_macro.segments, resolution_bag)
        rewritten_segments: list[ParsedSegment] | None = None
        if sequence_segment is not None:
            match request.unresolved_sequence_slot_behavior:
                case UnresolvedSequenceSlotBehavior.FAIL:
                    # Default write-path contract — fall through to MISSING_REQUIRED_VARIABLES
                    # below so on_write_file_request's seed step can auto-allocate the first index.
                    pass
                case UnresolvedSequenceSlotBehavior.RENDER_SEQUENCE_PATTERN:
                    # Substitute a static pattern segment so SequenceFormat.apply
                    # never runs on the sentinel. Presentation-only output.
                    sequence_format = next(
                        (spec for spec in sequence_segment.format_specs if isinstance(spec, SequenceFormat)),
                        None,
                    )
                    if sequence_format is not None:
                        pattern = sequence_format.render_pattern()
                        rewritten_segments = [
                            ParsedStaticValue(text=pattern) if seg is sequence_segment else seg
                            for seg in request.parsed_macro.segments
                        ]
                case UnresolvedSequenceSlotBehavior.START_AT_ZERO:
                    resolution_bag[SEQUENCE_VARIABLE_NAME] = 0
                case UnresolvedSequenceSlotBehavior.START_AT_ONE:
                    resolution_bag[SEQUENCE_VARIABLE_NAME] = 1
                case _:
                    msg = (
                        f"Attempted to resolve macro path. Failed because unresolved_sequence_slot_behavior "
                        f"{request.unresolved_sequence_slot_behavior!r} is not a recognized "
                        f"UnresolvedSequenceSlotBehavior value; add a case for it above when introducing a new one."
                    )
                    raise ValueError(msg)

        required_vars = {v.name for v in variable_infos if v.is_required}
        provided_vars = set(resolution_bag.keys())
        if rewritten_segments is not None:
            # Segment-level substitution satisfies the sequence slot without
            # touching the resolution bag, so exempt it from the missing check.
            provided_vars = provided_vars | {SEQUENCE_VARIABLE_NAME}
        missing = required_vars - provided_vars

        if missing:
            return GetPathForMacroResultFailure(
                failure_reason=PathResolutionFailureReason.MISSING_REQUIRED_VARIABLES,
                missing_variables=missing,
                result_details=f"Attempted to resolve macro path. Failed because missing required variables: {', '.join(sorted(missing))}",
            )

        try:
            # RENDER_SEQUENCE_PATTERN rewrote the sequence-slot segment to a static ``###`` string.
            # We can't route that through ParsedMacro.resolve because the resolver would still run
            # SequenceFormat.apply on the slot's variable — apply() only accepts digits and would raise
            # on ``###``. Instead, feed the rewritten segment list directly to partial_resolve, which
            # walks segments without re-applying format specs to already-substituted static values.
            if rewritten_segments is not None:
                partial = partial_resolve(
                    request.parsed_macro.template,
                    rewritten_segments,
                    resolution_bag,
                    self._secrets_manager,
                )
                resolved_string = partial.to_string()
            else:
                resolved_string = request.parsed_macro.resolve(resolution_bag, self._secrets_manager)
        except MacroResolutionError as e:
            if e.failure_reason == MacroResolutionFailureReason.MISSING_REQUIRED_VARIABLES:
                path_failure_reason = PathResolutionFailureReason.MISSING_REQUIRED_VARIABLES
            else:
                path_failure_reason = PathResolutionFailureReason.MACRO_RESOLUTION_ERROR

            return GetPathForMacroResultFailure(
                failure_reason=path_failure_reason,
                missing_variables=e.missing_variables,
                result_details=f"Attempted to resolve macro path. Failed because macro resolution error: {e}",
            )

        resolved_path = Path(resolved_string)

        # Make absolute path by resolving against the workspace directory.
        # resolve_file_path handles ~, env vars, and absolute paths in addition to relative paths.
        workspace_path = self._config_manager.workspace_path
        absolute_path = resolve_file_path(resolved_string, workspace_path)

        return GetPathForMacroResultSuccess(
            resolved_path=resolved_path,
            absolute_path=absolute_path,
            result_details=f"Successfully resolved macro path. Result: {resolved_path}",
        )

    # Keys we refuse to silently clobber. Users can still set them from their
    # project.yml, but we emit a warning so overrides are visible in logs.
    _DANGEROUS_ENV_KEYS: frozenset[str] = frozenset({"PATH", "HOME", "PYTHONPATH", "LD_LIBRARY_PATH"})

    def get_pre_project_environ(self) -> dict[str, str]:
        """Return a copy of os.environ with the active project's env mutations reverted.

        A worker is spawned by the orchestrator, which has already applied its current
        project's environment to os.environ. Inheriting that polluted environ would make
        the worker snapshot a baseline that already contains project A's values, so on a
        later switch to project B the worker could not unset the keys project A added.
        Spawning with this reconstructed pre-project environ gives the worker the same
        clean baseline a freshly launched engine would have. Does not mutate os.environ.
        """
        base = dict(os.environ)
        for key, original in self._applied_env_snapshot.items():
            if original is None:
                base.pop(key, None)
            else:
                base[key] = original
        return base

    def _restore_project_env(self) -> None:
        """Revert any os.environ entries mutated by the currently-active project."""
        for key, original in self._applied_env_snapshot.items():
            if original is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = original
        self._applied_env_snapshot = {}

    def _apply_project_env(self, project_info: ProjectInfo) -> None:
        """Apply template.environment to os.environ, snapshotting originals for later restore.

        Env values are recursively resolved before being written to os.environ. Each value that
        fails to resolve (it requires `{workflow_dir}` or `{workflow_name}`, which no process-wide
        value can use, or it forms a cycle) is skipped with a warning, and the rest are applied.
        """
        resolved_env = self._resolve_project_env_values(project_info.template, project_info)
        for key, value in resolved_env.items():
            if key in self._DANGEROUS_ENV_KEYS:
                logger.warning("Project template is overriding sensitive environment variable '%s'", key)
            self._applied_env_snapshot[key] = os.environ.get(key)
            os.environ[key] = value

    def _resolve_project_env_values(self, template: ProjectTemplate, project_info: ProjectInfo) -> dict[str, str]:
        """Recursively resolve each entry in template.environment to a final string, skipping any that fail.

        Returns the values that resolved, with a warning logged for each one that did not. See
        `ProjectVariableResolver` for the recursion and reference-lookup rules.
        """
        # Applied to the whole process, so no workflow's folder or name may leak into it.
        resolver = self._build_variable_resolver(template, project_info, None)
        for key in template.environment:
            try:
                resolver.resolve_env(key)
            except MacroResolutionError as e:
                logger.warning("Project environment variable '%s' was not applied because %s", key, e)
        return dict(resolver.env_resolved)

    def _build_variable_resolver(
        self, template: ProjectTemplate, project_info: ProjectInfo, workflow: WorkflowRuntime | None
    ) -> ProjectVariableResolver:
        """Build a resolver that recursively resolves directories and env vars for this project.

        Workflow builtins answer for `workflow`, or cannot resolve when there is none.
        """
        return ProjectVariableResolver(
            template=template,
            get_builtin=lambda name: self._get_builtin_variable_value(name, project_info, workflow),
            secrets_manager=self._secrets_manager,
        )

    async def resolve_provisioning_config_dirs(self, project_id: str) -> _ProvisioningConfigDirs | None:
        """Resolve the project-adjacent and workspace dirs for a provisioning preview.

        Looks up `project_id` verbatim as the registry key, the same way
        on_set_current_project_request does: the id is opaque and must NOT be
        canonicalized, or a GUID (or custom string) would be treated as a relative
        path against the CWD and miss the registry. Legacy projects whose id is a
        canonical path string were already canonicalized at load time, so a verbatim
        lookup still hits. Finds the loaded file-backed project, then decides its
        workspace dir + override bit via _decide_workspace_from_disk -- the SAME disk
        resolver activation uses -- so the previewed workspace cannot diverge from what
        activation applies even when an ancestor is registered but not loaded. Returns
        None when the project is not loaded or has no backing file, mirroring
        get_loaded_project_dir's "nothing to preview" contract -- and when the workspace decision is
        blocked by an ancestor's unresolvable declared workspace_dir, since a preview computed from
        the fallback would describe a plan activation refuses. Mutates no config state.
        """
        project_info = self._successfully_loaded_project_templates.get(project_id)
        if project_info is None:
            return None
        if project_info.project_file_path is None:
            return None

        project_file_path = project_info.project_file_path
        project_dir = project_file_path.parent
        project_config = self._config_manager.read_config_file(project_dir / "griptape_nodes_config.json")
        env_config = self._config_manager.read_env_config()
        template_workspace_dir = self._resolve_template_workspace_dir(
            project_info.template.workspace_dir, project_file_path
        )
        id_index = await self._build_unloaded_id_index()
        decision = await self._decide_workspace_from_disk(
            project_file_path, project_config, env_config, template_workspace_dir, id_index
        )
        if decision.blocked_reason is not None:
            return None
        return _ProvisioningConfigDirs(
            project_dir=project_dir,
            workspace_dir=decision.workspace_dir,
            apply_override=decision.apply_override,
        )

    async def resolve_workspace_dir_for_project_id(self, project_id: str) -> Path | None:
        """Resolve the workspace directory a project would use WITHOUT loading it.

        Mirrors what activation's decide_workspace produces, but works for a project absent from
        the live registry. The id is resolved to a file path by an index that prefers the live
        registry and falls back to a read-only disk scan of projects_to_register (see
        _build_unloaded_id_index); a legacy id that is itself a canonical project file path is
        accepted directly. Returns None when the id resolves to no readable project file, matching
        resolve_provisioning_config_dirs' "nothing to resolve" contract -- and also when the
        project's own workspace_dir is declared but cannot be resolved (a FLAWED project), because
        the fall-through answer would be a location the project never named and activation will
        refuse. The GUI treats null as "no hint to show", which is the honest display for both.

        Branches 0-3 and 4-result/5 are computed by the same _decide_workspace_pre/post_inheritance
        helpers decide_workspace uses, so they cannot drift. The template's own workspace_dir (branch
        0, highest priority) is read from this project's overlay on disk rather than a loaded
        template, so it resolves without loading the project. Only branch 4 also differs: the parent
        chain is walked offline from disk (_inherit_workspace_from_parents_offline), reading each
        ancestor's overlay rather than its loaded template, so resolving a parent's workspace never
        forces that parent to be loaded/enabled. Parents are guaranteed to be registered
        (projects_to_register), which is what _build_unloaded_id_index relies on to map their ids to
        paths; they need not be loaded for this to work.

        The returned path is decide_workspace's selected workspace directory (the workspace-config
        layer source), expanded and resolved the way ConfigManager.set_workspace_override resolves
        it. Consistent with resolve_provisioning_config_dirs, it is the decision dir; it does not
        replay the unpinned branch-3 config-merge re-point the live config merge would apply.
        """
        id_index = await self._build_unloaded_id_index()
        project_file_path = self._project_file_path_for_id(project_id, id_index)
        if project_file_path is None:
            return None

        project_config = self._config_manager.read_config_file(project_file_path.parent / "griptape_nodes_config.json")
        env_config = self._config_manager.read_env_config()

        # Read this project's own overlay (read-only, no status recording) to source its
        # workspace_dir field for branch 0, so an unloaded project still honors a declared workspace.
        template_workspace_dir: str | None = None
        own_overlay_load = await self._read_overlay(project_file_path, record_status=False)
        if not isinstance(own_overlay_load, LoadProjectTemplateResultFailure):
            _, own_overlay = own_overlay_load
            workspace_resolution = self._resolve_template_path_field(
                own_overlay.workspace_dir, project_file_path, "workspace_dir"
            )
            if workspace_resolution.is_unresolvable:
                return None
            if workspace_resolution.path is not None:
                template_workspace_dir = str(workspace_resolution.path)

        decision = await self._decide_workspace_from_disk(
            project_file_path, project_config, env_config, template_workspace_dir, id_index
        )
        if decision.blocked_reason is not None:
            return None
        return self._resolve_workspace_dir(decision.workspace_dir)

    async def _decide_workspace_from_disk(
        self,
        project_file_path: Path,
        project_config: dict,
        env_config: dict,
        template_workspace_dir: str | None,
        id_index: dict[str, Path],
    ) -> WorkspaceDecision:
        """Decide a project's workspace dir + override bit, resolving branch 4 from disk.

        The disk-walking analogue of decide_workspace: branches 0-3 (the explicit, non-inherited
        sources) and branch 5 (global default) are computed by the SAME
        _decide_workspace_pre/post_inheritance helpers the live path uses, so they cannot drift.
        Only branch 4 (parent-chain inheritance) differs: it walks the chain offline via
        _inherit_workspace_from_parents_offline rather than the live registry, so a child's
        inherited workspace is identical whether or not its parent is loaded. The offline
        id-index is seeded from the live registry first, so this is a strict superset of the
        live walk and produces the same result when the whole chain is loaded.

        Returns the full WorkspaceDecision (path + apply_override) BEFORE the final
        expand/resolve, so callers apply set_workspace_override or _resolve_workspace_dir as
        they already do.
        """
        pre_inheritance = self._decide_workspace_pre_inheritance(
            project_file_path, project_config, env_config, template_workspace_dir
        )
        if pre_inheritance is not None:
            return pre_inheritance

        lookup = await self._inherit_workspace_from_parents_offline(project_file_path, id_index)
        if lookup.incomplete_reason is not None:
            logger.warning(
                "Could not inherit a workspace for project '%s' from its parent chain (%s). "
                "Falling back to the global default workspace.",
                project_file_path,
                lookup.incomplete_reason,
            )
        decision = self._decide_workspace_post_inheritance(project_file_path, lookup.value)
        if lookup.unresolvable_declaration:
            # An ancestor DECLARED a workspace the engine cannot resolve. The fallback decision is
            # still carried for display-only callers, but activation must refuse it (blocked_reason)
            # rather than adopt a workspace the chain never named.
            return WorkspaceDecision(
                workspace_dir=decision.workspace_dir,
                apply_override=decision.apply_override,
                blocked_reason=lookup.incomplete_reason,
                pin_supplied_by_config=decision.pin_supplied_by_config,
            )
        return decision

    async def _decide_libraries_root_from_disk(
        self, project_file_path: Path, template_libraries_dir: str | None, id_index: dict[str, Path]
    ) -> LibrariesRootDecision:
        """Decide a project's libraries root, resolving parent inheritance from disk.

        Disk-walking analogue of decide_libraries_root: branch 0 (own libraries_dir, passed in
        already resolved) is unchanged, and branch 1 (nearest ancestor's libraries_dir) walks the
        chain offline via _inherit_libraries_dir_from_parents_offline rather than the live registry,
        so a child's shared libraries/ tree is identical whether or not its parent is loaded. A None
        libraries_root means no libraries_dir is declared anywhere in the chain (caller falls back
        to the workspace-relative default).

        An ENVIRONMENTAL chain break (an ancestor file moved or made unreadable after the
        descendants were registered, a missing parent, a cycle) still falls back to the
        workspace-relative default -- activation has to pick SOMETHING to run with -- but it says so
        in the log. A FLAWED ancestor whose DECLARED libraries_dir cannot be resolved instead sets
        `blocked_reason`: the chain names a location the engine cannot honor, so activation refuses
        the descendant rather than install into a fallback the chain never named.
        """
        if template_libraries_dir is not None:
            return LibrariesRootDecision(libraries_root=Path(template_libraries_dir))
        lookup = await self._inherit_libraries_dir_from_parents_offline(project_file_path, id_index)
        if lookup.unresolvable_declaration:
            return LibrariesRootDecision(libraries_root=None, blocked_reason=lookup.incomplete_reason)
        if lookup.incomplete_reason is not None:
            logger.warning(
                "Could not inherit a libraries root for project '%s' from its parent chain (%s). "
                "Falling back to the workspace-relative libraries directory.",
                project_file_path,
                lookup.incomplete_reason,
            )
        if lookup.value is not None:
            return LibrariesRootDecision(libraries_root=Path(lookup.value))
        return LibrariesRootDecision(libraries_root=None)

    def _resolve_workspace_dir(self, workspace_dir: Path) -> Path:
        """Expand and resolve a decided workspace dir the way ConfigManager.set_workspace_override does."""
        return Path(workspace_dir).expanduser().resolve()

    async def _build_unloaded_id_index(self) -> dict[str, Path]:
        """Build a read-only project-id -> file-path index spanning loaded and registered projects.

        Mirrors the boot pre-pass in _load_registered_projects (id -> canonical path), but persists
        nothing and is safe to call at runtime. The loaded-template registry is seeded first so an
        already-loaded project resolves without a disk read; projects_to_register entries are then
        scanned from disk (directories expanded with find_files_recursive, the same way
        _load_projects_from_directory discovers files) and indexed only when an overlay declares an
        id. This disk scan is what lets a registered-but-unloaded parent map its id to a path without
        loading it. Loaded-template entries win over disk-scanned ones for the same id.
        """
        id_index: dict[str, Path] = {
            pid: info.project_file_path
            for pid, info in self._successfully_loaded_project_templates.items()
            if info.project_file_path is not None
        }

        registered_entries: list[str | dict | PerPlatformProjectPath] = (
            self._config_manager.get_config_value(PROJECTS_TO_REGISTER_KEY, default=[]) or []
        )
        resolved_paths = self._resolve_registered_entry_paths(registered_entries)
        directory_paths = [path for path in resolved_paths if path.is_dir()]
        file_paths = [path for path in resolved_paths if not path.is_dir()]
        # Canonicalize directory-discovered files the same way _load_projects_from_directory does, so
        # their paths collide with registry paths under the path-identity comparisons used downstream.
        for directory in directory_paths:
            discovered = await find_files_recursive(
                directory, WORKSPACE_PROJECT_FILE, max_depth=self.engine.config_manager.discovery_max_depth
            )
            file_paths.extend(canonicalize_for_identity(path) for path in discovered)

        for canonical_path in file_paths:
            read_load = await self._read_overlay(canonical_path, record_status=False)
            if isinstance(read_load, LoadProjectTemplateResultFailure):
                continue
            _, overlay = read_load
            if overlay.id is not None and overlay.id not in id_index:
                id_index[overlay.id] = canonical_path

        return id_index

    async def _inherit_workspace_from_parents_offline(
        self, project_file_path: Path, id_index: dict[str, Path]
    ) -> AncestorValueLookup:
        """Offline analogue of _inherit_workspace_from_parents: walk the parent chain from disk.

        Resolves an ancestor's workspace without forcing that ancestor to be loaded/enabled. The
        chain traversal, cycle guard, and single per-node overlay read live in the shared
        _nearest_ancestor_value_offline; only the per-node probe is supplied here. Each ancestor is
        probed the same way (and in the same precedence) as the live walk: its workspace_dir template
        field first (from the overlay, resolved against the ancestor's dir), then its
        project_workspaces override, then its adjacent config. The walk begins at the parent: the
        starting project's own explicit sources are handled by _decide_workspace_pre_inheritance.

        Because the shared walker requires each node's overlay to be readable to stay on the chain, an
        ancestor whose project YAML is unreadable ends the walk even if it declares a workspace via a
        project_workspaces override or adjacent config. That case comes back as an
        `incomplete_reason` rather than a bare miss, so the caller can log that it is falling back to
        the global default without a complete picture instead of implying the default was chosen
        because the chain genuinely declared nothing.
        """
        project_workspaces = self._config_manager.get_config_value(
            "project_workspaces",
            config_source="user_config",
            default={},
        )

        def probe(node_path: Path, overlay: ProjectOverlayData) -> ResolvedProjectPath:
            # The ancestor's workspace_dir template field (branch 0) wins, mirroring how the ancestor
            # would resolve its own workspace as the active project; the overlay was already read by
            # the walker to follow the parent link, so the field is free to read here. Falls through
            # to the ancestor's project_workspaces override / adjacent config only when the field is
            # genuinely UNSET. A set-but-unresolvable field (a FLAWED ancestor) is returned as-is so
            # the walker reports a break in the chain: falling through would inherit a
            # lower-precedence source in place of the workspace the ancestor actually named.
            template_resolution = self._resolve_template_path_field(overlay.workspace_dir, node_path, "workspace_dir")
            if template_resolution.path is not None or template_resolution.is_unresolvable:
                return template_resolution
            explicit_workspace = self._resolve_node_explicit_workspace(node_path, project_workspaces)
            if explicit_workspace is not None:
                return ResolvedProjectPath(
                    path=Path(explicit_workspace),
                    unresolved_variables=[],
                    macro_tokens=[],
                )
            return template_resolution

        return await self._nearest_ancestor_value_offline(project_file_path, id_index, probe)

    def _resolve_parent_id_to_path(self, parent_id: ProjectID, id_index: dict[str, Path]) -> Path | None:
        """Map a reduced parent id to a project file path for the offline walk, or None if unresolvable.

        A parent_project_id (or a legacy path that hit the index) maps through id_index. An
        unregistered legacy parent_project_path reduces to its canonical path string, which is itself
        the parent file path -- follow it directly from disk rather than failing closed, since the
        whole point of the offline walk is to not require the parent to be loaded.
        """
        indexed_path = id_index.get(parent_id)
        if indexed_path is not None:
            return indexed_path

        parent_path_candidate = Path(parent_id)
        if not parent_path_candidate.is_file():
            return None
        return parent_path_candidate

    async def resolve_libraries_root_for_project_id(self, project_id: str) -> Path | None:
        """Resolve the EXPLICIT libraries root a project would use WITHOUT loading it, or None.

        Offline analogue of decide_libraries_root's declaring rungs: the project's own libraries_dir
        (branch 0, read from its on-disk overlay so an unloaded project still honors it), then the
        nearest ancestor that declares one (branch 1, walked from disk so an unloaded parent still
        counts). Both rungs run through _decide_libraries_root_from_disk, the same code activation
        uses, so the two cannot state different paths.

        None means "no explicit libraries_dir applies here" -- nothing in the chain declares one, or
        the id resolves to no readable project file. Callers that need a directory to install into
        supply the workspace-relative default themselves; the provisioning preview does exactly that
        from the merged config it already holds, which is what keeps its SKIP/INSTALL/OVERWRITE plan
        matching what activation reconciles. _effective_paths_for_project is the caller that wants the
        fully-defaulted answer.

        None ALSO covers a project whose own libraries_dir is declared but cannot be resolved (a
        FLAWED load): reporting the inherited or default location for it would substitute a place
        the project never named. A caller for whom that distinction matters must gate first, the way
        the provisioning preview gates on unresolvable_declared_path_messages before calling this.

        Builds its own id -> path index. The listing does NOT come through here (it goes through
        _effective_paths_for_project, which wants the fully-defaulted answer), so there is no caller
        with an index to hand over and no reason to accept one until one exists.

        Args:
            project_id: Registry key, or a legacy id that is itself a canonical project file path.
        """
        id_index = await self._build_unloaded_id_index()
        project_file_path = self._project_file_path_for_id(project_id, id_index)
        if project_file_path is None:
            return None

        own_overlay_load = await self._read_overlay(project_file_path, record_status=False)
        if isinstance(own_overlay_load, LoadProjectTemplateResultFailure):
            return None
        _, own_overlay = own_overlay_load

        libraries_resolution = self._resolve_template_path_field(
            own_overlay.libraries_dir, project_file_path, "libraries_dir"
        )
        if libraries_resolution.is_unresolvable:
            return None
        template_libraries_dir = str(libraries_resolution.path) if libraries_resolution.path is not None else None
        libraries_decision = await self._decide_libraries_root_from_disk(
            project_file_path, template_libraries_dir, id_index
        )
        if libraries_decision.blocked_reason is not None:
            return None
        return libraries_decision.libraries_root

    async def _effective_paths_for_project(
        self, project_file_path: Path, template: ProjectTemplate, id_index: dict[str, Path]
    ) -> EffectiveProjectPaths:
        """Resolve the workspace + libraries paths a LOADED project activates with, for the listing.

        Both ladders are walked from disk rather than through the live config, because that is what
        activation itself does for any project declaring a parent
        (_apply_workspace_and_libraries_layers) and because the live path reads the CURRENT project's
        config layers -- which would make the answer for one project depend on which other project
        happens to be open.

        The starting project's own workspace_dir / libraries_dir come from its already-loaded
        template, so only ancestors cost an overlay read. That is safe because both fields are
        own-node fields: ProjectTemplate.merge takes them from the overlay alone and never inherits
        them from the base (see merged_workspace_dir / merged_libraries_dir), so the loaded value is
        this project's own declaration and anchoring it to this project's directory is correct.

        A value is a real path for every resolvable project: each ladder bottoms out in an
        unconditional default. A DECLARED-but-unresolvable field (a FLAWED load) reports None
        instead -- activation refuses such a project, so any path shown for it would be one it will
        never use. The entry's validation problems carry the reason.
        """
        workspace_resolution = self._resolve_template_path_field(
            template.workspace_dir, project_file_path, "workspace_dir"
        )
        libraries_resolution = self._resolve_template_path_field(
            template.libraries_dir, project_file_path, "libraries_dir"
        )

        workspace_dir: Path | None = None
        decision: WorkspaceDecision | None = None
        if not workspace_resolution.is_unresolvable:
            project_config = self._config_manager.read_config_file(
                project_file_path.parent / "griptape_nodes_config.json"
            )
            env_config = self._config_manager.read_env_config()
            template_workspace_dir = str(workspace_resolution.path) if workspace_resolution.path is not None else None
            decision = await self._decide_workspace_from_disk(
                project_file_path, project_config, env_config, template_workspace_dir, id_index
            )
            if decision.blocked_reason is None:
                workspace_dir = self._resolve_workspace_dir(decision.workspace_dir)

        libraries_root: Path | None = None
        if not libraries_resolution.is_unresolvable:
            template_libraries_dir = str(libraries_resolution.path) if libraries_resolution.path is not None else None
            libraries_decision = await self._decide_libraries_root_from_disk(
                project_file_path, template_libraries_dir, id_index
            )
            if libraries_decision.blocked_reason is None:
                libraries_root = libraries_decision.libraries_root
                # The workspace-relative default needs the workspace decision; with an unresolvable
                # workspace_dir there is none, so an undeclared libraries root stays unknown too.
                if libraries_root is None and decision is not None and decision.blocked_reason is None:
                    libraries_root = self._workspace_relative_libraries_root(project_file_path, decision)

        return EffectiveProjectPaths(workspace_dir=workspace_dir, libraries_root=libraries_root)

    def _workspace_relative_libraries_root(self, project_file_path: Path, decision: WorkspaceDecision) -> Path:
        """Compute the nothing-declared libraries default for a target project, offline.

        Resolves `libraries_directory` against the ENGINE's global workspace via
        ConfigManager.default_libraries_root, exactly as the live
        ConfigManager.resolved_libraries_root fallback does. The value is read from the merged view
        the TARGET project would activate with (compute_project_provisioning_config over its own
        project dir and the workspace it decided) rather than the live merged config, so a layer that
        re-points libraries_directory is honored and the answer does not change depending on which
        project happens to be open. That is the same merged view the provisioning preview reads, so
        the two cannot disagree about where an undeclared libraries root lands.

        Takes the caller's already-computed WorkspaceDecision rather than re-deciding, so resolving
        both paths for one project walks its parent chain once.
        """
        project_dir = project_file_path.parent
        merged = self._config_manager.compute_project_provisioning_config(
            project_dir, decision.workspace_dir, apply_override=decision.apply_override
        )
        return self._config_manager.default_libraries_root(get_dot_value(merged, LIBRARIES_DIRECTORY_KEY))

    def _project_file_path_for_id(self, project_id: str, id_index: dict[str, Path]) -> Path | None:
        """Map an opaque project id to its file path for the offline resolvers, or None.

        The id is looked up verbatim in the index (ids must never be parsed as paths), then -- for a
        legacy project whose id IS its canonical file path string -- accepted directly when that path
        is a readable file. Returns None when the id resolves to no project file on disk.
        """
        indexed_path = id_index.get(project_id)
        if indexed_path is not None:
            return indexed_path

        legacy_path_candidate = canonicalize_for_identity(Path(project_id))
        if not legacy_path_candidate.is_file():
            return None
        return legacy_path_candidate

    async def _inherit_libraries_dir_from_parents_offline(
        self, project_file_path: Path, id_index: dict[str, Path]
    ) -> AncestorValueLookup:
        """Offline analogue of _inherit_libraries_dir_from_parents: walk the parent chain from disk.

        Resolves an ancestor's libraries_dir without forcing that ancestor to be loaded/enabled. The
        chain traversal, cycle guard, and single per-node overlay read live in the shared
        _nearest_ancestor_value_offline; only the per-node probe (an ancestor's template libraries_dir,
        read from the overlay the walker already loaded) is supplied here. The walk begins at the
        parent: the starting project's own libraries_dir is handled by branch 0 of the caller.
        """

        def probe(node_path: Path, overlay: ProjectOverlayData) -> ResolvedProjectPath:
            return self._resolve_template_path_field(overlay.libraries_dir, node_path, "libraries_dir")

        return await self._nearest_ancestor_value_offline(project_file_path, id_index, probe)

    async def _nearest_ancestor_value_offline(  # noqa: PLR0911 — each terminal walk state returns its own lookup
        self,
        project_file_path: Path,
        id_index: dict[str, Path],
        probe: Callable[[Path, ProjectOverlayData], ResolvedProjectPath],
    ) -> AncestorValueLookup:
        """Walk the explicit parent chain from disk for the nearest probe hit, reporting completeness.

        Shared skeleton for the offline workspace and libraries inheritance walks, used when a target
        project may not be loaded (e.g. the provisioning preview). Reads each node's overlay from disk
        exactly ONCE, at the top of the loop, and uses it both to reduce the parent link (via the
        shared _reduce_parent_link_to_id) and to probe that node. Each reduced id maps back to a file
        path through `id_index` for a parent_project_id (or a legacy path already indexed), else the
        reduced canonical path is followed directly from disk for an unregistered legacy
        parent_project_path.

        The start project is NOT probed: its own value is handled by the caller's branch 0 / the
        earlier decide_workspace branches, so the walk begins at the parent. A visited id-set guards
        against a cyclic parent chain.

        Crucially, a MISS and an INCOMPLETE PICTURE are reported differently. Both used to collapse to
        None, which callers read as "no ancestor declares one, so use the default" -- turning an
        unreadable ancestor into a confident wrong answer. Now only a chain walked all the way to its
        root reports `incomplete_reason=None`; an ancestor that could not be loaded, a parent id that
        maps to no file, a cycle, and an ancestor whose DECLARED value cannot be resolved (a FLAWED
        overlay reads fine, so the probe sees the broken declaration) each say why they stopped.
        Stepping past an unresolvable declaration would inherit a lower-precedence source in place of
        the one the ancestor actually named.
        """
        file_path_to_id: dict[Path, ProjectID] = {path: pid for pid, path in id_index.items()}

        # Seed the cycle guard with the start project's id (when it has one in the index) so a chain
        # that loops back to the start is detected on the hop into it, mirroring the live walk. A
        # legacy start reachable only by path has no index id; it is left unseeded.
        start_id = file_path_to_id.get(project_file_path)
        visited: set[ProjectID] = {start_id} if start_id is not None else set()

        current_path = project_file_path
        is_start = True
        while True:
            read_load = await self._read_overlay(current_path, record_status=False)
            if isinstance(read_load, LoadProjectTemplateResultFailure):
                if is_start:
                    # The starting project's own YAML is unusable; the caller's own-overlay branch
                    # already reported that, so this is not an ancestor-chain problem.
                    return AncestorValueLookup(value=None, incomplete_reason=None)
                return AncestorValueLookup(
                    value=None,
                    incomplete_reason=f"the parent project '{current_path}' could not be loaded",
                )
            _, overlay = read_load

            if not is_start:
                probed = probe(current_path, overlay)
                if probed.path is not None:
                    return AncestorValueLookup(value=str(probed.path), incomplete_reason=None)
                if probed.is_unresolvable:
                    return AncestorValueLookup(
                        value=None,
                        incomplete_reason=(
                            f"parent project '{current_path}' declares a path that cannot be resolved "
                            f"({self._describe_unresolved_path(probed)})"
                        ),
                        unresolvable_declaration=True,
                    )
            is_start = False

            parent_id = self._reduce_parent_link_to_id(overlay, current_path, file_path_to_id)
            if parent_id is None:
                # The chain ended at its root: nothing usable in it, and nothing hidden from us.
                return AncestorValueLookup(value=None, incomplete_reason=None)
            if parent_id in visited:
                return AncestorValueLookup(
                    value=None,
                    incomplete_reason=f"the parent chain forms a cycle at project '{parent_id}'",
                )
            visited.add(parent_id)

            parent_path = self._resolve_parent_id_to_path(parent_id, id_index)
            if parent_path is None:
                return AncestorValueLookup(
                    value=None,
                    incomplete_reason=f"parent project '{parent_id}' is declared but could not be located on disk",
                )
            current_path = parent_path

    def decide_workspace(
        self,
        project_file_path: Path,
        project_config: dict,
        env_config: dict,
        template_workspace_dir: str | None = None,
    ) -> WorkspaceDecision:
        """Decide a project's workspace dir and override bit read-only, mutating nothing.

        Returns the directory whose griptape_nodes_config.json activation loads as the
        workspace layer, plus whether activation pins it via set_workspace_override.
        Priority, highest first (matching _activate_project's block):

        0. the project template's own workspace_dir field (passed in already resolved to an
           absolute path via _resolve_template_workspace_dir) -> (template dir, apply_override=True)
        1. project_workspaces user-config override, keyed by project ID or path ->
           (override dir, apply_override=True)
        2. workspace_directory from env vars -> (env dir, apply_override=False)
        3. workspace_directory from the project-adjacent config -> (project dir, apply_override=False)
        4. the nearest ancestor's resolved workspace, walking the explicit parent-project chain ->
           (ancestor workspace, apply_override=True)
        5. the global configured workspace_directory, else the project's own directory (auto-default)
           -> (configured root or project dir, apply_override=True)

        `template_workspace_dir` is the highest-priority source: a project that declares its own
        workspace_dir beats the per-user project_workspaces mapping and the env var. The caller
        resolves the (possibly per-platform, possibly relative) raw field to an absolute path before
        passing it, so this method and the offline resolver share the branch verbatim. None must mean
        the field was ABSENT and nothing more: a declared value that cannot produce a path loads as
        FLAWED, and every path to this ladder gates on that first (activation via
        unresolvable_declared_path_messages, the offline resolvers and the listing via
        `is_unresolvable`), so branch 0 is skipped only when the project genuinely declares no
        workspace of its own.

        Branch 4 walks the project's explicit parent chain (parent_project_id / legacy
        parent_project_path, resolved through the registry) and inherits the first ancestor that
        resolves a workspace via its own override mapping or project-adjacent config. This makes a
        derived project with no workspace of its own inherit its parent's workspace instead of
        treating its own subdir as a fresh workspace (which would resolve libraries_directory to an
        empty libraries/ tree and wrongly prompt to reinstall already downloaded libraries). It only
        fires when no explicit workspace was named above, so a project-adjacent workspace_directory
        (branch 3) still wins and a sidecar config remains a full opt-out at every level of the
        chain. See _inherit_workspace_from_parents.

        Branch 5's global default is unconditional: when the chain is exhausted with no ancestor
        workspace, the configured workspace_directory is used regardless of where the project file
        sits on disk, so an imported standalone project with no ancestor workspace adopts the global
        workspace. The final own-directory fallback only fires when workspace_directory is unset in
        both config layers; in a real engine the Settings default always populates default_config, so
        this is a defensive path exercised only by tests that mock both layers to None.

        `apply_override` is True only for the override-mapping, parent-inheritance, and global-default
        branches, because those are the cases where activation calls set_workspace_override. For env
        or project-adjacent workspace_directory, activation leaves the override unset so the
        workspace config layer can re-point the final workspace_path; a forced override
        would mask that. Both _activate_project (live) and the provisioning preview drive
        off this one decision, so the previewed library/engine_version plan and what
        reconcile_libraries_from_config actually does cannot drift.

        Branches 1-3 and 4-result/5 are factored into _decide_workspace_pre_inheritance and
        _decide_workspace_post_inheritance so resolve_workspace_dir_for_project_id (which resolves an
        unloaded project) shares them verbatim, differing only in how `inherited` is produced (the
        live registry walk here vs. an offline disk walk there).
        """
        pre_inheritance = self._decide_workspace_pre_inheritance(
            project_file_path, project_config, env_config, template_workspace_dir
        )
        if pre_inheritance is not None:
            return pre_inheritance

        inherited = self._inherit_workspace_from_parents(project_file_path)
        return self._decide_workspace_post_inheritance(project_file_path, inherited)

    def _resolve_template_path_field(
        self, raw: str | PerPlatformProjectPath | None, project_file_path: Path, field_name: str
    ) -> ResolvedProjectPath:
        """Resolve a template's raw workspace_dir/libraries_dir field, reporting WHY it failed.

        Reduces a per-platform mapping to the active platform's value, then hands the value to the
        shared resolve_project_path_field, which expands `~` and shell environment variables BEFORE
        deciding relative-vs-absolute and anchors a still-relative path to the DECLARING project's
        directory. Mirrors how parent_project_path is resolved (_resolve_parent_chain), so all three
        path fields treat relative paths and variables identically.

        This is the single source of truth for both fields; _resolve_template_workspace_dir and
        _resolve_template_libraries_dir are `str | None` projections of it for the resolution
        ladders, which only need "is there a usable value?".

        An unset field resolves to a None path with no failure state -- "nothing declared", so the
        ladder falls through to the next source.

        A field that IS declared but cannot produce a path (no entry for this platform and no
        'default', an unset variable, a macro token) comes back with `is_unresolvable` set. A
        project in that state loads as FLAWED (_read_overlay records the problem instead of refusing
        the overlay), so this outcome IS reachable for loaded projects: activation refuses it
        (the gate at the top of _activate_project), the ancestor walks report it as a break in the
        chain, and the listing shows the affected path as unknown. Only the `str | None` projections
        collapse it to "nothing" -- their callers must gate on `is_unresolvable` first when a
        substitute location would be user-visible.

        One window where load-time and activation-time answers can differ: a project registered
        WHILE another project's `environment:` block is applied validates against that mutated
        os.environ, whereas activation restores the launch environment before resolving. A value
        that depends on a variable only some other project sets can therefore load as GOOD and
        still be refused at activation, or vice versa; both re-resolve rather than trusting the
        load-time verdict.
        """
        if raw is None:
            return ResolvedProjectPath(path=None, unresolved_variables=[], macro_tokens=[])

        selected = select_project_path(raw)
        if selected is None:
            logger.warning(
                "Project '%s' declares %s as a per-platform mapping with no entry for this platform and no 'default'.",
                project_file_path,
                field_name,
            )
            return ResolvedProjectPath(path=None, unresolved_variables=[], macro_tokens=[], platform_gap=True)

        resolution = resolve_project_path_field(selected, project_file_path.parent)
        if resolution.path is None:
            logger.warning(
                "Project '%s' declares %s as %r, which cannot be resolved (%s).",
                project_file_path,
                field_name,
                selected,
                self._describe_unresolved_path(resolution),
            )
        return resolution

    @staticmethod
    def _platform_gap_message(field_name: str) -> str:
        """Phrase a per-platform mapping that names no path for this OS and has no `default`.

        Shared by `_validate_declared_path_fields`, which is the copy users actually reach, and the
        defense-in-depth check in `_resolve_parent_chain`, which cannot fire because `_read_overlay`
        has already refused such an overlay. One condition should not have two sets of user-facing
        strings: the unreachable copy is by definition untested, so it can drift from the reachable
        one without anything noticing.

        The remedy depends on whether this platform can be named at all. On a platform with no
        mapping key, "add an entry for this one" is advice that cannot be followed -- the schema
        forbids any key outside `linux`/`darwin`/`windows`, so the suggested fix would fail
        validation and `default` is the only way out.
        """
        platform = active_platform()
        remedy = (
            "Add a 'default' entry for the platforms you did not name, or an entry for this one."
            if platform.key
            else "Add a 'default' entry: this platform has no key of its own, so 'default' is the only way to name it."
        )
        return (
            f"Attempted to resolve '{field_name}' for this project. Failed because it lists no path "
            f"for this platform ({platform.display}) and no 'default'. {remedy}"
        )

    def _unresolvable_field_message(self, field_name: str, selected: str, resolution: ResolvedProjectPath) -> str:
        """Phrase a declared path field that resolved to nothing, naming the value and the cause.

        Shared with `_resolve_parent_chain` for the same reason as `_platform_gap_message`.
        """
        return (
            f"Attempted to resolve '{field_name}' declared as '{selected}'. Failed because "
            f"{self._describe_unresolved_path(resolution)}."
        )

    @staticmethod
    def _describe_unresolved_path(resolution: ResolvedProjectPath) -> str:
        """Phrase why a declared path field could not be resolved, for logs and result_details.

        Only ever called with a resolution whose `path` is None. Every state `ResolvedProjectPath`
        can be in gets its own phrasing, and each is reachable: callers anchored to a project's own
        YAML see unresolved variables and macro tokens, `_resolve_parent_path_for_lookup` also
        arrives here with `needs_anchor` (the validate handler is path-less, so a template not yet in
        the registry has no directory of its own), and any of them can hit a reference cycle.

        The empty-`reasons` fallback is the defensive one -- it exists so a state added to
        `ResolvedProjectPath` later reads as "could not resolve" instead of confidently naming the
        wrong cause, which is the class of bug this whole path is about.
        """
        reasons: list[str] = []
        if resolution.unresolved_variables:
            names = ", ".join(sorted(set(resolution.unresolved_variables)))
            reasons.append(f"no value is set for {names}")
        if resolution.macro_tokens:
            names = ", ".join(sorted(set(resolution.macro_tokens)))
            reasons.append(f"macro tokens are not supported in path fields: {names}")
        if resolution.needs_anchor:
            reasons.append("it is a relative path and the project's own directory was not available to place it in")
        if resolution.reference_cycle:
            reasons.append("its variable references expand into each other and never resolve")
        if resolution.quoted_expansion:
            reasons.append(
                "a variable it references expanded to a quoted value, which is not a usable path "
                "(remove the quotes from the variable's value, not from this field)"
            )
        if resolution.platform_gap:
            reasons.append("it lists no path for this platform and no 'default'")
        if not reasons:
            return "it could not be turned into a usable path"
        return "; ".join(reasons)

    def _resolve_template_workspace_dir(
        self, raw: str | PerPlatformProjectPath | None, project_file_path: Path
    ) -> str | None:
        """Resolve a template's raw workspace_dir field to an absolute path string, or None.

        Thin projection of _resolve_template_path_field for the workspace resolution ladder. Returns
        None both when the field is unset and when it is declared but unresolvable (a FLAWED
        project), which the ladder cannot tell apart -- so callers for whom the difference is
        user-visible must gate on the full resolution's `is_unresolvable` (or
        unresolvable_declared_path_messages) BEFORE consulting the ladder, as activation and the
        listing do.
        """
        resolution = self._resolve_template_path_field(raw, project_file_path, "workspace_dir")
        if resolution.path is None:
            return None
        return str(resolution.path)

    def _decide_workspace_pre_inheritance(
        self,
        project_file_path: Path,
        project_config: dict,
        env_config: dict,
        template_workspace_dir: str | None = None,
    ) -> WorkspaceDecision | None:
        """Branches 0-3 of decide_workspace: the explicit, non-inherited workspace sources.

        Returns a decision for the template's own workspace_dir (branch 0, pinned, highest
        priority), the project_workspaces override (branch 1, pinned), an env workspace_directory
        (branch 2, unpinned), or a project-adjacent workspace_directory (branch 3, unpinned), in
        that priority. Returns None when none is set, leaving the parent-inheritance and
        global-default tail to _decide_workspace_post_inheritance. Shared verbatim by
        decide_workspace (live) and resolve_workspace_dir_for_project_id (offline) so the two cannot
        drift on these branches; only the source of template_workspace_dir differs (loaded template
        vs. disk overlay).
        """
        if template_workspace_dir is not None:
            return WorkspaceDecision(Path(template_workspace_dir), apply_override=True)

        project_workspaces = self._config_manager.get_config_value(
            "project_workspaces",
            config_source="user_config",
            default={},
        )
        workspace_override = self._find_workspace_override(project_file_path, project_workspaces)
        if workspace_override is not None:
            return WorkspaceDecision(Path(workspace_override), apply_override=True)

        env_workspace = env_config.get("workspace_directory")
        if env_workspace is not None:
            return WorkspaceDecision(Path(env_workspace), apply_override=False)

        project_workspace = project_config.get("workspace_directory")
        if project_workspace is not None:
            return WorkspaceDecision(Path(project_workspace), apply_override=False)

        return None

    def _decide_workspace_post_inheritance(self, project_file_path: Path, inherited: str | None) -> WorkspaceDecision:
        """Branches 4-result and 5 of decide_workspace: parent-inheritance result, then global default.

        `inherited` is the workspace a parent resolved (branch 4), or None when the chain defined
        none. A non-None value is pinned. Otherwise falls to the global configured workspace_directory
        (user config, then default config), and finally the project's own directory (branch 5b, a
        defensive path reached only when workspace_directory is unset in both layers). All of these
        pin via apply_override=True, but only branch 5's pin sets `pin_supplied_by_config`, since it
        alone re-applies a value a config layer already supplies. Shared verbatim by decide_workspace
        and resolve_workspace_dir_for_project_id; only the source of `inherited` (registry vs. disk
        walk) differs between the two callers.
        """
        if inherited is not None:
            return WorkspaceDecision(Path(inherited), apply_override=True)

        configured_root = self._config_manager.get_config_value(
            "workspace_directory",
            config_source="user_config",
            default=None,
        )
        if configured_root is None:
            configured_root = self._config_manager.get_config_value(
                "workspace_directory",
                config_source="default_config",
                default=None,
            )
        if configured_root is not None:
            # Branch 5: the pin is the config layer's own value, read back and re-applied.
            return WorkspaceDecision(Path(configured_root), apply_override=True, pin_supplied_by_config=True)

        return WorkspaceDecision(project_file_path.parent, apply_override=True)

    def _find_workspace_override(self, project_file_path: Path, project_workspaces: dict[str, str]) -> str | None:
        """Return the user-configured workspace override for a project, or None if not mapped.

        A project_workspaces key may be either an opaque project ID or a project
        file path. Each key is resolved to a canonical project path and compared
        against the target's canonical path. See _resolve_workspace_key for the
        ID-then-path resolution order.
        """
        resolved_project_path = str(canonicalize_for_identity(project_file_path))
        return next(
            (v for k, v in project_workspaces.items() if self._resolve_workspace_key(k) == resolved_project_path),
            None,
        )

    def _resolve_workspace_key(self, key: str) -> str:
        """Canonical project path for a project_workspaces key (a project ID or a path).

        Tries the key as a loaded project's ID first: when a loaded project carries
        that id (and has a backing file), its file path is the resolved path. When no
        loaded project matches the id (or it has no backing file), the key is treated
        as a file path instead. IDs are looked up verbatim, never canonicalized, the
        same way the registry is keyed.
        """
        info = self._successfully_loaded_project_templates.get(key)
        if info is not None and info.project_file_path is not None:
            return str(canonicalize_for_identity(info.project_file_path))
        return str(canonicalize_for_identity(key))

    def _inherit_workspace_from_parents(self, project_file_path: Path) -> str | None:
        """Walk the explicit parent-project chain for the nearest ancestor's workspace.

        Returns the workspace the nearest ancestor would resolve to, or None when no ancestor in the
        chain defines one. Each ancestor is probed the SAME way it resolves its own workspace when it
        is the active project: its workspace_dir template field first (resolved against that
        ancestor's dir, so a relative "./" means the ancestor's own folder -- not the child's), then
        its project_workspaces override, then its adjacent griptape_nodes_config.json. Consulting the
        template field here is what lets a parent that declares only workspace_dir be inherited (it is
        the common self-contained case). The starting project's OWN explicit sources are handled by
        the earlier branches of decide_workspace, so the walk begins at the parent. The chain
        traversal and cycle guard live in the shared _nearest_ancestor_value_live; only the per-node
        probe is supplied here.
        """
        project_workspaces = self._config_manager.get_config_value(
            "project_workspaces",
            config_source="user_config",
            default={},
        )

        def probe(info: ProjectInfo) -> str | None:
            if info.project_file_path is None:
                return None
            template_workspace = self._resolve_template_workspace_dir(
                info.template.workspace_dir, info.project_file_path
            )
            if template_workspace is not None:
                return template_workspace
            return self._resolve_node_explicit_workspace(info.project_file_path, project_workspaces)

        return self._nearest_ancestor_value_live(project_file_path, probe)

    def decide_libraries_root(self, project_file_path: Path, template_libraries_dir: str | None) -> Path | None:
        """Decide where a project's libraries install/resolve, or None for the legacy default.

        Priority, highest first:

        0. the project's OWN libraries_dir field (passed in already resolved to an absolute path via
           _resolve_template_libraries_dir) -> that dir
        1. the nearest ancestor with a libraries_dir, walking the explicit parent-project chain,
           resolved against THAT ancestor's project dir -> the ancestor's dir
        2. None -> no explicit libraries root; the caller (ConfigManager.resolved_libraries_root)
           falls back to the workspace-relative libraries_directory, preserving legacy behavior.

        Unlike decide_workspace, this consults ONLY the project-template libraries_dir field (no
        project_workspaces mapping, no adjacent config, no env): library sharing is a portable,
        version-controlled, template-side concept. Branch 1 resolving the inherited value against the
        ancestor's own dir is what makes every child point at the same parent libraries/ tree, so a
        library declared on the parent is downloaded once and reused via SKIP. See
        _inherit_libraries_dir_from_parents.

        `template_libraries_dir` must be None only because the field was ABSENT. A declared value
        that cannot produce a path (unset variable, macro token, no entry for this platform and no
        'default') loads as FLAWED, and every path to this ladder gates on that first (activation
        via unresolvable_declared_path_messages, the offline resolvers and the listing via
        `is_unresolvable`) -- branch 2's legacy default is never a substitute for a declaration the
        engine failed to honor.
        """
        if template_libraries_dir is not None:
            return Path(template_libraries_dir)
        inherited = self._inherit_libraries_dir_from_parents(project_file_path)
        if inherited is not None:
            return Path(inherited)
        return None

    def _resolve_template_libraries_dir(
        self, raw: str | PerPlatformProjectPath | None, project_file_path: Path
    ) -> str | None:
        """Resolve a template's raw libraries_dir field to an absolute path string, or None.

        Thin projection of _resolve_template_path_field, mirroring _resolve_template_workspace_dir --
        including its caveat: None covers both "unset" and "declared but unresolvable", so callers
        for whom the difference is user-visible gate on the full resolution first. This doubles as
        the per-node leaf primitive for the LIVE parent-chain walk, so an inherited value resolves
        against the DECLARING node's directory.
        """
        resolution = self._resolve_template_path_field(raw, project_file_path, "libraries_dir")
        if resolution.path is None:
            return None
        return str(resolution.path)

    def _inherit_libraries_dir_from_parents(self, project_file_path: Path) -> str | None:
        """Walk the explicit parent-project chain for the nearest ancestor's libraries_dir.

        Returns the resolved absolute libraries_dir the nearest ancestor declares (against that
        ancestor's own project dir), or None when no ancestor in the chain defines one. The starting
        project's OWN libraries_dir is handled by branch 0 of decide_libraries_root, so the walk
        begins at the parent. The chain traversal and cycle guard live in the shared
        _nearest_ancestor_value_live; only the per-node probe (an ancestor's template libraries_dir)
        is supplied here.
        """

        def probe(info: ProjectInfo) -> str | None:
            if info.project_file_path is None:
                return None
            return self._resolve_template_libraries_dir(info.template.libraries_dir, info.project_file_path)

        return self._nearest_ancestor_value_live(project_file_path, probe)

    def _nearest_ancestor_value_live(
        self, project_file_path: Path, probe: Callable[[ProjectInfo], str | None]
    ) -> str | None:
        """Walk the explicit parent chain (loaded registry) and return the first probe hit, or None.

        Shared skeleton for the live workspace and libraries inheritance walks. Traverses in id-space
        through _successfully_loaded_project_templates (no disk loads): find the start project's id,
        then hop parent to parent via _reduce_parent_link_to_id, guarding against a cyclic chain with
        a visited id-set. The walk begins at the parent (the starting project's own value is handled
        by the caller's branch 0 / earlier decide_workspace branches). `probe` is applied to each
        ancestor ProjectInfo; the first non-None result wins.
        """
        file_path_to_id: dict[Path, ProjectID] = {
            info.project_file_path: pid
            for pid, info in self._successfully_loaded_project_templates.items()
            if info.project_file_path is not None
        }

        resolved_start_path = canonicalize_for_identity(project_file_path)
        start_id = next(
            (
                pid
                for pid, info in self._successfully_loaded_project_templates.items()
                if info.project_file_path is not None
                and canonicalize_for_identity(info.project_file_path) == resolved_start_path
            ),
            None,
        )
        if start_id is None:
            return None

        visited: set[ProjectID] = {start_id}
        current_info = self._successfully_loaded_project_templates.get(start_id)
        while current_info is not None:
            parent_id = self._reduce_parent_link_to_id(
                current_info.template,
                current_info.project_file_path,
                file_path_to_id,
            )
            if parent_id is None:
                return None
            if parent_id in visited:
                return None
            visited.add(parent_id)
            parent_info = self._successfully_loaded_project_templates.get(parent_id)
            if parent_info is None:
                return None
            node_value = probe(parent_info)
            if node_value is not None:
                return node_value
            current_info = parent_info
        return None

    def _resolve_node_explicit_workspace(
        self, project_file_path: Path, project_workspaces: dict[str, str]
    ) -> str | None:
        """Resolve a single chain node's explicitly-named workspace, or None if it names none.

        Checks the node's project_workspaces override first, then its adjacent
        griptape_nodes_config.json's workspace_directory. This is the per-node leaf primitive
        applied at each ancestor by both the live (_inherit_workspace_from_parents) and offline
        (_inherit_workspace_from_parents_offline) parent walks, so the two stay in lockstep.
        """
        override = self._find_workspace_override(project_file_path, project_workspaces)
        if override is not None:
            return override
        node_config = self._config_manager.read_config_file(project_file_path.parent / "griptape_nodes_config.json")
        return node_config.get("workspace_directory")

    def _snapshot_library_config(self) -> str:
        """Return a stable string of the merged library-affecting config for change detection.

        Captures the merged `libraries_to_register`, `libraries_to_download`, and
        `requires_engine` values plus the RESOLVED libraries directory as one
        sorted-key JSON string so two snapshots can be compared with `==`.
        Including `requires_engine` ensures a pure requires_engine change still trips
        `library_config_changed`, which is what re-runs the reload (and so the
        engine_version gate) on activation. Including the resolved libraries dir
        catches a workspace-only switch: `libraries_directory` is workspace-relative
        by default, so two projects with identical config strings but different
        workspaces resolve to different on-disk `libraries/` trees and must still
        reload, even though the three values above are unchanged. The resolved dir
        also reflects a project's own/inherited `libraries_dir` override, so a switch
        between a sharing child and a non-sharing project trips the reload too.
        """
        resolved_libraries_dir = str(self._config_manager.resolved_libraries_root())
        snapshot = {
            LIBRARIES_TO_REGISTER_KEY: self._config_manager.get_config_value(LIBRARIES_TO_REGISTER_KEY, default=[]),
            LIBRARIES_TO_DOWNLOAD_KEY: self._config_manager.get_config_value(LIBRARIES_TO_DOWNLOAD_KEY, default=[]),
            REQUIRES_ENGINE_KEY: self._config_manager.get_config_value(REQUIRES_ENGINE_KEY, default=None),
            "resolved_libraries_directory": resolved_libraries_dir,
        }
        return json.dumps(snapshot, sort_keys=True, default=str)

    async def _reload_after_project_switch(
        self, project_id: str, *, close_workflows: bool, workspace_changed: bool, library_config_changed: bool
    ) -> SetCurrentProjectResultFailure | None:
        """Close the open workflows, reload libraries, and re-register workflows after a switch.

        `close_workflows` closes every open workflow. Switching to another project does, because the
        project applies to the whole engine: a workflow left open would write its outputs into the
        new project's folders, with the new project's libraries and environment. A workspace change
        does too, because re-registering the workflows re-keys them against the new workspace: a
        context that outlives its registry entry names a key nothing can look up again, and every
        `workflow_dir` resolution against it warns for the life of the process.

        Only reloads libraries when the project's library-affecting config
        actually changed: the reload triggers LibraryManager's reconcile, which
        provisions sourced libraries and enforces the engine_version gate. A
        switch that leaves library config untouched (e.g. default project to
        default workspace) skips the deep reset. Workflows are re-registered only
        when the workspace directory changed.

        Returns a failure result if the workflow could not be closed, or if the
        library reload (reconcile/engine_version gate included) fails, otherwise
        None.
        """
        # Ahead of refresh_workflow_registry, which deletes the entry this teardown resolves
        # paths through, and ahead of the reload below, whose own clear then finds an empty
        # stack and no-ops.
        #
        # Both failures below report altered_workflow_state: the teardown pops the context
        # before the checks that can fail it, so the workflow is gone either way. A failure
        # that claimed otherwise would leave the client showing a workflow the engine has
        # dropped, which is the state this teardown exists to prevent.
        if close_workflows:
            clear_result = await self.engine.ahandle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
            if not clear_result.succeeded():
                return SetCurrentProjectResultFailure(
                    result_details=f"Attempted to set project '{project_id}'. "
                    f"Config updated but the open workflow could not be closed: {clear_result.result_details}",
                    altered_workflow_state=True,
                )
        if library_config_changed:
            reload_result = await self.engine.ahandle_request(ReloadAllLibrariesRequest())
            if isinstance(reload_result, ReloadAllLibrariesResultFailure):
                return SetCurrentProjectResultFailure(
                    result_details=f"Attempted to set project '{project_id}'. "
                    f"Config updated but library reload failed: {reload_result.result_details}",
                    altered_workflow_state=True,
                )
        if workspace_changed:
            await self.engine.workflow_manager.refresh_workflow_registry()
        return None

    def _project_checkpoint_attributes(self, project_id: ProjectID, *, name: str | None = None) -> dict[str, Any]:
        """The facts a hook may gate project load/activation on: id and (best-effort) name.

        `name` is the resolved template name when the caller already holds it (load
        time, before the project is cached); at activation it falls back to the
        cached template so the load and activation gates resolve the same facts.
        """
        attributes: dict[str, Any] = {CheckpointAttribute.ID: project_id}
        resolved_name = name if name is not None else self._cached_project_name(project_id)
        if resolved_name:
            attributes[CheckpointAttribute.NAME] = str(resolved_name)
        return attributes

    def _cached_project_name(self, project_id: ProjectID) -> str | None:
        info = self._successfully_loaded_project_templates.get(project_id)
        return getattr(getattr(info, "template", None), "name", None)

    def get_project_chain(self, project_id: ProjectID | None = None) -> list[ProjectChainEntry]:
        """Resolve a project and its ancestors into an ordered, leaf-first chain.

        Returns the project identified by `project_id` (the current project when
        None) followed by each ancestor reached through the parent chain
        (`parent_project_id`, or legacy `parent_project_path`), nearest first. Each
        entry carries the project id and a best-effort display name (the cached
        template name; absent when the project's template has not loaded).

        This is the ancestry a project-scoped license policy is evaluated against:
        loading or working in a child transitively pulls in every ancestor's
        template (situations, directories, environment), so the policy is screened
        once per entry and the child is permitted only when the policy permits the
        child and all of its ancestors.

        The walk consults only the in-memory registry (no disk I/O), in id-space
        so an opaque GUID id and a legacy path-string id compare consistently: an
        unregistered or unresolvable parent ends the chain, and a repeated id
        breaks a cycle, so the result is always finite and free of duplicates. The
        chain always has at least the starting project, even when it is not
        registered (its id alone, no name), matching the single-project fact's
        always-present contract.
        """
        start_id: ProjectID = project_id if project_id is not None else self._current_project_id

        # Reverse map so a legacy parent_project_path link resolves to the parent's
        # real (id-keyed) registry key rather than its path string, matching
        # _check_parent_chain_cycles.
        file_path_to_id: dict[Path, ProjectID] = {
            info.project_file_path: pid
            for pid, info in self._successfully_loaded_project_templates.items()
            if info.project_file_path is not None
        }

        chain: list[ProjectChainEntry] = []
        visited: set[ProjectID] = set()
        current_id: ProjectID | None = start_id
        while current_id is not None and current_id not in visited:
            visited.add(current_id)
            info = self._successfully_loaded_project_templates.get(current_id)
            template = info.template if info is not None else None
            name = getattr(template, "name", None)
            chain.append(ProjectChainEntry(id=current_id, name=str(name) if name else None))
            if template is None:
                # Unregistered/legacy project: surface its id, but there is no
                # template to read a parent link from, so the chain ends here.
                break
            anchor = info.project_file_path if info is not None else None
            current_id = self._reduce_parent_link_to_id(template, anchor, file_path_to_id)
        return chain

    @handles(SetCurrentProjectRequest)
    async def on_set_current_project_request(
        self, request: SetCurrentProjectRequest
    ) -> SetCurrentProjectResultSuccess | SetCurrentProjectResultFailure:
        """Set which project user has selected.

        Establishes the target project's config/workspace/env layers and reloads
        libraries. When the activation fails (e.g. an engine_version mismatch, a
        failed provisioning, or the gate refusing an unresolvable declared path),
        the previously active project is re-established so the engine is never
        left adopting a broken project: the user can keep working in the project
        they had. During boot the previous project is the system-defaults rest
        state (or one a CLI executor explicitly selected), so a failed boot
        activation lands back on the fallback on_app_initialization_complete
        expects; the failure is still returned to the caller.
        """
        # Remember the project that was active before this switch so a failed
        # activation can roll back to it. SYSTEM_DEFAULTS_KEY is a valid target.
        previous_project_id = self._current_project_id

        # `None` is the wire-level "no project specified" signal -- normalize to
        # SYSTEM_DEFAULTS_KEY so the engine lands on system defaults instead of
        # a phantom "no project" state. Any other value is an opaque project id
        # and is the registry key verbatim: do NOT canonicalize it. Canonicalizing
        # would treat a GUID (or custom string) as a relative path against the CWD
        # and miss the registry. Legacy projects whose id is a canonical path
        # string were already canonicalized at load time, so a verbatim lookup
        # still hits. SYSTEM_DEFAULTS_KEY is a synthetic id and is preserved as-is.
        resolved_project_id: ProjectID = request.project_id if request.project_id is not None else SYSTEM_DEFAULTS_KEY

        busy_failure = self._refuse_switch_during_runs(resolved_project_id, previous_project_id)
        if busy_failure is not None:
            return busy_failure

        # License-policy checkpoint: gate every activation on the project id,
        # including the system-defaults rest state. The engine bakes in no policy
        # of its own -- it always asks and the consumer decides, which keeps this
        # leaf-activation gate consistent with the ancestry screening that already
        # treats the rest state as an ordinary chain entry. A consumer that wants
        # the defaults to stay reachable permits SYSTEM_DEFAULTS_KEY (as the shipped
        # license policies do); with no policy installed the checkpoint allows. A
        # denial rejects the switch with the missing permissions and leaves the
        # current project untouched (the activation below never runs). Rollback
        # re-activates the previous project through _activate_project directly, so
        # it never re-enters this gate.
        denial = self._event_manager.evaluate_authorization_checkpoint(
            AuthorizationCheckpoint(
                action=CheckpointAction.ACTIVATE_PROJECT,
                subject_type=CheckpointSubjectType.PROJECT,
                subject_id=resolved_project_id,
                attributes=self._project_checkpoint_attributes(resolved_project_id),
            )
        )
        if denial is not None:
            reason = denial.reason()
            return SetCurrentProjectResultFailure(
                result_details=f"Attempted to set current project '{resolved_project_id}'. Failed because: {reason}"
            )

        outcome = await self._activate_project(resolved_project_id)
        if outcome.failure is not None:
            # Restore the previously active project so the engine stays in a working
            # state, then surface the original failure to the caller. This runs during
            # boot too: the previous project is then the system-defaults rest state (or
            # a project a CLI executor explicitly selected), and rolling back to it is
            # what keeps _current_project_id off the refused project so
            # on_app_initialization_complete still reaches its system-defaults fallback.
            closed_workflows = outcome.closed_workflows
            if previous_project_id != resolved_project_id:
                rollback = await self._activate_project(previous_project_id, restoring_previous=True)
                closed_workflows = closed_workflows or rollback.closed_workflows
                if rollback.failure is not None:
                    logger.error(
                        "Attempted to roll back to previous project '%s' after activation of '%s' failed. "
                        "Rollback also failed: %s",
                        previous_project_id,
                        resolved_project_id,
                        rollback.failure.result_details,
                    )
            if closed_workflows:
                outcome.failure.altered_workflow_state = True
            return outcome.failure

        result = SetCurrentProjectResultSuccess(
            result_details=f"Successfully set current project. ID: {resolved_project_id}",
        )
        if outcome.closed_workflows:
            result.altered_workflow_state = True

        # Push the switch to running workers so they adopt it even on a shallow switch (same
        # workspace and library config) that would not restart them. Emitted on every change,
        # including during boot, where it reaches zero workers and is inert -- gating on
        # initialization instead missed a switch landing after a worker registered.
        if previous_project_id != resolved_project_id:
            changed = CurrentProjectChanged(project_id=resolved_project_id)
            # The wire copy goes up first, still synchronous with the commit, so GUI clients
            # see switches in commit order even when two overlap.
            self._event_manager.put_event(AppEvent(payload=changed))
            # The in-process listeners -- the worker fan-out -- are awaited BEFORE the switch
            # reports success: the moment a caller sees the switch complete it may run a node,
            # and a worker that has not yet adopted would run it against the old workspace.
            # The queued copy above passes through these listeners a second time; the workers'
            # generation guard skips that pass (or retries an adoption that failed here).
            await self._event_manager.abroadcast_app_event(changed)
        return result

    def _refuse_switch_during_runs(
        self, resolved_project_id: ProjectID, previous_project_id: ProjectID
    ) -> SetCurrentProjectResultFailure | None:
        """Refuse to switch to another project while a workflow runs or has runs waiting, or None.

        A switch closes every open workflow, which would cancel the run after it had written some of
        its outputs into the old project. A worker follows the orchestrator, which already refused.
        """
        if resolved_project_id == previous_project_id or self.engine.library_manager.is_worker:
            return None
        busy_names = []
        for workflow in self.engine.open_workflows.all_open():
            state = workflow.state()
            if state.run_state == WorkflowRunState.RUNNING or state.queued_run_count > 0:
                busy_names.append(self.engine.open_workflow_info(workflow).display_name)
        if not busy_names:
            return None
        quoted_names = ", ".join(f"'{name}'" for name in busy_names)
        if len(busy_names) == 1:
            still_running = "is still running"
        else:
            still_running = "are still running"
        project_name = self._cached_project_name(resolved_project_id) or resolved_project_id
        return SetCurrentProjectResultFailure(
            result_details=f"Attempted to switch to project '{project_name}'. Failed because {quoted_names} "
            f"{still_running}, and switching projects closes every open workflow. Wait for the runs to finish "
            "or cancel them, then switch."
        )

    def _refuse_unresolvable_declared_paths(
        self, project_info: ProjectInfo | None
    ) -> SetCurrentProjectResultFailure | None:
        """Activation gate for a project's OWN declared paths, or None when activation may proceed.

        A workspace_dir or libraries_dir that is declared but cannot produce a path (a FLAWED
        load, or an environment change since load) is refused rather than having the ladders
        silently substitute the next source for a location the user named. _activate_project
        calls this before _current_project_id or any config layer changes, so a refusal is a
        no-op: a boot-time refusal leaves the engine on the state it had, and
        on_app_initialization_complete still reaches its system-defaults fallback. It also runs
        AFTER _restore_project_env, so a variable only the OUTGOING project's `environment:`
        block set cannot make a broken declaration look resolvable. Parent-chain breaks are
        gated later, in _apply_workspace_and_libraries_layers, because deciding them needs the
        NEW project's config layer; the caller's rollback restores state for that refusal.

        System defaults and unknown ids have no file-backed template, hence no declared paths
        to gate.
        """
        if project_info is None or project_info.project_file_path is None:
            return None
        unresolvable_messages = self.unresolvable_declared_path_messages(project_info)
        if not unresolvable_messages:
            return None
        return SetCurrentProjectResultFailure(
            result_details=(
                f"Attempted to activate project '{project_info.project_id}'. Failed because its "
                f"declared paths cannot be resolved. Fix the value in the project's settings (or "
                f"the project file) and try again. {' '.join(unresolvable_messages)}"
            ),
        )

    def _refuse_unactivatable_project(
        self, resolved_project_id: ProjectID, project_info: ProjectInfo | None
    ) -> SetCurrentProjectResultFailure | None:
        """Refuse an activation that cannot establish a coherent project config layer.

        Returns the failure to surface, or None when activation may proceed. Callers must
        invoke this before touching any config layer so a refusal is side-effect free.
        """
        # An id with no loaded template has no project config layer to establish. Refuse
        # rather than letting activation fall through to its system-defaults branch: that
        # remerges with no project layer, and because merge_dicts replaces lists rather than
        # merging them, whatever `libraries_to_register` the user layer holds becomes the
        # engine's library set. The worker adoption path refuses unknown ids for the same
        # reason.
        if project_info is None:
            details = (
                f"Attempted to activate project '{resolved_project_id}'. Failed because no loaded "
                f"project template has that id, so its configuration could not be established."
            )
            return SetCurrentProjectResultFailure(result_details=details)

        return self._refuse_unresolvable_declared_paths(project_info)

    async def _activate_project(
        self, resolved_project_id: ProjectID, *, restoring_previous: bool = False
    ) -> _ProjectActivationOutcome:
        """Establish a project's config/workspace/env layers and reload libraries.

        `restoring_previous` marks the rollback after a failed switch. The open workflows still
        belong to the project it restores, so it leaves them open.

        Captures workspace path before and after config layer changes. If the
        workspace actually changed and startup is complete, performs an expensive
        workspace switch: reloads all libraries and re-registers workflows.
        During startup, LibraryManager handles library loading concurrently, so
        the workspace switch is skipped.

        `resolved_project_id` is already canonicalized. Returns the reload failure
        (None on success) and whether the open workflows were closed. This is the shared
        body used both for the requested switch and for rolling back to the
        previously active project when a switch fails.
        """
        # Restore os.environ entries mutated by the outgoing project before any config
        # layer changes. Workspace resolution below may consult env vars, so the old
        # project's values must not leak into the new project's workspace decision.
        self._restore_project_env()

        project_info = self._successfully_loaded_project_templates.get(resolved_project_id)

        # Both refusals run before clear_project_layers() below, so a refused activation
        # leaves every config layer untouched: config is never left in the cleared, unmerged
        # state, and the caller's rollback has nothing to repair.
        gate_failure = self._refuse_unactivatable_project(resolved_project_id, project_info)
        if gate_failure is not None:
            return _ProjectActivationOutcome(failure=gate_failure, closed_workflows=False)

        # Capture workspace and library-affecting config BEFORE config changes for comparison after
        old_workspace = self._config_manager.workspace_path
        old_library_config = self._snapshot_library_config()
        project_changed = self._current_project_id != resolved_project_id

        self._current_project_id = resolved_project_id

        # Each activation re-decides its config layers from scratch. Drop the prior
        # project's per-activation state (workspace override + project-adjacent and
        # workspace config-file paths) so none of it leaks into the new project. Without
        # this, a rollback to a project whose config supplies workspace_directory keeps
        # the failed project's override, and switching to system defaults re-merges the
        # prior project's griptape_nodes_config.json (re-applying its pins). The branches
        # below remerge via load_project_config()/load_workspace_config()/load_configs().
        self._config_manager.clear_project_layers()

        # `project_info is not None` is already guaranteed by the refusal above; it is
        # restated here so the type checker can narrow the accesses that follow.
        if project_info is not None and project_info.project_file_path is not None:
            project_file_path = project_info.project_file_path
            project_dir = project_file_path.parent
            self._config_manager.load_project_config(project_dir)

            apply_failure = await self._apply_workspace_and_libraries_layers(project_info, project_file_path)
            if apply_failure is not None:
                # The gate refused an unresolvable parent-chain declaration. The config
                # layers above have already changed, so the caller's rollback re-activates
                # the previous project, which re-establishes its layers and env.
                return _ProjectActivationOutcome(failure=apply_failure, closed_workflows=False)

            # Load workspace config layer from the resolved workspace directory.
            self._config_manager.load_workspace_config(self._config_manager.workspace_path)
        else:
            # Switching to system defaults: a loaded template with no backing file, so there
            # is no project-adjacent config to layer on. clear_project_layers() above already
            # dropped the prior project's override and config-file paths, so reloading configs
            # now resolves workspace_path and all config layers from defaults and the user
            # config, rather than leaving config in the cleared, unmerged state. Ids with no
            # loaded template were refused before any layer was touched.
            self._config_manager.load_configs()

        # Apply the new project's environment variables to os.environ. Happens after
        # workspace resolution (so it doesn't affect workspace lookup -- the outgoing
        # project's entries were already restored above) and before library reload
        # (so nodes imported during reload observe the new values).
        new_project_info = self._successfully_loaded_project_templates.get(resolved_project_id)
        if new_project_info is not None:
            self._apply_project_env(new_project_info)

        new_workspace = self._config_manager.workspace_path
        workspace_changed = old_workspace != new_workspace
        new_library_config = self._snapshot_library_config()
        library_config_changed = old_library_config != new_library_config
        close_workflows = self._activation_closes_workflows(
            project_changed=project_changed, workspace_changed=workspace_changed, restoring_previous=restoring_previous
        )
        closed_workflows = False

        if self._initialization_complete:
            # The orchestrator owns project_file in the shared config. A worker adopting
            # the orchestrator's project must not write it back: both processes share the
            # on-disk config, so a worker write races the orchestrator's. The worker still
            # re-establishes its in-memory layers above; it just skips the persist.
            if not self.engine.library_manager.is_worker:
                # Persist the active project so the next engine restart restores it via
                # _resolve_project_file_path(). A file-backed project persists its path.
                # System defaults persists the SYSTEM_DEFAULTS_KEY sentinel so that a
                # deliberate "stay on system defaults" choice is honored on the next
                # restart (and by a freshly spawned worker, which boots like an engine):
                # the sentinel suppresses workspace discovery instead of re-adopting a
                # workspace griptape-nodes-project.yml.
                persisted_info = self._successfully_loaded_project_templates.get(resolved_project_id)
                if persisted_info is not None and persisted_info.project_file_path is not None:
                    persisted_project_file = str(persisted_info.project_file_path)
                else:
                    persisted_project_file = SYSTEM_DEFAULTS_KEY
                try:
                    self._config_manager.set_config_value("project_file", persisted_project_file)
                except Exception:
                    logger.warning("Failed to persist project_file '%s' to config", persisted_project_file)

            failure = await self._reload_after_project_switch(
                resolved_project_id,
                close_workflows=close_workflows,
                workspace_changed=workspace_changed,
                library_config_changed=library_config_changed,
            )
            closed_workflows = close_workflows
            if failure is not None:
                return _ProjectActivationOutcome(failure=failure, closed_workflows=closed_workflows)

        # Every path that reaches here established the project's layers completely: the
        # requested switch, the boot seed, and the rollback re-activation all commit.
        self._committed_project_id = resolved_project_id
        return _ProjectActivationOutcome(failure=None, closed_workflows=closed_workflows)

    def _activation_closes_workflows(
        self, *, project_changed: bool, workspace_changed: bool, restoring_previous: bool
    ) -> bool:
        if self.engine.library_manager.is_worker:
            # A worker closes its workflows when the orchestrator closes them, not when it adopts the project.
            return workspace_changed
        if restoring_previous:
            return False
        return workspace_changed or project_changed

    async def _apply_workspace_and_libraries_layers(
        self, project_info: ProjectInfo, project_file_path: Path
    ) -> SetCurrentProjectResultFailure | None:
        """Resolve and apply a project's workspace override + libraries-root override during activation.

        This also hosts the parent-chain half of the activation gate: an ancestor whose DECLARED
        workspace_dir or libraries_dir cannot be resolved blocks the descendant (blocked_reason)
        rather than having the ladders silently substitute a location the chain never named. The
        project's OWN declarations are gated earlier, at the top of _activate_project, before any
        state changes; the parent-chain decision cannot run there because it reads the NEW
        project's config layers (the project-adjacent workspace_directory short-circuit and the
        registered-projects index), which _activate_project swaps in just before calling this. A
        refusal here therefore leaves changed config layers behind, and the caller of
        _activate_project rolls back to the previous project (system defaults during boot) to
        restore a consistent state. Returns the failure for _activate_project to propagate, or
        None when the layers were applied.

        Branch 4 (workspace) and branch 1 (libraries) inherit from the parent chain, which is the ONLY
        part of the decision that can vary with what is currently loaded. A project that declares a
        parent resolves that inheritance ALWAYS from disk (never the live registry), so a child's
        inherited workspace/libraries are identical whether or not its parent happens to be loaded;
        this shares _decide_workspace_from_disk with the provisioning preview so the two cannot drift.
        A parentless project has no inheritance to resolve, so it takes the sync decide_workspace /
        decide_libraries_root path and pays no disk I/O.

        apply_override is preserved verbatim: True for the project_workspaces mapping, parent-chain
        inheritance, and global-default branches; False for an env/project-adjacent workspace_directory
        (so the override stays unset and the workspace config layer can re-point workspace_path). A None
        libraries root clears the override so a stale one from a previously-active sharing project is
        dropped and resolved_libraries_root() falls back to the workspace-relative default.
        """
        template_workspace_dir = self._resolve_template_workspace_dir(
            project_info.template.workspace_dir, project_file_path
        )
        template_libraries_dir = self._resolve_template_libraries_dir(
            project_info.template.libraries_dir, project_file_path
        )

        declares_parent = (
            project_info.template.parent_project_id is not None
            or select_project_path(project_info.template.parent_project_path) is not None
        )
        if declares_parent:
            id_index = await self._build_unloaded_id_index()
            decision = await self._decide_workspace_from_disk(
                project_file_path,
                self._config_manager.project_config,
                self._config_manager.env_config,
                template_workspace_dir,
                id_index,
            )
            libraries_decision = await self._decide_libraries_root_from_disk(
                project_file_path, template_libraries_dir, id_index
            )
            blocked_reasons = [
                reason for reason in (decision.blocked_reason, libraries_decision.blocked_reason) if reason is not None
            ]
            if blocked_reasons:
                return SetCurrentProjectResultFailure(
                    result_details=(
                        f"Attempted to activate project '{project_info.project_id}'. Failed because "
                        f"its parent chain declares paths that cannot be resolved. Fix the value in "
                        f"the parent project and try again. {'; '.join(blocked_reasons)}"
                    ),
                )
            libraries_root = libraries_decision.libraries_root
        else:
            decision = self.decide_workspace(
                project_file_path,
                self._config_manager.project_config,
                self._config_manager.env_config,
                template_workspace_dir=template_workspace_dir,
            )
            libraries_root = self.decide_libraries_root(project_file_path, template_libraries_dir)

        if decision.apply_override:
            self._config_manager.set_workspace_override(
                decision.workspace_dir, supplied_by_config=decision.pin_supplied_by_config
            )
        self._config_manager.set_libraries_root_override(libraries_root)
        return None

    async def ensure_project_loaded(self, project_id: ProjectID) -> bool:
        """Ensure a project id is present in the in-memory registry, re-deriving if absent.

        A worker boots like an engine and freezes its project registry at boot
        (`_load_registered_projects` / `_load_workspace_project` run only from
        `on_app_initialization_complete`). When the orchestrator switches to a project it
        registered AFTER this worker spawned, the worker's registry lacks that id. This
        re-reads the shared on-disk config and re-runs registered-project discovery (the
        same derivation boot uses) so the worker learns projects registered after spawn.

        Returns True if the id is present (already, or after re-derivation), False
        otherwise. SYSTEM_DEFAULTS_KEY is loaded at boot and so is always present.
        """
        if project_id in self._successfully_loaded_project_templates:
            return True
        self._config_manager.load_configs()
        await self._load_registered_projects()
        if project_id in self._successfully_loaded_project_templates:
            return True
        # Registered-project discovery only covers projects_to_register, so a project the
        # orchestrator holds via the persisted `project_file` -- which is how every install names
        # its project after any prior activation -- is invisible to it. The id IS the canonical
        # template path, so when a file exists there, load it with the orchestrator's own loader.
        candidate = Path(project_id)
        # Absolute only: the branch's premise is that the id IS the canonical template path. The
        # id space also holds custom non-path ids, and probing those against this process's CWD
        # could load an unrelated file that merely shares a relative name.
        if candidate.is_absolute() and await anyio.Path(candidate).is_file():
            load_result = await self.on_load_project_template_request(
                LoadProjectTemplateRequest(project_path=candidate)
            )
            if load_result.failed():
                logger.error(
                    "Attempted to load project '%s' by path during re-derivation. Failed with: %s",
                    project_id,
                    load_result.result_details,
                )
        return project_id in self._successfully_loaded_project_templates

    @property
    def committed_project_id(self) -> ProjectID:
        """The project of the last fully-successful activation.

        This is what crosses to workers. `current_project_id` can name a project mid-switch that
        is about to be rolled back; this only ever names one whose layers were established.
        """
        return self._committed_project_id

    @handles(GetCurrentProjectRequest)
    def on_get_current_project_request(
        self, _request: GetCurrentProjectRequest
    ) -> GetCurrentProjectResultSuccess | GetCurrentProjectResultFailure:
        """Get currently selected project with template info."""
        project_info = self._successfully_loaded_project_templates.get(self._current_project_id)
        if project_info is None:
            return GetCurrentProjectResultFailure(
                result_details=f"Attempted to get current project. Failed because project not found for ID: '{self._current_project_id}'"
            )

        return GetCurrentProjectResultSuccess(
            project_info=project_info,
            result_details=f"Successfully retrieved current project. ID: {self._current_project_id}",
        )

    @handles(SaveProjectTemplateRequest)
    def on_save_project_template_request(
        self, request: SaveProjectTemplateRequest
    ) -> SaveProjectTemplateResultSuccess | SaveProjectTemplateResultFailure:
        """Save user customizations to project.yml.

        Flow:
        1. Validate template_data as a ProjectTemplate model
        2. Serialize to YAML using ProjectTemplate.to_overlay_yaml()
        3. Write to disk via File.write_text
        4. Invalidate cache (force reload on next access)
        """
        # Canonical file path: the identity locator for cache keys below and the
        # legacy bridge id for an id-less save. The write itself uses
        # request.project_path directly (the OS boundary canonicalizes it).
        canonical_path = canonicalize_for_identity(request.project_path)

        # Step 1: Validate and parse template_data
        try:
            template = ProjectTemplate.model_validate(request.template_data)
        except ValidationError as e:
            return SaveProjectTemplateResultFailure(
                result_details=f"Attempted to save project template to '{request.project_path}'. Failed because template data is invalid: {e}",
            )

        # A legacy (id-less) file being saved gets its derived path-string id
        # written explicitly, so the file becomes id'd on disk. This is the only
        # place a derived id is persisted, and only on an explicit Save.
        if template.id is None:
            template.id = str(canonical_path)

        # Step 2: Choose the diff base (shared with persist_project_variables).
        try:
            base_template = self._overlay_base_for_template(template, request.project_path)
        except ValueError as e:
            return SaveProjectTemplateResultFailure(
                result_details=f"Attempted to save project template to '{request.project_path}'. Failed because {e}",
            )

        # Step 3: Serialize to YAML
        try:
            yaml_content = template.to_overlay_yaml(base_template)
        except Exception as e:
            return SaveProjectTemplateResultFailure(
                result_details=f"Attempted to save project template to '{request.project_path}'. Failed because YAML serialization failed: {e}",
            )

        # Step 3: Write to disk
        try:
            File(str(request.project_path)).write_text(yaml_content)
        except FileWriteError as e:
            return SaveProjectTemplateResultFailure(
                result_details=f"Attempted to save project template to '{request.project_path}'. Failed because file write failed: {e}",
            )

        # Step 4: Invalidate the cache so the next LoadProjectTemplateRequest reads
        # from disk. The registry is id-keyed, so locate the loaded entry by its
        # file path (a path string is not its id) and pop that id; the status map
        # is path-keyed, so pop it by the canonical path.
        for loaded_id, loaded_info in list(self._successfully_loaded_project_templates.items()):
            if loaded_info.project_file_path == canonical_path:
                self._successfully_loaded_project_templates.pop(loaded_id, None)
                self.engine.variables_manager.remove_project_variables(loaded_id)
        self._registered_template_status.pop(canonical_path, None)

        return SaveProjectTemplateResultSuccess(
            result_details=f"Successfully saved project template to '{request.project_path}'",
        )

    def _overlay_base_for_template(self, template: ProjectTemplate, project_path: Path) -> ProjectTemplate:
        """Choose the diff base for saving a template as an overlay.

        When the template declares a parent, the overlay must diff against the parent's
        fully-merged template so inherited values don't redundantly appear in the child's
        YAML. The parent must already be in the registry; if not, raise ValueError rather
        than silently diffing against system defaults (which would emit inherited values
        into the child's overlay).

        Precedence mirrors load: an explicit parent_project_id (portable) wins and is
        looked up directly in the registry; otherwise the legacy parent_project_path is
        resolved by filesystem path. Per-platform path mappings are reduced to the active
        platform's value first; a mapping with no matching key and no `default` falls back
        to system defaults (no parent on this OS).
        """
        if template.parent_project_id is not None:
            parent_info = self._successfully_loaded_project_templates.get(template.parent_project_id)
            if parent_info is None:
                msg = (
                    f"parent project id '{template.parent_project_id}' is not loaded. "
                    f"Load the parent before saving the child."
                )
                raise ValueError(msg)
            return parent_info.template

        selected_parent = select_project_path(template.parent_project_path)
        if selected_parent is not None:
            lookup = self._resolve_parent_path_for_lookup(selected_parent, anchor=project_path)
            if lookup.path is None:
                msg = f"parent_project_path '{selected_parent}' could not be resolved: {lookup.reason}"
                raise ValueError(msg)
            parent_id = lookup.path
            parent_info = self._successfully_loaded_project_templates.get(parent_id)
            if parent_info is None:
                msg = (
                    f"parent project '{selected_parent}' (resolved to '{parent_id}') is not loaded. "
                    f"Load the parent before saving the child."
                )
                raise ValueError(msg)
            return parent_info.template

        return default_template_for_version(template.project_template_schema_version)

    def persist_project_variables(self, project_id: str) -> str | None:  # noqa: PLR0911 — each failure gate returns its own error string
        """Write a project's current stored variables back to its project.yml (#5142).

        Called by VariablesManager after a successful runtime write to a stored project
        variable. Rebuilds template.variables from the live stored layer (value, type,
        permission per entry), serializes the template as an overlay against its parent
        base, and writes the file directly — deliberately NOT via
        on_save_project_template_request, whose cache invalidation would evict this
        project and discard the very stored layer that was just written.

        Returns an error string on failure (caller logs it), None on success. In-file
        projects only: a project with no file path (e.g. system defaults) returns an
        error since there is nowhere to persist.
        """
        project_info = self._successfully_loaded_project_templates.get(project_id)
        if project_info is None:
            return f"project '{project_id}' is not loaded"
        if project_info.project_file_path is None:
            return f"project '{project_id}' has no backing file to persist to"

        # Rebuild template.variables from the live layer. VariablesManager gates every
        # project-variable write against the strict schema (str/int, value agrees with
        # declared type), so validation here cannot fail for writes made through the API —
        # but persist must never raise past an already-acknowledged write, so guard anyway
        # and report which entry is unpersistable instead of crashing (or coercing).
        stored_variables = self.engine.variables_manager.stored_project_variables(project_id)
        rebuilt: dict[str, ProjectVariableDef] = {}
        for variable in stored_variables:
            try:
                rebuilt[variable.name] = ProjectVariableDef(
                    name=variable.name,
                    value=variable.value,
                    type=variable.type,  # type: ignore[arg-type] — gated at the write boundary; ValidationError caught below
                    permission=variable.permission,
                )
            except ValidationError as e:
                return f"variable '{variable.name}' cannot be persisted: {e}"
        project_info.template.variables = rebuilt

        try:
            base_template = self._overlay_base_for_template(project_info.template, project_info.project_file_path)
        except ValueError as e:
            return str(e)

        try:
            yaml_content = project_info.template.to_overlay_yaml(base_template)
        except Exception as e:  # mirror on_save_project_template_request's broad serialization guard
            return f"YAML serialization failed: {e}"

        try:
            File(str(project_info.project_file_path)).write_text(yaml_content)
        except FileWriteError as e:
            return f"file write failed: {e}"

        return None

    @handles(UpgradeProjectSchemaRequest)
    async def on_upgrade_project_schema_request(  # noqa: PLR0911
        self, request: UpgradeProjectSchemaRequest
    ) -> UpgradeProjectSchemaResultSuccess | UpgradeProjectSchemaResultFailure:
        """Electively upgrade a loaded project to the latest schema major and re-save.

        A within-major advance happens automatically on save; this performs the explicit,
        opt-in crossing of a major boundary so the project ADOPTS the new major's defaults.

        It re-reads the project's own on-disk OVERLAY (its explicit customizations only -- NOT
        the merged template, whose inherited fields were materialized to the old-major values at
        load), restamps that overlay to the latest version, and re-merges it onto the new-major
        base. Re-saving that merged template diffs it back against the same new-major base, so a
        field the user never overrode is omitted and falls through to the NEW default, while
        genuine user overrides survive. BREAKING: a project's effective workspace/library/file
        layout can change, which is exactly the point of crossing a major.

        Only a parentless project can adopt the new defaults this way: its merge base is the
        latest-major default template. A child's merge base is its parent's resolved template, which
        each ancestor resolves against ITS OWN major, so a child cannot adopt new-major defaults while
        its parent is still on the old major. Such a child is refused (upgrade the parent first) rather
        than re-stamped to a version label its inherited layout does not match.

        Failure cases (evaluated first): not loaded, no backing file, already at/ahead of the
        latest major (or an unparsable version), the overlay can't be re-read, the parent chain is
        still on an older major, or the re-save fails. Only then is the upgrade performed.
        """
        project_info = self._successfully_loaded_project_templates.get(request.project_id)
        if project_info is None:
            return UpgradeProjectSchemaResultFailure(
                result_details=(
                    f"Attempted to upgrade project '{request.project_id}'. Failed because it is not loaded."
                ),
            )
        if project_info.project_file_path is None:
            return UpgradeProjectSchemaResultFailure(
                result_details=(
                    f"Attempted to upgrade project '{request.project_id}'. "
                    f"Failed because it has no backing file (e.g. system defaults)."
                ),
            )

        previous_version = project_info.template.project_template_schema_version
        latest_version = ProjectTemplate.LATEST_SCHEMA_VERSION
        # Only upgrade STRICTLY older majors. A project already at -- or somehow ahead of (a
        # future major opened on an older engine, which the load path accepts forward-compat)
        # -- the latest major must not be touched: restamping it down to latest would be a
        # silent schema DOWNGRADE re-saved against an older baseline, contradicting the
        # never-downgrade contract in _version_to_write. schema_major_or_none keeps this from
        # raising on a malformed version (the load path tolerates one, so this must too).
        previous_major = schema_major_or_none(previous_version)
        latest_major = schema_major_or_none(latest_version)
        if previous_major is None or latest_major is None or previous_major >= latest_major:
            return UpgradeProjectSchemaResultFailure(
                result_details=(
                    f"Attempted to upgrade project '{request.project_id}'. "
                    f"Failed because its schema version '{previous_version}' is not an older major "
                    f"than the latest '{latest_version}' (or is unparsable)."
                ),
            )

        # Re-read the project's OWN overlay (explicit fields only) so inherited values are NOT
        # carried over as old-major pins. Restamp it to the latest version, then re-merge onto
        # the base for that version + the project's parent chain (the same base the save path
        # re-diffs against), so un-overridden fields adopt the new-major defaults.
        project_file_path = project_info.project_file_path
        overlay_load = await self._read_overlay(project_file_path, record_status=False)
        if isinstance(overlay_load, LoadProjectTemplateResultFailure):
            return UpgradeProjectSchemaResultFailure(
                result_details=(
                    f"Attempted to upgrade project '{request.project_id}'. "
                    f"Failed because its project file could not be re-read: {overlay_load.result_details}"
                ),
            )
        _, overlay = overlay_load
        upgraded_overlay = overlay._replace(project_template_schema_version=latest_version)

        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        # The resolved ancestors are discarded: this walk only computes a merge base for the
        # re-stamped overlay, and the load that registered this project already registered them.
        base_template = await self._resolve_parent_chain(
            upgraded_overlay,
            project_file_path,
            validation,
            visited={canonicalize_for_identity(project_file_path)},
            resolved_ancestors=[],
        )
        if base_template is None or not validation.is_usable():
            return UpgradeProjectSchemaResultFailure(
                result_details=(
                    f"Attempted to upgrade project '{request.project_id}'. "
                    f"Failed because the upgraded template could not be resolved against the latest base."
                ),
            )

        # Refuse to upgrade a child whose parent chain is still on an older major. The merge base is
        # the parent's fully-resolved template, and each ancestor resolves against ITS OWN declared
        # major (see _resolve_parent_chain), so a child re-stamped to the latest major but merged onto
        # a v0-derived base would keep the old-major defaults for every field it never overrode --
        # reporting a successful major upgrade while its effective layout does not change. Only a
        # parentless project (whose base is the latest-major default template) can actually adopt the
        # new defaults here. A parented child must upgrade the top of its chain first. schema_major_or_none
        # tolerates a malformed base version the same way the guards above tolerate the project's own.
        base_major = schema_major_or_none(base_template.project_template_schema_version)
        if base_major is None or base_major < latest_major:
            return UpgradeProjectSchemaResultFailure(
                result_details=(
                    f"Attempted to upgrade project '{request.project_id}'. "
                    f"Failed because its parent project is still on an older schema major "
                    f"('{base_template.project_template_schema_version}'); a child inherits its parent's "
                    f"defaults, so upgrade the parent (the top of the chain) to '{latest_version}' first."
                ),
            )

        upgraded_template = ProjectTemplate.merge(base_template, upgraded_overlay, validation)

        save_result = self.on_save_project_template_request(
            SaveProjectTemplateRequest(
                project_path=project_file_path,
                template_data=upgraded_template.model_dump(mode="json"),
            )
        )
        if isinstance(save_result, SaveProjectTemplateResultFailure):
            return UpgradeProjectSchemaResultFailure(
                result_details=(
                    f"Attempted to upgrade project '{request.project_id}'. "
                    f"Failed because the re-save failed: {save_result.result_details}"
                ),
            )

        return UpgradeProjectSchemaResultSuccess(
            project_id=request.project_id,
            previous_schema_version=previous_version,
            new_schema_version=latest_version,
            result_details=(
                f"Upgraded project '{request.project_id}' from schema '{previous_version}' "
                f"to '{latest_version}'. The project now adopts the new-major defaults; its "
                f"effective workspace/library/file layout may have changed."
            ),
        )

    @handles(ValidateProjectTemplateRequest)
    def on_validate_project_template_request(
        self, request: ValidateProjectTemplateRequest
    ) -> ValidateProjectTemplateResultSuccess:
        """Dry-run validate a template dict.

        Runs the same validation the load path runs (pydantic model validation
        plus macro parsing for situations and directories), but does not touch
        disk or the template registry. Always returns Success; callers inspect
        `validation.status` to decide whether the template is usable.
        """
        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)

        try:
            template = ProjectTemplate.model_validate(request.template_data)
        except ValidationError as e:
            for error in e.errors():
                field_path = ".".join(str(loc) for loc in error["loc"])
                validation.add_error(field_path=field_path, message=error["msg"])
            return ValidateProjectTemplateResultSuccess(
                validation=validation,
                result_details=f"Template validation failed with {len(validation.problems)} problem(s)",
            )

        self._parse_situation_macros(template.situations, validation)
        self._parse_directory_macros(template.directories, validation)
        self._check_parent_chain_cycles(template, validation, request.project_id)

        if validation.status == ProjectValidationStatus.GOOD:
            details = "Template is valid"
        else:
            details = f"Template validation found {len(validation.problems)} problem(s) (status: {validation.status})"
        return ValidateProjectTemplateResultSuccess(validation=validation, result_details=details)

    def _check_parent_chain_cycles(
        self,
        template: ProjectTemplate,
        validation: ProjectValidationInfo,
        editing_project_id: str | None,
    ) -> None:
        """Walk the parent chain through the registry and report any cycle.

        Only consults `_successfully_loaded_project_templates` (no disk I/O), so
        it catches the common GUI scenario where the user picks a parent whose
        own ancestry transitively points back to itself. A parent that isn't
        registered yet is silently allowed; the load path catches truly missing
        parents and cycles.

        The walk is conducted in id-space: every parent link is reduced to the
        parent's project id before comparison, so an opaque GUID id and a legacy
        path-string id are compared consistently. `editing_project_id` (the id of
        the project being edited) seeds the visited set *verbatim* (not
        canonicalized -- an id is not a path) so a cycle that includes "myself"
        (the user picks a parent that points back at the project being edited)
        is detected.

        A `parent_project_id` link is already an id. A legacy `parent_project_path`
        is resolved to a canonical path -- relative paths against the *containing*
        project's file path, taken from the registry, not from the opaque id --
        and then mapped to the parent's registered id; an unregistered legacy
        parent uses its canonical path string as its id (the legacy bridge).
        """
        visited: set[str] = set()
        if editing_project_id is not None:
            visited.add(editing_project_id)

        # Reverse map so a legacy parent_project_path link resolves to the
        # parent's real (id-keyed) registry key rather than its path string.
        file_path_to_id: dict[Path, ProjectID] = {
            info.project_file_path: pid
            for pid, info in self._successfully_loaded_project_templates.items()
            if info.project_file_path is not None
        }

        # Anchor for resolving the first hop's relative legacy path is the
        # editing project's own file path from the registry. A brand-new project
        # being validated is not registered yet, so the anchor is None and a
        # relative parent_project_path simply can't be resolved here (load-time
        # detection still applies). The opaque id is never used as a path anchor.
        editing_info = (
            self._successfully_loaded_project_templates.get(editing_project_id)
            if editing_project_id is not None
            else None
        )
        current_template: ProjectTemplate | None = template
        current_anchor: Path | None = editing_info.project_file_path if editing_info is not None else None
        while current_template is not None:
            parent_id = self._reduce_parent_link_to_id(current_template, current_anchor, file_path_to_id)
            if parent_id is None:
                return
            if parent_id in visited:
                field_path = (
                    "parent_project_id" if current_template.parent_project_id is not None else "parent_project_path"
                )
                validation.add_error(
                    field_path=field_path,
                    message=f"Cycle detected in parent chain at '{parent_id}'",
                )
                return
            visited.add(parent_id)
            parent_info = self._successfully_loaded_project_templates.get(parent_id)
            if parent_info is None:
                return
            current_template = parent_info.template
            current_anchor = parent_info.project_file_path

    def _reduce_parent_link_to_id(
        self,
        template: ProjectTemplate | ProjectOverlayData,
        anchor: Path | None,
        file_path_to_id: dict[Path, ProjectID],
    ) -> str | None:
        """Reduce a template's parent link to the parent's project id.

        Accepts either a merged ProjectTemplate (live walk) or a raw ProjectOverlayData (offline
        walk); both expose the parent_project_id / parent_project_path fields this reads.

        `parent_project_id` wins and is returned verbatim. Otherwise the legacy
        `parent_project_path` is reduced to the active platform's value, resolved
        against `anchor` (canonicalized), and mapped to the parent's registered id;
        an unregistered legacy parent uses its canonical path string as its id
        (the legacy bridge). Returns None when there is no parent link, when a
        per-platform path has no entry for this OS, or when the path could not be
        resolved -- `_resolve_parent_path_for_lookup` logs why in that last case,
        including when `anchor` is None and the value is relative.
        """
        if template.parent_project_id is not None:
            return template.parent_project_id
        selected_parent = select_project_path(template.parent_project_path)
        if selected_parent is None:
            return None
        lookup = self._resolve_parent_path_for_lookup(selected_parent, anchor)
        if lookup.path is None:
            return None
        return file_path_to_id.get(Path(lookup.path), lookup.path)

    def _resolve_parent_path_for_lookup(self, raw_parent: str, anchor: Path | str | None) -> ParentLinkLookup:
        """Resolve a stored parent_project_path to a canonical registry key.

        Expands `~` and shell environment variables, then resolves a still-relative path against
        `anchor` (the containing template's file path), via the shared resolve_project_path_field so
        this field agrees with workspace_dir / libraries_dir. A link that cannot be resolved is no
        link: inventing an anchor-relative path containing a literal `${NAME}` would silently break
        the parent chain and every value that inherits along it.

        Every miss comes back with its reason and is logged here, including the relative-with-no-
        anchor case -- `anchor` is legitimately None when validating a template that is not in the
        registry yet, and a caller given a bare None cannot tell that apart from an unset variable.

        `anchor` is coerced to `Path` defensively because request payloads
        deserialized over the wire arrive with `project_path` as a `str`.
        """
        if anchor is None:
            anchor_dir = None
        else:
            anchor_dir = Path(anchor).parent

        resolution = resolve_project_path_field(raw_parent, anchor_dir)
        if resolution.path is None:
            reason = self._describe_unresolved_path(resolution)
            logger.warning(
                "Project %s declares parent_project_path as %r, which cannot be resolved (%s). "
                "Treating it as having no parent.",
                # A None anchor is the unregistered case, not a project literally named None: the
                # validate handler is path-less, so a template it has never seen on disk has no file.
                f"'{anchor}'" if anchor is not None else "being validated (it has no file of its own yet)",
                raw_parent,
                reason,
            )
            return ParentLinkLookup(path=None, reason=reason)
        return ParentLinkLookup(path=str(resolution.path), reason=None)

    @handles(UnregisterProjectTemplateRequest)
    def on_unregister_project_template_request(  # noqa: C901, PLR0912
        self, request: UnregisterProjectTemplateRequest
    ) -> UnregisterProjectTemplateResultSuccess | UnregisterProjectTemplateResultFailure:
        """Remove a registered project template from in-memory caches and persisted config.

        Flow:
        1. Verify the project_id is known
        2. Remove from _successfully_loaded_project_templates and _registered_template_status
        3. Remove from PROJECTS_TO_REGISTER_KEY in user config
        4. If this was the current project, clear the current project
        """
        project_id = request.project_id

        # Locate the project's file path (the locator) from its id. A loaded
        # project carries its path in ProjectInfo; a legacy / failed-load entry
        # is only tracked in the Path-keyed status map, where its id IS its path
        # string. Either way we resolve to the canonical file path so the
        # path-keyed status map and the path-list persistence can be cleaned up.
        loaded_info = self._successfully_loaded_project_templates.get(project_id)
        file_path: Path | None = None
        if loaded_info is not None:
            file_path = loaded_info.project_file_path
        elif Path(project_id) in self._registered_template_status:
            file_path = Path(project_id)

        if project_id not in self._successfully_loaded_project_templates and file_path is None:
            return UnregisterProjectTemplateResultFailure(
                result_details=f"Attempted to unregister project template '{project_id}'. Failed because it is not registered.",
            )

        # Remove from in-memory caches: the registry is id-keyed, the status map
        # is path-keyed. Drop the project's stored-variable bag with it.
        self._successfully_loaded_project_templates.pop(project_id, None)
        self.engine.variables_manager.remove_project_variables(project_id)
        if file_path is not None:
            self._registered_template_status.pop(file_path, None)

        # Remove from persisted config so it is not reloaded on restart.
        # PROJECTS_TO_REGISTER_KEY stores file paths, so filter by canonical-path
        # equality rather than comparing against the (possibly non-path) id.
        if file_path is not None:
            try:
                registered: list[str | dict | PerPlatformProjectPath] = (
                    self._config_manager.get_config_value(PROJECTS_TO_REGISTER_KEY, default=[]) or []
                )
                updated: list[str | dict | PerPlatformProjectPath] = []
                for entry in registered:
                    if isinstance(entry, dict):
                        try:
                            selected = select_project_path(PerPlatformProjectPath.model_validate(entry))
                        except ValidationError:
                            updated.append(entry)
                            continue
                    else:
                        selected = select_project_path(entry)
                    if selected is not None and canonicalize_for_identity(selected) == file_path:
                        continue
                    updated.append(entry)
                self._config_manager.set_config_value(PROJECTS_TO_REGISTER_KEY, updated)
            except Exception:
                logger.warning("Failed to remove project path '%s' from persisted config", file_path)

        # If this was the active project, fall back to system defaults (in-memory
        # and persisted) so the next restart doesn't try to restore a project
        # that is no longer registered.
        if self._current_project_id == project_id:
            self._current_project_id = SYSTEM_DEFAULTS_KEY
            try:
                self._config_manager.set_config_value("project_file", None)
            except Exception:
                logger.warning("Failed to clear project_file from config after unregister")

        return UnregisterProjectTemplateResultSuccess(
            result_details=f"Successfully unregistered project template '{project_id}'",
        )

    @handles(AttemptMatchPathAgainstMacroRequest)
    def on_match_path_against_macro_request(
        self, request: AttemptMatchPathAgainstMacroRequest, workflow: WorkflowRuntime | None = None
    ) -> AttemptMatchPathAgainstMacroResultSuccess | AttemptMatchPathAgainstMacroResultFailure:
        """Attempt to match a path against a macro schema and extract variables.

        Flow:
        1. Seed the variable bag with the caller's ``known_variables``.
        2. If ``auto_resolve_builtins`` is set, inject builtins derived from the
           selected project (request.project_id; None = current) via
           ``_resolve_builtins_into_bag``. The shared helper enforces the
           "no silent override of builtins" policy: a caller who supplied a
           conflicting value for a builtin gets a hard failure.
        3. Call ParsedMacro.extract_variables() with the merged bag.
        4. If match succeeds, return success with extracted_variables.
        5. If match fails, return success with match_failure (not an error).
        """
        merged_known_variables: MacroVariables = dict(request.known_variables)
        if request.auto_resolve_builtins:
            project_info = self.project_info_for_request(request.project_id)
            if project_info is None and request.project_id is not None:
                # The caller asked to resolve builtins against a SPECIFIC project that
                # isn't loaded — silently matching without them would lie. No current
                # project (project_id=None) keeps the shipped silent-skip behavior below.
                return AttemptMatchPathAgainstMacroResultFailure(
                    result_details=(
                        f"Attempted to match path '{request.file_path}' against macro "
                        f"'{request.parsed_macro.template}'. Failed because {_project_selection_failure(request.project_id)}"
                    ),
                )
            if project_info is not None:
                resolution = self._resolve_builtins_into_bag(
                    merged_known_variables,
                    BUILTIN_VARIABLES,
                    project_info,
                    workflow,
                )
                if resolution.conflicts:
                    return AttemptMatchPathAgainstMacroResultFailure(
                        result_details=(
                            f"Attempted to match path '{request.file_path}' against macro "
                            f"'{request.parsed_macro.template}'. Failed because caller-supplied "
                            f"known_variables conflict with project-derived builtin values: "
                            f"{', '.join(sorted(resolution.conflicts))}"
                        ),
                    )
                # POSIX-normalize auto-resolved directory builtins so reverse-match
                # works cross-platform. Macro templates use forward-slash separators
                # (the authoring convention); on Windows the builtins come back with
                # backslashes and the literal-text comparison between segments would
                # then fail. Only touch auto-resolved values — a caller who supplied
                # their own known_variables gets them used verbatim. Non-directory
                # builtins (workflow_name, project_name, ...) aren't paths, so they
                # pass through untouched.
                for builtin_name in BUILTIN_VARIABLES:
                    if builtin_name in request.known_variables:
                        continue
                    builtin_info = _BUILTIN_VARIABLE_INFO.get(builtin_name)
                    if builtin_info is None or not builtin_info.is_directory:
                        continue
                    value = merged_known_variables.get(builtin_name)
                    if isinstance(value, str):
                        merged_known_variables[builtin_name] = Path(value).as_posix()

        extracted = request.parsed_macro.extract_variables(
            request.file_path,
            merged_known_variables,
            self._secrets_manager,
        )

        if extracted is None:
            # Pattern didn't match - this is a normal outcome, not an error
            return AttemptMatchPathAgainstMacroResultSuccess(
                extracted_variables=None,
                match_failure=MacroMatchFailure(
                    failure_reason=MacroMatchFailureReason.STATIC_TEXT_MISMATCH,
                    expected_pattern=request.parsed_macro.template,
                    known_variables_used=merged_known_variables,
                    error_details=f"Path '{request.file_path}' does not match macro pattern",
                ),
                result_details=f"Attempted to match path '{request.file_path}' against macro '{request.parsed_macro.template}'. Pattern did not match",
            )

        # Pattern matched successfully
        return AttemptMatchPathAgainstMacroResultSuccess(
            extracted_variables=extracted,
            match_failure=None,
            result_details=f"Successfully matched path '{request.file_path}' against macro '{request.parsed_macro.template}'. Extracted {len(extracted)} variables",
        )

    @handles(GetStateForMacroRequest)
    def on_get_state_for_macro_request(
        self, request: GetStateForMacroRequest, workflow: WorkflowRuntime | None = None
    ) -> GetStateForMacroResultSuccess | GetStateForMacroResultFailure:
        """Analyze a macro and return comprehensive state information.

        Flow:
        1. Select the project (request.project_id; None = current)
        2. Get template from the selected project
        3. For each variable, determine if it's:
           - A directory (from template)
           - User-provided (from request)
           - A builtin
        4. Check for conflicts:
           - User providing directory name
           - User overriding builtin with different value
        5. Calculate what's satisfied vs missing
        6. Determine if resolution would succeed
        """
        project_info = self.project_info_for_request(request.project_id)
        if project_info is None:
            return GetStateForMacroResultFailure(
                result_details=f"Attempted to analyze macro state. Failed because {_project_selection_failure(request.project_id)}",
            )

        template = project_info.template

        all_variables = request.parsed_macro.get_variables()
        directory_names = set(template.directories.keys())
        user_provided_names = set(request.variables.keys())

        satisfied_variables: set[str] = set()
        missing_required_variables: set[str] = set()
        conflicting_variables: set[str] = set()

        # Run the shared "merge builtins, detect conflicts" pass so state analysis
        # and actual resolution agree on what counts as a conflict (path-aware
        # compare for directory builtins, etc.). We use a throwaway bag because
        # state analysis reports what the caller would hit at resolve time
        # without mutating the request.
        referenced_names = {vi.name for vi in all_variables}
        analysis_bag: MacroVariables = dict(request.variables)
        builtin_resolution = self._resolve_builtins_into_bag(analysis_bag, referenced_names, project_info, workflow)
        # An unavailable required builtin is fatal here too — mirrors the path
        # handler so callers don't see "looks resolvable" when it actually isn't.
        for var_info in all_variables:
            unavailable_reason = builtin_resolution.unavailable.get(var_info.name)
            if unavailable_reason is not None and var_info.is_required:
                return GetStateForMacroResultFailure(
                    result_details=f"Attempted to analyze macro state. Failed because builtin variable '{var_info.name}' cannot be resolved: {unavailable_reason}",
                )
        conflicting_variables.update(builtin_resolution.conflicts)

        # A referenced name is satisfied if ANY source can fill it: directory, caller,
        # available builtin, or stored project variable.
        available_builtins = BUILTIN_VARIABLES - set(builtin_resolution.unavailable)
        satisfiable_names = directory_names | user_provided_names | available_builtins

        # Stored project variables satisfy names too — state analysis must agree with
        # on_get_path_for_macro_request, which fills them into the resolution bag
        # (below caller-supplied, above project env). Same substitutable-type filter,
        # same laziness: only consult VariablesManager when a referenced name is not
        # already satisfiable from this project's own sources.
        referenced_unsatisfied = {vi.name for vi in all_variables if vi.name not in satisfiable_names}
        if referenced_unsatisfied:
            stored_substitutable_names = set(
                _substitutable_stored_values(
                    self.engine.variables_manager.stored_project_variable_values(project_info.project_id)
                )
            )
            satisfiable_names |= stored_substitutable_names

        for var_info in all_variables:
            var_name = var_info.name

            if var_name in directory_names and var_name in user_provided_names:
                conflicting_variables.add(var_name)

            if var_name in satisfiable_names:
                satisfied_variables.add(var_name)
            elif var_info.is_required:
                missing_required_variables.add(var_name)

        can_resolve = len(missing_required_variables) == 0 and len(conflicting_variables) == 0

        return GetStateForMacroResultSuccess(
            all_variables=all_variables,
            satisfied_variables=satisfied_variables,
            missing_required_variables=missing_required_variables,
            conflicting_variables=conflicting_variables,
            can_resolve=can_resolve,
            result_details=f"Analyzed macro with {len(all_variables)} variables: {len(satisfied_variables)} satisfied, {len(missing_required_variables)} missing, {len(conflicting_variables)} conflicting",
        )

    @handles(ActivateWorkspaceProjectRequest)
    async def on_activate_workspace_project_request(
        self, request: ActivateWorkspaceProjectRequest
    ) -> ActivateWorkspaceProjectResultSuccess | ActivateWorkspaceProjectResultFailure:
        """Resolve and activate the workspace project before initialization completes.

        Called by the app orchestrator after role setup but before the
        AppInitializationComplete broadcast, mirroring the CLI executor which loads
        its project file first. Establishing the project's config/workspace/env
        layers now means LibraryManager loads libraries against the correct
        workspace (enforcing the project's engine_version and library pins) when the
        init event fires, instead of against the default workspace.

        Runs before `_initialization_complete` is set, so the activation it triggers
        establishes config/workspace/env layers but skips the in-handler library
        reload (LibraryManager performs the correctly-scoped load on init). A boot
        with no workspace project is a no-op success; a project that resolves but
        fails to load or activate is a failure (the detail comes from
        `_load_workspace_project`). With `fail_if_project_file_missing`, a `project_file`
        that names a missing file is also a failure. The engine_version gate is
        intentionally deferred to LibraryManager at boot (soft-log); this handler
        reports load/activation failure only, not gate failure.
        """
        if request.fail_if_project_file_missing:
            missing_project_path = self._missing_configured_project_file_path()
            if missing_project_path is not None:
                return ActivateWorkspaceProjectResultFailure(
                    result_details=f"Attempted to activate configured project at '{missing_project_path}'. "
                    "Failed because the project_file config setting points to a file that does not exist",
                )

        workspace_project_path = self._resolve_project_file_path()
        if workspace_project_path is None:
            return ActivateWorkspaceProjectResultSuccess(
                result_details="No workspace project found; system defaults remain active",
            )

        failure_detail = await self._load_workspace_project()
        if failure_detail is not None:
            return ActivateWorkspaceProjectResultFailure(
                result_details=f"Attempted to activate workspace project at '{workspace_project_path}'. "
                f"Failed because {failure_detail}",
            )

        return ActivateWorkspaceProjectResultSuccess(
            result_details=f"Activated workspace project: {self._current_project_id}",
        )

    @handles(ExportProjectRequest)
    def on_export_project_request(
        self, request: ExportProjectRequest
    ) -> ExportProjectResultSuccess | ExportProjectResultFailure:
        """Package a loaded project and its dependencies into a portable .zip.

        Validates that the project is loaded and file-backed and that the
        destination's parent directory exists, then hands the project base dir and
        its adjacent griptape_nodes_config.json to package_project_to_zip. Secret
        VALUES never leave the machine: only required secret KEY names travel.

        Any loaded project may be exported, active or not. The library/asset
        content is read from the exported project's own files and is correct
        regardless. The required-secret-KEY list, however, is derived from the
        engine's merged global config and is most accurate when the exported
        project is the active one (see _collect_required_secret_keys).
        """
        project_info = self._successfully_loaded_project_templates.get(request.project_id)
        if project_info is None:
            return ExportProjectResultFailure(
                result_details=f"Attempted to export project '{request.project_id}'. Failed because it is not loaded.",
            )
        if project_info.project_file_path is None:
            return ExportProjectResultFailure(
                result_details=(
                    f"Attempted to export project '{request.project_id}'. "
                    f"Failed because it has no backing file (e.g. system defaults)."
                ),
            )

        # Coerce destination_path at the boundary. Unlike the preview/import
        # requests, cattrs does NOT coerce this field from its wire string: this
        # request also carries project_id: ProjectID, and ProjectID is a
        # TYPE_CHECKING-only forward reference (project_events cannot import
        # project_manager at runtime without a cycle). get_type_hints() therefore
        # raises NameError for the whole class and cattrs falls back to a
        # no-coercion structure, so destination_path arrives as str.
        destination_path = Path(request.destination_path)
        if not destination_path.parent.is_dir():
            return ExportProjectResultFailure(
                result_details=(
                    f"Attempted to export project '{request.project_id}' to '{destination_path}'. "
                    f"Failed because the destination directory '{destination_path.parent}' does not exist."
                ),
            )

        project_dir = project_info.project_file_path.parent
        adjacent_config = self._config_manager.read_config_file(project_dir / "griptape_nodes_config.json")
        required_secret_keys = self._collect_required_secret_keys()

        try:
            result = package_project_to_zip(
                self.engine, project_info, adjacent_config, destination_path, required_secret_keys
            )
        except (RuntimeError, OSError) as err:
            return ExportProjectResultFailure(
                result_details=(
                    f"Attempted to export project '{request.project_id}' to '{destination_path}'. "
                    f"Failed during packaging because {err}"
                ),
            )

        logger.info("Exported project '%s' to '%s'", request.project_id, result.archive_path)
        return ExportProjectResultSuccess(
            archive_path=result.archive_path,
            referenced_libraries=result.referenced_library_names,
            copied_libraries=result.copied_library_names,
            required_secret_keys=result.required_secret_keys,
            warnings=result.warnings,
            result_details=f"Exported project '{request.project_id}' to '{result.archive_path}'.",
        )

    @handles(PreviewImportProjectRequest)
    def on_preview_import_project_request(
        self, request: PreviewImportProjectRequest
    ) -> PreviewImportProjectResultSuccess | PreviewImportProjectResultFailure:
        """Read a project package's manifest without extracting it (read-only).

        Surfaces the manifest plus the required secret keys that are unset in the
        current environment, computed via get_secret(should_error_on_not_found=False)
        so nothing is written.
        """
        validation = self._read_and_validate_manifest(request.archive_path)
        if validation.manifest is None:
            return PreviewImportProjectResultFailure(
                result_details=(
                    f"Attempted to preview project package '{request.archive_path}'. "
                    f"Failed because {validation.failure_reason}"
                ),
            )
        manifest = validation.manifest

        required_secret_keys = manifest.get("required_secret_keys", [])
        unset_secret_keys = self._compute_unset_secret_keys(required_secret_keys)
        return PreviewImportProjectResultSuccess(
            manifest=manifest,
            unset_secret_keys=unset_secret_keys,
            result_details=f"Read manifest from project package '{request.archive_path}'.",
        )

    @handles(ImportProjectRequest)
    async def on_import_project_request(
        self, request: ImportProjectRequest
    ) -> ImportProjectResultSuccess | ImportProjectResultFailure:
        """Extract a project package to a target directory and register it.

        Mirrors on_load_project_template_request: the package's base-dir tree is
        extracted 1:1, the optional rename is applied to the extracted YAML, then
        the project is loaded (which persists its path and re-derives a fresh id).
        Macro-defined directories re-resolve against the new location automatically.
        Secrets are never auto-created; required/unset keys are returned for the GUI.
        """
        validation = self._read_and_validate_manifest(request.archive_path)
        if validation.manifest is None:
            return ImportProjectResultFailure(
                result_details=(
                    f"Attempted to import project package '{request.archive_path}'. "
                    f"Failed because {validation.failure_reason}"
                ),
            )
        manifest = validation.manifest

        target_yaml = request.target_directory / WORKSPACE_PROJECT_FILE
        if target_yaml.exists() and not request.overwrite_existing:
            return ImportProjectResultFailure(
                result_details=(
                    f"Attempted to import project package '{request.archive_path}' into "
                    f"'{request.target_directory}'. Failed because a project file already exists at "
                    f"'{target_yaml}' and overwrite_existing is False."
                ),
            )

        try:
            extract_archive(request.archive_path, request.target_directory)
            if request.new_project_name is not None:
                rename_project_template(target_yaml, request.new_project_name)
        except (zipfile.BadZipFile, OSError) as err:
            return ImportProjectResultFailure(
                result_details=(
                    f"Attempted to import project package '{request.archive_path}' into "
                    f"'{request.target_directory}'. Failed during extraction because {err}"
                ),
            )

        load_result = await self.on_load_project_template_request(LoadProjectTemplateRequest(project_path=target_yaml))
        if isinstance(load_result, LoadProjectTemplateResultFailure):
            return ImportProjectResultFailure(
                result_details=(
                    f"Attempted to import project package '{request.archive_path}' into "
                    f"'{request.target_directory}'. Extracted successfully but the project failed to load: "
                    f"{load_result.result_details}"
                ),
            )

        required_secret_keys = manifest.get("required_secret_keys", [])
        unset_secret_keys = self._compute_unset_secret_keys(required_secret_keys)
        warnings = list(manifest.get("warnings", []))

        # Activation can fail without raising (e.g. the imported config's
        # requires_engine is incompatible). The project is still loaded and
        # registered, so this is success-with-caveat: surface the activation
        # failure as a warning rather than masking it behind a clean success.
        if request.set_as_current:
            activation_result = await self.on_set_current_project_request(
                SetCurrentProjectRequest(project_id=load_result.project_id)
            )
            if isinstance(activation_result, SetCurrentProjectResultFailure):
                warnings.append(f"Imported project was not activated: {activation_result.result_details}")

        logger.info("Imported project package '%s' into '%s'", request.archive_path, request.target_directory)
        return ImportProjectResultSuccess(
            project_id=load_result.project_id,
            project_file_path=target_yaml,
            required_secret_keys=required_secret_keys,
            unset_secret_keys=unset_secret_keys,
            warnings=warnings,
            result_details=f"Imported project package '{request.archive_path}' into '{request.target_directory}'.",
        )

    def _read_and_validate_manifest(self, archive_path: Path) -> _ManifestValidation:
        """Read a project package's manifest and check its schema compatibility.

        Returns the parsed manifest on success. On failure returns only the reason
        fragment (no handler prefix) so the preview and import handlers can supply
        their own user-facing wording.
        """
        try:
            manifest = read_manifest(archive_path)
        except (OSError, zipfile.BadZipFile, KeyError, json.JSONDecodeError) as err:
            return _ManifestValidation(manifest=None, failure_reason=str(err))

        if not is_manifest_schema_compatible(manifest):
            return _ManifestValidation(
                manifest=None,
                failure_reason=(
                    f"its manifest schema version "
                    f"'{manifest.get('manifest_schema_version')}' is incompatible with this engine."
                ),
            )

        return _ManifestValidation(manifest=manifest, failure_reason=None)

    def _collect_required_secret_keys(self) -> list[str]:
        """Return the names of secrets the project needs, with NO values.

        Sourced from SecretsManager.secrets_to_register, which is core secrets
        plus library-declared secrets (a config read returning a name->default
        dict). The template.environment field resolves builtins/dirs/shell-env,
        not secrets, so it is not a secret source. GetAllSecretValuesRequest is
        never used: no secret VALUE ever leaves the machine.

        Scoping caveat: secrets_to_register reflects the engine's MERGED GLOBAL
        config (the currently-active project plus its LOADED libraries' declared
        secrets), not the exported project's own adjacent config. Exporting a
        project that is not the active one can therefore both over-report (keys
        the active project's libraries need but the exported one does not) and
        under-report (the exported project's own libraries are not loaded, so
        their declared secrets never reach the global config). Exporting the
        active project yields the closest-to-correct list. Scoping the key list
        to the exported project specifically is deferred.
        """
        return sorted(self._secrets_manager.secrets_to_register.keys())

    def _compute_unset_secret_keys(self, required_secret_keys: list[str]) -> list[str]:
        """Return the subset of required keys with no value in the current environment.

        Uses get_secret(should_error_on_not_found=False) so detection never writes
        a value or raises. Secrets are never auto-created on import.
        """
        return [
            key
            for key in required_secret_keys
            if self._secrets_manager.get_secret(key, should_error_on_not_found=False) is None
        ]

    async def on_app_initialization_complete(self, _payload: AppInitializationComplete) -> None:
        """Activate the boot project when the app initializes.

        Called by EventManager after all libraries are loaded. Resolves the seeded
        boot project (the project_file config setting, else a workspace-default
        griptape-nodes-project.yml) and activates it directly. Only when no seed is
        present, or the seed fails to load or activate, does the engine fall back to
        activating system defaults as the rest state. If a project has already been
        explicitly selected before this event (e.g., by a CLI executor via
        --project-file-path, or the app orchestrator's ActivateWorkspaceProjectRequest),
        preserves that choice and skips seed discovery.

        Activating the seed before system defaults keeps a policy-locked engine bootable:
        one whose policy denies `<system-defaults>` would otherwise abort at that gate
        before ever reaching the project it is permitted to run.

        A worker boots exactly like an orchestrator: it re-derives the current project
        from the same shared on-disk config (project_file / workspace default), so it
        lands on the orchestrator's project for free. The orchestrator persists the
        SYSTEM_DEFAULTS_KEY sentinel when it deliberately stays on system defaults, so a
        worker honoring project_file does not "discover" a workspace griptape-nodes-project.yml
        the orchestrator chose to ignore.
        """
        # If an explicit project was selected before init completed (CLI executor via
        # --project-file-path, or the app orchestrator's ActivateWorkspaceProjectRequest),
        # keep it: load registered projects for visibility and mark init complete.
        explicit_project_selected = self._current_project_id != SYSTEM_DEFAULTS_KEY
        if explicit_project_selected:
            await self._load_registered_projects()
            self._initialization_complete = True
            return

        # Activate the seeded boot project first (project_file config, else the
        # workspace-default griptape-nodes-project.yml). Fall back to system defaults
        # only when there is no seed or the seed fails to load or activate.
        seed_project_path = self._resolve_project_file_path()
        seed_activated = False
        if seed_project_path is not None:
            seed_failure = await self._load_workspace_project()
            if seed_failure is None:
                seed_activated = True
            else:
                logger.error(
                    "Attempted to activate seeded boot project at '%s'. Failed because %s. "
                    "Falling back to system defaults.",
                    seed_project_path,
                    seed_failure,
                )

        if not seed_activated:
            set_request = SetCurrentProjectRequest(project_id=SYSTEM_DEFAULTS_KEY)
            result = await self.on_set_current_project_request(set_request)
            if result.failed():
                logger.error("Failed to set default project as current: %s", result.result_details)
                return
            logger.debug("Successfully loaded default project template")

        # Load any additional project templates previously registered by the user
        await self._load_registered_projects()

        # Subsequent project switches now trigger workspace detection and library
        # reload when the workspace actually changes.
        self._initialization_complete = True

    @handles(GetAllSituationsForProjectRequest)
    def on_get_all_situations_for_project_request(
        self, request: GetAllSituationsForProjectRequest
    ) -> GetAllSituationsForProjectResultSuccess | GetAllSituationsForProjectResultFailure:
        """Get all situation names and schemas from the selected project template (None = current)."""
        project_info = self.project_info_for_request(request.project_id)
        if project_info is None:
            return GetAllSituationsForProjectResultFailure(
                result_details=f"Attempted to get all situations. Failed because {_project_selection_failure(request.project_id)}"
            )

        template = project_info.template
        situations = {situation_name: situation.macro for situation_name, situation in template.situations.items()}
        descriptions = {
            situation_name: (situation.description or "") for situation_name, situation in template.situations.items()
        }

        return GetAllSituationsForProjectResultSuccess(
            situations=situations,
            descriptions=descriptions,
            result_details=f"Successfully retrieved all situations. Found {len(situations)} situations",
        )

    @handles(AttemptMapAbsolutePathToProjectRequest)
    def on_attempt_map_absolute_path_to_project_request(
        self, request: AttemptMapAbsolutePathToProjectRequest, workflow: WorkflowRuntime | None = None
    ) -> AttemptMapAbsolutePathToProjectResultSuccess | AttemptMapAbsolutePathToProjectResultFailure:
        """Find out if an absolute path exists anywhere within a Project directory.

        Returns Success with mapped_path if inside project (macro form returned).
        Returns Success with None if outside project (valid answer: "not in project").
        Returns Failure if operation cannot be performed (no project, no secrets manager).

        Args:
            request: Request containing the absolute path to check
            workflow: The workflow whose folder directories using `{workflow_dir}` resolve to

        Returns:
            Success with mapped_path if path is inside project
            Success with None if path is outside project
            Failure if operation cannot be performed
        """
        # Check prerequisites - return Failure if missing
        project_info = self.project_info_for_request(request.project_id)
        if project_info is None:
            return AttemptMapAbsolutePathToProjectResultFailure(
                result_details=f"Attempted to map absolute path. Failed because {_project_selection_failure(request.project_id)}"
            )

        # Try to map the path
        try:
            mapped_path = self._absolute_path_to_macro_path(request.absolute_path, project_info, workflow)
        except (RuntimeError, NotImplementedError) as e:
            # Variable resolution failed - this is a Failure (can't complete the operation)
            return AttemptMapAbsolutePathToProjectResultFailure(
                result_details=f"Attempted to map absolute path '{request.absolute_path}'. Failed because: {e}"
            )

        # Path successfully checked
        if mapped_path is None:
            # Success: we successfully determined the path is outside project
            return AttemptMapAbsolutePathToProjectResultSuccess(
                mapped_path=None,
                result_details=f"Attempted to map absolute path '{request.absolute_path}'. Path is outside all project directories",
            )

        # Success: path mapped to macro form
        return AttemptMapAbsolutePathToProjectResultSuccess(
            mapped_path=mapped_path,
            result_details=f"Successfully mapped absolute path to '{mapped_path}'",
        )

    def resolve_project_id(self, project_id: str | None) -> str | None:
        """Return the effective loaded-project id for a request-style project_id.

        ``None`` means the current project. Returns None when the effective id does not
        correspond to a loaded project, so callers can treat "unknown project" and "no
        project" uniformly.
        """
        effective = project_id if project_id is not None else self._current_project_id
        if effective not in self._successfully_loaded_project_templates:
            return None
        return effective

    def project_info_for_request(self, project_id: str | None) -> ProjectInfo | None:
        """Return the ProjectInfo a request-style project_id selects, or None.

        ``None`` means the current project; an explicit id selects any loaded project
        (the basis for hypothetical resolution: "how would this resolve on project Y?").
        Returns None when the effective project isn't loaded — callers translate that
        into their own Failure payloads.
        """
        effective = self.resolve_project_id(project_id)
        if effective is None:
            return None
        return self._successfully_loaded_project_templates[effective]

    def project_computed_names(self, *, project_id: str | None) -> frozenset[str]:
        """Return the computed variable names a project defines (builtins + template directories).

        These names form the project's computed namespace: values are derived from live
        context on demand (never stored), and every computed name is reserved — a user flow
        variable may not shadow one. ``project_id=None`` means the current project; an
        unknown project yields an empty set. The set is cached on ProjectInfo at template
        load — names are stable per load even though values are volatile.
        """
        effective = self.resolve_project_id(project_id)
        if effective is None:
            return frozenset()
        project_info = self._successfully_loaded_project_templates[effective]
        return project_info.computed_variable_names

    def _install_project_variables(self, project_id: str, template: ProjectTemplate) -> None:
        """Install a template's declared variables as the project's stored layer in VariablesManager.

        Called on load and reload — the layer is replaced wholesale, so a reload picks up
        template edits and drops entries the template no longer declares. Names that collide
        with computed names (builtins/directories) are installed but shadowed at resolution
        (computed wins within the PROJECT tier); template validation already warns on them.
        """
        layer = VariableLayer()
        for var_name, var_def in template.variables.items():
            layer.set(
                FlowVariable(
                    name=var_name,
                    owning_flow_name=None,
                    type=var_def.type,
                    value=var_def.value,
                    permission=var_def.permission,
                )
            )
        self.engine.variables_manager.set_project_variables(project_id, layer)

    def resolve_project_variable(
        self, name: str, *, project_id: str | None, workflow: WorkflowRuntime | None
    ) -> FlowVariable:
        """Resolve a computed project variable (builtin or template directory) to a snapshot FlowVariable.

        Computed values are derived on every call — context-sensitive (workflow_dir tracks
        `workflow`, workspace_dir the config layer) — and are always READ_ONLY.
        The returned FlowVariable is a plain snapshot safe to serialize.

        Stored (user-defined) project variables are NOT resolved here; those live in
        VariablesManager's project bags. This method covers only the computed namespace.

        Raises ValueError when the project isn't loaded or the name isn't a computed name;
        RuntimeError / NotImplementedError when the value's context isn't ready (e.g.
        MacroNeedsWorkflowError for {workflow_dir} with no workflow).
        """
        return self.computed_variable_resolver(project_id=project_id, workflow=workflow).resolve_computed_variable(name)

    def computed_variable_resolver(
        self, *, project_id: str | None, workflow: WorkflowRuntime | None
    ) -> ProjectVariableResolver:
        """Return a resolver for a project's computed variables that resolves each value once.

        Use one resolver to read several computed variables at the same moment: directories
        reference the same builtins, and `workflow_dir` alone resolves a whole situation macro.
        Values are not refreshed, so do not keep the resolver past the read. Workflow builtins
        answer for `workflow`.

        Raises ValueError when the project isn't loaded.
        """
        effective = self.resolve_project_id(project_id)
        if effective is None:
            msg = f"Project '{project_id}' is not loaded"
            raise ValueError(msg)
        project_info = self._successfully_loaded_project_templates[effective]
        return self._build_variable_resolver(project_info.template, project_info, workflow)

    # Helper methods (private)

    @staticmethod
    def _parse_situation_macros(
        situations: dict[str, SituationTemplate], validation: ProjectValidationInfo
    ) -> dict[str, ParsedMacro]:
        """Parse all situation macros.

        This is called BEFORE creating ProjectInfo to ensure all macros are valid.
        Collects all parsing errors into the validation object instead of raising.

        Args:
            situations: Dictionary of situation templates to parse
            validation: Validation object to collect errors

        Returns:
            Dictionary mapping situation_name to ParsedMacro (only for successfully parsed macros)
        """
        situation_schemas: dict[str, ParsedMacro] = {}

        for situation_name, situation in situations.items():
            try:
                situation_schemas[situation_name] = ParsedMacro(situation.macro)
            except Exception as e:
                validation.add_error(f"situations.{situation_name}.macro", f"Failed to parse macro: {e}")

        return situation_schemas

    @staticmethod
    def _parse_directory_macros(
        directories: dict[str, DirectoryDefinition], validation: ProjectValidationInfo
    ) -> dict[str, ParsedMacro]:
        """Parse all directory macros.

        This is called BEFORE creating ProjectInfo to ensure all macros are valid.
        Collects all parsing errors into the validation object instead of raising.

        Args:
            directories: Dictionary of directory definitions to parse
            validation: Validation object to collect errors

        Returns:
            Dictionary mapping directory_name to ParsedMacro (only for successfully parsed macros)
        """
        directory_schemas: dict[str, ParsedMacro] = {}

        for directory_name, directory_def in directories.items():
            path_macro = directory_def.path_macro
            try:
                if isinstance(path_macro, str):
                    directory_schemas[directory_name] = ParsedMacro(path_macro)
                else:
                    # Per-platform mapping: parse every populated key to validate macro syntax.
                    # Cache the active-platform parse under the directory name so call sites that
                    # consume parsed_directory_schemas keep working.
                    selected = path_macro.select()
                    for platform_key in ("linux", "darwin", "windows", "default"):
                        raw = getattr(path_macro, platform_key)
                        if raw is not None:
                            ParsedMacro(raw)
                    if selected is not None:
                        directory_schemas[directory_name] = ParsedMacro(selected)
            except Exception as e:
                validation.add_error(f"directories.{directory_name}.path_macro", f"Failed to parse macro: {e}")

        return directory_schemas

    def _resolve_builtins_into_bag(
        self,
        bag: MacroVariables,
        considered_names: Iterable[str],
        project_info: ProjectInfo,
        workflow: WorkflowRuntime | None,
    ) -> _BuiltinResolutionResult:
        """Inject project-derived builtin values into ``bag``; flag any caller overrides.

        Single source of truth for the policy "callers may NOT silently override
        builtins with conflicting values." Every handler that mixes user-supplied
        variables with builtins (path resolution, state analysis, reverse-match)
        goes through here so the conflict-detection rule stays consistent.

        For each name in ``considered_names`` that is a builtin:
        - Resolve the builtin from ``project_info``.
        - If ``bag`` already has a value AND it differs from the resolved builtin,
          record a conflict (directory builtins compare as resolved paths; others
          compare as strings).
        - If ``bag`` has no value, inject the resolved builtin.
        - If the builtin can't be resolved (a workflow builtin with no workflow
          raises MacroNeedsWorkflowError, etc.), record the name → underlying exception in
          ``unavailable`` and skip. Callers that treat unavailability of a
          *required* builtin as fatal must check the unavailable map themselves
          and surface the exception text so users can tell which precondition
          is missing; this helper does not raise.

        ``bag`` is mutated in place.
        """
        conflicts: set[str] = set()
        unavailable: dict[str, Exception] = {}
        for var_name in considered_names:
            if var_name not in BUILTIN_VARIABLES:
                continue
            try:
                builtin_value = self._get_builtin_variable_value(var_name, project_info, workflow)
            except (RuntimeError, NotImplementedError) as e:
                unavailable[var_name] = e
                continue
            existing = bag.get(var_name)
            if existing is None:
                bag[var_name] = builtin_value
                continue
            builtin_info = _BUILTIN_VARIABLE_INFO.get(var_name)
            if builtin_info is not None and builtin_info.is_directory:
                resolved_existing = resolve_path_safely(Path(str(existing)))
                resolved_builtin = resolve_path_safely(Path(builtin_value))
                if resolved_existing != resolved_builtin:
                    conflicts.add(var_name)
            elif str(existing) != builtin_value:
                conflicts.add(var_name)
        return _BuiltinResolutionResult(conflicts=conflicts, unavailable=unavailable)

    def _get_builtin_variable_value(
        self, var_name: str, project_info: ProjectInfo, workflow: WorkflowRuntime | None
    ) -> str:
        """Get the value of a single builtin variable.

        Args:
            var_name: Name of the builtin variable
            project_info: Information about the current project
            workflow: The workflow handed to the request, which `workflow_name` and `workflow_dir`
                answer for

        Returns:
            String value of the builtin variable

        Raises:
            ValueError: If var_name is not a recognized builtin variable
            NotImplementedError: If builtin variable is not yet implemented
            MacroNeedsWorkflowError: If var_name is a workflow builtin and there is no workflow
        """
        match var_name:
            case "project_dir":
                return str(project_info.project_base_dir)

            case "project_name":
                msg = f"{BUILTIN_PROJECT_NAME} not yet implemented"
                raise NotImplementedError(msg)

            case "workspace_dir":
                return self._resolve_builtin_workspace_dir()

            case "workflow_name":
                if workflow is None:
                    raise MacroNeedsWorkflowError(var_name)
                return self.engine.workflow_registry.get(workflow.workflow_id).name

            case "workflow_dir":
                if workflow is None:
                    raise MacroNeedsWorkflowError(var_name)
                return self._resolve_workflow_dir(project_info, workflow)

            case "static_files_dir":
                return self._config_manager.get_config_value("static_files_directory", default="staticfiles")

            case _:
                msg = f"Unknown builtin variable: {var_name}"
                raise ValueError(msg)

        # Unreachable at runtime — `case _:` above catches everything. Present so
        # static analyzers (CodeQL) can prove the function never implicitly returns None.
        msg = f"Unknown builtin variable: {var_name}"
        raise ValueError(msg)

    def workflow_context_for_dispatch(self, workflow: WorkflowRuntime) -> WorkflowContextSnapshot:
        """`workflow`'s context, in the form another engine can adopt.

        Raw context, not resolved paths: the adopting engine then derives every workflow-dependent
        value through its own normal code paths, so the two cannot drift and a new derived value
        needs no new handoff.
        """
        entry = self.engine.workflow_registry.get(workflow.workflow_id)
        file_path = None
        if entry.absolute_path is not None:
            file_path = str(entry.absolute_path)
        return WorkflowContextSnapshot(
            workflow_id=entry.workflow_id,
            name=entry.name,
            file_path=file_path,
            working_directory=entry.working_directory,
        )

    def _resolve_builtin_workspace_dir(self) -> str:
        """Resolve the `workspace_dir` builtin: the root every relative project path anchors to.

        Also the last rung of `_resolve_workflow_dir`, which is why it is a method rather than
        an inline expression -- the two must answer identically or a never-saved workflow's
        files land somewhere `{workspace_dir}` does not describe.
        """
        return str(self._config_manager.workspace_path)

    def _resolve_workflow_dir(self, project_info: ProjectInfo, workflow: WorkflowRuntime) -> str:
        """Resolve the `workflow_dir` builtin: the folder `workflow` belongs to.

        Three sources, in descending order of authority:

        1. The folder of the workflow's file, read from its registry entry, which saves, renames,
           moves and project switches keep current.
        2. The folder the workflow was created in, for a workflow that has never been saved and
           so has no file to answer from. Below the file because a saved workflow's own location
           always beats the folder it was created in -- the two differ as soon as the user saves
           somewhere else.
        3. The folder the workflow WOULD be saved into, for a never-saved workflow whose creator
           named no folder, read from the `save_workflow` situation with no sub-directories so a
           template that anchors saves outside the workspace root is answered with its folder
           rather than the root. Where the user later chooses to save is a choice at save time,
           not a misprediction by this rung. See `_resolve_default_workflow_save_dir`.
        """
        entry = self.engine.workflow_registry.get(workflow.workflow_id)
        if entry.absolute_path is not None:
            return str(entry.absolute_path.parent)
        if entry.working_directory is not None:
            return entry.working_directory
        return self._resolve_default_workflow_save_dir(project_info, workflow)

    def _resolve_default_workflow_save_dir(self, project_info: ProjectInfo, workflow: WorkflowRuntime) -> str:
        """The folder `save_workflow` would put a workflow in when the save names no sub-directory.

        Rung 3 of `_resolve_workflow_dir`. Resolves the situation through
        `_resolve_path_for_macro`, the same code the real save goes through, so the
        answer accounts for derivation rules and stored project variables rather than tracking
        only what this manager's resolver knows. `sub_dirs` is left out so the folder is the one
        a save with no hierarchy lands in; `file_name_base` and `file_extension` are required by
        the macro but cannot change which folder it names, so they get placeholders and only the
        parent is kept.

        Falls back to the workspace root when the situation is absent, failed to parse, or cannot
        resolve, since answering with the root is what dropping an optional `{workflow_dir}`
        already did -- a never-saved workflow keeps a usable folder either way.
        """
        # Anchored so every answer here has one shape: the resolved path is fully absolute, and on
        # Windows a bare `/workspace` carries no drive letter until it is anchored against the CWD.
        workspace_root = str(resolve_path_safely(Path(self._resolve_builtin_workspace_dir())))

        # Resolving the situation can reach `workflow_dir` again and land back here, so answer the
        # root for the duration. The macro may name the builtin outright, or reach it through a
        # directory: every v1 default directory is `{workflow_dir?:/}<name>`, and that form appends
        # its own name once per pass, so an unguarded loop yields `outputs/outputs/outputs/...`.
        if self._resolving_default_workflow_save_dir:
            return workspace_root

        parsed_macro = project_info.parsed_situation_schemas.get(BuiltInSituation.SAVE_WORKFLOW)
        if parsed_macro is None:
            return workspace_root

        self._resolving_default_workflow_save_dir = True
        try:
            result = self._resolve_path_for_macro(
                GetPathForMacroRequest(
                    parsed_macro=parsed_macro,
                    variables={
                        "file_name_base": _SAVE_DIR_PROBE_STEM,
                        "file_extension": _SAVE_DIR_PROBE_EXTENSION,
                    },
                    project_id=project_info.project_id,
                ),
                workflow,
            )
        finally:
            self._resolving_default_workflow_save_dir = False

        if not isinstance(result, GetPathForMacroResultSuccess):
            logger.debug(
                "Could not resolve the '%s' situation to find where an unsaved workflow would be "
                "saved; using the workspace root (%s)",
                BuiltInSituation.SAVE_WORKFLOW,
                result.result_details,
            )
            return workspace_root

        return str(result.absolute_path.parent)

    def _absolute_path_to_macro_path(
        self, absolute_path: Path, project_info: ProjectInfo, workflow: WorkflowRuntime | None
    ) -> str | None:
        """Convert an absolute path to macro form using longest prefix matching.

        Resolves all project directories at runtime (to support env vars and macros),
        then checks if the absolute path is within any of them.
        Uses longest prefix matching to find the best match.

        Args:
            absolute_path: Absolute path to convert (e.g., /Users/james/project/outputs/file.png)
            project_info: Information about the current project
            workflow: The workflow directories using `{workflow_dir}` resolve for, or None

        Returns:
            Macro-ified path (e.g., {outputs}/file.png) if inside a project directory,
            or None if outside all project directories

        Raises:
            RuntimeError: If directory resolution fails or builtin variable cannot be resolved
            NotImplementedError: If a required builtin variable is not yet implemented

        Examples:
            /Users/james/project/outputs/renders/file.png → "{outputs}/renders/file.png"
            /Users/james/project/outputs/inputs/file.png → "{outputs}/inputs/file.png"
            /Users/james/Downloads/file.png → None
        """
        # Normalize paths for consistent cross-platform comparison
        absolute_path = resolve_path_safely(absolute_path)

        template = project_info.template
        workspace_dir = resolve_path_safely(self._config_manager.workspace_path)
        project_base_dir = resolve_path_safely(project_info.project_base_dir)

        # Shared recursive resolver so directories referencing other directories
        # (e.g. watch_output -> watch_folder) flatten through the same machinery
        # as forward macro resolution. Caches results across the whole inversion
        # pass below.
        resolver = self._build_variable_resolver(template, project_info, workflow)

        # Find all matching directories (where absolute_path is inside the directory)
        class DirectoryMatch(NamedTuple):
            directory_name: str
            resolved_path: Path
            prefix_length: int

        matches: list[DirectoryMatch] = []

        for directory_name in template.directories:
            try:
                resolved_path_str = resolver.resolve_directory(directory_name)
            except MacroResolutionError as e:
                msg = f"Failed to resolve directory '{directory_name}' macro: {e}"
                raise RuntimeError(msg) from e

            # Make absolute (resolve relative paths against the workspace directory).
            # resolve_file_path handles ~, env vars, and absolute paths in addition to relative paths.
            resolved_dir_path = resolve_file_path(resolved_path_str, workspace_dir)
            # Normalize for consistent cross-platform comparison
            resolved_dir_path = resolve_path_safely(resolved_dir_path)

            # Check if absolute_path is inside this directory
            try:
                # relative_to will raise ValueError if not a subpath
                _ = absolute_path.relative_to(resolved_dir_path)
                # Track the match with its prefix length (for longest match)
                matches.append(
                    DirectoryMatch(
                        directory_name=directory_name,
                        resolved_path=resolved_dir_path,
                        prefix_length=len(resolved_dir_path.parts),
                    )
                )
            except ValueError:
                # Not a subpath, skip
                continue

        # If no defined directories matched, try {project_dir} as fallback
        if not matches:
            # Check if path is inside project_base_dir
            try:
                relative_path = absolute_path.relative_to(project_base_dir)

                # Convert to {project_dir} macro form
                if str(relative_path) == ".":
                    return "{project_dir}"
                return f"{{project_dir}}/{relative_path.as_posix()}"
            except ValueError:
                # Not inside project_base_dir either
                return None

        # Use longest prefix match (most specific directory)
        best_match = matches[0]
        for match in matches:
            if match.prefix_length > best_match.prefix_length:
                best_match = match

        # Calculate relative path from the matched directory
        relative_path = absolute_path.relative_to(best_match.resolved_path)

        # Convert to macro form
        if str(relative_path) == ".":
            # File is directly in the directory root
            # Example: /Users/james/project/outputs → {outputs}
            return f"{{{best_match.directory_name}}}"

        # File is in a subdirectory
        # Example: /Users/james/project/outputs/renders/final.png → {outputs}/renders/final.png
        return f"{{{best_match.directory_name}}}/{relative_path.as_posix()}"

    # Private helper methods

    def _load_system_defaults(self) -> None:
        """Load bundled system default template.

        System defaults are now defined in Python as DEFAULT_PROJECT_TEMPLATE.
        This is always valid by construction.
        """
        logger.debug("Loading system default template")

        # Create validation info to track that defaults were loaded
        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)

        # System defaults use workspace directory as the base directory.
        workspace_dir = self._config_manager.workspace_path

        # Parse all macros BEFORE creating ProjectInfo (system defaults should always be valid)
        situation_schemas = self._parse_situation_macros(DEFAULT_PROJECT_TEMPLATE.situations, validation)
        directory_schemas = self._parse_directory_macros(DEFAULT_PROJECT_TEMPLATE.directories, validation)

        # Create consolidated ProjectInfo with fully populated macro caches
        project_info = ProjectInfo(
            project_id=SYSTEM_DEFAULTS_KEY,
            project_file_path=None,  # No actual file for system defaults
            project_base_dir=workspace_dir,  # Use workspace as base
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=validation,
            parsed_situation_schemas=situation_schemas,
            parsed_directory_schemas=directory_schemas,
        )

        # Store in new consolidated dict
        self._successfully_loaded_project_templates[SYSTEM_DEFAULTS_KEY] = project_info

        logger.debug("System defaults loaded successfully")

    def _missing_configured_project_file_path(self) -> Path | None:
        """Return the `project_file` config path if it names a file that does not exist, else None."""
        project_file_value = self._config_manager.get_config_value("project_file")
        if project_file_value is None or project_file_value == SYSTEM_DEFAULTS_KEY:
            return None
        project_path = Path(project_file_value)
        if project_path.exists():
            return None
        return project_path

    def _resolve_project_file_path(self) -> Path | None:
        """Resolve the path to the project file to load, or None if no file should be loaded.

        Checks config in the following order:
        1. The `project_file` config setting (if set). The SYSTEM_DEFAULTS_KEY sentinel
           means "deliberately on system defaults": return None WITHOUT falling through
           to workspace discovery, so a restart (or a freshly spawned worker booting like
           an engine) stays on defaults instead of re-adopting a workspace file.
        2. griptape-nodes-project.yml in the workspace directory (default)

        Returns None if no project file should be loaded (explicit system defaults,
        missing config, file not found).
        """
        project_file_value = self._config_manager.get_config_value("project_file")
        if project_file_value == SYSTEM_DEFAULTS_KEY:
            return None
        if project_file_value is not None:
            project_path = Path(project_file_value)
            if project_path.exists():
                return project_path
            logger.warning(
                "project_file config points to '%s' which does not exist, falling back to workspace default",
                project_path,
            )

        workspace_dir = self._config_manager.workspace_path
        workspace_project_path = workspace_dir / WORKSPACE_PROJECT_FILE
        if not workspace_project_path.exists():
            logger.debug("No workspace project file found at '%s'", workspace_project_path)
            return None

        return workspace_project_path

    async def _load_workspace_project(self) -> str | None:
        """Load the seeded boot project (project_file config, else workspace default) if present.

        Checks for a project file using _resolve_project_file_path. If found, loads it
        through the shared _load_and_cache_project_template loader -- so it resolves the
        parent chain, runs the id-collision guard, parses macros, and applies the
        LOAD_PROJECT license checkpoint exactly like every other project -- then sets it
        as the current project. If no file is found, the system defaults remain current.

        The seed is loaded with persist_path=False: it is already discovered each boot via
        project_file / workspace default, so it must not be appended to projects_to_register.

        Builds the boot id-index around the load so a child seed can resolve an id-based
        parent that has not been loaded yet (registered only in projects_to_register, hence
        absent from the live registry this early in boot). Both boot seams that reach here --
        on_app_initialization_complete and on_activate_workspace_project_request -- get the
        index for free, and the finally clears it so no stale boot state leaks into runtime.

        Returns a failure-detail string when a resolved project file fails to load or
        activate (the same text that is logged), or None on success or when no project
        file is present. Callers that report activation outcome use this signal directly
        rather than inferring failure from current-project read-back.
        """
        workspace_project_path = self._resolve_project_file_path()
        if workspace_project_path is None:
            return None

        logger.debug("Found workspace project file at '%s', loading", workspace_project_path)

        # Build the id-index so the seed's parent chain can resolve an id-based parent that
        # is only registered (not yet loaded). Inside the try so a raise mid-build still hits
        # the finally clear; cleared after so runtime parent lookups fall through to the
        # live registry.
        try:
            await self._build_boot_id_index()

            # Delegate load/merge/cache to the shared loader. persist_path=False keeps the
            # seed out of projects_to_register (it is re-discovered from config each boot).
            load_result = await self._load_and_cache_project_template(workspace_project_path, persist_path=False)
            if isinstance(load_result, LoadProjectTemplateResultFailure):
                logger.error(
                    "Attempted to load workspace project from '%s'. Failed with: %s",
                    workspace_project_path,
                    load_result.result_details,
                )
                return f"the project failed to load: {load_result.result_details}"

            project_id = load_result.project_id
            set_request = SetCurrentProjectRequest(project_id=project_id)
            set_result = await self.on_set_current_project_request(set_request)

            if set_result.failed():
                logger.error(
                    "Attempted to set workspace project '%s' as current. Failed with: %s",
                    workspace_project_path,
                    set_result.result_details,
                )
                return f"setting it as the current project failed: {set_result.result_details}"

            logger.debug("Successfully loaded workspace project from '%s'", workspace_project_path)
            return None
        finally:
            self._clear_boot_id_index()

    async def _load_registered_projects(self, selected_paths: list[str] | None = None) -> None:
        """Load project templates from paths persisted in user config.

        Called after workspace project loading so that user-registered paths
        are available in the template list, and again by RefreshProjectTemplatesRequest. Paths already loaded (e.g., the
        workspace project) are skipped. Missing or invalid files are skipped
        with a warning rather than raising.

        A pre-pass reads each registered file's overlay id to build a transient
        id -> file path index, so an id-based parent can be located even when its
        child is registered (and loaded) before it. The index is cleared once the
        load loop finishes; at runtime the live registry serves single-file loads.

        `selected_paths` are the active-platform path strings already picked by
        `_select_registered_entry_paths`, for a caller that needs them too; they
        default to selecting from the persisted entries.
        """
        if selected_paths is None:
            registered_entries: list[str | dict | PerPlatformProjectPath] = (
                self._config_manager.get_config_value(PROJECTS_TO_REGISTER_KEY, default=[]) or []
            )
            selected_paths = self._select_registered_entry_paths(registered_entries)
        resolved_paths = self._canonicalize_selected_paths(selected_paths)

        # A directory entry is recursively scanned for project files (each loaded
        # without persisting), mirroring how libraries_to_register expands a
        # folder. Split directories from individual file entries so the id pre-pass
        # and the per-file load loop only see files; directories are scanned after.
        directory_paths = [path for path in resolved_paths if path.is_dir()]
        file_paths = [path for path in resolved_paths if not path.is_dir()]

        # Ensure the id -> canonical path index is built so child-before-parent
        # ordering resolves id-based parents (which carry no path) during the load
        # loop below. on_app_initialization_complete may have already built it
        # before activating the boot seed; _build_boot_id_index is idempotent and
        # a no-op when the index is already populated.
        await self._build_boot_id_index(file_paths)

        try:
            for canonical_path in file_paths:
                # Skip files already loaded (e.g. the workspace project). Correlate
                # by the file path locator, not by id: the registry is id-keyed, so
                # a path string would never match an explicitly-id'd project's key.
                already_loaded = any(
                    info.project_file_path == canonical_path
                    for info in self._successfully_loaded_project_templates.values()
                )
                if already_loaded:
                    continue
                load_request = LoadProjectTemplateRequest(project_path=canonical_path)
                result = await self.on_load_project_template_request(load_request)
                if result.failed():
                    logger.warning(
                        "Failed to load registered project '%s': %s",
                        canonical_path,
                        result.result_details,
                    )
                else:
                    logger.debug("Reloaded registered project from '%s'", canonical_path)

            for directory in directory_paths:
                await self._load_projects_from_directory(directory)
        finally:
            # The index is only meaningful during boot.
            self._clear_boot_id_index()

    async def _build_boot_id_index(self, file_paths: list[Path] | None = None) -> None:
        """Populate `_boot_id_to_file_path` (id -> canonical path) for registered project files.

        Lets `_resolve_parent_chain` locate an id-based parent even when the child is
        loaded before its parent during boot (e.g. the child is the activated seed and
        its parent is only in projects_to_register). At runtime the live registry serves
        parent lookups, so this index is boot-only and cleared once each boot loader
        finishes (see `_clear_boot_id_index`).

        Idempotent within a build/clear cycle: guarded by `_boot_id_index_built` (not the
        dict's emptiness) so a legitimately empty index -- registered files exist but none
        declare an id -- is not rebuilt by re-reading every overlay. `file_paths` defaults
        to the resolved registered file entries.
        """
        if self._boot_id_index_built:
            return
        if file_paths is None:
            registered_entries: list[str | dict | PerPlatformProjectPath] = (
                self._config_manager.get_config_value(PROJECTS_TO_REGISTER_KEY, default=[]) or []
            )
            resolved_paths = self._resolve_registered_entry_paths(registered_entries)
            file_paths = [path for path in resolved_paths if not path.is_dir()]

        for canonical_path in file_paths:
            read_load = await self._read_overlay(canonical_path)
            if isinstance(read_load, LoadProjectTemplateResultFailure):
                continue
            _, overlay = read_load
            if overlay.id is not None:
                self._boot_id_to_file_path[overlay.id] = canonical_path
        self._boot_id_index_built = True

    def _clear_boot_id_index(self) -> None:
        """Reset the boot id-index and its built-guard so a later boot loader rebuilds it."""
        self._boot_id_to_file_path = {}
        self._boot_id_index_built = False

    def _resolve_registered_entry_paths(
        self, registered_entries: list[str | dict | PerPlatformProjectPath]
    ) -> list[Path]:
        """Resolve persisted projects_to_register entries to canonical file paths.

        Canonicalizes each active-platform path (expand ~/env vars + absolutize +
        follow symlinks) so different spellings of the same file collide.
        Duplicate canonical paths are de-duplicated so each file is processed once.
        """
        return self._canonicalize_selected_paths(self._select_registered_entry_paths(registered_entries))

    def _canonicalize_selected_paths(self, selected_paths: list[str]) -> list[Path]:
        """Canonicalize selected projects_to_register path strings, de-duplicating by canonical path."""
        resolved: list[Path] = []
        seen: set[Path] = set()
        for path_str in selected_paths:
            canonical_path = canonicalize_for_identity(path_str)
            if canonical_path in seen:
                continue
            seen.add(canonical_path)
            resolved.append(canonical_path)
        return resolved

    def _select_registered_entry_paths(
        self, registered_entries: list[str | dict | PerPlatformProjectPath]
    ) -> list[str]:
        """Select the active-platform path string of each persisted projects_to_register entry.

        Coerces raw dicts (from JSON/YAML config) into the per-platform model so
        select_project_path can apply the active-platform key and `default`
        fallback uniformly. Entries with no path for the active platform, or that
        fail validation, are skipped with a warning.
        """
        selected: list[str] = []
        for entry in registered_entries:
            if isinstance(entry, dict):
                try:
                    selectable: str | PerPlatformProjectPath | None = PerPlatformProjectPath.model_validate(entry)
                except ValidationError as err:
                    logger.warning(
                        "Skipping invalid per-platform projects_to_register entry %s: %s",
                        entry,
                        err,
                    )
                    continue
            else:
                selectable = entry
            path_str = select_project_path(selectable)
            if path_str is None:
                logger.warning(
                    "Skipping per-platform projects_to_register entry with no key for the active platform "
                    "and no `default`: %s",
                    entry,
                )
                continue
            selected.append(path_str)
        return selected

    async def _load_projects_from_directory(self, directory: Path) -> None:
        """Discover and load every project file under a registered directory.

        Recursively scans for WORKSPACE_PROJECT_FILE, loading each match into
        memory without persisting it. The directory entry is the unit of
        registration, so discovered files cannot be individually unregistered;
        they are re-discovered on each startup. The scan is depth-bounded by the
        `discovery_max_depth` setting and hidden directories (e.g. .venv, .git)
        are skipped by find_files_recursive.
        """
        discovered = await find_files_recursive(
            directory, WORKSPACE_PROJECT_FILE, max_depth=self.engine.config_manager.discovery_max_depth
        )
        if not discovered:
            logger.warning(
                "projects_to_register directory '%s' contains no '%s' files; skipping",
                directory,
                WORKSPACE_PROJECT_FILE,
            )
            return
        for project_file in discovered:
            # Correlate by the file path locator, not by id: the registry is
            # id-keyed, so a path string would never match an explicitly-id'd
            # project's key.
            canonical_path = canonicalize_for_identity(project_file)
            already_loaded = any(
                info.project_file_path == canonical_path
                for info in self._successfully_loaded_project_templates.values()
            )
            if already_loaded:
                continue
            result = await self._load_and_cache_project_template(project_file, persist_path=False)
            if result.failed():
                logger.warning(
                    "Failed to load discovered project '%s' from directory '%s': %s",
                    project_file,
                    directory,
                    result.result_details,
                )
            else:
                logger.debug("Loaded discovered project '%s' from directory '%s'", project_file, directory)

    def _register_project_path(self, project_file_path: str) -> None:
        """Persist a project file path so it is loaded on the next engine restart.

        PROJECTS_TO_REGISTER_KEY stores file paths (locators), not ids: boot
        reloads each file by path and re-derives its id. Appends the canonical
        path to the list if not already present. Errors are logged as warnings
        and do not affect the load result.

        No-op on a worker: the orchestrator owns projects_to_register in the
        shared on-disk config. A worker that loads a project to adopt the
        orchestrator's switch must not write the shared file back, since both
        processes share it and a worker write races the orchestrator's.
        """
        if self.engine.library_manager.is_worker:
            return
        try:
            registered: list[str | dict | PerPlatformProjectPath] = (
                self._config_manager.get_config_value(PROJECTS_TO_REGISTER_KEY, default=[]) or []
            )
            # Compare by canonicalized path (~/env expansion + resolution) so a
            # previously persisted relative or ~/ spelling of the same file
            # isn't re-persisted as a duplicate. Per-platform entries are
            # reduced to the active-platform string before comparison; entries
            # with no match for this platform are skipped from the dedupe set.
            resolved_existing: set[str] = set()
            for entry in registered:
                if isinstance(entry, dict):
                    try:
                        selected = select_project_path(PerPlatformProjectPath.model_validate(entry))
                    except ValidationError:
                        continue
                else:
                    selected = select_project_path(entry)
                if selected is None:
                    continue
                resolved_existing.add(str(canonicalize_for_identity(selected)))
            if project_file_path not in resolved_existing:
                self._config_manager.set_config_value(PROJECTS_TO_REGISTER_KEY, [*registered, project_file_path])
        except Exception:
            logger.warning("Failed to persist project path '%s' to config", project_file_path)
