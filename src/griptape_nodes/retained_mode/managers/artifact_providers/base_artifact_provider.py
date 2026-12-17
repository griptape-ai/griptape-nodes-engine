"""Base abstract class for artifact providers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import BaseModel

from griptape_nodes.files.media_variables import MediaInfo
from griptape_nodes.retained_mode.engine import EngineScoped
from griptape_nodes.retained_mode.managers.artifact_providers.utils import (
    normalize_friendly_name_to_key,
)

if TYPE_CHECKING:
    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.managers.artifact_providers.base_artifact_preview_generator import (
        BaseArtifactPreviewGenerator,
    )
    from griptape_nodes.retained_mode.managers.artifact_providers.provider_registry import ProviderRegistry
    from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime


class WriteVettingPolicy(StrEnum):
    """How a provider wants pending writes vetted.

    Providers that gate writes declare which vetting mode they need by
    overriding ``BaseArtifactProvider.get_write_vetting_policy``. OSManager
    reads the policy up front, prepares the appropriate inputs, and then
    dispatches to the matching provider hook.
    """

    FROM_BYTES = "from_bytes"
    FROM_PATH = "from_path"


class BaseArtifactMetadata(BaseModel):
    """Base model for metadata extracted from a source artifact file.

    Subclass and add fields for each artifact type (e.g. ImageArtifactMetadata).
    """

    def to_media_info(self) -> MediaInfo:
        """Map this metadata onto the names save-path macros use. Override per artifact type."""
        return MediaInfo()


@dataclass(frozen=True)
class StagedWriteInspection:
    """What a provider found in a staged pending write: a vet refusal, and the file's media properties."""

    denial: CheckpointDenial | None = None
    media_info: MediaInfo = field(default_factory=MediaInfo)


class BaseArtifactProvider(EngineScoped, ABC):
    """Abstract base class for artifact type providers.

    Providers define how to handle specific artifact types (images, video, audio)
    including supported formats and preview generation capabilities.

    Metadata is defined as class methods for zero-cost introspection without instantiation.
    Instance attributes may hold heavyweight dependencies (e.g., PIL, ffmpeg) loaded lazily.
    """

    artifact_metadata_provider_key: ClassVar[str | None] = None

    def __init__(self, registry: ProviderRegistry, engine: Engine | None = None) -> None:
        """Initialize provider with registry reference.

        Args:
            registry: The ProviderRegistry that manages this provider
            engine: The engine this provider belongs to
        """
        super().__init__(engine)
        self._registry = registry

    @classmethod
    @abstractmethod
    def get_friendly_name(cls) -> str:
        """Human-readable name for this artifact type.

        Returns:
            The friendly name for this provider (e.g., 'Image', 'Video', 'Audio')
        """
        ...

    @classmethod
    @abstractmethod
    def get_supported_formats(cls) -> set[str]:
        """File extensions this provider handles.

        Returns:
            Set of lowercase file extensions WITHOUT leading dots (e.g., {'png', 'jpg'})
        """
        ...

    @classmethod
    def is_fallback_for_format(cls, file_format: str) -> bool:  # noqa: ARG003
        """Return whether other providers take precedence for automatic format lookup."""
        return False

    @classmethod
    def get_preview_formats(cls) -> set[str]:
        """Preview formats this provider can generate.

        Override in subclasses that support preview generation. The default
        empty set indicates this provider does not generate previews; the
        artifact manager skips preview-settings registration in that case.

        Returns:
            Set of lowercase preview format extensions WITHOUT leading dots (e.g., {'webp', 'jpg'})
        """
        return set()

    @classmethod
    def get_default_preview_generator(cls) -> str:
        """Default preview generator for this provider.

        Only valid for providers that generate previews. Callers must check
        ``get_preview_formats()`` first; calling this on a provider that
        does not generate previews raises ``NotImplementedError``.

        Returns:
            Friendly name of the default preview generator.
        """
        msg = f"{cls.__name__} does not generate previews; check get_preview_formats() before calling."
        raise NotImplementedError(msg)

    @classmethod
    def get_default_preview_format(cls) -> str:
        """Default preview format for this provider.

        Only valid for providers that generate previews. Callers must check
        ``get_preview_formats()`` first; calling this on a provider that
        does not generate previews raises ``NotImplementedError``.

        Returns:
            Default format extension WITHOUT leading dot (e.g., 'png', 'webp').
        """
        msg = f"{cls.__name__} does not generate previews; check get_preview_formats() before calling."
        raise NotImplementedError(msg)

    @classmethod
    def get_default_preview_generators(cls) -> list[type[BaseArtifactPreviewGenerator]]:
        """Get default preview generator classes for this provider.

        Only valid for providers that generate previews. Callers must check
        ``get_preview_formats()`` first; calling this on a provider that
        does not generate previews raises ``NotImplementedError``.

        Returns:
            List of default preview generator classes.
        """
        msg = f"{cls.__name__} does not generate previews; check get_preview_formats() before calling."
        raise NotImplementedError(msg)

    @classmethod
    def get_config_key_prefix(cls) -> str:
        """Get the config key prefix for this provider.

        Returns:
            Config key prefix (e.g., 'artifacts.image.preview_generation')
        """
        friendly_name = cls.get_friendly_name()
        provider_key = normalize_friendly_name_to_key(friendly_name)
        return f"artifacts.{provider_key}.preview_generation"

    @classmethod
    def get_preview_format_leaf_key(cls) -> str:
        """Get the leaf key for preview format config.

        Returns:
            The leaf key (e.g., 'preview_format')
        """
        return "preview_format"

    @classmethod
    def get_preview_generator_leaf_key(cls) -> str:
        """Get the leaf key for preview generator config.

        Returns:
            The leaf key (e.g., 'preview_generator')
        """
        return "preview_generator"

    @classmethod
    def get_preview_format_config_key(cls) -> str:
        """Get the config key for the user's selected preview format.

        Returns:
            Config key (e.g., 'artifacts.image.preview_generation.preview_format')
        """
        return f"{cls.get_config_key_prefix()}.{cls.get_preview_format_leaf_key()}"

    @classmethod
    def get_preview_generator_config_key(cls) -> str:
        """Get the config key for the user's selected preview generator.

        Returns:
            Config key (e.g., 'artifacts.image.preview_generation.preview_generator')
        """
        return f"{cls.get_config_key_prefix()}.{cls.get_preview_generator_leaf_key()}"

    async def attempt_generate_preview(  # noqa: PLR0913, PLR0917
        self,
        preview_generator_friendly_name: str,
        source_file_location: str,
        preview_format: str,
        destination_preview_directory: str,
        destination_preview_file_name: str,
        params: dict[str, Any],
    ) -> str | dict[str, str]:
        """Attempt to generate a preview using the specified preview generator.

        This method handles the complete preview generation flow:
        1. Verifies the generator is registered
        2. Validates all required parameters are provided
        3. Verifies the preview format is supported
        4. Instantiates and executes the generator

        Args:
            preview_generator_friendly_name: Friendly name of registered generator to use
            source_file_location: Path to the source artifact file
            preview_format: Target preview format
            destination_preview_directory: Directory where the preview should be saved
            destination_preview_file_name: Filename for the preview
            params: Generator-specific parameters

        Returns:
            Preview filename(s) generated by the generator.

        Raises:
            ValueError: If generator not registered, missing required params, or unsupported format
            Exception: If generator instantiation or execution fails
        """
        # FAILURE CASE: Generator not registered
        generator_class = self._registry.get_preview_generator_by_name(self.__class__, preview_generator_friendly_name)
        if generator_class is None:
            msg = f"Preview generator '{preview_generator_friendly_name}' not registered with this provider"
            raise ValueError(msg)

        # Get generator metadata
        supported_formats = generator_class.get_supported_preview_formats()

        # FAILURE CASE: Verify preview format is supported
        if preview_format not in supported_formats:
            msg = (
                f"Preview format '{preview_format}' not supported by generator "
                f"(supported: {', '.join(sorted(supported_formats))})"
            )
            raise ValueError(msg)

        # FAILURE CASE: Instantiate generator
        generator = generator_class(
            source_file_location,
            preview_format,
            destination_preview_directory,
            destination_preview_file_name,
            params,
            engine=self.engine,
        )

        # FAILURE CASE: Execute generator and get result
        result = await generator.attempt_generate_preview()

        # FAILURE CASE: Validate result is not empty dict
        if isinstance(result, dict) and len(result) == 0:
            msg = "Generator returned empty dict - must return at least one file"
            raise ValueError(msg)

        return result

    def collect_metadata_for_write(
        self,
        file_name: str,  # noqa: ARG002
        workflow: WorkflowRuntime | None,  # noqa: ARG002
    ) -> dict[str, str]:
        """Collect the metadata to embed in a file of this format, or {} to embed none.

        Runs on the event loop, so it may read engine state. Default embeds nothing.

        Args:
            file_name: Resolved filename including extension (post-macro resolution and post-policy)
            workflow: The workflow the file is written for, or None for a file written for none
        """
        return {}

    async def acollect_metadata_for_write(self, file_name: str, workflow: WorkflowRuntime | None) -> dict[str, str]:
        """Collect metadata on the event loop, with support for synchronous providers."""
        return self.collect_metadata_for_write(file_name, workflow)

    def prepare_content_for_write(self, data: bytes, file_name: str, metadata: dict[str, str]) -> bytes:  # noqa: ARG002
        """Embed `metadata` from `collect_metadata_for_write` into the file's bytes.

        Runs on a worker thread, because re-encoding a large file takes seconds. It must not read
        engine state; anything it needs comes in through `metadata`. Default returns data unchanged.

        Args:
            data: Raw file bytes
            file_name: Resolved filename including extension (post-macro resolution and post-policy)
            metadata: What `collect_metadata_for_write` returned for this file

        Returns:
            Processed bytes (or original bytes if no processing needed)
        """
        return data

    @staticmethod
    def get_write_vetting_policy() -> WriteVettingPolicy | None:
        """Return the vetting mode this provider needs, or ``None`` to opt out.

        Override in subclasses that gate writes. The default returns ``None``,
        which tells OSManager to skip vetting entirely for this format --
        neither staging nor a provider hook call happens. This keeps providers
        without a write policy (e.g. images, audio) at zero cost even when a
        policy hook is installed globally.

        Returns:
            ``WriteVettingPolicy.FROM_PATH`` when the provider needs a
            filesystem path (e.g. ffprobe on a video), ``FROM_BYTES`` when the
            provider can inspect raw bytes without touching disk, or ``None``
            to opt out.
        """
        return None

    def check_write_format_from_bytes(
        self,
        data: bytes,  # noqa: ARG002
        detected_format: str,  # noqa: ARG002
    ) -> CheckpointDenial | None:
        """Confirm the pending write's format is allowed to be written, given the raw byte buffer.

        Called by ``OSManager`` when ``get_write_vetting_policy`` returned
        ``WriteVettingPolicy.FROM_BYTES``. Providers that pick this policy
        commit to inspecting ``data`` directly (parsing headers, running an
        in-process decoder) rather than staging to disk. The default returns
        ``None`` (allow); providers overriding ``get_write_vetting_policy``
        to ``FROM_BYTES`` are expected to override this method too.

        Args:
            data: The full buffered write payload.
            detected_format: The lowercase canonical extension the provider
                returned from ``detect_format`` (e.g. ``"mp4"``).

        Returns:
            A ``CheckpointDenial`` to refuse the write (OSManager wraps it
            with the destination filename), or ``None`` to allow. Provider
            denial messages should be generic ("Codec 'h264' is not
            permitted."); the "which file" framing is added by OSManager.
        """
        return None

    def inspect_staged_write(self, source_path: str, detected_format: str) -> StagedWriteInspection:
        """Vet a staged pending write and read its media properties from the same file.

        Called by ``OSManager`` instead of ``check_write_format_from_path`` when the write is
        vetted from a path and its path template also uses ``media.*`` values. The same
        staging rules apply: read ``source_path``, don't retain or write to it.

        The default makes the two separate calls and skips the read when the vet refuses.
        Override it when the vet and the metadata come from one read of the file, so the file
        is read once (video runs ffprobe once for both).
        """
        denial = self.check_write_format_from_path(source_path, detected_format)
        if denial is not None:
            return StagedWriteInspection(denial=denial)
        return StagedWriteInspection(media_info=self.get_media_info(source_path))

    def check_write_format_from_path(
        self,
        source_path: str,  # noqa: ARG002
        detected_format: str,  # noqa: ARG002
    ) -> CheckpointDenial | None:
        """Confirm the pending write's format is allowed to be written, given a staged filesystem path.

        Called by ``OSManager`` when ``get_write_vetting_policy`` returned
        ``WriteVettingPolicy.FROM_PATH``. OSManager stages the pending bytes
        at a project-scoped temp path (via ``SAVE_TEMP_FILE``), invokes this
        hook, then truncates + deletes the staged file regardless of outcome
        -- so the provider must NOT retain the path or write to it. The
        provider is trusted to open it read-only (e.g. shell ffprobe at it).

        The default returns ``None`` (allow); providers overriding
        ``get_write_vetting_policy`` to ``FROM_PATH`` are expected to override
        this method too.

        Args:
            source_path: Absolute path to the staged bytes on disk.
            detected_format: The lowercase canonical extension the provider
                returned from ``detect_format`` (e.g. ``"mp4"``).

        Returns:
            A ``CheckpointDenial`` to refuse the write (OSManager wraps it
            with the destination filename), or ``None`` to allow. Provider
            denial messages should be generic; the "which file" framing is
            added by OSManager.
        """
        return None

    def check_read_permission(self, source_path: str) -> CheckpointDenial | None:  # noqa: ARG002
        """Ask whether reading the file at ``source_path`` is permitted.

        Override in subclasses that gate reads on media-specific properties.
        The default returns ``None`` (allow); providers without a policy pay
        no cost.

        Called by library code (via
        ``CheckArtifactReadPermissionRequest``) before it hands a file to a
        subprocess or loads it into memory. Implementations typically inspect
        the file (e.g. run ffprobe) to extract facts a policy hook cares
        about, then evaluate an ``AuthorizationCheckpoint`` via
        ``EventManager``.

        Args:
            source_path: Absolute path to the source file. The provider is
                trusted to open it read-only.

        Returns:
            A ``CheckpointDenial`` to refuse the read, or ``None`` to allow.
            Provider denial messages should be generic; the caller wraps the
            denial with any "which file" framing.
        """
        return None

    @classmethod
    def detect_format(cls, data: bytes) -> str | None:  # noqa: ARG003
        """Sniff the canonical on-disk extension for ``data`` if this provider recognizes it.

        Override in subclasses to inspect magic bytes for the formats this
        provider handles. The default implementation returns ``None`` (no
        opinion), which lets ``ArtifactManager.sniff_extension`` defer to the
        next provider.

        Args:
            data: Raw file bytes (the head of the buffer is sufficient).

        Returns:
            A lowercase canonical file extension WITHOUT a leading dot
            (e.g. ``"png"``, ``"mp4"``) when the bytes are recognized,
            otherwise ``None``.
        """
        return None

    @classmethod
    def get_media_info(cls, source_path: str) -> MediaInfo:
        """Read the media properties save-path macros use from the file at ``source_path``.

        Empty when the provider has no metadata for the file.
        """
        metadata = cls.get_artifact_metadata(source_path)
        if metadata is None:
            return MediaInfo()
        return metadata.to_media_info()

    @classmethod
    @abstractmethod
    def get_artifact_metadata(cls, source_path: str) -> BaseArtifactMetadata | None:
        """Extract metadata from the source file to store alongside the preview.

        Implement in subclasses to return format-specific metadata (e.g., image
        dimensions and channels for images). Return None if not applicable.

        Args:
            source_path: Absolute path to the source file.
        """
