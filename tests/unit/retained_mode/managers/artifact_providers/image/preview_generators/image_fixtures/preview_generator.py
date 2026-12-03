"""OpenImageIO test helpers for exercising the shared preview pipeline."""

from pathlib import Path

import OpenImageIO as oiio

from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.openimageio_rounded_preview_generator import (
    OpenImageIORoundedPreviewGenerator,
)
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.openimageio_thumbnail_generator import (
    OpenImageIOThumbnailGenerator,
)


def make_openimageio_preview_generator(
    engine: Engine, source: Path, destination: Path, *, rounded: bool = False
) -> OpenImageIOThumbnailGenerator | OpenImageIORoundedPreviewGenerator:
    """Use the standard or rounded generator to exercise the same shared path."""
    generator_class = OpenImageIORoundedPreviewGenerator if rounded else OpenImageIOThumbnailGenerator
    return generator_class(str(source), "png", str(destination.parent), destination.name, {}, engine=engine)


def failed_image(tmp_path: Path) -> oiio.ImageBuf:
    """Return a fresh buffer in the error state of a failed OpenImageIO operation."""
    image = oiio.ImageBuf(str(tmp_path / "missing-failed-buffer.png"))
    assert image.has_error
    return image
