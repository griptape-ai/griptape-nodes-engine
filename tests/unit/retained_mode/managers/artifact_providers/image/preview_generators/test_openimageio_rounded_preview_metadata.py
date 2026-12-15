"""Metadata written by the OpenImageIO rounded preview generator."""

from base64 import b64decode
from io import BytesIO
from pathlib import Path
from struct import pack

import pytest
from PIL import Image, ImageCms, PngImagePlugin, features
from PIL.ExifTags import IFD, Base
from pytest_mock import MockerFixture

from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.artifact_events import (
    RegisterArtifactProviderRequest,
    RegisterArtifactProviderResultSuccess,
)
from griptape_nodes.retained_mode.managers.artifact_providers.image.image_artifact_provider import ImageArtifactProvider

try:
    import OpenImageIO as oiio
except ModuleNotFoundError as error:
    if error.name != "OpenImageIO":
        raise
    pytest.skip("OpenImageIO renderer tests require the optional dependency", allow_module_level=True)

from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.openimageio_rounded_preview_generator import (
    OpenImageIORoundedPreviewGenerator,
)
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.openimageio_thumbnail_generator import (
    OpenImageIOThumbnailGenerator,
)


@pytest.mark.asyncio
async def test_rounded_preview_skips_source_text_reader(
    engine: Engine, tmp_path: Path, image_with_metadata: Path, mocker: MockerFixture
) -> None:
    """Rounded PNG ignores the thumbnail source text setting."""
    engine.config_manager.set_config_value("preserve_source_metadata_in_thumbnails", True)
    read_text = mocker.patch(
        "griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators._openimageio_preview.read_png_text"
    )
    generator = OpenImageIORoundedPreviewGenerator(
        str(image_with_metadata), "png", str(tmp_path), "rounded.png", {}, engine=engine
    )

    filename = await generator.attempt_generate_preview()

    read_text.assert_not_called()
    with Image.open(tmp_path / filename) as preview:
        assert "gtn_workflow_name" not in preview.info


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
    if preview_format == "png":
        assert info["icc_profile"] == icc_profile
    else:
        assert "icc_profile" not in info


# Synthetic Little CMS profiles: D65 white point, gamma 2.2. The RGB profile
# uses Adobe RGB primaries. Generated with cmsCreateRGBProfile and cmsCreateGrayProfile.
_WIDE_RGB_PROFILE = b64decode(
    "AAACOGxjbXMEQAAAbW50clJHQiBYWVogB+oADAADAAkANwAqYWNzcEFQUEwAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAPbWAAEAAAAA0y1sY21zAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAALZGVzYwAAAQgAAAA0Y3BydAAAATwAAABMd3RwdAAAAYgAAAAUY2hhZAAAAZwAAAAs"
    "clhZWgAAAcgAAAAUYlhZWgAAAdwAAAAUZ1hZWgAAAfAAAAAUclRSQwAAAgQAAAAQZ1RSQwAAAgQAAAAQ"
    "YlRSQwAAAgQAAAAQY2hybQAAAhQAAAAkbWx1YwAAAAAAAAABAAAADGVuVVMAAAAYAAAAHABSAEcAQgAg"
    "AGIAdQBpAGwAdAAtAGkAbm1sdWMAAAAAAAAAAQAAAAxlblVTAAAAMAAAABwATgBvACAAYwBvAHAAeQBy"
    "AGkAZwBoAHQALAAgAHUAcwBlACAAZgByAGUAZQBsAHlYWVogAAAAAAAA9tYAAQAAAADTLXNmMzIAAAAA"
    "AAEMQgAABd7///MlAAAHkwAA/ZD///uh///9ogAAA9wAAMBuWFlaIAAAAAAAAJwYAABPpQAABPxYWVog"
    "AAAAAAAAJjEAABAvAAC+m1hZWiAAAAAAAAA0jQAAoCwAAA+VcGFyYQAAAAAAAAAAAAIzM2Nocm0AAAAA"
    "AAMAAAAAo9cAAFR7AAA1wwAAtcMAACZmAAAPXA=="
)
_GRAY_PROFILE = b64decode(
    "AAABXGxjbXMEQAAAbW50ckdSQVlYWVogB+oADAADAAkANwAqYWNzcEFQUEwAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAPbWAAEAAAAA0y1sY21zAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAEZGVzYwAAALQAAAA2Y3BydAAAAOwAAABMd3RwdAAAATgAAAAUa1RSQwAAAUwAAAAQ"
    "bWx1YwAAAAAAAAABAAAADGVuVVMAAAAaAAAAHABnAHIAYQB5ACAAYgB1AGkAbAB0AC0AaQBuAABtbHVj"
    "AAAAAAAAAAEAAAAMZW5VUwAAADAAAAAcAE4AbwAgAGMAbwBwAHkAcgBpAGcAaAB0ACwAIAB1AHMAZQAg"
    "AGYAcgBlAGUAbAB5WFlaIAAAAAAAAPNRAAEAAAABFsxwYXJhAAAAAAAAAAAAAjMz"
)


@pytest.fixture
def wide_gamut_png(tmp_path: Path) -> Path:
    """Write Adobe RGB pixels with both an ICC profile and a PNG gamma chunk."""
    source = tmp_path / "profile.png"
    metadata = PngImagePlugin.PngInfo()
    metadata.add(b"gAMA", pack(">I", 45455))
    with Image.new("RGBA", (32, 32), (100, 153, 210, 128)) as image:
        image.save(source, pnginfo=metadata, icc_profile=_WIDE_RGB_PROFILE)
    with Image.open(source) as stored:
        assert stored.info["icc_profile"] == _WIDE_RGB_PROFILE
        assert stored.info["gamma"] == pytest.approx(0.45455)
    return source


@pytest.mark.asyncio
@pytest.mark.parametrize("preview_format", ["png", "jpg", "webp"])
@pytest.mark.parametrize("generator_class", [OpenImageIORoundedPreviewGenerator, OpenImageIOThumbnailGenerator])
async def test_preview_respects_embedded_profile(
    engine: Engine,
    wide_gamut_png: Path,
    preview_format: str,
    generator_class: type[OpenImageIORoundedPreviewGenerator | OpenImageIOThumbnailGenerator],
    mocker: MockerFixture,
) -> None:
    """Retain the PNG profile or bake its colour into sRGB for lossy output."""
    registration = engine.handle_request(RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider))
    assert isinstance(registration, RegisterArtifactProviderResultSuccess)
    engine.config_manager.set_config_value("auto_inject_workflow_metadata", True)
    mocker.patch(
        "griptape_nodes.retained_mode.managers.artifact_providers.image.base_image_artifact_provider.acollect_workflow_metadata",
        return_value={"gtn_saved_at": "current_time"},
    )
    generator = generator_class(
        str(wide_gamut_png), preview_format, str(wide_gamut_png.parent), f"preview.{preview_format}", {}, engine=engine
    )
    filename = await generator.attempt_generate_preview()
    with Image.open(wide_gamut_png.parent / filename) as preview:
        pixel = preview.getpixel((16, 16))
        info = preview.info
    if preview_format == "png":
        assert info["icc_profile"] == _WIDE_RGB_PROFILE
        assert {"gamma", "srgb", "chromaticity"}.isdisjoint(info)
        assert info["gtn_saved_at"] == "current_time"
        assert pixel == (100, 153, 210, 128)
        return

    with Image.open(wide_gamut_png) as stored, stored.convert("RGB") as rgb:
        converted = ImageCms.profileToProfile(
            rgb, BytesIO(_WIDE_RGB_PROFILE), ImageCms.createProfile("sRGB"), outputMode="RGB"
        )
    assert converted is not None
    with converted:
        reference = converted.getpixel((16, 16))
    assert isinstance(reference, tuple)
    assert "icc_profile" not in info
    if preview_format == "jpg" and generator_class is OpenImageIORoundedPreviewGenerator:
        expected = tuple(round(value * 128 / 255 + 127) for value in reference)
    elif preview_format == "jpg":
        expected = reference
    else:
        expected = (*reference, 128)
    assert pixel == pytest.approx(expected, abs=4)


@pytest.mark.asyncio
@pytest.mark.parametrize("generator_class", [OpenImageIORoundedPreviewGenerator, OpenImageIOThumbnailGenerator])
async def test_profiled_grayscale_png_preserves_sixteen_bit_samples(
    engine: Engine,
    tmp_path: Path,
    generator_class: type[OpenImageIORoundedPreviewGenerator | OpenImageIOThumbnailGenerator],
) -> None:
    """Keep grayscale samples and transparency at their original precision."""
    source = tmp_path / "gray.png"
    sample = (12345 / 65535, 23456 / 65535)
    spec = oiio.ImageSpec(32, 32, 2, oiio.UINT16)
    spec.channelnames = ["Y", "A"]
    spec.alpha_channel = 1
    spec.attribute("oiio:UnassociatedAlpha", 1)
    spec.attribute("ICCProfile", oiio.TypeDesc(f"uint8[{len(_GRAY_PROFILE)}]"), _GRAY_PROFILE)
    image = oiio.ImageBuf(spec)
    filled = oiio.ImageBufAlgo.fill(image, sample)
    assert filled
    written = image.write(str(source))
    assert written
    generator = generator_class(str(source), "png", str(tmp_path), "preview.png", {}, engine=engine)

    filename = await generator.attempt_generate_preview()

    path = tmp_path / filename
    with Image.open(path) as stored:
        assert stored.info["icc_profile"] == _GRAY_PROFILE
    config = oiio.ImageSpec()
    config.attribute("oiio:UnassociatedAlpha", 1)
    preview = oiio.ImageBuf(str(path), 0, 0, config)
    assert preview.spec().format == oiio.UINT16
    assert preview.spec().channelnames == ("Y", "A")
    assert preview.getpixel(16, 16) == pytest.approx(sample, abs=1e-7)


@pytest.mark.asyncio
@pytest.mark.parametrize("generator_class", [OpenImageIORoundedPreviewGenerator, OpenImageIOThumbnailGenerator])
async def test_preview_warns_and_ignores_invalid_icc(
    engine: Engine,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    generator_class: type[OpenImageIORoundedPreviewGenerator | OpenImageIOThumbnailGenerator],
) -> None:
    """Render with default colour handling when the ICC transform is invalid."""
    source = tmp_path / "bad-profile.tiff"
    invalid_profile = _WIDE_RGB_PROFILE[:128] + bytes(len(_WIDE_RGB_PROFILE) - 128)
    # Preserve the RGB marker while removing the transform tags.
    with Image.new("RGB", (32, 32), (100, 153, 210)) as image:
        image.save(source, icc_profile=invalid_profile)
    generator = generator_class(str(source), "png", str(tmp_path), "preview.png", {}, engine=engine)

    filename = await generator.attempt_generate_preview()

    expected = (100, 153, 210)
    if generator_class is OpenImageIORoundedPreviewGenerator:
        expected = (*expected, 255)
    with Image.open(tmp_path / filename) as preview:
        assert "icc_profile" not in preview.info
        pixel = preview.getpixel((16, 16))
    assert pixel == expected
    assert "ICC profile" in caplog.text


@pytest.mark.asyncio
async def test_rounded_preview_falls_back_when_icc_transform_returns_no_pixels(
    engine: Engine, wide_gamut_png: Path, caplog: pytest.LogCaptureFixture, mocker: MockerFixture
) -> None:
    """Publish fallback colour and preserve opacity when the ICC transform yields no image."""
    apply_transform = mocker.patch.object(ImageCms, "applyTransform", return_value=None)
    generator = OpenImageIORoundedPreviewGenerator(
        str(wide_gamut_png), "webp", str(wide_gamut_png.parent), "preview.webp", {}, engine=engine
    )

    filename = await generator.attempt_generate_preview()

    apply_transform.assert_called_once()
    with Image.open(wide_gamut_png.parent / filename) as preview:
        pixel = preview.getpixel((16, 16))
        assert "icc_profile" not in preview.info
    assert isinstance(pixel, tuple)
    assert pixel[:3] == pytest.approx((100, 153, 210), abs=4)
    assert pixel[3:] == (128,)
    assert (
        f"Could not use the ICC profile for preview of '{wide_gamut_png}': "
        "the colour profile transform returned no pixels" in caplog.messages
    )


@pytest.mark.asyncio
async def test_rounded_preview_falls_back_without_littlecms(
    engine: Engine, tmp_path: Path, caplog: pytest.LogCaptureFixture, mocker: MockerFixture
) -> None:
    """Publish the fallback colour when LittleCMS is unavailable."""
    source = tmp_path / "profiled.tiff"
    with Image.new("RGB", (32, 32), (100, 153, 210)) as image:
        image.save(source, icc_profile=_WIDE_RGB_PROFILE)
    mocker.patch.object(features, "check_module", return_value=False)
    generator = OpenImageIORoundedPreviewGenerator(str(source), "png", str(tmp_path), "preview.png", {}, engine=engine)

    filename = await generator.attempt_generate_preview()

    with Image.open(tmp_path / filename) as preview:
        pixel = preview.getpixel((16, 16))
        assert "icc_profile" not in preview.info
    assert pixel == (100, 153, 210, 255)
    assert (
        f"Could not use the ICC profile for preview of '{source}': the colour profile converter is unavailable"
        in caplog.messages
    )


@pytest.mark.asyncio
async def test_rounded_preview_falls_back_for_mismatched_icc_colour_model(
    engine: Engine, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Publish default RGB colour when the source profile describes grayscale."""
    source = tmp_path / "mismatched-profile.tiff"
    with Image.new("RGB", (32, 32), (100, 153, 210)) as image:
        image.save(source, icc_profile=_GRAY_PROFILE)
    generator = OpenImageIORoundedPreviewGenerator(str(source), "png", str(tmp_path), "preview.png", {}, engine=engine)

    filename = await generator.attempt_generate_preview()

    with Image.open(tmp_path / filename) as preview:
        pixel = preview.getpixel((16, 16))
        assert "icc_profile" not in preview.info
    assert pixel == (100, 153, 210, 255)
    assert (
        f"Could not use the ICC profile for preview of '{source}': "
        "the profile's colour model does not match the decoded channels" in caplog.messages
    )
