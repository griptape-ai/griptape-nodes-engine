"""Parameters for rounded image previews."""

from pydantic import PositiveInt

from griptape_nodes.retained_mode.managers.artifact_providers.base_generator_parameters import (
    BaseGeneratorParameters,
    Field,
)


class RoundedPreviewParameters(BaseGeneratorParameters):
    """Parameters for rounded preview generation."""

    max_width: PositiveInt = Field(
        default=1024,
        description="Maximum width in pixels for generated preview (1-8192)",
        editor_schema_type="integer",
        le=8192,
    )

    max_height: PositiveInt = Field(
        default=1024,
        description="Maximum height in pixels for generated preview (1-8192)",
        editor_schema_type="integer",
        le=8192,
    )

    corner_radius_percent: float = Field(
        default=2.0,
        description="Corner radius as percentage of smaller dimension (0-10%)",
        editor_schema_type="number",
        ge=0.0,
        le=10.0,
    )
