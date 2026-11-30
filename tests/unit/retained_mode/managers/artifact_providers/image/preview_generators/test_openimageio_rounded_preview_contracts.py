"""Decoded pixel contracts for OpenImageIO rounded previews."""

from collections.abc import Callable
from pathlib import Path

import pytest

from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.artifact_events import (
    RegisterArtifactProviderRequest,
    RegisterArtifactProviderResultSuccess,
)
from griptape_nodes.retained_mode.managers.artifact_providers.image.image_artifact_provider import ImageArtifactProvider

try:
    import OpenImageIO  # noqa: F401
except ModuleNotFoundError as error:
    if error.name != "OpenImageIO":
        raise
    pytest.skip("OpenImageIO renderer tests require the optional dependency", allow_module_level=True)

from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.openimageio_rounded_preview_generator import (
    OpenImageIORoundedPreviewGenerator,
)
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
