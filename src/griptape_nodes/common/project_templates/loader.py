"""YAML loading with line number tracking for project templates.

Note: This module only handles YAML parsing. File I/O operations should be
handled by ProjectManager using ReadFileRequest/WriteFileRequest to ensure
proper long path handling on Windows and consistent error handling.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NamedTuple

from pydantic import ValidationError
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.error import YAMLError

from griptape_nodes.common.project_templates.project_path import PerPlatformProjectPath

if TYPE_CHECKING:
    from collections.abc import Mapping

    from griptape_nodes.common.project_templates.project import ProjectTemplate
    from griptape_nodes.common.project_templates.validation import ProjectValidationInfo

# Field name constants
FIELD_NAME = "name"
FIELD_ID = "id"
FIELD_SITUATIONS = "situations"
FIELD_DIRECTORIES = "directories"
FIELD_PROJECT_TEMPLATE_SCHEMA_VERSION = "project_template_schema_version"
FIELD_ENVIRONMENT = "environment"
FIELD_VARIABLES = "variables"
FIELD_FILE_EXTENSION_DIRECTORIES = "file_extension_directories"
FIELD_DESCRIPTION = "description"
FIELD_PARENT_PROJECT_PATH = "parent_project_path"
FIELD_PARENT_PROJECT_ID = "parent_project_id"
FIELD_WORKSPACE_DIR = "workspace_dir"
FIELD_LIBRARIES_DIR = "libraries_dir"
FIELD_PROVENANCE = "provenance"

# Special constants
ROOT_FIELD_PATH = "<root>"
DEFAULT_SCHEMA_VERSION = "0.3.0"
DEFAULT_PROJECT_NAME = "Invalid Project"


@dataclass
class YAMLLineInfo:
    """Line number information for YAML fields."""

    field_path_to_line: dict[str, int] = field(default_factory=dict)

    def get_line(self, field_path: str) -> int | None:
        """Get line number for a field path, returns None if not tracked."""
        return self.field_path_to_line.get(field_path)

    def add_mapping(self, field_path: str, line_number: int) -> None:
        """Add a field path to line number mapping."""
        self.field_path_to_line[field_path] = line_number


class YAMLParseResult(NamedTuple):
    """Result of parsing YAML with line tracking.

    Contains the parsed YAML data and line number tracking information.
    """

    data: dict[str, Any]
    line_info: YAMLLineInfo


class ProjectOverlayData(NamedTuple):
    """Partially validated project template data for merging.

    Contains raw dicts for situations/directories with basic structural validation.
    Line tracking preserved for error reporting during merge.
    Used as overlay input to ProjectTemplate.merge().

    Deletion sentinels: a null value for a situation/directory/environment key
    means "delete this inherited item from the base template." These are
    collected into the removed_* sets rather than the value dicts so merge
    code can process them explicitly.
    """

    name: str
    project_template_schema_version: str
    situations: dict[str, dict[str, Any]]  # situation_name -> raw dict
    directories: dict[str, dict[str, Any]]  # directory_name -> raw dict
    environment: dict[str, str]
    file_extension_directories: dict[str, str]
    description: str | None
    parent_project_path: str | PerPlatformProjectPath | None
    line_info: YAMLLineInfo
    id: str | None = None
    parent_project_id: str | None = None
    workspace_dir: str | PerPlatformProjectPath | None = None
    libraries_dir: str | PerPlatformProjectPath | None = None
    # variable_name -> raw dict. Defaulted (unlike situations/directories) so overlay
    # construction sites that predate the variables feature keep working unchanged.
    # MappingProxyType keeps the default immutable — a shared plain-dict default would
    # alias one dict across every default-constructed instance.
    variables: Mapping[str, dict[str, Any]] = MappingProxyType({})
    removed_situations: frozenset[str] = frozenset()
    removed_directories: frozenset[str] = frozenset()
    removed_environment: frozenset[str] = frozenset()
    removed_variables: frozenset[str] = frozenset()
    removed_file_extension_directories: frozenset[str] = frozenset()
    clears_description: bool = False
    clears_parent_project_path: bool = False
    clears_parent_project_id: bool = False
    clears_workspace_dir: bool = False
    clears_libraries_dir: bool = False
    # The provenance block as written, validated during merge. None with
    # clears_provenance False: the key was absent, so the parent's block applies.
    # clears_provenance True: the key was `null`, which removes the parent's block.
    provenance: dict[str, Any] | None = None
    clears_provenance: bool = False


def load_yaml_with_line_tracking(yaml_text: str) -> YAMLParseResult:
    """Load YAML preserving line numbers and comments.

    Uses ruamel.yaml to parse while tracking line numbers for each field.

    Returns:
        - Parsed YAML data as dict
        - Line number tracking info

    Raises:
        YAMLError: If YAML syntax is invalid (unclosed quotes, invalid structure, etc.)
    """
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.default_flow_style = False

    # Parse YAML with line tracking
    # ruamel.yaml returns CommentedMap/CommentedSeq objects with line info
    data = yaml.load(yaml_text)

    if not isinstance(data, dict):
        msg = f"Expected YAML root to be a mapping (dict), got {type(data).__name__}"
        raise YAMLError(msg)

    # Build line number mapping
    line_info = YAMLLineInfo()

    def track_lines(obj: CommentedMap | CommentedSeq, path: str) -> None:
        """Recursively track line numbers for YAML objects.

        Args:
            obj: CommentedMap or CommentedSeq from ruamel.yaml (has lc attribute)
            path: Current field path for tracking

        Note: Only CommentedMap/CommentedSeq objects have their own `lc`. A scalar value
        has none, so its line comes from its KEY's position in the parent map -- without
        that, a plain `libraries_dir: "..."` line could never be pointed at, and most
        fields in a project file are scalars.
        """
        # Track line number for this object
        line = obj.lc.line + 1  # Convert to 1-indexed
        line_info.add_mapping(path, line)

        # Recurse into children
        if isinstance(obj, CommentedMap):
            for key, value in obj.items():
                child_path = f"{path}.{key}" if path else key
                if isinstance(value, CommentedMap | CommentedSeq):
                    track_lines(value, child_path)
                else:
                    _track_scalar_key_line(obj, key, child_path, line_info)
        elif isinstance(obj, CommentedSeq):
            for i, item in enumerate(obj):
                child_path = f"{path}[{i}]"
                if isinstance(item, CommentedMap | CommentedSeq):
                    track_lines(item, child_path)

    # At runtime, data is a CommentedMap from ruamel.yaml
    if isinstance(data, CommentedMap):
        track_lines(data, "")

    return YAMLParseResult(data=data, line_info=line_info)


def _track_scalar_key_line(parent: CommentedMap, key: Any, field_path: str, line_info: YAMLLineInfo) -> None:
    """Record the line of a scalar entry from its key's position in the parent mapping.

    ruamel stores key positions on the parent's `lc.data`, which is populated for anything it
    parsed but absent on a CommentedMap built in memory. An untracked key is simply left
    unrecorded -- callers already treat a missing line as "no line to point at".
    """
    key_positions = parent.lc.data
    if key_positions is None or key not in key_positions:
        return
    line_info.add_mapping(field_path, key_positions[key][0] + 1)


def _inject_names_from_keys(data: dict[str, Any], section_field: str) -> None:
    """Copy each dict key into its entry's `name` field for a named-item section.

    YAML expresses named items as `section: {key: {...}}`; the pydantic models
    carry the key as an explicit `name` field, injected here before validation.
    Non-dict sections/entries are left for validation to report.
    """
    section = data.get(section_field)
    if not isinstance(section, dict):
        return
    for item_name, item_data in section.items():
        if isinstance(item_data, dict):
            item_data[FIELD_NAME] = item_name


def load_project_template_from_yaml(
    yaml_text: str,
    validation_info: ProjectValidationInfo,
) -> ProjectTemplate | None:
    """Parse project.yml text into ProjectTemplate.

    Two-pass approach:
    1. Load raw YAML with line tracking (may raise YAMLError)
    2. Build ProjectTemplate via Pydantic validation, collecting validation problems

    Args:
        yaml_text: YAML text to parse
        validation_info: Validation info to populate (caller-owned, will be mutated)

    Returns:
        ProjectTemplate on success, None if fatal errors prevent construction
    """
    # Lazy import required: circular dependency between this module and project.py
    # project.py imports ProjectOverlayData from this file, and we need ProjectTemplate from project.py
    from griptape_nodes.common.project_templates.default_project_template import latest_version_for_major
    from griptape_nodes.common.project_templates.project import ProjectTemplate

    # Pass 1: Load YAML with line tracking
    try:
        result = load_yaml_with_line_tracking(yaml_text)
    except YAMLError as e:
        # YAML syntax error - cannot proceed
        validation_info.add_error(
            field_path=ROOT_FIELD_PATH,
            message=f"YAML syntax error: {e}",
            line_number=None,
        )
        return None

    # Pass 2: Build ProjectTemplate with Pydantic validation
    data = result.data
    line_info = result.line_info

    # Add names to named-item sections before validation (models carry their
    # dict key as a `name` field).
    for section_field in (FIELD_SITUATIONS, FIELD_DIRECTORIES, FIELD_VARIABLES):
        _inject_names_from_keys(data, section_field)

    try:
        template = ProjectTemplate.model_validate(data)
    except ValidationError as e:
        # Convert Pydantic validation errors to our validation_info format
        for error in e.errors():
            # Build field path from error location
            field_path = ".".join(str(loc) for loc in error["loc"])
            message = error["msg"]

            # Try to get line number from our line tracking
            line_number = line_info.get_line(field_path)

            validation_info.add_error(
                field_path=field_path,
                message=message,
                line_number=line_number,
            )

        return None
    else:
        # Warn only when the project is behind the latest version WITHIN ITS OWN MAJOR -- the
        # version it will roll up to on the next save. A project intentionally staying on an
        # older major (the version-fork design) is NOT a mismatch and must not warn; crossing a
        # major is a separate, elective upgrade surfaced in the UI, not a load-time warning.
        version = template.project_template_schema_version
        latest_in_major = latest_version_for_major(version)
        if latest_in_major is not None and version != latest_in_major:
            message = f"Schema version '{version}' is behind the latest '{latest_in_major}' for its major"
            validation_info.add_warning(
                field_path=FIELD_PROJECT_TEMPLATE_SCHEMA_VERSION,
                message=message,
                line_number=line_info.get_line(FIELD_PROJECT_TEMPLATE_SCHEMA_VERSION),
            )

        return template


def load_partial_project_template(  # noqa: C901, PLR0912, PLR0915
    yaml_text: str,
    validation_info: ProjectValidationInfo,
) -> ProjectOverlayData | None:
    """Load project template overlay for merging without full construction.

    Performs minimal structural validation:
    - YAML syntax
    - Required top-level fields (name, project_template_schema_version)
    - Basic type checking (situations is dict, directories is dict, etc.)

    Does NOT:
    - Construct full SituationTemplate/DirectoryDefinition objects
    - Validate situation macros or policy values
    - Check directory references

    Use this for loading user overlay templates before merge.
    After merge, full validation happens during object construction.

    Args:
        yaml_text: YAML text to parse
        validation_info: Validation info to populate (caller-owned, will be mutated)

    Returns:
        ProjectOverlayData on success, None if fatal errors prevent construction
    """
    # Parse YAML with line tracking
    try:
        result = load_yaml_with_line_tracking(yaml_text)
        data = result.data
        line_info = result.line_info
    except YAMLError as e:
        validation_info.add_error(
            field_path=ROOT_FIELD_PATH,
            message=f"YAML syntax error: {e}",
            line_number=None,
        )
        return None

    # Validate required field: name
    name = data.get(FIELD_NAME)
    if name is None:
        validation_info.add_error(
            field_path=FIELD_NAME,
            message=f"Required field '{FIELD_NAME}' missing",
            line_number=line_info.get_line(FIELD_NAME),
        )
        name = DEFAULT_PROJECT_NAME
    elif not isinstance(name, str):
        validation_info.add_error(
            field_path=FIELD_NAME,
            message=f"Field '{FIELD_NAME}' must be string, got {type(name).__name__}",
            line_number=line_info.get_line(FIELD_NAME),
        )
        name = DEFAULT_PROJECT_NAME

    # Validate required field: project_template_schema_version
    schema_version = data.get(FIELD_PROJECT_TEMPLATE_SCHEMA_VERSION)
    if schema_version is None:
        validation_info.add_error(
            field_path=FIELD_PROJECT_TEMPLATE_SCHEMA_VERSION,
            message=f"Required field '{FIELD_PROJECT_TEMPLATE_SCHEMA_VERSION}' missing",
            line_number=line_info.get_line(FIELD_PROJECT_TEMPLATE_SCHEMA_VERSION),
        )
        schema_version = DEFAULT_SCHEMA_VERSION
    elif not isinstance(schema_version, str):
        validation_info.add_error(
            field_path=FIELD_PROJECT_TEMPLATE_SCHEMA_VERSION,
            message=f"Must be string, got {type(schema_version).__name__}",
            line_number=line_info.get_line(FIELD_PROJECT_TEMPLATE_SCHEMA_VERSION),
        )
        schema_version = DEFAULT_SCHEMA_VERSION

    # Optional field: situations (default to empty dict)
    situations_raw = data.get(FIELD_SITUATIONS, {})
    if not isinstance(situations_raw, dict):
        validation_info.add_error(
            field_path=FIELD_SITUATIONS,
            message=f"Must be dict, got {type(situations_raw).__name__}",
            line_number=line_info.get_line(FIELD_SITUATIONS),
        )
        situations_raw = {}

    situations, removed_situations = _split_tombstones(situations_raw)

    # Optional field: directories (default to empty dict)
    directories_raw = data.get(FIELD_DIRECTORIES, {})
    if not isinstance(directories_raw, dict):
        validation_info.add_error(
            field_path=FIELD_DIRECTORIES,
            message=f"Must be dict, got {type(directories_raw).__name__}",
            line_number=line_info.get_line(FIELD_DIRECTORIES),
        )
        directories_raw = {}

    directories, removed_directories = _split_tombstones(directories_raw)

    # Optional field: environment (default to empty dict)
    environment_raw = data.get(FIELD_ENVIRONMENT, {})
    if not isinstance(environment_raw, dict):
        validation_info.add_error(
            field_path=FIELD_ENVIRONMENT,
            message=f"Must be dict, got {type(environment_raw).__name__}",
            line_number=line_info.get_line(FIELD_ENVIRONMENT),
        )
        environment_raw = {}

    environment, removed_environment = _split_tombstones(environment_raw)

    # Optional field: variables (default to empty dict). Values are raw dicts here;
    # per-entry pydantic validation (ProjectVariableDef) happens during merge, mirroring
    # situations/directories.
    variables_raw = data.get(FIELD_VARIABLES, {})
    if not isinstance(variables_raw, dict):
        validation_info.add_error(
            field_path=FIELD_VARIABLES,
            message=f"Must be dict, got {type(variables_raw).__name__}",
            line_number=line_info.get_line(FIELD_VARIABLES),
        )
        variables_raw = {}

    variables, removed_variables = _split_tombstones(variables_raw)

    # Optional field: file_extension_directories (default to empty dict)
    file_extension_directories_raw = data.get(FIELD_FILE_EXTENSION_DIRECTORIES, {})
    if not isinstance(file_extension_directories_raw, dict):
        validation_info.add_error(
            field_path=FIELD_FILE_EXTENSION_DIRECTORIES,
            message=f"Must be dict, got {type(file_extension_directories_raw).__name__}",
            line_number=line_info.get_line(FIELD_FILE_EXTENSION_DIRECTORIES),
        )
        file_extension_directories_raw = {}

    file_extension_directories, removed_file_extension_directories = _split_tombstones(file_extension_directories_raw)

    # Optional field: id. Absent on legacy projects; the manager derives the
    # id from the canonicalized file path in that case. The id is opaque, so
    # only a type check is applied here.
    project_id = data.get(FIELD_ID)
    if project_id is not None and not isinstance(project_id, str):
        validation_info.add_error(
            field_path=FIELD_ID,
            message=f"Must be string, got {type(project_id).__name__}",
            line_number=line_info.get_line(FIELD_ID),
        )
        project_id = None

    # Optional field: provenance. An absent key keeps the parent's block, and
    # `null` removes it, as for description. The block stays a plain dict here and
    # is validated during merge, so a bad block is reported as a validation error
    # instead of failing the load.
    clears_provenance = FIELD_PROVENANCE in data and data.get(FIELD_PROVENANCE) is None
    provenance_raw = data.get(FIELD_PROVENANCE)
    provenance: dict[str, Any] | None = None
    if provenance_raw is not None:
        if isinstance(provenance_raw, dict):
            provenance = dict(provenance_raw)
        else:
            validation_info.add_error(
                field_path=FIELD_PROVENANCE,
                message=f"Must be dict, got {type(provenance_raw).__name__}",
                line_number=line_info.get_line(FIELD_PROVENANCE),
            )

    # Optional field: description. Distinguish absent (inherit base) from
    # explicit null (clear base value).
    clears_description = FIELD_DESCRIPTION in data and data.get(FIELD_DESCRIPTION) is None
    description = data.get(FIELD_DESCRIPTION)
    if description is not None and not isinstance(description, str):
        validation_info.add_error(
            field_path=FIELD_DESCRIPTION,
            message=f"Must be string, got {type(description).__name__}",
            line_number=line_info.get_line(FIELD_DESCRIPTION),
        )
        description = None

    # Optional field: parent_project_path. Same absent-vs-null semantics as
    # description: absent = inherit base, explicit null = tombstone the link.
    # Accepts a plain string (single path) or a per-platform mapping
    # (PerPlatformProjectPath) so a child YAML can declare different parent
    # paths per OS for cross-platform deployments.
    clears_parent_project_path = FIELD_PARENT_PROJECT_PATH in data and data.get(FIELD_PARENT_PROJECT_PATH) is None
    raw_parent_project_path = data.get(FIELD_PARENT_PROJECT_PATH)
    parent_project_path: str | PerPlatformProjectPath | None = None
    if raw_parent_project_path is not None:
        if isinstance(raw_parent_project_path, str):
            parent_project_path = raw_parent_project_path
        elif isinstance(raw_parent_project_path, dict):
            try:
                parent_project_path = PerPlatformProjectPath.model_validate(raw_parent_project_path)
            except ValidationError as e:
                for error in e.errors():
                    error_field_path = ".".join(str(loc) for loc in error["loc"])
                    full_field_path = (
                        f"{FIELD_PARENT_PROJECT_PATH}.{error_field_path}"
                        if error_field_path
                        else FIELD_PARENT_PROJECT_PATH
                    )
                    validation_info.add_error(
                        field_path=full_field_path,
                        message=error["msg"],
                        line_number=line_info.get_line(full_field_path)
                        or line_info.get_line(FIELD_PARENT_PROJECT_PATH),
                    )
        else:
            validation_info.add_error(
                field_path=FIELD_PARENT_PROJECT_PATH,
                message=f"Must be string or per-platform mapping, got {type(raw_parent_project_path).__name__}",
                line_number=line_info.get_line(FIELD_PARENT_PROJECT_PATH),
            )

    # Optional field: parent_project_id. Same absent-vs-null semantics as
    # parent_project_path (absent = inherit base, explicit null = tombstone the
    # link). Unlike the path form there is no per-platform variant: ids are
    # engine-global opaque strings.
    clears_parent_project_id = FIELD_PARENT_PROJECT_ID in data and data.get(FIELD_PARENT_PROJECT_ID) is None
    parent_project_id = data.get(FIELD_PARENT_PROJECT_ID)
    if parent_project_id is not None and not isinstance(parent_project_id, str):
        validation_info.add_error(
            field_path=FIELD_PARENT_PROJECT_ID,
            message=f"Must be string, got {type(parent_project_id).__name__}",
            line_number=line_info.get_line(FIELD_PARENT_PROJECT_ID),
        )
        parent_project_id = None

    # Optional field: workspace_dir. Same absent-vs-null semantics as
    # parent_project_path (absent = inherit base, explicit null = tombstone).
    # Accepts a plain string (single path, absolute or relative to this YAML's
    # directory) or a per-platform mapping (PerPlatformProjectPath).
    clears_workspace_dir = FIELD_WORKSPACE_DIR in data and data.get(FIELD_WORKSPACE_DIR) is None
    raw_workspace_dir = data.get(FIELD_WORKSPACE_DIR)
    workspace_dir: str | PerPlatformProjectPath | None = None
    if raw_workspace_dir is not None:
        if isinstance(raw_workspace_dir, str):
            workspace_dir = raw_workspace_dir
        elif isinstance(raw_workspace_dir, dict):
            try:
                workspace_dir = PerPlatformProjectPath.model_validate(raw_workspace_dir)
            except ValidationError as e:
                for error in e.errors():
                    error_field_path = ".".join(str(loc) for loc in error["loc"])
                    full_field_path = (
                        f"{FIELD_WORKSPACE_DIR}.{error_field_path}" if error_field_path else FIELD_WORKSPACE_DIR
                    )
                    validation_info.add_error(
                        field_path=full_field_path,
                        message=error["msg"],
                        line_number=line_info.get_line(full_field_path) or line_info.get_line(FIELD_WORKSPACE_DIR),
                    )
        else:
            validation_info.add_error(
                field_path=FIELD_WORKSPACE_DIR,
                message=f"Must be string or per-platform mapping, got {type(raw_workspace_dir).__name__}",
                line_number=line_info.get_line(FIELD_WORKSPACE_DIR),
            )

    # Optional field: libraries_dir. Same absent-vs-null semantics as workspace_dir
    # (absent = inherit base, explicit null = tombstone). Accepts a plain string or a
    # per-platform mapping (PerPlatformProjectPath).
    clears_libraries_dir = FIELD_LIBRARIES_DIR in data and data.get(FIELD_LIBRARIES_DIR) is None
    raw_libraries_dir = data.get(FIELD_LIBRARIES_DIR)
    libraries_dir: str | PerPlatformProjectPath | None = None
    if raw_libraries_dir is not None:
        if isinstance(raw_libraries_dir, str):
            libraries_dir = raw_libraries_dir
        elif isinstance(raw_libraries_dir, dict):
            try:
                libraries_dir = PerPlatformProjectPath.model_validate(raw_libraries_dir)
            except ValidationError as e:
                for error in e.errors():
                    error_field_path = ".".join(str(loc) for loc in error["loc"])
                    full_field_path = (
                        f"{FIELD_LIBRARIES_DIR}.{error_field_path}" if error_field_path else FIELD_LIBRARIES_DIR
                    )
                    validation_info.add_error(
                        field_path=full_field_path,
                        message=error["msg"],
                        line_number=line_info.get_line(full_field_path) or line_info.get_line(FIELD_LIBRARIES_DIR),
                    )
        else:
            validation_info.add_error(
                field_path=FIELD_LIBRARIES_DIR,
                message=f"Must be string or per-platform mapping, got {type(raw_libraries_dir).__name__}",
                line_number=line_info.get_line(FIELD_LIBRARIES_DIR),
            )

    return ProjectOverlayData(
        name=name,
        project_template_schema_version=schema_version,
        situations=situations,
        directories=directories,
        environment=environment,
        file_extension_directories=file_extension_directories,
        description=description,
        parent_project_path=parent_project_path,
        line_info=line_info,
        id=project_id,
        parent_project_id=parent_project_id,
        workspace_dir=workspace_dir,
        libraries_dir=libraries_dir,
        variables=variables,
        removed_situations=frozenset(removed_situations),
        removed_directories=frozenset(removed_directories),
        removed_environment=frozenset(removed_environment),
        removed_variables=frozenset(removed_variables),
        removed_file_extension_directories=frozenset(removed_file_extension_directories),
        clears_description=clears_description,
        clears_parent_project_path=clears_parent_project_path,
        clears_parent_project_id=clears_parent_project_id,
        clears_workspace_dir=clears_workspace_dir,
        clears_libraries_dir=clears_libraries_dir,
        provenance=provenance,
        clears_provenance=clears_provenance,
    )


def _split_tombstones(raw: dict[str, Any]) -> tuple[dict[str, Any], set[str]]:
    """Partition an overlay dict into active items and deletion tombstones.

    Keys with null values are treated as "delete the inherited item." Callers
    should narrow the active-dict value type at their call site.
    """
    active: dict[str, Any] = {}
    removed: set[str] = set()
    for key, value in raw.items():
        if value is None:
            removed.add(key)
        else:
            active[key] = value
    return active, removed
