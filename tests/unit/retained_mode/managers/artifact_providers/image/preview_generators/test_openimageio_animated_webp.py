"""First-frame decoding for animated WebP previews."""

from pathlib import Path

import pytest
from PIL import Image, ImageCms, WebPImagePlugin, features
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
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.openimageio_thumbnail_generator import (
    OpenImageIOThumbnailGenerator,
)

_CANVAS = (128, 64)
_PATCH_SIZE = (32, 32)
_SAMPLE = (50, 100, 150, 127)


@pytest.fixture
def webp_frames(tmp_path: Path) -> Path:
    """Write matching static and animated WebP sources."""
    if not features.check("webp"):
        pytest.skip("WebP tests require Pillow's WebP codec")
    frame_box = (32, 16, 64, 48)
    animated = tmp_path / "animated.webp"
    with Image.new("RGBA", _CANVAS) as first, Image.new("RGBA", _CANVAS, (10, 40, 80, 255)) as second:
        first.paste(_SAMPLE, frame_box)
        first.save(animated, save_all=True, append_images=[second], duration=100, lossless=True, kmin=3, kmax=5)
        first.save(tmp_path / "static.webp", lossless=True)

    # Verify that the encoder wrote a partial first frame rather than a full canvas.
    content = animated.read_bytes()
    frame_header = content.index(b"ANMF") + 8
    x = int.from_bytes(content[frame_header : frame_header + 3], "little") * 2
    y = int.from_bytes(content[frame_header + 3 : frame_header + 6], "little") * 2
    width = int.from_bytes(content[frame_header + 6 : frame_header + 9], "little") + 1
    height = int.from_bytes(content[frame_header + 9 : frame_header + 12], "little") + 1
    assert (x, y, x + width, y + height) == frame_box
    return animated


@pytest.mark.asyncio
@pytest.mark.parametrize("generator_class", [OpenImageIOThumbnailGenerator, OpenImageIORoundedPreviewGenerator])
async def test_webp_preview_renders_only_the_first_frame(
    engine: Engine,
    webp_frames: Path,
    mocker: MockerFixture,
    generator_class: type[OpenImageIOThumbnailGenerator] | type[OpenImageIORoundedPreviewGenerator],
) -> None:
    """Keep first-frame opacity and leave all pixels outside its rectangle clear."""
    # The decoder contract matters even on runs where the old canvas happens to contain zeros.
    read_calls = []
    original_read = oiio.ImageBuf.read

    def track_read(buffer: oiio.ImageBuf, *, force: bool) -> bool:
        read_calls.append(buffer)
        return original_read(buffer, force=force)

    mocker.patch.object(oiio.ImageBuf, "read", track_read)
    for name in ("static", "animated", "animated"):
        read_calls.clear()
        source = webp_frames.with_stem(name)
        generator = generator_class(
            str(source), "png", str(source.parent), "preview.png", {"corner_radius_percent": 0}, engine=engine
        )
        filename = await generator.attempt_generate_preview()
        with Image.open(source.parent / filename) as preview:
            size = preview.size
            sample = preview.getpixel((40, 30))
            alpha = preview.getchannel("A").histogram()
        assert size == _CANVAS
        assert sample == _SAMPLE
        assert alpha[0] == _CANVAS[0] * _CANVAS[1] - _PATCH_SIZE[0] * _PATCH_SIZE[1]
        assert bool(read_calls) == (name == "static")


@pytest.mark.asyncio
async def test_animated_webp_budget_checks_canvas_before_opening_decoder(
    engine: Engine, webp_frames: Path, mocker: MockerFixture
) -> None:
    """Apply the engine limit to the full canvas before Pillow opens it."""
    destination = webp_frames.parent / "preview.png"
    destination.write_bytes(b"previous")
    engine.config_manager.set_config_value("max_thumbnail_source_pixels", _CANVAS[0] * _CANVAS[1] - 1)
    generator = OpenImageIOThumbnailGenerator(
        str(webp_frames), "png", str(destination.parent), destination.name, {}, engine=engine
    )
    open_with_pillow = mocker.spy(Image, "open")

    with pytest.raises(OSError, match="max_thumbnail_source_pixels"):
        await generator.attempt_generate_preview()

    open_with_pillow.assert_not_called()
    surviving = destination.read_bytes()
    assert surviving == b"previous"


@pytest.fixture
def truncated_webp(webp_frames: Path) -> Path:
    """Truncate the first animation frame after the canvas header."""
    source = webp_frames.with_stem("truncated")
    content = webp_frames.read_bytes()
    source.write_bytes(content[: content.index(b"ANMF") + 16])
    return source


@pytest.mark.asyncio
async def test_truncated_animated_webp_preserves_existing_preview(engine: Engine, truncated_webp: Path) -> None:
    """Keep the previous preview when the source cannot be decoded."""
    destination = truncated_webp.parent / "preview.png"
    destination.write_bytes(b"previous")
    generator = OpenImageIOThumbnailGenerator(
        str(truncated_webp), "png", str(destination.parent), destination.name, {}, engine=engine
    )

    with pytest.raises(OSError, match="Attempted to load image"):
        await generator.attempt_generate_preview()

    surviving = destination.read_bytes()
    assert surviving == b"previous"


@pytest.fixture
def invalid_canvas_webp(webp_frames: Path) -> Path:
    """Keep the animation flag while truncating the VP8X chunk."""
    source = webp_frames.with_stem("invalid-canvas")
    header = webp_frames.read_bytes()[:24]
    source.write_bytes(header)
    return source


@pytest.mark.asyncio
async def test_invalid_animated_webp_canvas_is_rejected_before_decoding(
    engine: Engine, invalid_canvas_webp: Path, mocker: MockerFixture
) -> None:
    """A malformed animated canvas never reaches the Pillow decoder."""
    destination = invalid_canvas_webp.parent / "preview.png"
    destination.write_bytes(b"previous")
    generator = OpenImageIOThumbnailGenerator(
        str(invalid_canvas_webp), "png", str(destination.parent), destination.name, {}, engine=engine
    )
    open_with_pillow = mocker.spy(Image, "open")

    with pytest.raises(OSError, match="invalid WebP canvas header"):
        await generator.attempt_generate_preview()

    open_with_pillow.assert_not_called()
    surviving = destination.read_bytes()
    assert surviving == b"previous"


@pytest.mark.asyncio
async def test_animated_webp_rejects_inconsistent_decoder_canvas(
    engine: Engine, webp_frames: Path, mocker: MockerFixture
) -> None:
    """Reject a decoded frame whose size disagrees with the stored canvas."""
    destination = webp_frames.parent / "preview.png"
    destination.write_bytes(b"previous")
    generator = OpenImageIOThumbnailGenerator(
        str(webp_frames), "png", str(destination.parent), destination.name, {}, engine=engine
    )
    with Image.new("RGBA", _PATCH_SIZE) as frame:
        mocker.patch.object(Image, "open", return_value=frame)

        with pytest.raises(OSError, match="inconsistent WebP canvas dimensions"):
            await generator.attempt_generate_preview()

    surviving = destination.read_bytes()
    assert surviving == b"previous"


@pytest.mark.asyncio
async def test_animated_webp_frame_read_error_preserves_existing_preview(
    engine: Engine, webp_frames: Path, mocker: MockerFixture
) -> None:
    """Report a first-frame read failure after Pillow opens the source."""
    destination = webp_frames.parent / "preview.png"
    destination.write_bytes(b"previous")
    generator = OpenImageIOThumbnailGenerator(
        str(webp_frames), "png", str(destination.parent), destination.name, {}, engine=engine
    )
    error = EOFError("first frame could not be read")
    read_pixels = mocker.patch.object(WebPImagePlugin.WebPImageFile, "tobytes", side_effect=error)

    with pytest.raises(OSError, match="first frame could not be read") as raised:
        await generator.attempt_generate_preview()

    read_pixels.assert_called_once()
    assert raised.value.__cause__ is error
    surviving = destination.read_bytes()
    assert surviving == b"previous"


@pytest.mark.asyncio
async def test_animated_webp_png_preview_preserves_embedded_profile(engine: Engine, tmp_path: Path) -> None:
    """Carry a compatible ICC profile and the first frame's pixels into PNG."""
    if not features.check("webp") or not features.check_module("littlecms2"):
        pytest.skip("Profiled WebP tests require Pillow's WebP codec and LittleCMS")
    source = tmp_path / "profiled.webp"
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    with Image.new("RGBA", _CANVAS, _SAMPLE) as first, Image.new("RGB", _CANVAS, "red") as second:
        first.save(source, save_all=True, append_images=[second], lossless=True, icc_profile=profile)
    with Image.open(source) as stored:
        assert isinstance(stored, WebPImagePlugin.WebPImageFile)
        assert stored.is_animated
        assert stored.info["icc_profile"] == profile
    generator = OpenImageIORoundedPreviewGenerator(
        str(source), "png", str(tmp_path), "preview.png", {"corner_radius_percent": 0}, engine=engine
    )

    filename = await generator.attempt_generate_preview()

    with Image.open(tmp_path / filename) as preview:
        sample = preview.getpixel((40, 30))
        assert preview.info["icc_profile"] == profile
    assert sample == _SAMPLE
