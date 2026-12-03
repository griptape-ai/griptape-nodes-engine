"""Tests for OpenImageIO preview geometry."""

from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
from pytest_mock import MockerFixture

try:
    import OpenImageIO as oiio
except ModuleNotFoundError as error:
    if error.name != "OpenImageIO":
        raise
    pytest.skip("OpenImageIO renderer tests require the optional dependency", allow_module_level=True)

from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.managers.artifact_providers.image._backends.openimageio import (
    EXIF_ORIENTATION_FLIP_HORIZONTAL,
    EXIF_ORIENTATION_FLIP_VERTICAL,
    EXIF_ORIENTATION_NORMAL,
    EXIF_ORIENTATION_ROTATE_90_CLOCKWISE,
    EXIF_ORIENTATION_ROTATE_90_COUNTERCLOCKWISE,
    EXIF_ORIENTATION_ROTATE_180,
    EXIF_ORIENTATION_TRANSPOSE,
    EXIF_ORIENTATION_TRANSVERSE,
)
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.openimageio_thumbnail_generator import (
    OpenImageIOThumbnailGenerator as ThumbnailGenerator,
)


class TestPreviewGeometry:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("orientation", "expected_resize_size"),
        [
            pytest.param(EXIF_ORIENTATION_NORMAL, (32, 21), id="normal"),
            pytest.param(EXIF_ORIENTATION_FLIP_HORIZONTAL, (32, 21), id="flip-horizontal"),
            pytest.param(EXIF_ORIENTATION_ROTATE_180, (32, 21), id="rotate-180"),
            pytest.param(EXIF_ORIENTATION_FLIP_VERTICAL, (32, 21), id="flip-vertical"),
            pytest.param(EXIF_ORIENTATION_TRANSPOSE, (48, 32), id="transpose"),
            pytest.param(EXIF_ORIENTATION_ROTATE_90_CLOCKWISE, (48, 32), id="rotate-90-clockwise"),
            pytest.param(EXIF_ORIENTATION_TRANSVERSE, (48, 32), id="transverse"),
            pytest.param(EXIF_ORIENTATION_ROTATE_90_COUNTERCLOCKWISE, (48, 32), id="rotate-90-counterclockwise"),
        ],
    )
    async def test_resize_before_reorient(  # noqa: PLR0913, PLR0917 - Independent fixtures and orientation axes.
        self,
        engine: Engine,
        tmp_path: Path,
        mocker: MockerFixture,
        orientation: int,
        expected_resize_size: tuple[int, int],
        image_source: Callable[[str, str], Path],
    ) -> None:
        # Given an asymmetric image with distinct corners and rectangular bounds.
        source = image_source("orientation", f"orientation_{orientation}")
        destination = tmp_path / "preview.png"
        reorient = mocker.spy(oiio.ImageBufAlgo, "reorient")
        generator = ThumbnailGenerator(
            str(source), "png", str(tmp_path), destination.name, {"max_width": 32, "max_height": 48}, engine=engine
        )

        # When the thumbnail is rendered.
        filename = await generator.attempt_generate_preview()

        # Then only thumbnail-sized pixels are reoriented, with the expected corners and bounds.
        assert filename == destination.name
        resized = reorient.call_args.args[0].spec()
        assert (resized.width, resized.height) == expected_resize_size

    @pytest.mark.asyncio
    async def test_overscan_colour_cannot_bleed_into_display_frame(self, engine: Engine, tmp_path: Path) -> None:
        # Given green frame pixels surrounded by red overscan.
        spec = oiio.ImageSpec(12, 12, 3, oiio.FLOAT)
        spec.x, spec.y = -2, -2
        spec.full_width, spec.full_height = 8, 8
        spec.attribute("oiio:ColorSpace", "sRGB")
        image = oiio.ImageBuf(spec)
        filled = oiio.ImageBufAlgo.fill(image, (1, 0, 0))
        assert filled
        framed = oiio.ImageBufAlgo.fill(image, (0, 1, 0), roi=oiio.ROI(0, 8, 0, 8, 0, 1, 0, 3))
        assert framed
        source = tmp_path / "overscan.exr"
        written = image.write(str(source))
        assert written
        generator = ThumbnailGenerator(
            str(source), "png", str(tmp_path), "preview.png", {"max_width": 4, "max_height": 4}, engine=engine
        )

        # When the display frame is reduced, exterior red must contribute nothing.
        filename = await generator.attempt_generate_preview()
        preview = oiio.ImageBuf(str(tmp_path / filename))
        read = preview.read(force=True)
        assert read
        corners = [preview.getpixel(x, y) for x, y in [(0, 0), (3, 0), (0, 3), (3, 3)]]
        for corner in corners:
            assert corner == pytest.approx((0, 1, 0), abs=1e-6)

    @staticmethod
    def _failed_image() -> oiio.ImageBuf:
        """An image buffer that reports an error, as OpenImageIO does when an operation fails."""
        failed = oiio.ImageBuf("/nonexistent/failed.png")
        assert failed.has_error
        return failed

    @staticmethod
    def _generator(
        engine: Engine, source: Path, tmp_path: Path, preview_format: str, params: dict[str, int] | None = None
    ) -> ThumbnailGenerator:
        return ThumbnailGenerator(
            str(source), preview_format, str(tmp_path), f"preview.{preview_format}", params or {}, engine=engine
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("step", "message"),
        [("resize", "resize image"), ("reorient", "orient image")],
    )
    async def test_failed_geometry_step_raises(  # noqa: PLR0913, PLR0917 - Independent fixtures and failure axes.
        self,
        engine: Engine,
        tmp_path: Path,
        mocker: MockerFixture,
        step: str,
        message: str,
        image_source: Callable[[str, str], Path],
    ) -> None:
        # Given a source larger than the bounds, so it is resized, and a failing OpenImageIO step.
        source = image_source("small_square", "png8")
        mocker.patch.object(oiio.ImageBufAlgo, step, return_value=self._failed_image())
        generator = self._generator(engine, source, tmp_path, "png", {"max_width": 16, "max_height": 16})

        # When the thumbnail is generated, then the failing step is named and nothing is published.
        with pytest.raises(OSError, match=f"Attempted to {message}"):
            await generator.attempt_generate_preview()

        exists = await anyio.Path(tmp_path / "preview.png").exists()
        assert not exists

    @pytest.mark.asyncio
    @pytest.mark.parametrize("step", ["crop", "cut"])
    async def test_failed_display_framing_keeps_previous_preview(
        self, engine: Engine, tmp_path: Path, image_source: Callable[[str, str], Path], mocker: MockerFixture, step: str
    ) -> None:
        # Given windowed input and an existing preview, with a failing framing operation.
        if step == "crop":
            source = image_source("window_overscan", "exr_half")
        else:
            source = image_source("window_nonzero_display", "exr_half")
        existing = tmp_path / "preview.png"
        existing.write_bytes(b"previous preview")
        mocker.patch.object(oiio.ImageBufAlgo, step, return_value=self._failed_image())
        generator = self._generator(engine, source, tmp_path, "png")

        # When framing fails, the previous preview survives and staging is removed.
        with pytest.raises(OSError, match="Attempted to frame"):
            await generator.attempt_generate_preview()

        surviving = existing.read_bytes()
        assert surviving == b"previous preview"
        staging = [path.name async for path in anyio.Path(tmp_path).iterdir() if path.name.startswith(".gtn-write")]
        assert staging == []
