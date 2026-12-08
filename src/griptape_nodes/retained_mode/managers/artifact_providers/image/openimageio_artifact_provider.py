"""Image artifact provider with OpenImageIO previews and source metadata."""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from griptape_nodes.retained_mode.managers.artifact_providers.image._backends import openimageio, pillow
from griptape_nodes.retained_mode.managers.artifact_providers.image.base_image_artifact_provider import (
    BaseImageArtifactProvider,
)
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.openimageio_rounded_preview_generator import (
    OpenImageIORoundedPreviewGenerator,
)
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.openimageio_thumbnail_generator import (
    OpenImageIOThumbnailGenerator,
)

if TYPE_CHECKING:
    from griptape_nodes.retained_mode.managers.artifact_providers.base_artifact_preview_generator import (
        BaseArtifactPreviewGenerator,
    )
    from griptape_nodes.retained_mode.managers.artifact_providers.image.base_image_artifact_provider import (
        ImageArtifactMetadata,
    )


class OpenImageIOArtifactProvider(BaseImageArtifactProvider):
    """Use OpenImageIO for standard thumbnails, rounded previews and source metadata."""

    standard_thumbnail_backend: ClassVar[str] = "OpenImageIO"
    artifact_metadata_provider_key: ClassVar[str | None] = "openimageio"

    @classmethod
    def get_supported_formats(cls) -> set[str]:
        return openimageio.get_supported_source_formats()

    @classmethod
    def is_fallback_for_format(cls, file_format: str) -> bool:
        """Defer to other providers for formats outside the built-in Pillow list."""
        if cls is not OpenImageIOArtifactProvider:
            return False
        return file_format not in pillow.get_supported_source_formats()

    @classmethod
    def get_artifact_metadata(cls, source_path: str) -> ImageArtifactMetadata | None:
        return openimageio.read_artifact_metadata(source_path)

    @classmethod
    def get_default_preview_generators(cls) -> list[type[BaseArtifactPreviewGenerator]]:
        return [OpenImageIOThumbnailGenerator, OpenImageIORoundedPreviewGenerator]
