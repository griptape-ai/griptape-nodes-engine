"""Tests for OpenImageIO preview scratch cleanup and failed publication."""

from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
from pytest_mock import MockerFixture

try:
    import OpenImageIO as oiio
except ModuleNotFoundError as error:
    if error.name != "OpenImageIO":
        raise
    pytest.skip("OpenImageIO renderer tests require the optional dependency", allow_module_level=True)

from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.openimageio_thumbnail_generator import (
    OpenImageIOThumbnailGenerator as ThumbnailGenerator,
)
from tests.unit.retained_mode.managers.artifact_providers.image.preview_generators.image_fixtures.preview_generator import (
    make_openimageio_preview_generator,
)


@pytest.mark.asyncio
async def test_failed_encode_raises_and_keeps_previous_preview(
    engine: Engine, tmp_path: Path, image_source: Callable[[str, str], Path], mocker: MockerFixture
) -> None:
    """An encoder failure leaves the published preview in place."""
    # Given an existing preview and an encoder that fails.
    source = image_source("square", "png8")
    existing = tmp_path / "preview.png"
    existing.write_bytes(b"previous preview")
    mocker.patch.object(oiio.ImageBuf, "write", return_value=False)
    generator = ThumbnailGenerator(str(source), "png", str(tmp_path), "preview.png", {}, engine=engine)

    # When the thumbnail is generated, then the failure is explained and the old preview survives.
    with pytest.raises(OSError, match="Attempted to encode image"):
        await generator.attempt_generate_preview()

    surviving = existing.read_bytes()
    assert surviving == b"previous preview"
    staging = [path.name async for path in anyio.Path(tmp_path).iterdir() if path.name.startswith(".gtn-write")]
    assert staging == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["encode", "read-back"])
@pytest.mark.parametrize("rounded", [False, True], ids=["thumbnail", "rounded"])
async def test_failed_temp_operation_cleans_private_directory(  # noqa: PLR0913, PLR0917 - Independent fixtures and failure stages.
    engine: Engine,
    tmp_path: Path,
    project_temp: Path,
    image_source: Callable[[str, str], Path],
    mocker: MockerFixture,
    failure_stage: str,
    *,
    rounded: bool,
) -> None:
    """Encoding and read-back failures remove only their private scratch directory."""
    source = image_source("small_square", "png8")
    destination = tmp_path / "preview.png"
    destination.write_bytes(b"previous")
    generator = make_openimageio_preview_generator(engine, source, destination, rounded=rounded)
    staged: list[Path] = []

    def render(_image: object, path: Path) -> None:
        staged.append(path)
        path.write_bytes(b"partial")
        if failure_stage == "encode":
            message = "Encoding failed"
            raise OSError(message)
        path.unlink()

    render_method = "_render_rounded_preview" if rounded else "_render_thumbnail"
    mocker.patch.object(generator, render_method, side_effect=render)

    with pytest.raises(OSError, match=r".+") as failure:
        await generator.attempt_generate_preview()

    if failure_stage == "encode":
        assert str(failure.value) == "Encoding failed"
    else:
        assert isinstance(failure.value, FileNotFoundError)
    assert len(staged) == 1
    assert not staged[0].parent.exists()
    remaining = [path async for path in anyio.Path(project_temp).iterdir()]
    assert remaining == []
    surviving = destination.read_bytes()
    assert surviving == b"previous"


@pytest.mark.asyncio
@pytest.mark.parametrize("rounded", [False, True], ids=["thumbnail", "rounded"])
async def test_decode_failure_cleans_temp_and_preserves_original_context(
    engine: Engine, tmp_path: Path, project_temp: Path, mocker: MockerFixture, *, rounded: bool
) -> None:
    """Decoder ValueError stays a decoder error and private source storage is removed."""
    source = tmp_path / "source.png"
    source.write_bytes(b"invalid image")
    destination = tmp_path / "preview.png"
    destination.write_bytes(b"previous")
    generator = make_openimageio_preview_generator(engine, source, destination, rounded=rounded)
    decoded_paths: list[Path] = []

    def fail_decode(path: Path, *, max_source_pixels: int) -> None:  # noqa: ARG001 - Decoder signature.
        decoded_paths.append(path)
        message = "Unsupported pixel layout"
        raise ValueError(message)

    mocker.patch.object(generator, "_read_image", side_effect=fail_decode)
    with pytest.raises(ValueError, match="Unsupported pixel layout"):
        await generator.attempt_generate_preview()

    assert len(decoded_paths) == 1
    assert decoded_paths[0] != source
    assert not decoded_paths[0].parent.exists()
    remaining = [path async for path in anyio.Path(project_temp).iterdir()]
    assert remaining == []
    surviving = destination.read_bytes()
    assert surviving == b"previous"
