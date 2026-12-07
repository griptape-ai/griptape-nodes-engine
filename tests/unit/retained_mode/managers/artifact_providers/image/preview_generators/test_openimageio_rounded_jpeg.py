"""Rounded JPEG compositing with non-finite source samples."""

from math import isfinite
from pathlib import Path

import pytest
from PIL import Image
from pytest_mock import MockerFixture

from griptape_nodes.retained_mode.engine import Engine

try:
    import OpenImageIO as oiio
except ModuleNotFoundError as error:
    if error.name != "OpenImageIO":
        raise
    pytest.skip("OpenImageIO renderer tests require the optional dependency", allow_module_level=True)

from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.openimageio_rounded_preview_generator import (
    OpenImageIORoundedPreviewGenerator,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), float("-inf")], ids=["nan", "inf", "negative-inf"])
@pytest.mark.parametrize("channel", ["colour", "opacity"])
async def test_non_finite_exr_samples_leave_white_jpeg_matte(
    engine: Engine, tmp_path: Path, invalid: float, channel: str
) -> None:
    """Invisible colour and invalid opacity both leave the white matte visible."""
    # Given a float EXR with a non-finite sample and no valid coverage.
    source = tmp_path / "non-finite.exr"
    spec = oiio.ImageSpec(32, 32, 4, oiio.FLOAT)
    spec.attribute("oiio:ColorSpace", "lin_rec709_scene")
    image = oiio.ImageBuf(spec)
    sample = (invalid, 0.0, 0.0, 0.0)
    if channel == "opacity":
        sample = (0.0, 0.0, 0.0, invalid)
    filled = oiio.ImageBufAlgo.fill(image, sample)
    assert filled
    written = image.write(str(source))
    assert written
    stored = oiio.ImageBuf(str(source))
    pixel = stored.getpixel(16, 16)
    assert [isfinite(value) for value in pixel] == [isfinite(value) for value in sample]
    generator = OpenImageIORoundedPreviewGenerator(
        str(source), "jpg", str(tmp_path), "preview.jpg", {"corner_radius_percent": 0}, engine=engine
    )

    # When the rounded generator publishes a JPEG.
    filename = await generator.attempt_generate_preview()

    # Then the JPEG has a white matte, within encoder quantisation.
    with Image.open(tmp_path / filename) as preview:
        centre = preview.getpixel((16, 16))
    assert centre == pytest.approx((255, 255, 255), abs=2)


def test_non_finite_transparent_colour_leaves_white_matte_before_encoding(engine: Engine, tmp_path: Path) -> None:
    """Prevent late non-finite samples from contributing to the matte."""
    generator = OpenImageIORoundedPreviewGenerator("source.exr", "jpg", str(tmp_path), "preview.jpg", {}, engine=engine)
    image = oiio.ImageBuf(oiio.ImageSpec(1, 1, 4, oiio.FLOAT))
    image.specmod().attribute("oiio:UnassociatedAlpha", 1)
    filled = oiio.ImageBufAlgo.fill(image, (float("inf"), float("nan"), 0.0, 0.0))
    assert filled

    blended = generator._composite_onto_white(image)

    assert blended.getpixel(0, 0) == (1.0, 1.0, 1.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "message"),
    [
        pytest.param("zero", "round the corners", id="corner-mask"),
        pytest.param("clamp", "limit opacity", id="opacity-clamp"),
        pytest.param("fill", "create a white background", id="white-fill"),
        pytest.param("fixNonFinite", "remove invalid samples", id="sample-cleanup"),
    ],
)
async def test_rounded_render_failure_cleans_scratch_and_preserves_preview(
    engine: Engine, tmp_path: Path, mocker: MockerFixture, operation: str, message: str
) -> None:
    """Report the failing OpenImageIO step before it can replace a preview."""
    # Given a floating-point source and an existing preview.
    source = tmp_path / "source.exr"
    image = oiio.ImageBuf(oiio.ImageSpec(32, 32, 3, oiio.FLOAT))
    filled = oiio.ImageBufAlgo.fill(image, (0.25, 0.5, 0.75))
    assert filled
    written = image.write(str(source))
    assert written
    destination = tmp_path / "preview.jpg"
    destination.write_bytes(b"previous")
    generator = OpenImageIORoundedPreviewGenerator(
        str(source), "jpg", str(tmp_path), destination.name, {"corner_radius_percent": 10}, engine=engine
    )
    render = mocker.spy(generator, "_render_rounded_preview")
    failed_operation = mocker.patch.object(oiio.ImageBufAlgo, operation, return_value=False)

    # When the renderer encounters the failing operation.
    with pytest.raises(OSError, match=message) as failure:
        await generator.attempt_generate_preview()

    # Then private scratch storage is removed and the old preview survives.
    failed_operation.assert_called_once()
    assert str(source) in str(failure.value)
    scratch = render.call_args.args[1]
    assert not scratch.parent.exists()
    surviving = destination.read_bytes()
    assert surviving == b"previous"
