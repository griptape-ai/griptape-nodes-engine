"""Exercise OpenImageIO preview requests with sources that need special handling."""

import json
from pathlib import Path

import pytest
from PIL import Image
from pytest_mock import MockerFixture

from griptape_nodes.common.macro_parser import ParsedMacro
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.artifact_events import (
    GeneratePreviewRequest,
    GeneratePreviewResultSuccess,
    GetPreviewForArtifactRequest,
    GetPreviewForArtifactResultFailure,
    GetPreviewForArtifactResultSuccess,
    PreviewGenerationPolicy,
    RegisterArtifactProviderRequest,
    RegisterArtifactProviderResultSuccess,
)
from griptape_nodes.retained_mode.events.project_events import MacroPath

try:
    from griptape_nodes.retained_mode.managers.artifact_providers.image.openimageio_artifact_provider import (
        OpenImageIOArtifactProvider,
    )
except ModuleNotFoundError as error:
    if error.name != "OpenImageIO":
        raise
    pytest.skip("OpenImageIO renderer tests require the optional dependency", allow_module_level=True)


_OPAQUE_ALPHA = 255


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
