from __future__ import annotations

import os
import platform
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock, patch

import httpx2
import pytest

from griptape_nodes.common.macro_parser import ParsedMacro
from griptape_nodes.drivers.storage.local_storage_driver import LocalStorageDriver
from griptape_nodes.files.path_utils import parse_static_server_url
from griptape_nodes.retained_mode.events.os_events import (
    ExistingFilePolicy,
    WriteFileRequest,
    WriteFileResultFailure,
    WriteFileResultSuccess,
)
from griptape_nodes.retained_mode.events.project_events import MacroPath

if TYPE_CHECKING:
    from griptape_nodes.retained_mode.engine import Engine

# pyright: reportAttributeAccessIssue=false

# Test data constants
TEST_FILE_PATH = Path("test_file.txt")
TEST_RESOLVED_PATH = Path("test_file_1.txt")


class TestLocalStorageDriverCreateSignedUploadUrl:
    """Test LocalStorageDriver.create_signed_upload_url() method with ExistingFilePolicy support."""

    @pytest.fixture
    def mock_os_manager(self) -> Mock:
        """Mock OSManager for testing."""
        return Mock()

    @pytest.fixture
    def local_storage_driver(self, mock_os_manager: Mock) -> LocalStorageDriver:
        """Create LocalStorageDriver instance for testing."""
        return LocalStorageDriver(Mock(workspace_path=Path("/workspace")), mock_os_manager)

    @pytest.fixture
    def mock_write_success_result(self) -> WriteFileResultSuccess:
        """Mock successful WriteFileRequest result."""
        # OSManager always returns absolute paths, so return absolute path that will resolve to expected relative path
        absolute_resolved_path = Path("/workspace") / TEST_RESOLVED_PATH
        return WriteFileResultSuccess(
            final_file_path=str(absolute_resolved_path), bytes_written=0, result_details="Success"
        )

    @pytest.fixture
    def mock_write_failure_result(self) -> WriteFileResultFailure:
        """Mock failed WriteFileRequest result."""
        from griptape_nodes.retained_mode.events.base_events import ResultDetails
        from griptape_nodes.retained_mode.events.os_events import FileIOFailureReason

        return WriteFileResultFailure(
            failure_reason=FileIOFailureReason.POLICY_NO_OVERWRITE,
            result_details=ResultDetails(message="File already exists", level=40),
        )

    def test_create_signed_upload_url_delegates_to_os_manager_with_policy(
        self,
        local_storage_driver: LocalStorageDriver,
        mock_os_manager: Mock,
        mock_write_success_result: Any,
    ) -> None:
        """Test that create_signed_upload_url delegates to OSManager with correct policy."""
        with patch("griptape_nodes.drivers.storage.local_storage_driver.httpx2.post") as mock_post:
            # Setup mocks
            mock_os_manager.engine.handle_request.return_value = mock_write_success_result
            mock_post_response = Mock()
            mock_post_response.raise_for_status.return_value = None
            mock_post_response.json.return_value = {"url": "http://test.com/upload"}
            mock_post.return_value = mock_post_response

            # Call create_signed_upload_url with FAIL policy
            local_storage_driver.create_signed_upload_url(
                TEST_FILE_PATH, ExistingFilePolicy.FAIL, macro_path=None, workflow=None
            )

            # Verify OSManager was called with correct WriteFileRequest
            mock_os_manager.engine.handle_request.assert_called_once()
            call_args = mock_os_manager.engine.handle_request.call_args[0][0]
            assert isinstance(call_args, WriteFileRequest)
            # LocalStorageDriver converts relative paths to absolute before calling OSManager
            # resolve_workspace_path normalizes the path by calling .resolve()
            expected_absolute_path = (Path("/workspace") / TEST_FILE_PATH).resolve()
            assert call_args.file_path == str(expected_absolute_path)
            assert call_args.content == b""  # Empty content for URL generation
            assert call_args.existing_file_policy == ExistingFilePolicy.FAIL

    def test_create_signed_upload_url_uses_resolved_path_from_os_manager(
        self,
        local_storage_driver: LocalStorageDriver,
        mock_os_manager: Mock,
        mock_write_success_result: Any,
    ) -> None:
        """Test that create_signed_upload_url uses resolved filename from OSManager."""
        with patch("griptape_nodes.drivers.storage.local_storage_driver.httpx2.post") as mock_post:
            # Setup mocks
            mock_os_manager.engine.handle_request.return_value = mock_write_success_result
            mock_post_response = Mock()
            mock_post_response.raise_for_status.return_value = None
            mock_post_response.json.return_value = {"url": "http://test.com/upload"}
            mock_post.return_value = mock_post_response

            # Call create_signed_upload_url with CREATE_NEW policy (will get resolved filename)
            local_storage_driver.create_signed_upload_url(
                TEST_FILE_PATH, ExistingFilePolicy.CREATE_NEW, macro_path=None, workflow=None
            )

            # Verify resolved path was used in HTTP request
            mock_post.assert_called_once()
            call_kwargs = mock_post.call_args[1]
            assert call_kwargs["json"]["file_path"] == str(TEST_RESOLVED_PATH)

    def test_create_signed_upload_url_raises_file_exists_error_on_write_failure(
        self,
        local_storage_driver: LocalStorageDriver,
        mock_os_manager: Mock,
        mock_write_failure_result: Any,
    ) -> None:
        """Test that create_signed_upload_url raises FileExistsError when WriteFileRequest fails."""
        mock_os_manager.engine.handle_request.return_value = mock_write_failure_result

        # Call create_signed_upload_url with FAIL policy on existing file
        with pytest.raises(FileExistsError) as exc_info:
            local_storage_driver.create_signed_upload_url(
                TEST_FILE_PATH, ExistingFilePolicy.FAIL, macro_path=None, workflow=None
            )

        # Exact match: the writer's result_details must come through unwrapped, with no jargon prefix
        assert str(exc_info.value) == "File already exists"

        # Verify OSManager was called but HTTP request was not made
        mock_os_manager.engine.handle_request.assert_called_once()

    def test_create_signed_upload_url_passes_macro_path_as_write_target(
        self,
        local_storage_driver: LocalStorageDriver,
        mock_os_manager: Mock,
        mock_write_success_result: Any,
    ) -> None:
        """A caller-provided macro becomes the claim write's file_path, index slot intact."""
        macro_path = MacroPath(
            parsed_macro=ParsedMacro("{inputs}/{file_name_base}{###?:^_}.{file_extension}"),
            variables={"file_name_base": "clip", "file_extension": "mp4"},
        )
        with patch("griptape_nodes.drivers.storage.local_storage_driver.httpx2.post") as mock_post:
            mock_os_manager.engine.handle_request.return_value = mock_write_success_result
            mock_post_response = Mock()
            mock_post_response.raise_for_status.return_value = None
            mock_post_response.json.return_value = {"url": "http://test.com/upload"}
            mock_post.return_value = mock_post_response

            local_storage_driver.create_signed_upload_url(
                TEST_FILE_PATH, ExistingFilePolicy.CREATE_NEW, macro_path=macro_path, workflow=None
            )

        write_request = mock_os_manager.engine.handle_request.call_args[0][0]
        assert write_request.file_path is macro_path

    def test_create_signed_upload_url_dispatches_write_through_workflow(
        self,
        local_storage_driver: LocalStorageDriver,
        mock_os_manager: Mock,
        mock_write_success_result: Any,
    ) -> None:
        """The claim write goes through the caller's workflow handle, so macros resolve for it."""
        workflow = Mock()
        workflow.handle_request.return_value = mock_write_success_result
        with patch("griptape_nodes.drivers.storage.local_storage_driver.httpx2.post") as mock_post:
            mock_post_response = Mock()
            mock_post_response.raise_for_status.return_value = None
            mock_post_response.json.return_value = {"url": "http://test.com/upload"}
            mock_post.return_value = mock_post_response

            local_storage_driver.create_signed_upload_url(
                TEST_FILE_PATH, ExistingFilePolicy.CREATE_NEW, workflow=workflow, macro_path=None
            )

        workflow.handle_request.assert_called_once()
        mock_os_manager.engine.handle_request.assert_not_called()


class TestLocalStorageDriverCreateSignedDownloadUrl:
    """Test LocalStorageDriver.create_signed_download_url() method."""

    @pytest.fixture
    def local_storage_driver(self) -> LocalStorageDriver:
        """Create LocalStorageDriver instance for testing."""
        return LocalStorageDriver(Mock(workspace_path=Path("/workspace")), Mock())

    def test_internal_file_uses_workspace_relative_url(
        self,
        local_storage_driver: LocalStorageDriver,
    ) -> None:
        """Internal files should produce a workspace-relative URL."""
        with patch("griptape_nodes.drivers.storage.local_storage_driver.time") as mock_time:
            mock_time.time_ns.return_value = 1_000_000_000
            url = local_storage_driver.create_signed_download_url(Path("/workspace/images/photo.png"))

        assert url == "http://localhost:8124/workspace/images/photo.png?v=1000"

    def test_external_unix_file_uses_external_url(
        self,
        local_storage_driver: LocalStorageDriver,
    ) -> None:
        """External Unix files should produce a /external/ URL with forward slashes."""
        with (
            patch("griptape_nodes.drivers.storage.local_storage_driver.time") as mock_time,
            patch("griptape_nodes.drivers.storage.local_storage_driver.resolve_workspace_path") as mock_resolve,
        ):
            mock_time.time_ns.return_value = 1_000_000_000
            external_path = Path("/external/video.mp4")
            mock_resolve.return_value = external_path
            url = local_storage_driver.create_signed_download_url(external_path)

        assert url == "http://localhost:8124/external/external/video.mp4?v=1000"

    def test_external_windows_file_uses_forward_slashes_in_url(
        self,
        local_storage_driver: LocalStorageDriver,
    ) -> None:
        """External Windows-style files should produce a URL with forward slashes, not backslashes."""
        with patch("griptape_nodes.drivers.storage.local_storage_driver.time") as mock_time:
            mock_time.time_ns.return_value = 1_000_000_000

            # Simulate a Windows absolute path by patching resolve_workspace_path
            # to return a PurePosixPath that mimics what a Windows Path would look like after as_posix()
            with patch("griptape_nodes.drivers.storage.local_storage_driver.resolve_workspace_path") as mock_resolve:
                # On Windows, Path("C:/Users/foo/image.png") has str() = "C:\\Users\\foo\\image.png"
                # but .as_posix() = "C:/Users/foo/image.png"
                mock_path = Mock()
                mock_path.relative_to.side_effect = ValueError("not relative")
                # The simulated Windows path doesn't exist here, so the version
                # fingerprint falls back to mint time.
                mock_path.stat.side_effect = OSError("no such file")
                mock_path.as_posix.return_value = "C:/Users/foo/image.png"
                mock_path.__str__ = lambda _self: "C:\\Users\\foo\\image.png"
                mock_resolve.return_value = mock_path
                url = local_storage_driver.create_signed_download_url(Path("C:/Users/foo/image.png"))

        # The URL must use forward slashes and not have backslashes
        assert "\\" not in url
        assert "C:/Users/foo/image.png" in url
        assert url == "http://localhost:8124/external/C:/Users/foo/image.png?v=1000"

    def test_external_long_path_prefixed_file_matches_clean_spelling(
        self,
        local_storage_driver: LocalStorageDriver,
    ) -> None:
        r"""A ``\\?\``-prefixed path must produce the same URL as the unprefixed one.

        Regression: ``canonicalize_for_io`` adds the prefix unconditionally on Windows, and
        the prefix survived into the URL as ``/external//?/C:/...``. The ``?`` terminates the
        URL path, so the browser sent everything after it as a query string and the server
        only ever saw the path ``/external//`` -- a broken image with no failing request to
        point at.
        """
        with (
            patch("griptape_nodes.drivers.storage.local_storage_driver.time") as mock_time,
            patch("griptape_nodes.drivers.storage.local_storage_driver.resolve_workspace_path") as mock_resolve,
        ):
            mock_time.time_ns.return_value = 1_000_000_000
            mock_resolve.return_value = Path("//?/C:/Users/foo/image.png")
            url = local_storage_driver.create_signed_download_url(Path("C:/Users/foo/image.png"))

        assert "?/" not in url.removesuffix("?v=1000")
        assert "\\" not in url
        assert url == "http://localhost:8124/external/C:/Users/foo/image.png?v=1000"

    @pytest.mark.skipif(platform.system() != "Windows", reason="Only Windows pathlib parses a drive-letter anchor")
    def test_long_path_prefixed_workspace_file_uses_workspace_relative_url(self) -> None:
        r"""A prefixed path inside the workspace must take the internal branch, not ``/external/``.

        This is the shape that reached users: the prefix changes a path's anchor, so
        ``relative_to`` read a file sitting in the workspace as outside it and the URL was
        built from the absolute path.
        """
        driver = LocalStorageDriver(Mock(workspace_path=Path("C:/ws")), Mock())

        with (
            patch("griptape_nodes.drivers.storage.local_storage_driver.time") as mock_time,
            patch("griptape_nodes.drivers.storage.local_storage_driver.resolve_workspace_path") as mock_resolve,
        ):
            mock_time.time_ns.return_value = 1_000_000_000
            mock_resolve.return_value = Path(r"\\?\C:\ws\images\photo.png")
            url = driver.create_signed_download_url(Path(r"C:\ws\images\photo.png"))

        assert url == "http://localhost:8124/workspace/images/photo.png?v=1000"


class TestSignedDownloadUrlRoundTrip:
    """A URL built here must map back to the file it was built from.

    ``create_signed_download_url`` and ``parse_static_server_url`` are inverses, and
    nothing else enforces that: the builder lives in this driver and the parser lives in
    ``path_utils``. The assertions elsewhere pin each side to a hardcoded string, which
    both sides can drift away from together. Round-tripping is what catches a change to
    one that the other does not follow -- the failure mode being that ``File.resolve()``
    silently stops resolving URLs this driver still emits.
    https://github.com/griptape-ai/griptape-nodes-engine/issues/5283
    """

    def test_workspace_file_round_trips(self) -> None:
        """An in-workspace file survives path -> URL -> path unchanged."""
        driver = LocalStorageDriver(Mock(workspace_path=Path("/workspace")), Mock())
        original = Path("/workspace/staticfiles/clip.mp4")

        with patch("griptape_nodes.drivers.storage.local_storage_driver.time") as mock_time:
            mock_time.time_ns.return_value = 1_000_000_000
            url = driver.create_signed_download_url(original)

        assert parse_static_server_url(url, Path("/workspace")) == original

    def test_nested_workspace_file_round_trips(self) -> None:
        """Nested subdirectories survive the round trip."""
        driver = LocalStorageDriver(Mock(workspace_path=Path("/workspace")), Mock())
        original = Path("/workspace/outputs/shots/010/clip.mp4")

        with patch("griptape_nodes.drivers.storage.local_storage_driver.time") as mock_time:
            mock_time.time_ns.return_value = 1_000_000_000
            url = driver.create_signed_download_url(original)

        assert parse_static_server_url(url, Path("/workspace")) == original

    def test_cachebuster_does_not_reach_the_filename(self) -> None:
        """The ``?v=`` the builder appends must not survive into the resolved path.

        It rode along into the filename in the original bug, so no such file existed.
        """
        driver = LocalStorageDriver(Mock(workspace_path=Path("/workspace")), Mock())

        with patch("griptape_nodes.drivers.storage.local_storage_driver.time") as mock_time:
            mock_time.time_ns.return_value = 1_000_000_000
            url = driver.create_signed_download_url(Path("/workspace/staticfiles/clip.mp4"))

        assert "?v=1000" in url
        assert "?v=" not in str(parse_static_server_url(url, Path("/workspace")))


class TestLocalStorageDriverGetAssetUrl:
    """Test LocalStorageDriver.get_asset_url() method.

    ``get_asset_url`` must be path-faithful: callers hand in the file's actual,
    already-resolved location. Re-deriving one from the ``copy_external_file``
    situation pointed at where a hypothetical NEW import would land instead --
    for a thumbnail living in ``.griptape-nodes-thumbnails/`` it fabricated
    ``<workspace>/inputs/<name>``, and resolving ``{inputs}`` logged an
    "Optional builtin 'workflow_dir'" warning on every read-only request
    (e.g. once per thumbnail in the File -> Open workflow list).
    https://github.com/griptape-ai/griptape-nodes-engine/issues/5330

    The only mocking here is the ConfigManager workspace lookup that every
    driver method shares; the absence of situation/macro mocking is deliberate,
    because the method must not touch that machinery at all.
    """

    @pytest.fixture
    def local_storage_driver(self) -> LocalStorageDriver:
        """Create LocalStorageDriver instance for testing."""
        return LocalStorageDriver(Mock(workspace_path=Path("/workspace")), Mock())

    def test_relative_path_keeps_its_directory(self, local_storage_driver: LocalStorageDriver) -> None:
        """A workspace-relative path resolves in place, not re-derived from the filename."""
        url = local_storage_driver.get_asset_url(Path(".griptape-nodes-thumbnails/thumb.png"))

        assert url == str((Path("/workspace") / ".griptape-nodes-thumbnails/thumb.png").resolve())

    def test_absolute_path_is_returned_resolved(self) -> None:
        """An absolute path passes through untouched apart from normalization."""
        driver = LocalStorageDriver(Mock(workspace_path=Path("/workspace")), Mock())

        url = driver.get_asset_url(Path("/elsewhere/media/photo.png"))

        assert url == str(Path("/elsewhere/media/photo.png").resolve())


class TestLocalStorageDriverDeleteFile:
    """Test LocalStorageDriver.delete_file() idempotency.

    The static server answers 404 for a missing file, which means the requested end state
    already holds. See griptape-ai/griptape-nodes-engine#4872.
    """

    MODULE = "griptape_nodes.drivers.storage.local_storage_driver"

    @staticmethod
    def _delete_mock(status_code: int | None) -> Mock:
        response = Mock()
        response.status_code = status_code
        if status_code is None:
            response.raise_for_status.return_value = None
        else:
            response.raise_for_status.side_effect = httpx2.HTTPStatusError(
                f"http {status_code}", request=Mock(), response=response
            )
        return Mock(return_value=response)

    def test_deletes_through_static_files_endpoint(self) -> None:
        driver = LocalStorageDriver(Mock(workspace_path=Path("/workspace")), Mock())
        delete_mock = self._delete_mock(None)

        with patch(f"{self.MODULE}.httpx2.delete", delete_mock):
            driver.delete_file(Path("artifact_url_storage/abc/video.mp4"))

        args, _ = delete_mock.call_args
        assert args[0].endswith("/static-files/artifact_url_storage/abc/video.mp4")

    def test_absent_file_is_a_no_op(self) -> None:
        driver = LocalStorageDriver(Mock(workspace_path=Path("/workspace")), Mock())

        with patch(f"{self.MODULE}.httpx2.delete", self._delete_mock(404)):
            driver.delete_file(TEST_FILE_PATH)

    def test_raises_on_server_error(self) -> None:
        driver = LocalStorageDriver(Mock(workspace_path=Path("/workspace")), Mock())

        with (
            patch(f"{self.MODULE}.httpx2.delete", self._delete_mock(500)),
            pytest.raises(RuntimeError, match="Failed to delete file"),
        ):
            driver.delete_file(TEST_FILE_PATH)


class TestDeterministicUrlVersioning:
    """URLs are versioned by the served file's identity, not by mint time."""

    @pytest.fixture
    def workspace(self, tmp_path: Path) -> Path:
        return tmp_path

    @pytest.fixture
    def driver(self, workspace: Path) -> LocalStorageDriver:
        return LocalStorageDriver(Mock(workspace_path=workspace), Mock(), base_url="http://localhost:8124/workspace")

    def test_unchanged_file_mints_identical_urls(self, driver: LocalStorageDriver, workspace: Path) -> None:
        """Same bytes → same URL across mints, so browser caches HIT instead of busting."""
        served = workspace / "photo.png"
        served.write_bytes(b"content")

        first = driver.create_signed_download_url(served)
        second = driver.create_signed_download_url(served)

        assert first == second
        assert "?v=" in first

    def test_rewritten_file_mints_a_different_url(self, driver: LocalStorageDriver, workspace: Path) -> None:
        """A real rewrite changes the fingerprint through size alone.

        No artificial mtime bump: different-size content must change the URL
        even when the rewrite lands within the filesystem's timestamp tick.
        """
        served = workspace / "photo.png"
        served.write_bytes(b"content")
        before = driver.create_signed_download_url(served)

        served.write_bytes(b"rewritten with different length")
        after = driver.create_signed_download_url(served)

        assert before != after

    def test_same_size_rename_rewrite_mints_a_different_url_even_within_one_clock_tick(
        self, driver: LocalStorageDriver, workspace: Path
    ) -> None:
        """The engine's own rewrites can't collide: rename allocates a fresh inode.

        Kernel clocks tick at millisecond scale, so a same-size fast rewrite
        often lands with an identical mtime — measured at ~50% through this very
        driver. st_ino in the fingerprint covers it for every engine write,
        because OVERWRITE promotes a scratch file by rename. mtime is pinned
        identical here to prove the inode alone changes the URL.
        """
        served = workspace / "photo.png"
        served.write_bytes(b"content")
        stat_result = served.stat()
        before = driver.create_signed_download_url(served)

        # The engine's overwrite shape: same byte count, new inode via rename.
        scratch = workspace / ".scratch.partial"
        scratch.write_bytes(b"CONTENT")
        scratch.replace(served)
        os.utime(served, ns=(stat_result.st_atime_ns, stat_result.st_mtime_ns))
        after = driver.create_signed_download_url(served)

        assert before != after

    def test_in_place_same_size_rewrite_within_one_tick_is_a_known_collision(
        self, driver: LocalStorageDriver, workspace: Path
    ) -> None:
        """KNOWN LIMITATION: in-place rewrite, same size, same clock tick → same URL.

        The fingerprint is (ino, size, mtime_ns), not content. An EXTERNAL tool
        that rewrites a served file in place (same inode) with same-size content
        inside one kernel-clock tick mints the identical URL, and a cached
        response can outlive its bytes. The engine's own writes never hit this
        (rename → fresh inode, previous test). Content identity is #5607's job —
        this test documents the residual bound so a future fix flips it knowingly.
        """
        served = workspace / "photo.png"
        served.write_bytes(b"content")
        stat_result = served.stat()
        before = driver.create_signed_download_url(served)

        served.write_bytes(b"CONTENT")  # in place: same inode, same byte count
        # Pin mtime back to the original to simulate landing inside one tick.
        os.utime(served, ns=(stat_result.st_atime_ns, stat_result.st_mtime_ns))
        after = driver.create_signed_download_url(served)

        assert before == after


class TestFingerprintFile:
    """fingerprint_file is the identity both download URLs and the preview watcher use."""

    def test_reads_inode_size_and_mtime(self, tmp_path: Path) -> None:
        from griptape_nodes.drivers.storage.local_storage_driver import fingerprint_file

        image = tmp_path / "plate.png"
        image.write_bytes(b"v1")
        stat_result = image.stat()

        fingerprint = fingerprint_file(image)

        assert fingerprint is not None
        assert fingerprint.inode == stat_result.st_ino
        assert fingerprint.size == stat_result.st_size
        assert fingerprint.mtime_ns == stat_result.st_mtime_ns

    def test_is_none_for_a_missing_file(self, tmp_path: Path) -> None:
        from griptape_nodes.drivers.storage.local_storage_driver import fingerprint_file

        assert fingerprint_file(tmp_path / "missing.png") is None


class TestLocalStorageDriverMacroPathWrites:
    """save_file with a MacroPath reaches the real FileWriter and walks the macro's padded index."""

    def test_save_file_collision_walks_macro_padded_index(self, engine: Engine, tmp_path: Path) -> None:
        """A second save of the same name lands on the macro's padded index (clip_001.png, not clip_1.png)."""
        driver = LocalStorageDriver(engine.config_manager, engine.os_manager)
        macro_text = tmp_path.as_posix() + "/inputs/{file_name_base}{###?:^_}.{file_extension}"
        macro_path = MacroPath(
            parsed_macro=ParsedMacro(macro_text),
            variables={"file_name_base": "clip", "file_extension": "png"},
        )

        first = driver.save_file(
            Path("inputs/clip.png"), b"first", ExistingFilePolicy.CREATE_NEW, macro_path=macro_path, workflow=None
        )
        second = driver.save_file(
            Path("inputs/clip.png"), b"second", ExistingFilePolicy.CREATE_NEW, macro_path=macro_path, workflow=None
        )

        assert Path(first).name == "clip.png"
        assert Path(second).name == "clip_001.png"
        assert (tmp_path / "inputs" / "clip.png").read_bytes() == b"first"
        assert (tmp_path / "inputs" / "clip_001.png").read_bytes() == b"second"
