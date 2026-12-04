"""Provenance capture levels and project-level provenance settings.

These live at the project-template layer (not retained_mode) because they are
project-scoped settings that must travel with projects and published packages
via the template overlay/merge machinery. The engine records no provenance
itself: an artifact capture hook (`retained_mode/managers/artifact_capture.py`)
resolves the capture level for each save from these settings, and the
identity and situation a save carries are
`retained_mode/file_metadata/provenance.py`'s `ProvenanceContent`.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field, field_validator


class ProvenanceCapturePolicy(StrEnum):
    """What a provenance record captures for a given save.

    Deliberately a StrEnum rather than a bool: capture has more than two
    meaningful states and is expected to grow more.
    """

    # Write no record for saves of this type.
    NO_PROVENANCE_RECORDED = "no_provenance_recorded"
    # Record the human-readable envelope (artifact identity + content hash,
    # producing node, parameter summary, parent links) plus the producing
    # node's engine-serialized commands inline, so the node can be rebuilt
    # exactly. Answers "what made this file, from what, with what settings."
    PRODUCING_NODE_ONLY = "producing_node_only"
    # Everything PRODUCING_NODE_ONLY records, plus the entire workflow embedded
    # in the record as the text of a runnable .py workflow file. Answers "give
    # me back the whole rig that produced this."
    FULL_WORKFLOW_SNAPSHOT = "full_workflow_snapshot"


# The policies that write a record, from least to most captured. Each records
# everything the ones before it record: the envelope shape never changes, only
# the payload grows. A hook that caps the level the project asks for walks this
# order.
RECORDING_CAPTURE_POLICIES: tuple[ProvenanceCapturePolicy, ...] = (
    ProvenanceCapturePolicy.PRODUCING_NODE_ONLY,
    ProvenanceCapturePolicy.FULL_WORKFLOW_SNAPSHOT,
)


# The table used when the project template has no provenance block. The
# per-type table IS the whole capture story: a kind not in the table records
# nothing. The engine default covers the shipped artifact providers at full
# capture -- the deliberate provenance-by-default posture. Formats no provider
# claims can never appear in a kind-keyed table, so they never record.
ENGINE_DEFAULT_PER_ARTIFACT_TYPE: dict[str, ProvenanceCapturePolicy] = {
    "image": ProvenanceCapturePolicy.FULL_WORKFLOW_SNAPSHOT,
    "video": ProvenanceCapturePolicy.FULL_WORKFLOW_SNAPSHOT,
    "audio": ProvenanceCapturePolicy.FULL_WORKFLOW_SNAPSHOT,
}


class ProvenanceSettings(BaseModel):
    """Project-level provenance settings, declared in the project template.

    Every save resolves its capture level against this block; a template with
    no block falls through to the engine defaults.
    """

    per_artifact_type: dict[str, ProvenanceCapturePolicy] = Field(
        # Defaults to the engine's table, not an empty one, so a block with no
        # table still records. A block that sets this table replaces all of it:
        # types it leaves out record nothing.
        default_factory=lambda: dict(ENGINE_DEFAULT_PER_ARTIFACT_TYPE),
        description=(
            "Capture policy per artifact type, keyed by the claiming provider's friendly name, "
            "lowercased (e.g. 'image', 'video', 'audio'). A type not in the table "
            "records nothing, and formats no provider claims never record."
        ),
    )

    @field_validator("per_artifact_type")
    @classmethod
    def normalize_per_type_keys(cls, v: dict[str, ProvenanceCapturePolicy]) -> dict[str, ProvenanceCapturePolicy]:
        """Normalize keys to lowercase, so a table matches the lowercased artifact kind."""
        return {key.lower(): policy for key, policy in v.items()}


def resolve_capture_policy(
    project_settings: ProvenanceSettings | None,
    *,
    artifact_kind: str | None,
) -> ProvenanceCapturePolicy:
    """The capture level the project's per-type table sets for a save.

    `artifact_kind` is the claiming provider's friendly name lowercased, or
    None when no provider claims the format. A kind absent from the table (or
    an unclaimed format, which can never be in a kind-keyed table) records
    nothing. With no project block, the engine's default table applies.
    """
    if artifact_kind is None:
        return ProvenanceCapturePolicy.NO_PROVENANCE_RECORDED
    if project_settings is not None:
        table = project_settings.per_artifact_type
    else:
        table = ENGINE_DEFAULT_PER_ARTIFACT_TYPE
    return table.get(artifact_kind, ProvenanceCapturePolicy.NO_PROVENANCE_RECORDED)
