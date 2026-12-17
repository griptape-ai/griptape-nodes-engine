"""Shared settings and encoder interface for standard thumbnail backends."""

from __future__ import annotations

from abc import abstractmethod
from functools import partial
from typing import TYPE_CHECKING, Any

from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators._image_preview_generator import (
    BaseImagePreviewGenerator,
)
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.thumbnail_parameters import (
    ThumbnailParameters,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from griptape_nodes.retained_mode.engine import Engine


class BaseThumbnailGenerator(BaseImagePreviewGenerator):
    """Validate dimensions and supply thumbnail settings to the encoder."""

    def __init__(  # noqa: PLR0913
        self,
        source_file_location: str,
        preview_format: str,
        destination_preview_directory: str,
        destination_preview_file_name: str,
        params: dict[str, Any],
        *,
        engine: Engine | None = None,
    ) -> None:
        """Initialize the generator.

        Args:
            source_file_location: Path to the source image file
            preview_format: Target format (webp, jpg, png)
            destination_preview_directory: Directory where the preview should be saved
            destination_preview_file_name: Filename for the preview
            params: Generator parameters (max_width, max_height)
            engine: The engine whose request bus this generator reads and writes files through

        Raises:
            ValidationError: If parameters are invalid
        """
        super().__init__(
            source_file_location,
            preview_format,
            destination_preview_directory,
            destination_preview_file_name,
            params,
            engine=engine,
        )

        # Validate and convert dict -> Pydantic model
        # Raises ValidationError if invalid
        self.params = ThumbnailParameters.model_validate(params)

    def _build_preview_encoder(self, *, max_source_pixels: int) -> Callable[[bytes, Path], bytes]:
        preserve_text = self.engine.config_manager.get_config_value(
            "preserve_source_metadata_in_thumbnails", default=False, cast_type=bool
        )
        return partial(self._encode_thumbnail, preserve_text=preserve_text, max_source_pixels=max_source_pixels)

    @abstractmethod
    def _encode_thumbnail(
        self, source_bytes: bytes, temp_directory: Path, *, preserve_text: bool, max_source_pixels: int
    ) -> bytes:
        """Return encoded thumbnail bytes without publishing them."""
