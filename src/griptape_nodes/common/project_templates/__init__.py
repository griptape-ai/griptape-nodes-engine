"""Project template system for managing project.yml files and situations."""

from griptape_nodes.common.project_templates.default_project_template import (
    DEFAULT_PROJECT_TEMPLATE,
    DEFAULT_PROJECT_TEMPLATE_V0,
    DEFAULT_PROJECT_TEMPLATE_V1,
    default_template_for_version,
    schema_major_or_none,
)
from griptape_nodes.common.project_templates.directory import (
    ActivePlatform,
    DirectoryDefinition,
    PerPlatformPathMacro,
    active_platform,
)
from griptape_nodes.common.project_templates.loader import (
    ProjectOverlayData,
    YAMLLineInfo,
    YAMLParseResult,
    load_partial_project_template,
    load_project_template_from_yaml,
    load_yaml_with_line_tracking,
)
from griptape_nodes.common.project_templates.project import ProjectTemplate
from griptape_nodes.common.project_templates.project_path import (
    PerPlatformProjectPath,
    ResolvedProjectPath,
    resolve_project_path_field,
    select_project_path,
)
from griptape_nodes.common.project_templates.provenance_settings import (
    ENGINE_DEFAULT_PER_ARTIFACT_TYPE,
    RECORDING_CAPTURE_POLICIES,
    ProvenanceCapturePolicy,
    ProvenanceSettings,
    resolve_capture_policy,
)
from griptape_nodes.common.project_templates.situation import (
    SituationFilePolicy,
    SituationPolicy,
    SituationTemplate,
)
from griptape_nodes.common.project_templates.validation import (
    ProjectOverride,
    ProjectOverrideAction,
    ProjectOverrideCategory,
    ProjectValidationInfo,
    ProjectValidationProblem,
    ProjectValidationProblemSeverity,
    ProjectValidationStatus,
)
from griptape_nodes.common.project_templates.variable import ProjectVariableDef

__all__ = [
    "DEFAULT_PROJECT_TEMPLATE",
    "DEFAULT_PROJECT_TEMPLATE_V0",
    "DEFAULT_PROJECT_TEMPLATE_V1",
    "ENGINE_DEFAULT_PER_ARTIFACT_TYPE",
    "RECORDING_CAPTURE_POLICIES",
    "ActivePlatform",
    "DirectoryDefinition",
    "PerPlatformPathMacro",
    "PerPlatformProjectPath",
    "ProjectOverlayData",
    "ProjectOverride",
    "ProjectOverrideAction",
    "ProjectOverrideCategory",
    "ProjectTemplate",
    "ProjectValidationInfo",
    "ProjectValidationProblem",
    "ProjectValidationProblemSeverity",
    "ProjectValidationStatus",
    "ProjectVariableDef",
    "ProvenanceCapturePolicy",
    "ProvenanceSettings",
    "ResolvedProjectPath",
    "SituationFilePolicy",
    "SituationPolicy",
    "SituationTemplate",
    "YAMLLineInfo",
    "YAMLParseResult",
    "active_platform",
    "default_template_for_version",
    "load_partial_project_template",
    "load_project_template_from_yaml",
    "load_yaml_with_line_tracking",
    "resolve_capture_policy",
    "resolve_project_path_field",
    "schema_major_or_none",
    "select_project_path",
]
