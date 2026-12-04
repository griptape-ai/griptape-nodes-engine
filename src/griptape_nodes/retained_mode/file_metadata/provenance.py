"""The provenance a save carries, and the capture outcome its result returns.

`ProvenanceContent` rides `WriteFileRequest.provenance`; `ProvenanceWriteDetails` rides
`WriteFileResultSuccess.provenance`. The engine records nothing itself: it hands the content to the
artifact capture hook installed with `EventManager.set_artifact_capture_hook`
(`retained_mode/managers/artifact_capture.py`), and with no hook installed the content is ignored.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field

from griptape_nodes.common.project_templates.provenance_settings import ProvenanceCapturePolicy
from griptape_nodes.retained_mode.file_metadata.sidecar_metadata import SituationMetadata


class ProducingNodeIdentitySource(StrEnum):
    """Whether the producing node was attested by the caller or inferred from flow state."""

    EXPLICIT = "explicit"
    INFERRED_RESOLVING_NODE = "inferred_resolving_node"


class ProducingNodeIdentity(BaseModel):
    """Identity of the node that performed the save."""

    name: str
    node_type: str
    library_name: str | None = None
    library_version: str | None = None
    identity_source: ProducingNodeIdentitySource = Field(
        default=ProducingNodeIdentitySource.EXPLICIT,
        description=(
            "'explicit' when the saving code attested its own node identity (trustworthy). "
            "'inferred_resolving_node' when the save carried no identity (e.g. a library "
            "predating provenance) and the capture hook attributed it to whichever node was "
            "executing at the time -- a guess that can name the wrong node when several "
            "nodes run in parallel."
        ),
    )


class ProvenanceContent(BaseModel):
    """What the saving code knows about a save, riding a write request for its provenance record.

    It names who made the file and in what situation; the project's settings, not the request,
    decide whether the save is recorded and at what level. See
    `retained_mode/managers/artifact_capture.py` for which writes reach the capture hook.
    """

    producing_node: ProducingNodeIdentity | None = Field(
        default=None, description="None means the capture hook infers the node and flags the record as inferred"
    )
    situation: SituationMetadata | None = None


class ProvenanceWriteDetails(BaseModel):
    """Capture outcome returned on write results, so callers never re-query for a record just created."""

    record_id: str
    record_path: str = Field(
        description=(
            "Where the hook stored the record, in a form its own rollback_capture can act on "
            "directly. A filesystem store gives the absolute on-disk path, never a macro path."
        )
    )
    content_hash: str
    capture_policy: ProvenanceCapturePolicy = Field(
        description="The level the record was written at; never no_provenance_recorded"
    )
