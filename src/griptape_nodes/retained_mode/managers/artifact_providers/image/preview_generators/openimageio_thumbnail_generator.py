"""OpenImageIO-based thumbnail generation."""

from __future__ import annotations

from typing import TYPE_CHECKING

import OpenImageIO as oiio

from griptape_nodes.retained_mode.managers.artifact_providers.image._backends import openimageio
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators._openimageio_preview import (
    RGB_CHANNEL_NAMES,
    RGBA_CHANNEL_NAMES,
    OpenImageIOPreview,
)
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.thumbnail_generator_base import (
    BaseThumbnailGenerator,
)
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.thumbnail_parameters import (
    ThumbnailParameters,
)

if TYPE_CHECKING:
    from pathlib import Path

    from griptape_nodes.retained_mode.managers.artifact_providers.base_generator_parameters import (
        BaseGeneratorParameters,
    )


class OpenImageIOThumbnailGenerator(OpenImageIOPreview, BaseThumbnailGenerator):
    """Thumbnail generator with dimension constraints.

    Resizes images to fit within max_width x max_height while preserving aspect ratio.
    """

    @classmethod
    def get_friendly_name(cls) -> str:
        """Human-readable name."""
        return "Standard Thumbnail Generation"

    @classmethod
    def get_supported_source_formats(cls) -> set[str]:
        """Source formats this generator can process."""
        return openimageio.get_supported_source_formats()

    @classmethod
    def get_supported_preview_formats(cls) -> set[str]:
        """Preview formats this generator produces."""
        return {"webp", "jpg", "png"}

    @classmethod
    def get_parameters(cls) -> type[BaseGeneratorParameters]:
        """Get parameter model class."""
        return ThumbnailParameters

    def _encode_thumbnail(
        self, source_bytes: bytes, temp_directory: Path, *, preserve_text: bool, max_source_pixels: int
    ) -> bytes:
        return self._encode_openimageio_preview(
            source_bytes,
            temp_directory,
            preserve_text=preserve_text,
            max_source_pixels=max_source_pixels,
            render=self._render_thumbnail,
        )

    def _render_thumbnail(self, image: oiio.ImageBuf, destination: Path) -> None:
        source_space = self._source_colour_space(image)
        output_format = self._output_pixel_format(image)
        image = self._prepare_geometry(image, self.params.max_width, self.params.max_height)
        image = self._normalize_channels(image)
        image = self._convert_to_srgb(image, source_space=source_space)
        self._write_preview(image, destination, output_format)

    def _normalize_channels(self, image: oiio.ImageBuf) -> oiio.ImageBuf:
        """Select channels supported by the preview format.

        JPEG expands grayscale to RGB and drops alpha. WebP expands grayscale
        to RGB and retains alpha when present. PNG retains grayscale channels.
        Other inputs keep their first three channels for JPEG or first four
        channels for PNG/WebP. Return the original image when no conversion is needed.
        """
        channel_count = image.spec().nchannels
        max_channels = len(RGBA_CHANNEL_NAMES)
        # Map input channel counts to source indices for each output channel.
        # Repeating index 0 fills R/G/B with grayscale; index 1 retains grayscale alpha.
        grayscale_channels: dict[int, tuple[int, ...]] = {}
        if self.preview_format in {"jpg", "jpeg"}:
            max_channels = len(RGB_CHANNEL_NAMES)
            grayscale_channels = {1: (0, 0, 0), 2: (0, 0, 0)}
        elif self.preview_format == "webp":
            grayscale_channels = {1: (0, 0, 0), 2: (0, 0, 0, 1)}

        channel_order = grayscale_channels.get(channel_count, tuple(range(min(channel_count, max_channels))))
        if channel_order == tuple(range(channel_count)):
            return image

        converted = oiio.ImageBufAlgo.channels(image, channel_order, RGBA_CHANNEL_NAMES[: len(channel_order)])
        if converted.has_error:
            msg = f"Attempted to convert image channels for '{self.source_file_location}'. Failed due to {converted.geterror()}."
            raise OSError(msg)
        return converted
