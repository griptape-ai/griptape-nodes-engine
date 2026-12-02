"""Metadata written by the OpenImageIO rounded preview generator."""

from pathlib import Path

import pytest
from PIL import Image
from PIL.ExifTags import IFD, Base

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
@pytest.mark.parametrize("preview_format", ["png", "jpg", "webp"])
async def test_rounded_preview_filters_source_metadata(
    engine: Engine, tmp_path: Path, image_with_metadata: Path, icc_profile: bytes, preview_format: str
) -> None:
    """Allow a compatible PNG profile and drop source EXIF, text, XMP and resolution."""
    # Given source metadata and the standard-thumbnail text setting enabled.
    engine.config_manager.set_config_value("auto_inject_workflow_metadata", False)
    engine.config_manager.set_config_value("preserve_source_metadata_in_thumbnails", True)
    generator = OpenImageIORoundedPreviewGenerator(
        str(image_with_metadata),
        preview_format,
        str(tmp_path),
        f"preview.{preview_format}",
        {"max_width": 40, "max_height": 40},
        engine=engine,
    )

    # When the rounded generator publishes the preview.
    filename = await generator.attempt_generate_preview()

    # Then orientation is baked in and the only inherited metadata is the optional PNG profile.
    with Image.open(tmp_path / filename) as image:
        size = image.size
        info = image.info
        exif = image.getexif()
        exif_tags = set(exif)
        exif_fields = exif.get_ifd(IFD.Exif)
    assert size == (27, 40)
    # The JPEG writer generates its own EXIF colour-space fields and default JFIF density.
    assert exif_tags <= {Base.ExifOffset}
    assert exif_fields.keys() <= {Base.ExifVersion, Base.ComponentsConfiguration, Base.FlashPixVersion, Base.ColorSpace}
    assert info.get("dpi") in (None, (72, 72))
    source_fields = {"Title", "Description", "Author", "gtn_workflow_name", "xmp", "XML:com.adobe.xmp", "comment"}
    assert source_fields.isdisjoint(info)
    assert not any(isinstance(key, str) and key.startswith(("GPS:", "ICCProfile:")) for key in info)
    # The shared PNG source has a gamma tag that triggers colour conversion.
    if preview_format == "png" and image_with_metadata.suffix != ".png":
        assert info["icc_profile"] == icc_profile
    else:
        assert "icc_profile" not in info


@pytest.mark.asyncio
async def test_rounded_png_drops_source_profile_after_colour_conversion(
    engine: Engine, tmp_path: Path, icc_profile: bytes
) -> None:
    """A rounded PNG must not attach the input profile to converted pixels."""
    # Given a profiled source whose linear colour tag triggers conversion.
    engine.config_manager.set_config_value("auto_inject_workflow_metadata", False)
    source = tmp_path / "linear.png"
    spec = oiio.ImageSpec(16, 16, 3, oiio.FLOAT)
    spec.attribute("oiio:ColorSpace", "lin_rec709_scene")
    spec.attribute("ICCProfile", oiio.TypeDesc(f"uint8[{len(icc_profile)}]"), icc_profile)
    image = oiio.ImageBuf(spec)
    filled = oiio.ImageBufAlgo.fill(image, (0.25, 0.25, 0.25))
    assert filled
    written = image.write(str(source), oiio.UINT16)
    assert written
    with Image.open(source) as stored:
        assert stored.info["icc_profile"] == icc_profile
    generator = OpenImageIORoundedPreviewGenerator(str(source), "png", str(tmp_path), "preview.png", {}, engine=engine)

    # When the rounded generator converts and publishes the image.
    filename = await generator.attempt_generate_preview()

    # Then the output contains sRGB samples and no inherited ICC profile.
    path = tmp_path / filename
    preview = oiio.ImageBuf(str(path))
    pixel = preview.getpixel(8, 8)
    assert pixel == pytest.approx((0.5371, 0.5371, 0.5371, 1), abs=2e-5)
    with Image.open(path) as stored:
        assert "icc_profile" not in stored.info
