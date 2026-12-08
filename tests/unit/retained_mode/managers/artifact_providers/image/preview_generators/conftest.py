"""Lazy worker-local procedural image fixtures."""

from collections.abc import Callable, Iterator
from importlib.util import find_spec
from pathlib import Path
from struct import pack

import pytest
from PIL import Image, ImageCms, PngImagePlugin
from PIL.ExifTags import GPS, Base

from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.artifact_events import (
    RegisterArtifactProviderRequest,
    RegisterArtifactProviderResultSuccess,
)
from griptape_nodes.retained_mode.events.project_events import GetCurrentProjectRequest, GetCurrentProjectResultSuccess

if find_spec("OpenImageIO") is not None:
    from griptape_nodes.retained_mode.managers.artifact_providers.image.openimageio_artifact_provider import (
        OpenImageIOArtifactProvider,
    )
    from tests.unit.retained_mode.managers.artifact_providers.image.preview_generators.image_fixtures.image_generation import (
        write_variant,
    )
else:
    OpenImageIOArtifactProvider = None
    write_variant = None
from tests.unit.retained_mode.managers.artifact_providers.image.preview_generators.image_fixtures.image_specifications import (
    ImageSpecification,
    load_rounded_specifications,
    load_thumbnail_specifications,
)


@pytest.fixture(scope="session")
def image_source(tmp_path_factory: pytest.TempPathFactory) -> Callable[[str, str], Path]:
    """Generate sources for standard thumbnail contracts and backend tests."""
    return _image_source(load_thumbnail_specifications().images, tmp_path_factory)


@pytest.fixture(scope="session")
def rounded_image_source(tmp_path_factory: pytest.TempPathFactory) -> Callable[[str, str], Path]:
    """Generate shared and rounded-only sources for rounded preview contracts."""
    directory = Path(__file__).with_name("testdata")
    rounded = load_rounded_specifications(
        sorted(directory.glob("rounded_preview_*.yaml")), load_thumbnail_specifications()
    )
    return _image_source(rounded.sources.images, tmp_path_factory)


@pytest.fixture
def icc_profile() -> bytes:
    """Return an RGB profile that can be carried through to a PNG preview."""
    return ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()


@pytest.fixture(params=["png", "jpg", "webp"])
def image_with_metadata(request: pytest.FixtureRequest, tmp_path: Path, icc_profile: bytes) -> Path:
    """Create a source with an ICC profile and metadata that the preview should drop."""
    source_format = request.param
    source_path = tmp_path / f"source.{source_format}"
    exif = Image.Exif()
    exif[Base.Orientation] = 6  # Rotate 90 degrees clockwise.
    exif[Base.Artist] = "source artist"
    exif[Base.ImageDescription] = "source description"
    exif[Base.GPSInfo] = {GPS.GPSLatitudeRef: "N", GPS.GPSLatitude: (51.0, 30.0, 0.0)}
    xmp = b'<x:xmpmeta xmlns:x="adobe:ns:meta/">source metadata</x:xmpmeta>'
    with Image.new("RGB", (96, 64), "red") as image:
        if source_format == "png":
            text = PngImagePlugin.PngInfo()
            text.add_text("Title", "source title")
            text.add_text("Description", "source description")
            text.add_text("Author", "source author")
            text.add_text("gtn_workflow_name", "source workflow")
            text.add_itxt("XML:com.adobe.xmp", xmp.decode())
            text.add(b"gAMA", pack(">I", 45455))
            image.save(source_path, icc_profile=icc_profile, exif=exif, pnginfo=text, dpi=(300, 144))
        else:
            image.save(source_path, icc_profile=icc_profile, exif=exif, xmp=xmp, dpi=(300, 144))

    with Image.open(source_path) as stored:
        source_info = stored.info
        source_exif = stored.getexif()
        source_gps = source_exif.get_ifd(Base.GPSInfo)
    assert source_info["icc_profile"] == icc_profile
    assert source_info["xmp"] == xmp
    assert source_exif[Base.Artist] == "source artist"
    assert source_gps[GPS.GPSLatitudeRef] == "N"
    if source_format == "png":
        assert source_info["Title"] == "source title"
        assert source_info["gtn_workflow_name"] == "source workflow"
        assert "gamma" in source_info
    if source_format in {"png", "jpg"}:
        assert "dpi" in source_info
    return source_path


def _image_source(
    source_images: list[ImageSpecification], tmp_path_factory: pytest.TempPathFactory
) -> Callable[[str, str], Path]:
    """Generate selected immutable inputs once per worker, outside the repository."""
    writer = write_variant
    if writer is None:
        pytest.skip("Procedural image sources require OpenImageIO")
    images = {image.id: image for image in source_images}
    directory = tmp_path_factory.mktemp("declarative-sources")
    cached: dict[tuple[str, str], Path] = {}

    def get_source(image_id: str, variant_id: str) -> Path:
        key = (image_id, variant_id)
        if key not in cached:
            image = images[image_id]
            variant = next(variant for variant in image.variants if variant.id == variant_id)
            cached[key] = writer(image, variant, directory)
        return cached[key]

    return get_source


@pytest.fixture
def register_openimageio_provider(engine: Engine) -> None:
    """Route preview requests through the OpenImageIO provider."""
    if OpenImageIOArtifactProvider is None:
        pytest.skip("OpenImageIO preview requests require the optional dependency")
    registration = engine.handle_request(RegisterArtifactProviderRequest(provider_class=OpenImageIOArtifactProvider))
    assert isinstance(registration, RegisterArtifactProviderResultSuccess)


@pytest.fixture
def project_temp(engine: Engine, tmp_path: Path) -> Iterator[Path]:
    """Override the real project's temp directory while retaining macro resolution."""
    result = engine.handle_request(GetCurrentProjectRequest())
    assert isinstance(result, GetCurrentProjectResultSuccess)
    directory = result.project_info.template.directories["temp"]
    original = directory.path_macro
    location = tmp_path / "custom-temp"
    directory.path_macro = str(location)
    try:
        yield location
    finally:
        directory.path_macro = original
