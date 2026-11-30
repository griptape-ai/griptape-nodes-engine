"""Decoded pixel contracts for OpenImageIO rounded previews."""

from collections.abc import Callable
from pathlib import Path

import pytest
from PIL import Image

from griptape_nodes.common.macro_parser import ParsedMacro
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.artifact_events import (
    GeneratePreviewRequest,
    GeneratePreviewResultSuccess,
    RegisterArtifactProviderRequest,
    RegisterArtifactProviderResultSuccess,
)
from griptape_nodes.retained_mode.events.project_events import MacroPath
from griptape_nodes.retained_mode.managers.artifact_providers.image.image_artifact_provider import ImageArtifactProvider

try:
    from griptape_nodes.retained_mode.managers.artifact_providers.image.openimageio_artifact_provider import (
        OpenImageIOArtifactProvider,
    )
    from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.openimageio_rounded_preview_generator import (
        OpenImageIORoundedPreviewGenerator,
    )
except ModuleNotFoundError as error:
    if error.name != "OpenImageIO":
        raise
    pytest.skip("OpenImageIO renderer tests require the optional dependency", allow_module_level=True)
from tests.unit.retained_mode.managers.artifact_providers.image.preview_generators.image_fixtures.image_assertions import (
    assert_image,
)
from tests.unit.retained_mode.managers.artifact_providers.image.preview_generators.image_fixtures.image_specifications import (
    ExpandedRoundedCase,
    load_rounded_specifications,
    load_thumbnail_specifications,
)

_DIRECTORY = Path(__file__).with_name("testdata")
SPECIFICATION = load_rounded_specifications(
    sorted(_DIRECTORY.glob("rounded_preview_*.yaml")), load_thumbnail_specifications()
)
CASES = SPECIFICATION.expand_cases()


@pytest.mark.asyncio
@pytest.mark.parametrize("contract", CASES, ids=lambda contract: contract.id)
async def test_rounded_preview_contract(
    engine: Engine,
    tmp_path: Path,
    contract: ExpandedRoundedCase,
    rounded_image_source: Callable[[str, str], Path],
) -> None:
    """Render and inspect the output contract independently of the backend."""
    # Given the shared procedural source and an engine that can inject workflow PNG metadata.
    case = contract.case
    source = rounded_image_source(case.source, case.variant)
    registered = engine.handle_request(RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider))
    assert isinstance(registered, RegisterArtifactProviderResultSuccess)
    engine.config_manager.set_config_value("auto_inject_workflow_metadata", case.workflow_name is not None)
    engine.config_manager.set_config_value("preserve_source_metadata_in_thumbnails", case.thumbnail_text_setting)
    output = contract.output
    generator = OpenImageIORoundedPreviewGenerator(
        str(source),
        output.format,
        str(tmp_path),
        f"preview.{output.format}",
        case.parameters.model_dump(),
        engine=engine,
    )

    # When the generator publishes the preview.
    if case.workflow_name is None:
        filename = await generator.attempt_generate_preview()
    else:
        entry = engine.workflow_registry.register_unsaved(
            case.workflow_name, working_directory=str(tmp_path), workflow_id="0" * 32
        )
        with engine.bind_workflow(engine.open_workflow(entry.workflow_id)):
            filename = await generator.attempt_generate_preview()

    # Then the encoded file satisfies the rounded contract.
    assert_image(tmp_path / filename, output.expect, label=contract.id)


@pytest.fixture
def register_openimageio_provider(engine: Engine) -> None:
    """Route preview requests through the OpenImageIO provider."""
    registration = engine.handle_request(RegisterArtifactProviderRequest(provider_class=OpenImageIOArtifactProvider))
    assert isinstance(registration, RegisterArtifactProviderResultSuccess)


_OPAQUE_ALPHA = 255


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
@pytest.mark.usefixtures("register_openimageio_provider")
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
@pytest.mark.usefixtures("register_openimageio_provider")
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
