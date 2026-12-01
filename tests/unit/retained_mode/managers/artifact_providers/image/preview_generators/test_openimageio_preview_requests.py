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
from griptape_nodes.retained_mode.managers.artifact_providers.image.image_artifact_provider import ImageArtifactProvider

try:
    from griptape_nodes.retained_mode.managers.artifact_providers.image.openimageio_artifact_provider import (
        OpenImageIOArtifactProvider,
    )
except ModuleNotFoundError as error:
    if error.name != "OpenImageIO":
        raise
    pytest.skip("OpenImageIO renderer tests require the optional dependency", allow_module_level=True)


@pytest.fixture(autouse=True)
def register_openimageio_provider(engine: Engine) -> None:
    """Route preview requests through the OpenImageIO provider."""
    registration = engine.handle_request(RegisterArtifactProviderRequest(provider_class=OpenImageIOArtifactProvider))
    assert isinstance(registration, RegisterArtifactProviderResultSuccess)


@pytest.mark.asyncio
async def test_preview_reads_pfm_with_no_registered_mime_type(
    engine: Engine, tmp_path: Path, mocker: MockerFixture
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
            preview_generator_name="Standard Thumbnail Generation",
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
    """Use the specialised provider for automatic EXR requests even if Image registered first."""

    class ExrProvider(ImageArtifactProvider):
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
