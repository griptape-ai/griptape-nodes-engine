"""Shared rendering and scratch storage for OpenImageIO previews."""

from __future__ import annotations

import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

import OpenImageIO as oiio

from griptape_nodes.drivers.image_metadata.png_chunks import read_png_text, rewrite_png_text_bytes
from griptape_nodes.files.path_utils import canonicalize_for_io
from griptape_nodes.retained_mode.managers.artifact_providers.image._backends import openimageio

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger("griptape_nodes")

# OpenImageIO's built-in colour config. It is named explicitly so a studio `$OCIO` config, which
# may not define these spaces, cannot change what a thumbnail looks like or stop it being made.
COLOUR_CONFIG = "ocio://default"
SRGB_COLOUR_SPACE = "srgb_rec709_scene"
LINEAR_COLOUR_SPACE = "lin_rec709_scene"
FLOAT_PIXEL_FORMATS = (oiio.HALF, oiio.FLOAT, oiio.DOUBLE)

GRAYSCALE_ALPHA_CHANNELS = 2
GRAYSCALE_ALPHA_CHANNEL_NAMES = ("Y", "A")
RGB_CHANNEL_NAMES = ("R", "G", "B")
RGBA_CHANNEL_NAMES = (*RGB_CHANNEL_NAMES, "A")


class OpenImageIOPreview:
    """Render an image preview into private storage before publication."""

    source_file_location: str
    preview_format: str

    def _encode_openimageio_preview(
        self,
        source_bytes: bytes,
        temp_directory: Path,
        *,
        preserve_text: bool,
        max_source_pixels: int,
        render: Callable[[oiio.ImageBuf, Path], None],
    ) -> bytes:
        """Decode, render and remove private source/output storage within one worker operation."""
        directory = canonicalize_for_io(temp_directory)
        directory.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="gtn-image-preview-", dir=directory) as private_directory:
            source_suffix = Path(self.source_file_location).suffix
            source = canonicalize_for_io(Path(private_directory) / f"source{source_suffix}")
            source.write_bytes(source_bytes)
            image = self._read_image(source, max_source_pixels=max_source_pixels)
            source_text = {}
            if (
                preserve_text
                and self.preview_format == "png"
                and image.nativespec().get_string_attribute("oiio:SourceFileFormat") == "png"
            ):
                source_text = self._read_source_png_text(source)
            scratch = canonicalize_for_io(Path(private_directory) / f"preview.{self.preview_format}")
            render(image, scratch)
            content = scratch.read_bytes()
        if self.preview_format == "png":
            content = rewrite_png_text_bytes(content, source_text, discard_existing=True)
        return content

    def _read_source_png_text(self, source: Path) -> dict[str, str]:
        try:
            return read_png_text(source)
        except (OSError, ValueError) as error:
            logger.warning("Could not preserve PNG text from '%s': %s", self.source_file_location, error)
            return {}

    def _read_image(self, source: Path, *, max_source_pixels: int) -> oiio.ImageBuf:
        """Decode the private source file eagerly before rendering."""
        config = oiio.ImageSpec()
        # Prevent OIIO from premultiplying the alpha so we write back what we read.
        config.attribute("oiio:UnassociatedAlpha", 1)

        image = oiio.ImageBuf(str(source), 0, 0, config)
        spec = image.spec()
        source_pixels = spec.width * spec.height * max(1, spec.depth)
        if source_pixels > max_source_pixels:
            msg = (
                f"Attempted to create a preview for '{self.source_file_location}'. Failed due to the image "
                f"dimensions {spec.width} x {spec.height} containing {source_pixels:,} pixels, exceeding "
                f"max_thumbnail_source_pixels={max_source_pixels:,}. Increase this setting only if your "
                "machine has enough memory."
            )
            raise OSError(msg)
        if not image.read(force=True):
            reason = image.geterror()
            msg = f"Attempted to load image '{self.source_file_location}'. Failed due to {reason}."
            raise OSError(msg)

        self._normalize_decoded_alpha(image)
        return image

    def _normalize_decoded_alpha(self, image: oiio.ImageBuf) -> None:
        """Correct reader-specific alpha metadata before filtering and export."""
        spec = image.specmod()
        source_format = image.nativespec().get_string_attribute("oiio:SourceFileFormat")
        if not -1 <= spec.alpha_channel < spec.nchannels:
            spec.alpha_channel = -1
            if source_format == "gif" and spec.channelnames.count("A") == 1:
                # The palette reader can report an out-of-range alpha index for straight RGBA.
                spec.alpha_channel = spec.channelnames.index("A")
                spec.attribute("oiio:UnassociatedAlpha", 1)

        if spec.alpha_channel < 0 or spec.get_int_attribute("oiio:UnassociatedAlpha", -1) != -1:
            return
        if source_format in {"bmp", "ico"}:
            # The bitmap readers copy straight samples without tagging their association.
            spec.attribute("oiio:UnassociatedAlpha", 1)
        elif source_format == "dds" and spec.get_string_attribute("compression") in {"DXT2", "DXT4"}:
            # The DDS reader already divides the colour in these layouts by alpha.
            spec.attribute("oiio:UnassociatedAlpha", 1)

    def _output_pixel_format(self, image: oiio.ImageBuf) -> oiio.BASETYPE:
        if self.preview_format == "png" and image.nativespec().format == oiio.UINT16:
            return oiio.UINT16
        return oiio.UINT8

    def _write_preview(self, image: oiio.ImageBuf, destination: Path, output_format: oiio.BASETYPE) -> None:
        spec = image.specmod()
        if self.preview_format in {"jpg", "jpeg"}:
            # Match Pillow's default JPEG quality and chroma subsampling.
            spec.attribute("compression", "jpeg:75")
            spec.attribute("CompressionQuality", 75)
            spec.attribute("jpeg:subsampling", "4:2:0")
            spec.attribute("jpeg:progressive", 0)
        elif self.preview_format == "webp":
            # Match Pillow's static WebP encoding defaults.
            spec.attribute("compression", "webp:80")
            spec.attribute("webp:method", 4)

        if not image.write(str(destination), output_format, self.preview_format):
            msg = f"Attempted to encode image '{self.source_file_location}'. Failed due to {image.geterror()}."
            raise OSError(msg)

    def _prepare_geometry(self, image: oiio.ImageBuf, max_width: int, max_height: int) -> oiio.ImageBuf:
        image = self._fit_display_window(image, max_width, max_height)
        image = oiio.ImageBufAlgo.reorient(image)
        if image.has_error:
            msg = f"Attempted to orient image '{self.source_file_location}'. Failed due to {image.geterror()}."
            raise OSError(msg)

        return self._ensure_straight_alpha(image)

    def _fit_display_window(self, image: oiio.ImageBuf, max_width: int, max_height: int) -> oiio.ImageBuf:
        """Fit the display frame to the bounds, clipping overscan and padding missing pixels."""
        spec = image.spec()
        # Fit the unrotated image against swapped bounds when reorientation swaps axes.
        if openimageio.orientation_swaps_axes(spec):
            max_width, max_height = max_height, max_width
        scale = min(1, max_width / spec.full_width, max_height / spec.full_height)
        width = max(1, round(spec.full_width * scale))
        height = max(1, round(spec.full_height * scale))
        display = image.roi_full
        # Clip overscan before filtering so pixels outside the frame cannot bleed into it.
        left = max(spec.x, display.xbegin)
        top = max(spec.y, display.ybegin)
        right = min(spec.x + spec.width, display.xend)
        bottom = min(spec.y + spec.height, display.yend)
        if left >= right or top >= bottom:
            # Build the fitted blank frame without letting Lanczos sample outside the display window.
            blank_spec = oiio.ImageSpec(spec)
            fitted = oiio.ROI(0, width, 0, height, 0, 1, 0, spec.nchannels)
            blank_spec.roi = fitted
            blank_spec.roi_full = fitted
            return self._checked(oiio.ImageBuf(blank_spec, zero=True), "frame")
        has_overscan = (
            spec.x < display.xbegin
            or spec.y < display.ybegin
            or spec.x + spec.width > display.xend
            or spec.y + spec.height > display.yend
        )
        if has_overscan:
            image = self._checked(
                oiio.ImageBufAlgo.crop(image, oiio.ROI(left, right, top, bottom, 0, 1, 0, spec.nchannels)),
                "frame",
            )
        if width != spec.full_width or height != spec.full_height:
            image = self._resize_image(image, width, height)
        elif (
            spec.x != 0
            or spec.y != 0
            or spec.full_x != 0
            or spec.full_y != 0
            or spec.width != spec.full_width
            or spec.height != spec.full_height
        ):
            image = self._checked(oiio.ImageBufAlgo.cut(image, display), "frame")

        return image

    def _resize_image(self, image: oiio.ImageBuf, width: int, height: int) -> oiio.ImageBuf:
        """Filter associated colour and alpha together; the shared output boundary straightens it."""
        spec = image.spec()
        has_alpha = spec.alpha_channel >= 0
        if has_alpha and spec.format not in FLOAT_PIXEL_FORMATS:
            # Integer premultiplication discards colour precision at small alpha values.
            image = self._checked(image.copy(oiio.FLOAT), "prepare alpha precision for")
        if has_alpha and spec.get_int_attribute("oiio:UnassociatedAlpha", 0) == 1:
            image = self._checked(oiio.ImageBufAlgo.premult(image), "premultiply")
        resized = oiio.ImageBufAlgo.resize(
            image, filtername="lanczos3", roi=oiio.ROI(0, width, 0, height, 0, 1, 0, spec.nchannels)
        )
        if resized.has_error:
            msg = f"Attempted to resize image '{self.source_file_location}'. Failed due to {resized.geterror()}."
            raise OSError(msg)
        return resized

    def _ensure_straight_alpha(self, image: oiio.ImageBuf) -> oiio.ImageBuf:
        """Straighten associated colour before output channel selection can discard its alpha."""
        spec = image.spec()
        if spec.alpha_channel < 0 or spec.get_int_attribute("oiio:UnassociatedAlpha", 0) == 1:
            return image
        return self._checked(oiio.ImageBufAlgo.unpremult(image), "unpremultiply")

    def _convert_to_srgb(self, image: oiio.ImageBuf, *, source_space: str | None) -> oiio.ImageBuf:
        """Convert scene-referred pixels to sRGB, which is what the 8-bit preview formats hold.

        Scene-linear light written without a transform is too dark and clips its highlights.
        PNG, JPEG, WebP and other 8-bit sources are already display-referred, so they are
        returned as they are. A float source with no colour space is taken to be scene-linear.
        A source in a space the built-in config does not define, such as a camera log curve, is
        also returned as it is, and the preview says so in the log.
        """
        if source_space is None or source_space == SRGB_COLOUR_SPACE:
            return image

        config = oiio.ColorConfig(COLOUR_CONFIG)
        if config.getColorSpaceIndex(source_space) < 0:
            logger.warning(
                "Attempted to convert '%s' to sRGB for its preview. Its colour space '%s' is not in the built-in "
                "colour config, so the preview shows the pixel values unchanged.",
                self.source_file_location,
                source_space,
            )
            return image

        # A grayscale-alpha image goes through RGBA, because OpenImageIO cannot tell it from two
        # colour channels and would convert its alpha.
        grayscale_alpha = image.spec().nchannels == GRAYSCALE_ALPHA_CHANNELS
        if grayscale_alpha:
            image = self._checked(
                oiio.ImageBufAlgo.channels(image, (0, 0, 0, 1), RGBA_CHANNEL_NAMES), "convert colours of"
            )

        # The shared output boundary has already straightened colour before channel selection.
        converted = self._checked(
            oiio.ImageBufAlgo.colorconvert(
                image, source_space, SRGB_COLOUR_SPACE, unpremult=False, colorconfig=COLOUR_CONFIG
            ),
            "convert colours of",
        )

        if grayscale_alpha:
            converted = self._checked(
                oiio.ImageBufAlgo.channels(converted, (0, 3), GRAYSCALE_ALPHA_CHANNEL_NAMES), "convert colours of"
            )
        return converted

    def _checked(self, image: oiio.ImageBuf, action: str) -> oiio.ImageBuf:
        """Return `image`, or raise when the operation that produced it failed."""
        if image.has_error:
            msg = f"Attempted to {action} '{self.source_file_location}' for its preview. Failed due to {image.geterror()}."
            raise OSError(msg)
        return image

    @staticmethod
    def _source_colour_space(image: oiio.ImageBuf) -> str | None:
        """The colour space to convert from, or None when the pixels need no conversion."""
        tagged = image.spec().get_string_attribute("oiio:ColorSpace", "")
        if tagged:
            return tagged
        if image.nativespec().format in FLOAT_PIXEL_FORMATS:
            return LINEAR_COLOUR_SPACE
        return None
