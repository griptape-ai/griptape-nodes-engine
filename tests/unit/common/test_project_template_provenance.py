"""Tests for the project template's provenance settings, store directory and record situation."""

import pytest

from griptape_nodes.common.project_templates import (
    DEFAULT_PROJECT_TEMPLATE,
    ProjectOverrideAction,
    ProjectOverrideCategory,
    ProjectTemplate,
    ProjectValidationInfo,
    ProjectValidationStatus,
    load_partial_project_template,
)
from griptape_nodes.common.project_templates.provenance_settings import (
    ENGINE_DEFAULT_FAILURE_POLICY,
    ENGINE_DEFAULT_PER_ARTIFACT_TYPE,
    RECORDING_CAPTURE_POLICIES,
    ProvenanceCapturePolicy,
    ProvenanceFailurePolicy,
    ProvenanceSettings,
    resolve_capture_policy,
    resolve_failure_policy,
)
from griptape_nodes.common.project_templates.situation import BuiltInSituation, SituationFilePolicy


def _merge(
    yaml_text: str, base: ProjectTemplate = DEFAULT_PROJECT_TEMPLATE
) -> tuple[ProjectTemplate, ProjectValidationInfo]:
    overlay_validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
    overlay = load_partial_project_template(yaml_text, overlay_validation)
    assert overlay is not None
    assert overlay_validation.status == ProjectValidationStatus.GOOD
    validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
    merged = ProjectTemplate.merge(base=base, overlay=overlay, validation_info=validation)
    return merged, validation


def _with_provenance(settings: ProvenanceSettings) -> ProjectTemplate:
    return DEFAULT_PROJECT_TEMPLATE.model_copy(update={"provenance": settings})


class TestDefaultTemplate:
    def test_schema_is_1_1_0(self) -> None:
        assert ProjectTemplate.LATEST_SCHEMA_VERSION == "1.1.0"
        assert DEFAULT_PROJECT_TEMPLATE.project_template_schema_version == "1.1.0"

    def test_store_directory_is_at_the_workspace_root(self) -> None:
        directory = DEFAULT_PROJECT_TEMPLATE.directories["griptape-nodes-provenance"]
        assert directory.path_macro == "{workspace_dir}/griptape-nodes-provenance"

    def test_record_situation_never_overwrites(self) -> None:
        situation = DEFAULT_PROJECT_TEMPLATE.situations[BuiltInSituation.SAVE_ARTIFACT_PROVENANCE]
        assert situation.macro.startswith("{griptape-nodes-provenance}/by-path/")
        assert situation.policy.on_collision == SituationFilePolicy.FAIL

    def test_default_template_has_no_provenance_block(self) -> None:
        assert DEFAULT_PROJECT_TEMPLATE.provenance is None


class TestProvenanceBlockMerge:
    def test_absent_block_inherits_the_base(self) -> None:
        base = _with_provenance(ProvenanceSettings(default_failure_policy=ProvenanceFailurePolicy.WARN_AND_CONTINUE))
        merged, _ = _merge('project_template_schema_version: "1.1.0"\nname: "P"\n', base)
        assert merged.provenance == base.provenance

    def test_block_replaces_the_base_wholesale(self) -> None:
        base = _with_provenance(ProvenanceSettings(default_failure_policy=ProvenanceFailurePolicy.WARN_AND_CONTINUE))
        merged, validation = _merge(
            """
project_template_schema_version: "1.1.0"
name: "P"
provenance:
  per_artifact_type:
    Image: producing_node_only
""",
            base,
        )
        assert merged.provenance is not None
        # Keys are normalized to lowercase, and the failure policy falls back to the engine
        # default rather than the base block's.
        assert merged.provenance.per_artifact_type == {"image": ProvenanceCapturePolicy.PRODUCING_NODE_ONLY}
        assert merged.provenance.default_failure_policy == ENGINE_DEFAULT_FAILURE_POLICY
        assert any(
            o.category == ProjectOverrideCategory.PROVENANCE and o.action == ProjectOverrideAction.MODIFIED
            for o in validation.overrides
        )

    def test_explicit_null_clears_an_inherited_block(self) -> None:
        base = _with_provenance(ProvenanceSettings())
        merged, validation = _merge('project_template_schema_version: "1.1.0"\nname: "P"\nprovenance: null\n', base)
        assert merged.provenance is None
        assert any(
            o.category == ProjectOverrideCategory.PROVENANCE and o.action == ProjectOverrideAction.REMOVED
            for o in validation.overrides
        )

    def test_invalid_block_is_reported_and_the_base_kept(self) -> None:
        base = _with_provenance(ProvenanceSettings())
        merged, validation = _merge(
            """
project_template_schema_version: "1.1.0"
name: "P"
provenance:
  default_failure_policy: inherit_project_policy
""",
            base,
        )
        assert merged.provenance == base.provenance
        assert any(problem.field_path.startswith("provenance") for problem in validation.problems)

    def test_non_mapping_block_is_a_load_error(self) -> None:
        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        load_partial_project_template(
            'project_template_schema_version: "1.1.0"\nname: "P"\nprovenance: 3\n', validation
        )
        assert any(problem.field_path == "provenance" for problem in validation.problems)

    def test_overlay_yaml_round_trips_the_block(self) -> None:
        template = _with_provenance(
            ProvenanceSettings(per_artifact_type={"video": ProvenanceCapturePolicy.FULL_WORKFLOW_SNAPSHOT})
        )
        merged, _ = _merge(template.to_overlay_yaml(DEFAULT_PROJECT_TEMPLATE))
        assert merged.provenance == template.provenance


class TestCaptureLevels:
    def test_recording_levels_list_every_policy_that_writes_a_record(self) -> None:
        not_levels = {ProvenanceCapturePolicy.INHERIT_PROJECT_POLICY, ProvenanceCapturePolicy.NO_PROVENANCE_RECORDED}
        assert set(RECORDING_CAPTURE_POLICIES) == set(ProvenanceCapturePolicy) - not_levels
        assert len(RECORDING_CAPTURE_POLICIES) == len(set(RECORDING_CAPTURE_POLICIES))

    def test_recording_levels_run_from_least_to_most_captured(self) -> None:
        assert RECORDING_CAPTURE_POLICIES == (
            ProvenanceCapturePolicy.PRODUCING_NODE_ONLY,
            ProvenanceCapturePolicy.FULL_WORKFLOW_SNAPSHOT,
        )


class TestPolicyResolution:
    def test_explicit_capture_election_beats_the_table(self) -> None:
        policy = resolve_capture_policy(ProvenanceCapturePolicy.PRODUCING_NODE_ONLY, None, artifact_kind=None)
        assert policy == ProvenanceCapturePolicy.PRODUCING_NODE_ONLY

    @pytest.mark.parametrize("requested", [None, ProvenanceCapturePolicy.INHERIT_PROJECT_POLICY])
    def test_inherit_uses_the_engine_table_without_a_project_block(
        self, requested: ProvenanceCapturePolicy | None
    ) -> None:
        assert (
            resolve_capture_policy(requested, None, artifact_kind="image") == ENGINE_DEFAULT_PER_ARTIFACT_TYPE["image"]
        )

    def test_unclaimed_formats_record_nothing(self) -> None:
        policy = resolve_capture_policy(None, ProvenanceSettings(), artifact_kind=None)
        assert policy == ProvenanceCapturePolicy.NO_PROVENANCE_RECORDED

    def test_kind_missing_from_the_project_table_records_nothing(self) -> None:
        settings = ProvenanceSettings(per_artifact_type={"video": ProvenanceCapturePolicy.PRODUCING_NODE_ONLY})
        assert (
            resolve_capture_policy(None, settings, artifact_kind="image")
            == ProvenanceCapturePolicy.NO_PROVENANCE_RECORDED
        )

    def test_failure_policy_resolves_request_then_project_then_engine(self) -> None:
        warn = ProvenanceFailurePolicy.WARN_AND_CONTINUE
        project = ProvenanceSettings(default_failure_policy=warn)
        assert resolve_failure_policy(ProvenanceFailurePolicy.FAIL_ARTIFACT_SAVE, project) == (
            ProvenanceFailurePolicy.FAIL_ARTIFACT_SAVE
        )
        assert resolve_failure_policy(None, project) == warn
        assert resolve_failure_policy(None, None) == ENGINE_DEFAULT_FAILURE_POLICY

    def test_table_rejects_inherit_entries(self) -> None:
        with pytest.raises(ValueError, match="cannot be 'inherit_project_policy'"):
            ProvenanceSettings(per_artifact_type={"image": ProvenanceCapturePolicy.INHERIT_PROJECT_POLICY})
