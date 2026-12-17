from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
from PIL import Image

from griptape_nodes.retained_mode.managers.artifact_providers.image.image_artifact_provider import ImageArtifactProvider
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.thumbnail_parameters import (
    ThumbnailParameters,
)
from griptape_nodes.retained_mode.managers.artifact_providers.provider_registry import ProviderRegistry
from tests.unit.retained_mode.managers.artifact_providers.image.preview_generators.image_fixtures.image_assertions import (
    assert_image,
)
from tests.unit.retained_mode.managers.artifact_providers.image.preview_generators.image_fixtures.image_specifications import (
    ExpandedCase,
    expand_cases,
    load_thumbnail_specifications,
)

try:
    import OpenImageIO as oiio
except ModuleNotFoundError as error:
    if error.name != "OpenImageIO":
        raise
    pytest.skip("OpenImageIO renderer tests require the optional dependency", allow_module_level=True)
from pydantic import ValidationError
from pytest_mock import MockerFixture

from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.artifact_events import (
    RegisterArtifactProviderRequest,
    RegisterArtifactProviderResultSuccess,
)
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.openimageio_thumbnail_generator import (
    OpenImageIOThumbnailGenerator as ThumbnailGenerator,
)
from tests.unit.retained_mode.managers.artifact_providers.image.preview_generators.image_fixtures.preview_generator import (
    failed_image,
)


class TestThumbnailGeneratorParameterValidation:
    """Test ThumbnailGenerator parameter validation."""

    def test_generator_constructor_uses_validation(self, tmp_path: Path) -> None:
        """Test that the constructor raises ValidationError for invalid parameters."""
        assert ThumbnailGenerator.get_parameters() is ThumbnailParameters
        invalid_params = {"max_width": "not_a_number", "max_height": 768}
        source_path = tmp_path / "test.png"
        dest_dir = tmp_path / "preview"

        with pytest.raises(ValidationError):
            ThumbnailGenerator(
                source_file_location=str(source_path),
                preview_format="webp",
                destination_preview_directory=str(dest_dir),
                destination_preview_file_name="preview.webp",
                params=invalid_params,
            )


class TestThumbnailGeneratorOpenImageIOFailures:
    """A failing OpenImageIO step stops the thumbnail with its own explanation and writes nothing."""

    @pytest.mark.asyncio
    async def test_failed_channel_conversion_raises(
        self, engine: Engine, tmp_path: Path, image_source: Callable[[str, str], Path], mocker: MockerFixture
    ) -> None:
        # Given a grayscale source that JPEG output must expand to RGB, and a failing conversion.
        source = image_source("grayscale", "png8")
        mocker.patch.object(oiio.ImageBufAlgo, "channels", return_value=failed_image(tmp_path))
        generator = ThumbnailGenerator(str(source), "jpg", str(tmp_path), "preview.jpg", {}, engine=engine)

        with pytest.raises(OSError, match="Attempted to convert image channels"):
            await generator.attempt_generate_preview()

        exists = await anyio.Path(tmp_path / "preview.jpg").exists()
        assert not exists


@pytest.mark.asyncio
@pytest.mark.parametrize("case", expand_cases(load_thumbnail_specifications()), ids=lambda case: case.id)
async def test_thumbnail_contract(
    engine: Engine,
    tmp_path: Path,
    case: ExpandedCase,
    image_source: Callable[[str, str], Path],
) -> None:
    # Given a generated input with verified native storage and metadata.
    """Test thumbnail contract."""
    source = image_source(case.image.id, case.variant.id)
    result = engine.handle_request(RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider))
    assert isinstance(result, RegisterArtifactProviderResultSuccess)
    engine.config_manager.set_config_value("auto_inject_workflow_metadata", case.case.inject_metadata)
    engine.config_manager.set_config_value("preserve_source_metadata_in_thumbnails", case.case.preserve_source_metadata)
    destination = tmp_path / "thumbnails"
    generator = ThumbnailGenerator(
        str(source),
        case.output.format,
        str(destination),
        f"preview.{case.output.format}",
        case.case.parameters.model_dump(),
        engine=engine,
    )

    # When the public generator renders and publishes the thumbnail.
    if case.case.workflow_name is not None:
        entry = engine.workflow_registry.register_unsaved(
            case.case.workflow_name,
            working_directory=str(tmp_path),
            workflow_id="0" * 32,
        )
        workflow = engine.open_workflow(entry.workflow_id)
        with engine.bind_workflow(workflow):
            filename = await generator.attempt_generate_preview()
    else:
        filename = await generator.attempt_generate_preview()

    # Then its encoded representation meets explicit expectations.
    assert_image(destination / filename, case.output.expect, label=case.id)


@pytest.mark.asyncio
async def test_thumbnail_byte_write_preserves_unicode_workflow_metadata(
    engine: Engine, tmp_path: Path, mocker: MockerFixture
) -> None:
    """PNG metadata arrives before publication without reducing source precision."""
    source = tmp_path / "source.png"
    image = oiio.ImageBuf(oiio.ImageSpec(8, 4, 3, oiio.UINT16))
    image_fill_ok = oiio.ImageBufAlgo.fill(image, (0.2501, 0.5001, 0.7501))
    assert image_fill_ok
    image_write_ok = image.write(str(source))
    assert image_write_ok
    metadata = {"gtn_flow_commands": "[]", "gtn_workflow_name": "\u00e9 \u732b"}
    _fake_png_provider(mocker, engine, metadata)
    generator = ThumbnailGenerator(str(source), "png", str(tmp_path), "preview.png", {}, engine=engine)

    filename = await generator.attempt_generate_preview()

    with Image.open(tmp_path / filename) as preview:
        assert all(preview.info[name] == value for name, value in metadata.items())
    result_image = oiio.ImageBuf(str(tmp_path / filename))
    result_image_read_ok = result_image.read()
    assert result_image_read_ok
    assert result_image.nativespec().format == oiio.UINT16


def _fake_png_provider(mocker: MockerFixture, engine: Engine, metadata: dict[str, str]) -> None:
    provider = ImageArtifactProvider(ProviderRegistry(engine=engine), engine=engine)
    mocker.patch.object(provider, "acollect_metadata_for_write", return_value=metadata)
    mocker.patch.object(engine.artifact_manager, "provider_for_write", return_value=provider)
    engine.config_manager.set_config_value("auto_inject_workflow_metadata", True)


@pytest.mark.asyncio
async def test_thumbnail_metadata_replaces_workflow_metadata_copied_from_source(
    engine: Engine, tmp_path: Path, mocker: MockerFixture
) -> None:
    """A thumbnail of an engine-made PNG describes the new workflow, not the source's."""
    # Given a 16-bit source PNG that already carries another workflow's metadata and an unrelated key.
    source = tmp_path / "source.png"
    image = oiio.ImageBuf(oiio.ImageSpec(8, 4, 3, oiio.UINT16))
    image_fill_ok = oiio.ImageBufAlgo.fill(image, (0.2501, 0.5001, 0.7501))
    assert image_fill_ok
    image.specmod().attribute("gtn_workflow_name", "OLD")
    image.specmod().attribute("gtn_flow_commands", "OLD")
    image.specmod().attribute("prompt", "someone")
    image_write_ok = image.write(str(source), oiio.UINT16, "png")
    assert image_write_ok
    metadata = {"gtn_flow_commands": "[]", "gtn_workflow_name": "NEW"}
    _fake_png_provider(mocker, engine, metadata)
    engine.config_manager.set_config_value("preserve_source_metadata_in_thumbnails", True)
    generator = ThumbnailGenerator(str(source), "png", str(tmp_path), "preview.png", {}, engine=engine)

    # When the thumbnail is generated.
    filename = await generator.attempt_generate_preview()

    # Then the new values win, unrelated text survives, and 16-bit precision is kept.
    with Image.open(tmp_path / filename) as preview:
        assert preview.info["gtn_workflow_name"] == "NEW"
        assert preview.info["gtn_flow_commands"] == "[]"
        assert preview.info["prompt"] == "someone"
    result_image = oiio.ImageBuf(str(tmp_path / filename))
    result_image_read_ok = result_image.read(force=True)
    assert result_image_read_ok
    assert result_image.nativespec().format == oiio.UINT16
