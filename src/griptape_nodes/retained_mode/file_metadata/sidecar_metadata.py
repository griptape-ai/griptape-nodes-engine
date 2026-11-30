"""Situation context models captured at save time.

These used to anchor the sidecar JSON system (mutable `.griptape-nodes-metadata/`
files written next to every save). Sidecars are replaced by immutable provenance
records; the situation models live on because records carry the same context in
`ProvenanceContent.situation`.
"""

from __future__ import annotations

from pydantic import BaseModel

from griptape_nodes.common.project_templates.situation import SituationFilePolicy


class SituationPolicy(BaseModel):
    """File collision and directory creation policy from the situation template."""

    on_collision: SituationFilePolicy | None = None
    create_dirs: bool | None = None


class SituationMetadata(BaseModel):
    """Situation context captured at save time."""

    name: str | None = None
    macro: str | None = None
    policy: SituationPolicy | None = None
    variables: dict[str, str] | None = None
