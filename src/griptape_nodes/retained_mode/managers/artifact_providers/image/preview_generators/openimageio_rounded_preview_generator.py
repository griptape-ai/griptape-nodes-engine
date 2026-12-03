"""Rounded image previews rendered with OpenImageIO."""

from __future__ import annotations

import logging
from collections.abc import Buffer
from dataclasses import dataclass
from functools import partial
from io import BytesIO
from math import ceil, sqrt
from typing import TYPE_CHECKING, Any, cast

import OpenImageIO as oiio
from PIL import Image, ImageCms, features

from griptape_nodes.retained_mode.managers.artifact_providers.image._backends import openimageio
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators._image_preview_generator import (
    BaseImagePreviewGenerator,
)
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators._openimageio_preview import (
    FLOAT_PIXEL_FORMATS,
    GRAYSCALE_ALPHA_CHANNEL_NAMES,
    RGB_CHANNEL_NAMES,
    RGBA_CHANNEL_NAMES,
    SRGB_COLOUR_SPACE,
    OpenImageIOPreview,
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


logger = logging.getLogger("griptape_nodes")


@dataclass(frozen=True)
class _PreparedColour:
    image: oiio.ImageBuf
    output_profile: bytes | None = None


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

    def _prepare_colour(self, image: oiio.ImageBuf, *, source_space: str | None) -> _PreparedColour:
        raw_profile = image.spec().getattribute("ICCProfile")
        if isinstance(raw_profile, Buffer):
            try:
                return self._prepare_profiled_colour(image, bytes(raw_profile))
            except ImageCms.PyCMSError as error:
                logger.warning(
                    "Could not use the ICC profile for preview of '%s': %s", self.source_file_location, error
                )

        rgba = self._to_rgba(image)
        return _PreparedColour(self._convert_to_srgb(rgba, source_space=source_space))

    def _prepare_profiled_colour(self, image: oiio.ImageBuf, profile: bytes) -> _PreparedColour:
        spec = image.spec()
        colour_channels = tuple(channel for channel in range(spec.nchannels) if channel != spec.alpha_channel)
        transform = self._build_icc_transform(profile, colour_channel_count=len(colour_channels))
        if self.preview_format != "png":
            return _PreparedColour(self._convert_icc_to_srgb(image, transform, colour_channels))
        if transform.input_mode == "L":
            alpha = self._source_alpha(image)
            gray_alpha = self._select_straight_channels(
                image, (colour_channels[0], alpha), GRAYSCALE_ALPHA_CHANNEL_NAMES
            )
            return _PreparedColour(gray_alpha, output_profile=profile)
        return _PreparedColour(self._to_rgba(image), output_profile=profile)

    def _convert_icc_to_srgb(
        self, image: oiio.ImageBuf, transform: ImageCms.ImageCmsTransform, colour_channels: tuple[int, ...]
    ) -> oiio.ImageBuf:
        spec = image.spec()
        names = ("Y",) if transform.input_mode == "L" else RGB_CHANNEL_NAMES
        colour = self._checked(oiio.ImageBufAlgo.channels(image, colour_channels, names), "select colour channels for")
        pixels = memoryview(cast("Buffer", colour.get_pixels(oiio.UINT8)))
        with Image.frombytes(transform.input_mode, (spec.width, spec.height), pixels.tobytes()) as source:
            converted = ImageCms.applyTransform(source, transform)
        if converted is None:
            msg = "the colour profile transform returned no pixels"
            raise ImageCms.PyCMSError(msg)
        with converted:
            rgb_pixels = memoryview(converted.tobytes()).cast("B", (spec.height, spec.width, len(RGB_CHANNEL_NAMES)))
        rgb = self._checked(oiio.ImageBuf(rgb_pixels), "prepare profile-converted pixels for")
        if spec.alpha_channel >= 0:
            alpha = self._checked(oiio.ImageBufAlgo.channels(image, (spec.alpha_channel,), ("A",)), "select alpha for")
            rgba = self._checked(oiio.ImageBufAlgo.channel_append(rgb, alpha), "restore alpha for")
        else:
            rgba = self._to_rgba(rgb)
        rgba.specmod().attribute("oiio:UnassociatedAlpha", 1)
        rgba.specmod().attribute("oiio:ColorSpace", SRGB_COLOUR_SPACE)
        return rgba

    def _to_rgba(self, image: oiio.ImageBuf) -> oiio.ImageBuf:
        spec = image.spec()
        colour_channels: list[int | float] = [
            channel for channel in range(spec.nchannels) if channel != spec.alpha_channel
        ]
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
            distance = centre - row
            inset = ceil(centre - sqrt(centre**2 - distance**2))
            if inset <= 0:
                continue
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

    @staticmethod
    def _build_icc_transform(profile: bytes, *, colour_channel_count: int) -> ImageCms.ImageCmsTransform:
        if not features.check_module("littlecms2"):
            msg = "the colour profile converter is unavailable"
            raise ImageCms.PyCMSError(msg)
        # The ICC header identifies the pixel colour model at bytes 16 through 19.
        colour_model = profile[16:20]
        if colour_model == b"GRAY" and colour_channel_count == 1:
            mode = "L"
        elif colour_model == b"RGB " and colour_channel_count == len(RGB_CHANNEL_NAMES):
            mode = "RGB"
        else:
            msg = "the profile's colour model does not match the decoded channels"
            raise ImageCms.PyCMSError(msg)
        return ImageCms.buildTransform(BytesIO(profile), ImageCms.createProfile("sRGB"), mode, "RGB")

    @staticmethod
    def _filter_output_metadata(image: oiio.ImageBuf, *, output_profile: bytes | None) -> None:
        spec = image.specmod()
        allowed = {"oiio:UnassociatedAlpha"}
        if output_profile is None:
            allowed.add("oiio:ColorSpace")
        for name in [attribute.name for attribute in spec.extra_attribs if attribute.name not in allowed]:
            spec.erase_attribute(name, casesensitive=True)
        if output_profile is not None:
            # The PNG writer assumes sRGB when this tag is absent. The ICC profile supplies the colour space.
            spec.attribute("oiio:ColorSpace", "ICC")
            spec.attribute("ICCProfile", oiio.TypeDesc(f"uint8[{len(output_profile)}]"), output_profile)
