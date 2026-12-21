import json
import os
import struct
from collections.abc import Generator
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import anyio
import pytest
import static_ffmpeg._add_paths
import static_ffmpeg.run
from PIL import Image, PngImagePlugin
from pydantic import ValidationError
from pytest_mock import MockerFixture
from xdg_base_dirs import xdg_data_home

from griptape_nodes.common.macro_parser import ParsedMacro
from griptape_nodes.retained_mode.engine import Engine, current_engine
from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete
from griptape_nodes.retained_mode.events.artifact_events import (
    GeneratePreviewFromDefaultsRequest,
    GeneratePreviewRequest,
    GeneratePreviewResultFailure,
    GeneratePreviewResultSuccess,
    GetArtifactProviderDetailsRequest,
    GetArtifactProviderDetailsResultFailure,
    GetArtifactProviderDetailsResultSuccess,
    GetPreviewForArtifactRequest,
    GetPreviewForArtifactResultFailure,
    GetPreviewForArtifactResultSuccess,
    GetPreviewGeneratorDetailsRequest,
    GetPreviewGeneratorDetailsResultSuccess,
    ListArtifactProvidersRequest,
    ListArtifactProvidersResultSuccess,
    PreviewGenerationPolicy,
    RegisterArtifactProviderRequest,
    RegisterArtifactProviderResultFailure,
    RegisterArtifactProviderResultSuccess,
)
from griptape_nodes.retained_mode.events.base_events import RequestPayload, ResultPayload
from griptape_nodes.retained_mode.events.config_events import SetConfigValueResultSuccess
from griptape_nodes.retained_mode.events.project_events import MacroPath
from griptape_nodes.retained_mode.managers.artifact_capture import PathOnAnotherMachine
from griptape_nodes.retained_mode.managers.artifact_manager import ArtifactManager, PreviewMetadata
from griptape_nodes.retained_mode.managers.artifact_providers import (
    BaseArtifactProvider,
    ImageArtifactProvider,
)
from griptape_nodes.retained_mode.runtime.binding import NO_WORKFLOW
from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime
from griptape_nodes.utils import ffmpeg_cache
from tests.workflow_context import unsaved_workflow_open

try:
    import OpenImageIO as oiio

    from griptape_nodes.retained_mode.managers.artifact_providers.image import openimageio_artifact_provider
except ModuleNotFoundError as error:
    if error.name != "OpenImageIO":
        raise
    oiio = None
    openimageio_artifact_provider = None

# ==================================================================================
# CRITICAL WARNING: Config Isolation for Tests
# ==================================================================================
# Tests in this file register artifact providers, which triggers config writes
# to the REAL user config files at ~/.config/griptape_nodes/
#
# To prevent test pollution of real config files, we MUST mock
# Engine.handle_request to intercept SetConfigValueRequest calls.
#
# Without this mock, running tests will write test provider configs to your
# actual config files, causing the errors you saw in the editor.
# ==================================================================================


@pytest.fixture(autouse=True)
def mock_config_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mock Engine.handle_request to prevent tests from writing to real config files.

    This fixture is autouse=True, so it applies to ALL tests in this file automatically.
    Any test that registers providers would otherwise pollute the real user config.

    ArtifactManager resolves its engine through `self.engine`, which falls back to the
    process-wide current engine when a test constructs it bare (as most tests here do).
    Patching `Engine.handle_request` at the class level intercepts every such instance's
    calls, mirroring how the old `GriptapeNodes.handle_request` classmethod patch worked.
    """
    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.events.config_events import SetConfigValueRequest

    # Store the original handle_request method
    original_handle_request = Engine.handle_request

    def selective_mock(self: Engine, request: RequestPayload, **kwargs: Any) -> ResultPayload:
        """Only mock SetConfigValueRequest, let all other requests through."""
        if isinstance(request, SetConfigValueRequest):
            # Mock config writes to prevent test pollution
            return SetConfigValueResultSuccess(result_details="Mocked config write")
        # Let all other requests go to the real handler
        return original_handle_request(self, request, **kwargs)

    monkeypatch.setattr(Engine, "handle_request", selective_mock)


def _open_workflow() -> "WorkflowRuntime":
    """The workflow `unsaved_workflow` opened, which these tests hand the preview handlers."""
    return current_engine().current_workflow()


@pytest.fixture(autouse=True)
def unsaved_workflow(engine: Engine) -> Generator[None, None, None]:
    """The default project's directories use `{workflow_dir?:/}`, which needs a workflow to resolve."""
    with unsaved_workflow_open(engine):
        yield


class TestArtifactManagerProviderForWrite:
    """Tests for ArtifactManager.provider_for_write."""

    def test_returns_none_for_unknown_extension(self, engine: Engine) -> None:
        assert engine.artifact_manager.provider_for_write("archive.xyz_unknown") is None

    def test_returns_none_for_empty_extension(self, engine: Engine) -> None:
        assert engine.artifact_manager.provider_for_write("no_extension_file") is None

    def test_returns_the_image_provider_for_png(self, engine: Engine) -> None:
        registration = engine.handle_request(RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider))

        assert isinstance(registration, RegisterArtifactProviderResultSuccess)
        assert isinstance(engine.artifact_manager.provider_for_write("output.png"), ImageArtifactProvider)


class TestArtifactManager:
    """Test ArtifactManager functionality."""

    @pytest.mark.asyncio
    async def test_init_creates_empty_providers(self) -> None:
        """Test that initialization creates empty provider collections and registers defaults."""
        from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete

        manager = ArtifactManager()

        # Initially empty
        assert isinstance(manager._registry._provider_classes, list)
        assert len(manager._registry._provider_classes) == 0

        # Trigger app initialization to register default providers
        await manager.on_app_initialization_complete(AppInitializationComplete())

        # Now default providers should be registered (Image, Video, Audio)
        assert len(manager._registry._provider_classes) == 3  # noqa: PLR2004
        assert isinstance(manager._registry._file_format_to_provider_class, dict)
        assert len(manager._registry._file_format_to_provider_class) > 0
        assert isinstance(manager._registry._provider_instances, dict)
        # Provider is registered but NOT instantiated (lazy instantiation)
        assert len(manager._registry._provider_instances) == 0

    def test_register_new_provider_success(self) -> None:
        """Test successful registration of a new provider."""

        class TestProvider(BaseArtifactProvider):
            @classmethod
            def get_friendly_name(cls) -> str:
                return "Test"

            @classmethod
            def get_supported_formats(cls) -> set[str]:
                return {"test", "tst"}

            @classmethod
            def get_preview_formats(cls) -> set[str]:
                return {"webp"}

            @classmethod
            def get_default_preview_generator(cls) -> str:
                return "Default"

            @classmethod
            def get_default_preview_format(cls) -> str:
                return "webp"

            @classmethod
            def get_default_preview_generators(cls) -> list:
                return []

        manager = ArtifactManager()
        initial_count = len(manager._registry._provider_classes)

        request = RegisterArtifactProviderRequest(provider_class=TestProvider)
        result = manager.on_handle_register_artifact_provider_request(request)

        assert isinstance(result, RegisterArtifactProviderResultSuccess)
        assert len(manager._registry._provider_classes) == initial_count + 1
        assert "test" in manager._registry._file_format_to_provider_class
        assert "tst" in manager._registry._file_format_to_provider_class

    def test_register_provider_adds_to_providers_list(self) -> None:
        """Test that registered provider class is added to _provider_classes list."""
        manager = ArtifactManager()

        # ImageArtifactProvider is not pre-registered anymore
        initial_count = len(manager._registry._provider_classes)

        request = RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider)
        result = manager.on_handle_register_artifact_provider_request(request)

        assert isinstance(result, RegisterArtifactProviderResultSuccess)
        assert len(manager._registry._provider_classes) == initial_count + 1

    def test_register_provider_maps_all_supported_formats(self) -> None:
        """Test that all supported formats are mapped to provider class."""
        manager = ArtifactManager()

        # Register ImageArtifactProvider first
        request = RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider)
        result = manager.on_handle_register_artifact_provider_request(request)
        assert isinstance(result, RegisterArtifactProviderResultSuccess)

        # Check all supported formats are mapped
        image_formats = {"png", "jpg", "jpeg", "gif", "bmp", "webp", "tiff", "tif", "tga"}
        for file_format in image_formats:
            assert file_format in manager._registry._file_format_to_provider_class
            assert len(manager._registry._file_format_to_provider_class[file_format]) == 1
            assert manager._registry._file_format_to_provider_class[file_format][0] is ImageArtifactProvider

    @pytest.mark.parametrize(
        ("file_name", "expected"),
        [("hero.png", "image"), ("HERO.JPG", "image"), ("notes.txt", None), ("no_extension", None)],
    )
    def test_artifact_kind_for_path_names_the_claiming_provider(self, file_name: str, expected: str | None) -> None:
        manager = ArtifactManager()
        manager.on_handle_register_artifact_provider_request(
            RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider)
        )

        assert manager.artifact_kind_for_path(Path("/renders") / file_name) == expected
        on_another_machine = PathOnAnotherMachine(machine="render-box", path=f"D:\\renders\\{file_name}")
        assert manager.artifact_kind_for_path(on_another_machine) == expected

    @pytest.mark.asyncio
    async def test_initialization_registers_default_providers(self) -> None:
        """Test that ArtifactManager initialization registers default providers."""
        from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete

        manager = ArtifactManager()

        # Initially empty
        assert len(manager._registry._provider_classes) == 0

        # Trigger app initialization to register default providers
        await manager.on_app_initialization_complete(AppInitializationComplete())

        # Now providers should be registered (Image, Video, Audio)
        assert len(manager._registry._provider_classes) == 3  # noqa: PLR2004
        assert "jpg" in manager._registry._file_format_to_provider_class

    @pytest.mark.asyncio
    @pytest.mark.parametrize("backend", [None, 1, "imagemagick"])
    async def test_initialization_registers_pillow_for_an_invalid_backend(self, backend: object) -> None:
        """An image_processing_backend the merged config keeps raw registers the Pillow provider."""
        from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete

        manager = ArtifactManager()
        manager.engine.config_manager.merged_config["image_processing_backend"] = backend

        await manager.on_app_initialization_complete(AppInitializationComplete())

        assert manager._registry._file_format_to_provider_class["png"] == [ImageArtifactProvider]

    def test_multiple_providers_can_handle_same_format(self) -> None:
        """Test that multiple provider classes can be registered for the same format."""

        class AlternateImageProvider(BaseArtifactProvider):
            @classmethod
            def get_friendly_name(cls) -> str:
                return "AlternateImage"

            @classmethod
            def get_supported_formats(cls) -> set[str]:
                return {"jpg", "png"}

            @classmethod
            def get_preview_formats(cls) -> set[str]:
                return {"webp"}

            @classmethod
            def get_default_preview_generator(cls) -> str:
                return "Default"

            @classmethod
            def get_default_preview_format(cls) -> str:
                return "webp"

            @classmethod
            def get_default_preview_generators(cls) -> list:
                return []

        manager = ArtifactManager()

        # Register ImageArtifactProvider first (no longer auto-registered)
        manager.on_handle_register_artifact_provider_request(
            RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider)
        )

        # Register AlternateImageProvider
        request = RegisterArtifactProviderRequest(provider_class=AlternateImageProvider)
        manager.on_handle_register_artifact_provider_request(request)

        expected_provider_count = 2
        assert len(manager._registry._provider_classes) == expected_provider_count
        assert len(manager._registry._file_format_to_provider_class["jpg"]) == expected_provider_count
        assert len(manager._registry._file_format_to_provider_class["png"]) == expected_provider_count

    def test_duplicate_friendly_name_fails_registration(self) -> None:
        """Test that registering a provider class with duplicate friendly name fails."""

        class DuplicateImageProvider(BaseArtifactProvider):
            @classmethod
            def get_friendly_name(cls) -> str:
                return "Image"

            @classmethod
            def get_supported_formats(cls) -> set[str]:
                return {"bmp"}

            @classmethod
            def get_preview_formats(cls) -> set[str]:
                return {"webp"}

            @classmethod
            def get_default_preview_generator(cls) -> str:
                return "Default"

            @classmethod
            def get_default_preview_format(cls) -> str:
                return "webp"

            @classmethod
            def get_default_preview_generators(cls) -> list:
                return []

        manager = ArtifactManager()

        # Register ImageArtifactProvider first (no longer auto-registered)
        manager.on_handle_register_artifact_provider_request(
            RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider)
        )

        # Try to register DuplicateImageProvider with same friendly name
        request = RegisterArtifactProviderRequest(provider_class=DuplicateImageProvider)
        result = manager.on_handle_register_artifact_provider_request(request)

        assert isinstance(result, RegisterArtifactProviderResultFailure)
        assert "duplicate friendly name" in str(result.result_details)
        assert "Image" in str(result.result_details)

    def test_duplicate_friendly_name_case_insensitive(self) -> None:
        """Test that friendly name duplicate detection is case-insensitive."""

        class LowercaseImageProvider(BaseArtifactProvider):
            @classmethod
            def get_friendly_name(cls) -> str:
                return "image"

            @classmethod
            def get_supported_formats(cls) -> set[str]:
                return {"bmp"}

            @classmethod
            def get_preview_formats(cls) -> set[str]:
                return {"webp"}

            @classmethod
            def get_default_preview_generator(cls) -> str:
                return "Default"

            @classmethod
            def get_default_preview_format(cls) -> str:
                return "webp"

            @classmethod
            def get_default_preview_generators(cls) -> list:
                return []

        manager = ArtifactManager()

        # Register ImageArtifactProvider first (no longer auto-registered)
        manager.on_handle_register_artifact_provider_request(
            RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider)
        )
        request = RegisterArtifactProviderRequest(provider_class=LowercaseImageProvider)

        result = manager.on_handle_register_artifact_provider_request(request)

        assert isinstance(result, RegisterArtifactProviderResultFailure)
        assert "duplicate friendly name" in str(result.result_details)

    def test_get_provider_class_by_friendly_name_case_insensitive(self) -> None:
        """Test that registry lookup is case-insensitive."""
        manager = ArtifactManager()

        # Register ImageArtifactProvider (no longer auto-registered)
        manager.on_handle_register_artifact_provider_request(
            RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider)
        )

        provider_class_lower = manager._registry.get_provider_class_by_friendly_name("image")
        provider_class_title = manager._registry.get_provider_class_by_friendly_name("Image")
        provider_class_upper = manager._registry.get_provider_class_by_friendly_name("IMAGE")
        provider_class_missing = manager._registry.get_provider_class_by_friendly_name("Video")

        assert provider_class_lower is not None
        assert provider_class_title is not None
        assert provider_class_upper is not None
        assert provider_class_lower is provider_class_title
        assert provider_class_title is provider_class_upper
        assert provider_class_lower is ImageArtifactProvider
        assert provider_class_missing is None

    def test_lazy_instantiation_creates_singleton(self) -> None:
        """Test that registry lazy instantiation creates and caches singleton."""
        manager = ArtifactManager()

        assert len(manager._registry._provider_instances) == 0

        instance1 = manager._registry.get_or_create_provider_instance(ImageArtifactProvider)
        assert isinstance(instance1, ImageArtifactProvider)
        assert len(manager._registry._provider_instances) == 1

        instance2 = manager._registry.get_or_create_provider_instance(ImageArtifactProvider)
        assert instance2 is instance1
        assert len(manager._registry._provider_instances) == 1

    def test_list_artifact_providers_returns_friendly_names(self) -> None:
        """Test that ListArtifactProvidersRequest returns list of friendly names."""
        manager = ArtifactManager()

        # Register ImageArtifactProvider (no longer auto-registered)
        manager.on_handle_register_artifact_provider_request(
            RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider)
        )
        # ImageArtifactProvider is already registered in constructor

        list_request = ListArtifactProvidersRequest()
        result = manager.on_handle_list_artifact_providers_request(list_request)

        assert isinstance(result, ListArtifactProvidersResultSuccess)
        assert len(result.friendly_names) == 1
        assert "Image" in result.friendly_names

    def test_get_artifact_provider_details_success(self) -> None:
        """Test that GetArtifactProviderDetailsRequest returns provider details."""
        manager = ArtifactManager()

        # Register ImageArtifactProvider (no longer auto-registered)
        manager.on_handle_register_artifact_provider_request(
            RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider)
        )

        details_request = GetArtifactProviderDetailsRequest(friendly_name="image")
        result = manager.on_handle_get_artifact_provider_details_request(details_request)

        assert isinstance(result, GetArtifactProviderDetailsResultSuccess)
        assert result.friendly_name == "Image"
        assert "jpg" in result.supported_formats
        assert "png" in result.supported_formats
        assert "webp" in result.preview_formats

    def test_get_artifact_provider_details_not_found(self) -> None:
        """Test that GetArtifactProviderDetailsRequest fails when provider not found."""
        manager = ArtifactManager()

        details_request = GetArtifactProviderDetailsRequest(friendly_name="Video")
        result = manager.on_handle_get_artifact_provider_details_request(details_request)

        assert isinstance(result, GetArtifactProviderDetailsResultFailure)
        assert "provider not found" in str(result.result_details)
        assert "Video" in str(result.result_details)


class TestPermissionDispatch:
    """ArtifactManager routes write/read permission checks through the matching provider.

    A provider is looked up by format (bytes for writes, extension for reads);
    the provider's hook decides. Unknown format / unknown extension falls
    through to allow so callers don't need to special-case unregistered types.
    """

    _PROBE_FORMAT = "probe"

    def _make_probe_provider_class(  # noqa: ANN202
        self,
        denial_for_write_from_bytes=None,  # noqa: ANN001
        denial_for_write_from_path=None,  # noqa: ANN001
        denial_for_read=None,  # noqa: ANN001
        write_vetting_policy=None,  # noqa: ANN001
    ):
        from griptape_nodes.retained_mode.managers.artifact_providers.base_artifact_provider import (
            BaseArtifactMetadata,
            BaseArtifactProvider,
        )

        probe_format = self._PROBE_FORMAT
        declared_policy = write_vetting_policy

        class _ProbeProvider(BaseArtifactProvider):
            calls: list[tuple[str, object]] = []  # noqa: RUF012

            @classmethod
            def get_friendly_name(cls) -> str:
                return "Probe"

            @classmethod
            def get_supported_formats(cls) -> set[str]:
                return {probe_format}

            @classmethod
            def get_artifact_metadata(cls, source_path: str) -> BaseArtifactMetadata | None:  # noqa: ARG003
                return None

            @staticmethod
            def get_write_vetting_policy():  # noqa: ANN205
                return declared_policy

            def check_write_format_from_bytes(self, data, detected_format):  # noqa: ANN001, ANN202, ARG002
                self.__class__.calls.append(("write_from_bytes", detected_format))
                return denial_for_write_from_bytes

            def check_write_format_from_path(self, source_path, detected_format):  # noqa: ANN001, ANN202, ARG002
                self.__class__.calls.append(("write_from_path", detected_format))
                return denial_for_write_from_path

            def check_read_permission(self, source_path):  # noqa: ANN001, ANN202
                self.__class__.calls.append(("read", source_path))
                return denial_for_read

        return _ProbeProvider

    def _register(self, manager: ArtifactManager, provider_class: type) -> None:
        result = manager.on_handle_register_artifact_provider_request(
            RegisterArtifactProviderRequest(provider_class=provider_class)
        )
        assert isinstance(result, RegisterArtifactProviderResultSuccess)

    def test_get_write_vetting_policy_reflects_provider(self) -> None:
        from griptape_nodes.retained_mode.managers.artifact_providers.base_artifact_provider import WriteVettingPolicy

        probe_cls = self._make_probe_provider_class(write_vetting_policy=WriteVettingPolicy.FROM_PATH)
        manager = ArtifactManager()
        self._register(manager, probe_cls)

        assert manager.get_write_vetting_policy(self._PROBE_FORMAT) is WriteVettingPolicy.FROM_PATH

    def test_get_write_vetting_policy_none_when_no_provider(self) -> None:
        manager = ArtifactManager()
        assert manager.get_write_vetting_policy("unregistered") is None

    def test_check_write_format_from_bytes_dispatches_to_provider_by_format(self) -> None:
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        expected_denial = CheckpointDenial(failures=(CheckpointFailure(detail="probe format is disallowed"),))
        probe_cls = self._make_probe_provider_class(denial_for_write_from_bytes=expected_denial)
        manager = ArtifactManager()
        self._register(manager, probe_cls)

        denial = manager.check_write_format_from_bytes(b"any bytes", self._PROBE_FORMAT)

        assert denial is expected_denial
        assert probe_cls.calls == [("write_from_bytes", self._PROBE_FORMAT)]

    def test_check_write_format_from_path_dispatches_to_provider_by_format(self) -> None:
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        expected_denial = CheckpointDenial(failures=(CheckpointFailure(detail="probe format is disallowed"),))
        probe_cls = self._make_probe_provider_class(denial_for_write_from_path=expected_denial)
        manager = ArtifactManager()
        self._register(manager, probe_cls)

        denial = manager.check_write_format_from_path("/tmp/staged.probe", self._PROBE_FORMAT)  # noqa: S108

        assert denial is expected_denial
        assert probe_cls.calls == [("write_from_path", self._PROBE_FORMAT)]

    def test_check_write_format_from_bytes_no_provider_falls_through(self) -> None:
        # An unregistered format must not raise or reach any provider -- it's
        # not the ArtifactManager's job to know every possible extension.
        manager = ArtifactManager()

        assert manager.check_write_format_from_bytes(b"data", "unregistered") is None

    def test_check_write_format_from_path_no_provider_falls_through(self) -> None:
        manager = ArtifactManager()

        assert manager.check_write_format_from_path("/tmp/nothing.dat", "unregistered") is None  # noqa: S108

    def test_check_read_permission_dispatches_by_extension(self) -> None:
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        expected_denial = CheckpointDenial(failures=(CheckpointFailure(detail="probe reads are locked"),))
        probe_cls = self._make_probe_provider_class(denial_for_read=expected_denial)
        manager = ArtifactManager()
        self._register(manager, probe_cls)

        denial = manager.check_read_permission(f"/some/file.{self._PROBE_FORMAT}")

        assert denial is expected_denial
        # The provider is called with the same path the manager was given,
        # verbatim -- provider does its own inspection (e.g. ffprobe).
        assert probe_cls.calls == [("read", f"/some/file.{self._PROBE_FORMAT}")]

    def test_check_read_permission_unknown_extension_falls_through(self) -> None:
        manager = ArtifactManager()
        assert manager.check_read_permission("/some/file.unregistered") is None

    def test_check_read_permission_no_extension_falls_through(self) -> None:
        # A path with no extension cannot be routed to any provider; allow
        # rather than raising so path-less inputs don't crash the check.
        manager = ArtifactManager()
        assert manager.check_read_permission("/some/file_without_ext") is None


class TestExtractArtifactMetadata:
    """extract_artifact_metadata resolves the provider by extension and returns its metadata as a dict."""

    _PROBE_FORMAT = "probe"

    def _make_probe_provider_class(self, metadata=None):  # noqa: ANN001, ANN202
        from griptape_nodes.retained_mode.managers.artifact_providers.base_artifact_provider import (
            BaseArtifactMetadata,
            BaseArtifactProvider,
        )

        probe_format = self._PROBE_FORMAT

        class _ProbeProvider(BaseArtifactProvider):
            @classmethod
            def get_friendly_name(cls) -> str:
                return "Probe"

            @classmethod
            def get_supported_formats(cls) -> set[str]:
                return {probe_format}

            @classmethod
            def get_artifact_metadata(cls, source_path: str) -> BaseArtifactMetadata | None:  # noqa: ARG003
                return metadata

        return _ProbeProvider

    def _register(self, manager: ArtifactManager, provider_class: type) -> None:
        result = manager.on_handle_register_artifact_provider_request(
            RegisterArtifactProviderRequest(provider_class=provider_class)
        )
        assert isinstance(result, RegisterArtifactProviderResultSuccess)

    @pytest.mark.asyncio
    async def test_returns_provider_metadata_as_dict(self) -> None:
        from griptape_nodes.retained_mode.managers.artifact_providers.base_artifact_provider import (
            BaseArtifactMetadata,
        )

        class _ProbeMetadata(BaseArtifactMetadata):
            codec: str = "prores"
            width: int = 1920

        probe_cls = self._make_probe_provider_class(metadata=_ProbeMetadata())
        manager = ArtifactManager()
        self._register(manager, probe_cls)

        result = await manager.extract_artifact_metadata(f"/some/clip.{self._PROBE_FORMAT}")

        assert result == {"codec": "prores", "width": 1920}

    @pytest.mark.asyncio
    async def test_unknown_extension_returns_none(self) -> None:
        manager = ArtifactManager()
        assert await manager.extract_artifact_metadata("/some/clip.unregistered") is None

    @pytest.mark.asyncio
    async def test_no_extension_returns_none(self) -> None:
        manager = ArtifactManager()
        assert await manager.extract_artifact_metadata("/some/file_without_ext") is None

    @pytest.mark.asyncio
    async def test_provider_returning_none_metadata_returns_none(self) -> None:
        probe_cls = self._make_probe_provider_class(metadata=None)
        manager = ArtifactManager()
        self._register(manager, probe_cls)

        assert await manager.extract_artifact_metadata(f"/some/clip.{self._PROBE_FORMAT}") is None


class TestCheckArtifactReadPermissionHandler:
    """The request-based read-permission check.

    Library code sends this instead of importing a provider directly, so it
    stays media-agnostic. The handler wraps ``check_read_permission`` and
    returns the denial (if any) on the Success payload.
    """

    def test_empty_path_returns_failure(self) -> None:
        from griptape_nodes.retained_mode.events.artifact_events import (
            CheckArtifactReadPermissionRequest,
            CheckArtifactReadPermissionResultFailure,
        )

        manager = ArtifactManager()
        result = manager.on_check_artifact_read_permission_request(CheckArtifactReadPermissionRequest(source_path=""))

        assert isinstance(result, CheckArtifactReadPermissionResultFailure)
        assert "no source path" in str(result.result_details)

    def test_no_provider_returns_success_with_no_denial(self) -> None:
        # Unregistered extension: allow. The handler must NOT return Failure --
        # the request itself is well-formed; the answer is just "not gated".
        from griptape_nodes.retained_mode.events.artifact_events import (
            CheckArtifactReadPermissionRequest,
            CheckArtifactReadPermissionResultSuccess,
        )

        manager = ArtifactManager()
        result = manager.on_check_artifact_read_permission_request(
            CheckArtifactReadPermissionRequest(source_path="/x/y.unregistered")
        )

        assert isinstance(result, CheckArtifactReadPermissionResultSuccess)
        assert result.denial is None

    def test_denial_is_threaded_through_success_payload(self) -> None:
        from griptape_nodes.retained_mode.events.artifact_events import (
            CheckArtifactReadPermissionRequest,
            CheckArtifactReadPermissionResultSuccess,
        )
        from griptape_nodes.retained_mode.managers.artifact_providers.base_artifact_provider import (
            BaseArtifactMetadata,
            BaseArtifactProvider,
        )
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        expected_denial = CheckpointDenial(
            failures=(CheckpointFailure(detail="You are not licensed for probe reads."),)
        )

        class _DenyProvider(BaseArtifactProvider):
            @classmethod
            def get_friendly_name(cls) -> str:
                return "Deny"

            @classmethod
            def get_supported_formats(cls) -> set[str]:
                return {"deny"}

            @classmethod
            def get_artifact_metadata(cls, source_path: str) -> BaseArtifactMetadata | None:  # noqa: ARG003
                return None

            def check_read_permission(self, source_path):  # noqa: ANN001, ANN202, ARG002
                return expected_denial

        manager = ArtifactManager()
        register_result = manager.on_handle_register_artifact_provider_request(
            RegisterArtifactProviderRequest(provider_class=_DenyProvider)
        )
        assert isinstance(register_result, RegisterArtifactProviderResultSuccess)

        result = manager.on_check_artifact_read_permission_request(
            CheckArtifactReadPermissionRequest(source_path="/x/y.deny")
        )

        assert isinstance(result, CheckArtifactReadPermissionResultSuccess)
        assert result.denial is expected_denial
        # The result_details includes the denial's reason so callers logging
        # the result get useful text without inspecting the payload.
        assert "probe reads" in str(result.result_details)


class TestGeneratePreview:
    """Tests for preview generation functionality."""

    @pytest.fixture
    def mock_project(self, tmp_path: Path, engine: Engine) -> None:
        """Set up a real project in ProjectManager with tmp_path as workspace."""
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.retained_mode.managers.project_manager import ProjectInfo

        # Get ProjectManager singleton
        project_manager = engine.project_manager

        # Parse macros for the template
        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        situation_schemas = project_manager._parse_situation_macros(DEFAULT_PROJECT_TEMPLATE.situations, validation)
        directory_schemas = project_manager._parse_directory_macros(DEFAULT_PROJECT_TEMPLATE.directories, validation)

        # Create ProjectInfo with tmp_path as workspace
        project_info = ProjectInfo(
            project_id="test_project",
            project_file_path=tmp_path / "project.yml",
            project_base_dir=tmp_path,
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=validation,
            parsed_situation_schemas=situation_schemas,
            parsed_directory_schemas=directory_schemas,
        )

        # Load the project into ProjectManager
        project_manager._successfully_loaded_project_templates["test_project"] = project_info
        project_manager._current_project_id = "test_project"

    @pytest.fixture
    def test_image_path(self, tmp_path: Path) -> Path:
        """Create a real test image file for preview generation.

        Returns:
            Path to a 100x100 JPEG test image with known properties
        """
        image_path = tmp_path / "test_source.jpg"

        # Create a simple test image (100x100 red square)
        img = Image.new("RGB", (100, 100), color="red")
        img.save(str(image_path), format="JPEG")

        return image_path

    @pytest.fixture
    def test_macro_path(self, test_image_path: Path) -> MacroPath:
        """Create MacroPath for test image."""
        parsed_macro = ParsedMacro(str(test_image_path))
        return MacroPath(parsed_macro=parsed_macro, variables={})

    @pytest.fixture
    def artifact_manager(self, mock_project: None, tmp_path: Path, engine: Engine) -> ArtifactManager:  # noqa: ARG002
        """Create ArtifactManager instance with ImageArtifactProvider registered."""
        manager = ArtifactManager()
        # Register ImageArtifactProvider (no longer auto-registered)
        request = RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider)
        manager.on_handle_register_artifact_provider_request(request)
        # Set workspace_path after provider registration since registration triggers load_configs()
        engine.config_manager.workspace_path = tmp_path
        return manager

    @pytest.mark.asyncio
    async def test_generate_preview_without_metadata_success(
        self, artifact_manager: ArtifactManager, test_macro_path: MacroPath, test_image_path: Path
    ) -> None:
        """Test generating preview without metadata."""
        request = GeneratePreviewRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            format=None,
            generate_preview_metadata_json=False,
            preview_generator_parameters={"max_width": 50, "max_height": 50},
        )

        result = await artifact_manager.on_handle_generate_preview_request(request, _open_workflow())

        assert isinstance(result, GeneratePreviewResultSuccess)

        # Verify preview file exists
        preview_dir = test_image_path.parent / ".griptape-nodes-previews"
        preview_path = preview_dir / f"{test_image_path.name}.webp"
        assert preview_path.exists()

        # Verify preview dimensions
        with Image.open(str(preview_path)) as preview_img:
            assert preview_img.width <= 50  # noqa: PLR2004
            assert preview_img.height <= 50  # noqa: PLR2004

        # Verify no metadata file
        metadata_path = anyio.Path(str(preview_path) + ".json")
        assert not await metadata_path.exists()

    @pytest.mark.asyncio
    async def test_generate_preview_with_metadata_success(
        self, artifact_manager: ArtifactManager, test_macro_path: MacroPath, test_image_path: Path
    ) -> None:
        """Test generating preview with metadata."""
        request = GeneratePreviewRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            format=None,
            generate_preview_metadata_json=True,
            preview_generator_parameters={"max_width": 50, "max_height": 50},
        )

        result = await artifact_manager.on_handle_generate_preview_request(request, _open_workflow())

        assert isinstance(result, GeneratePreviewResultSuccess)

        # Verify preview file exists
        preview_dir = test_image_path.parent / ".griptape-nodes-previews"
        preview_path = preview_dir / f"{test_image_path.name}.webp"
        assert preview_path.exists()

        # Verify metadata file exists (named after source file, not preview)
        metadata_path = preview_dir / f"{test_image_path.name}.json"
        assert metadata_path.exists()

        # Verify metadata contents
        with metadata_path.open() as f:
            metadata_dict = json.load(f)

        assert "version" in metadata_dict
        assert "source_macro_path" in metadata_dict
        assert "source_file_size" in metadata_dict
        assert "source_file_modified_time" in metadata_dict
        assert "preview_file_names" in metadata_dict
        assert "preview_generator_name" in metadata_dict
        assert "preview_generator_parameters" in metadata_dict

        # Verify metadata values match source file
        source_stat = await anyio.Path(test_image_path).stat()
        assert metadata_dict["source_file_size"] == source_stat.st_size
        assert metadata_dict["source_file_modified_time"] == source_stat.st_mtime
        assert metadata_dict["preview_file_names"] == f"{test_image_path.name}.webp"
        assert metadata_dict["preview_generator_name"] == "Standard Thumbnail Generation"
        assert metadata_dict["preview_generator_parameters"] == {"max_width": 50, "max_height": 50}
        assert metadata_dict["version"] == PreviewMetadata.LATEST_SCHEMA_VERSION

    @pytest.mark.asyncio
    async def test_generate_preview_source_file_not_found(
        self, artifact_manager: ArtifactManager, tmp_path: Path
    ) -> None:
        """Test generating preview for non-existent file."""
        nonexistent_path = tmp_path / "nonexistent.jpg"
        parsed_macro = ParsedMacro(str(nonexistent_path))
        macro_path = MacroPath(parsed_macro=parsed_macro, variables={})

        request = GeneratePreviewRequest(
            macro_path=macro_path,
            artifact_provider_name="Image",
            format=None,
            generate_preview_metadata_json=False,
            preview_generator_parameters={"max_width": 50, "max_height": 50},
        )

        result = await artifact_manager.on_handle_generate_preview_request(request, _open_workflow())

        assert isinstance(result, GeneratePreviewResultFailure)
        assert "file not found" in str(result.result_details).lower()

    @pytest.mark.asyncio
    async def test_generate_preview_unsupported_format(self, artifact_manager: ArtifactManager, tmp_path: Path) -> None:
        """Test generating preview for unsupported format."""
        # Create a .txt file
        txt_path = tmp_path / "test.txt"
        txt_path.write_text("This is not an image")

        parsed_macro = ParsedMacro(str(txt_path))
        macro_path = MacroPath(parsed_macro=parsed_macro, variables={})

        request = GeneratePreviewRequest(
            macro_path=macro_path,
            artifact_provider_name="Image",
            format=None,
            generate_preview_metadata_json=False,
            preview_generator_parameters={"max_width": 50, "max_height": 50},
        )

        result = await artifact_manager.on_handle_generate_preview_request(request, _open_workflow())

        assert isinstance(result, GeneratePreviewResultFailure)
        assert "provider" in str(result.result_details).lower() or "format" in str(result.result_details).lower()

    @pytest.mark.asyncio
    async def test_generate_preview_custom_dimensions(
        self, artifact_manager: ArtifactManager, test_macro_path: MacroPath, test_image_path: Path
    ) -> None:
        """Test generating preview with custom dimensions."""
        request = GeneratePreviewRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            format=None,
            generate_preview_metadata_json=False,
            preview_generator_parameters={"max_width": 30, "max_height": 40},
        )

        result = await artifact_manager.on_handle_generate_preview_request(request, _open_workflow())

        assert isinstance(result, GeneratePreviewResultSuccess)

        # Verify preview dimensions respect constraints
        preview_dir = test_image_path.parent / ".griptape-nodes-previews"
        preview_path = preview_dir / f"{test_image_path.name}.webp"

        with Image.open(str(preview_path)) as preview_img:
            assert preview_img.width <= 30  # noqa: PLR2004
            assert preview_img.height <= 40  # noqa: PLR2004
            # Verify aspect ratio preserved (source is 100x100, so should be square)
            assert preview_img.width == preview_img.height

    @pytest.mark.asyncio
    async def test_generate_preview_specific_format(
        self, artifact_manager: ArtifactManager, test_macro_path: MacroPath, test_image_path: Path
    ) -> None:
        """Test generating preview with specific format."""
        request = GeneratePreviewRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            format="webp",
            generate_preview_metadata_json=True,
            preview_generator_parameters={"max_width": 50, "max_height": 50},
        )

        result = await artifact_manager.on_handle_generate_preview_request(request, _open_workflow())

        assert isinstance(result, GeneratePreviewResultSuccess)

        # Verify preview file has correct extension
        preview_dir = test_image_path.parent / ".griptape-nodes-previews"
        preview_path = preview_dir / f"{test_image_path.name}.webp"
        assert preview_path.exists()

        # Verify metadata has correct extension (named after source file)
        metadata_path = preview_dir / f"{test_image_path.name}.json"
        with metadata_path.open() as f:
            metadata_dict = json.load(f)
        assert metadata_dict["preview_file_names"] == f"{test_image_path.name}.webp"

    @pytest.mark.asyncio
    async def test_generate_preview_specific_generator(
        self, artifact_manager: ArtifactManager, test_macro_path: MacroPath, test_image_path: Path
    ) -> None:
        """Test generating preview with specific generator."""
        request = GeneratePreviewRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            format=None,
            preview_generator_name="Standard Thumbnail Generation",
            generate_preview_metadata_json=False,
            preview_generator_parameters={"max_width": 50, "max_height": 50},
        )

        result = await artifact_manager.on_handle_generate_preview_request(request, _open_workflow())

        assert isinstance(result, GeneratePreviewResultSuccess)

        # Verify preview was created
        preview_dir = test_image_path.parent / ".griptape-nodes-previews"
        preview_path = preview_dir / f"{test_image_path.name}.webp"
        assert preview_path.exists()

    @pytest.mark.asyncio
    async def test_generate_preview_metadata_serialization_preserves_structure(
        self, artifact_manager: ArtifactManager, test_macro_path: MacroPath, test_image_path: Path
    ) -> None:
        """Test that metadata can be deserialized back to PreviewMetadata."""
        request = GeneratePreviewRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            format=None,
            generate_preview_metadata_json=True,
            preview_generator_parameters={"max_width": 50, "max_height": 50},
        )

        result = await artifact_manager.on_handle_generate_preview_request(request, _open_workflow())

        assert isinstance(result, GeneratePreviewResultSuccess)

        # Read metadata and deserialize with Pydantic
        preview_dir = test_image_path.parent / ".griptape-nodes-previews"
        # Metadata is named after source file, not preview
        metadata_path = preview_dir / f"{test_image_path.name}.json"

        with metadata_path.open() as f:
            metadata_dict = json.load(f)

        # Verify can deserialize to PreviewMetadata using Pydantic
        metadata = PreviewMetadata.model_validate(metadata_dict)

        assert metadata.version == PreviewMetadata.LATEST_SCHEMA_VERSION
        assert metadata.source_macro_path == str(test_image_path)
        assert metadata.source_file_size > 0
        assert metadata.source_file_modified_time > 0
        assert metadata.preview_file_names == f"{test_image_path.name}.webp"
        assert metadata.preview_generator_name == "Standard Thumbnail Generation"
        assert isinstance(metadata.preview_generator_parameters, dict)

    @pytest.mark.asyncio
    async def test_generator_exception_returns_failure(
        self, artifact_manager: ArtifactManager, test_macro_path: MacroPath
    ) -> None:
        """A generator that raises produces a failure result, not an unhandled error."""
        from unittest.mock import AsyncMock

        request = GeneratePreviewRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            generate_preview_metadata_json=True,
            preview_generator_parameters={"max_width": 50, "max_height": 50},
        )
        with patch.object(
            ImageArtifactProvider,
            "attempt_generate_preview",
            new=AsyncMock(side_effect=RuntimeError("codec exploded")),
        ):
            result = await artifact_manager.on_handle_generate_preview_request(request, _open_workflow())

        assert isinstance(result, GeneratePreviewResultFailure)
        assert "codec exploded" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_source_vanishing_mid_generation_keeps_preview(
        self, artifact_manager: ArtifactManager, test_macro_path: MacroPath, test_image_path: Path
    ) -> None:
        """A source deleted while its preview renders keeps the generated preview.

        The post-generation verification stat can't run against a vanished file;
        the loop keeps what it produced rather than failing a completed generation.
        """
        generation_calls = 0
        original = ImageArtifactProvider.attempt_generate_preview

        async def generate_then_delete_source(provider_self: ImageArtifactProvider, **kwargs: object) -> object:
            nonlocal generation_calls
            generation_calls += 1
            result = await original(provider_self, **kwargs)  # type: ignore[arg-type]
            await anyio.Path(test_image_path).unlink()
            return result

        request = GeneratePreviewRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            generate_preview_metadata_json=True,
            preview_generator_parameters={"max_width": 50, "max_height": 50},
        )
        with patch.object(ImageArtifactProvider, "attempt_generate_preview", generate_then_delete_source):
            result = await artifact_manager.on_handle_generate_preview_request(request, _open_workflow())

        assert isinstance(result, GeneratePreviewResultSuccess)
        assert generation_calls == 1

    @pytest.mark.asyncio
    async def test_source_changed_mid_generation_retries_once(
        self, artifact_manager: ArtifactManager, test_macro_path: MacroPath, test_image_path: Path
    ) -> None:
        """A source edited while its preview renders triggers exactly one retry.

        The first attempt's preview depicts old content; the retry re-stats and
        regenerates, so the recorded metadata matches the file actually on disk.
        """
        generation_calls = 0
        original = ImageArtifactProvider.attempt_generate_preview

        async def generate_then_mutate_source(provider_self: ImageArtifactProvider, **kwargs: object) -> object:
            nonlocal generation_calls
            generation_calls += 1
            result = await original(provider_self, **kwargs)  # type: ignore[arg-type]
            if generation_calls == 1:
                with test_image_path.open("ab") as f:
                    f.write(b"changed while the preview was rendering")
            return result

        request = GeneratePreviewRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            generate_preview_metadata_json=True,
            preview_generator_parameters={"max_width": 50, "max_height": 50},
        )
        with patch.object(ImageArtifactProvider, "attempt_generate_preview", generate_then_mutate_source):
            result = await artifact_manager.on_handle_generate_preview_request(request, _open_workflow())

        assert isinstance(result, GeneratePreviewResultSuccess)
        assert generation_calls == 2  # noqa: PLR2004
        metadata_path = test_image_path.parent / ".griptape-nodes-previews" / f"{test_image_path.name}.json"
        metadata = json.loads(await anyio.Path(metadata_path).read_text())
        # The retry's pre-generation stat matches the final on-disk file: fresh.
        source_stat = await anyio.Path(test_image_path).stat()
        assert metadata["source_file_size"] == source_stat.st_size

    @pytest.mark.asyncio
    async def test_same_size_rewrite_mid_generation_retries(
        self, artifact_manager: ArtifactManager, test_macro_path: MacroPath, test_image_path: Path
    ) -> None:
        """A same-size in-place rewrite during generation still triggers the retry.

        The verify compares mtime exactly: a tolerant compare would make this
        rewrite invisible (size unchanged, mtime within the drift window), and the
        staleness check is blind to it for the same reason — this loop is the only
        place it can be caught.
        """
        import os

        generation_calls = 0
        original = ImageArtifactProvider.attempt_generate_preview

        async def generate_then_rewrite_same_size(provider_self: ImageArtifactProvider, **kwargs: object) -> object:
            nonlocal generation_calls
            generation_calls += 1
            result = await original(provider_self, **kwargs)  # type: ignore[arg-type]
            if generation_calls == 1:
                # Rewrite in place: same byte count, mtime nudged by less than the
                # staleness tolerance window — the shape of a re-rendered frame.
                source_stat = await anyio.Path(test_image_path).stat()
                content = await anyio.Path(test_image_path).read_bytes()
                await anyio.Path(test_image_path).write_bytes(content)
                os.utime(test_image_path, (source_stat.st_atime, source_stat.st_mtime + 0.5))
            return result

        request = GeneratePreviewRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            generate_preview_metadata_json=True,
            preview_generator_parameters={"max_width": 50, "max_height": 50},
        )
        with patch.object(ImageArtifactProvider, "attempt_generate_preview", generate_then_rewrite_same_size):
            result = await artifact_manager.on_handle_generate_preview_request(request, _open_workflow())

        assert isinstance(result, GeneratePreviewResultSuccess)
        assert generation_calls == 2  # noqa: PLR2004

    @pytest.mark.asyncio
    async def test_source_still_changing_stops_after_two_attempts(
        self,
        artifact_manager: ArtifactManager,
        test_macro_path: MacroPath,
        test_image_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A source that keeps changing (e.g. a render mid-write) does not spin us.

        Exactly two attempts run; the recorded stat mismatches the on-disk file,
        which is what makes the next request judge the preview stale and heal.
        """
        import logging

        generation_calls = 0
        original = ImageArtifactProvider.attempt_generate_preview

        async def generate_always_mutating_source(provider_self: ImageArtifactProvider, **kwargs: object) -> object:
            nonlocal generation_calls
            generation_calls += 1
            result = await original(provider_self, **kwargs)  # type: ignore[arg-type]
            with test_image_path.open("ab") as f:
                f.write(b"still changing")
            return result

        request = GeneratePreviewRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            generate_preview_metadata_json=True,
            preview_generator_parameters={"max_width": 50, "max_height": 50},
        )
        with (
            patch.object(ImageArtifactProvider, "attempt_generate_preview", generate_always_mutating_source),
            caplog.at_level(logging.INFO, logger="griptape_nodes"),
        ):
            result = await artifact_manager.on_handle_generate_preview_request(request, _open_workflow())

        assert isinstance(result, GeneratePreviewResultSuccess)
        assert generation_calls == 2  # noqa: PLR2004
        assert any("still changing" in record.message for record in caplog.records)
        metadata_path = test_image_path.parent / ".griptape-nodes-previews" / f"{test_image_path.name}.json"
        metadata = json.loads(await anyio.Path(metadata_path).read_text())
        # Deliberately stale: the next preview request will regenerate.
        source_stat = await anyio.Path(test_image_path).stat()
        assert metadata["source_file_size"] != source_stat.st_size


class TestPreviewMetadataDoesNotCreateSidecar:
    """Tests that preview metadata JSON files do not trigger sidecar creation.

    When a preview is generated with metadata, the metadata JSON file is written
    to .griptape-nodes-previews/ via WriteFileRequest. That request must NOT
    pass file_metadata, otherwise write_sidecar() creates a redundant sidecar
    in .griptape-nodes-metadata/ with a nested .griptape-nodes-previews/ directory
    and .json.json double extensions.
    """

    @pytest.fixture
    def mock_project(self, tmp_path: Path, engine: Engine) -> None:
        """Set up a real project in ProjectManager with tmp_path as workspace."""
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.retained_mode.managers.project_manager import ProjectInfo

        project_manager = engine.project_manager

        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        situation_schemas = project_manager._parse_situation_macros(DEFAULT_PROJECT_TEMPLATE.situations, validation)
        directory_schemas = project_manager._parse_directory_macros(DEFAULT_PROJECT_TEMPLATE.directories, validation)

        project_info = ProjectInfo(
            project_id="test_project",
            project_file_path=tmp_path / "project.yml",
            project_base_dir=tmp_path,
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=validation,
            parsed_situation_schemas=situation_schemas,
            parsed_directory_schemas=directory_schemas,
        )

        project_manager._successfully_loaded_project_templates["test_project"] = project_info
        project_manager._current_project_id = "test_project"

    @pytest.fixture
    def test_image_path(self, tmp_path: Path) -> Path:
        """Create a real test image file."""
        image_path = tmp_path / "test_source.jpg"
        img = Image.new("RGB", (100, 100), color="red")
        img.save(str(image_path), format="JPEG")
        return image_path

    @pytest.fixture
    def test_macro_path(self, test_image_path: Path) -> MacroPath:
        """Create MacroPath for test image."""
        parsed_macro = ParsedMacro(str(test_image_path))
        return MacroPath(parsed_macro=parsed_macro, variables={})

    @pytest.fixture
    def artifact_manager(self, mock_project: None, tmp_path: Path, engine: Engine) -> ArtifactManager:  # noqa: ARG002
        """Create ArtifactManager instance with ImageArtifactProvider registered."""
        manager = ArtifactManager()
        request = RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider)
        manager.on_handle_register_artifact_provider_request(request)
        engine.config_manager.workspace_path = tmp_path
        return manager

    @pytest.mark.asyncio
    async def test_no_sidecar_created_for_preview_metadata_json(
        self, artifact_manager: ArtifactManager, test_macro_path: MacroPath, tmp_path: Path
    ) -> None:
        """Test that generating a preview with metadata does not create a sidecar for the metadata JSON."""
        request = GeneratePreviewRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            format=None,
            generate_preview_metadata_json=True,
            preview_generator_parameters={"max_width": 50, "max_height": 50},
        )

        result = await artifact_manager.on_handle_generate_preview_request(request, _open_workflow())
        assert isinstance(result, GeneratePreviewResultSuccess)

        metadata_dir = anyio.Path(tmp_path / ".griptape-nodes-metadata")
        if await metadata_dir.exists():
            sidecar_files = [f async for f in metadata_dir.rglob("*") if await f.is_file()]
            assert sidecar_files == [], (
                f"Sidecar files were created in .griptape-nodes-metadata/ for preview metadata: {sidecar_files}"
            )

    @pytest.mark.asyncio
    async def test_no_nested_previews_dir_in_metadata(
        self, artifact_manager: ArtifactManager, test_macro_path: MacroPath, tmp_path: Path
    ) -> None:
        """Test that .griptape-nodes-metadata/ does not contain a nested .griptape-nodes-previews/ dir."""
        request = GeneratePreviewRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            format=None,
            generate_preview_metadata_json=True,
            preview_generator_parameters={"max_width": 50, "max_height": 50},
        )

        result = await artifact_manager.on_handle_generate_preview_request(request, _open_workflow())
        assert isinstance(result, GeneratePreviewResultSuccess)

        nested_previews = anyio.Path(tmp_path / ".griptape-nodes-metadata" / ".griptape-nodes-previews")
        assert not await nested_previews.exists(), (
            ".griptape-nodes-previews/ was nested inside .griptape-nodes-metadata/"
        )

    @pytest.mark.asyncio
    async def test_no_double_json_extension_files(
        self, artifact_manager: ArtifactManager, test_macro_path: MacroPath, tmp_path: Path
    ) -> None:
        """Test that no .json.json files are created anywhere in the project."""
        request = GeneratePreviewRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            format=None,
            generate_preview_metadata_json=True,
            preview_generator_parameters={"max_width": 50, "max_height": 50},
        )

        result = await artifact_manager.on_handle_generate_preview_request(request, _open_workflow())
        assert isinstance(result, GeneratePreviewResultSuccess)

        double_json_files = [f async for f in anyio.Path(tmp_path).rglob("*.json.json")]
        assert double_json_files == [], f"Files with .json.json double extension were created: {double_json_files}"


class TestGetPreviewForArtifact:
    """Tests for preview retrieval functionality."""

    @pytest.fixture
    def mock_project(self, tmp_path: Path, engine: Engine) -> None:
        """Set up a real project in ProjectManager with tmp_path as workspace."""
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.retained_mode.managers.project_manager import ProjectInfo

        # Get ProjectManager singleton
        project_manager = engine.project_manager

        # Parse macros for the template
        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        situation_schemas = project_manager._parse_situation_macros(DEFAULT_PROJECT_TEMPLATE.situations, validation)
        directory_schemas = project_manager._parse_directory_macros(DEFAULT_PROJECT_TEMPLATE.directories, validation)

        # Create ProjectInfo with tmp_path as workspace
        project_info = ProjectInfo(
            project_id="test_project",
            project_file_path=tmp_path / "project.yml",
            project_base_dir=tmp_path,
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=validation,
            parsed_situation_schemas=situation_schemas,
            parsed_directory_schemas=directory_schemas,
        )

        # Load the project into ProjectManager
        project_manager._successfully_loaded_project_templates["test_project"] = project_info
        project_manager._current_project_id = "test_project"

    @pytest.fixture
    def test_image_path(self, tmp_path: Path) -> Path:
        """Create a real test image file."""
        image_path = tmp_path / "test_source.jpg"

        # Create a simple test image (100x100 red square)
        img = Image.new("RGB", (100, 100), color="red")
        img.save(str(image_path), format="JPEG")

        return image_path

    @pytest.fixture
    def test_macro_path(self, test_image_path: Path) -> MacroPath:
        """Create MacroPath for test image."""
        parsed_macro = ParsedMacro(str(test_image_path))
        return MacroPath(parsed_macro=parsed_macro, variables={})

    @pytest.fixture
    def artifact_manager(self, mock_project: None, tmp_path: Path, engine: Engine) -> ArtifactManager:  # noqa: ARG002
        """Create ArtifactManager with ImageArtifactProvider registered."""
        manager = ArtifactManager()
        # Register ImageArtifactProvider (no longer auto-registered)
        request = RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider)
        manager.on_handle_register_artifact_provider_request(request)
        # Set workspace_path after provider registration since registration triggers load_configs()
        engine.config_manager.workspace_path = tmp_path
        return manager

    @pytest.fixture
    def generated_preview_with_metadata(self, artifact_manager: ArtifactManager, test_macro_path: MacroPath) -> Path:
        """Generate a preview with metadata for testing retrieval."""
        import asyncio

        request = GeneratePreviewRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            format=None,
            generate_preview_metadata_json=True,
            preview_generator_parameters={"max_width": 50, "max_height": 50},
        )

        result = asyncio.run(artifact_manager.on_handle_generate_preview_request(request, _open_workflow()))
        assert isinstance(result, GeneratePreviewResultSuccess)

        # Return the actual preview path from the result
        assert isinstance(result.paths_to_preview, str)
        return Path(result.paths_to_preview)

    @pytest.mark.usefixtures("generated_preview_with_metadata")
    def test_get_preview_success(self, artifact_manager: ArtifactManager, test_macro_path: MacroPath) -> None:
        """Test retrieving existing preview."""
        import asyncio

        request = GetPreviewForArtifactRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
        )

        result = asyncio.run(artifact_manager.on_handle_get_preview_for_artifact_request(request, _open_workflow()))

        assert isinstance(result, GetPreviewForArtifactResultSuccess)
        assert result.paths_to_preview is not None
        assert isinstance(result.paths_to_preview, str)
        assert Path(result.paths_to_preview).exists()
        assert Path(result.paths_to_preview).is_absolute()

    def test_get_preview_source_file_not_found(self, artifact_manager: ArtifactManager, tmp_path: Path) -> None:
        """Test getting preview for non-existent source file."""
        import asyncio

        nonexistent_path = tmp_path / "nonexistent.jpg"
        parsed_macro = ParsedMacro(str(nonexistent_path))
        macro_path = MacroPath(parsed_macro=parsed_macro, variables={})

        request = GetPreviewForArtifactRequest(
            macro_path=macro_path,
            artifact_provider_name="Image",
        )

        result = asyncio.run(artifact_manager.on_handle_get_preview_for_artifact_request(request, _open_workflow()))

        assert isinstance(result, GetPreviewForArtifactResultFailure)
        assert "source file not found" in str(result.result_details).lower()

    def test_get_preview_metadata_not_found(
        self, artifact_manager: ArtifactManager, test_macro_path: MacroPath
    ) -> None:
        """Test getting preview when metadata doesn't exist."""
        import asyncio

        # Don't generate preview or metadata
        request = GetPreviewForArtifactRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            preview_generation_policy=PreviewGenerationPolicy.DO_NOT_GENERATE,
        )

        result = asyncio.run(artifact_manager.on_handle_get_preview_for_artifact_request(request, _open_workflow()))

        assert isinstance(result, GetPreviewForArtifactResultFailure)
        assert "metadata file not found" in str(result.result_details).lower()

    @pytest.mark.usefixtures("generated_preview_with_metadata")
    def test_get_preview_metadata_malformed_json(
        self,
        artifact_manager: ArtifactManager,
        test_macro_path: MacroPath,
        test_image_path: Path,
    ) -> None:
        """Test getting preview when metadata JSON is malformed."""
        import asyncio

        # Corrupt the metadata file (named after source file, not preview)
        preview_dir = test_image_path.parent / ".griptape-nodes-previews"
        metadata_path = preview_dir / f"{test_image_path.name}.json"
        metadata_path.write_text("{ invalid json }")

        request = GetPreviewForArtifactRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            preview_generation_policy=PreviewGenerationPolicy.DO_NOT_GENERATE,
        )

        result = asyncio.run(artifact_manager.on_handle_get_preview_for_artifact_request(request, _open_workflow()))

        assert isinstance(result, GetPreviewForArtifactResultFailure)
        assert "malformed" in str(result.result_details).lower() or "json" in str(result.result_details).lower()

    @pytest.mark.usefixtures("generated_preview_with_metadata")
    def test_get_preview_metadata_invalid_schema(
        self,
        artifact_manager: ArtifactManager,
        test_macro_path: MacroPath,
        test_image_path: Path,
    ) -> None:
        """Test getting preview when metadata has missing required field."""
        import asyncio

        # Write metadata with missing field (named after source file)
        preview_dir = test_image_path.parent / ".griptape-nodes-previews"
        metadata_path = preview_dir / f"{test_image_path.name}.json"
        incomplete_metadata = {
            "version": "0.1.0",
            "source_macro_path": str(test_image_path),
            # Missing: source_file_size, source_file_modified_time, preview_file_name
        }
        metadata_path.write_text(json.dumps(incomplete_metadata))

        request = GetPreviewForArtifactRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            preview_generation_policy=PreviewGenerationPolicy.DO_NOT_GENERATE,
        )

        result = asyncio.run(artifact_manager.on_handle_get_preview_for_artifact_request(request, _open_workflow()))

        assert isinstance(result, GetPreviewForArtifactResultFailure)
        assert "invalid metadata" in str(result.result_details).lower()

    @pytest.mark.usefixtures("generated_preview_with_metadata")
    def test_get_preview_stale_source_modified(
        self,
        artifact_manager: ArtifactManager,
        test_macro_path: MacroPath,
        test_image_path: Path,
    ) -> None:
        """Test getting preview when source file was modified."""
        import asyncio

        # Modify source file by writing more data
        with test_image_path.open("ab") as f:
            f.write(b"extra data to change size")

        request = GetPreviewForArtifactRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            preview_generation_policy=PreviewGenerationPolicy.DO_NOT_GENERATE,
        )

        result = asyncio.run(artifact_manager.on_handle_get_preview_for_artifact_request(request, _open_workflow()))

        assert isinstance(result, GetPreviewForArtifactResultFailure)
        assert "stale" in str(result.result_details).lower() or "modified" in str(result.result_details).lower()

    @pytest.mark.usefixtures("generated_preview_with_metadata")
    def test_get_preview_stale_source_touched(
        self,
        artifact_manager: ArtifactManager,
        test_macro_path: MacroPath,
        test_image_path: Path,
    ) -> None:
        """Test getting preview when source file mtime was updated."""
        import asyncio
        import time

        future_time = time.time() + 100
        os.utime(test_image_path, (future_time, future_time))

        request = GetPreviewForArtifactRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            preview_generation_policy=PreviewGenerationPolicy.DO_NOT_GENERATE,
        )

        result = asyncio.run(artifact_manager.on_handle_get_preview_for_artifact_request(request, _open_workflow()))

        assert isinstance(result, GetPreviewForArtifactResultFailure)
        assert "stale" in str(result.result_details).lower() or "modified" in str(result.result_details).lower()

    def test_get_preview_preview_file_missing(
        self,
        artifact_manager: ArtifactManager,
        test_macro_path: MacroPath,
        generated_preview_with_metadata: Path,
    ) -> None:
        """Test getting preview when preview file is deleted but metadata exists."""
        import asyncio

        # Delete the preview file but keep metadata
        generated_preview_with_metadata.unlink()

        request = GetPreviewForArtifactRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            preview_generation_policy=PreviewGenerationPolicy.DO_NOT_GENERATE,
        )

        result = asyncio.run(artifact_manager.on_handle_get_preview_for_artifact_request(request, _open_workflow()))

        assert isinstance(result, GetPreviewForArtifactResultFailure)
        assert "not found" in str(result.result_details).lower()

    def test_get_preview_policy_do_not_generate(
        self, artifact_manager: ArtifactManager, test_macro_path: MacroPath
    ) -> None:
        """Test that DO_NOT_GENERATE policy is accepted and fails when no preview exists."""
        import asyncio

        request = GetPreviewForArtifactRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            preview_generation_policy=PreviewGenerationPolicy.DO_NOT_GENERATE,
        )

        # Should not raise error (but will fail since no preview exists)
        result = asyncio.run(artifact_manager.on_handle_get_preview_for_artifact_request(request, _open_workflow()))
        assert isinstance(result, GetPreviewForArtifactResultFailure)

    @pytest.mark.usefixtures("generated_preview_with_metadata")
    def test_get_preview_only_if_stale_regenerates(
        self,
        artifact_manager: ArtifactManager,
        test_macro_path: MacroPath,
        test_image_path: Path,
    ) -> None:
        """Test ONLY_IF_STALE policy regenerates when source is stale."""
        import asyncio

        # Make source stale by modifying it
        with test_image_path.open("ab") as f:
            f.write(b"extra data to change size")

        request = GetPreviewForArtifactRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            preview_generation_policy=PreviewGenerationPolicy.ONLY_IF_STALE,
        )

        result = asyncio.run(artifact_manager.on_handle_get_preview_for_artifact_request(request, _open_workflow()))

        # Should regenerate successfully
        assert isinstance(result, GetPreviewForArtifactResultSuccess)
        assert result.paths_to_preview is not None

    def test_get_preview_missing_metadata_with_only_if_stale(
        self, artifact_manager: ArtifactManager, test_macro_path: MacroPath
    ) -> None:
        """Test ONLY_IF_STALE policy generates when metadata missing."""
        import asyncio

        request = GetPreviewForArtifactRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            preview_generation_policy=PreviewGenerationPolicy.ONLY_IF_STALE,
        )

        result = asyncio.run(artifact_manager.on_handle_get_preview_for_artifact_request(request, _open_workflow()))

        # Should generate successfully
        assert isinstance(result, GetPreviewForArtifactResultSuccess)
        assert result.paths_to_preview is not None

    @pytest.mark.usefixtures("generated_preview_with_metadata")
    def test_get_preview_always_regenerates(
        self,
        artifact_manager: ArtifactManager,
        test_macro_path: MacroPath,
    ) -> None:
        """Test ALWAYS policy regenerates even when preview is fresh."""
        import asyncio

        request = GetPreviewForArtifactRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            preview_generation_policy=PreviewGenerationPolicy.ALWAYS,
        )

        result = asyncio.run(artifact_manager.on_handle_get_preview_for_artifact_request(request, _open_workflow()))

        # Should regenerate successfully even though preview was fresh
        assert isinstance(result, GetPreviewForArtifactResultSuccess)
        assert result.paths_to_preview is not None

    def test_stale_check_size_mismatch_is_stale(self, artifact_manager: ArtifactManager) -> None:
        """Any size difference marks the preview stale, regardless of mtime."""
        metadata = _make_preview_metadata(source_file_size=100, source_file_modified_time=1000.0)

        assert artifact_manager._is_preview_source_stale(metadata, source_size=101, source_mtime=1000.0)

    def test_stale_check_tolerates_mtime_drift(self, artifact_manager: ArtifactManager) -> None:
        """Sub-tolerance mtime drift (sync tools, FAT granularity, float noise) is not stale."""
        metadata = _make_preview_metadata(source_file_size=100, source_file_modified_time=1000.0)

        assert not artifact_manager._is_preview_source_stale(metadata, source_size=100, source_mtime=1000.0)
        assert not artifact_manager._is_preview_source_stale(metadata, source_size=100, source_mtime=1000.0000001)
        assert not artifact_manager._is_preview_source_stale(metadata, source_size=100, source_mtime=1001.9)
        assert not artifact_manager._is_preview_source_stale(metadata, source_size=100, source_mtime=998.1)

    def test_stale_check_rejects_real_mtime_change(self, artifact_manager: ArtifactManager) -> None:
        """An mtime moved beyond the tolerance window, in either direction, is stale."""
        metadata = _make_preview_metadata(source_file_size=100, source_file_modified_time=1000.0)

        assert artifact_manager._is_preview_source_stale(metadata, source_size=100, source_mtime=1002.1)
        assert artifact_manager._is_preview_source_stale(metadata, source_size=100, source_mtime=997.9)

    @pytest.mark.usefixtures("generated_preview_with_metadata")
    def test_get_preview_mtime_drift_within_tolerance_is_not_stale(
        self,
        artifact_manager: ArtifactManager,
        test_macro_path: MacroPath,
        test_image_path: Path,
    ) -> None:
        """A synced/copied source whose mtime drifted slightly still serves its preview.

        Exact float equality would brand this permanently stale — a
        DO_NOT_GENERATE failure with a valid preview sitting on disk.
        """
        import asyncio
        import os

        stat_result = test_image_path.stat()
        os.utime(test_image_path, (stat_result.st_atime, stat_result.st_mtime + 1.0))

        request = GetPreviewForArtifactRequest(
            macro_path=test_macro_path,
            artifact_provider_name="Image",
            preview_generation_policy=PreviewGenerationPolicy.DO_NOT_GENERATE,
        )

        result = asyncio.run(artifact_manager.on_handle_get_preview_for_artifact_request(request, _open_workflow()))

        assert isinstance(result, GetPreviewForArtifactResultSuccess)

    @pytest.mark.usefixtures("generated_preview_with_metadata")
    def test_concurrent_stale_requests_regenerate_once(
        self,
        artifact_manager: ArtifactManager,
        test_macro_path: MacroPath,
        test_image_path: Path,
    ) -> None:
        """Concurrent requests for one stale source produce exactly one regeneration.

        The editor renders the same artifact in several components and each fires its
        own preview request; without the per-source lock they all regenerate the same
        file simultaneously, tearing the copy a browser is fetching.
        """
        import asyncio

        # Make the source genuinely stale (size change)
        with test_image_path.open("ab") as f:
            f.write(b"extra data to change size")

        generation_count = 0
        original_generate = artifact_manager.on_handle_generate_preview_from_defaults_request

        async def counting_generate(request: GeneratePreviewFromDefaultsRequest, workflow: WorkflowRuntime) -> object:
            nonlocal generation_count
            generation_count += 1
            return await original_generate(request, workflow)

        artifact_manager.on_handle_generate_preview_from_defaults_request = counting_generate  # type: ignore[method-assign]

        async def fire_concurrent_requests() -> list[object]:
            requests = [
                GetPreviewForArtifactRequest(
                    macro_path=test_macro_path,
                    artifact_provider_name="Image",
                    preview_generation_policy=PreviewGenerationPolicy.ONLY_IF_STALE,
                )
                for _ in range(5)
            ]
            return await asyncio.gather(
                *(artifact_manager.on_handle_get_preview_for_artifact_request(r, _open_workflow()) for r in requests)
            )

        results = asyncio.run(fire_concurrent_requests())

        assert all(isinstance(r, GetPreviewForArtifactResultSuccess) for r in results)
        assert generation_count == 1


def _make_preview_metadata(*, source_file_size: int, source_file_modified_time: float) -> PreviewMetadata:
    """Build a PreviewMetadata with the fields the staleness check reads."""
    return PreviewMetadata(
        version=PreviewMetadata.LATEST_SCHEMA_VERSION,
        source_macro_path="{inputs}/test.jpg",
        source_file_size=source_file_size,
        source_file_modified_time=source_file_modified_time,
        preview_file_names="test.jpg.webp",
        preview_generator_name="Standard Thumbnail Generation",
        preview_generator_parameters={},
    )


class TestGeneratorValidation:
    """Test generator parameter validation logic."""

    def test_pil_rounded_validate_parameters_valid(self) -> None:
        """Test PILRoundedPreviewGenerator validates correct parameters."""
        from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators import (
            PILRoundedPreviewGenerator,
        )

        params = {"max_width": 1024, "max_height": 768, "corner_radius_percent": 2.0}
        params_model_class = PILRoundedPreviewGenerator.get_parameters()
        # Should not raise ValidationError
        params_model_class.model_validate(params)

    def test_pil_rounded_validate_parameters_invalid_corner_radius_percent(self) -> None:
        """Test PILRoundedPreviewGenerator rejects negative corner_radius_percent."""
        from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators import (
            PILRoundedPreviewGenerator,
        )

        params = {"max_width": 1024, "max_height": 768, "corner_radius_percent": -1.0}
        params_model_class = PILRoundedPreviewGenerator.get_parameters()

        with pytest.raises(ValidationError) as exc_info:
            params_model_class.model_validate(params)

        errors = exc_info.value.errors()
        assert len(errors) >= 1
        assert any(e["loc"][0] == "corner_radius_percent" and "greater_than_equal" in e["type"] for e in errors)

    @pytest.mark.asyncio
    async def test_get_artifact_schemas_structure(self) -> None:
        """Test that get_artifact_schemas returns properly structured Pydantic model."""
        from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete
        from griptape_nodes.retained_mode.managers.artifact_providers.artifact_schema_models import ArtifactSchemas

        artifact_manager = ArtifactManager()

        # Register default providers (Image provider with its generators)
        await artifact_manager.on_app_initialization_complete(AppInitializationComplete())

        schemas = artifact_manager._get_artifact_schemas()

        # Verify it's the correct model type
        assert isinstance(schemas, ArtifactSchemas)

        # Verify we can serialize to dict
        schemas_dict = schemas.model_dump()
        assert isinstance(schemas_dict, dict)

        # Verify structure
        assert "image" in schemas_dict
        image_schema = schemas_dict["image"]
        assert "preview_generation" in image_schema

        preview_gen = image_schema["preview_generation"]
        assert "preview_format" in preview_gen
        assert "preview_generator" in preview_gen
        assert "preview_generator_configurations" in preview_gen

        # Verify format schema structure
        format_schema = preview_gen["preview_format"]
        assert format_schema["type"] == "string"
        assert "enum" in format_schema
        assert "default" in format_schema
        assert "description" in format_schema
        assert isinstance(format_schema["enum"], list)
        assert format_schema["default"] in format_schema["enum"]

        # Verify generator schema structure
        gen_schema = preview_gen["preview_generator"]
        assert gen_schema["type"] == "string"
        assert "enum" in gen_schema
        assert "default" in gen_schema
        assert gen_schema["default"] in gen_schema["enum"]

        # Verify generator configurations structure
        gen_configs = preview_gen["preview_generator_configurations"]
        assert isinstance(gen_configs, dict)
        assert len(gen_configs) > 0  # At least one generator registered

        # Check parameter schema structure
        first_gen_key = next(iter(gen_configs.keys()))
        first_gen_params = gen_configs[first_gen_key]
        assert isinstance(first_gen_params, dict)

        # All parameters should have type, default, description
        for param_schema in first_gen_params.values():
            assert "type" in param_schema
            assert "default" in param_schema
            assert "description" in param_schema
            assert isinstance(param_schema["type"], str)
            assert isinstance(param_schema["description"], str)


class TestProviderRegistrationConfigLogLevels:
    """Test that config reads during provider registration use DEBUG-level failure logging.

    On a fresh install with no config, reading config values will fail. These failures
    are expected and should not produce ERROR-level logs that alarm users.
    """

    def test_read_generator_config_uses_debug_failure_log_level(self, engine: Engine) -> None:
        """Test that _read_generator_config uses failure_log_level=DEBUG in GetConfigCategoryRequest."""
        import logging

        from griptape_nodes.retained_mode.events.config_events import (
            GetConfigCategoryRequest,
        )
        from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.pil_thumbnail_generator import (
            PILThumbnailGenerator,
        )

        manager = ArtifactManager(engine=Mock())
        captured_requests: list[RequestPayload] = []

        def capture_requests(request: RequestPayload, *, workflow_id: str | None = None) -> ResultPayload:  # noqa: ARG001
            captured_requests.append(request)
            return engine.handle_request(request)

        manager.engine.handle_request = capture_requests
        manager._read_generator_config(ImageArtifactProvider, PILThumbnailGenerator)

        category_requests = [r for r in captured_requests if isinstance(r, GetConfigCategoryRequest)]
        assert len(category_requests) == 1
        assert category_requests[0].failure_log_level == logging.DEBUG

    def test_validate_and_write_provider_settings_uses_debug_failure_log_level(self, engine: Engine) -> None:
        """Test that _validate_and_write_provider_settings uses failure_log_level=DEBUG."""
        import logging

        from griptape_nodes.retained_mode.events.config_events import (
            GetConfigValueRequest,
        )

        manager = ArtifactManager(engine=Mock())
        captured_requests: list[RequestPayload] = []

        def capture_requests(request: RequestPayload, *, workflow_id: str | None = None) -> ResultPayload:  # noqa: ARG001
            captured_requests.append(request)
            return engine.handle_request(request)

        manager.engine.handle_request = capture_requests
        manager._validate_and_write_provider_settings(ImageArtifactProvider)

        value_requests = [r for r in captured_requests if isinstance(r, GetConfigValueRequest)]
        assert len(value_requests) >= 2  # noqa: PLR2004
        for req in value_requests:
            assert req.failure_log_level == logging.DEBUG

    @pytest.mark.asyncio
    async def test_provider_registration_does_not_log_errors(self, caplog: pytest.LogCaptureFixture) -> None:
        """Test that registering providers on fresh config does not produce ERROR-level logs."""
        import logging

        from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete

        manager = ArtifactManager()

        with caplog.at_level(logging.DEBUG, logger="griptape_nodes"):
            await manager.on_app_initialization_complete(AppInitializationComplete())

        error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert error_records == [], (
            f"Provider registration produced ERROR-level logs: {[r.message for r in error_records]}"
        )


class TestFfmpegCacheRedirect:
    """App initialization must move ffmpeg off `static_ffmpeg`'s own package directory.

    That directory is read-only when the engine runs from a packaged app -- notably the Linux
    AppImage's FUSE mount, where it made every ffmpeg-dependent node fail with Errno 30. The
    redirect lives here rather than in engine boot because the video artifact provider is what
    depends on `static_ffmpeg`. It is process-wide and installed once, so `_resolution_installed`
    is forced to `False` here to make each test's broadcast act as the process's first.
    """

    @pytest.fixture(autouse=True)
    def _restore_static_ffmpeg_globals(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(static_ffmpeg.run, "SELF_DIR", static_ffmpeg.run.SELF_DIR)
        monkeypatch.setattr(static_ffmpeg.run, "LOCK_FILE", static_ffmpeg.run.LOCK_FILE)
        monkeypatch.setattr(
            static_ffmpeg.run,
            "get_or_fetch_platform_executables_else_raise",
            static_ffmpeg.run.get_or_fetch_platform_executables_else_raise,
        )
        monkeypatch.setattr(
            static_ffmpeg._add_paths,
            "get_or_fetch_platform_executables_else_raise",
            static_ffmpeg._add_paths.get_or_fetch_platform_executables_else_raise,  # pyright: ignore[reportPrivateImportUsage]
        )
        monkeypatch.setattr(ffmpeg_cache, "_resolution_installed", False)
        monkeypatch.setattr(ffmpeg_cache, "_configured_install_wins", False)

    @pytest.mark.asyncio
    async def test_redirects_away_from_the_package_directory(self) -> None:
        package_dir = Path(static_ffmpeg.run.__file__).parent
        engine = Engine()

        await engine.artifact_manager.on_app_initialization_complete(AppInitializationComplete())

        assert not Path(static_ffmpeg.run.SELF_DIR).is_relative_to(package_dir)

    @pytest.mark.asyncio
    async def test_defaults_to_xdg_data_home(self) -> None:
        engine = Engine()

        await engine.artifact_manager.on_app_initialization_complete(AppInitializationComplete())

        assert Path(static_ffmpeg.run.SELF_DIR) == xdg_data_home() / "griptape_nodes" / "ffmpeg"

    @pytest.mark.asyncio
    async def test_honors_config_env_var(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """`GTN_CONFIG_FFMPEG_DIRECTORY` is the hook a packaged app uses to supply its own binaries."""
        monkeypatch.setenv("GTN_CONFIG_FFMPEG_DIRECTORY", str(tmp_path))
        engine = Engine()

        await engine.artifact_manager.on_app_initialization_complete(AppInitializationComplete())

        assert Path(static_ffmpeg.run.SELF_DIR) == tmp_path

    @pytest.mark.asyncio
    async def test_second_broadcast_leaves_the_redirect_alone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The redirect is per process, not per engine object or per broadcast.

        Later engines and re-broadcasts must not move the cache out from under callers
        that already resolved ffmpeg through the first install.
        """
        monkeypatch.setenv("GTN_CONFIG_FFMPEG_DIRECTORY", str(tmp_path / "first"))
        first_engine = Engine()
        await first_engine.artifact_manager.on_app_initialization_complete(AppInitializationComplete())

        monkeypatch.setenv("GTN_CONFIG_FFMPEG_DIRECTORY", str(tmp_path / "second"))
        second_engine = Engine()
        await second_engine.artifact_manager.on_app_initialization_complete(AppInitializationComplete())

        assert Path(static_ffmpeg.run.SELF_DIR) == tmp_path / "first"


@pytest.mark.asyncio
async def test_registered_image_provider_previews_exr(engine: Engine, tmp_path: Path) -> None:
    """The standard preview request accepts EXR and reports matching source formats."""
    if oiio is None or openimageio_artifact_provider is None:
        pytest.skip("OpenImageIO renderer tests require the optional dependency")
    # Given an EXR and the registered OpenImageIO provider.
    source = tmp_path / "source.exr"
    spec = oiio.ImageSpec(8, 4, 3, oiio.HALF)
    spec.x = 1
    spec.y = 2
    spec.full_width = 16
    spec.full_height = 12
    spec.attribute("oiio:ColorSpace", "lin_rec709_scene")
    image = oiio.ImageBuf(spec)
    filled = oiio.ImageBufAlgo.fill(image, (0.25, 0.5, 0.75))
    assert filled
    written = image.write(str(source), oiio.HALF, "openexr")
    assert written
    registration = await engine.ahandle_request(
        RegisterArtifactProviderRequest(provider_class=openimageio_artifact_provider.OpenImageIOArtifactProvider)
    )
    assert isinstance(registration, RegisterArtifactProviderResultSuccess)

    # When clients query capabilities and request a standard preview.
    provider = await engine.ahandle_request(GetArtifactProviderDetailsRequest(friendly_name="Image"))
    generator = await engine.ahandle_request(
        GetPreviewGeneratorDetailsRequest(
            provider_friendly_name="Image", preview_generator_friendly_name="Standard Thumbnail Generation"
        )
    )
    result = await engine.ahandle_request(
        GeneratePreviewRequest(
            macro_path=MacroPath(ParsedMacro(str(source)), {}),
            artifact_provider_name="Image",
            format="png",
            generate_preview_metadata_json=True,
        )
    )

    # Then both details agree and the preview contains a readable PNG.
    assert isinstance(provider, GetArtifactProviderDetailsResultSuccess)
    assert isinstance(generator, GetPreviewGeneratorDetailsResultSuccess)
    assert "exr" in provider.supported_formats
    assert provider.supported_formats == generator.supported_source_formats
    assert isinstance(result, GeneratePreviewResultSuccess), result
    assert isinstance(result.paths_to_preview, str)
    preview_path = anyio.Path(result.paths_to_preview)
    content = await preview_path.read_bytes()
    assert content.startswith(b"\x89PNG\r\n\x1a\n")
    preview = oiio.ImageBuf(result.paths_to_preview)
    read = preview.read(force=True)
    assert read

    sidecar = preview_path.with_name(f"{source.name}.json")
    sidecar_content = await sidecar.read_text(encoding="utf-8")
    source_stat = await anyio.Path(source).stat()
    assert json.loads(sidecar_content)["artifact_metadata"] == {
        "width": 16,
        "height": 12,
        "format": "EXR",
        "channels": 3,
        "color_space": "lin_rec709_scene",
        "file_size": source_stat.st_size,
    }
    media_info = openimageio_artifact_provider.OpenImageIOArtifactProvider.get_media_info(str(source))
    assert (media_info.width, media_info.height, media_info.channels, media_info.color_space) == (
        16,
        12,
        3,
        "lin_rec709_scene",
    )


LONG_SOURCE_WORKFLOW_TEXT = "source workflow " * 14000


def _write_png_with_source_workflow_text(path: Path) -> None:
    text = PngImagePlugin.PngInfo()
    text.add_text("gtn_workflow", LONG_SOURCE_WORKFLOW_TEXT, zip=True)
    text.add_text("gtn_node_name", "source_node")
    text.add_text("gtn_flow_commands", "SOURCE")
    text.add_itxt("artist_note", "\u00e9 \u732b", zip=True)
    with Image.new("RGB", (40, 30), "red") as image:
        image.save(path, pnginfo=text)


def _read_png_text(data: bytes) -> dict[str, str]:
    with BytesIO(data) as buffer, Image.open(buffer) as image:
        assert isinstance(image, PngImagePlugin.PngImageFile)
        image.load()
        return dict(image.text)


@pytest.mark.asyncio
@pytest.mark.parametrize("preserve", [False, True])
@pytest.mark.parametrize("inject", [False, True])
@pytest.mark.parametrize("bound", [False, True])
async def test_preview_request_text_policy(  # noqa: PLR0913 - Independent policy axes and fixtures.
    engine: Engine, tmp_path: Path, mocker: MockerFixture, *, preserve: bool, inject: bool, bound: bool
) -> None:
    """Actual preview requests apply preservation independently of workflow injection."""
    # Given a PNG with compressed source provenance and unrelated Unicode text.
    source = tmp_path / "source.png"
    _write_png_with_source_workflow_text(source)
    original = source.read_bytes()
    registration = engine.handle_request(RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider))
    assert isinstance(registration, RegisterArtifactProviderResultSuccess)
    engine.config_manager.set_config_value("preserve_source_metadata_in_thumbnails", preserve)
    engine.config_manager.set_config_value("auto_inject_workflow_metadata", inject)
    binding = NO_WORKFLOW
    expected_workflow = None
    fields = {"gtn_saved_at": "current_time"}
    if bound:
        expected_workflow = _open_workflow()
        binding = expected_workflow
        fields = {"gtn_flow_commands": "CURRENT", "gtn_workflow_name": "current_workflow"}
    collect_metadata = mocker.patch(
        "griptape_nodes.retained_mode.managers.artifact_providers.image.base_image_artifact_provider.collect_workflow_metadata",
        return_value=fields,
    )
    request = GeneratePreviewRequest(
        macro_path=MacroPath(ParsedMacro(str(source)), {}),
        artifact_provider_name="Image",
        format="png",
        preview_generator_name="Standard Thumbnail Generation",
        preview_generator_parameters={"max_width": 20, "max_height": 20},
    )

    # When the engine renders and publishes under the selected workflow binding.
    with engine.bind_workflow(binding):
        result = await engine.ahandle_request(request)

    # Then preservation and publication metadata apply independently.
    assert isinstance(result, GeneratePreviewResultSuccess)
    assert isinstance(result.paths_to_preview, str)
    encoded = await anyio.Path(result.paths_to_preview).read_bytes()
    text = _read_png_text(encoded)
    expected: dict[str, str] = {}
    if preserve:
        expected = {
            "gtn_workflow": LONG_SOURCE_WORKFLOW_TEXT,
            "gtn_node_name": "source_node",
            "gtn_flow_commands": "SOURCE",
            "artist_note": "\u00e9 \u732b",
        }
    if inject:
        collect_metadata.assert_called_once()
        actual_engine, actual_workflow = collect_metadata.call_args.args
        assert actual_engine is engine
        assert actual_workflow is expected_workflow
        expected.update(fields)
    else:
        collect_metadata.assert_not_called()
    for key in ["gtn_workflow", "gtn_node_name", "gtn_flow_commands", "artist_note", *fields]:
        assert text.get(key) == expected.get(key)
    after = source.read_bytes()
    assert after == original


@pytest.mark.asyncio
async def test_preview_preserves_long_workflow_text_as_compressed_png_chunk(engine: Engine, tmp_path: Path) -> None:
    """Long source workflow text survives thumbnail publication as a zTXt chunk."""
    source = tmp_path / "source.png"
    _write_png_with_source_workflow_text(source)
    registration = engine.handle_request(RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider))
    assert isinstance(registration, RegisterArtifactProviderResultSuccess)
    engine.config_manager.set_config_value("preserve_source_metadata_in_thumbnails", True)
    engine.config_manager.set_config_value("auto_inject_workflow_metadata", False)

    result = await engine.ahandle_request(
        GeneratePreviewRequest(
            macro_path=MacroPath(ParsedMacro(str(source)), {}),
            artifact_provider_name="Image",
            format="png",
            preview_generator_name="Standard Thumbnail Generation",
            preview_generator_parameters={"max_width": 20, "max_height": 20},
        )
    )

    assert isinstance(result, GeneratePreviewResultSuccess)
    assert isinstance(result.paths_to_preview, str)
    encoded = await anyio.Path(result.paths_to_preview).read_bytes()
    text = _read_png_text(encoded)
    assert text["gtn_workflow"] == LONG_SOURCE_WORKFLOW_TEXT
    assert len(encoded) < 10000  # noqa: PLR2004 - Large source text must remain compressed.

    workflow_chunk_types: list[bytes] = []
    offset = 8  # Skip the PNG signature.
    while offset < len(encoded):
        size, kind = struct.unpack_from(">I4s", encoded, offset)
        payload_start = offset + 8
        if kind in {b"tEXt", b"zTXt", b"iTXt"} and encoded.startswith(
            b"gtn_workflow\x00", payload_start, payload_start + size
        ):
            workflow_chunk_types.append(kind)
        offset = payload_start + size + 4  # Skip the payload and CRC.
    assert workflow_chunk_types == [b"zTXt"]
