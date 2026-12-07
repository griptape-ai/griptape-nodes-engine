"""Exercise OpenImageIO preview requests with sources that need special handling."""

import json
from pathlib import Path
from struct import pack, pack_into, unpack_from
from typing import Literal

import pytest
from PIL import Image, features
from pytest_mock import MockerFixture

from griptape_nodes.common.macro_parser import ParsedMacro
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.artifact_events import (
    GeneratePreviewRequest,
    GeneratePreviewResultSuccess,
    GetPreviewForArtifactRequest,
    GetPreviewForArtifactResultFailure,
    GetPreviewForArtifactResultSuccess,
    GetPreviewGeneratorDetailsRequest,
    GetPreviewGeneratorDetailsResultSuccess,
    PreviewGenerationPolicy,
    RegisterArtifactProviderRequest,
    RegisterArtifactProviderResultSuccess,
)
from griptape_nodes.retained_mode.events.project_events import MacroPath

try:
    import OpenImageIO as oiio

    from griptape_nodes.retained_mode.managers.artifact_providers.image.openimageio_artifact_provider import (
        OpenImageIOArtifactProvider,
    )
except ModuleNotFoundError as error:
    if error.name != "OpenImageIO":
        raise
    pytest.skip("OpenImageIO renderer tests require the optional dependency", allow_module_level=True)


_OPAQUE_ALPHA = 255
_STRAIGHT_PIXEL = (60, 100, 170, 80)
_HIDDEN_PIXEL = (0, 0, 255, 0)
_WASHED_OUT_PIXEL = (191, 255, 255, 80)
_STANDARD_THUMBNAIL = "Standard Thumbnail Generation"
_ROUNDED_PREVIEW = "Rounded Image Preview Generation"


@pytest.fixture(autouse=True)
def register_openimageio_provider(engine: Engine) -> None:
    """Route preview requests through the OpenImageIO provider."""
    registration = engine.handle_request(RegisterArtifactProviderRequest(provider_class=OpenImageIOArtifactProvider))
    assert isinstance(registration, RegisterArtifactProviderResultSuccess)


@pytest.fixture
def transparent_gif(tmp_path: Path) -> Path:
    """An opaque red half beside a transparent blue palette entry."""
    path = tmp_path / "transparent.gif"
    with Image.new("P", (128, 64), 0) as image:
        image.putpalette([255, 0, 0, 0, 0, 255])
        image.paste(1, (64, 0, 128, 64))
        image.save(path, transparency=1)
    return path


@pytest.fixture
def straight_alpha_bmp(tmp_path: Path) -> Path:
    """Write a 32-bit BITMAPV4 with explicit alpha, using little-endian BGRA samples."""
    width, height = 128, 64
    r, g, b, a = _STRAIGHT_PIXEL
    hidden_r, hidden_g, hidden_b, hidden_a = _HIDDEN_PIXEL
    left_half = bytes((b, g, r, a)) * (width // 2)
    right_half = bytes((hidden_b, hidden_g, hidden_r, hidden_a)) * (width // 2)
    pixels = (left_half + right_half) * height
    bitmap_header_size, dib_header_size = 14, 108
    pixel_offset = bitmap_header_size + dib_header_size
    bitmap_header = pack("<2sIHHI", b"BM", pixel_offset + len(pixels), 0, 0, pixel_offset)
    bitfields_compression = 3
    dib_header = pack(
        "<IiiHHIIiiII", dib_header_size, width, height, 1, 32, bitfields_compression, len(pixels), 0, 0, 0, 0
    )
    masks_and_srgb = pack("<IIIII", 0x00FF0000, 0x0000FF00, 0x000000FF, 0xFF000000, 0x73524742)
    endpoints_and_gamma = bytes(48)
    path = tmp_path / "straight-alpha.bmp"
    path.write_bytes(bitmap_header + dib_header + masks_and_srgb + endpoints_and_gamma + pixels)
    with Image.open(path) as source:
        interior = source.getpixel((32, 32))
        transparent = source.getpixel((96, 32))
    assert interior == _STRAIGHT_PIXEL
    assert transparent == _HIDDEN_PIXEL
    return path


@pytest.fixture(params=["bmp", "png"], ids=["bitmap-backed", "png-backed"])
def translucent_ico(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    """Store the same straight samples in either ICO payload format."""
    if "ico" not in OpenImageIOArtifactProvider.get_supported_formats():
        pytest.skip("ICO preview tests require OpenImageIO's ICO reader")
    path = tmp_path / "translucent.ico"
    with Image.new("RGBA", (32, 32), _STRAIGHT_PIXEL) as image:
        image.save(path, sizes=[(32, 32)], bitmap_format=request.param)
    with Image.open(path) as stored:
        pixel = stored.getpixel((16, 16))
    assert pixel == _STRAIGHT_PIXEL
    return path


@pytest.fixture(params=[("DXT3", "DXT2"), ("DXT5", "DXT4")], ids=["dxt2", "dxt4"])
def premultiplied_dds(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    """Write associated samples using the corresponding DXT block encoding."""
    if "dds" not in OpenImageIOArtifactProvider.get_supported_formats():
        pytest.skip("DDS preview tests require OpenImageIO's DDS reader")
    block_format, premultiplied_format = request.param
    path = tmp_path / "premultiplied.dds"
    associated_pixel = (33, 65, 99, 136)
    with Image.new("RGBA", (32, 32), associated_pixel) as image:
        image.save(path, pixel_format=block_format)
    with Image.open(path) as stored:
        pixel = stored.getpixel((16, 16))
    assert pixel == associated_pixel
    # DXT2/DXT4 use the DXT3/DXT5 block layouts with premultiplied RGB.
    fourcc_offset = 84
    fourcc_end = fourcc_offset + 4
    content = bytearray(path.read_bytes())
    assert content[fourcc_offset:fourcc_end] == block_format.encode("ascii")
    content[fourcc_offset:fourcc_end] = premultiplied_format.encode("ascii")
    path.write_bytes(content)
    return path


@pytest.fixture
def straight_alpha_jpeg2000(tmp_path: Path) -> Path:
    """Write straight RGBA independently of the OpenImageIO reader under test."""
    if not features.check_codec("jpg_2000") or "jp2" not in OpenImageIOArtifactProvider.get_supported_formats():
        pytest.skip("JPEG 2000 preview tests require Pillow's writer and OpenImageIO's reader")
    path = tmp_path / "straight-alpha.jp2"
    with Image.new("RGBA", (64, 32), _STRAIGHT_PIXEL) as source:
        source.save(path, irreversible=False)
    with Image.open(path) as source:
        pixel = source.getpixel((32, 16))
    assert pixel == _STRAIGHT_PIXEL
    return path


@pytest.fixture
def associated_alpha_jpeg2000(straight_alpha_jpeg2000: Path) -> Path:
    """Use a JP2 channel definition that declares premultiplied RGB."""
    path = straight_alpha_jpeg2000.with_name("associated-alpha.jp2")
    with Image.new("RGBA", (64, 32), (20, 34, 57, 85)) as source:
        source.save(path, irreversible=False)
    content = bytearray(path.read_bytes())
    definition = content.index(b"cdef") + len(b"cdef")
    (count,) = unpack_from(">H", content, definition)
    first_entry = definition + 2
    entry_size = 6
    for offset in range(first_entry, first_entry + count * entry_size, entry_size):
        channel, kind, _ = unpack_from(">HHH", content, offset)
        if channel == 3 and kind == 1:  # noqa: PLR2004 - RGBA alpha channel and JP2 opacity type.
            pack_into(">H", content, offset + 2, 2)  # JP2 premultiplied opacity type.
            break
    else:
        pytest.fail("The JPEG 2000 writer did not declare an opacity channel")
    path.write_bytes(content)
    return path


async def _generate_preview(
    engine: Engine, source: Path, generator_name: str, preview_format: str, *, max_width: int
) -> str:
    result = await engine.ahandle_request(
        GeneratePreviewRequest(
            macro_path=MacroPath(ParsedMacro(str(source)), {}),
            artifact_provider_name="Image",
            preview_generator_name=generator_name,
            preview_generator_parameters={"max_width": max_width},
            format=preview_format,
        )
    )
    assert isinstance(result, GeneratePreviewResultSuccess), result
    assert isinstance(result.paths_to_preview, str)
    return result.paths_to_preview


def _write_single_channel_exr(path: Path, channel: Literal["A", "Z"], samples: tuple[float, float]) -> None:
    spec = oiio.ImageSpec(64, 32, 1, oiio.HALF)
    spec.channelnames = (channel,)
    if channel == "A":
        spec.alpha_channel = 0
    else:
        spec.z_channel = 0
    spec.attribute("oiio:ColorSpace", "sRGB")
    image = oiio.ImageBuf(spec)
    left, right = samples
    filled = oiio.ImageBufAlgo.fill(image, (left,))
    assert filled
    filled_right = oiio.ImageBufAlgo.fill(image, (right,), roi=oiio.ROI(32, 64, 0, 32, 0, 1, 0, 1))
    assert filled_right
    written = image.write(str(path), oiio.HALF, "openexr")
    assert written

    stored = oiio.ImageBuf(str(path))
    native = stored.nativespec()
    assert native.channelnames == (channel,)
    assert native.alpha_channel == spec.alpha_channel
    assert native.z_channel == spec.z_channel


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("generator_name", "expected_pixels"),
    [
        pytest.param(_STANDARD_THUMBNAIL, (0, 255), id="standard"),
        pytest.param(_ROUNDED_PREVIEW, ((0, 0, 0, 255), (255, 255, 255, 255)), id="rounded"),
    ],
)
async def test_depth_only_exr_preview_displays_depth_as_grayscale(
    engine: Engine, tmp_path: Path, generator_name: str, expected_pixels: tuple[int | tuple[int, ...], ...]
) -> None:
    """A depth-only EXR previews as a grayscale image with full opacity."""
    source = tmp_path / "depth-only.exr"
    _write_single_channel_exr(source, "Z", (0.0, 1.0))

    path = await _generate_preview(engine, source, generator_name, "png", max_width=64)

    with Image.open(path) as preview:
        pixels = (preview.getpixel((16, 16)), preview.getpixel((48, 16)))
    assert pixels == expected_pixels


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("preview_format", "expected_pixels"),
    [
        pytest.param("png", ((0, 64), (0, 191)), id="png"),
        pytest.param("webp", ((0, 0, 0, 64), (0, 0, 0, 191)), id="webp"),
        pytest.param("jpg", ((0, 0, 0), (0, 0, 0)), id="jpeg"),
    ],
)
async def test_alpha_only_exr_thumbnail_uses_black_colour(
    engine: Engine, tmp_path: Path, preview_format: str, expected_pixels: tuple[tuple[int, ...], ...]
) -> None:
    """PNG and WebP keep opacity on black. JPEG publishes opaque black."""
    source = tmp_path / "alpha-only.exr"
    _write_single_channel_exr(source, "A", (0.25, 0.75))

    path = await _generate_preview(engine, source, _STANDARD_THUMBNAIL, preview_format, max_width=64)

    with Image.open(path) as preview:
        pixels = (preview.getpixel((16, 16)), preview.getpixel((48, 16)))
    assert pixels == expected_pixels


def test_rounded_preview_details_advertise_installed_readers(engine: Engine) -> None:
    """Rounded preview details list the registered provider's supported source formats."""
    result = engine.handle_request(
        GetPreviewGeneratorDetailsRequest(
            provider_friendly_name="Image", preview_generator_friendly_name=_ROUNDED_PREVIEW
        )
    )

    assert isinstance(result, GetPreviewGeneratorDetailsResultSuccess), result
    assert result.friendly_name == _ROUNDED_PREVIEW
    assert {"png", "jpg"} <= result.supported_source_formats
    assert result.supported_source_formats == OpenImageIOArtifactProvider.get_supported_formats()


@pytest.mark.asyncio
@pytest.mark.parametrize("generator_name", [_STANDARD_THUMBNAIL, _ROUNDED_PREVIEW])
@pytest.mark.parametrize("width", [128, 64], ids=["native", "downscaled"])
async def test_bmp_preview_preserves_straight_alpha(
    engine: Engine, straight_alpha_bmp: Path, generator_name: str, width: int
) -> None:
    """Retain straight colour and filter the resized alpha edge without colour bleed."""
    path = await _generate_preview(engine, straight_alpha_bmp, generator_name, "png", max_width=width)

    with Image.open(path) as preview:
        size = preview.size
        interior = preview.getpixel((width // 4, width // 4))
        edge = preview.getpixel((width // 2 - 1, width // 4))
    assert size == (width, width // 2)
    assert interior == _STRAIGHT_PIXEL
    assert isinstance(edge, tuple)
    assert edge[:3] == _STRAIGHT_PIXEL[:3]
    if width == 64:  # noqa: PLR2004 - Only the downscaled edge has fractional coverage.
        assert 0 < edge[3] < _STRAIGHT_PIXEL[3]
    else:
        assert edge[3] == _STRAIGHT_PIXEL[3]


@pytest.mark.asyncio
@pytest.mark.parametrize("generator_name", [_STANDARD_THUMBNAIL, _ROUNDED_PREVIEW])
@pytest.mark.parametrize("preview_format", ["webp", "jpg"])
async def test_bmp_preview_preserves_colour_in_lossy_output(
    engine: Engine, straight_alpha_bmp: Path, generator_name: str, preview_format: str
) -> None:
    """Keep straight WebP colour and apply the generator's JPEG alpha policy."""
    path = await _generate_preview(engine, straight_alpha_bmp, generator_name, preview_format, max_width=128)

    with Image.open(path) as preview:
        pixel = preview.getpixel((32, 32))
    assert isinstance(pixel, tuple)
    expected_rgb = _STRAIGHT_PIXEL[:3]
    if preview_format == "webp":
        assert pixel[3] == _STRAIGHT_PIXEL[3]
    else:
        assert len(pixel) == 3  # noqa: PLR2004 - JPEG has RGB only.
        if generator_name == _ROUNDED_PREVIEW:
            opacity = _STRAIGHT_PIXEL[3] / _OPAQUE_ALPHA
            expected_rgb = tuple(round(value * opacity + _OPAQUE_ALPHA * (1 - opacity)) for value in expected_rgb)
    # Check a flat region away from the transparent half and allow for codec quantisation.
    assert pixel[:3] == pytest.approx(expected_rgb, abs=4)


@pytest.mark.asyncio
@pytest.mark.parametrize("generator_name", [_STANDARD_THUMBNAIL, _ROUNDED_PREVIEW])
async def test_ico_preview_preserves_straight_alpha(engine: Engine, translucent_ico: Path, generator_name: str) -> None:
    """Bitmap and PNG icon payloads retain colour and opacity after resizing."""
    path = await _generate_preview(engine, translucent_ico, generator_name, "png", max_width=16)

    with Image.open(path) as preview:
        size = preview.size
        pixel = preview.getpixel((8, 8))
    assert size == (16, 16)
    assert pixel == _STRAIGHT_PIXEL


@pytest.mark.asyncio
@pytest.mark.parametrize("generator_name", [_STANDARD_THUMBNAIL, _ROUNDED_PREVIEW])
async def test_preview_keeps_dds_colour_straightened_by_the_reader(
    engine: Engine, premultiplied_dds: Path, generator_name: str
) -> None:
    """The preview keeps the straight colour decoded from premultiplied DDS blocks."""
    path = await _generate_preview(engine, premultiplied_dds, generator_name, "png", max_width=16)

    with Image.open(path) as preview:
        size = preview.size
        pixel = preview.getpixel((8, 8))
    assert size == (16, 16)
    # The DDS reader divides RGB by 136/255 and truncates to integers.
    assert pixel == (61, 121, 185, 136)


@pytest.mark.asyncio
async def test_jpeg2000_thumbnail_preserves_straight_alpha(engine: Engine, straight_alpha_jpeg2000: Path) -> None:
    """Keep the original RGB and alpha through a JPEG 2000 decode and PNG resize."""
    path = await _generate_preview(engine, straight_alpha_jpeg2000, _STANDARD_THUMBNAIL, "png", max_width=32)

    with Image.open(path) as preview:
        size = preview.size
        pixel = preview.getpixel((16, 8))
    assert size == (32, 16)
    if pixel == _WASHED_OUT_PIXEL:
        pytest.xfail("OpenImageIO 3.2.2 omits the JP2 opacity type; the engine divides straight RGB by alpha")
    assert pixel == _STRAIGHT_PIXEL


@pytest.mark.asyncio
async def test_jpeg2000_thumbnail_straightens_associated_alpha(engine: Engine, associated_alpha_jpeg2000: Path) -> None:
    """An explicitly associated JPEG 2000 source still needs unpremultiplication."""
    path = await _generate_preview(engine, associated_alpha_jpeg2000, _STANDARD_THUMBNAIL, "png", max_width=32)

    with Image.open(path) as preview:
        pixel = preview.getpixel((16, 8))
    assert pixel == (60, 102, 171, 85)


@pytest.mark.asyncio
@pytest.mark.parametrize("preview_format", ["png", "webp", "jpg"])
async def test_rounded_preview_preserves_gif_transparency(
    engine: Engine, transparent_gif: Path, preview_format: str
) -> None:
    """Keep source alpha without rounding, or use a white matte for JPEG."""
    result = await engine.ahandle_request(
        GeneratePreviewRequest(
            macro_path=MacroPath(ParsedMacro(str(transparent_gif)), {}),
            artifact_provider_name="Image",
            preview_generator_name="Rounded Image Preview Generation",
            preview_generator_parameters={"corner_radius_percent": 0},
            format=preview_format,
        )
    )

    assert isinstance(result, GeneratePreviewResultSuccess), result
    assert isinstance(result.paths_to_preview, str)
    with Image.open(result.paths_to_preview) as preview:
        opaque = preview.getpixel((24, 32))
        transparent = preview.getpixel((104, 32))
        mode = preview.mode
    if preview_format == "jpg":
        assert mode == "RGB"
        # JPEG can shift RGB slightly even in a flat region far from the transition.
        assert opaque == pytest.approx((255, 0, 0), abs=3)
        assert transparent == pytest.approx((255, 255, 255), abs=3)
    else:
        assert mode == "RGBA"
        assert isinstance(opaque, tuple)
        assert isinstance(transparent, tuple)
        assert opaque[3] == _OPAQUE_ALPHA
        assert transparent[3] == 0


@pytest.mark.asyncio
async def test_rounded_preview_resizes_gif_with_alpha_weighted_colour(engine: Engine, transparent_gif: Path) -> None:
    """Keep hidden blue out of the resized edge next to the opaque red half."""
    result = await engine.ahandle_request(
        GeneratePreviewRequest(
            macro_path=MacroPath(ParsedMacro(str(transparent_gif)), {}),
            artifact_provider_name="Image",
            preview_generator_name="Rounded Image Preview Generation",
            preview_generator_parameters={"max_width": 64, "max_height": 32, "corner_radius_percent": 10},
            format="png",
        )
    )

    assert isinstance(result, GeneratePreviewResultSuccess), result
    assert isinstance(result.paths_to_preview, str)
    with Image.open(result.paths_to_preview) as preview:
        size = preview.size
        corner = preview.getpixel((0, 0))
        edge = preview.getpixel((31, 16))
        interior = preview.getpixel((52, 16))
    assert size == (64, 32)
    assert isinstance(corner, tuple)
    assert isinstance(edge, tuple)
    assert isinstance(interior, tuple)
    assert corner[3] == 0
    assert 0 < edge[3] < _OPAQUE_ALPHA
    assert edge[:3] == (255, 0, 0)
    assert interior[3] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("generator_name", ["Standard Thumbnail Generation", "Rounded Image Preview Generation"])
async def test_preview_reads_pfm_with_no_registered_mime_type(
    engine: Engine, tmp_path: Path, mocker: MockerFixture, generator_name: str
) -> None:
    """Decode PFM pixels even when the system cannot identify the format by extension."""
    # PFM stores RGB floats; zero-valued pixels happen to be valid UTF-8 bytes.
    source = tmp_path / "black.pfm"
    source.write_bytes(b"PF\n32 16\n-1.0\n" + bytes(32 * 16 * 3 * 4))
    mocker.patch("mimetypes.guess_type", return_value=(None, None))

    result = await engine.ahandle_request(
        GeneratePreviewRequest(
            macro_path=MacroPath(ParsedMacro(str(source)), {}),
            artifact_provider_name="Image",
            preview_generator_name=generator_name,
            format="png",
        )
    )

    assert isinstance(result, GeneratePreviewResultSuccess), result
    assert isinstance(result.paths_to_preview, str)
    with Image.open(result.paths_to_preview) as preview, preview.convert("RGB") as rgb:
        size = preview.size
        pixel = rgb.getpixel((16, 8))
    assert size == (32, 16)
    assert pixel == (0, 0, 0)


@pytest.mark.asyncio
async def test_automatic_exr_preview_prefers_specialised_provider(
    engine: Engine, tmp_path: Path, mocker: MockerFixture
) -> None:
    """Prefer a specialised OpenImageIO subclass even if Image registered first."""

    class ExrProvider(OpenImageIOArtifactProvider):
        @classmethod
        def get_friendly_name(cls) -> str:
            return "EXR"

        @classmethod
        def get_supported_formats(cls) -> set[str]:
            return {"exr"}

    registration = engine.handle_request(RegisterArtifactProviderRequest(provider_class=ExrProvider))
    assert isinstance(registration, RegisterArtifactProviderResultSuccess)
    source = tmp_path / "source.exr"
    get_preview = mocker.patch.object(
        engine.artifact_manager,
        "get_preview_for_artifact_in",
        return_value=GetPreviewForArtifactResultSuccess(
            result_details="EXR preview available", paths_to_preview=str(tmp_path / "preview.webp")
        ),
    )

    await engine.static_files_manager._generate_preview_if_needed(source, None)

    preview_call = get_preview.await_args
    assert preview_call is not None
    request = preview_call.args[1]
    assert request.artifact_provider_name == "EXR"
    provider = engine.artifact_manager.provider_for_write(source.name)
    assert type(provider) is ExrProvider


@pytest.mark.asyncio
async def test_cached_image_preview_refreshes_legacy_pillow_metadata(engine: Engine, tmp_path: Path) -> None:
    """Refresh a pre-OpenImageIO sidecar even when the source file is unchanged."""
    source = tmp_path / "source.jpg"
    with Image.new("RGB", (32, 16), "black") as image:
        image.save(source)
    macro_path = MacroPath(ParsedMacro(str(source)), {})
    preview = await engine.ahandle_request(
        GeneratePreviewRequest(
            macro_path=macro_path, artifact_provider_name="Image", generate_preview_metadata_json=True
        )
    )
    assert isinstance(preview, GeneratePreviewResultSuccess)
    assert isinstance(preview.paths_to_preview, str)
    sidecar = Path(preview.paths_to_preview).with_name(f"{source.name}.json")
    old_metadata = json.loads(sidecar.read_text(encoding="utf-8"))
    old_metadata.pop("artifact_metadata_provider_key", None)
    old_metadata["artifact_metadata"]["color_space"] = "RGB"
    sidecar.write_text(json.dumps(old_metadata), encoding="utf-8")

    cached_only = await engine.ahandle_request(
        GetPreviewForArtifactRequest(
            macro_path=macro_path,
            artifact_provider_name="Image",
            preview_generation_policy=PreviewGenerationPolicy.DO_NOT_GENERATE,
        )
    )
    assert isinstance(cached_only, GetPreviewForArtifactResultFailure), cached_only
    assert "The source metadata provider has changed" in str(cached_only.result_details)
    retained_metadata = json.loads(sidecar.read_text(encoding="utf-8"))
    assert retained_metadata == old_metadata

    cached_preview = await engine.ahandle_request(
        GetPreviewForArtifactRequest(
            macro_path=macro_path,
            artifact_provider_name="Image",
            preview_generation_policy=PreviewGenerationPolicy.ONLY_IF_STALE,
        )
    )

    assert isinstance(cached_preview, GetPreviewForArtifactResultSuccess), cached_preview
    live_metadata = await engine.artifact_manager.extract_artifact_metadata(str(source))
    assert live_metadata is not None
    assert live_metadata["color_space"] != "RGB"
    assert cached_preview.artifact_metadata == live_metadata
    refreshed_metadata = json.loads(sidecar.read_text(encoding="utf-8"))
    assert refreshed_metadata["artifact_metadata"] == live_metadata
