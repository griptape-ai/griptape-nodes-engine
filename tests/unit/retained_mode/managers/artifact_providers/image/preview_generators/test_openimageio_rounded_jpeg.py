"""Rounded JPEG compositing with non-finite source samples."""

from math import isfinite
from pathlib import Path

import pytest
from PIL import Image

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
