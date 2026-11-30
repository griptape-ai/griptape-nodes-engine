"""Tests for shared image preview request and worker orchestration."""

import asyncio
import threading
from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
from PIL import Image
from pytest_mock import MockerFixture

from griptape_nodes.common.macro_parser import ParsedMacro
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.artifact_events import (
    GeneratePreviewRequest,
    GeneratePreviewResultSuccess,
    RegisterArtifactProviderRequest,
    RegisterArtifactProviderResultSuccess,
)
from griptape_nodes.retained_mode.events.base_events import RequestPayload, ResultPayload
from griptape_nodes.retained_mode.events.os_events import (
    FileIOFailureReason,
    ReadFileRequest,
    ReadFileResultSuccess,
    WriteFileRequest,
    WriteFileResultFailure,
)
from griptape_nodes.retained_mode.events.project_events import (
    GetPathForMacroRequest,
    GetPathForMacroResultFailure,
    MacroPath,
    PathResolutionFailureReason,
)
from griptape_nodes.retained_mode.managers.event_manager import ResultContext

try:
    import OpenImageIO as oiio

    from griptape_nodes.retained_mode.managers.artifact_providers.image.openimageio_artifact_provider import (
        OpenImageIOArtifactProvider,
    )
    from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.openimageio_thumbnail_generator import (
        OpenImageIOThumbnailGenerator as ThumbnailGenerator,
    )
except ModuleNotFoundError as error:
    if error.name != "OpenImageIO":
        raise
    pytest.skip("OpenImageIO renderer tests require the optional dependency", allow_module_level=True)
from tests.unit.retained_mode.managers.artifact_providers.image.preview_generators.image_fixtures.preview_generator import (
    make_openimageio_preview_generator,
)


@pytest.fixture
def register_openimageio_provider(engine: Engine) -> None:
    """Route preview requests through the OpenImageIO provider."""
    registration = engine.handle_request(RegisterArtifactProviderRequest(provider_class=OpenImageIOArtifactProvider))
    assert isinstance(registration, RegisterArtifactProviderResultSuccess)


@pytest.mark.asyncio
@pytest.mark.usefixtures("register_openimageio_provider")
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


class TestThumbnailGeneratorGeneration:
    @pytest.mark.asyncio
    async def test_missing_source_has_one_read_failure_sentence(self, engine: Engine, tmp_path: Path) -> None:
        source = tmp_path / "missing.png"
        generator = ThumbnailGenerator(str(source), "png", str(tmp_path), "preview.png", {}, engine=engine)

        with pytest.raises(OSError, match="File not found") as error:
            await generator.attempt_generate_preview()

        message = str(error.value)
        assert str(source) in message

    @pytest.mark.asyncio
    async def test_write_failure_names_destination_and_source(
        self, engine: Engine, tmp_path: Path, image_source: Callable[[str, str], Path], mocker: MockerFixture
    ) -> None:
        source = image_source("square", "png8")
        destination = tmp_path / "preview.png"
        failure = WriteFileResultFailure(
            failure_reason=FileIOFailureReason.IO_ERROR, result_details="The destination is unavailable"
        )
        dispatch = engine.ahandle_request

        async def fail_write(request: RequestPayload) -> ResultPayload:
            if isinstance(request, WriteFileRequest):
                return failure
            return await dispatch(request)

        mocker.patch.object(engine, "ahandle_request", side_effect=fail_write)
        generator = ThumbnailGenerator(str(source), "png", str(tmp_path), destination.name, {}, engine=engine)

        with pytest.raises(OSError, match="Attempted to write preview") as error:
            await generator.attempt_generate_preview()

        assert str(error.value) == (
            f"Attempted to write preview '{destination}' for '{source}'. Failed due to The destination is unavailable."
        )


@pytest.mark.asyncio
async def test_encoding_uses_project_temp_and_dispatches_bytes(
    engine: Engine,
    tmp_path: Path,
    project_temp: Path,
    image_source: Callable[[str, str], Path],
    mocker: MockerFixture,
) -> None:
    """Verify scratch ownership and lifetime across the public generator."""
    # Given a customised project temp directory and a real source.
    source = image_source("small_square", "png8")
    destination = tmp_path / "previews" / "preview.png"
    generator = make_openimageio_preview_generator(engine, source, destination)
    render = mocker.spy(generator, "_render_thumbnail")
    decode = mocker.spy(generator, "_read_image")
    reads: list[ReadFileRequest] = []
    writes: list[WriteFileRequest] = []

    def observe(request: RequestPayload, _context: ResultContext) -> ResultPayload | None:
        if isinstance(request, ReadFileRequest):
            reads.append(request)
        if isinstance(request, WriteFileRequest):
            writes.append(request)
        return None

    engine.event_manager.add_pre_dispatch_hook(observe)
    try:
        filename = await generator.attempt_generate_preview()
    finally:
        engine.event_manager.remove_pre_dispatch_hook(observe)

    # Then a uniquely owned, correctly suffixed encoding was removed before normal publication.
    scratch = render.call_args.args[1]
    scratch_is_under_project_temp = scratch.parent.parent.samefile(project_temp)
    assert scratch_is_under_project_temp
    assert scratch.suffix == ".png"
    decode_source = decode.call_args.args[0]
    assert decode_source != source
    assert decode_source.parent == scratch.parent
    assert decode_source.suffix == source.suffix
    assert not scratch.parent.exists()
    assert len(reads) == 1
    assert reads[0].return_raw_bytes is True
    assert filename == destination.name
    assert len(writes) == 1
    assert isinstance(writes[0].content, bytes)
    assert writes[0].content.startswith(b"\x89PNG\r\n\x1a\n")
    remaining = [path async for path in anyio.Path(project_temp).iterdir()]
    assert remaining == []


@pytest.mark.asyncio
async def test_temp_resolution_failure_does_not_encode_or_replace_preview(
    engine: Engine, tmp_path: Path, image_source: Callable[[str, str], Path], mocker: MockerFixture
) -> None:
    """A failed temp lookup stops before encoding or publication."""
    source = image_source("small_square", "png8")
    destination = tmp_path / "preview.png"
    destination.write_bytes(b"previous")
    generator = make_openimageio_preview_generator(engine, source, destination)
    render = mocker.spy(generator, "_render_thumbnail")
    failure = GetPathForMacroResultFailure(
        failure_reason=PathResolutionFailureReason.MACRO_RESOLUTION_ERROR,
        result_details="The project temp directory is unavailable",
    )

    def refuse(request: RequestPayload, _context: ResultContext) -> ResultPayload | None:
        if isinstance(request, GetPathForMacroRequest) and request.parsed_macro.template == "{temp}":
            return failure
        return None

    engine.event_manager.add_pre_dispatch_hook(refuse)
    try:
        with pytest.raises(OSError, match="temp directory is unavailable"):
            await generator.attempt_generate_preview()
    finally:
        engine.event_manager.remove_pre_dispatch_hook(refuse)

    render.assert_not_called()
    surviving = destination.read_bytes()
    assert surviving == b"previous"


@pytest.mark.asyncio
@pytest.mark.parametrize("rounded", [False, True], ids=["thumbnail", "rounded"])
async def test_cancellation_waits_for_encoding_before_cleaning_temp(  # noqa: PLR0913 - Fixtures and backend axis.
    engine: Engine,
    tmp_path: Path,
    project_temp: Path,
    image_source: Callable[[str, str], Path],
    mocker: MockerFixture,
    *,
    rounded: bool,
) -> None:
    """Verify scratch ownership and lifetime across the public generator."""
    # Given an encoder still using its scratch file on a worker thread.
    source = image_source("small_square", "png8")
    destination = tmp_path / "preview.png"
    destination.write_bytes(b"previous")
    generator = make_openimageio_preview_generator(engine, source, destination, rounded=rounded)
    started = threading.Event()
    release = threading.Event()
    staged: list[Path] = []
    render_method = "_render_rounded_preview" if rounded else "_render_thumbnail"
    original_render = getattr(generator, render_method)

    def render(image: oiio.ImageBuf, path: Path) -> None:
        staged.append(path)
        path.write_bytes(b"partial")
        started.set()
        if not release.wait(timeout=5):
            message = "Encoder was not released"
            raise TimeoutError(message)
        original_render(image, path)

    mocker.patch.object(generator, render_method, side_effect=render)
    operation = asyncio.create_task(generator.attempt_generate_preview())
    try:
        ready = await asyncio.to_thread(started.wait, 5)
        assert ready
        operation.cancel()
        await asyncio.sleep(0)
        assert not operation.done()
        assert staged[0].exists()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await operation

    # Then encoding has finished before cleanup and the destination has never been published.
    assert not staged[0].parent.exists()
    remaining = [path async for path in anyio.Path(project_temp).iterdir()]
    assert remaining == []
    surviving = destination.read_bytes()
    assert surviving == b"previous"


@pytest.mark.asyncio
async def test_text_read_result_is_rejected_before_decoding(
    engine: Engine, tmp_path: Path, mocker: MockerFixture
) -> None:
    """Text results cannot become temporary image inputs."""
    result = ReadFileResultSuccess(
        content="plain text", file_size=10, mime_type="text/plain", encoding="utf-8", result_details="Read text"
    )
    mocker.patch.object(engine, "ahandle_request", return_value=result)
    generator = make_openimageio_preview_generator(engine, tmp_path / "source.txt", tmp_path / "preview.png")
    decode = mocker.spy(generator, "_read_image")
    with pytest.raises(OSError, match="source containing text"):
        await generator.attempt_generate_preview()
    decode.assert_not_called()


@pytest.mark.asyncio
async def test_buffered_source_survives_original_deletion(
    engine: Engine, tmp_path: Path, project_temp: Path, image_source: Callable[[str, str], Path], mocker: MockerFixture
) -> None:
    """Decoding uses bytes already returned by the driver rather than reopening the source."""
    original = image_source("small_square", "png8")
    source = tmp_path / "source.png"
    source.write_bytes(original.read_bytes())
    destination = tmp_path / "preview.png"
    generator = make_openimageio_preview_generator(engine, source, destination)
    decode = generator._read_image

    def delete_original(path: Path, *, max_source_pixels: int) -> object:
        source.unlink()
        return decode(path, max_source_pixels=max_source_pixels)

    mocker.patch.object(generator, "_read_image", side_effect=delete_original)
    filename = await generator.attempt_generate_preview()

    assert filename == destination.name
    assert not source.exists()
    assert destination.exists()
    remaining = [path async for path in anyio.Path(project_temp).iterdir()]
    assert remaining == []
