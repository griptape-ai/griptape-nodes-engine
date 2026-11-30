"""Tests for the shared OpenImageIO preview pipeline."""

import logging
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

from griptape_nodes.common.macro_parser import ParsedMacro
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.artifact_events import (
    GeneratePreviewRequest,
    GeneratePreviewResultSuccess,
    RegisterArtifactProviderRequest,
    RegisterArtifactProviderResultSuccess,
)
from griptape_nodes.retained_mode.events.project_events import MacroPath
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
from griptape_nodes.retained_mode.managers.artifact_providers.image.openimageio_artifact_provider import (
    OpenImageIOArtifactProvider,
)
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.openimageio_rounded_preview_generator import (
    OpenImageIORoundedPreviewGenerator,
)
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.openimageio_thumbnail_generator import (
    OpenImageIOThumbnailGenerator as ThumbnailGenerator,
)
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.thumbnail_generator_base import (
    BaseThumbnailGenerator,
)
from tests.unit.retained_mode.managers.artifact_providers.image.preview_generators.image_fixtures.preview_generator import (
    make_openimageio_preview_generator,
)


class TestThumbnailGeneratorGeneration:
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
    async def test_invalid_image_raises(self, engine: Engine, tmp_path: Path) -> None:
        source = tmp_path / "invalid.png"
        source.write_bytes(b"\x89PNG\r\n\x1a\ninvalid image")
        generator = ThumbnailGenerator(str(source), "png", str(tmp_path), "preview.png", {}, engine=engine)

        with pytest.raises(OSError, match="Attempted to load image") as error:
            await generator.attempt_generate_preview()

        message = str(error.value)
        assert message.count("Attempted to") == 1
        assert message.count("Failed due to") == 1
        assert str(source) in message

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


class TestThumbnailGeneratorOpenImageIOFailures:
    @staticmethod
    def _failed_image() -> oiio.ImageBuf:
        """An image buffer that reports an error, as OpenImageIO does when an operation fails."""
        failed = oiio.ImageBuf("/nonexistent/failed.png")
        assert failed.has_error
        return failed

    @staticmethod
    def _generator(
        engine: Engine, source: Path, tmp_path: Path, preview_format: str, params: dict[str, int] | None = None
    ) -> BaseThumbnailGenerator:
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

    @pytest.mark.asyncio
    @pytest.mark.parametrize("step", ["premult", "unpremult"])
    async def test_failed_alpha_resize_keeps_previous_preview(
        self, engine: Engine, tmp_path: Path, image_source: Callable[[str, str], Path], mocker: MockerFixture, step: str
    ) -> None:
        source = image_source("alpha_edge_black", "png8")
        existing = tmp_path / "preview.png"
        existing.write_bytes(b"previous preview")
        mocker.patch.object(oiio.ImageBufAlgo, step, return_value=self._failed_image())
        generator = self._generator(engine, source, tmp_path, "png", {"max_width": 16, "max_height": 16})

        with pytest.raises(OSError, match="for its preview"):
            await generator.attempt_generate_preview()

        surviving = existing.read_bytes()
        assert surviving == b"previous preview"
        staging = [path.name async for path in anyio.Path(tmp_path).iterdir() if path.name.startswith(".gtn-write")]
        assert staging == []

    @pytest.mark.asyncio
    async def test_failed_encode_raises_and_keeps_previous_preview(
        self, engine: Engine, tmp_path: Path, image_source: Callable[[str, str], Path], mocker: MockerFixture
    ) -> None:
        # Given an existing preview and an encoder that fails.
        source = image_source("square", "png8")
        existing = tmp_path / "preview.png"
        existing.write_bytes(b"previous preview")
        mocker.patch.object(oiio.ImageBuf, "write", return_value=False)
        generator = self._generator(engine, source, tmp_path, "png")

        # When the thumbnail is generated, then the failure is explained and the old preview survives.
        with pytest.raises(OSError, match="Attempted to encode image"):
            await generator.attempt_generate_preview()

        surviving = existing.read_bytes()
        assert surviving == b"previous preview"
        staging = [path.name async for path in anyio.Path(tmp_path).iterdir() if path.name.startswith(".gtn-write")]
        assert staging == []


async def _render(engine: Engine, source: Path, tmp_path: Path, preview_format: str = "png") -> Path:
    generator = ThumbnailGenerator(
        str(source), preview_format, str(tmp_path), f"preview.{preview_format}", {}, engine=engine
    )
    return tmp_path / await generator.attempt_generate_preview()


class TestThumbnailGeneratorColourManagement:
    """Scene-referred sources are converted to sRGB before the 8-bit encode.

    Mid-grey 0.18 in scene-linear light is 118/255 in sRGB. Without a transform it is written as 46/255.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("image_id", "variant_id"), [("display_grey", "tiff"), ("display_grey", "png"), ("dpx_grey", "rec709")]
    )
    async def test_display_referred_sources_skip_the_conversion_step(  # noqa: PLR0913, PLR0917 - Fixtures and source axes.
        self,
        engine: Engine,
        tmp_path: Path,
        mocker: MockerFixture,
        image_id: str,
        variant_id: str,
        image_source: Callable[[str, str], Path],
    ) -> None:
        """Converting sRGB to sRGB changes nothing, so the work is not done."""
        source = image_source(image_id, variant_id)
        convert = mocker.spy(oiio.ImageBufAlgo, "colorconvert")

        await _render(engine, source, tmp_path)

        convert.assert_not_called()

    @pytest.mark.asyncio
    async def test_log_dpx_is_left_unchanged_and_the_reason_is_logged(
        self, engine: Engine, tmp_path: Path, caplog: pytest.LogCaptureFixture, image_source: Callable[[str, str], Path]
    ) -> None:
        """The built-in colour config has no Kodak log space, so the pixels are written as they are."""
        source = image_source("dpx_grey", "log")

        with caplog.at_level(logging.WARNING, logger="griptape_nodes"):
            await _render(engine, source, tmp_path)

        messages = [record.message for record in caplog.records if "colour space" in record.message]
        assert len(messages) == 1
        assert "KodakLog" in messages[0]
        assert source.name in messages[0]

    @pytest.mark.asyncio
    async def test_conversion_uses_the_built_in_config_not_the_environment_one(
        self, engine: Engine, tmp_path: Path, mocker: MockerFixture, image_source: Callable[[str, str], Path]
    ) -> None:
        """A studio `$OCIO` config without these space names must not break thumbnails."""
        source = image_source("scene_grey", "exr")
        convert = mocker.spy(oiio.ImageBufAlgo, "colorconvert")

        await _render(engine, source, tmp_path)

        convert.assert_called_once()
        assert convert.call_args.kwargs["colorconfig"] == "ocio://default"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("step", ["unpremult", "colorconvert"])
    async def test_failed_conversion_step_raises_and_writes_nothing(
        self, engine: Engine, tmp_path: Path, mocker: MockerFixture, step: str, image_source: Callable[[str, str], Path]
    ) -> None:
        source = image_source("scene_alpha", "exr")
        failed = oiio.ImageBuf("/nonexistent/failed.png")
        assert failed.has_error
        mocker.patch.object(oiio.ImageBufAlgo, step, return_value=failed)

        with pytest.raises(OSError, match="for its preview"):
            await _render(engine, source, tmp_path)

        exists = await anyio.Path(tmp_path / "preview.png").exists()
        assert not exists

    @pytest.mark.asyncio
    async def test_conversion_happens_after_resizing(
        self, engine: Engine, tmp_path: Path, mocker: MockerFixture, image_source: Callable[[str, str], Path]
    ) -> None:
        """Only thumbnail-sized pixels are converted."""
        source = image_source("large_scene", "exr")
        convert = mocker.spy(oiio.ImageBufAlgo, "colorconvert")
        generator = ThumbnailGenerator(
            str(source), "png", str(tmp_path), "preview.png", {"max_width": 16, "max_height": 16}, engine=engine
        )

        await generator.attempt_generate_preview()

        converted = convert.call_args.args[0].spec()
        assert (converted.width, converted.height) == (16, 16)


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", ["uint8", "uint16"])
@pytest.mark.parametrize("channels", ["RGBA", "YA"])
@pytest.mark.parametrize("output_format", ["png", "jpg", "webp"])
@pytest.mark.parametrize("size", [20, 64], ids=["resized", "unresized"])
async def test_associated_tiff_preview_has_straight_colour(  # noqa: PLR0913, PLR0917 - Independent input and output axes.
    engine: Engine, tmp_path: Path, depth: str, channels: str, output_format: str, size: int
) -> None:
    """Associated TIFF has the same straight brightness on both processing routes."""
    # Given a non-primary colour encoded with associated alpha.
    datatype = {"uint8": oiio.UINT8, "uint16": oiio.UINT16}[depth]
    spec = oiio.ImageSpec(40, 40, len(channels), datatype)
    spec.channelnames = list(channels)
    spec.alpha_channel = len(channels) - 1
    spec.attribute("oiio:ColorSpace", "sRGB")
    image = oiio.ImageBuf(spec)
    colour = (0.25, 0.125, 0.0625, 0.5)
    if channels == "YA":
        colour = (0.25, 0.5)
    filled = oiio.ImageBufAlgo.fill(image, colour)
    assert filled
    source = tmp_path / "associated.tiff"
    written = image.write(str(source), datatype, "tiff")
    assert written
    registration = engine.handle_request(RegisterArtifactProviderRequest(provider_class=OpenImageIOArtifactProvider))
    assert isinstance(registration, RegisterArtifactProviderResultSuccess)
    engine.config_manager.set_config_value("auto_inject_workflow_metadata", False)

    # When a real preview request runs with or without a reduction.
    result = await engine.ahandle_request(
        GeneratePreviewRequest(
            macro_path=MacroPath(ParsedMacro(str(source)), {}),
            artifact_provider_name="Image",
            format=output_format,
            preview_generator_parameters={"max_width": size, "max_height": size},
        )
    )

    # Then alpha is straightened before being retained or dropped.
    assert isinstance(result, GeneratePreviewResultSuccess)
    assert isinstance(result.paths_to_preview, str)
    config = oiio.ImageSpec()
    config.attribute("oiio:UnassociatedAlpha", 1)
    preview = oiio.ImageBuf(result.paths_to_preview, 0, 0, config)
    read = preview.read(force=True)
    assert read
    pixel = preview.getpixel(0, 0)
    expected = [0.5, 0.25, 0.125]
    if channels == "YA":
        expected = [0.5, 0.5, 0.5]
    if output_format == "png" and channels == "YA":
        expected = [0.5]
    if output_format != "jpg":
        expected.append(0.5)
    # One level for integer association/encoding; three levels for lossy output.
    tolerance = 1 / 255 + 1e-7
    if output_format != "png":
        tolerance = 3 / 255 + 1e-7
    assert pixel == pytest.approx(expected, abs=tolerance)
    assert preview.spec().width == min(size, 40)
    if output_format == "png" and depth == "uint16":
        assert preview.nativespec().format == oiio.UINT16


@pytest.mark.asyncio
@pytest.mark.parametrize("channels", ["RGBA", "YA"])
@pytest.mark.parametrize("depth", ["uint8", "uint16"])
@pytest.mark.parametrize("alpha", [3, 128], ids=["low-alpha", "half-alpha"])
async def test_resized_png_retains_straight_colour_at_low_alpha(
    engine: Engine, tmp_path: Path, channels: str, depth: str, alpha: int
) -> None:
    """Alpha arithmetic retains source colour until the final output quantisation."""
    # Given uniform straight colour whose associated values fall between integer samples.
    datatype = {"uint8": oiio.UINT8, "uint16": oiio.UINT16}[depth]
    spec = oiio.ImageSpec(40, 40, len(channels), datatype)
    spec.channelnames = list(channels)
    spec.alpha_channel = len(channels) - 1
    spec.attribute("oiio:UnassociatedAlpha", 1)
    image = oiio.ImageBuf(spec)
    colour = (200 / 255, 100 / 255, 50 / 255, alpha / 255)
    if channels == "YA":
        colour = (200 / 255, alpha / 255)
    filled = oiio.ImageBufAlgo.fill(image, colour)
    assert filled
    source = tmp_path / "straight.png"
    written = image.write(str(source), datatype, "png")
    assert written
    generator = ThumbnailGenerator(
        str(source), "png", str(tmp_path), "preview.png", {"max_width": 20, "max_height": 20}, engine=engine
    )

    # When the thumbnail resizes with associated colour then restores straight alpha.
    filename = await generator.attempt_generate_preview()
    config = oiio.ImageSpec()
    config.attribute("oiio:UnassociatedAlpha", 1)
    preview = oiio.ImageBuf(str(tmp_path / filename), 0, 0, config)
    read = preview.read(force=True)
    assert read
    pixel = preview.getpixel(0, 0)
    levels = 255
    if depth == "uint16":
        levels = 65535

    # Then colour and alpha retain their original samples within final encoding precision.
    assert pixel == pytest.approx(colour, abs=1 / levels + 1e-7)
    assert preview.nativespec().format == datatype


@pytest.fixture(
    params=[("tiff", "uint8", 4), ("tiff", "uint16", 4), ("tga", "uint8", 4), ("tiff", "uint8", 3), ("tga", "uint8", 3)]
)
def untagged_alpha_source(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    """Integer TIFF and TGA sources carry no colour-space tag when read by OIIO."""
    extension, depth, channel_count = request.param
    datatype = {"uint8": oiio.UINT8, "uint16": oiio.UINT16}[depth]
    spec = oiio.ImageSpec(40, 40, channel_count, datatype)
    if channel_count == 4:  # noqa: PLR2004 - RGBA layout.
        spec.alpha_channel = 3
        spec.attribute("oiio:UnassociatedAlpha", 1)
    image = oiio.ImageBuf(spec)
    colour = (100 / 255, 50 / 255, 25 / 255, 128 / 255)[:channel_count]
    filled = oiio.ImageBufAlgo.fill(image, colour)
    assert filled
    source = tmp_path / f"untagged.{extension}"
    written = image.write(str(source))
    assert written
    return source


@pytest.mark.asyncio
@pytest.mark.parametrize("output_format", ["png", "jpg", "webp"])
@pytest.mark.parametrize("size", [20, 64], ids=["resized", "unresized"])
async def test_untagged_integer_alpha_retains_display_colour(
    engine: Engine, tmp_path: Path, untagged_alpha_source: Path, output_format: str, size: int
) -> None:
    """Float alpha arithmetic preserves the integer source's display-referred intent."""
    # Given a real integer source whose decoder leaves colour intent untagged.
    generator = ThumbnailGenerator(
        str(untagged_alpha_source),
        output_format,
        str(tmp_path),
        f"preview.{output_format}",
        {"max_width": size, "max_height": size},
        engine=engine,
    )
    decoded = generator._read_image(untagged_alpha_source, max_source_pixels=1600)
    assert decoded.spec().get_string_attribute("oiio:ColorSpace", "") == ""
    source_depth = decoded.nativespec().format
    assert source_depth in (oiio.UINT8, oiio.UINT16)

    # When the image takes either the resized float-working-buffer path or the unchanged path.
    filename = await generator.attempt_generate_preview()
    config = oiio.ImageSpec()
    config.attribute("oiio:UnassociatedAlpha", 1)
    preview = oiio.ImageBuf(str(tmp_path / filename), 0, 0, config)
    read = preview.read(force=True)
    assert read
    pixel = preview.getpixel(0, 0)

    # Then the source brightness survives, within final encoding quantisation.
    expected = [100 / 255, 50 / 255, 25 / 255]
    if output_format != "jpg" and decoded.spec().alpha_channel >= 0:
        expected.append(128 / 255)
    tolerance = 3 / 255 + 1e-7
    if output_format == "png":
        levels = 255
        if source_depth == oiio.UINT16:
            levels = 65535
        tolerance = 1 / levels + 1e-7
        assert preview.nativespec().format == source_depth
    assert pixel == pytest.approx(expected, abs=tolerance)
    assert preview.spec().width == min(size, 40)


def test_failed_float_conversion_stops_alpha_resize(engine: Engine, tmp_path: Path, mocker: MockerFixture) -> None:
    """A failed working-format conversion surfaces before alpha arithmetic."""
    image = oiio.ImageBuf(oiio.ImageSpec(40, 40, 4, oiio.UINT8))
    image.specmod().alpha_channel = 3
    failed = oiio.ImageBuf("/nonexistent/failed.png")
    mocker.patch.object(oiio.ImageBuf, "copy", return_value=failed)
    premult = mocker.spy(oiio.ImageBufAlgo, "premult")
    generator = ThumbnailGenerator("source.png", "png", str(tmp_path), "preview.png", {}, engine=engine)

    with pytest.raises(OSError, match="prepare alpha precision"):
        generator._resize_image(image, 20, 20)

    premult.assert_not_called()


@pytest.mark.parametrize("alpha", [False, True])
def test_straight_and_rgb_inputs_skip_unpremultiplication(
    engine: Engine, tmp_path: Path, mocker: MockerFixture, *, alpha: bool
) -> None:
    """The shared boundary leaves RGB and already-straight colour untouched."""
    count = 3
    if alpha:
        count = 4
    spec = oiio.ImageSpec(4, 4, count, oiio.FLOAT)
    spec.attribute("oiio:UnassociatedAlpha", 1)
    image = oiio.ImageBuf(spec)
    unpremult = mocker.spy(oiio.ImageBufAlgo, "unpremult")
    generator = ThumbnailGenerator("source.tiff", "png", str(tmp_path), "preview.png", {}, engine=engine)

    result = generator._ensure_straight_alpha(image)

    assert result is image
    unpremult.assert_not_called()


@pytest.mark.asyncio
async def test_unresized_alpha_failure_cleans_temp_and_preserves_preview(
    engine: Engine, tmp_path: Path, mocker: MockerFixture
) -> None:
    """Straightening failure cleans the private encoding directory before publication."""
    source = tmp_path / "associated.tiff"
    spec = oiio.ImageSpec(8, 8, 4, oiio.UINT8)
    spec.alpha_channel = 3
    image = oiio.ImageBuf(spec)
    filled = oiio.ImageBufAlgo.fill(image, (0.25, 0.125, 0.0625, 0.5))
    assert filled
    written = image.write(str(source))
    assert written
    destination = tmp_path / "preview.webp"
    destination.write_bytes(b"previous")
    failed = oiio.ImageBuf("/nonexistent/failed.png")
    mocker.patch.object(oiio.ImageBufAlgo, "unpremult", return_value=failed)
    generator = ThumbnailGenerator(str(source), "webp", str(tmp_path), destination.name, {}, engine=engine)
    render = mocker.spy(generator, "_render_thumbnail")

    with pytest.raises(OSError, match="Attempted to unpremultiply"):
        await generator.attempt_generate_preview()

    surviving = destination.read_bytes()
    assert surviving == b"previous"
    scratch = render.call_args.args[1]
    exists = await anyio.Path(scratch.parent).exists()
    assert not exists


SETTING = "max_thumbnail_source_pixels"


def _source(path: Path) -> None:
    image = oiio.ImageBuf(oiio.ImageSpec(8, 4, 3, oiio.UINT8))
    filled = oiio.ImageBufAlgo.fill(image, (1, 0, 0))
    assert filled
    written = image.write(str(path))
    assert written


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [32, 33], ids=["at-limit", "higher-limit"])
async def test_source_at_or_below_limit_decodes(engine: Engine, tmp_path: Path, limit: int) -> None:
    """A small fixture exercises the boundary without large allocations."""
    source = tmp_path / "source.png"
    _source(source)
    engine.config_manager.set_config_value(SETTING, limit)
    generator = ThumbnailGenerator(str(source), "png", str(tmp_path), "preview.png", {}, engine=engine)

    filename = await generator.attempt_generate_preview()

    assert filename == "preview.png"
    assert (tmp_path / filename).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("generator_class", "render_method"),
    [
        pytest.param(ThumbnailGenerator, "_render_thumbnail", id="thumbnail"),
        pytest.param(OpenImageIORoundedPreviewGenerator, "_render_rounded_preview", id="rounded"),
    ],
)
async def test_oversized_source_is_refused_before_decode_and_cleans_temp(
    engine: Engine,
    tmp_path: Path,
    mocker: MockerFixture,
    generator_class: type[ThumbnailGenerator] | type[OpenImageIORoundedPreviewGenerator],
    render_method: str,
) -> None:
    """Header rejection prevents eager pixel reads, keeps the preview and removes scratch."""
    # Given a 32-pixel source and a smaller source budget.
    source = tmp_path / "source.png"
    _source(source)
    destination = tmp_path / "preview.png"
    destination.write_bytes(b"previous")
    engine.config_manager.set_config_value(SETTING, 31)
    eager_read = mocker.spy(oiio.ImageBuf, "read")
    generator = generator_class(str(source), "png", str(tmp_path), destination.name, {}, engine=engine)
    decode = mocker.spy(generator, "_read_image")
    render = mocker.spy(generator, render_method)

    # When the header exceeds the budget, no pixel decoding or rendering occurs.
    with pytest.raises(OSError, match=SETTING) as failure:
        await generator.attempt_generate_preview()

    eager_read.assert_not_called()
    render.assert_not_called()
    message = str(failure.value)
    assert str(source) in message
    assert "8 x 4" in message
    assert "32 pixels" in message
    assert "31" in message
    scratch_source = decode.call_args.args[0]
    exists = await anyio.Path(scratch_source.parent).exists()
    assert not exists
    surviving = destination.read_bytes()
    assert surviving == b"previous"


@pytest.mark.asyncio
async def test_budget_uses_data_window_not_display_window(engine: Engine, tmp_path: Path) -> None:
    """A large display frame does not inflate the stored-pixel decode count."""
    source = tmp_path / "offset.exr"
    spec = oiio.ImageSpec(8, 4, 3, oiio.HALF)
    spec.x, spec.y = 10, 20
    spec.full_width, spec.full_height = 100, 100
    image = oiio.ImageBuf(spec)
    filled = oiio.ImageBufAlgo.fill(image, (1, 0, 0))
    assert filled
    written = image.write(str(source))
    assert written
    engine.config_manager.set_config_value(SETTING, 32)
    generator = ThumbnailGenerator(str(source), "png", str(tmp_path), "preview.png", {}, engine=engine)

    filename = await generator.attempt_generate_preview()

    assert filename == "preview.png"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["encode", "read-back"])
@pytest.mark.parametrize("rounded", [False, True], ids=["thumbnail", "rounded"])
async def test_failed_temp_operation_cleans_private_directory(  # noqa: PLR0913, PLR0917 - Independent fixtures and failure stages.
    engine: Engine,
    tmp_path: Path,
    project_temp: Path,
    image_source: Callable[[str, str], Path],
    mocker: MockerFixture,
    failure_stage: str,
    *,
    rounded: bool,
) -> None:
    """Encoding and read-back failures remove only their private scratch directory."""
    source = image_source("small_square", "png8")
    destination = tmp_path / "preview.png"
    destination.write_bytes(b"previous")
    generator = make_openimageio_preview_generator(engine, source, destination, rounded=rounded)
    staged: list[Path] = []

    def render(_image: object, path: Path) -> None:
        staged.append(path)
        path.write_bytes(b"partial")
        if failure_stage == "encode":
            message = "Encoding failed"
            raise OSError(message)
        path.unlink()

    render_method = "_render_rounded_preview" if rounded else "_render_thumbnail"
    mocker.patch.object(generator, render_method, side_effect=render)

    with pytest.raises(OSError, match=r".+") as failure:
        await generator.attempt_generate_preview()

    if failure_stage == "encode":
        assert str(failure.value) == "Encoding failed"
    else:
        assert isinstance(failure.value, FileNotFoundError)
    assert len(staged) == 1
    assert not staged[0].parent.exists()
    remaining = [path async for path in anyio.Path(project_temp).iterdir()]
    assert remaining == []
    surviving = destination.read_bytes()
    assert surviving == b"previous"


@pytest.mark.asyncio
@pytest.mark.parametrize("rounded", [False, True], ids=["thumbnail", "rounded"])
async def test_decode_failure_cleans_temp_and_preserves_original_context(
    engine: Engine, tmp_path: Path, project_temp: Path, mocker: MockerFixture, *, rounded: bool
) -> None:
    """Decoder ValueError stays a decoder error and private source storage is removed."""
    source = tmp_path / "source.png"
    source.write_bytes(b"invalid image")
    destination = tmp_path / "preview.png"
    destination.write_bytes(b"previous")
    generator = make_openimageio_preview_generator(engine, source, destination, rounded=rounded)
    decoded_paths: list[Path] = []

    def fail_decode(path: Path, *, max_source_pixels: int) -> None:  # noqa: ARG001 - Decoder signature.
        decoded_paths.append(path)
        message = "Unsupported pixel layout"
        raise ValueError(message)

    mocker.patch.object(generator, "_read_image", side_effect=fail_decode)
    with pytest.raises(ValueError, match="Unsupported pixel layout"):
        await generator.attempt_generate_preview()

    assert len(decoded_paths) == 1
    assert decoded_paths[0] != source
    assert not decoded_paths[0].parent.exists()
    remaining = [path async for path in anyio.Path(project_temp).iterdir()]
    assert remaining == []
    surviving = destination.read_bytes()
    assert surviving == b"previous"
