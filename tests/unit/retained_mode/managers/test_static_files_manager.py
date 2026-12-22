import logging
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx2
import pytest

from griptape_nodes.common.macro_parser import ParsedMacro
from griptape_nodes.drivers.storage import StorageBackend
from griptape_nodes.drivers.storage.griptape_cloud_storage_driver import GriptapeCloudStorageDriver
from griptape_nodes.drivers.storage.local_storage_driver import LocalStorageDriver
from griptape_nodes.files.path_utils import canonicalize_for_identity
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete
from griptape_nodes.retained_mode.events.os_events import ExistingFilePolicy
from griptape_nodes.retained_mode.events.project_events import MacroPath
from griptape_nodes.retained_mode.events.static_file_events import (
    CreateStaticFileUploadUrlRequest,
    CreateStaticFileUploadUrlResultFailure,
    CreateStaticFileUploadUrlResultSuccess,
)
from griptape_nodes.retained_mode.file_metadata.sidecar_metadata import SidecarContent
from griptape_nodes.retained_mode.managers.static_files_manager import (
    ResolvedStaticFilePath,
    StaticFilePathFailure,
    StaticFilesManager,
)
from griptape_nodes.servers.static import ORCHESTRATOR_STATIC_SERVER_BASE_URL_ENV

# pyright: reportAttributeAccessIssue=false


@pytest.fixture(autouse=True)
def _no_identity_network() -> Iterator[None]:
    """Keep the identity check off the network for every test in this module.

    Any test that completes app initialization spawns the identity-check thread, which would GET a
    real localhost address -- and on a developer machine with the app running, a live server
    answers after the test finished, logging into some later test's caplog. The GET is stubbed
    with a refused connection, and any spawned check threads are joined BEFORE the stub lapses, so
    a thread can never read the real `httpx2.get` after teardown. (Patching `threading.Thread`
    globally instead would deadlock the async tests, whose worker threads also go through it.)
    The identity-check tests patch the same attribute inside their own `with` blocks.
    """
    with patch(
        "griptape_nodes.retained_mode.managers.static_files_manager.httpx2.get",
        side_effect=httpx2.ConnectError("unit tests must not reach the network"),
    ):
        yield
        for thread in threading.enumerate():
            if thread.name == "static-server-identity-check":
                thread.join(timeout=5)


# Test data constants
TEST_FILE_DATA = b"test image content"
TEST_FILE_NAME = "test_image.jpg"
TEST_ALTERNATIVE_NAME = "test_image_1.jpg"


def _route_resolution_through_dispatch(engine: Mock) -> Mock:
    """Send the stand-in engine's resolve-for-a-workflow helpers through its dispatch, which the tests patch."""
    engine.project_manager.get_path_for_macro_in.side_effect = lambda _workflow, request: engine.handle_request(request)

    async def get_preview(_workflow: object, request: object) -> object:
        return await engine.ahandle_request(request)

    engine.artifact_manager.get_preview_for_artifact_in.side_effect = get_preview
    return engine


class TestStaticFilesManagerSaveStaticFile:
    """Test StaticFilesManager.save_static_file() method with ExistingFilePolicy support."""

    @pytest.fixture
    def mock_config_manager(self) -> Mock:
        """Mock ConfigManager for StaticFilesManager initialization."""
        mock_config = Mock()
        mock_config.get_config_value.return_value = "local"
        mock_config.workspace_path = Path("/mock/workspace")
        return mock_config

    @pytest.fixture
    def mock_secrets_manager(self) -> Mock:
        """Mock SecretsManager for StaticFilesManager initialization."""
        return Mock()

    @pytest.fixture
    def mock_static_files_manager(self, mock_config_manager: Mock, mock_secrets_manager: Mock) -> StaticFilesManager:
        """Create StaticFilesManager instance with mocked dependencies."""
        with patch("griptape_nodes.retained_mode.managers.static_files_manager.LocalStorageDriver"):
            manager = StaticFilesManager(
                config_manager=mock_config_manager, secrets_manager=mock_secrets_manager, event_manager=None
            )
            # Mock the storage driver methods
            manager.storage_driver = Mock()  # type: ignore[assignment]
            return manager

    def test_save_static_file_raises_when_situation_missing(
        self,
        mock_static_files_manager: StaticFilesManager,
    ) -> None:
        """Raises RuntimeError saying why, when the save_static_file situation's path cannot be resolved."""
        failure = StaticFilePathFailure(reason="the project template is missing the 'save_static_file' situation")
        with (
            patch.object(mock_static_files_manager, "_resolve_static_file_path", return_value=failure),
            pytest.raises(RuntimeError, match="Failed because the project template is missing the 'save_static_file'"),
        ):
            mock_static_files_manager.save_static_file(
                TEST_FILE_DATA,
                TEST_FILE_NAME,
            )

    def test_save_static_file_explicit_overwrite_policy(
        self,
        mock_static_files_manager: StaticFilesManager,
    ) -> None:
        """Explicitly passed OVERWRITE policy overrides situation policy."""
        expected_file_path = "/mock/workspace/staticfiles/test_image.jpg"
        expected_url = f"http://localhost/workspace/staticfiles/{TEST_FILE_NAME}?t=123"
        mock_static_files_manager.storage_driver.save_file.return_value = expected_file_path
        mock_static_files_manager.storage_driver.create_signed_download_url.return_value = expected_url
        situation_path = Path("/mock/workspace/staticfiles/test_image.jpg")

        with patch.object(
            mock_static_files_manager,
            "_resolve_static_file_path",
            return_value=ResolvedStaticFilePath(path=situation_path, policy=ExistingFilePolicy.CREATE_NEW),
        ):
            result = mock_static_files_manager.save_static_file(
                TEST_FILE_DATA, TEST_FILE_NAME, ExistingFilePolicy.OVERWRITE
            )

        mock_static_files_manager.storage_driver.save_file.assert_called_once()
        call_args = mock_static_files_manager.storage_driver.save_file.call_args
        assert call_args[0][1] == TEST_FILE_DATA
        assert call_args[0][2] == ExistingFilePolicy.OVERWRITE
        assert result == expected_url

    def test_save_static_file_forwards_macro_path_and_workflow_to_driver(
        self,
        mock_static_files_manager: StaticFilesManager,
    ) -> None:
        """The situation macro and the caller's workflow reach driver.save_file.

        Dropping either kwarg would silently bring back `_1` naming (no macro to walk) or
        resolve workflow-scoped macro variables against nothing on thread-pool callers.
        """
        macro_path = MacroPath(
            parsed_macro=ParsedMacro("{inputs}/{file_name_base}{###?:^_}.{file_extension}"),
            variables={"file_name_base": "test_image", "file_extension": "jpg"},
        )
        resolved = ResolvedStaticFilePath(
            path=Path("inputs/test_image.jpg"),
            policy=ExistingFilePolicy.CREATE_NEW,
            file_metadata=None,
            macro_path=macro_path,
        )
        workflow = Mock()
        mock_static_files_manager.storage_driver.save_file.return_value = "/mock/workspace/inputs/test_image_001.jpg"
        mock_static_files_manager.storage_driver.create_signed_download_url.return_value = (
            "http://localhost/workspace/inputs/test_image_001.jpg"
        )

        with patch.object(mock_static_files_manager, "_resolve_static_file_path", return_value=resolved):
            mock_static_files_manager.save_static_file_in(workflow, TEST_FILE_DATA, TEST_FILE_NAME)

        kwargs = mock_static_files_manager.storage_driver.save_file.call_args.kwargs
        assert kwargs["macro_path"] is macro_path
        assert kwargs["workflow"] is workflow

    def test_save_static_file_fail_policy_success(
        self,
        mock_static_files_manager: StaticFilesManager,
    ) -> None:
        """Explicitly passed FAIL policy succeeds when file doesn't exist."""
        expected_file_path = "/mock/workspace/staticfiles/test_image.jpg"
        expected_url = f"http://localhost/workspace/staticfiles/{TEST_FILE_NAME}?t=123"
        mock_static_files_manager.storage_driver.save_file.return_value = expected_file_path
        mock_static_files_manager.storage_driver.create_signed_download_url.return_value = expected_url
        situation_path = Path("/mock/workspace/staticfiles/test_image.jpg")

        with patch.object(
            mock_static_files_manager,
            "_resolve_static_file_path",
            return_value=ResolvedStaticFilePath(path=situation_path, policy=ExistingFilePolicy.OVERWRITE),
        ):
            result = mock_static_files_manager.save_static_file(TEST_FILE_DATA, TEST_FILE_NAME, ExistingFilePolicy.FAIL)

        mock_static_files_manager.storage_driver.save_file.assert_called_once()
        call_args = mock_static_files_manager.storage_driver.save_file.call_args
        assert call_args[0][1] == TEST_FILE_DATA
        assert call_args[0][2] == ExistingFilePolicy.FAIL
        assert result == expected_url

    def test_save_static_file_fail_policy_raises_file_exists_error(
        self, mock_static_files_manager: StaticFilesManager
    ) -> None:
        """Explicitly passed FAIL policy raises FileExistsError when file exists."""
        mock_static_files_manager.storage_driver.save_file.side_effect = FileExistsError(
            f"File {TEST_FILE_NAME} already exists"
        )
        situation_path = Path("/mock/workspace/staticfiles/test_image.jpg")

        with (
            patch.object(
                mock_static_files_manager,
                "_resolve_static_file_path",
                return_value=ResolvedStaticFilePath(path=situation_path, policy=ExistingFilePolicy.OVERWRITE),
            ),
            pytest.raises(FileExistsError, match=f"File {TEST_FILE_NAME} already exists"),
        ):
            mock_static_files_manager.save_static_file(TEST_FILE_DATA, TEST_FILE_NAME, ExistingFilePolicy.FAIL)

        mock_static_files_manager.storage_driver.save_file.assert_called_once()
        call_args = mock_static_files_manager.storage_driver.save_file.call_args
        assert call_args[0][1] == TEST_FILE_DATA
        assert call_args[0][2] == ExistingFilePolicy.FAIL

    def test_save_static_file_create_new_policy(self, mock_static_files_manager: StaticFilesManager) -> None:
        """Explicitly passed CREATE_NEW policy is forwarded to the storage driver."""
        expected_file_path = f"/mock/workspace/staticfiles/{TEST_ALTERNATIVE_NAME}"
        expected_url = f"http://localhost/workspace/staticfiles/{TEST_ALTERNATIVE_NAME}?t=123"
        mock_static_files_manager.storage_driver.save_file.return_value = expected_file_path
        mock_static_files_manager.storage_driver.create_signed_download_url.return_value = expected_url
        situation_path = Path(f"/mock/workspace/staticfiles/{TEST_FILE_NAME}")

        with patch.object(
            mock_static_files_manager,
            "_resolve_static_file_path",
            return_value=ResolvedStaticFilePath(path=situation_path, policy=ExistingFilePolicy.OVERWRITE),
        ):
            result = mock_static_files_manager.save_static_file(
                TEST_FILE_DATA, TEST_FILE_NAME, ExistingFilePolicy.CREATE_NEW
            )

        mock_static_files_manager.storage_driver.save_file.assert_called_once()
        call_args = mock_static_files_manager.storage_driver.save_file.call_args
        assert call_args[0][1] == TEST_FILE_DATA
        assert call_args[0][2] == ExistingFilePolicy.CREATE_NEW
        assert TEST_ALTERNATIVE_NAME in result

    def test_save_static_file_storage_driver_exception_propagation(
        self, mock_static_files_manager: StaticFilesManager
    ) -> None:
        """Storage driver exceptions are wrapped in RuntimeError."""
        mock_static_files_manager.storage_driver.save_file.side_effect = RuntimeError(
            "Storage driver connection failed"
        )
        situation_path = Path("/mock/workspace/staticfiles/test_image.jpg")

        with (
            patch.object(
                mock_static_files_manager,
                "_resolve_static_file_path",
                return_value=ResolvedStaticFilePath(path=situation_path, policy=ExistingFilePolicy.OVERWRITE),
            ),
            pytest.raises(RuntimeError, match="Failed to save static file"),
        ):
            mock_static_files_manager.save_static_file(TEST_FILE_DATA, TEST_FILE_NAME, ExistingFilePolicy.OVERWRITE)

        mock_static_files_manager.storage_driver.save_file.assert_called_once()

    def test_save_static_file_non_file_exists_error_wrapped_in_runtime_error(
        self, mock_static_files_manager: StaticFilesManager
    ) -> None:
        """Non-FileExistsError exceptions from the storage driver are wrapped in RuntimeError."""
        mock_static_files_manager.storage_driver.save_file.side_effect = ValueError("Upload failed")
        situation_path = Path("/mock/workspace/staticfiles/test_image.jpg")

        with (
            patch.object(
                mock_static_files_manager,
                "_resolve_static_file_path",
                return_value=ResolvedStaticFilePath(path=situation_path, policy=ExistingFilePolicy.OVERWRITE),
            ),
            pytest.raises(RuntimeError, match="Failed to save static file"),
        ):
            mock_static_files_manager.save_static_file(TEST_FILE_DATA, TEST_FILE_NAME, ExistingFilePolicy.OVERWRITE)

        mock_static_files_manager.storage_driver.save_file.assert_called_once()

    def test_save_static_file_complete_success_flow(
        self,
        mock_static_files_manager: StaticFilesManager,
    ) -> None:
        """End-to-end success path: situation resolution, explicit policy, direct save."""
        expected_file_path = f"/mock/workspace/staticfiles/{TEST_ALTERNATIVE_NAME}"
        expected_url = f"http://localhost/workspace/staticfiles/{TEST_ALTERNATIVE_NAME}?t=123"
        mock_static_files_manager.storage_driver.save_file.return_value = expected_file_path
        mock_static_files_manager.storage_driver.create_signed_download_url.return_value = expected_url
        situation_path = Path(f"/mock/workspace/staticfiles/{TEST_FILE_NAME}")

        with patch.object(
            mock_static_files_manager,
            "_resolve_static_file_path",
            return_value=ResolvedStaticFilePath(path=situation_path, policy=ExistingFilePolicy.OVERWRITE),
        ):
            result = mock_static_files_manager.save_static_file(
                TEST_FILE_DATA, TEST_FILE_NAME, ExistingFilePolicy.CREATE_NEW
            )

        mock_static_files_manager.storage_driver.save_file.assert_called_once()
        call_args = mock_static_files_manager.storage_driver.save_file.call_args
        assert call_args[0][0] == situation_path
        assert call_args[0][1] == TEST_FILE_DATA
        assert call_args[0][2] == ExistingFilePolicy.CREATE_NEW
        assert result == expected_url
        assert TEST_ALTERNATIVE_NAME in result

    def test_save_static_file_situation_path_used_when_resolved(
        self, mock_static_files_manager: StaticFilesManager
    ) -> None:
        """When situation resolution succeeds, its path and policy are used."""
        expected_file_path = "/workflow/dir/staticfiles/test_image.jpg"
        expected_url = f"http://localhost/workflow/dir/staticfiles/{TEST_FILE_NAME}?t=123"
        mock_static_files_manager.storage_driver.save_file.return_value = expected_file_path
        mock_static_files_manager.storage_driver.create_signed_download_url.return_value = expected_url

        situation_path = Path("/workflow/dir/staticfiles/test_image.jpg")
        situation_policy = ExistingFilePolicy.OVERWRITE

        with patch.object(
            mock_static_files_manager,
            "_resolve_static_file_path",
            return_value=ResolvedStaticFilePath(path=situation_path, policy=situation_policy),
        ):
            result = mock_static_files_manager.save_static_file(
                TEST_FILE_DATA,
                TEST_FILE_NAME,
            )

        mock_static_files_manager.storage_driver.save_file.assert_called_once()
        call_args = mock_static_files_manager.storage_driver.save_file.call_args
        assert call_args[0][0] == situation_path
        assert call_args[0][1] == TEST_FILE_DATA
        assert call_args[0][2] == ExistingFilePolicy.OVERWRITE
        assert result == expected_url

    def test_save_static_file_explicit_policy_overrides_situation_policy(
        self, mock_static_files_manager: StaticFilesManager
    ) -> None:
        """An explicitly passed existing_file_policy overrides the situation policy."""
        expected_file_path = "/workflow/dir/staticfiles/test_image.jpg"
        expected_url = f"http://localhost/workflow/dir/staticfiles/{TEST_FILE_NAME}?t=123"
        mock_static_files_manager.storage_driver.save_file.return_value = expected_file_path
        mock_static_files_manager.storage_driver.create_signed_download_url.return_value = expected_url

        situation_path = Path("/workflow/dir/staticfiles/test_image.jpg")
        situation_policy = ExistingFilePolicy.OVERWRITE

        with patch.object(
            mock_static_files_manager,
            "_resolve_static_file_path",
            return_value=ResolvedStaticFilePath(path=situation_path, policy=situation_policy),
        ):
            result = mock_static_files_manager.save_static_file(TEST_FILE_DATA, TEST_FILE_NAME, ExistingFilePolicy.FAIL)

        mock_static_files_manager.storage_driver.save_file.assert_called_once()
        call_args = mock_static_files_manager.storage_driver.save_file.call_args
        assert call_args[0][2] == ExistingFilePolicy.FAIL
        assert result == expected_url

    def test_save_static_file_none_policy_uses_situation_policy(
        self, mock_static_files_manager: StaticFilesManager
    ) -> None:
        """When existing_file_policy is None, the situation policy is used."""
        expected_file_path = "/workflow/dir/staticfiles/test_image.jpg"
        mock_static_files_manager.storage_driver.save_file.return_value = expected_file_path

        situation_path = Path("/workflow/dir/staticfiles/test_image.jpg")
        situation_policy = ExistingFilePolicy.CREATE_NEW

        with patch.object(
            mock_static_files_manager,
            "_resolve_static_file_path",
            return_value=ResolvedStaticFilePath(path=situation_path, policy=situation_policy),
        ):
            mock_static_files_manager.save_static_file(
                TEST_FILE_DATA,
                TEST_FILE_NAME,
            )

        call_args = mock_static_files_manager.storage_driver.save_file.call_args
        assert call_args[0][2] == ExistingFilePolicy.CREATE_NEW


class TestStaticFilesManagerMapSituationPolicy:
    """Test StaticFilesManager._map_situation_policy() static method."""

    def test_map_overwrite(self) -> None:
        """SituationFilePolicy.OVERWRITE maps to ExistingFilePolicy.OVERWRITE."""
        from griptape_nodes.common.project_templates.situation import SituationFilePolicy

        result = StaticFilesManager._map_situation_policy(SituationFilePolicy.OVERWRITE)
        assert result == ExistingFilePolicy.OVERWRITE

    def test_map_fail(self) -> None:
        """SituationFilePolicy.FAIL maps to ExistingFilePolicy.FAIL."""
        from griptape_nodes.common.project_templates.situation import SituationFilePolicy

        result = StaticFilesManager._map_situation_policy(SituationFilePolicy.FAIL)
        assert result == ExistingFilePolicy.FAIL

    def test_map_create_new(self) -> None:
        """SituationFilePolicy.CREATE_NEW maps to ExistingFilePolicy.CREATE_NEW."""
        from griptape_nodes.common.project_templates.situation import SituationFilePolicy

        result = StaticFilesManager._map_situation_policy(SituationFilePolicy.CREATE_NEW)
        assert result == ExistingFilePolicy.CREATE_NEW

    def test_map_prompt(self) -> None:
        """SituationFilePolicy.PROMPT maps to ExistingFilePolicy.CREATE_NEW."""
        from griptape_nodes.common.project_templates.situation import SituationFilePolicy

        result = StaticFilesManager._map_situation_policy(SituationFilePolicy.PROMPT)
        assert result == ExistingFilePolicy.CREATE_NEW


class TestStaticFilesManagerCreateDownloadUrlFromPath:
    """Test StaticFilesManager.on_handle_create_static_file_download_url_from_path_request() method."""

    @pytest.fixture
    def mock_config_manager(self) -> Mock:
        """Mock ConfigManager for StaticFilesManager initialization."""
        mock_config = Mock()
        mock_config.get_config_value.side_effect = lambda key, default=None: {
            "storage_backend": "local",
            "workspace_directory": "/mock/workspace",
            "static_files_directory": "staticfiles",
            "static_server_base_url": "http://localhost:8124",
        }.get(key, default)
        mock_config.workspace_path = Path("/mock/workspace")
        return mock_config

    @pytest.fixture
    def mock_secrets_manager(self) -> Mock:
        """Mock SecretsManager for StaticFilesManager initialization."""
        mock = Mock()
        mock.get_secret.return_value = "test-api-key"
        return mock

    @pytest.fixture
    def mock_static_files_manager(self, mock_config_manager: Mock, mock_secrets_manager: Mock) -> StaticFilesManager:
        """Create StaticFilesManager instance with mocked dependencies."""
        with patch("griptape_nodes.retained_mode.managers.static_files_manager.LocalStorageDriver"):
            manager = StaticFilesManager(
                config_manager=mock_config_manager,
                secrets_manager=mock_secrets_manager,
                event_manager=None,
                engine=_route_resolution_through_dispatch(Mock()),
            )
            manager.storage_driver = Mock()
            return manager

    @pytest.mark.asyncio
    async def test_create_download_url_from_path_local_file(
        self, mock_static_files_manager: StaticFilesManager
    ) -> None:
        """Test creating download URL from local file path."""
        from griptape_nodes.retained_mode.events.static_file_events import CreateStaticFileDownloadUrlFromPathRequest

        # Mock storage driver response
        mock_static_files_manager.storage_driver.create_signed_download_url.return_value = "http://signed-url.com"
        mock_static_files_manager.storage_driver.get_asset_url.return_value = "http://asset-url.com"

        # Test with local file path
        request = CreateStaticFileDownloadUrlFromPathRequest(file_path="file:///path/to/file.txt")

        result = await mock_static_files_manager.on_handle_create_static_file_download_url_from_path_request(request)

        # Verify success
        from griptape_nodes.retained_mode.events.static_file_events import CreateStaticFileDownloadUrlResultSuccess

        assert isinstance(result, CreateStaticFileDownloadUrlResultSuccess)
        assert result.url == "http://signed-url.com"
        assert result.file_url == "http://asset-url.com"

        # Verify local storage driver was used
        assert mock_static_files_manager.storage_driver.create_signed_download_url.called

    @pytest.mark.asyncio
    async def test_create_download_url_from_path_cloud_url(self, mock_static_files_manager: StaticFilesManager) -> None:
        """Test creating download URL from Griptape Cloud URL."""
        from griptape_nodes.drivers.storage.griptape_cloud_storage_driver import GriptapeCloudStorageDriver
        from griptape_nodes.retained_mode.events.static_file_events import CreateStaticFileDownloadUrlFromPathRequest

        # Test with cloud URL
        cloud_url = "https://cloud.griptape.ai/buckets/test-bucket-123/assets/file.txt"
        request = CreateStaticFileDownloadUrlFromPathRequest(file_path=cloud_url)

        with (
            patch.object(
                GriptapeCloudStorageDriver, "extract_bucket_id_from_url", return_value="test-bucket-123"
            ) as mock_extract,
            patch.object(mock_static_files_manager, "_create_cloud_storage_driver") as mock_create_driver,
        ):
            # Mock cloud storage driver
            mock_cloud_driver = Mock()
            mock_cloud_driver.create_signed_download_url.return_value = "http://cloud-signed-url.com"
            mock_cloud_driver.get_asset_url.return_value = "http://cloud-asset-url.com"
            mock_create_driver.return_value = mock_cloud_driver

            result = await mock_static_files_manager.on_handle_create_static_file_download_url_from_path_request(
                request
            )

            # Verify extract_bucket_id_from_url was called
            mock_extract.assert_called_once_with(cloud_url)

            # Verify cloud driver was created
            mock_create_driver.assert_called_once_with("test-bucket-123")

            # Verify success
            from griptape_nodes.retained_mode.events.static_file_events import (
                CreateStaticFileDownloadUrlResultSuccess,
            )

            assert isinstance(result, CreateStaticFileDownloadUrlResultSuccess)
            assert result.url == "http://cloud-signed-url.com"
            assert result.file_url == "http://cloud-asset-url.com"

    @pytest.mark.asyncio
    async def test_create_download_url_from_path_cloud_url_no_api_key(
        self, mock_static_files_manager: StaticFilesManager
    ) -> None:
        """Test failure when cloud URL is used but API key is not available."""
        from griptape_nodes.drivers.storage.griptape_cloud_storage_driver import GriptapeCloudStorageDriver
        from griptape_nodes.retained_mode.events.static_file_events import CreateStaticFileDownloadUrlFromPathRequest

        # Test with cloud URL
        cloud_url = "https://cloud.griptape.ai/buckets/test-bucket-123/assets/file.txt"
        request = CreateStaticFileDownloadUrlFromPathRequest(file_path=cloud_url)

        with (
            patch.object(
                GriptapeCloudStorageDriver, "extract_bucket_id_from_url", return_value="test-bucket-123"
            ) as mock_extract,
            patch.object(mock_static_files_manager, "_create_cloud_storage_driver") as mock_create_driver,
        ):
            # Mock that API key is not available
            mock_create_driver.return_value = None

            result = await mock_static_files_manager.on_handle_create_static_file_download_url_from_path_request(
                request
            )

            # Verify extract_bucket_id_from_url was called
            mock_extract.assert_called_once_with(cloud_url)

            # Verify failure
            from griptape_nodes.retained_mode.events.static_file_events import (
                CreateStaticFileDownloadUrlResultFailure,
            )

            assert isinstance(result, CreateStaticFileDownloadUrlResultFailure)
            # Names both credentials: a license-only user has no API key to set.
            assert "no Griptape Cloud credential was found" in result.error
            assert "GT_CLOUD_API_KEY" in result.error

    @pytest.mark.asyncio
    async def test_create_download_url_from_path_non_cloud_url(
        self, mock_static_files_manager: StaticFilesManager
    ) -> None:
        """Test that non-cloud URLs use local storage driver."""
        from griptape_nodes.drivers.storage.griptape_cloud_storage_driver import GriptapeCloudStorageDriver
        from griptape_nodes.retained_mode.events.static_file_events import CreateStaticFileDownloadUrlFromPathRequest

        # Mock storage driver response
        mock_static_files_manager.storage_driver.create_signed_download_url.return_value = "http://signed-url.com"
        mock_static_files_manager.storage_driver.get_asset_url.return_value = "http://asset-url.com"

        # Test with non-cloud URL (regular http URL)
        request = CreateStaticFileDownloadUrlFromPathRequest(file_path="http://example.com/file.txt")

        with patch.object(GriptapeCloudStorageDriver, "extract_bucket_id_from_url", return_value=None) as mock_extract:
            result = await mock_static_files_manager.on_handle_create_static_file_download_url_from_path_request(
                request
            )

            # Verify extract_bucket_id_from_url was called
            mock_extract.assert_called_once_with("http://example.com/file.txt")

            # Verify success with local driver
            from griptape_nodes.retained_mode.events.static_file_events import (
                CreateStaticFileDownloadUrlResultSuccess,
            )

            assert isinstance(result, CreateStaticFileDownloadUrlResultSuccess)
            assert result.url == "http://signed-url.com"

            # Verify local storage driver was used
            assert mock_static_files_manager.storage_driver.create_signed_download_url.called

    @pytest.mark.asyncio
    async def test_create_download_url_from_path_exception_handling(
        self, mock_static_files_manager: StaticFilesManager
    ) -> None:
        """Test exception handling when creating download URL fails."""
        from griptape_nodes.retained_mode.events.static_file_events import CreateStaticFileDownloadUrlFromPathRequest

        # Mock storage driver to raise exception
        mock_static_files_manager.storage_driver.create_signed_download_url.side_effect = RuntimeError(
            "Failed to create URL"
        )

        # Test with local file path
        request = CreateStaticFileDownloadUrlFromPathRequest(file_path="file:///path/to/file.txt")

        result = await mock_static_files_manager.on_handle_create_static_file_download_url_from_path_request(request)

        # Verify failure
        from griptape_nodes.retained_mode.events.static_file_events import CreateStaticFileDownloadUrlResultFailure

        assert isinstance(result, CreateStaticFileDownloadUrlResultFailure)
        assert "Failed to create presigned URL" in result.error

    @pytest.mark.asyncio
    async def test_create_download_url_from_path_macro_path(
        self, mock_static_files_manager: StaticFilesManager
    ) -> None:
        """Test creating download URL from a macro path like {outputs}/file.png."""
        from pathlib import Path

        from griptape_nodes.retained_mode.events.project_events import GetPathForMacroResultSuccess
        from griptape_nodes.retained_mode.events.static_file_events import (
            CreateStaticFileDownloadUrlFromPathRequest,
            CreateStaticFileDownloadUrlResultSuccess,
        )

        resolved_path = Path("/mock/workspace/outputs/file.png")

        mock_static_files_manager.storage_driver.create_signed_download_url.return_value = "http://signed-url.com"
        mock_static_files_manager.storage_driver.get_asset_url.return_value = "http://asset-url.com"

        request = CreateStaticFileDownloadUrlFromPathRequest(file_path="{outputs}/file.png")

        with patch.object(
            mock_static_files_manager.engine,
            "handle_request",
            return_value=GetPathForMacroResultSuccess(
                result_details="resolved",
                resolved_path=Path("outputs/file.png"),
                absolute_path=resolved_path,
            ),
        ):
            result = await mock_static_files_manager.on_handle_create_static_file_download_url_from_path_request(
                request
            )

        assert isinstance(result, CreateStaticFileDownloadUrlResultSuccess)
        # Verify the storage driver was called with the resolved path
        call_args = mock_static_files_manager.storage_driver.create_signed_download_url.call_args
        assert call_args[0][0] == Path("/mock/workspace/outputs/file.png")

    @pytest.mark.asyncio
    async def test_create_download_url_from_path_macro_path_resolution_failure(
        self, mock_static_files_manager: StaticFilesManager
    ) -> None:
        """Test failure when macro path resolution fails."""
        from griptape_nodes.retained_mode.events.project_events import (
            GetPathForMacroResultFailure,
            PathResolutionFailureReason,
        )
        from griptape_nodes.retained_mode.events.static_file_events import (
            CreateStaticFileDownloadUrlFromPathRequest,
            CreateStaticFileDownloadUrlResultFailure,
        )

        request = CreateStaticFileDownloadUrlFromPathRequest(file_path="{outputs}/file.png")

        with patch.object(
            mock_static_files_manager.engine,
            "handle_request",
            return_value=GetPathForMacroResultFailure(
                result_details="missing variables",
                failure_reason=PathResolutionFailureReason.MISSING_REQUIRED_VARIABLES,
                missing_variables={"outputs"},
            ),
        ):
            result = await mock_static_files_manager.on_handle_create_static_file_download_url_from_path_request(
                request
            )

        assert isinstance(result, CreateStaticFileDownloadUrlResultFailure)
        assert "macro resolution failed" in result.error

    @pytest.mark.asyncio
    async def test_create_download_url_from_path_macro_syntax_error(
        self, mock_static_files_manager: StaticFilesManager
    ) -> None:
        """Test failure when the file path has invalid macro syntax (e.g. unclosed brace)."""
        from griptape_nodes.retained_mode.events.static_file_events import (
            CreateStaticFileDownloadUrlFromPathRequest,
            CreateStaticFileDownloadUrlResultFailure,
        )

        # Unclosed brace triggers MacroSyntaxError
        request = CreateStaticFileDownloadUrlFromPathRequest(file_path="{outputs/file.png")

        result = await mock_static_files_manager.on_handle_create_static_file_download_url_from_path_request(request)

        assert isinstance(result, CreateStaticFileDownloadUrlResultFailure)
        assert "invalid macro syntax" in result.error

    @pytest.mark.asyncio
    async def test_create_download_url_from_path_metadata_only(
        self, mock_static_files_manager: StaticFilesManager, tmp_path: Path
    ) -> None:
        """Test metadata_only extracts provider metadata, serves the original file, and skips preview generation."""
        from griptape_nodes.retained_mode.events.static_file_events import (
            CreateStaticFileDownloadUrlFromPathRequest,
            CreateStaticFileDownloadUrlFromPathResultSuccess,
        )

        source_file = tmp_path / "clip.mov"
        source_file.write_bytes(b"not a real video")

        extract_metadata = AsyncMock(return_value={"width": 1920, "height": 1080, "codec": "prores"})
        mock_static_files_manager.engine.artifact_manager.extract_artifact_metadata = extract_metadata

        mock_static_files_manager.storage_driver.create_signed_download_url.return_value = "http://signed-url.com"
        mock_static_files_manager.storage_driver.get_asset_url.return_value = "http://asset-url.com"

        # preview=True alongside metadata_only proves metadata_only takes precedence
        request = CreateStaticFileDownloadUrlFromPathRequest(
            file_path=str(source_file), preview=True, metadata_only=True
        )

        with patch.object(mock_static_files_manager, "_generate_preview_if_needed") as mock_generate_preview:
            result = await mock_static_files_manager.on_handle_create_static_file_download_url_from_path_request(
                request
            )

        assert isinstance(result, CreateStaticFileDownloadUrlFromPathResultSuccess)
        assert result.artifact_metadata == {"width": 1920, "height": 1080, "codec": "prores"}
        extract_metadata.assert_awaited_once_with(str(source_file))
        mock_generate_preview.assert_not_called()
        # The original file is served, not a preview
        mock_static_files_manager.storage_driver.create_signed_download_url.assert_called_once_with(source_file)

    @pytest.mark.asyncio
    async def test_create_download_url_from_path_metadata_only_workspace_relative(
        self, mock_static_files_manager: StaticFilesManager, tmp_path: Path
    ) -> None:
        """Test metadata_only resolves workspace-relative paths to the file the driver serves."""
        from griptape_nodes.retained_mode.events.static_file_events import (
            CreateStaticFileDownloadUrlFromPathRequest,
            CreateStaticFileDownloadUrlFromPathResultSuccess,
        )

        source_file = tmp_path / "outputs" / "clip.mov"
        source_file.parent.mkdir()
        source_file.write_bytes(b"not a real video")
        mock_static_files_manager.config_manager.workspace_path = tmp_path

        extract_metadata = AsyncMock(return_value={"codec": "prores"})
        mock_static_files_manager.engine.artifact_manager.extract_artifact_metadata = extract_metadata

        mock_static_files_manager.storage_driver.create_signed_download_url.return_value = "http://signed-url.com"
        mock_static_files_manager.storage_driver.get_asset_url.return_value = "http://asset-url.com"

        request = CreateStaticFileDownloadUrlFromPathRequest(file_path="outputs/clip.mov", metadata_only=True)

        result = await mock_static_files_manager.on_handle_create_static_file_download_url_from_path_request(request)

        assert isinstance(result, CreateStaticFileDownloadUrlFromPathResultSuccess)
        assert result.artifact_metadata == {"codec": "prores"}
        # The probe targets the workspace-resolved path, not the CWD-relative one
        extract_metadata.assert_awaited_once_with(str(source_file))

    @pytest.mark.asyncio
    async def test_create_download_url_from_path_metadata_only_extraction_error_still_succeeds(
        self, mock_static_files_manager: StaticFilesManager, tmp_path: Path
    ) -> None:
        """Test the never-fail policy: a raising provider must not break URL creation."""
        from griptape_nodes.retained_mode.events.static_file_events import (
            CreateStaticFileDownloadUrlFromPathRequest,
            CreateStaticFileDownloadUrlFromPathResultSuccess,
        )

        source_file = tmp_path / "clip.mov"
        source_file.write_bytes(b"not a real video")

        extract_metadata = AsyncMock(side_effect=RuntimeError("third-party provider exploded"))
        mock_static_files_manager.engine.artifact_manager.extract_artifact_metadata = extract_metadata
        mock_static_files_manager.storage_driver.create_signed_download_url.return_value = "http://signed-url.com"
        mock_static_files_manager.storage_driver.get_asset_url.return_value = "http://asset-url.com"

        request = CreateStaticFileDownloadUrlFromPathRequest(file_path=str(source_file), metadata_only=True)

        result = await mock_static_files_manager.on_handle_create_static_file_download_url_from_path_request(request)

        assert isinstance(result, CreateStaticFileDownloadUrlFromPathResultSuccess)
        assert result.artifact_metadata is None
        assert result.url == "http://signed-url.com"

    @pytest.mark.asyncio
    async def test_create_download_url_from_path_metadata_only_missing_file(
        self, mock_static_files_manager: StaticFilesManager
    ) -> None:
        """Test metadata_only on a non-local path still succeeds with no metadata and no provider probe."""
        from griptape_nodes.retained_mode.events.static_file_events import (
            CreateStaticFileDownloadUrlFromPathRequest,
            CreateStaticFileDownloadUrlFromPathResultSuccess,
        )

        extract_metadata = AsyncMock()
        mock_static_files_manager.engine.artifact_manager.extract_artifact_metadata = extract_metadata
        mock_static_files_manager.storage_driver.create_signed_download_url.return_value = "http://signed-url.com"
        mock_static_files_manager.storage_driver.get_asset_url.return_value = "http://asset-url.com"

        request = CreateStaticFileDownloadUrlFromPathRequest(file_path="/does/not/exist/clip.mov", metadata_only=True)

        result = await mock_static_files_manager.on_handle_create_static_file_download_url_from_path_request(request)

        assert isinstance(result, CreateStaticFileDownloadUrlFromPathResultSuccess)
        assert result.artifact_metadata is None
        extract_metadata.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_preview_failure_serves_original_with_reason_and_warning(
        self,
        mock_static_files_manager: StaticFilesManager,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A failed preview falls back to the original file, names why, and logs at WARNING.

        Without the reason and a visible log line, the editor renders an
        unexplained full-size image or an empty frame and the engine says nothing.
        """
        import logging

        from griptape_nodes.retained_mode.events.artifact_events import GetPreviewForArtifactResultFailure
        from griptape_nodes.retained_mode.events.static_file_events import (
            CreateStaticFileDownloadUrlFromPathRequest,
            CreateStaticFileDownloadUrlFromPathResultSuccess,
        )

        source_file = tmp_path / "image.png"
        source_file.write_bytes(b"not a real png")

        provider_class = Mock()
        provider_class.get_friendly_name.return_value = "Image"
        registry = mock_static_files_manager.engine.artifact_manager._registry
        registry.get_provider_classes_by_format.return_value = [provider_class]
        mock_static_files_manager.engine.ahandle_request = AsyncMock(
            return_value=GetPreviewForArtifactResultFailure(result_details="source file not found")
        )
        mock_static_files_manager.storage_driver.create_signed_download_url.return_value = "http://signed-url.com"
        mock_static_files_manager.storage_driver.get_asset_url.return_value = "http://asset-url.com"

        request = CreateStaticFileDownloadUrlFromPathRequest(file_path=str(source_file), preview=True)

        with caplog.at_level(logging.WARNING, logger="griptape_nodes"):
            result = await mock_static_files_manager.on_handle_create_static_file_download_url_from_path_request(
                request
            )

        assert isinstance(result, CreateStaticFileDownloadUrlFromPathResultSuccess)
        assert result.preview_failure_reason is not None
        assert "source file not found" in result.preview_failure_reason
        # The ORIGINAL file is served, not a preview path
        mock_static_files_manager.storage_driver.create_signed_download_url.assert_called_once_with(source_file)
        warning_messages = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        assert any("Preview unavailable" in m for m in warning_messages)

    @pytest.mark.asyncio
    async def test_extensionless_file_serves_original_without_preview(
        self, mock_static_files_manager: StaticFilesManager, tmp_path: Path
    ) -> None:
        """A file with no extension has no preview pipeline; the original is served, no reason set."""
        from griptape_nodes.retained_mode.events.static_file_events import (
            CreateStaticFileDownloadUrlFromPathRequest,
            CreateStaticFileDownloadUrlFromPathResultSuccess,
        )

        source_file = tmp_path / "README"
        source_file.write_bytes(b"plain text")

        mock_static_files_manager.storage_driver.create_signed_download_url.return_value = "http://signed-url.com"
        mock_static_files_manager.storage_driver.get_asset_url.return_value = "http://asset-url.com"

        request = CreateStaticFileDownloadUrlFromPathRequest(file_path=str(source_file), preview=True)

        result = await mock_static_files_manager.on_handle_create_static_file_download_url_from_path_request(request)

        assert isinstance(result, CreateStaticFileDownloadUrlFromPathResultSuccess)
        assert result.preview_failure_reason is None
        mock_static_files_manager.storage_driver.create_signed_download_url.assert_called_once_with(source_file)

    @pytest.mark.asyncio
    async def test_unsupported_format_serves_original_without_preview(
        self, mock_static_files_manager: StaticFilesManager, tmp_path: Path
    ) -> None:
        """A format with no registered provider is not a failure; the original is served."""
        source_file = tmp_path / "notes.txt"
        registry = mock_static_files_manager.engine.artifact_manager._registry
        registry.get_provider_classes_by_format.return_value = []

        resolution = await mock_static_files_manager._generate_preview_if_needed(source_file, None)

        assert resolution.path_to_serve == source_file
        assert resolution.preview_failure_reason is None

    @pytest.mark.asyncio
    async def test_missing_source_fallback_logs_debug_not_warning(
        self,
        mock_static_files_manager: StaticFilesManager,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A vanished source stays at DEBUG — it's routine and fires once per component.

        The reason still reaches the editor via preview_failure_reason; only the
        log level distinguishes the unactionable case from real failures.
        """
        import logging

        from griptape_nodes.retained_mode.events.artifact_events import GetPreviewForArtifactResultFailure
        from griptape_nodes.retained_mode.events.static_file_events import (
            CreateStaticFileDownloadUrlFromPathRequest,
            CreateStaticFileDownloadUrlFromPathResultSuccess,
        )

        source_file = tmp_path / "image.png"
        source_file.write_bytes(b"not a real png")

        provider_class = Mock()
        provider_class.get_friendly_name.return_value = "Image"
        registry = mock_static_files_manager.engine.artifact_manager._registry
        registry.get_provider_classes_by_format.return_value = [provider_class]
        mock_static_files_manager.engine.ahandle_request = AsyncMock(
            return_value=GetPreviewForArtifactResultFailure(
                result_details="source file not found", source_file_missing=True
            )
        )
        mock_static_files_manager.storage_driver.create_signed_download_url.return_value = "http://signed-url.com"
        mock_static_files_manager.storage_driver.get_asset_url.return_value = "http://asset-url.com"

        request = CreateStaticFileDownloadUrlFromPathRequest(file_path=str(source_file), preview=True)

        with caplog.at_level(logging.DEBUG, logger="griptape_nodes"):
            result = await mock_static_files_manager.on_handle_create_static_file_download_url_from_path_request(
                request
            )

        assert isinstance(result, CreateStaticFileDownloadUrlFromPathResultSuccess)
        assert result.preview_failure_reason is not None
        fallback_records = [r for r in caplog.records if "Preview unavailable" in r.message]
        assert fallback_records
        assert all(r.levelno == logging.DEBUG for r in fallback_records)

    @pytest.mark.asyncio
    async def test_preview_generation_exception_falls_back_with_reason(
        self, mock_static_files_manager: StaticFilesManager, tmp_path: Path
    ) -> None:
        """An exception escaping preview generation still serves the original, with the reason."""
        from griptape_nodes.retained_mode.events.static_file_events import (
            CreateStaticFileDownloadUrlFromPathRequest,
            CreateStaticFileDownloadUrlFromPathResultSuccess,
        )

        source_file = tmp_path / "image.png"
        source_file.write_bytes(b"not a real png")

        mock_static_files_manager.storage_driver.create_signed_download_url.return_value = "http://signed-url.com"
        mock_static_files_manager.storage_driver.get_asset_url.return_value = "http://asset-url.com"

        request = CreateStaticFileDownloadUrlFromPathRequest(file_path=str(source_file), preview=True)

        with patch.object(
            mock_static_files_manager,
            "_generate_preview_if_needed",
            AsyncMock(side_effect=RuntimeError("provider blew up")),
        ):
            result = await mock_static_files_manager.on_handle_create_static_file_download_url_from_path_request(
                request
            )

        assert isinstance(result, CreateStaticFileDownloadUrlFromPathResultSuccess)
        assert result.preview_failure_reason == "provider blew up"
        mock_static_files_manager.storage_driver.create_signed_download_url.assert_called_once_with(source_file)

    @pytest.mark.asyncio
    async def test_preview_success_has_no_failure_reason(
        self, mock_static_files_manager: StaticFilesManager, tmp_path: Path
    ) -> None:
        """A served preview carries no failure reason."""
        from griptape_nodes.retained_mode.events.artifact_events import GetPreviewForArtifactResultSuccess
        from griptape_nodes.retained_mode.events.static_file_events import (
            CreateStaticFileDownloadUrlFromPathRequest,
            CreateStaticFileDownloadUrlFromPathResultSuccess,
        )

        source_file = tmp_path / "image.png"
        source_file.write_bytes(b"not a real png")
        preview_path = tmp_path / ".griptape-nodes-previews" / "image.png.webp"

        provider_class = Mock()
        provider_class.get_friendly_name.return_value = "Image"
        registry = mock_static_files_manager.engine.artifact_manager._registry
        registry.get_provider_classes_by_format.return_value = [provider_class]
        mock_static_files_manager.engine.ahandle_request = AsyncMock(
            return_value=GetPreviewForArtifactResultSuccess(
                result_details="ok", paths_to_preview=str(preview_path), artifact_metadata={"width": 100}
            )
        )
        mock_static_files_manager.storage_driver.create_signed_download_url.return_value = "http://signed-url.com"
        mock_static_files_manager.storage_driver.get_asset_url.return_value = "http://asset-url.com"

        request = CreateStaticFileDownloadUrlFromPathRequest(file_path=str(source_file), preview=True)

        result = await mock_static_files_manager.on_handle_create_static_file_download_url_from_path_request(request)

        assert isinstance(result, CreateStaticFileDownloadUrlFromPathResultSuccess)
        assert result.preview_failure_reason is None
        assert result.artifact_metadata == {"width": 100}
        mock_static_files_manager.storage_driver.create_signed_download_url.assert_called_once_with(preview_path)

    @pytest.mark.asyncio
    async def test_preview_request_carries_original_macro(
        self, mock_static_files_manager: StaticFilesManager, tmp_path: Path
    ) -> None:
        """The preview request preserves the caller's macro template.

        Preview metadata records the macro template as source_macro_path; re-wrapping
        the resolved absolute path bakes a machine-specific path into a file that
        lives inside the project (griptape-ai/internal#240, Lead 1).
        """
        from griptape_nodes.retained_mode.events.artifact_events import (
            GetPreviewForArtifactRequest,
            GetPreviewForArtifactResultSuccess,
        )
        from griptape_nodes.retained_mode.events.project_events import GetPathForMacroResultSuccess
        from griptape_nodes.retained_mode.events.static_file_events import (
            CreateStaticFileDownloadUrlFromPathRequest,
            CreateStaticFileDownloadUrlFromPathResultSuccess,
        )

        resolved_path = tmp_path / "outputs" / "file.png"

        provider_class = Mock()
        provider_class.get_friendly_name.return_value = "Image"
        registry = mock_static_files_manager.engine.artifact_manager._registry
        registry.get_provider_classes_by_format.return_value = [provider_class]
        mock_static_files_manager.engine.handle_request = Mock(
            return_value=GetPathForMacroResultSuccess(
                result_details="resolved",
                resolved_path=Path("outputs/file.png"),
                absolute_path=resolved_path,
            )
        )
        mock_static_files_manager.engine.ahandle_request = AsyncMock(
            return_value=GetPreviewForArtifactResultSuccess(
                result_details="ok", paths_to_preview=str(tmp_path / "file.png.webp")
            )
        )
        mock_static_files_manager.storage_driver.create_signed_download_url.return_value = "http://signed-url.com"
        mock_static_files_manager.storage_driver.get_asset_url.return_value = "http://asset-url.com"

        request = CreateStaticFileDownloadUrlFromPathRequest(file_path="{outputs}/file.png", preview=True)

        result = await mock_static_files_manager.on_handle_create_static_file_download_url_from_path_request(request)

        assert isinstance(result, CreateStaticFileDownloadUrlFromPathResultSuccess)
        await_args = mock_static_files_manager.engine.ahandle_request.await_args
        assert await_args is not None
        preview_request = await_args.args[0]
        assert isinstance(preview_request, GetPreviewForArtifactRequest)
        assert preview_request.macro_path.parsed_macro.template == "{outputs}/file.png"

    @pytest.mark.asyncio
    async def test_preview_request_wraps_plain_path_when_no_macro(
        self, mock_static_files_manager: StaticFilesManager, tmp_path: Path
    ) -> None:
        """A plain path request (no macro variables) keeps today's resolved-path wrap."""
        from griptape_nodes.retained_mode.events.artifact_events import (
            GetPreviewForArtifactRequest,
            GetPreviewForArtifactResultSuccess,
        )
        from griptape_nodes.retained_mode.events.static_file_events import (
            CreateStaticFileDownloadUrlFromPathRequest,
            CreateStaticFileDownloadUrlFromPathResultSuccess,
        )

        source_file = tmp_path / "image.png"
        source_file.write_bytes(b"not a real png")

        provider_class = Mock()
        provider_class.get_friendly_name.return_value = "Image"
        registry = mock_static_files_manager.engine.artifact_manager._registry
        registry.get_provider_classes_by_format.return_value = [provider_class]
        mock_static_files_manager.engine.ahandle_request = AsyncMock(
            return_value=GetPreviewForArtifactResultSuccess(
                result_details="ok", paths_to_preview=str(tmp_path / "image.png.webp")
            )
        )
        mock_static_files_manager.storage_driver.create_signed_download_url.return_value = "http://signed-url.com"
        mock_static_files_manager.storage_driver.get_asset_url.return_value = "http://asset-url.com"

        request = CreateStaticFileDownloadUrlFromPathRequest(file_path=str(source_file), preview=True)

        result = await mock_static_files_manager.on_handle_create_static_file_download_url_from_path_request(request)

        assert isinstance(result, CreateStaticFileDownloadUrlFromPathResultSuccess)
        await_args = mock_static_files_manager.engine.ahandle_request.await_args
        assert await_args is not None
        preview_request = await_args.args[0]
        assert isinstance(preview_request, GetPreviewForArtifactRequest)
        assert preview_request.macro_path.parsed_macro.template == str(source_file)


class TestStaticFilesManagerPaddedCollisions:
    """A CREATE_NEW static save that collides lands on the situation macro's padded index."""

    def test_second_create_new_save_lands_on_padded_name(self, engine: Engine, tmp_path: Path) -> None:
        """Second save of the same name becomes image_001.png, per the save_static_file macro."""
        original_workspace = engine.config_manager.workspace_path
        engine.config_manager.workspace_path = tmp_path
        try:
            manager = engine.static_files_manager
            first_url = manager.save_static_file_in(None, b"first", "image.png", ExistingFilePolicy.CREATE_NEW)
            second_url = manager.save_static_file_in(None, b"second", "image.png", ExistingFilePolicy.CREATE_NEW)
        finally:
            engine.config_manager.workspace_path = original_workspace

        assert "image.png" in first_url
        assert "image_001.png" in second_url
        assert (tmp_path / "staticfiles" / "image.png").read_bytes() == b"first"
        assert (tmp_path / "staticfiles" / "image_001.png").read_bytes() == b"second"


class TestStaticFilesManagerResolveStaticFilePath:
    """Test StaticFilesManager._resolve_static_file_path() method."""

    @pytest.fixture
    def mock_static_files_manager(self) -> StaticFilesManager:
        """Create a StaticFilesManager with mocked dependencies."""
        mock_config = Mock()
        mock_config.get_config_value.return_value = "local"
        mock_config.workspace_path = Path("/mock/workspace")
        with patch("griptape_nodes.retained_mode.managers.static_files_manager.LocalStorageDriver"):
            manager = StaticFilesManager(
                config_manager=mock_config,
                secrets_manager=Mock(),
                event_manager=None,
                engine=_route_resolution_through_dispatch(Mock()),
            )
        return manager

    def test_resolve_returns_path_and_policy_on_success(self, mock_static_files_manager: StaticFilesManager) -> None:
        """Returns ResolvedStaticFilePath with the resolved absolute path and mapped policy."""
        from griptape_nodes.common.project_templates.situation import (
            SituationFilePolicy,
            SituationPolicy,
            SituationTemplate,
        )
        from griptape_nodes.retained_mode.events.project_events import (
            GetPathForMacroResultSuccess,
            GetSituationResultSuccess,
        )

        situation = SituationTemplate(
            name="save_static_file",
            macro="{workflow_dir?:/}staticfiles/{file_name_base}.{file_extension}",
            policy=SituationPolicy(on_collision=SituationFilePolicy.OVERWRITE, create_dirs=True),
        )
        workspace_dir = Path("/workflow")
        absolute_path = workspace_dir / "staticfiles/output.png"
        expected_relative_path = Path("staticfiles/output.png")

        def handle_request(request: object) -> object:
            from griptape_nodes.retained_mode.events.project_events import (
                GetPathForMacroRequest,
                GetSituationRequest,
            )

            if isinstance(request, GetSituationRequest):
                return GetSituationResultSuccess(situation=situation, result_details="ok")
            if isinstance(request, GetPathForMacroRequest):
                return GetPathForMacroResultSuccess(
                    resolved_path=absolute_path,
                    absolute_path=absolute_path,
                    result_details="ok",
                )
            msg = f"Unexpected request: {request}"
            raise AssertionError(msg)

        mock_config_manager = Mock()
        mock_config_manager.get_config_value.return_value = str(workspace_dir)
        mock_config_manager.workspace_path = workspace_dir
        mock_static_files_manager.config_manager = mock_config_manager

        with patch.object(mock_static_files_manager.engine, "handle_request", side_effect=handle_request):
            result = mock_static_files_manager._resolve_static_file_path(None, "output.png")

        assert isinstance(result, ResolvedStaticFilePath)
        assert result.path == expected_relative_path
        assert result.policy == ExistingFilePolicy.OVERWRITE
        # The situation macro travels along with the index slot unbound, so a CREATE_NEW
        # write can walk the macro's padded index instead of synthesizing `_1`.
        assert result.macro_path is not None
        assert result.macro_path.variables == {"file_name_base": "output", "file_extension": "png"}

    def test_resolve_fails_when_situation_not_found(self, mock_static_files_manager: StaticFilesManager) -> None:
        """Says the save_static_file situation is missing when the project template has none."""
        from griptape_nodes.retained_mode.events.project_events import GetSituationResultFailure

        with patch.object(
            mock_static_files_manager.engine,
            "handle_request",
            return_value=GetSituationResultFailure(result_details="situation not found"),
        ):
            result = mock_static_files_manager._resolve_static_file_path(None, "output.png")

        assert result == StaticFilePathFailure(
            reason="the project template is missing the 'save_static_file' situation"
        )

    def test_resolve_fails_when_macro_parsing_fails(self, mock_static_files_manager: StaticFilesManager) -> None:
        """Says the situation's path is not valid when its macro cannot be parsed."""
        from griptape_nodes.common.macro_parser import MacroSyntaxError
        from griptape_nodes.common.project_templates.situation import (
            SituationFilePolicy,
            SituationPolicy,
            SituationTemplate,
        )
        from griptape_nodes.retained_mode.events.project_events import GetSituationResultSuccess

        situation = SituationTemplate(
            name="save_static_file",
            macro="valid/{file_name_base}.{file_extension}",
            policy=SituationPolicy(on_collision=SituationFilePolicy.OVERWRITE, create_dirs=True),
        )

        with (
            patch.object(
                mock_static_files_manager.engine,
                "handle_request",
                return_value=GetSituationResultSuccess(situation=situation, result_details="ok"),
            ),
            patch(
                "griptape_nodes.retained_mode.managers.static_files_manager.ParsedMacro",
                side_effect=MacroSyntaxError("bad macro"),
            ),
        ):
            result = mock_static_files_manager._resolve_static_file_path(None, "output.png")

        assert isinstance(result, StaticFilePathFailure)
        assert result.reason.startswith("the 'save_static_file' situation's path ")
        assert result.reason.endswith("is not valid: bad macro")

    def test_resolve_fails_with_the_resolvers_reason_when_path_resolution_fails(
        self, mock_static_files_manager: StaticFilesManager
    ) -> None:
        """Passes on the resolver's message, which names the cause, rather than blaming the situation."""
        from griptape_nodes.common.project_templates.situation import (
            SituationFilePolicy,
            SituationPolicy,
            SituationTemplate,
        )
        from griptape_nodes.retained_mode.events.project_events import (
            GetPathForMacroResultFailure,
            GetSituationResultSuccess,
            PathResolutionFailureReason,
        )

        situation = SituationTemplate(
            name="save_static_file",
            macro="{workflow_dir?:/}staticfiles/{file_name_base}.{file_extension}",
            policy=SituationPolicy(on_collision=SituationFilePolicy.OVERWRITE, create_dirs=True),
        )

        def handle_request(request: object) -> object:
            from griptape_nodes.retained_mode.events.project_events import (
                GetPathForMacroRequest,
                GetSituationRequest,
            )

            if isinstance(request, GetSituationRequest):
                return GetSituationResultSuccess(situation=situation, result_details="ok")
            if isinstance(request, GetPathForMacroRequest):
                return GetPathForMacroResultFailure(
                    result_details="could not resolve",
                    failure_reason=PathResolutionFailureReason.MACRO_RESOLUTION_ERROR,
                    missing_variables=set(),
                )
            msg = f"Unexpected request: {request}"
            raise AssertionError(msg)

        with patch.object(mock_static_files_manager.engine, "handle_request", side_effect=handle_request):
            result = mock_static_files_manager._resolve_static_file_path(None, "output.png")

        assert result == StaticFilePathFailure(
            reason="the 'save_static_file' situation's path could not be resolved. could not resolve"
        )

    def test_resolve_falls_back_to_workspace_staticfiles_when_path_is_outside_workspace(
        self, mock_static_files_manager: StaticFilesManager, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Falls back to workspace staticfiles directory when resolved path is outside workspace."""
        import logging

        from griptape_nodes.common.project_templates.situation import (
            SituationFilePolicy,
            SituationPolicy,
            SituationTemplate,
        )
        from griptape_nodes.retained_mode.events.project_events import (
            GetPathForMacroResultSuccess,
            GetSituationResultSuccess,
        )

        situation = SituationTemplate(
            name="save_static_file",
            macro="{workflow_dir?:/}staticfiles/{file_name_base}.{file_extension}",
            policy=SituationPolicy(on_collision=SituationFilePolicy.OVERWRITE, create_dirs=True),
        )
        workspace_dir = Path("/mock/workspace")
        # Workflow is outside the workspace (e.g., saved in Downloads)
        outside_path = Path("/Users/user/Downloads/staticfiles/output.png")

        def handle_request(request: object) -> object:
            from griptape_nodes.retained_mode.events.project_events import (
                GetPathForMacroRequest,
                GetSituationRequest,
            )

            if isinstance(request, GetSituationRequest):
                return GetSituationResultSuccess(situation=situation, result_details="ok")
            if isinstance(request, GetPathForMacroRequest):
                return GetPathForMacroResultSuccess(
                    resolved_path=outside_path,
                    absolute_path=outside_path,
                    result_details="ok",
                )
            msg = f"Unexpected request: {request}"
            raise AssertionError(msg)

        mock_config_manager = Mock()
        mock_config_manager.get_config_value.side_effect = lambda key, **kwargs: (
            str(workspace_dir) if key == "workspace_directory" else kwargs.get("default", "staticfiles")
        )
        mock_config_manager.workspace_path = workspace_dir
        mock_static_files_manager.config_manager = mock_config_manager

        with (
            patch.object(mock_static_files_manager.engine, "handle_request", side_effect=handle_request),
            caplog.at_level(logging.WARNING, logger="griptape_nodes"),
        ):
            result = mock_static_files_manager._resolve_static_file_path(None, "output.png")

        assert isinstance(result, ResolvedStaticFilePath)
        assert result.path == Path("staticfiles/output.png")
        assert result.policy == ExistingFilePolicy.OVERWRITE
        assert "outside workspace" in caplog.text
        # The fallback replaced the macro's target, so the macro no longer describes the write.
        assert result.macro_path is None


class TestStaticFilesManagerCreateUploadUrl:
    """Test StaticFilesManager.on_handle_create_static_file_upload_url_request()."""

    @pytest.fixture
    def mock_static_files_manager(self) -> StaticFilesManager:
        """Create a StaticFilesManager with mocked dependencies."""
        mock_config = Mock()
        mock_config.get_config_value.return_value = "local"
        mock_config.workspace_path = Path("/mock/workspace")
        with patch("griptape_nodes.retained_mode.managers.static_files_manager.LocalStorageDriver"):
            manager = StaticFilesManager(config_manager=mock_config, secrets_manager=Mock(), event_manager=None)
        manager.storage_driver = Mock()  # type: ignore[assignment]
        return manager

    def test_upload_url_success_passes_file_metadata_to_storage_driver(
        self, mock_static_files_manager: StaticFilesManager
    ) -> None:
        """on_handle_create_static_file_upload_url_request passes file_metadata to create_signed_upload_url."""
        resolved_path = Path("staticfiles/image.png")
        mock_metadata = SidecarContent()
        resolved = ResolvedStaticFilePath(
            path=resolved_path, policy=ExistingFilePolicy.OVERWRITE, file_metadata=mock_metadata
        )

        mock_static_files_manager.storage_driver.create_signed_upload_url.return_value = {
            "url": "https://example.com/upload",
            "headers": {},
            "method": "PUT",
            "file_path": "staticfiles/image.png",
        }
        mock_static_files_manager.storage_driver.get_asset_url.return_value = "https://example.com/image.png"

        with patch.object(mock_static_files_manager, "_resolve_static_file_path", return_value=resolved):
            result = mock_static_files_manager.on_handle_create_static_file_upload_url_request(
                CreateStaticFileUploadUrlRequest(file_name="image.png")
            )

        assert isinstance(result, CreateStaticFileUploadUrlResultSuccess)
        mock_static_files_manager.storage_driver.create_signed_upload_url.assert_called_once_with(
            resolved_path, ExistingFilePolicy.OVERWRITE, file_metadata=mock_metadata, macro_path=None, workflow=None
        )

    def test_upload_url_passes_resolved_policy_and_returns_drivers_final_path(
        self, mock_static_files_manager: StaticFilesManager
    ) -> None:
        """The resolved collision policy and macro reach create_signed_upload_url.

        The result's file_url must come from the path the driver actually claimed, not the
        requested name, so the editor points at the file that was really created.
        """
        resolved_path = Path("inputs/clip.mp4")
        mock_metadata = SidecarContent()
        macro_path = MacroPath(
            parsed_macro=ParsedMacro("{inputs}/{file_name_base}{###?:^_}.{file_extension}"),
            variables={"file_name_base": "clip", "file_extension": "mp4"},
        )
        resolved = ResolvedStaticFilePath(
            path=resolved_path,
            policy=ExistingFilePolicy.CREATE_NEW,
            file_metadata=mock_metadata,
            macro_path=macro_path,
        )

        mock_static_files_manager.storage_driver.create_signed_upload_url.return_value = {
            "url": "https://example.com/upload",
            "headers": {},
            "method": "PUT",
            "file_path": "inputs/clip_001.mp4",
        }
        mock_static_files_manager.storage_driver.get_asset_url.return_value = "https://example.com/clip_001.mp4"
        workflow = Mock()

        with patch.object(mock_static_files_manager, "_resolve_static_file_path", return_value=resolved):
            result = mock_static_files_manager.on_handle_create_static_file_upload_url_request(
                CreateStaticFileUploadUrlRequest(file_name="clip.mp4"), workflow=workflow
            )

        assert isinstance(result, CreateStaticFileUploadUrlResultSuccess)
        mock_static_files_manager.storage_driver.create_signed_upload_url.assert_called_once_with(
            resolved_path,
            ExistingFilePolicy.CREATE_NEW,
            file_metadata=mock_metadata,
            macro_path=macro_path,
            workflow=workflow,
        )
        mock_static_files_manager.storage_driver.get_asset_url.assert_called_once_with(Path("inputs/clip_001.mp4"))
        assert result.file_url == "https://example.com/clip_001.mp4"

    def test_upload_url_unclaimable_destination_returns_artist_readable_failure(
        self, mock_static_files_manager: StaticFilesManager
    ) -> None:
        """A FileExistsError from the driver becomes a failure an artist can read."""
        resolved = ResolvedStaticFilePath(
            path=Path("inputs/clip.mp4"), policy=ExistingFilePolicy.FAIL, file_metadata=SidecarContent()
        )
        cause = (
            "Attempted to write to file 'inputs/clip.mp4'. Failed due to file already exists (policy: fail if exists)"
        )
        mock_static_files_manager.storage_driver.create_signed_upload_url.side_effect = FileExistsError(cause)

        with patch.object(mock_static_files_manager, "_resolve_static_file_path", return_value=resolved):
            result = mock_static_files_manager.on_handle_create_static_file_upload_url_request(
                CreateStaticFileUploadUrlRequest(file_name="clip.mp4")
            )

        assert isinstance(result, CreateStaticFileUploadUrlResultFailure)
        assert result.error == cause


class TestStaticFilesManagerBaseUrlTrailingSlash:
    """Test that static_server_base_url trailing slashes are stripped.

    Normalizing at construction keeps a configured override from reaching the storage driver as
    `https://host//workspace`. The resolved URL is only settled once initialization completes,
    so that is asserted in TestStaticFilesManagerOnAppInitializationComplete.
    """

    @pytest.fixture
    def mock_secrets_manager(self) -> Mock:
        """Mock SecretsManager for StaticFilesManager initialization."""
        return Mock()

    @pytest.mark.parametrize(
        ("configured_url", "expected_url"),
        [
            ("http://localhost:8124", "http://localhost:8124"),
            ("http://localhost:8124/", "http://localhost:8124"),
            ("http://localhost:8124///", "http://localhost:8124"),
            ("https://my-tunnel.ngrok.io/", "https://my-tunnel.ngrok.io"),
        ],
    )
    def test_init_strips_trailing_slashes(
        self, mock_secrets_manager: Mock, configured_url: str, expected_url: str
    ) -> None:
        """Trailing slashes on static_server_base_url are stripped before the driver sees it."""
        mock_config = Mock()
        mock_config.get_config_value.side_effect = lambda key, default=None: {
            "storage_backend": "local",
            "static_server_base_url": configured_url,
        }.get(key, default)
        mock_config.workspace_path = Path("/mock/workspace")

        with patch("griptape_nodes.retained_mode.managers.static_files_manager.LocalStorageDriver") as driver_cls:
            StaticFilesManager(config_manager=mock_config, secrets_manager=mock_secrets_manager, event_manager=None)

        assert driver_cls.call_args.kwargs["base_url"] == f"{expected_url}/workspace"


class TestStaticFilesManagerOnAppInitializationComplete:
    """Where on_app_initialization_complete points the storage driver.

    The engine serves nothing itself. A host process that serves the workspace sets
    `static_server_base_url` on the initialization payload, and the engine points there. With no
    host-provided server it assumes a configured override, or else where the host's server listens
    by default.
    """

    @pytest.fixture
    def mock_secrets_manager(self) -> Mock:
        return Mock()

    def _build_manager(self, mock_secrets_manager: Mock, configured_url: str | None) -> StaticFilesManager:
        from griptape_nodes.drivers.storage.local_storage_driver import LocalStorageDriver

        mock_config = Mock()
        mock_config.get_config_value.side_effect = lambda key, default=None: {
            "storage_backend": "local",
            "static_server_base_url": configured_url,
        }.get(key, default)
        mock_config.workspace_path = Path("/mock/workspace")

        with patch("griptape_nodes.retained_mode.managers.static_files_manager.LocalStorageDriver") as driver_cls:
            driver_cls.return_value = Mock(spec=LocalStorageDriver)
            manager = StaticFilesManager(
                config_manager=mock_config, secrets_manager=mock_secrets_manager, event_manager=None
            )
        return manager

    def _invoke_initialization(self, manager: StaticFilesManager, host_base_url: str | None = None) -> None:
        from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete

        manager.on_app_initialization_complete(AppInitializationComplete(static_server_base_url=host_base_url))

    def test_no_host_server_assumes_the_default_address(self, mock_secrets_manager: Mock) -> None:
        """With nothing reported and no override, URLs point where the host's server listens by default."""
        manager = self._build_manager(mock_secrets_manager, None)

        self._invoke_initialization(manager)

        assert manager.static_server_base_url == "http://localhost:8124"
        assert manager.storage_driver.base_url == "http://localhost:8124/workspace"

    def test_no_host_server_uses_a_configured_override(self, mock_secrets_manager: Mock) -> None:
        """A custom host (e.g. an ngrok tunnel) is advertised verbatim."""
        manager = self._build_manager(mock_secrets_manager, "https://my-tunnel.ngrok.io")

        self._invoke_initialization(manager)

        assert manager.static_server_base_url == "https://my-tunnel.ngrok.io"
        assert manager.storage_driver.base_url == "https://my-tunnel.ngrok.io/workspace"

    def test_access_before_initialization_complete_raises(self, mock_secrets_manager: Mock) -> None:
        """Reading the property before on_app_initialization_complete resolves it is a startup bug."""
        manager = self._build_manager(mock_secrets_manager, None)

        with pytest.raises(RuntimeError, match="static_server_base_url accessed before"):
            _ = manager.static_server_base_url

    def test_access_before_initialization_raises_even_with_an_override(self, mock_secrets_manager: Mock) -> None:
        """A configured override does not count as resolved: the host may still report its own server.

        The URL alone cannot answer "has initialization decided", because deciding there is no
        server at all leaves it None -- which is why settledness is tracked separately. See
        TestStaticServerUrlSettlement.
        """
        manager = self._build_manager(mock_secrets_manager, "https://my-tunnel.ngrok.io")

        with pytest.raises(RuntimeError, match="static_server_base_url accessed before"):
            _ = manager.static_server_base_url

    @pytest.mark.parametrize(
        ("configured_url", "expected_url"),
        [
            ("http://localhost:8124/", "http://localhost:8124"),
            ("http://localhost:8124///", "http://localhost:8124"),
            ("https://my-tunnel.ngrok.io/", "https://my-tunnel.ngrok.io"),
        ],
    )
    def test_configured_url_trailing_slashes_are_stripped(
        self, mock_secrets_manager: Mock, configured_url: str, expected_url: str
    ) -> None:
        """A trailing slash must not survive into the resolved URL or the workspace path."""
        manager = self._build_manager(mock_secrets_manager, configured_url)

        self._invoke_initialization(manager)

        assert manager.static_server_base_url == expected_url
        assert manager.storage_driver.base_url == f"{expected_url}/workspace"

    def test_override_configured_after_construction_is_honored(self, mock_secrets_manager: Mock) -> None:
        """Project activation can set the override after this manager is built, before app init."""
        manager = self._build_manager(mock_secrets_manager, None)
        manager.config_manager.get_config_value.side_effect = lambda key, default=None: {
            "storage_backend": "local",
            "static_server_base_url": "https://from-project.ngrok.io",
        }.get(key, default)

        self._invoke_initialization(manager)

        assert manager.static_server_base_url == "https://from-project.ngrok.io"
        assert manager.storage_driver.base_url == "https://from-project.ngrok.io/workspace"

    def test_host_provided_server_is_adopted(self, mock_secrets_manager: Mock) -> None:
        """When the host serves the workspace, the engine points at it."""
        manager = self._build_manager(mock_secrets_manager, None)

        self._invoke_initialization(manager, host_base_url="http://localhost:54321/")

        assert manager.static_server_base_url == "http://localhost:54321"
        assert manager.storage_driver.base_url == "http://localhost:54321/workspace"

    def test_host_provided_server_wins_over_a_configured_override(self, mock_secrets_manager: Mock) -> None:
        """The host resolves its own URL, including any override, so its answer is final."""
        manager = self._build_manager(mock_secrets_manager, "https://my-tunnel.ngrok.io")

        self._invoke_initialization(manager, host_base_url="http://localhost:54321")

        assert manager.static_server_base_url == "http://localhost:54321"

    def test_repeat_initialization_keeps_the_host_url(self, mock_secrets_manager: Mock) -> None:
        """A workflow executor completes initialization again without a URL; the host's answer stands."""
        manager = self._build_manager(mock_secrets_manager, None)

        self._invoke_initialization(manager, host_base_url="http://localhost:54321")
        self._invoke_initialization(manager)

        assert manager.static_server_base_url == "http://localhost:54321"
        assert manager.storage_driver.base_url == "http://localhost:54321/workspace"


class TestStaticFilesManagerCloudCredential:
    """The `StorageBackend.GTC` arm takes a license, and refuses a missing credential.

    Without these, reverting the credential resolution (or dropping the
    no-credential guard) leaves the suite green while either breaking
    license-only users or sending `Bearer None` to Cloud on every upload.
    """

    _BUCKET_ID = "bucket-123"
    _LICENSE = "eyJhbGciOiJFZERTQSJ9.eyJvcmdfaWQiOiJvIn0.sig"

    @pytest.fixture
    def gtc_config_manager(self) -> Mock:
        """A ConfigManager configured for the Griptape Cloud storage backend."""
        mock_config = Mock()
        mock_config.workspace_path = Path("/mock/workspace")
        mock_config.get_config_value.side_effect = lambda key, default=None: {
            "storage_backend": StorageBackend.GTC,
            "static_files_directory": "staticfiles",
            "static_server_base_url": None,
        }.get(key, default)
        return mock_config

    def _secrets(self, secrets: dict[str, str | None]) -> Mock:
        manager = Mock()
        manager.get_secret.side_effect = lambda name, **_kwargs: secrets.get(name)
        return manager

    def _build(self, config_manager: Mock, secrets: dict[str, str | None]) -> StaticFilesManager:
        return StaticFilesManager(
            config_manager=config_manager,
            secrets_manager=self._secrets(secrets),
            event_manager=None,
        )

    def test_license_only_builds_cloud_driver(self, gtc_config_manager: Mock) -> None:
        """The reported bug: a license with no GT_CLOUD_API_KEY must still reach Cloud."""
        manager = self._build(
            gtc_config_manager,
            {"GT_CLOUD_BUCKET_ID": self._BUCKET_ID, "GRIPTAPE_NODES_LICENSE": self._LICENSE},
        )

        assert isinstance(manager.storage_driver, GriptapeCloudStorageDriver)
        assert manager.storage_driver.api_key == self._LICENSE

    def test_api_key_only_builds_cloud_driver(self, gtc_config_manager: Mock) -> None:
        """Today's common setup is unchanged."""
        manager = self._build(
            gtc_config_manager,
            {"GT_CLOUD_BUCKET_ID": self._BUCKET_ID, "GT_CLOUD_API_KEY": "gt-the-key"},
        )

        assert isinstance(manager.storage_driver, GriptapeCloudStorageDriver)
        assert manager.storage_driver.api_key == "gt-the-key"

    def test_no_credential_falls_back_to_local_storage(self, gtc_config_manager: Mock) -> None:
        """A bucket but no credential must not yield a driver that sends "Bearer None"."""
        manager = self._build(gtc_config_manager, {"GT_CLOUD_BUCKET_ID": self._BUCKET_ID})

        assert isinstance(manager.storage_driver, LocalStorageDriver)

    def test_no_bucket_falls_back_to_local_storage(self, gtc_config_manager: Mock) -> None:
        """Pre-existing behavior: no bucket means local storage regardless of credential."""
        manager = self._build(gtc_config_manager, {"GRIPTAPE_NODES_LICENSE": self._LICENSE})

        assert isinstance(manager.storage_driver, LocalStorageDriver)

    def test_download_url_driver_accepts_a_license(self, gtc_config_manager: Mock) -> None:
        """`_create_cloud_storage_driver` backs the download-URL path for cloud assets."""
        manager = self._build(
            gtc_config_manager,
            {"GT_CLOUD_BUCKET_ID": self._BUCKET_ID, "GRIPTAPE_NODES_LICENSE": self._LICENSE},
        )

        driver = manager._create_cloud_storage_driver(self._BUCKET_ID)

        assert driver is not None
        assert driver.api_key == self._LICENSE

    def test_download_url_driver_is_none_without_a_credential(self, gtc_config_manager: Mock) -> None:
        """No credential yields no driver, so the caller reports the missing credential."""
        manager = self._build(gtc_config_manager, {"GT_CLOUD_BUCKET_ID": self._BUCKET_ID})

        assert manager._create_cloud_storage_driver(self._BUCKET_ID) is None

    def test_a_renewed_credential_reaches_the_next_upload_through_the_same_driver(
        self, gtc_config_manager: Mock
    ) -> None:
        """A session credential renews, and the driver lives as long as the manager."""
        secrets: dict[str, str | None] = {
            "GT_CLOUD_BUCKET_ID": self._BUCKET_ID,
            "GRIPTAPE_NODES_LICENSE": self._LICENSE,
        }
        manager = self._build(gtc_config_manager, secrets)
        driver = manager.storage_driver
        secrets["GRIPTAPE_NODES_LICENSE"] = "the renewed session token"

        assert manager.storage_driver is driver
        assert driver.api_key == "the renewed session token"


class TestStaticServerUrlSettlement:
    """The URL decision is awaited, not sampled.

    Resolution and its consumers (worker spawn) are both listeners on AppInitializationComplete,
    which fan out as unordered concurrent tasks -- so a consumer sampling the property races the
    resolver. `wait_for_static_server_base_url` is the ordering guarantee: it returns the decision,
    including the decision that no server will exist here.
    """

    @pytest.fixture
    def manager(self) -> StaticFilesManager:
        mock_config = Mock()
        mock_config.get_config_value.return_value = "local"
        mock_config.workspace_path = Path("/mock/workspace")
        with patch("griptape_nodes.retained_mode.managers.static_files_manager.LocalStorageDriver"):
            return StaticFilesManager(config_manager=mock_config, secrets_manager=Mock(), event_manager=None)

    def test_a_waiter_gets_the_url_decided_after_it_started_waiting(self, manager: StaticFilesManager) -> None:
        """The spawn-side shape: ask first, resolve second, still get the URL."""
        manager.storage_driver = Mock(spec=LocalStorageDriver)

        def resolve() -> None:
            # Deliberately not is_worker: that branch adopts GTN_ORCHESTRATOR_STATIC_SERVER_BASE_URL
            # from the ambient environment, which nothing here scrubs, so anyone with it exported
            # would fail on their own value. The host-provided branch is what this test wants.
            manager.on_app_initialization_complete(AppInitializationComplete(static_server_base_url="http://host:4242"))

        timer = threading.Timer(0.05, resolve)
        timer.start()
        try:
            assert manager.wait_for_static_server_base_url(5.0) == "http://host:4242"
        finally:
            timer.cancel()

    def test_no_server_is_a_decision_too(self, manager: StaticFilesManager) -> None:
        """Cloud storage resolves to no URL, and a waiter learns that immediately, not by timeout."""
        manager.storage_driver = Mock(spec=GriptapeCloudStorageDriver)

        manager.on_app_initialization_complete(AppInitializationComplete())

        started = time.monotonic()
        assert manager.wait_for_static_server_base_url(5.0) is None
        assert time.monotonic() - started < 1.0

    def test_a_failed_resolution_settles_as_no_url(self, manager: StaticFilesManager) -> None:
        """A raising resolution counts as a decision, so waiters do not hold their full timeout.

        It also has to read as "decided: no server" rather than "still deciding" -- the spawn path
        words its warning off that, and pointing an operator at slow initialization when resolution
        failed costs them the actual lead.
        """
        manager.storage_driver = Mock(spec=LocalStorageDriver)
        assert manager.static_server_base_url_settled is False

        with (
            patch.object(manager, "_resolve_static_server", side_effect=RuntimeError("resolution failed")),
            pytest.raises(RuntimeError, match="resolution failed"),
        ):
            manager.on_app_initialization_complete(AppInitializationComplete())

        assert manager.static_server_base_url_settled is True
        started = time.monotonic()
        assert manager.wait_for_static_server_base_url(5.0) is None
        assert time.monotonic() - started < 1.0


class TestStaticFilesManagerWatchesMintedFiles:
    """Local files a client mints a URL for are watched while the refresh_previews_on_file_change setting is on."""

    def _build_manager(
        self, *, setting_on: bool | None = None, is_worker: bool = False, max_files: object = None
    ) -> StaticFilesManager:
        # None leaves a setting out of the config, as for a user who never changed it.
        config_values: dict[str, object] = {"storage_backend": "local"}
        if setting_on is not None:
            config_values["refresh_previews_on_file_change"] = setting_on
        if max_files is not None:
            config_values["refresh_previews_max_files"] = max_files
        mock_config = Mock()
        mock_config.get_config_value.side_effect = lambda key, default=None, **_kwargs: config_values.get(key, default)
        mock_config.workspace_path = Path("/mock/workspace")
        engine = _route_resolution_through_dispatch(Mock())
        engine.library_manager.is_worker = is_worker
        with patch("griptape_nodes.retained_mode.managers.static_files_manager.LocalStorageDriver"):
            manager = StaticFilesManager(
                config_manager=mock_config, secrets_manager=Mock(), event_manager=None, engine=engine
            )
        manager.storage_driver = Mock(spec=LocalStorageDriver)
        manager.storage_driver.create_signed_download_url.return_value = "http://localhost/plate.png?v=a"
        manager.storage_driver.get_asset_url.return_value = "file:///plate.png"
        manager.file_watcher = Mock()
        return manager

    async def _mint(self, manager: StaticFilesManager, file_path: str) -> None:
        from griptape_nodes.retained_mode.events.static_file_events import (
            CreateStaticFileDownloadUrlFromPathRequest,
            CreateStaticFileDownloadUrlFromPathResultSuccess,
        )

        result = await manager.on_handle_create_static_file_download_url_from_path_request(
            CreateStaticFileDownloadUrlFromPathRequest(file_path=file_path)
        )
        assert isinstance(result, CreateStaticFileDownloadUrlFromPathResultSuccess)

    @pytest.mark.asyncio
    async def test_watches_the_file_with_the_path_the_client_sent(self, tmp_path: Path) -> None:
        image = tmp_path / "plate.png"
        image.write_bytes(b"v1")
        manager = self._build_manager()

        await self._mint(manager, image.as_uri())

        manager.file_watcher.watch_file.assert_called_once()
        watched_path, requested_file_path = manager.file_watcher.watch_file.call_args.args
        # Compared as files: the path round-trips through a URI, and Windows may change its spelling.
        assert watched_path.samefile(image)
        assert requested_file_path == image.as_uri()

    @pytest.mark.asyncio
    async def test_watches_the_resolved_file_for_a_macro_path(self, tmp_path: Path) -> None:
        from griptape_nodes.retained_mode.events.project_events import GetPathForMacroResultSuccess

        image = tmp_path / "plate.png"
        image.write_bytes(b"v1")
        manager = self._build_manager()
        manager.engine.handle_request = Mock(
            return_value=GetPathForMacroResultSuccess(resolved_path=image, absolute_path=image, result_details="ok")
        )

        await self._mint(manager, "{inputs}/plate.png")

        manager.file_watcher.watch_file.assert_called_once()
        assert manager.file_watcher.watch_file.call_args.args == (image, "{inputs}/plate.png")

    @pytest.mark.asyncio
    async def test_does_not_watch_with_the_setting_off(self, tmp_path: Path) -> None:
        image = tmp_path / "plate.png"
        image.write_bytes(b"v1")
        manager = self._build_manager(setting_on=False)

        await self._mint(manager, str(image))

        manager.file_watcher.watch_file.assert_not_called()

    @pytest.mark.asyncio
    async def test_does_not_watch_in_a_worker(self, tmp_path: Path) -> None:
        image = tmp_path / "plate.png"
        image.write_bytes(b"v1")
        manager = self._build_manager(is_worker=True)

        await self._mint(manager, str(image))

        manager.file_watcher.watch_file.assert_not_called()

    @pytest.mark.asyncio
    async def test_does_not_watch_under_cloud_storage(self, tmp_path: Path) -> None:
        image = tmp_path / "plate.png"
        image.write_bytes(b"v1")
        manager = self._build_manager()
        manager.storage_driver = Mock(spec=GriptapeCloudStorageDriver)
        manager.storage_driver.create_signed_download_url.return_value = "https://signed.example/plate.png"
        manager.storage_driver.get_asset_url.return_value = "https://cloud.example/plate.png"

        await self._mint(manager, str(image))

        manager.file_watcher.watch_file.assert_not_called()

    @pytest.mark.asyncio
    async def test_does_not_watch_a_missing_file(self, tmp_path: Path) -> None:
        manager = self._build_manager()

        await self._mint(manager, str(tmp_path / "missing.png"))

        manager.file_watcher.watch_file.assert_not_called()

    def test_a_change_is_sent_to_clients_as_an_app_event(self) -> None:
        from griptape_nodes.retained_mode.events.base_events import AppEvent
        from griptape_nodes.retained_mode.events.static_file_events import StaticFileChanged
        from griptape_nodes.retained_mode.managers.static_file_watcher import WatchedFileChange

        manager = self._build_manager()

        manager._on_watched_file_changed(
            WatchedFileChange(path=Path("/work/plate.png"), requested_file_paths=["{inputs}/plate.png"])
        )

        event = manager.engine.event_manager.put_event.call_args.args[0]
        assert isinstance(event, AppEvent)
        assert event.payload == StaticFileChanged(
            file_path=str(Path("/work/plate.png")), requested_file_paths=["{inputs}/plate.png"]
        )

    def test_a_change_is_not_sent_after_the_setting_is_turned_off(self) -> None:
        from griptape_nodes.retained_mode.managers.static_file_watcher import WatchedFileChange

        manager = self._build_manager(setting_on=False)

        manager._on_watched_file_changed(
            WatchedFileChange(path=Path("/work/plate.png"), requested_file_paths=["{inputs}/plate.png"])
        )

        manager.engine.event_manager.put_event.assert_not_called()

    @pytest.mark.asyncio
    async def test_applies_the_configured_file_limit(self, tmp_path: Path) -> None:
        image = tmp_path / "plate.png"
        image.write_bytes(b"v1")
        manager = self._build_manager(max_files=250)

        await self._mint(manager, str(image))

        manager.file_watcher.set_max_files.assert_called_with(250)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("max_files", [None, "abc", 0, -5, True, 12.5])
    async def test_an_unusable_file_limit_falls_back_to_the_default(self, tmp_path: Path, max_files: object) -> None:
        from griptape_nodes.retained_mode.managers.settings import DEFAULT_REFRESH_PREVIEWS_MAX_FILES

        image = tmp_path / "plate.png"
        image.write_bytes(b"v1")
        manager = self._build_manager(max_files=max_files)

        await self._mint(manager, str(image))

        manager.file_watcher.set_max_files.assert_called_with(DEFAULT_REFRESH_PREVIEWS_MAX_FILES)
        manager.file_watcher.watch_file.assert_called_once()

    @pytest.mark.asyncio
    async def test_reads_the_baseline_before_minting_the_url(self, tmp_path: Path) -> None:
        from griptape_nodes.retained_mode.managers.static_file_watcher import StaticFileWatcher

        image = tmp_path / "plate.png"
        image.write_bytes(b"v1")
        before_mint = StaticFileWatcher.read_fingerprint(image)
        manager = self._build_manager()

        def mint_while_the_file_is_saved(_path: Path) -> str:
            image.write_bytes(b"saved during the mint")
            return "http://localhost/plate.png?v=a"

        manager.storage_driver.create_signed_download_url.side_effect = mint_while_the_file_is_saved

        await self._mint(manager, str(image))

        baseline = manager.file_watcher.watch_file.call_args.kwargs["baseline"]
        assert baseline == before_mint
        assert baseline != StaticFileWatcher.read_fingerprint(image)

    def test_turning_the_setting_off_stops_watching(self) -> None:
        from griptape_nodes.retained_mode.events.app_events import ConfigChanged

        manager = self._build_manager(setting_on=False)

        manager._on_config_changed(
            ConfigChanged(key="refresh_previews_on_file_change", old_value=True, new_value=False)
        )

        manager.file_watcher.clear.assert_called_once()
        manager.file_watcher.set_max_files.assert_not_called()

    def test_a_changed_file_limit_applies_at_once(self) -> None:
        from griptape_nodes.retained_mode.events.app_events import ConfigChanged

        manager = self._build_manager(max_files=50)

        manager._on_config_changed(ConfigChanged(key="refresh_previews_max_files", old_value=1000, new_value=50))

        manager.file_watcher.set_max_files.assert_called_once_with(50)
        manager.file_watcher.clear.assert_not_called()

    def test_a_replaced_config_is_applied(self) -> None:
        from griptape_nodes.retained_mode.events.app_events import ConfigChanged

        manager = self._build_manager(setting_on=False)

        manager._on_config_changed(ConfigChanged(key="", old_value=None, new_value={}))

        manager.file_watcher.clear.assert_called_once()

    def test_other_config_changes_are_ignored(self) -> None:
        from griptape_nodes.retained_mode.events.app_events import ConfigChanged

        manager = self._build_manager(setting_on=False)

        manager._on_config_changed(ConfigChanged(key="log_level", old_value="INFO", new_value="DEBUG"))

        manager.file_watcher.clear.assert_not_called()
        manager.file_watcher.set_max_files.assert_not_called()


class TestStaticFilesManagerIdentityCheck:
    """The engine checks that the adopted base URL reaches a server for ITS workspace.

    When two engines run at once, the static server port belongs to whichever bound it first, and
    URLs minted against the loser's workspace all 404 with nothing saying why. The check turns that
    silence into a warning naming both workspaces. Anything short of a mismatch answer (no server
    yet, an older app without the endpoint, a non-identity reply) must stay quiet: those setups can
    still work later, per the "URLs load whenever that server runs" design.
    """

    @pytest.fixture
    def manager(self) -> StaticFilesManager:
        mock_config = Mock()
        mock_config.get_config_value.side_effect = lambda key, default=None: {
            "storage_backend": "local",
        }.get(key, default)
        mock_config.workspace_path = Path("/mock/workspace")

        with patch("griptape_nodes.retained_mode.managers.static_files_manager.LocalStorageDriver") as driver_cls:
            driver_cls.return_value = Mock(spec=LocalStorageDriver)
            return StaticFilesManager(config_manager=mock_config, secrets_manager=Mock(), event_manager=None)

    def _engine_workspace(self, manager: StaticFilesManager) -> str:
        return str(canonicalize_for_identity(manager.config_manager.workspace_path))

    def test_resolution_spawns_the_check_for_a_newly_adopted_url(self, manager: StaticFilesManager) -> None:
        with patch("griptape_nodes.retained_mode.managers.static_files_manager.threading.Thread") as thread_cls:
            manager.on_app_initialization_complete(
                AppInitializationComplete(static_server_base_url="http://localhost:54321")
            )

        thread_cls.assert_called_once()
        assert thread_cls.call_args.kwargs["target"] == manager._verify_static_server_identity
        assert thread_cls.call_args.kwargs["args"] == ("http://localhost:54321",)
        thread_cls.return_value.start.assert_called_once()

    def test_repeat_initialization_with_the_same_url_does_not_recheck(self, manager: StaticFilesManager) -> None:
        with patch("griptape_nodes.retained_mode.managers.static_files_manager.threading.Thread") as thread_cls:
            manager.on_app_initialization_complete(
                AppInitializationComplete(static_server_base_url="http://localhost:54321")
            )
            manager.on_app_initialization_complete(AppInitializationComplete())

        thread_cls.assert_called_once()

    def test_worker_does_not_check_the_url_it_was_handed(
        self, manager: StaticFilesManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """From a worker on another computer, `localhost` reaches that computer's own server."""
        monkeypatch.setenv(ORCHESTRATOR_STATIC_SERVER_BASE_URL_ENV, "http://localhost:8124")

        with patch("griptape_nodes.retained_mode.managers.static_files_manager.threading.Thread") as thread_cls:
            manager.on_app_initialization_complete(AppInitializationComplete(is_worker=True))

        assert manager.static_server_base_url == "http://localhost:8124"
        thread_cls.assert_not_called()

    def test_mismatched_workspace_warns(self, manager: StaticFilesManager, caplog: pytest.LogCaptureFixture) -> None:
        response = Mock(status_code=200)
        response.json.return_value = {"workspace_directory": "/somebody/elses/workspace", "pid": 999}

        with (
            patch("griptape_nodes.retained_mode.managers.static_files_manager.httpx2.get", return_value=response),
            caplog.at_level(logging.WARNING, logger="griptape_nodes"),
        ):
            manager._verify_static_server_identity("http://localhost:8124")

        assert "different workspace" in caplog.text
        assert "/somebody/elses/workspace" in caplog.text
        assert self._engine_workspace(manager) in caplog.text
        # The URL did not come from the setting, so the remedy must not send the user to it.
        assert "Static Server Base URL" not in caplog.text

    def test_mismatch_at_the_configured_url_suggests_clearing_the_setting(
        self, manager: StaticFilesManager, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The remedy names the setting when the setting names the mismatched address.

        That holds however the URL was adopted, including via an app's payload when the app read
        the setting itself -- the griptape-ai/griptape-vsl-gui#3740 configuration.
        """
        manager.config_manager.get_config_value.side_effect = lambda key, default=None: {
            "storage_backend": "local",
            "static_server_base_url": "http://localhost:8124",
        }.get(key, default)
        response = Mock(status_code=200)
        response.json.return_value = {"workspace_directory": "/somebody/elses/workspace"}

        with (
            patch("griptape_nodes.retained_mode.managers.static_files_manager.httpx2.get", return_value=response),
            caplog.at_level(logging.WARNING, logger="griptape_nodes"),
        ):
            manager._verify_static_server_identity("http://localhost:8124")

        assert "Static Server Base URL" in caplog.text

    def test_reply_with_an_unresolvable_path_stays_quiet(
        self, manager: StaticFilesManager, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A reply whose path cannot be resolved must not warn or crash the thread.

        The raise is injected rather than provoked with a real bad path: an embedded NUL raises
        ValueError from POSIX lstat, but Windows resolves it to an ordinary non-matching path, so
        a real path would test the platform, not the guard.
        """
        response = Mock(status_code=200)
        response.json.return_value = {"workspace_directory": "/bad/path"}

        with (
            patch("griptape_nodes.retained_mode.managers.static_files_manager.httpx2.get", return_value=response),
            patch(
                "griptape_nodes.retained_mode.managers.static_files_manager.canonicalize_expanded_for_identity",
                side_effect=ValueError("embedded null byte"),
            ),
            caplog.at_level(logging.WARNING, logger="griptape_nodes"),
        ):
            manager._verify_static_server_identity("http://localhost:8124")

        assert caplog.text == ""

    def test_symlink_loop_stays_quiet(self, manager: StaticFilesManager, caplog: pytest.LogCaptureFixture) -> None:
        """On Python 3.12, resolve() raises RuntimeError on a symlink loop; the guard must hold it."""
        response = Mock(status_code=200)
        response.json.return_value = {"workspace_directory": "/looped/workspace"}

        with (
            patch("griptape_nodes.retained_mode.managers.static_files_manager.httpx2.get", return_value=response),
            patch(
                "griptape_nodes.retained_mode.managers.static_files_manager.canonicalize_expanded_for_identity",
                side_effect=RuntimeError("Symlink loop from '/looped/workspace'"),
            ),
            caplog.at_level(logging.WARNING, logger="griptape_nodes"),
        ):
            manager._verify_static_server_identity("http://localhost:8124")

        assert caplog.text == ""

    def test_non_string_setting_does_not_eat_the_warning(
        self, manager: StaticFilesManager, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Malformed config (a non-string setting) reads as unset; the mismatch still warns."""
        manager.config_manager.get_config_value.side_effect = lambda key, default=None: {
            "storage_backend": "local",
            "static_server_base_url": 8124,
        }.get(key, default)
        response = Mock(status_code=200)
        response.json.return_value = {"workspace_directory": "/somebody/elses/workspace"}

        with (
            patch("griptape_nodes.retained_mode.managers.static_files_manager.httpx2.get", return_value=response),
            caplog.at_level(logging.WARNING, logger="griptape_nodes"),
        ):
            manager._verify_static_server_identity("http://localhost:8124")

        assert "different workspace" in caplog.text
        assert "Static Server Base URL" not in caplog.text

    def test_alternate_spelling_of_the_same_workspace_stays_quiet(
        self, manager: StaticFilesManager, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A served path is canonicalized before comparing, so a redundant spelling never false-alarms."""
        response = Mock(status_code=200)
        response.json.return_value = {"workspace_directory": "/mock/../mock/workspace/"}

        with (
            patch("griptape_nodes.retained_mode.managers.static_files_manager.httpx2.get", return_value=response),
            caplog.at_level(logging.WARNING, logger="griptape_nodes"),
        ):
            manager._verify_static_server_identity("http://localhost:8124")

        assert caplog.text == ""

    @pytest.mark.parametrize("identity", [{}, {"pid": 1}, {"workspace_directory": ""}, {"workspace_directory": 7}])
    def test_reply_without_a_workspace_stays_quiet(
        self, manager: StaticFilesManager, caplog: pytest.LogCaptureFixture, identity: dict
    ) -> None:
        """A 200 JSON object without a usable workspace is some other program's reply, not a mismatch."""
        response = Mock(status_code=200)
        response.json.return_value = identity

        with (
            patch("griptape_nodes.retained_mode.managers.static_files_manager.httpx2.get", return_value=response),
            caplog.at_level(logging.WARNING, logger="griptape_nodes"),
        ):
            manager._verify_static_server_identity("http://localhost:8124")

        assert caplog.text == ""

    def test_matching_workspace_stays_quiet(
        self, manager: StaticFilesManager, caplog: pytest.LogCaptureFixture
    ) -> None:
        response = Mock(status_code=200)
        response.json.return_value = {"workspace_directory": self._engine_workspace(manager)}

        with (
            patch("griptape_nodes.retained_mode.managers.static_files_manager.httpx2.get", return_value=response),
            caplog.at_level(logging.WARNING, logger="griptape_nodes"),
        ):
            manager._verify_static_server_identity("http://localhost:8124")

        assert caplog.text == ""

    def test_missing_endpoint_stays_quiet(self, manager: StaticFilesManager, caplog: pytest.LogCaptureFixture) -> None:
        """An older app without /server-identity answers 404; nothing is wrong."""
        response = Mock(status_code=404)

        with (
            patch("griptape_nodes.retained_mode.managers.static_files_manager.httpx2.get", return_value=response),
            caplog.at_level(logging.WARNING, logger="griptape_nodes"),
        ):
            manager._verify_static_server_identity("http://localhost:8124")

        assert caplog.text == ""

    def test_no_server_listening_stays_quiet(
        self, manager: StaticFilesManager, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A standalone run mints URLs before any server starts; that is the documented design."""
        with (
            patch(
                "griptape_nodes.retained_mode.managers.static_files_manager.httpx2.get",
                side_effect=httpx2.ConnectError("refused"),
            ),
            caplog.at_level(logging.WARNING, logger="griptape_nodes"),
        ):
            manager._verify_static_server_identity("http://localhost:8124")

        assert caplog.text == ""

    @pytest.mark.parametrize(
        "error",
        [
            httpx2.InvalidURL("Invalid port: 'abc'"),
            ImportError("Using SOCKS proxy, but the 'socksio' package is not installed."),
            FileNotFoundError("No such file or directory"),
            ValueError("Unknown scheme for proxy URL"),
        ],
    )
    def test_request_that_cannot_be_sent_stays_quiet(
        self, manager: StaticFilesManager, caplog: pytest.LogCaptureFixture, error: Exception
    ) -> None:
        """A bad URL, proxy or certificate setting must not crash the check's thread."""
        with (
            patch("griptape_nodes.retained_mode.managers.static_files_manager.httpx2.get", side_effect=error),
            caplog.at_level(logging.WARNING, logger="griptape_nodes"),
        ):
            manager._verify_static_server_identity("http://localhost:abc")

        assert caplog.text == ""

    def test_non_json_reply_stays_quiet(self, manager: StaticFilesManager, caplog: pytest.LogCaptureFixture) -> None:
        """An unrelated program squatting the port can answer 200 with anything."""
        response = Mock(status_code=200)
        response.json.side_effect = ValueError("not json")

        with (
            patch("griptape_nodes.retained_mode.managers.static_files_manager.httpx2.get", return_value=response),
            caplog.at_level(logging.WARNING, logger="griptape_nodes"),
        ):
            manager._verify_static_server_identity("http://localhost:8124")

        assert caplog.text == ""
