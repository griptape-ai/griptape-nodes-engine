"""Rounded image previews rendered with OpenImageIO."""

from __future__ import annotations

from functools import partial
from math import ceil, sqrt
from typing import TYPE_CHECKING, Any

import OpenImageIO as oiio

from griptape_nodes.retained_mode.managers.artifact_providers.image._backends import openimageio
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators._image_preview_generator import (
    BaseImagePreviewGenerator,
)
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators._openimageio_preview import (
    FLOAT_PIXEL_FORMATS,
    GRAYSCALE_ALPHA_CHANNEL_NAMES,
    RGB_CHANNEL_NAMES,
    RGBA_CHANNEL_NAMES,
    OpenImageIOPreview,
    PreparedPreviewColour,
)
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.rounded_preview_parameters import (
    RoundedPreviewParameters,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.managers.artifact_providers.base_generator_parameters import (
        BaseGeneratorParameters,
    )


class OpenImageIORoundedPreviewGenerator(OpenImageIOPreview, BaseImagePreviewGenerator):
    """Apply a corner mask to source transparency or composite it onto white for JPEG."""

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
        super().__init__(
            source_file_location,
            preview_format,
            destination_preview_directory,
            destination_preview_file_name,
            params,
            engine=engine,
        )

        self.params = RoundedPreviewParameters.model_validate(params)

    def _build_preview_encoder(self, *, max_source_pixels: int) -> Callable[[bytes, Path], bytes]:
        return partial(
            self._encode_openimageio_preview,
            max_source_pixels=max_source_pixels,
            preserve_text=False,
            render=self._render_rounded_preview,
        )

    def _render_rounded_preview(self, image: oiio.ImageBuf, destination: Path) -> None:
        source_space = self._source_colour_space(image)
        output_format = self._output_pixel_format(image)
        is_jpeg = self.preview_format in {"jpg", "jpeg"}
        if is_jpeg:
            if image.spec().format == oiio.HALF:
                image = self._checked(image.copy(oiio.FLOAT), "prepare JPEG filtering precision for")
            # Clear invalid samples before filtering spreads them to neighbouring pixels.
            self._clear_non_finite_samples(image)
        image = self._prepare_geometry(image, self.params.max_width, self.params.max_height)
        colour = self._prepare_colour(image, source_space=source_space)
        image = colour.image
        self._apply_corner_mask(image)
        if is_jpeg:
            image = self._composite_onto_white(image)
        self._filter_output_metadata(image, output_profile=colour.output_profile)
        self._write_preview(image, destination, output_format)

    def _prepare_colour(self, image: oiio.ImageBuf, *, source_space: str | None) -> PreparedPreviewColour:
        profiled = self._prepare_profiled_colour(image)
        if profiled is None:
            rgba = self._to_rgba(image)
            return PreparedPreviewColour(self._convert_to_srgb(rgba, source_space=source_space))
        colour_channels = self._colour_channel_indices(profiled.image.spec())
        if profiled.output_profile is not None and len(colour_channels) == 1:
            alpha = self._source_alpha(profiled.image)
            gray_alpha = self._select_straight_channels(
                profiled.image, (*colour_channels, alpha), GRAYSCALE_ALPHA_CHANNEL_NAMES
            )
            return PreparedPreviewColour(gray_alpha, output_profile=profiled.output_profile)
        return PreparedPreviewColour(self._to_rgba(profiled.image), output_profile=profiled.output_profile)

    def _to_rgba(self, image: oiio.ImageBuf) -> oiio.ImageBuf:
        colour_channels: list[int | float] = list(self._colour_channel_indices(image.spec()))
        if not colour_channels and image.spec().z_channel >= 0:
            colour_channels = [image.spec().z_channel]
        if not colour_channels:
            # OpenImageIO uses float channel entries as constant samples.
            colour_channels = [0.0] * len(RGB_CHANNEL_NAMES)
        elif len(colour_channels) < len(RGB_CHANNEL_NAMES):
            colour_channels = colour_channels[:1] * len(RGB_CHANNEL_NAMES)
        channel_order = (*colour_channels[: len(RGB_CHANNEL_NAMES)], self._source_alpha(image))
        return self._select_straight_channels(image, channel_order, RGBA_CHANNEL_NAMES)

    def _select_straight_channels(
        self, image: oiio.ImageBuf, channel_order: tuple[int | float, ...], channel_names: tuple[str, ...]
    ) -> oiio.ImageBuf:
        selected = self._checked(
            oiio.ImageBufAlgo.channels(image, channel_order, channel_names), "prepare channels for"
        )
        selected.specmod().attribute("oiio:UnassociatedAlpha", 1)
        return selected

    def _apply_corner_mask(self, image: oiio.ImageBuf) -> None:
        spec = image.spec()
        radius = int(min(spec.width, spec.height) * self.params.corner_radius_percent / 100)
        if radius == 0:
            return

        # Each quarter circle intersects a scanline at one point. Clear only the
        # alpha outside the arc, leaving the source alpha untouched inside it.
        centre = radius - 0.5
        alpha = spec.alpha_channel
        for row in range(radius):
            # Even the last row is half a pixel from the centre, so the inset is positive.
            distance = centre - row
            inset = ceil(centre - sqrt(centre**2 - distance**2))
            for y in (row, spec.height - 1 - row):
                for x in (0, spec.width - inset):
                    roi = oiio.ROI(spec.x + x, spec.x + x + inset, spec.y + y, spec.y + y + 1, 0, 1, alpha, alpha + 1)
                    if not oiio.ImageBufAlgo.zero(image, roi):
                        msg = f"Attempted to round the corners of '{self.source_file_location}'. Failed due to {image.geterror()}."
                        raise OSError(msg)

    def _composite_onto_white(self, image: oiio.ImageBuf) -> oiio.ImageBuf:
        working = self._checked(image.copy(oiio.FLOAT), "prepare alpha precision for")
        # Filtering and colour conversion can produce non-finite colour. Multiplying it by zero still yields NaN.
        self._clear_non_finite_samples(working)
        # Lanczos can ring past the opacity range. Leave HDR colour intact until compositing.
        alpha = working.spec().alpha_channel
        alpha_roi = working.roi
        alpha_roi.chbegin = alpha
        alpha_roi.chend = alpha + 1
        if not oiio.ImageBufAlgo.clamp(working, working, 0.0, 1.0, roi=alpha_roi):
            msg = f"Attempted to limit opacity for JPEG preview of '{self.source_file_location}'. Failed due to {working.geterror()}."
            raise OSError(msg)
        associated = self._checked(oiio.ImageBufAlgo.premult(working), "premultiply")
        white = oiio.ImageBuf(associated.spec())
        if not oiio.ImageBufAlgo.fill(white, (1.0, 1.0, 1.0, 1.0)):
            msg = f"Attempted to create a white background for '{self.source_file_location}'. Failed due to {white.geterror()}."
            raise OSError(msg)
        blended = self._checked(oiio.ImageBufAlgo.over(associated, white), "composite onto white for")
        return self._checked(oiio.ImageBufAlgo.channels(blended, (0, 1, 2), RGB_CHANNEL_NAMES), "prepare JPEG for")

    def _clear_non_finite_samples(self, image: oiio.ImageBuf) -> None:
        if image.spec().format not in FLOAT_PIXEL_FORMATS:
            return
        if not oiio.ImageBufAlgo.fixNonFinite(image, image, oiio.NONFINITE_BLACK):
            msg = f"Attempted to remove invalid samples for JPEG preview of '{self.source_file_location}'. Failed due to {image.geterror()}."
            raise OSError(msg)

    @classmethod
    def get_friendly_name(cls) -> str:
        return "Rounded Image Preview Generation"

    @classmethod
    def get_supported_source_formats(cls) -> set[str]:
        return openimageio.get_supported_source_formats()

    @classmethod
    def get_supported_preview_formats(cls) -> set[str]:
        return {"png", "webp", "jpg"}

    @classmethod
    def get_parameters(cls) -> type[BaseGeneratorParameters]:
        return RoundedPreviewParameters

    @staticmethod
    def _source_alpha(image: oiio.ImageBuf) -> int | float:
        alpha = image.spec().alpha_channel
        if alpha < 0:
            return 1.0  # A float channel entry supplies a constant instead of a source index.
        return alpha

    def _filter_output_metadata(self, image: oiio.ImageBuf, *, output_profile: bytes | None) -> None:
        spec = image.specmod()
        allowed = {"oiio:UnassociatedAlpha"}
        if output_profile is None:
            allowed.add("oiio:ColorSpace")
        for name in [attribute.name for attribute in spec.extra_attribs if attribute.name not in allowed]:
            spec.erase_attribute(name, casesensitive=True)
        if output_profile is not None:
            self._tag_png_profile(image, output_profile)
