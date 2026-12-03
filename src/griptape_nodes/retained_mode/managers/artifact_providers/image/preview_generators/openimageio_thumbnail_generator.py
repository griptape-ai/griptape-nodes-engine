"""OpenImageIO-based thumbnail generation."""

from __future__ import annotations

from typing import TYPE_CHECKING

import OpenImageIO as oiio

from griptape_nodes.retained_mode.managers.artifact_providers.image._backends import openimageio
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators._openimageio_preview import (
    GRAYSCALE_ALPHA_CHANNEL_NAMES,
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
        profiled = self._prepare_profiled_colour(image)
        if profiled is None:
            image = self._normalize_channels(image)
            image = self._convert_to_srgb(image, source_space=source_space)
        else:
            image = self._normalize_channels(profiled.image)
            if profiled.output_profile is not None:
                self._tag_png_profile(image, profiled.output_profile)
        self._write_preview(image, destination, output_format)

    def _normalize_channels(self, image: oiio.ImageBuf) -> oiio.ImageBuf:
        """Select colour and optional opacity for the preview format."""
        spec = image.spec()
        colour = self._colour_channel_indices(spec)
        if not colour and spec.alpha_channel == 0:
            return self._normalize_alpha_only(image)
        if not colour:
            colour = (0,)  # A depth-only image displays as grayscale.

        if len(colour) < len(RGB_CHANNEL_NAMES):
            channel_order = colour[:1]
            channel_names = ("Y",)
            if self.preview_format != "png":
                channel_order *= len(RGB_CHANNEL_NAMES)
                channel_names = RGB_CHANNEL_NAMES
        else:
            channel_order = colour[: len(RGB_CHANNEL_NAMES)]
            channel_names = RGB_CHANNEL_NAMES

        if spec.alpha_channel >= 0 and self.preview_format in {"png", "webp"}:
            channel_order = (*channel_order, spec.alpha_channel)
            if channel_names == RGB_CHANNEL_NAMES:
                channel_names = RGBA_CHANNEL_NAMES
            else:
                channel_names = GRAYSCALE_ALPHA_CHANNEL_NAMES

        if channel_order == tuple(range(spec.nchannels)):
            return image

        return self._checked(
            oiio.ImageBufAlgo.channels(image, channel_order, channel_names), "convert image channels for"
        )

    def _normalize_alpha_only(self, image: oiio.ImageBuf) -> oiio.ImageBuf:
        """Use black colour for a source which carries opacity alone."""
        if self.preview_format == "png":
            order, names = (0.0, 0), GRAYSCALE_ALPHA_CHANNEL_NAMES
        elif self.preview_format == "webp":
            order, names = (0.0, 0.0, 0.0, 0), RGBA_CHANNEL_NAMES
        else:
            order, names = (0.0, 0.0, 0.0), RGB_CHANNEL_NAMES
        return self._checked(oiio.ImageBufAlgo.channels(image, order, names), "convert image channels for")
