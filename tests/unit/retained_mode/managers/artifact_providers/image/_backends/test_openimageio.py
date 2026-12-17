"""Tests for OpenImageIO source reader discovery."""

import pytest
from pytest_mock import MockerFixture

try:
    import OpenImageIO as oiio
except ModuleNotFoundError as error:
    if error.name != "OpenImageIO":
        raise
    pytest.skip("OpenImageIO renderer tests require the optional dependency", allow_module_level=True)

from griptape_nodes.retained_mode.managers.artifact_providers.image._backends import openimageio
from griptape_nodes.retained_mode.managers.artifact_providers.image.openimageio_artifact_provider import (
    OpenImageIOArtifactProvider,
)
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.openimageio_thumbnail_generator import (
    OpenImageIOThumbnailGenerator as ThumbnailGenerator,
)


class TestThumbnailGeneratorSourceFormats:
    """Discover readable formats from the installed OpenImageIO plugins."""

    def test_source_formats_follow_reader_availability_per_extension(self, mocker: MockerFixture) -> None:
        """Keep readable aliases and omit writer-only or unavailable extensions."""
        openimageio._discover_source_formats.cache_clear()
        readable_extensions = {"png", "exr", "sxr", "jp2", "psd", "tif", "sgi"}
        unapproved_extensions = {"bw", "env", "int", "inta", "rgb", "sm", "vsm"}
        readers = readable_extensions | unapproved_extensions
        create_input = mocker.patch.object(
            oiio.ImageInput, "create", side_effect=lambda name: object() if name in readers else None
        )
        create_output = mocker.patch.object(
            oiio.ImageOutput, "create", side_effect=lambda name: object() if name == "jph" else None
        )
        geterror = mocker.patch.object(oiio, "geterror", return_value="No reader for this extension")

        try:
            formats = ThumbnailGenerator.get_supported_source_formats()
            attempted_extensions = [call.args[0] for call in create_input.call_args_list]
            assert set(attempted_extensions).isdisjoint(unapproved_extensions)
            assert "jph" in attempted_extensions
            assert geterror.call_count == len(set(attempted_extensions) - readable_extensions)

            provider_formats = OpenImageIOArtifactProvider.get_supported_formats()
            assert formats == readable_extensions
            assert provider_formats == readable_extensions
            formats.clear()
            provider_formats.clear()
            assert ThumbnailGenerator.get_supported_source_formats() == readable_extensions
            assert OpenImageIOArtifactProvider.get_supported_formats() == readable_extensions
            assert create_input.call_count == len(attempted_extensions)
            create_output.assert_not_called()
        finally:
            openimageio._discover_source_formats.cache_clear()

    def test_source_formats_exclude_non_image_extensions(self) -> None:
        """Do not claim ambiguous extensions or OpenImageIO pseudo-formats."""
        excluded_extensions = {
            "bw",
            "env",
            "int",
            "inta",
            "rgb",
            "sm",
            "vsm",
            "null",
            "nul",
            "term",
            "iff",
            "z",
            "zfile",
        }

        assert ThumbnailGenerator.get_supported_source_formats().isdisjoint(excluded_extensions)

    def test_source_formats_include_previous_supported_formats(self) -> None:
        previous_formats = {"png", "jpg", "jpeg", "gif", "bmp", "webp", "tiff", "tif", "tga"}

        assert previous_formats <= ThumbnailGenerator.get_supported_source_formats()
