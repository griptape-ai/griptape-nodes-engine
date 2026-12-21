"""Select the built-in image provider for the engine environment."""

import logging

from griptape_nodes.retained_mode.managers.artifact_providers.image.base_image_artifact_provider import (
    BaseImageArtifactProvider,
)
from griptape_nodes.retained_mode.managers.artifact_providers.image.image_artifact_provider import ImageArtifactProvider
from griptape_nodes.retained_mode.managers.settings import OPENIMAGEIO_BACKEND

try:
    from griptape_nodes.retained_mode.managers.artifact_providers.image.openimageio_artifact_provider import (
        OpenImageIOArtifactProvider,
    )
except ModuleNotFoundError as error:
    if error.name != "OpenImageIO":
        raise
    _OPENIMAGEIO_PROVIDER_CLASS: type[BaseImageArtifactProvider] | None = None
else:
    _OPENIMAGEIO_PROVIDER_CLASS = OpenImageIOArtifactProvider

logger = logging.getLogger("griptape_nodes")


def get_image_artifact_provider_class(backend: str) -> type[BaseImageArtifactProvider]:
    """Return the built-in provider class for the configured image processing backend.

    Selecting OpenImageIO without the optional dependency installed falls back to Pillow.
    """
    if backend.lower() != OPENIMAGEIO_BACKEND:
        return ImageArtifactProvider
    if _OPENIMAGEIO_PROVIDER_CLASS is None:
        logger.warning(
            "Attempted to use the OpenImageIO image processing backend. "
            "Failed due to OpenImageIO not being installed. Using Pillow instead."
        )
        return ImageArtifactProvider
    return _OPENIMAGEIO_PROVIDER_CLASS
