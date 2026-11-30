"""Tests for enhanced WriteFileRequest functionality.

Tests cover:
- CREATE_NEW with WARNING-level ResultDetails when falling back to indexed filename
- CREATE_NEW first-try success without fallback warning
- Blanket exception handling for unexpected errors
- Match/case error message formatting for parent directory failures
- On-demand candidate generation (doesn't pre-generate all MAX_INDEXED_CANDIDATES)
- Extension coercion: rename suffix to match sniffed bytes, or fail when strict
"""

import logging
import sys
import tempfile
import unicodedata
from collections.abc import Generator
from io import BytesIO
from pathlib import Path
from typing import IO
from unittest.mock import MagicMock, patch

import portalocker
import portalocker.utils
import pytest
from PIL import Image

from griptape_nodes.common.macro_parser import ParsedMacro
from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
from griptape_nodes.common.project_templates.situation import SituationFilePolicy
from griptape_nodes.files.file import File, FileDestination, FileLoadError, FileWriteError
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.artifact_events import RegisterArtifactProviderRequest
from griptape_nodes.retained_mode.events.base_events import ResultDetails, ResultPayload, ResultPayloadFailure
from griptape_nodes.retained_mode.events.os_events import (
    ExistingFilePolicy,
    FileIOFailureReason,
    WriteFileRequest,
    WriteFileResultFailure,
    WriteFileResultSuccess,
    WriteTempFileRequest,
)
from griptape_nodes.retained_mode.events.project_events import (
    LoadProjectTemplateRequest,
    LoadProjectTemplateResultSuccess,
    MacroPath,
    SetCurrentProjectRequest,
)
from griptape_nodes.retained_mode.file_metadata.provenance_record import ProvenanceContent
from griptape_nodes.retained_mode.file_metadata.sidecar_metadata import (
    SituationMetadata,
    SituationPolicy,
)
from griptape_nodes.retained_mode.managers.artifact_providers.base_artifact_provider import WriteVettingPolicy
from griptape_nodes.retained_mode.managers.artifact_providers.image.image_artifact_provider import (
    ImageArtifactProvider,
)
from griptape_nodes.retained_mode.managers.filesystem.file_writing import StagingFailedError
from griptape_nodes.retained_mode.managers.os_manager import OSManager
from tests.workflow_context import unsaved_workflow_open

# Mirrors the constant in tests/unit/retained_mode/managers/test_os_manager.py.
# Used by the long-path stress test below so the magic 260 doesn't bare-appear.
WINDOWS_MAX_PATH = 260


def _write_temp_in_open_workflow(os_manager: OSManager, request: WriteTempFileRequest) -> ResultPayload:
    """Hand the handler the workflow `unsaved_workflow` opened, as dispatch would."""
    return os_manager.writer.on_write_temp_file_request(request, os_manager.engine.current_workflow())


@pytest.fixture(autouse=True)
def unsaved_workflow(engine: Engine) -> Generator[None, None, None]:
    """The default project's directories use `{workflow_dir?:/}`, which needs a workflow to resolve."""
    with unsaved_workflow_open(engine):
        yield


class TestCreateNewWarningLevelResultDetails:
    """Test CREATE_NEW policy with WARNING-level ResultDetails on fallback."""

    @pytest.fixture
    def temp_dir(self) -> Generator[Path, None, None]:
        """Create a temporary directory for testing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir)

    @pytest.fixture(autouse=True)
    def setup_workspace(self, temp_dir: Path, engine: Engine) -> Generator[None, None, None]:
        """Automatically set workspace to temp_dir for all tests."""
        original_workspace = engine.config_manager.workspace_path
        engine.config_manager.workspace_path = temp_dir
        yield
        engine.config_manager.workspace_path = original_workspace

    def test_create_new_fallback_warning_level(self, engine: Engine, temp_dir: Path) -> None:
        """Test CREATE_NEW returns WARNING-level ResultDetails when falling back to indexed path."""
        os_manager = engine.os_manager
        file_path = temp_dir / "test.txt"

        # Create the originally requested file so CREATE_NEW must fall back
        file_path.write_text("Original file")

        request = WriteFileRequest(
            file_path=str(file_path),
            content="New content",
            existing_file_policy=ExistingFilePolicy.CREATE_NEW,
        )

        result = os_manager.engine.handle_request(request)

        # Should succeed but with indexed filename
        assert isinstance(result, WriteFileResultSuccess)
        assert result.final_file_path != str(file_path)  # Different from requested
        assert (temp_dir / "test_1.txt").exists()

        # Check ResultDetails is DEBUG level
        assert isinstance(result.result_details, ResultDetails)
        assert len(result.result_details.result_details) == 1
        detail = result.result_details.result_details[0]
        assert detail.level == logging.DEBUG
        assert "indexed path" in detail.message.lower()
        assert "already existed" in detail.message.lower()
        assert str(file_path) in detail.message or "test.txt" in detail.message

    def test_create_new_first_try_no_warning(self, engine: Engine, temp_dir: Path) -> None:
        """Test CREATE_NEW returns normal success (not WARNING) when first-try succeeds."""
        os_manager = engine.os_manager
        file_path = temp_dir / "newfile.txt"

        # Don't create the file - let CREATE_NEW succeed on first try
        request = WriteFileRequest(
            file_path=str(file_path),
            content="Content",
            existing_file_policy=ExistingFilePolicy.CREATE_NEW,
        )

        result = os_manager.engine.handle_request(request)

        # Should succeed with requested filename
        assert isinstance(result, WriteFileResultSuccess)
        assert Path(result.final_file_path).resolve() == file_path.resolve()

        # result_details should be DEBUG level (not WARNING)
        assert isinstance(result.result_details, ResultDetails)
        assert len(result.result_details.result_details) == 1
        detail = result.result_details.result_details[0]
        assert detail.level == logging.DEBUG  # Normal success is DEBUG, not WARNING
        assert "successfully" in detail.message.lower()

    def test_create_new_fallback_multiple_times(self, engine: Engine, temp_dir: Path) -> None:
        """Test CREATE_NEW generates multiple DEBUG messages for multiple fallbacks."""
        os_manager = engine.os_manager
        file_path = temp_dir / "output.txt"

        # Create original file
        file_path.write_text("Original")

        # First fallback - should get test_1.txt with DEBUG
        request1 = WriteFileRequest(
            file_path=str(file_path),
            content="Content 1",
            existing_file_policy=ExistingFilePolicy.CREATE_NEW,
        )
        result1 = os_manager.engine.handle_request(request1)
        assert isinstance(result1, WriteFileResultSuccess)
        assert isinstance(result1.result_details, ResultDetails)
        assert result1.result_details.result_details[0].level == logging.DEBUG

        # Second fallback - should get test_2.txt with DEBUG
        request2 = WriteFileRequest(
            file_path=str(file_path),
            content="Content 2",
            existing_file_policy=ExistingFilePolicy.CREATE_NEW,
        )
        result2 = os_manager.engine.handle_request(request2)
        assert isinstance(result2, WriteFileResultSuccess)
        assert isinstance(result2.result_details, ResultDetails)
        assert result2.result_details.result_details[0].level == logging.DEBUG


class TestBlanketExceptionHandling:
    """Test blanket exception handlers catch unexpected errors."""

    @pytest.fixture
    def temp_dir(self) -> Generator[Path, None, None]:
        """Create a temporary directory for testing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir)

    @pytest.fixture(autouse=True)
    def setup_workspace(self, temp_dir: Path, engine: Engine) -> Generator[None, None, None]:
        """Automatically set workspace to temp_dir for all tests."""
        original_workspace = engine.config_manager.workspace_path
        engine.config_manager.workspace_path = temp_dir
        yield
        engine.config_manager.workspace_path = original_workspace

    def test_blanket_exception_on_path_resolution(self, engine: Engine, temp_dir: Path) -> None:
        """Test blanket exception handler for unexpected error during path resolution."""
        os_manager = engine.os_manager
        file_path = temp_dir / "test.txt"

        request = WriteFileRequest(file_path=str(file_path), content="Content")

        # Mock _resolve_file_path to raise unexpected exception (not ValueError/RuntimeError)
        with patch.object(os_manager, "resolve_file_path", side_effect=TypeError("Unexpected type error")):
            result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.IO_ERROR
        assert isinstance(result.result_details, ResultDetails)
        assert "unexpected error" in result.result_details.result_details[0].message.lower()

    def test_blanket_exception_on_write_operation(self, engine: Engine, temp_dir: Path) -> None:
        """Test blanket exception handler for unexpected error during write."""
        os_manager = engine.os_manager
        file_path = temp_dir / "test.txt"

        request = WriteFileRequest(file_path=str(file_path), content="Content")

        # Mock the atomic write primitive to raise an unclassified OSError
        with patch(
            "griptape_nodes.retained_mode.managers.filesystem.file_writing.atomic_write_bytes",
            side_effect=OSError("Unexpected I/O error"),
        ):
            result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.IO_ERROR
        assert isinstance(result.result_details, ResultDetails)
        assert "i/o error" in result.result_details.result_details[0].message.lower()

    def test_text_overwrite_translates_newlines_to_platform_linesep(
        self, engine: Engine, temp_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Str OVERWRITE keeps the text-mode newline translation open(mode="w") did.

        The atomic write path emits raw bytes, so without explicit translation
        every text save on Windows would silently switch from CRLF to bare LF.
        """
        import os as os_module

        monkeypatch.setattr(os_module, "linesep", "\r\n")

        file_path = temp_dir / "text.txt"
        request = WriteFileRequest(file_path=str(file_path), content="line one\nline two\n")

        result = engine.os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        assert file_path.read_bytes() == b"line one\r\nline two\r\n"

    def test_unencodable_text_overwrite_maps_to_encoding_error(self, engine: Engine, temp_dir: Path) -> None:
        """Text that cannot be represented in the requested encoding fails as ENCODING_ERROR."""
        file_path = temp_dir / "text.txt"
        request = WriteFileRequest(file_path=str(file_path), content="naïve café", encoding="ascii")

        result = engine.os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.ENCODING_ERROR
        assert not file_path.exists()

    def test_directory_destination_on_overwrite_maps_to_is_directory(self, engine: Engine, temp_dir: Path) -> None:
        """An overwrite whose destination is a directory fails as IS_DIRECTORY."""
        request = WriteFileRequest(file_path=str(temp_dir / "some.txt"), content="Content")

        with patch(
            "griptape_nodes.retained_mode.managers.filesystem.file_writing.atomic_write_bytes",
            side_effect=IsADirectoryError("that is a directory"),
        ):
            result = engine.os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.IS_DIRECTORY

    def test_windows_sharing_violation_maps_to_file_locked(self, engine: Engine, temp_dir: Path) -> None:
        """A Windows sharing violation on the rename reports FILE_LOCKED, not PERMISSION_DENIED."""
        locked_error = PermissionError("The process cannot access the file")
        locked_error.winerror = 32  # ERROR_SHARING_VIOLATION  # type: ignore[attr-defined]

        request = WriteFileRequest(file_path=str(temp_dir / "held.png"), content=b"payload")

        with patch(
            "griptape_nodes.retained_mode.managers.filesystem.file_writing.atomic_write_bytes",
            side_effect=locked_error,
        ):
            result = engine.os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.FILE_LOCKED
        assert "in use by another process" in str(result.result_details)

    def test_disk_full_on_overwrite_maps_to_disk_full(self, engine: Engine, temp_dir: Path) -> None:
        """A full destination volume fails as DISK_FULL with an actionable message.

        Workstations with small local disks and assets on nearly-full shared storage
        hit this for real; the failure must name the problem, and the atomic swap
        guarantees the previous file survives it.
        """
        import errno

        os_manager = engine.os_manager
        file_path = temp_dir / "test.txt"
        file_path.write_text("previous content")

        request = WriteFileRequest(file_path=str(file_path), content="Content")

        with patch(
            "griptape_nodes.retained_mode.managers.filesystem.file_writing.atomic_write_bytes",
            side_effect=OSError(errno.ENOSPC, "No space left on device"),
        ):
            result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.DISK_FULL
        assert isinstance(result.result_details, ResultDetails)
        message = result.result_details.result_details[0].message.lower()
        assert "disk" in message
        assert "left unchanged" in message
        assert file_path.read_text() == "previous content"

    def test_blanket_exception_on_macro_resolution_in_candidate_loop(self, engine: Engine, temp_dir: Path) -> None:
        """Test blanket exception handler for unexpected error during CREATE_NEW macro resolution."""
        os_manager = engine.os_manager
        file_path = temp_dir / "output.txt"

        # Create original file to trigger CREATE_NEW fallback
        file_path.write_text("Original")

        request = WriteFileRequest(
            file_path=str(file_path),
            content="Content",
            existing_file_policy=ExistingFilePolicy.CREATE_NEW,
        )

        # Mock ParsedMacro.resolve to raise unexpected exception during candidate generation

        def mock_resolve(_self: ParsedMacro, *_args: object, **_kwargs: object) -> str:
            # Raise unexpected exception on first call (during candidate generation)
            msg = "Unexpected type error in macro resolution"
            raise TypeError(msg)

        with patch.object(ParsedMacro, "resolve", mock_resolve):
            result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.IO_ERROR
        assert isinstance(result.result_details, ResultDetails)
        assert "unexpected error" in result.result_details.result_details[0].message.lower()


class TestParentDirectoryMatchCase:
    """Test match/case error messages for parent directory failures."""

    @pytest.fixture
    def temp_dir(self) -> Generator[Path, None, None]:
        """Create a temporary directory for testing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir)

    @pytest.fixture(autouse=True)
    def setup_workspace(self, temp_dir: Path, engine: Engine) -> Generator[None, None, None]:
        """Automatically set workspace to temp_dir for all tests."""
        original_workspace = engine.config_manager.workspace_path
        engine.config_manager.workspace_path = temp_dir
        yield
        engine.config_manager.workspace_path = original_workspace

    def test_parent_directory_permission_denied_message(self, engine: Engine, temp_dir: Path) -> None:
        """Test match/case generates correct message for PERMISSION_DENIED."""
        os_manager = engine.os_manager
        file_path = temp_dir / "subdir" / "test.txt"

        request = WriteFileRequest(file_path=str(file_path), content="Content", create_parents=True)

        # Mock _ensure_parent_directory_ready to return PERMISSION_DENIED
        with patch.object(
            os_manager.writer, "_ensure_parent_directory_ready", return_value=FileIOFailureReason.PERMISSION_DENIED
        ):
            result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.PERMISSION_DENIED
        assert isinstance(result.result_details, ResultDetails)
        message = result.result_details.result_details[0].message
        assert "permission denied" in message.lower()
        assert "parent directory" in message.lower()

    def test_parent_directory_no_create_message(self, engine: Engine, temp_dir: Path) -> None:
        """Test match/case generates correct message for POLICY_NO_CREATE_PARENT_DIRS."""
        os_manager = engine.os_manager
        file_path = temp_dir / "nonexistent" / "test.txt"

        request = WriteFileRequest(file_path=str(file_path), content="Content", create_parents=False)

        result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.POLICY_NO_CREATE_PARENT_DIRS
        assert isinstance(result.result_details, ResultDetails)
        message = result.result_details.result_details[0].message
        # Message includes "parent directory does not exist" or similar phrasing
        assert "parent directory" in message.lower()
        assert "not exist" in message.lower() or "does not exist" in message.lower()

    def test_parent_directory_generic_io_error_message(self, engine: Engine, temp_dir: Path) -> None:
        """Test match/case default case generates generic error message."""
        os_manager = engine.os_manager
        file_path = temp_dir / "subdir" / "test.txt"

        request = WriteFileRequest(file_path=str(file_path), content="Content", create_parents=True)

        # Mock _ensure_parent_directory_ready to return IO_ERROR (not permission or policy)
        with patch.object(
            os_manager.writer, "_ensure_parent_directory_ready", return_value=FileIOFailureReason.IO_ERROR
        ):
            result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.IO_ERROR
        assert isinstance(result.result_details, ResultDetails)
        message = result.result_details.result_details[0].message
        assert "error creating parent directory" in message.lower()


class TestOnDemandCandidateGeneration:
    """Test that CREATE_NEW generates candidates on-demand, not all upfront."""

    @pytest.fixture
    def temp_dir(self) -> Generator[Path, None, None]:
        """Create a temporary directory for testing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir)

    @pytest.fixture(autouse=True)
    def setup_workspace(self, temp_dir: Path, engine: Engine) -> Generator[None, None, None]:
        """Automatically set workspace to temp_dir for all tests."""
        original_workspace = engine.config_manager.workspace_path
        engine.config_manager.workspace_path = temp_dir
        yield
        engine.config_manager.workspace_path = original_workspace

    def test_on_demand_generation_early_success(self, engine: Engine, temp_dir: Path) -> None:
        """Test CREATE_NEW only resolves macros until it finds available filename."""
        os_manager = engine.os_manager
        file_path = temp_dir / "output.txt"

        # CREATE_NEW always tries the first-try path first (without index)
        # So create files output.txt, output_1.txt, output_2.txt, output_3.txt, output_4.txt
        # Leave output_5.txt available
        file_path.write_text("Original")  # output.txt
        for i in range(1, 5):
            (temp_dir / f"output_{i}.txt").write_text(f"File {i}")

        request = WriteFileRequest(
            file_path=str(file_path),
            content="File 5",
            existing_file_policy=ExistingFilePolicy.CREATE_NEW,
        )

        # Track how many times macro resolution is called
        resolve_call_count = 0
        original_resolve = ParsedMacro.resolve

        def counting_resolve(self: ParsedMacro, *args: object, **kwargs: object) -> str:  # type: ignore[misc]
            nonlocal resolve_call_count
            resolve_call_count += 1
            return original_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

        with patch.object(ParsedMacro, "resolve", counting_resolve):
            result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        assert (temp_dir / "output_5.txt").exists()

        # Should only resolve macros for candidates we actually need to try, not all 1000
        # (May include scanning calls, but definitely not 1000)
        max_expected_resolutions = 100
        min_expected_resolutions = 1
        assert resolve_call_count < max_expected_resolutions, (
            f"Expected < {max_expected_resolutions} macro resolutions, got {resolve_call_count}"
        )
        assert resolve_call_count >= min_expected_resolutions, (
            f"Expected >= {min_expected_resolutions} macro resolution, got {resolve_call_count}"
        )

    def test_on_demand_generation_stops_on_success(self, engine: Engine, temp_dir: Path) -> None:
        """Test CREATE_NEW stops generating candidates immediately after successful write."""
        os_manager = engine.os_manager
        file_path = temp_dir / "test.txt"

        # Create original file to trigger fallback
        file_path.write_text("Original")

        request = WriteFileRequest(
            file_path=str(file_path),
            content="New content",
            existing_file_policy=ExistingFilePolicy.CREATE_NEW,
        )

        # Track _write_with_portalocker calls
        write_attempts = []
        original_write = os_manager.writer._write_with_portalocker

        def tracking_write(*args: object, **kwargs: object) -> int:  # type: ignore[misc]
            write_attempts.append(args[0] if args else None)  # Track the path
            return original_write(*args, **kwargs)  # type: ignore[arg-type]

        with patch.object(os_manager.writer, "_write_with_portalocker", tracking_write):
            result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)

        # Should only have 2 write attempts: original path (fails), then test_1.txt (succeeds)
        expected_attempts = 2
        assert len(write_attempts) == expected_attempts, (
            f"Expected {expected_attempts} write attempts, got {len(write_attempts)}"
        )


class TestMetadataInjection:
    """Test workflow metadata injection in WriteFileRequest handler."""

    INJECT_PATH = "griptape_nodes.retained_mode.managers.artifact_providers.image.image_artifact_provider.collect_workflow_metadata"

    @pytest.fixture
    def temp_dir(self) -> Generator[Path, None, None]:
        """Create a temporary directory for testing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir)

    @pytest.fixture(autouse=True)
    def setup_workspace(self, temp_dir: Path, engine: Engine) -> Generator[None, None, None]:
        """Automatically set workspace to temp_dir for all tests."""
        original_workspace = engine.config_manager.workspace_path
        engine.config_manager.workspace_path = temp_dir
        yield
        engine.config_manager.workspace_path = original_workspace

    def test_metadata_injected_for_bytes_content(self, engine: Engine, temp_dir: Path) -> None:
        """Test that metadata is collected and embedded for bytes content."""
        os_manager = engine.os_manager
        file_path = temp_dir / "image.png"
        original_bytes = b"fake png bytes"
        injected_bytes = b"fake png bytes with metadata"

        request = WriteFileRequest(file_path=str(file_path), content=original_bytes)

        metadata = {"gtn_saved_at": "2024-01-01T00:00:00+00:00"}
        provider = MagicMock()
        provider.collect_metadata_for_write.return_value = metadata
        provider.prepare_content_for_write.return_value = injected_bytes
        with patch.object(engine.artifact_manager, "provider_for_write", return_value=provider) as mock_lookup:
            result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        mock_lookup.assert_called_once_with("image.png")
        provider.collect_metadata_for_write.assert_called_once_with("image.png", engine.current_workflow())
        provider.prepare_content_for_write.assert_called_once_with(original_bytes, "image.png", metadata)

    def test_metadata_is_collected_for_the_open_workflow_when_the_request_names_none(
        self, engine: Engine, temp_dir: Path
    ) -> None:
        """The embedded metadata describes the workflow the sidecar records, not none."""
        workflow = engine.current_workflow()
        seen = []

        def collect(_file_name: str, collected_for: object) -> dict[str, str]:
            seen.append(collected_for)
            return {}

        provider = MagicMock()
        provider.collect_metadata_for_write.side_effect = collect
        with patch.object(engine.artifact_manager, "provider_for_write", return_value=provider):
            result = engine.handle_request(WriteFileRequest(file_path=str(temp_dir / "image.png"), content=b"png"))

        assert isinstance(result, WriteFileResultSuccess)
        assert seen == [workflow]

    def test_metadata_not_injected_when_skip_flag_set(self, engine: Engine, temp_dir: Path) -> None:
        """Test that injection is skipped when skip_metadata_injection=True."""
        os_manager = engine.os_manager
        file_path = temp_dir / "image.png"

        request = WriteFileRequest(
            file_path=str(file_path),
            content=b"fake png bytes",
            skip_metadata_injection=True,
        )

        with patch.object(engine.artifact_manager, "provider_for_write") as mock_prepare:
            result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        mock_prepare.assert_not_called()

    def test_metadata_not_injected_when_config_disabled(self, engine: Engine, temp_dir: Path) -> None:
        """Test that injection is skipped when auto_inject_workflow_metadata config is False."""
        os_manager = engine.os_manager
        file_path = temp_dir / "image.png"

        request = WriteFileRequest(file_path=str(file_path), content=b"fake png bytes")

        with (
            patch.object(
                engine.config_manager,
                "get_config_value",
                side_effect=lambda key, **kwargs: (
                    False if key == "auto_inject_workflow_metadata" else kwargs.get("default")
                ),
            ),
            patch.object(engine.artifact_manager, "provider_for_write") as mock_prepare,
        ):
            result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        mock_prepare.assert_not_called()

    def test_metadata_not_injected_for_str_content(self, engine: Engine, temp_dir: Path) -> None:
        """Test that injection is skipped for str content (only bytes are images)."""
        os_manager = engine.os_manager
        file_path = temp_dir / "text.txt"

        request = WriteFileRequest(file_path=str(file_path), content="text content")

        with patch.object(engine.artifact_manager, "provider_for_write") as mock_prepare:
            result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        mock_prepare.assert_not_called()

    def test_injection_failure_logs_warning_and_write_succeeds(
        self, engine: Engine, temp_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Test that injection failure logs a warning and the write succeeds with original content."""
        engine.artifact_manager.on_handle_register_artifact_provider_request(
            RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider)
        )
        os_manager = engine.os_manager
        file_path = temp_dir / "image.png"
        original_bytes = b"fake png bytes"

        request = WriteFileRequest(file_path=str(file_path), content=original_bytes)

        with patch(self.INJECT_PATH, side_effect=RuntimeError("injection failed")), caplog.at_level(logging.WARNING):
            result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        assert file_path.read_bytes() == original_bytes
        assert any("Attempted to collect workflow metadata" in record.message for record in caplog.records)

    def test_injected_content_is_written_to_disk(self, engine: Engine, temp_dir: Path) -> None:
        """Test that the injected (modified) content is what gets written to disk."""
        os_manager = engine.os_manager
        file_path = temp_dir / "image.png"
        original_bytes = b"fake png bytes"
        injected_bytes = b"fake png bytes with metadata injected"

        request = WriteFileRequest(file_path=str(file_path), content=original_bytes)

        provider = MagicMock()
        provider.collect_metadata_for_write.return_value = {"k": "v"}
        provider.prepare_content_for_write.return_value = injected_bytes
        with patch.object(engine.artifact_manager, "provider_for_write", return_value=provider):
            result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        assert file_path.read_bytes() == injected_bytes


class TestProvenanceElections:
    """Test sidecar metadata file creation alongside file writes."""

    @pytest.fixture
    def temp_dir(self) -> Generator[Path, None, None]:
        """Create a temporary directory for testing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            # Resolve so the path matches what ConfigManager.workspace_path and
            # the canonicalized project_base_dir store. On Windows, tempfile
            # returns the 8.3 short form (C:\Users\RUNNER~1\...); both sides
            # must agree for decompose_source_path's relative_to() check to hold.
            yield Path(tmpdir).resolve()

    @pytest.fixture(autouse=True)
    def setup_workspace(self, temp_dir: Path, engine: Engine) -> Generator[None, None, None]:
        """Set workspace to temp_dir and load a project template for sidecar path resolution."""
        config_manager = engine.config_manager
        original_workspace = config_manager.workspace_path
        # Set the *configured* workspace_directory, not just the workspace_path property.
        # The project loaded below is parentless, so activation resolves its workspace via
        # decide_workspace's global-default branch (the configured workspace_directory) and
        # pins it with set_workspace_override. A bare workspace_path assignment would be
        # clobbered by that pin; setting the configured value makes the pin land on temp_dir.
        config_manager.set_config_value("workspace_directory", str(temp_dir))

        # Create a project template file so record path resolution has a project to
        # use. The format gate widens to ALL_FILES so plain-text writes exercise the
        # legacy-shim mechanics; the shipped default is covered in the provenance tests.
        project_yml = temp_dir / "project_template.yml"
        project_yml.write_text(DEFAULT_PROJECT_TEMPLATE.to_overlay_yaml(DEFAULT_PROJECT_TEMPLATE))
        load_result = engine.handle_request(LoadProjectTemplateRequest(project_path=project_yml))
        if isinstance(load_result, LoadProjectTemplateResultSuccess):
            engine.handle_request(SetCurrentProjectRequest(project_id=load_result.project_id))

        yield

        engine.handle_request(SetCurrentProjectRequest(project_id=None))
        config_manager.set_config_value("workspace_directory", str(original_workspace))

    def test_nothing_recorded_for_unclaimed_format_without_content(self, engine: Engine, temp_dir: Path) -> None:
        """An un-elected write of a format no artifact provider claims records nothing."""
        os_manager = engine.os_manager
        file_path = temp_dir / "output.txt"

        request = WriteFileRequest(file_path=str(file_path), content="hello")
        result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        assert result.provenance is None
        assert not (temp_dir / ".griptape-nodes-metadata").exists()
        assert not (temp_dir / "griptape-nodes-provenance").exists()

    def test_claimed_format_records_without_any_election(self, engine: Engine, temp_dir: Path) -> None:
        """The PROJECT governs capture: a bare write of a claimed format gets a record.

        No provenance on the request, no destination, no node author involvement --
        the per-artifact-type table alone decides, so provenance coverage never
        depends on how a save site spelled its write.
        """
        engine.handle_request(RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider))
        os_manager = engine.os_manager
        file_path = temp_dir / "bare.png"

        request = WriteFileRequest(file_path=str(file_path), content=_png_bytes())
        result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        assert result.provenance is not None
        assert Path(result.provenance.record_path).is_file()

    def test_provenance_none_is_the_deliberate_bypass(self, engine: Engine, temp_dir: Path) -> None:
        """ProvenanceContent.none() records nothing, beating the table and its failure policy."""
        engine.handle_request(RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider))
        os_manager = engine.os_manager
        file_path = temp_dir / "declined.png"

        request = WriteFileRequest(file_path=str(file_path), content=_png_bytes(), provenance=ProvenanceContent.none())
        result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        assert result.provenance is None
        assert not (temp_dir / "griptape-nodes-provenance").exists()

    def test_coerce_updates_record_file_extension_variable(self, engine: Engine, temp_dir: Path) -> None:
        """When coercion fires, the record situation's file_extension is rewritten to match the on-disk name."""
        engine.handle_request(RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider))
        os_manager = engine.os_manager
        requested_path = temp_dir / "image.png"

        provenance_content = ProvenanceContent(
            situation=SituationMetadata(
                name="save_node_output",
                macro="{outputs}/{file_name_base}.{file_extension}",
                variables={"file_name_base": "image", "file_extension": "png"},
            ),
        )

        request = WriteFileRequest(
            file_path=str(requested_path),
            content=_jpeg_bytes(),
            provenance=provenance_content,
        )
        result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        assert result.provenance is not None
        data = _yaml_load(Path(result.provenance.record_path).read_text())
        assert data["situation"]["variables"]["file_extension"] == "jpg"
        # The caller's metadata is left as it was, so a reused destination doesn't carry it over.
        assert provenance_content.situation is not None
        assert provenance_content.situation.variables == {"file_name_base": "image", "file_extension": "png"}

    def test_situation_content_enriches_the_provenance_record(self, engine: Engine, temp_dir: Path) -> None:
        """Deprecated provenance_content callers get a provenance record instead of a sidecar."""
        engine.handle_request(RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider))
        os_manager = engine.os_manager
        file_path = temp_dir / "output.png"
        provenance_content = ProvenanceContent(
            situation=SituationMetadata(name="save_node_output", macro="{outputs}/output.png"),
        )

        request = WriteFileRequest(file_path=str(file_path), content=_png_bytes(), provenance=provenance_content)
        result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        # The old mutable sidecar is retired.
        assert not (temp_dir / ".griptape-nodes-metadata").exists()
        # A provenance record was synthesized from the legacy metadata.
        assert result.provenance is not None
        record_files = list((temp_dir / "griptape-nodes-provenance" / "by-path" / "output.png").glob("*.yaml"))
        assert len(record_files) == 1

    def test_shimmed_record_carries_situation_info(self, engine: Engine, temp_dir: Path) -> None:
        """The synthesized record preserves the legacy caller's situation block."""
        engine.handle_request(RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider))
        os_manager = engine.os_manager
        file_path = temp_dir / "image.png"
        provenance_content = ProvenanceContent(
            situation=SituationMetadata(
                name="save_node_output",
                macro="{outputs}/{node_name}.png",
                policy=SituationPolicy(on_collision=SituationFilePolicy.CREATE_NEW, create_dirs=True),
            ),
        )

        request = WriteFileRequest(file_path=str(file_path), content=_png_bytes(), provenance=provenance_content)
        result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        assert result.provenance is not None
        record_dir = temp_dir / "griptape-nodes-provenance" / "by-path" / "image.png"
        record_files = list(record_dir.glob("*.yaml"))
        assert len(record_files) == 1
        data = _yaml_load(record_files[0].read_text())
        assert data["situation"]["name"] == "save_node_output"
        assert data["situation"]["macro"] == "{outputs}/{node_name}.png"
        assert data["situation"]["policy"]["on_collision"] == "create_new"
        assert data["situation"]["policy"]["create_dirs"] is True

    def test_record_keyed_on_indexed_fallback_path(self, engine: Engine, temp_dir: Path) -> None:
        """The record keys on the actual walked name, not the requested path."""
        engine.handle_request(RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider))
        os_manager = engine.os_manager
        file_path = temp_dir / "output.png"
        file_path.write_bytes(b"prior bytes")
        provenance_content = ProvenanceContent(
            situation=SituationMetadata(name="save_node_output", macro="{outputs}/output.png"),
        )

        request = WriteFileRequest(
            file_path=str(file_path),
            content=_png_bytes(),
            existing_file_policy=ExistingFilePolicy.CREATE_NEW,
            provenance=provenance_content,
        )
        result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        actual_path = Path(result.final_file_path)
        assert actual_path.name == "output_1.png"
        record_dir = temp_dir / "griptape-nodes-provenance" / "by-path" / actual_path.name
        record_files = list(record_dir.glob("*.yaml"))
        assert len(record_files) == 1
        data = _yaml_load(record_files[0].read_text())
        assert data["artifact"]["file_name"] == "output_1.png"

    def test_record_file_extension_unchanged_for_alias_extensions(self, engine: Engine, temp_dir: Path) -> None:
        """The record situation's ``file_extension`` must reflect the on-disk name, not the raw sniff.

        Regression for the alias-extension case (jpg/jpeg, tif/tiff, m4v/mp4):
        the image provider sniffs JPEG bytes as ``"jpg"``, but writing to
        ``output.jpeg`` leaves the file at ``.jpeg`` on disk (no swap:
        ``canonical_extension("jpg") == canonical_extension("jpeg")``). The
        record situation's ``file_extension`` variable must therefore stay at
        what the caller supplied (``"jpeg"``), not get rewritten to the raw
        sniff (``"jpg"``).
        """
        engine.handle_request(RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider))
        os_manager = engine.os_manager
        file_path = temp_dir / "photo.jpeg"
        # Bind file_extension in the sidecar's situation variables so the
        # sidecar update path has something to (potentially) overwrite.
        provenance_content = ProvenanceContent(
            situation=SituationMetadata(
                name="save_node_output",
                macro="{outputs}/{file_name_base}.{file_extension}",
                variables={"file_name_base": "photo", "file_extension": "jpeg"},
            ),
        )

        request = WriteFileRequest(
            file_path=str(file_path),
            content=_jpeg_bytes(),
            provenance=provenance_content,
        )
        result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        # File landed at the caller's requested suffix (alias -> no swap).
        assert Path(result.final_file_path) == file_path
        assert file_path.exists()

        record_dir = temp_dir / "griptape-nodes-provenance" / "by-path" / "photo.jpeg"
        record_files = list(record_dir.glob("*.yaml"))
        assert len(record_files) == 1
        data = _yaml_load(record_files[0].read_text())
        # The critical assertion: the situation variable stayed at "jpeg" (the
        # caller's value), not "jpg" (the raw sniff). Before the fix this
        # returned "jpg".
        assert data["situation"]["variables"]["file_extension"] == "jpeg"


def _yaml_load(text: str) -> dict:
    from ruamel.yaml import YAML

    return YAML(typ="safe").load(text)


def _png_bytes() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (1, 1), color="white").save(buf, format="PNG")
    return buf.getvalue()


def _jpeg_bytes() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (1, 1), color="white").save(buf, format="JPEG")
    return buf.getvalue()


class TestExtensionCoercion:
    """Test extension coercion (rename suffix to match sniffed bytes) inside OSManager."""

    @pytest.fixture
    def temp_dir(self) -> Generator[Path, None, None]:
        """Create a temporary directory for testing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir).resolve()

    @pytest.fixture(autouse=True)
    def setup_workspace(self, temp_dir: Path, engine: Engine) -> Generator[None, None, None]:
        """Set workspace and register the image artifact provider so sniff_extension works."""
        original_workspace = engine.config_manager.workspace_path
        engine.config_manager.workspace_path = temp_dir

        engine.artifact_manager.on_handle_register_artifact_provider_request(
            RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider)
        )

        yield

        engine.config_manager.workspace_path = original_workspace

    def test_default_coerce_renames_jpeg_when_destination_is_png(
        self, engine: Engine, temp_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """JPEG bytes saved to a .png path should be renamed to .jpeg by default."""
        os_manager = engine.os_manager
        requested_path = temp_dir / "image.png"

        request = WriteFileRequest(file_path=str(requested_path), content=_jpeg_bytes())
        with caplog.at_level(logging.WARNING):
            result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        coerced_path = temp_dir / "image.jpg"
        assert Path(result.final_file_path) == coerced_path
        assert coerced_path.exists()
        assert not requested_path.exists()
        assert any("destination has been adjusted" in r.message for r in caplog.records)

    def test_strict_mode_returns_extension_mismatch_failure(self, engine: Engine, temp_dir: Path) -> None:
        """With coerce_extension_to_match_bytes=False, mismatched bytes should fail and leave no file."""
        os_manager = engine.os_manager
        requested_path = temp_dir / "image.png"

        request = WriteFileRequest(
            file_path=str(requested_path),
            content=_jpeg_bytes(),
            coerce_extension_to_match_bytes=False,
        )
        result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.EXTENSION_MISMATCH
        assert not requested_path.exists()
        assert not (temp_dir / "image.jpg").exists()

    def test_coerce_no_op_when_bytes_match_suffix(self, engine: Engine, temp_dir: Path) -> None:
        """No rename, no warning when bytes already match the destination suffix."""
        os_manager = engine.os_manager
        requested_path = temp_dir / "image.png"

        request = WriteFileRequest(file_path=str(requested_path), content=_png_bytes())
        result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        assert Path(result.final_file_path) == requested_path
        assert requested_path.exists()

    def test_coerce_no_op_when_sniff_returns_none(
        self, engine: Engine, temp_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Unrecognized bytes log a 'Could not identify' warning and write through unchanged."""
        os_manager = engine.os_manager
        requested_path = temp_dir / "blob.png"

        request = WriteFileRequest(file_path=str(requested_path), content=b"\x00\x01\x02\x03 not a known format")
        with caplog.at_level(logging.WARNING):
            result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        assert Path(result.final_file_path) == requested_path
        assert any("Could not recognize the bytes as a known file format" in r.message for r in caplog.records)

    def test_coerce_skipped_for_text_content(self, engine: Engine, temp_dir: Path) -> None:
        """Text writes should never trigger sniffing/rename."""
        os_manager = engine.os_manager
        requested_path = temp_dir / "notes.png"

        request = WriteFileRequest(file_path=str(requested_path), content="just some text")
        result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        assert Path(result.final_file_path) == requested_path


class TestOSWritePermissionVet:
    """Provider write-permission vet runs on every recognized-bytes write.

    After sniff picks a format, OSManager asks the format's provider whether
    the write is permitted. A denial produces WriteFileResultFailure(
    CODEC_NOT_PERMITTED) BEFORE any bytes reach disk. Format sniffing itself
    is unchanged -- only the vet is new. Unregistered / unrecognized bytes
    bypass the vet entirely (there's no provider to ask).
    """

    @pytest.fixture
    def temp_dir(self) -> Generator[Path, None, None]:
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir).resolve()

    @pytest.fixture(autouse=True)
    def setup_workspace(self, temp_dir: Path, engine: Engine) -> Generator[None, None, None]:
        # Register the image provider so PNG/JPEG bytes are recognized; the
        # vet under test is provider.check_write_permission on the returned
        # provider instance.
        original_workspace = engine.config_manager.workspace_path
        engine.config_manager.workspace_path = temp_dir

        engine.artifact_manager.on_handle_register_artifact_provider_request(
            RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider)
        )

        yield

        engine.config_manager.workspace_path = original_workspace

    def test_deny_returns_codec_not_permitted_and_no_file(
        self, engine: Engine, temp_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A provider that denies must abort the write before any bytes hit disk."""
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        expected_denial = CheckpointDenial(failures=(CheckpointFailure(detail="This codec is not licensed."),))

        # Image provider defaults to ``None`` policy (no vet). Override its
        # policy to ``FROM_BYTES`` and its from-bytes hook to deny -- keeps the
        # test focused on the vet dispatch without dragging in disk staging.
        provider_classes = engine.artifact_manager._registry.get_provider_classes_by_format("png")
        assert provider_classes, "PNG must resolve to the registered image provider"
        provider = engine.artifact_manager._registry.get_or_create_provider_instance(provider_classes[0])
        monkeypatch.setattr(
            provider.__class__, "get_write_vetting_policy", staticmethod(lambda: WriteVettingPolicy.FROM_BYTES)
        )
        monkeypatch.setattr(
            provider,
            "check_write_format_from_bytes",
            lambda data, detected_format: expected_denial,  # noqa: ARG005
        )

        os_manager = engine.os_manager
        requested_path = temp_dir / "image.png"
        request = WriteFileRequest(file_path=str(requested_path), content=_png_bytes())
        result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.CODEC_NOT_PERMITTED
        # The user-facing message must include the denial's own reason string
        # (owned by the policy) so an artist sees plain English, not "sniffed".
        assert "This codec is not licensed." in str(result.result_details)
        # And OSManager owns the "Cannot save '...'" framing -- the provider
        # denial detail is generic; the file-name wrapping happens here.
        assert "image.png" in str(result.result_details)
        assert "sniffed" not in str(result.result_details).lower()
        assert not requested_path.exists()

    def test_allow_writes_normally(self, engine: Engine, temp_dir: Path) -> None:
        """The default ``None`` policy skips the vet entirely -> allow."""
        os_manager = engine.os_manager
        requested_path = temp_dir / "image.png"

        request = WriteFileRequest(file_path=str(requested_path), content=_png_bytes())
        result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        assert Path(result.final_file_path) == requested_path
        assert requested_path.exists()

    def test_unrecognized_bytes_skip_vet_entirely(
        self, engine: Engine, temp_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """If sniff returns None (no provider claims the bytes), the vet is never invoked."""
        called: list[bool] = []

        def spy_policy(fmt: str) -> None:  # noqa: ARG001
            called.append(True)

        # Spy on ArtifactManager.get_write_vetting_policy: if OSManager ever
        # asks about an unrecognized format, we'd see it here. sniff on the
        # blob returns None, so the vet block never even reads the policy.
        monkeypatch.setattr(engine.artifact_manager, "get_write_vetting_policy", spy_policy)

        os_manager = engine.os_manager
        requested_path = temp_dir / "blob.dat"

        request = WriteFileRequest(file_path=str(requested_path), content=b"\x00\x01 not a known format")
        result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        assert called == []
        assert requested_path.exists()

    def test_deny_returns_codec_not_permitted_and_no_file_for_extensionless_destination(
        self, engine: Engine, temp_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression: extension-less destinations must not bypass the codec vet.

        Before the fix, ``_apply_extension_coercion`` returned early when the
        destination had no suffix and the vet inside it never fired, letting
        gated bytes reach disk simply by omitting the extension. The vet now
        lives in ``on_write_file_request`` and runs BEFORE coercion, so an
        extensionless destination is protected.
        """
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        expected_denial = CheckpointDenial(failures=(CheckpointFailure(detail="This codec is not licensed."),))

        provider_classes = engine.artifact_manager._registry.get_provider_classes_by_format("png")
        assert provider_classes, "PNG must resolve to the registered image provider"
        provider = engine.artifact_manager._registry.get_or_create_provider_instance(provider_classes[0])
        monkeypatch.setattr(
            provider.__class__, "get_write_vetting_policy", staticmethod(lambda: WriteVettingPolicy.FROM_BYTES)
        )
        monkeypatch.setattr(
            provider,
            "check_write_format_from_bytes",
            lambda data, detected_format: expected_denial,  # noqa: ARG005
        )

        os_manager = engine.os_manager
        # Destination has NO extension. Sniff on bytes classifies as PNG,
        # provider denies, OSManager must refuse the write. Before the fix
        # this would return Success and leave the file on disk.
        requested_path = temp_dir / "movie"
        request = WriteFileRequest(file_path=str(requested_path), content=_png_bytes())
        result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.CODEC_NOT_PERMITTED
        assert "This codec is not licensed." in str(result.result_details)
        assert not requested_path.exists()

    def test_append_writes_are_not_vetted(
        self, engine: Engine, temp_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Appends skip the codec vet: the tail alone has no container header to classify."""
        called: list[bool] = []

        def spy_policy(fmt: str) -> None:  # noqa: ARG001
            called.append(True)

        monkeypatch.setattr(engine.artifact_manager, "get_write_vetting_policy", spy_policy)

        os_manager = engine.os_manager
        requested_path = temp_dir / "image.png"
        # Seed the file so append has something to append to.
        requested_path.write_bytes(_png_bytes())

        request = WriteFileRequest(file_path=str(requested_path), content=_png_bytes(), append=True)
        os_manager.engine.handle_request(request)

        assert called == []

    def test_unrecognized_policy_variant_raises_loudly(
        self, engine: Engine, temp_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A future ``WriteVettingPolicy`` variant OSManager doesn't know how to dispatch must fail loud.

        Silently falling through would let an unrecognized policy bless every
        write that reached it. Simulate the future variant by returning a
        sentinel string the switch doesn't recognize.
        """
        monkeypatch.setattr(
            engine.artifact_manager,
            "get_write_vetting_policy",
            lambda fmt: "future_variant",  # noqa: ARG005
        )

        os_manager = engine.os_manager
        requested_path = temp_dir / "image.png"
        request = WriteFileRequest(file_path=str(requested_path), content=_png_bytes())
        result = os_manager.engine.handle_request(request)

        assert isinstance(result, ResultPayloadFailure)
        assert isinstance(result.exception, RuntimeError)
        assert "Unrecognized WriteVettingPolicy" in str(result.exception)
        assert not requested_path.exists()

    def test_from_path_policy_stages_bytes_and_provides_path_to_provider(
        self, engine: Engine, temp_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When a provider declares ``FROM_PATH`` OSManager stages bytes, hands the provider a path, and truncates + deletes after.

        The provider must (a) receive a filesystem path that exists at call
        time, (b) never see the raw bytes, (c) never re-enter ``handle_request``
        for cleanup: OSManager owns the whole staged-file lifecycle.
        """
        seen_paths: list[str] = []

        def from_path_hook(source_path: str, detected_format: str) -> None:  # noqa: ARG001
            # Path must exist at hook-call time.
            assert Path(source_path).exists()
            assert Path(source_path).read_bytes() == _png_bytes()
            seen_paths.append(source_path)

        provider_classes = engine.artifact_manager._registry.get_provider_classes_by_format("png")
        assert provider_classes
        provider = engine.artifact_manager._registry.get_or_create_provider_instance(provider_classes[0])
        monkeypatch.setattr(
            provider.__class__, "get_write_vetting_policy", staticmethod(lambda: WriteVettingPolicy.FROM_PATH)
        )
        monkeypatch.setattr(provider, "check_write_format_from_path", from_path_hook)

        os_manager = engine.os_manager
        requested_path = temp_dir / "image.png"
        request = WriteFileRequest(file_path=str(requested_path), content=_png_bytes())
        result = os_manager.engine.handle_request(request)

        # Allowed: the write proceeds to the real destination.
        assert isinstance(result, WriteFileResultSuccess)
        assert requested_path.exists()
        # The staged temp path must have been truncated + deleted after the vet.
        assert len(seen_paths) == 1
        assert not Path(seen_paths[0]).exists(), "staged codec-vet temp must be cleaned up"

    def test_from_path_policy_staging_failure_fails_closed(
        self, engine: Engine, temp_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """If staging the vet's temp file blows up, the write must be refused, not permitted.

        An unstageable vet cannot verify the write is compliant -- fail closed
        rather than silently blessing bytes because we couldn't run the check.
        """
        provider_classes = engine.artifact_manager._registry.get_provider_classes_by_format("png")
        assert provider_classes
        provider = engine.artifact_manager._registry.get_or_create_provider_instance(provider_classes[0])
        monkeypatch.setattr(
            provider.__class__, "get_write_vetting_policy", staticmethod(lambda: WriteVettingPolicy.FROM_PATH)
        )

        provider_hook_calls: list[str] = []

        def from_path_hook(source_path: str, detected_format: str) -> None:  # noqa: ARG001
            provider_hook_calls.append(source_path)

        monkeypatch.setattr(provider, "check_write_format_from_path", from_path_hook)

        # Break the staging step by making the SAVE_TEMP_FILE macro resolve fail.
        # Easiest: monkeypatch _stage_bytes_at_temp on the manager to raise.
        os_manager = engine.os_manager

        def raise_staging(*_args, **_kwargs):  # type: ignore[no-untyped-def]  # noqa: ANN202
            msg = "simulated staging outage"
            raise StagingFailedError(msg, FileIOFailureReason.INVALID_PATH)

        monkeypatch.setattr(os_manager.writer, "_stage_bytes_at_temp", raise_staging)

        requested_path = temp_dir / "image.png"
        request = WriteFileRequest(file_path=str(requested_path), content=_png_bytes())
        result = os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.CODEC_NOT_PERMITTED
        assert "staging for verification failed" in str(result.result_details)
        assert not requested_path.exists()
        # Provider hook must not have been called if we couldn't stage.
        assert provider_hook_calls == []

    def test_from_path_policy_cleanup_dispatches_delete_file_request(
        self, engine: Engine, temp_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Cleanup must go through ``DeleteFileRequest``, not raw ``Path.unlink``.

        Routing the delete through the request handler is what gets us the
        workspace containment, permanent-vs-trash policy, and audit logging
        that ``on_delete_file_request`` enforces. If a future change swapped
        the dispatch for a raw ``unlink``, codec-vet cleanups would silently
        opt out of that policy -- this test catches that regression.
        """
        from griptape_nodes.retained_mode.events.os_events import (
            DeleteFileRequest,
            DeleteFileResultSuccess,
            DeletionBehavior,
            DeletionOutcome,
        )

        provider_classes = engine.artifact_manager._registry.get_provider_classes_by_format("png")
        assert provider_classes
        provider = engine.artifact_manager._registry.get_or_create_provider_instance(provider_classes[0])
        monkeypatch.setattr(
            provider.__class__, "get_write_vetting_policy", staticmethod(lambda: WriteVettingPolicy.FROM_PATH)
        )
        monkeypatch.setattr(
            provider,
            "check_write_format_from_path",
            lambda source_path, detected_format: None,  # noqa: ARG005
        )

        # Intercept DeleteFileRequest at the event dispatcher and record every
        # call. Handler returns Success so the vet's cleanup logs no error.
        seen_deletes: list[DeleteFileRequest] = []

        def spy_delete_handler(request: DeleteFileRequest) -> DeleteFileResultSuccess:
            seen_deletes.append(request)
            # OSManager always passes ``path`` (not the file_entry alternative)
            # for codec-vet cleanup -- narrow the type for the rest of this handler.
            assert request.path is not None
            # Real unlink so the file is actually gone -- keeps the "staged
            # file must be cleaned up" invariant from the sibling test intact.
            Path(request.path).unlink(missing_ok=True)
            return DeleteFileResultSuccess(
                deleted_path=request.path,
                was_directory=False,
                deleted_paths=[request.path],
                outcome=DeletionOutcome.PERMANENTLY_DELETED,
                result_details="delete recorded by spy",
            )

        event_manager = engine.event_manager
        registry = event_manager._request_type_to_manager
        monkeypatch.setitem(registry, DeleteFileRequest, spy_delete_handler)

        requested_path = temp_dir / "image.png"
        request = WriteFileRequest(file_path=str(requested_path), content=_png_bytes())
        result = engine.os_manager.engine.handle_request(request)

        assert isinstance(result, WriteFileResultSuccess)
        # Exactly one DeleteFileRequest for the staged temp; not more (would
        # indicate double-cleanup) and not zero (would indicate unlink bypass).
        assert len(seen_deletes) == 1
        # PERMANENTLY_DELETE -- codec-vet temps should never land in the trash
        # where an artist could recover legally-encumbered bytes.
        assert seen_deletes[0].deletion_behavior == DeletionBehavior.PERMANENTLY_DELETE
        # The staged path (not the destination) is what's being deleted.
        assert seen_deletes[0].path != str(requested_path)


class TestExtensionCoercionDoesNotClobberPriorSave:
    """Regression for issue #4924.

    Before the fix, CREATE_NEW saves whose bytes coerced to a different suffix than the
    template's would silently overwrite a prior save: the index scan globbed the template's
    suffix, missed the previously-coerced file, returned the same index, and the post-write
    rename clobbered it. After the fix the planner sniffs once up front and every candidate
    path (try-first, scan glob, indexed-walk) ends at the sniffed suffix, so each save
    lands on a distinct index.
    """

    @pytest.fixture
    def temp_dir(self) -> Generator[Path, None, None]:
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir).resolve()

    @pytest.fixture(autouse=True)
    def setup_project(self, temp_dir: Path, engine: Engine) -> Generator[None, None, None]:
        original_workspace = engine.config_manager.workspace_path

        project_yml = temp_dir / "project_template.yml"
        project_yml.write_text(DEFAULT_PROJECT_TEMPLATE.to_overlay_yaml(DEFAULT_PROJECT_TEMPLATE))
        load_result = engine.handle_request(LoadProjectTemplateRequest(project_path=project_yml))
        if isinstance(load_result, LoadProjectTemplateResultSuccess):
            engine.handle_request(SetCurrentProjectRequest(project_id=load_result.project_id))

        engine.artifact_manager.on_handle_register_artifact_provider_request(
            RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider)
        )

        engine.config_manager.workspace_path = temp_dir

        yield

        engine.handle_request(SetCurrentProjectRequest(project_id=None))
        engine.config_manager.workspace_path = original_workspace

    @pytest.fixture
    def outputs_dir(self, temp_dir: Path, setup_project: None) -> Path:  # noqa: ARG002
        outputs = temp_dir / "outputs"
        outputs.mkdir(parents=True, exist_ok=True)
        return outputs

    def test_padded_index_macro_does_not_clobber_previously_coerced_save(self, outputs_dir: Path) -> None:
        """The exact scenario from issue #4924.

        Macro declares ``.png`` but the bytes sniff as JPEG. Two CREATE_NEW saves with the
        same JPEG bytes should produce ``render_v001.jpg`` AND ``render_v002.jpg``, with
        the first save intact. Before the fix the second save overwrote the first.
        """
        macro_path = MacroPath(ParsedMacro("{outputs}/render_v{_index:03}.png"), {})

        first_payload = _jpeg_bytes()
        FileDestination(macro_path, existing_file_policy=ExistingFilePolicy.CREATE_NEW).write_bytes(first_payload)

        second_payload = _jpeg_bytes()
        FileDestination(macro_path, existing_file_policy=ExistingFilePolicy.CREATE_NEW).write_bytes(second_payload)

        v001 = outputs_dir / "render_v001.jpg"
        v002 = outputs_dir / "render_v002.jpg"

        assert v001.exists(), "First coerced save must still exist after the second save"
        assert v002.exists(), "Second save must land at v002, not clobber v001"
        # The template's .png suffix must never appear on disk for these saves.
        assert not (outputs_dir / "render_v001.png").exists()
        assert not (outputs_dir / "render_v002.png").exists()

    def test_plain_path_create_new_with_mismatched_bytes_does_not_clobber(
        self, engine: Engine, outputs_dir: Path
    ) -> None:
        """Plain string path variant: two JPEG saves to ``output.png`` produce two .jpg files."""
        os_manager = engine.os_manager
        requested_path = outputs_dir / "output.png"

        first_result = os_manager.engine.handle_request(
            WriteFileRequest(
                file_path=str(requested_path),
                content=_jpeg_bytes(),
                existing_file_policy=ExistingFilePolicy.CREATE_NEW,
            )
        )
        second_result = os_manager.engine.handle_request(
            WriteFileRequest(
                file_path=str(requested_path),
                content=_jpeg_bytes(),
                existing_file_policy=ExistingFilePolicy.CREATE_NEW,
            )
        )

        assert isinstance(first_result, WriteFileResultSuccess)
        assert isinstance(second_result, WriteFileResultSuccess)
        first_path = Path(first_result.final_file_path)
        second_path = Path(second_result.final_file_path)
        assert first_path != second_path, "Second save must not reuse the first save's path"
        assert first_path.exists()
        assert second_path.exists()
        assert first_path.suffix == ".jpg"
        assert second_path.suffix == ".jpg"


class TestCreateNewMacroIndexSeed:
    """A required ``{x:NN}`` slot in a CREATE_NEW save macro auto-allocates the next index.

    Drives the production write path (``FileDestination(macro_path).write_bytes(...)``).
    The seed assigns ``1`` to the padded slot in ``on_get_path_for_macro_request`` (gated
    on ``existing_file_policy=CREATE_NEW``); on collision OSManager walks forward against
    the user's original macro through the project resolver each iteration.

    The padding spec (``NumericPaddingFormat``) is the macro author's opt-in: a single
    unresolved required variable WITH padding is treated as an auto-index slot. Without
    padding the request must fail loudly so callers can't silently auto-fill a variable
    they forgot to bind (e.g. ``{shot}`` on its own).
    """

    @pytest.fixture
    def temp_dir(self) -> Generator[Path, None, None]:
        with tempfile.TemporaryDirectory() as tmpdir:
            # On Windows tempfile may return the 8.3 short form; resolve so the test's
            # comparisons match what the macro resolver canonicalizes to.
            yield Path(tmpdir).resolve()

    @pytest.fixture(autouse=True)
    def setup_project(self, temp_dir: Path, engine: Engine) -> Generator[None, None, None]:
        # Production macro resolution requires a loaded project so `{outputs}` from the
        # default template can resolve to <workspace>/outputs.
        #
        # Critical ordering: Load the project FIRST, activate it, THEN force the
        # workspace_path. SetCurrentProjectRequest internally re-derives workspace_path
        # from the project/workspace config layers (see ProjectManager._activate_project),
        # which would clobber any earlier workspace_path assignment. Setting it AFTER
        # activation makes our temp_dir stick for the duration of the test.
        original_workspace = engine.config_manager.workspace_path

        project_yml = temp_dir / "project_template.yml"
        project_yml.write_text(DEFAULT_PROJECT_TEMPLATE.to_overlay_yaml(DEFAULT_PROJECT_TEMPLATE))
        load_result = engine.handle_request(LoadProjectTemplateRequest(project_path=project_yml))
        if isinstance(load_result, LoadProjectTemplateResultSuccess):
            engine.handle_request(SetCurrentProjectRequest(project_id=load_result.project_id))

        engine.config_manager.workspace_path = temp_dir

        yield

        engine.handle_request(SetCurrentProjectRequest(project_id=None))
        engine.config_manager.workspace_path = original_workspace

    @pytest.fixture
    def outputs_dir(self, temp_dir: Path, setup_project: None) -> Path:  # noqa: ARG002
        # Default project template binds {outputs} to the relative path "outputs",
        # so saved files land under <workspace>/outputs/. Pre-create AFTER setup_project
        # has finished mutating workspace_path, so the directory we create matches the
        # workspace the resolver will use during the test.
        outputs = temp_dir / "outputs"
        outputs.mkdir(parents=True, exist_ok=True)
        return outputs

    @staticmethod
    def _save(macro_path: MacroPath, content: bytes) -> None:
        FileDestination(
            macro_path,
            existing_file_policy=ExistingFilePolicy.CREATE_NEW,
        ).write_bytes(content)

    def test_first_save_with_padded_required_index_writes_v001(self, outputs_dir: Path) -> None:
        """Bug #4875: the first save must produce v001, not fail with MISSING_REQUIRED."""
        macro_path = MacroPath(ParsedMacro("{outputs}/render_v{_index:03}.png"), {})

        self._save(macro_path, b"first")

        assert (outputs_dir / "render_v001.png").exists()

    def test_subsequent_saves_increment_with_padding_preserved(self, outputs_dir: Path) -> None:
        """Three saves in a row must produce v001, v002, v003 — not v001, v001_1, v001_2."""
        macro_path = MacroPath(ParsedMacro("{outputs}/render_v{_index:03}.png"), {})

        for _ in range(3):
            self._save(macro_path, b"x")

        assert (outputs_dir / "render_v001.png").exists()
        assert (outputs_dir / "render_v002.png").exists()
        assert (outputs_dir / "render_v003.png").exists()

    def test_gap_fill_picks_lowest_unused_padded_index(self, outputs_dir: Path) -> None:
        """If v001 and v003 exist, next save must take v002 (gap-fill)."""
        (outputs_dir / "render_v001.png").write_bytes(b"existing")
        (outputs_dir / "render_v003.png").write_bytes(b"existing")

        macro_path = MacroPath(ParsedMacro("{outputs}/render_v{_index:03}.png"), {})

        self._save(macro_path, b"new")

        assert (outputs_dir / "render_v002.png").exists()
        assert (outputs_dir / "render_v002.png").read_bytes() == b"new"

    def test_hash_shorthand_macro_auto_allocates_like_padded_legacy(self, outputs_dir: Path) -> None:
        """A `{###}` sequence-slot macro auto-allocates v001/v002/v003 just like the legacy `{_index:03}` form.

        Drives the production write path through the new explicit syntax. The
        parser emits a ``SequenceFormat`` slot which ``_has_sequence_slot_marker``
        recognizes through the seed gate and the collision-walk gate — so the
        ``{###}`` macro produces the same v001/v002/v003 sequence as the legacy
        ``{_index:03}`` form would. (The glob-builder's ``SequenceFormat`` →
        `*` branch is a separate code path exercised by
        ``test_sequence_format_glob_uses_permissive_wildcard`` in
        ``test_os_manager.py``.)
        """
        macro_path = MacroPath(ParsedMacro("{outputs}/render_v{###}.png"), {})

        for _ in range(3):
            self._save(macro_path, b"x")

        assert (outputs_dir / "render_v001.png").exists()
        assert (outputs_dir / "render_v002.png").exists()
        assert (outputs_dir / "render_v003.png").exists()

    def test_unbound_required_var_without_padding_fails_loudly(self, outputs_dir: Path) -> None:
        """Safety: an unbound `{shot}` must NOT silently auto-allocate as 1, 2, 3, ….

        Without the `:NN` padding marker the macro author hasn't opted into auto-index
        semantics. A single unresolved required var here is a configuration mistake (the
        user forgot to wire `{shot}` to a node parameter), and we must surface it as
        MISSING_MACRO_VARIABLES rather than write `1_render.png`, `2_render.png`, … to
        disk under a name the user never intended.
        """
        macro_path = MacroPath(ParsedMacro("{outputs}/{shot}_render.png"), {})

        # Macro resolution happens inside OSManager during WriteFileRequest, so the
        # missing-variables failure surfaces as FileWriteError (not FileLoadError).
        with pytest.raises(FileWriteError) as excinfo:
            self._save(macro_path, b"should not write")

        assert excinfo.value.failure_reason == FileIOFailureReason.MISSING_MACRO_VARIABLES
        # And nothing was silently auto-allocated.
        assert not any(outputs_dir.iterdir())

    # ---------------------------------------------------------------------
    # Stress tests — Tier 1 (must ship with this PR)
    # ---------------------------------------------------------------------

    def test_user_var_with_glob_metacharacters_does_not_match_siblings(self, outputs_dir: Path) -> None:
        """User-supplied values with glob metacharacters must not match siblings during the scan.

        ``partial_resolve`` substitutes user variable values directly into the static segments
        of the glob pattern. If a user binds ``file_name_base="render[final]"`` (or contains
        ``?`` / ``*``), those characters become glob metacharacters and the scan could match
        unintended files — e.g. a sibling literal-bracket name might shadow the real one.

        Pre-create a sibling that *would* false-positive against an unescaped glob, then drive
        a CREATE_NEW save and assert: (a) the new file lands at the literal name, and (b) the
        index allocated reflects only files whose name actually matches the literal template,
        not the false-positive. If this fails the fix lives in
        ``_build_glob_pattern_from_partially_resolved`` (or its caller) and tracks under a
        follow-up issue — see the plan file.
        """
        # Bracket class would match any single char in the class — `renderx_v001.png` would
        # match `render[final]_v???.png` if the brackets aren't escaped at the glob level.
        (outputs_dir / "renderf_v001.png").write_bytes(b"trap")
        # The literal-named existing file we DO want the scan to honor.
        (outputs_dir / "render[final]_v001.png").write_bytes(b"existing")

        macro_path = MacroPath(
            ParsedMacro("{outputs}/{file_name_base}_v{_index:03}.png"),
            {"file_name_base": "render[final]"},
        )

        self._save(macro_path, b"new")

        # Either (a) the scan correctly ignores `renderf_v001.png` and gap-fills/extends from
        # the real `render[final]_v001.png`, or (b) the test surfaces a real escaping bug —
        # in which case we fix it or xfail with a follow-up issue link.
        assert (outputs_dir / "render[final]_v002.png").exists()
        assert (outputs_dir / "render[final]_v002.png").read_bytes() == b"new"

    @pytest.mark.skipif(
        sys.platform != "darwin",
        reason="NFC/NFD divergence is most acute on macOS HFS+/APFS where readdir may return either form",
    )
    def test_unicode_nfd_filename_round_trip(self, outputs_dir: Path) -> None:
        """Existing files written with one Unicode normal form must be recognized by the scan.

        ``parsed_macro.extract_variables`` matches static segments byte-for-byte. If a user
        binds ``file_name_base="café"`` (NFC: ``café`` precomposed → ``café``) but the
        on-disk readdir returns the NFD form (``café`` decomposed), extraction fails
        silently and the scan returns 1 even though v001 already exists. macOS is the most
        likely place this bites; gate the test there.
        """
        # Pre-create a v001 in the form macOS may store internally (NFD).
        nfd_name = unicodedata.normalize("NFD", "café") + "_v001.png"
        (outputs_dir / nfd_name).write_bytes(b"existing")

        # Macro author binds the NFC form (the form their text editor / API likely produced).
        macro_path = MacroPath(
            ParsedMacro("{outputs}/{file_name_base}_v{_index:03}.png"),
            {"file_name_base": unicodedata.normalize("NFC", "café")},
        )

        self._save(macro_path, b"new")

        # Whichever form ends up on disk, the next index must be 002 — not 001 (which would
        # collide with the existing file via the convert-on-collision fallback). We can't
        # name the expected file directly since we don't know which normal form the FS will
        # use; glob for either NFC or NFD form of the cafe-with-accent prefix.
        v002_candidates = [p for p in outputs_dir.iterdir() if p.name.endswith("_v002.png")]
        assert len(v002_candidates) == 1, f"Expected exactly one v002, got {v002_candidates}"
        assert v002_candidates[0].read_bytes() == b"new"

    @pytest.mark.parametrize("policy", [ExistingFilePolicy.OVERWRITE, ExistingFilePolicy.FAIL])
    def test_non_create_new_policies_do_not_seed_padded_index(
        self, outputs_dir: Path, policy: ExistingFilePolicy
    ) -> None:
        """OVERWRITE and FAIL must NOT auto-seed `{_index:03}` — that's CREATE_NEW's contract.

        ``GetPathForMacroRequest`` only fires the auto-seed when ``existing_file_policy``
        is ``CREATE_NEW``. Other policies surface MISSING_REQUIRED_VARIABLES so callers
        see a real configuration error rather than silently allocating an indexed path.
        """
        macro_path = MacroPath(ParsedMacro("{outputs}/render_v{_index:03}.png"), {})

        # Write surfaces the macro-resolution failure as a FileWriteError (the failure
        # happens inside OSManager during WriteFileRequest, not in file.py's resolver).
        # Same failure_reason either way: MISSING_MACRO_VARIABLES.
        with pytest.raises(FileWriteError) as excinfo:
            FileDestination(macro_path, existing_file_policy=policy).write_bytes(b"should not write")

        assert excinfo.value.failure_reason == FileIOFailureReason.MISSING_MACRO_VARIABLES
        assert not any(outputs_dir.iterdir())

    def test_read_path_does_not_seed_padded_index(self, outputs_dir: Path) -> None:
        """`File.read()` against a padded `{_index:03}` macro must fail loudly, not auto-allocate.

        The seed-on-retry only fires when ``resolve_file_path`` is called with
        ``existing_file_policy=CREATE_NEW``. Read paths leave the policy as ``None`` so an
        unbound index variable surfaces as MISSING_REQUIRED_VARIABLES. Critical: a silent
        auto-fill on a read would point reads at non-existent indexed files and quietly
        return wrong data.
        """
        # Pre-populate so even if the seed mistakenly fires, there's something to "find".
        (outputs_dir / "render_v001.png").write_bytes(b"existing")

        macro_path = MacroPath(ParsedMacro("{outputs}/render_v{_index:03}.png"), {})

        with pytest.raises(FileLoadError) as excinfo:
            File(macro_path).read()

        assert excinfo.value.failure_reason == FileIOFailureReason.MISSING_MACRO_VARIABLES

    def test_same_index_variable_used_in_directory_and_filename(self, outputs_dir: Path) -> None:
        """Same `{_index:03}` referenced twice (as dir AND filename component) — both seeded equally.

        ``find_padded_unresolved_required`` picks the first ParsedVariable matching the
        missing name; ``GetPathForMacroRequest.resolve`` then renders BOTH occurrences with
        the same value. Pre-create a v001 sibling so the scan must gap-fill / extend.

        Currently xfail — see issue link in the marker. Promote to expected-pass when
        #4915 lands.
        """
        # Pre-existing v001 directory + v001 file inside.
        (outputs_dir / "v001").mkdir()
        (outputs_dir / "v001" / "render_v001.png").write_bytes(b"existing")

        macro_path = MacroPath(ParsedMacro("{outputs}/v{_index:03}/render_v{_index:03}.png"), {})

        self._save(macro_path, b"new")

        # Same index value applied to both directory and filename → v002/render_v002.png.
        assert (outputs_dir / "v002" / "render_v002.png").exists()
        assert (outputs_dir / "v002" / "render_v002.png").read_bytes() == b"new"


class TestOptionalPaddedIndexCollision:
    """Regression tests for #4544 / #4092: `{_index?:03}` padding preserved on collision.

    Optional padded slots (`{x?:NN}`) were rendering as `_1`, `_2`, … on collision
    because the convert-on-collision branch synthesized `{stem}_{_index}` from the
    resolved string — losing the format spec. The fix walks the user's ORIGINAL
    macro's padded slot (any padding, required OR optional) so the format spec is
    preserved across the entire sequence.

    Tests cover the required `{x:03}` and optional `{x?:03}` shapes side-by-side so
    regressions in either direction are caught.
    """

    @pytest.fixture
    def temp_dir(self) -> Generator[Path, None, None]:
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir).resolve()

    @pytest.fixture(autouse=True)
    def setup_project(self, temp_dir: Path, engine: Engine) -> Generator[None, None, None]:
        # Same load-then-force ordering as TestCreateNewMacroIndexSeed: SetCurrentProject
        # remerges workspace_path from project config layers, so we set it AFTER.
        original_workspace = engine.config_manager.workspace_path
        project_yml = temp_dir / "project_template.yml"
        project_yml.write_text(DEFAULT_PROJECT_TEMPLATE.to_overlay_yaml(DEFAULT_PROJECT_TEMPLATE))
        load_result = engine.handle_request(LoadProjectTemplateRequest(project_path=project_yml))
        if isinstance(load_result, LoadProjectTemplateResultSuccess):
            engine.handle_request(SetCurrentProjectRequest(project_id=load_result.project_id))
        engine.config_manager.workspace_path = temp_dir
        yield
        engine.handle_request(SetCurrentProjectRequest(project_id=None))
        engine.config_manager.workspace_path = original_workspace

    @pytest.fixture
    def outputs_dir(self, temp_dir: Path, setup_project: None) -> Path:  # noqa: ARG002
        outputs = temp_dir / "outputs"
        outputs.mkdir(parents=True, exist_ok=True)
        return outputs

    @staticmethod
    def _save(macro_path: MacroPath, content: bytes) -> None:
        FileDestination(macro_path, existing_file_policy=ExistingFilePolicy.CREATE_NEW).write_bytes(content)

    # --- Required `{x:03}` shape ----------------------------------------------------

    def test_required_padded_first_save_writes_001(self, outputs_dir: Path) -> None:
        """Required `{_index:03}` first save: seed assigns 1, lands at v001."""
        macro_path = MacroPath(ParsedMacro("{outputs}/render_v{_index:03}.png"), {})
        self._save(macro_path, b"first")
        assert (outputs_dir / "render_v001.png").exists()

    def test_required_padded_collision_walks_to_002(self, outputs_dir: Path) -> None:
        """Required `{_index:03}` second save: walks to v002 with padding preserved."""
        (outputs_dir / "render_v001.png").write_bytes(b"existing")
        macro_path = MacroPath(ParsedMacro("{outputs}/render_v{_index:03}.png"), {})
        self._save(macro_path, b"second")
        assert (outputs_dir / "render_v002.png").exists()
        # Negative: the buggy convert-on-collision shape produced this name.
        assert not (outputs_dir / "render_v001_1.png").exists()

    # --- Optional `{x?:03}` shape (the #4544 / #4092 regression tests) --------------

    def test_optional_padded_first_save_writes_unindexed(self, outputs_dir: Path) -> None:
        """Optional `{_index?:03}` first save: index slot is OMITTED (no padding rendered).

        This is the optional-`?` contract: the slot disappears entirely when no value
        is supplied. The auto-index seed only fires for REQUIRED missing vars, so the
        first save resolves with `_index` simply not present in the output.
        """
        macro_path = MacroPath(ParsedMacro("{outputs}/file{_index?:03}.png"), {})
        self._save(macro_path, b"first")
        # No padded suffix on the first save — the optional slot vanishes.
        assert (outputs_dir / "file.png").exists()
        # Specifically, NO index-bearing variants exist.
        index_files = sorted(
            p.name for p in outputs_dir.iterdir() if p.name.startswith("file") and p.name != "file.png"
        )
        assert index_files == [], f"Unexpected index files: {index_files}"

    def test_optional_padded_collision_walks_to_001_padded(self, outputs_dir: Path) -> None:
        """Optional `{_index?:03}` SECOND save: walks to padded `_001`, NOT unpadded `_1`.

        This is the bug #4544 / #4092 regression test. Pre-fix behavior:
        `convert_str_path_to_macro_with_index("file.png")` synthesized
        `file_{_index}.png` (no format spec) → produced `file_1.png`. The fix walks
        the user's ORIGINAL macro's `{_index?:03}` slot, preserving the `:03` format.
        """
        # Pre-create the un-indexed base so the next save MUST walk to a padded index.
        (outputs_dir / "file.png").write_bytes(b"existing un-indexed")

        macro_path = MacroPath(ParsedMacro("{outputs}/file{_index?:03}.png"), {})
        self._save(macro_path, b"second")

        # Correct outcome with the fix: padded index from the original macro.
        assert (outputs_dir / "file001.png").exists()
        assert (outputs_dir / "file001.png").read_bytes() == b"second"
        # Buggy outcomes (#4544 / #4092): unpadded suffix injection.
        assert not (outputs_dir / "file_1.png").exists()
        assert not (outputs_dir / "file_001.png").exists()  # different separator shape

    def test_optional_padded_third_save_walks_to_002(self, outputs_dir: Path) -> None:
        """Optional `{_index?:03}` THIRD save: continues padded — 002, not _1 or _2."""
        (outputs_dir / "file.png").write_bytes(b"existing un-indexed")
        (outputs_dir / "file001.png").write_bytes(b"existing v001")

        macro_path = MacroPath(ParsedMacro("{outputs}/file{_index?:03}.png"), {})
        self._save(macro_path, b"third")

        assert (outputs_dir / "file002.png").exists()
        assert (outputs_dir / "file002.png").read_bytes() == b"third"
        assert not (outputs_dir / "file_1.png").exists()
        assert not (outputs_dir / "file_2.png").exists()

    # Note: the separator-then-padding stack `{_index?:_:03}` is mentioned in the
    # macros.md docs but currently fails in the macro parser (NumericPaddingFormat
    # tries to apply `:03` to the separator-prepended string `1_` and errors). That's
    # a parser-level bug, not the collision-walk bug this PR fixes — out of scope here.

    # --- Bound padded slot (the #4956 case) -----------------------------------------

    def test_bound_padded_slot_walks_forward_from_current_value(self, outputs_dir: Path) -> None:
        """A CREATE_NEW write with `_index` pre-bound to N advances to N+1 on collision.

        Regression coverage for #4956: when a caller has reverse-matched an existing
        versioned file (e.g. via ``ParsedMacro.extract_variables``) and passes the
        resulting variables — including the bound index — to the destination, the
        collision-walk must step the padded slot forward from its bound value. Under
        the old gate that required the slot to be UNBOUND to walk it, this test would
        produce ``file_v008_1.png`` (suffix-synthesized) instead of ``file_v008.py``.
        """
        # Pre-create v007 (the matched file) so the first write attempt collides.
        (outputs_dir / "file_v007.png").write_bytes(b"existing v007")

        # Pass `_index=7` in the variables dict (simulating a reverse-match result).
        # The macro resolves to file_v007.png, which exists → collision-walk runs.
        # The walk must start at 8 (bound_value + 1), NOT at 1 (unbound default).
        macro_path = MacroPath(ParsedMacro("{outputs}/file_v{_index:03}.png"), {"_index": 7})
        self._save(macro_path, b"next version")

        assert (outputs_dir / "file_v008.png").exists()
        assert (outputs_dir / "file_v008.png").read_bytes() == b"next version"
        # Negative: the buggy suffix-synthesis fallback would produce these.
        assert not (outputs_dir / "file_v007_1.png").exists()
        assert not (outputs_dir / "file_v001.png").exists()

    def test_bound_optional_sequence_slot_walks_forward_from_current_value(self, outputs_dir: Path) -> None:
        """A CREATE_NEW write with an OPTIONAL sequence slot pre-bound to N advances to N+1.

        The companion to ``test_bound_padded_slot_walks_forward_from_current_value``
        for the template shape ``create_versioned_workflow`` actually uses:
        ``{###?:^_v}`` — an *optional* sequence slot with a leading separator.
        Byte-for-byte the two forms render the same when the slot is bound
        (``_v007`` either way), but the walk logic in
        ``on_write_file_request`` branches on
        ``padded_index_var.info.is_required`` — the required branch was
        tested; the optional branch's bound-slot path is what
        ``create_versioned_workflow`` walks in production.
        """
        # Pre-create v007 so the first write attempt collides.
        (outputs_dir / "file_v007.png").write_bytes(b"existing v007")

        # Optional sequence-slot form + leading `_v` prefix — the same shape used
        # by `CREATE_VERSIONED_WORKFLOW` in the default project template.
        macro_path = MacroPath(ParsedMacro("{outputs}/file{###?:^_v}.png"), {"_index": 7})
        self._save(macro_path, b"next version")

        assert (outputs_dir / "file_v008.png").exists()
        assert (outputs_dir / "file_v008.png").read_bytes() == b"next version"
        # Negative: walk restarting from 1 (unbound-optional default) would leave v001.
        assert not (outputs_dir / "file_v001.png").exists()
        # Negative: suffix-synthesis fallback shape.
        assert not (outputs_dir / "file_v007_1.png").exists()


class TestCreateNewMacroIndexSeedDefensiveFallthrough:
    """Defensive paths around the auto-index seed and the collision-walk loop.

    Covers the heuristic refusing ambiguous macros, race-loss correctness (the walk
    increments the user's ORIGINAL macro's padded slot — never suffix-injects ``_1``
    on the resolved string), and budget exhaustion when the candidate space is full.
    """

    @pytest.fixture
    def temp_dir(self) -> Generator[Path, None, None]:
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir).resolve()

    @pytest.fixture(autouse=True)
    def setup_project(self, temp_dir: Path, engine: Engine) -> Generator[None, None, None]:
        # Same ordering as TestCreateNewMacroIndexSeed.setup_project — load + activate
        # FIRST, then force workspace_path. SetCurrentProjectRequest re-derives the
        # workspace from project config layers and would otherwise clobber temp_dir.
        original_workspace = engine.config_manager.workspace_path
        project_yml = temp_dir / "project_template.yml"
        project_yml.write_text(DEFAULT_PROJECT_TEMPLATE.to_overlay_yaml(DEFAULT_PROJECT_TEMPLATE))
        load_result = engine.handle_request(LoadProjectTemplateRequest(project_path=project_yml))
        if isinstance(load_result, LoadProjectTemplateResultSuccess):
            engine.handle_request(SetCurrentProjectRequest(project_id=load_result.project_id))
        engine.config_manager.workspace_path = temp_dir
        yield
        engine.handle_request(SetCurrentProjectRequest(project_id=None))
        engine.config_manager.workspace_path = original_workspace

    @pytest.fixture
    def outputs_dir(self, temp_dir: Path, setup_project: None) -> Path:  # noqa: ARG002
        # Pre-create AFTER setup_project so the {outputs} directory matches the
        # workspace_path that resolver will see during the test.
        outputs = temp_dir / "outputs"
        outputs.mkdir(parents=True, exist_ok=True)
        return outputs

    def test_two_distinct_padded_required_vars_fail_loudly(self, temp_dir: Path) -> None:
        """Macro with TWO distinct padded unresolved required vars must fail, not auto-pick.

        ``find_padded_unresolved_required`` only fires for a SINGLE missing required
        variable. With two (``{a:03}`` and ``{b:03}``), the heuristic refuses to guess —
        the user sees ``MISSING_REQUIRED_VARIABLES`` naming both, no silent allocation.
        """
        outputs = temp_dir / "outputs"
        outputs.mkdir(parents=True, exist_ok=True)

        macro_path = MacroPath(ParsedMacro("{outputs}/{a:03}_{b:03}.png"), {})

        with pytest.raises(FileWriteError) as excinfo:
            FileDestination(macro_path, existing_file_policy=ExistingFilePolicy.CREATE_NEW).write_bytes(
                b"should not write"
            )

        assert excinfo.value.failure_reason == FileIOFailureReason.MISSING_MACRO_VARIABLES
        assert not any(outputs.iterdir())

    # ---------------------------------------------------------------------
    # Race-loss correctness — collision-walk against the ORIGINAL macro
    # ---------------------------------------------------------------------
    # The "assign 1, walk on collision" model means race-loss is handled inside
    # OSManager's CREATE_NEW collision-fallback: when the seeded write at v001 fails
    # (because a racer wrote that slot, or because a previous save in the same series
    # used it), the candidate loop increments the user's ORIGINAL macro's padded slot
    # forward (v002, v003, …) and re-resolves through the project resolver each
    # iteration — never synthesizing a `_1` suffix on the resolved string.
    #
    # The natural CREATE_NEW save path produces these outcomes; no helper-level mocking
    # required.

    def test_race_loss_picks_next_index_not_suffix(self, outputs_dir: Path) -> None:
        """A pre-existing v003 must steer the next save to v004, not v003_1."""
        # Pre-create v003 to simulate a racer's win (or a prior save in this series).
        (outputs_dir / "render_v003.png").write_bytes(b"existing race winner")

        macro_path = MacroPath(ParsedMacro("{outputs}/render_v{_index:03}.png"), {})

        # The seed assigns 1 → resolves to v001 → write succeeds (no v001 yet).
        # To exercise the collision-walk we need to land on a slot that already exists.
        # Pre-creating v001 forces the seed-then-fail path → walk increments to v002,
        # which is also free, so v002 lands. Pre-creating up to v003 leaves v004 as the
        # first free slot → that's what should land.
        (outputs_dir / "render_v001.png").write_bytes(b"earlier save")
        (outputs_dir / "render_v002.png").write_bytes(b"earlier save")

        FileDestination(macro_path, existing_file_policy=ExistingFilePolicy.CREATE_NEW).write_bytes(
            b"new save lands at v004"
        )

        assert (outputs_dir / "render_v004.png").exists()
        assert (outputs_dir / "render_v004.png").read_bytes() == b"new save lands at v004"
        # Wrong outcome from the previous suffix-injection bug.
        assert not (outputs_dir / "render_v003_1.png").exists()
        # The pre-existing v003 is untouched.
        assert (outputs_dir / "render_v003.png").read_bytes() == b"existing race winner"

    def test_persistent_contention_exhausts_budget(self, outputs_dir: Path) -> None:
        """If every candidate up to MAX_INDEXED_CANDIDATES is taken, raise FileWriteError.

        Defensive contract: rather than busy-loop forever, the candidate loop gives up
        and the caller sees a real error.
        """
        from griptape_nodes.retained_mode.managers.filesystem.file_writing import MAX_INDEXED_CANDIDATES

        # Pre-create v001..vMAX so every candidate the walk tries is taken. The walk
        # starts at 2 (the seed already tried 1 and saw it exist), so we need
        # MAX_INDEXED_CANDIDATES + 1 files to fully exhaust.
        for i in range(1, MAX_INDEXED_CANDIDATES + 2):
            (outputs_dir / f"render_v{i:03}.png").write_bytes(b"taken")

        macro_path = MacroPath(ParsedMacro("{outputs}/render_v{_index:03}.png"), {})

        with pytest.raises(FileWriteError) as excinfo:
            FileDestination(macro_path, existing_file_policy=ExistingFilePolicy.CREATE_NEW).write_bytes(
                b"should not land"
            )

        # Diagnostic: error message describes the exhaustion so an oncall can locate it.
        # OSManager's existing collision-loop exhaustion message names the candidate count.
        details = str(excinfo.value.result_details).lower()
        assert "could not find available filename" in details or "exhausted" in details
        # No new files were created — the pre-populated set is exactly what's there.
        survivors = sorted(p.name for p in outputs_dir.iterdir())
        expected = sorted(f"render_v{i:03}.png" for i in range(1, MAX_INDEXED_CANDIDATES + 2))
        assert survivors == expected, f"Unexpected files: {set(survivors) - set(expected)}"


@pytest.mark.skipif(not sys.platform.startswith("win"), reason="Windows-specific path stressors")
class TestCreateNewMacroIndexSeedWindowsPaths:
    """Tier 2 stress tests: Windows-specific path shapes (long paths, native separators).

    These run only on Windows CI — the long-path and mixed-separator failure modes are
    Windows-only by definition. The first test guards #4908 (workspace anchor); the
    second guards the regression that broke the prior Windows CI run (mixed separators
    in the macro template / glob round-trip).
    """

    @pytest.fixture
    def temp_dir(self) -> Generator[Path, None, None]:
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir).resolve()

    @pytest.fixture(autouse=True)
    def setup_project(self, temp_dir: Path, engine: Engine) -> Generator[None, None, None]:
        # Same ordering as TestCreateNewMacroIndexSeed.setup_project — load + activate
        # FIRST, then force workspace_path so SetCurrentProject's project-config remerge
        # doesn't clobber temp_dir.
        original_workspace = engine.config_manager.workspace_path
        project_yml = temp_dir / "project_template.yml"
        project_yml.write_text(DEFAULT_PROJECT_TEMPLATE.to_overlay_yaml(DEFAULT_PROJECT_TEMPLATE))
        load_result = engine.handle_request(LoadProjectTemplateRequest(project_path=project_yml))
        if isinstance(load_result, LoadProjectTemplateResultSuccess):
            engine.handle_request(SetCurrentProjectRequest(project_id=load_result.project_id))
        engine.config_manager.workspace_path = temp_dir
        yield
        engine.handle_request(SetCurrentProjectRequest(project_id=None))
        engine.config_manager.workspace_path = original_workspace

    def test_long_windows_path_gap_fill(self, temp_dir: Path) -> None:
        r"""Workspace + nested dirs + filename combine to >260 chars; gap-fill must still work.

        ``_apply_windows_long_path_prefix`` (``\\?\``) is added by ``canonicalize_for_io``
        only at the OS-level write boundary. The scan in ``scan_for_next_available_index``
        uses ``Path.glob()`` directly. If pathlib can't enumerate long-path entries on this
        runner, the scan returns 1 and the test fails — surfacing a real bug to fix or
        track.
        """
        # Build a deep enough subtree to push past WINDOWS_MAX_PATH: each level adds ~20
        # chars, workspace tempdir is already ~50 chars, so 12 levels of 20 chars plus
        # the filename should comfortably exceed 260.
        deep_segment = "a" * 20
        deep_outputs = temp_dir / "outputs"
        for _ in range(12):
            deep_outputs = deep_outputs / deep_segment
        deep_outputs.mkdir(parents=True, exist_ok=True)
        # Sanity: confirm we actually crossed the threshold for this test environment.
        assert len(str(deep_outputs / "render_v001.png")) > WINDOWS_MAX_PATH, (
            "Test setup didn't produce a long-enough path"
        )

        # Pre-populate v001 and v003 — gap-fill should pick v002.
        (deep_outputs / "render_v001.png").write_bytes(b"existing")
        (deep_outputs / "render_v003.png").write_bytes(b"existing")

        # Match the deep template — repeat the segment 12 times under {outputs}.
        sub = "/".join([deep_segment] * 12)
        macro_path = MacroPath(ParsedMacro(f"{{outputs}}/{sub}/render_v{{_index:03}}.png"), {})

        FileDestination(macro_path, existing_file_policy=ExistingFilePolicy.CREATE_NEW).write_bytes(b"new")

        assert (deep_outputs / "render_v002.png").exists()
        assert (deep_outputs / "render_v002.png").read_bytes() == b"new"

    def test_mixed_separator_round_trip_windows(self, temp_dir: Path) -> None:
        """Backslash-laden glob results round-trip through extract_variables against a POSIX template.

        On Windows: ``Path.glob()`` returns absolute ``WindowsPath`` objects whose ``str()``
        uses backslashes. The macro template uses forward slashes. Without a clean
        round-trip in ``_extract_index_from_filename``, indices won't extract and the scan
        returns 1 every call — the same failure mode that broke the prior Windows CI run.
        """
        outputs_dir = temp_dir / "outputs"
        outputs_dir.mkdir(parents=True, exist_ok=True)
        (outputs_dir / "render_v001.png").write_bytes(b"existing")
        (outputs_dir / "render_v002.png").write_bytes(b"existing")

        # POSIX-style template; production macros always use `/`.
        macro_path = MacroPath(ParsedMacro("{outputs}/render_v{_index:03}.png"), {})

        FileDestination(macro_path, existing_file_policy=ExistingFilePolicy.CREATE_NEW).write_bytes(b"new")

        # Must extend to v003 — if the round-trip fails, the scan returns 1 and the
        # convert-on-collision branch produces `render_v001_1.png` instead.
        assert (outputs_dir / "render_v003.png").exists()
        assert (outputs_dir / "render_v003.png").read_bytes() == b"new"
        # Negative assertion: the convert-on-collision unpadded fallback must NOT have fired.
        assert not (outputs_dir / "render_v001_1.png").exists()


class TestWriteTempFileRequest:
    """``WriteTempFileRequest`` stages bytes at the project's SAVE_TEMP_FILE macro path.

    Distinct from ``WriteFileRequest``: caller does not pick the destination,
    the situation's macro does. Used by artifact providers that need bytes
    on disk for one-shot inspection (e.g. ffprobe for codec extraction).
    """

    @pytest.fixture
    def temp_dir(self) -> Generator[Path, None, None]:
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir).resolve()

    @pytest.fixture(autouse=True)
    def setup_workspace(self, temp_dir: Path, engine: Engine) -> Generator[None, None, None]:
        """Load the default project template so SAVE_TEMP_FILE resolves."""
        config_manager = engine.config_manager
        original_workspace = config_manager.workspace_path
        config_manager.set_config_value("workspace_directory", str(temp_dir))

        project_yml = temp_dir / "project_template.yml"
        project_yml.write_text(DEFAULT_PROJECT_TEMPLATE.to_overlay_yaml(DEFAULT_PROJECT_TEMPLATE))
        load_result = engine.handle_request(LoadProjectTemplateRequest(project_path=project_yml))
        if isinstance(load_result, LoadProjectTemplateResultSuccess):
            engine.handle_request(SetCurrentProjectRequest(project_id=load_result.project_id))

        yield

        engine.handle_request(SetCurrentProjectRequest(project_id=None))
        config_manager.set_config_value("workspace_directory", str(original_workspace))

    def test_stages_bytes_at_project_temp_path(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.os_events import (
            WriteTempFileRequest,
            WriteTempFileResultSuccess,
        )

        os_manager = engine.os_manager
        payload = b"probe target bytes"

        result = _write_temp_in_open_workflow(
            os_manager,
            WriteTempFileRequest(
                content=payload,
                variables={"file_name_base": "probe", "file_extension": "mp4"},
            ),
        )

        assert isinstance(result, WriteTempFileResultSuccess)
        staged = Path(result.staged_path)
        # File must exist and carry the caller's bytes verbatim.
        assert staged.exists()
        assert staged.read_bytes() == payload
        assert result.bytes_written == len(payload)
        # Suffix must reflect ``file_extension`` so ffprobe & tools recognize
        # the type from the filename.
        assert staged.suffix == ".mp4"
        assert "probe" in staged.stem

    def test_caller_controls_uniqueness_via_variables(self, engine: Engine) -> None:
        """The handler does not inject uuids -- callers who want uniqueness supply their own.

        SAVE_TEMP_FILE's on-collision policy is OVERWRITE, so two callers passing
        the same ``file_name_base`` land at the same path and the second wins.
        Callers who need collision safety (e.g. the codec vet racing across
        multiple provider instances) must include a uuid in ``file_name_base``.
        """
        from griptape_nodes.retained_mode.events.os_events import (
            WriteTempFileRequest,
            WriteTempFileResultSuccess,
        )

        os_manager = engine.os_manager

        result_a = _write_temp_in_open_workflow(
            os_manager,
            WriteTempFileRequest(content=b"a", variables={"file_name_base": "unique-a", "file_extension": "mp4"}),
        )
        result_b = _write_temp_in_open_workflow(
            os_manager,
            WriteTempFileRequest(content=b"b", variables={"file_name_base": "unique-b", "file_extension": "mp4"}),
        )

        assert isinstance(result_a, WriteTempFileResultSuccess)
        assert isinstance(result_b, WriteTempFileResultSuccess)
        assert result_a.staged_path != result_b.staged_path
        assert Path(result_a.staged_path).read_bytes() == b"a"
        assert Path(result_b.staged_path).read_bytes() == b"b"

    def test_lands_under_project_temp_directory(self, engine: Engine, temp_dir: Path) -> None:
        """The staged path is under the project's ``{temp}`` directory, not the OS temp dir.

        Confirms we're using the SAVE_TEMP_FILE situation's project-scoped
        macro rather than a system-wide tempfile, which is the whole point of
        the request type (avoid exhausting a small OS temp partition when
        staging multi-GB video bytes).
        """
        from griptape_nodes.retained_mode.events.os_events import (
            WriteTempFileRequest,
            WriteTempFileResultSuccess,
        )

        os_manager = engine.os_manager

        result = _write_temp_in_open_workflow(
            os_manager,
            WriteTempFileRequest(content=b"payload", variables={"file_name_base": "probe", "file_extension": "mp4"}),
        )

        assert isinstance(result, WriteTempFileResultSuccess)
        staged = Path(result.staged_path).resolve()
        # Staged path must live under the workspace root, not /tmp or the
        # system temp dir. Using ``resolve()`` on both sides handles symlink
        # differences (e.g. macOS ``/var`` vs ``/private/var``).
        assert temp_dir.resolve() in staged.parents

    def test_returns_failure_when_variables_do_not_resolve_macro(self, engine: Engine) -> None:
        """Caller omitting a required macro variable surfaces as a Failure.

        The SAVE_TEMP_FILE macro references ``{file_name_base}`` and
        ``{file_extension}``. Passing an empty ``variables`` dict leaves those
        slots unresolved; the handler surfaces the ``GetPathForMacroRequest``
        failure verbatim as ``INVALID_PATH``.
        """
        from griptape_nodes.retained_mode.events.os_events import (
            FileIOFailureReason,
            WriteTempFileRequest,
            WriteTempFileResultFailure,
        )

        os_manager = engine.os_manager
        result = _write_temp_in_open_workflow(os_manager, WriteTempFileRequest(content=b"payload", variables={}))

        assert isinstance(result, WriteTempFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.INVALID_PATH

    def test_returns_failure_when_situation_registry_missing_save_temp_file(
        self, engine: Engine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """SAVE_TEMP_FILE absent from the situation registry -> Failure result.

        SAVE_TEMP_FILE ships in DEFAULT_PROJECT_TEMPLATE so this failure
        branch is unreachable in normal operation. Test it by monkeypatching
        the GetSituationRequest handler to return Failure, simulating a
        project template that removed the situation.
        """
        from griptape_nodes.retained_mode.events.os_events import (
            FileIOFailureReason,
            WriteTempFileRequest,
            WriteTempFileResultFailure,
        )
        from griptape_nodes.retained_mode.events.project_events import (
            GetSituationRequest,
            GetSituationResultFailure,
        )

        def situation_missing_handler(request: GetSituationRequest) -> GetSituationResultFailure:  # noqa: ARG001
            return GetSituationResultFailure(result_details="situation missing (test)")

        event_manager = engine.event_manager
        registry = event_manager._request_type_to_manager
        monkeypatch.setitem(registry, GetSituationRequest, situation_missing_handler)

        os_manager = engine.os_manager
        result = _write_temp_in_open_workflow(
            os_manager,
            WriteTempFileRequest(content=b"payload", variables={"file_name_base": "probe", "file_extension": "mp4"}),
        )

        assert isinstance(result, WriteTempFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.INVALID_PATH
        assert "save_temp_file" in str(result.result_details).lower()


class TestFailedWriteLeavesNoLitter:
    """A write that fails AFTER the file is created must not leave the file behind.

    portalocker opens the file before acquiring the lock, so under ``mode="x"`` the file
    exists by the time a lock failure or a write/fsync error is raised. Left in place,
    that debris is indistinguishable from a real output: the CREATE_NEW collision loop
    treats a lock failure as "try the next candidate," so one zero-byte file accumulates
    per index until all MAX_INDEXED_CANDIDATES slots are taken and every later save fails
    with "could not find available filename" (griptape-ai/internal#178).

    These tests drive portalocker directly rather than gating on Windows: the open-then-lock
    ordering is portalocker's, so the bug reproduces on any platform once the lock fails.
    Windows is merely where it fires in practice, because POSIX ``fcntl`` locks are advisory
    while Windows AV/indexers transiently lock freshly created files.
    """

    @pytest.fixture
    def temp_dir(self) -> Generator[Path, None, None]:
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir).resolve()

    @pytest.fixture(autouse=True)
    def setup_project(self, temp_dir: Path, engine: Engine) -> Generator[None, None, None]:
        # Mirrors TestPaddedIndexMacroSaves: load + activate the project first, then pin
        # workspace_path, since activation re-derives it.
        original_workspace = engine.config_manager.workspace_path

        project_yml = temp_dir / "project_template.yml"
        project_yml.write_text(DEFAULT_PROJECT_TEMPLATE.to_overlay_yaml(DEFAULT_PROJECT_TEMPLATE))
        load_result = engine.handle_request(LoadProjectTemplateRequest(project_path=project_yml))
        if isinstance(load_result, LoadProjectTemplateResultSuccess):
            engine.handle_request(SetCurrentProjectRequest(project_id=load_result.project_id))

        engine.config_manager.workspace_path = temp_dir

        yield

        engine.handle_request(SetCurrentProjectRequest(project_id=None))
        engine.config_manager.workspace_path = original_workspace

    @pytest.fixture
    def outputs_dir(self, temp_dir: Path, setup_project: None) -> Path:  # noqa: ARG002
        outputs = temp_dir / "outputs"
        outputs.mkdir(parents=True, exist_ok=True)
        return outputs

    @staticmethod
    def _fail_lock_times(monkeypatch: pytest.MonkeyPatch, count: int | None) -> None:
        """Make the portalocker LOCK step fail, leaving the already-opened file behind.

        ``count=None`` fails every attempt; an int fails the first ``count`` attempts and
        then delegates to the real implementation.
        """
        real_get_lock = portalocker.utils.Lock._get_lock
        attempts = {"n": 0}

        def flaky_get_lock(self: portalocker.utils.Lock, fh: IO) -> IO:
            attempts["n"] += 1
            if count is None or attempts["n"] <= count:
                msg = "simulated transient lock failure"
                raise portalocker.exceptions.LockException(msg)
            return real_get_lock(self, fh)

        monkeypatch.setattr(portalocker.utils.Lock, "_get_lock", flaky_get_lock)

    def test_transient_lock_failures_leave_no_litter(self, outputs_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Candidates abandoned to a lock failure are cleaned up, so the save still lands."""
        self._fail_lock_times(monkeypatch, count=3)

        FileDestination(
            MacroPath(ParsedMacro("{outputs}/render_v{_index:03}.png"), {}),
            existing_file_policy=ExistingFilePolicy.CREATE_NEW,
        ).write_bytes(b"payload")

        # The 3 locked candidates left nothing behind; only the successful write remains.
        written = sorted(p.name for p in outputs_dir.iterdir() if p.suffix == ".png")
        assert written == ["render_v004.png"]
        assert (outputs_dir / "render_v004.png").read_bytes() == b"payload"

    def test_exhausting_every_candidate_leaves_directory_empty(
        self, outputs_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The failure path itself must not litter, or it poisons all later runs.

        Without cleanup this leaves one zero-byte file per index, and because a zero-byte
        file is indistinguishable from a real output, every subsequent save fails
        immediately on FileExistsError for all candidates.
        """
        monkeypatch.setattr("griptape_nodes.retained_mode.managers.filesystem.file_writing.MAX_INDEXED_CANDIDATES", 5)
        self._fail_lock_times(monkeypatch, count=None)

        with pytest.raises(FileWriteError):
            FileDestination(
                MacroPath(ParsedMacro("{outputs}/render_v{_index:03}.png"), {}),
                existing_file_policy=ExistingFilePolicy.CREATE_NEW,
            ).write_bytes(b"should not land")

        assert list(outputs_dir.iterdir()) == []

    def test_fail_policy_lock_failure_leaves_no_file(
        self, outputs_dir: Path, monkeypatch: pytest.MonkeyPatch, engine: Engine
    ) -> None:
        """The FAIL policy also writes with mode="x", so it leaked debris too."""
        self._fail_lock_times(monkeypatch, count=None)
        target = outputs_dir / "single.png"

        result = engine.os_manager.engine.handle_request(
            WriteFileRequest(
                file_path=str(target),
                content=b"payload",
                existing_file_policy=ExistingFilePolicy.FAIL,
            )
        )

        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.FILE_LOCKED
        assert not target.exists()

    def test_write_error_leaves_no_partial_file(
        self, outputs_dir: Path, monkeypatch: pytest.MonkeyPatch, engine: Engine
    ) -> None:
        """A mid-write failure is worse than zero-byte: the debris has a plausible size."""

        def exploding_fsync(fd: int) -> None:  # noqa: ARG001
            msg = "simulated disk full"
            raise OSError(msg)

        monkeypatch.setattr("griptape_nodes.retained_mode.managers.filesystem.file_writing.os.fsync", exploding_fsync)
        target = outputs_dir / "partial.png"

        result = engine.os_manager.engine.handle_request(
            WriteFileRequest(
                file_path=str(target),
                content=b"A" * 4096,
                existing_file_policy=ExistingFilePolicy.FAIL,
            )
        )

        assert isinstance(result, WriteFileResultFailure)
        assert not target.exists()

    def test_cleanup_cannot_be_armed_against_a_non_exclusive_open(
        self, outputs_dir: Path, monkeypatch: pytest.MonkeyPatch, engine: Engine
    ) -> None:
        """The exclusive-create flag is derived from ``mode``, so the two cannot disagree.

        The whole safety proof is that ``O_EXCL`` makes a pre-existing file raise
        FileExistsError before the cleanup is reachable. If a caller could pass ``mode="x"``
        (cleanup on) alongside a non-exclusive open, a lock failure would delete a file it
        never created.
        """
        target = outputs_dir / "precious.png"
        target.write_bytes(b"REAL USER DATA")
        self._fail_lock_times(monkeypatch, count=None)

        # Even with every lock attempt rigged to fail, mode="x" over an existing file
        # raises from open() first, so the cleanup is never reachable.
        with pytest.raises(FileExistsError):
            engine.os_manager.writer._write_locked_discarding_debris(str(target), b"replacement", "utf-8", mode="x")

        assert target.read_bytes() == b"REAL USER DATA"

    def test_overwrite_never_deletes_pre_existing_file(
        self, outputs_dir: Path, monkeypatch: pytest.MonkeyPatch, engine: Engine
    ) -> None:
        """A failed overwrite must leave the pre-existing file intact, with no temp debris.

        The overwrite path writes a sibling temp file and renames it into place, so a
        write that dies mid-flight (rigged here via fsync) never touches the
        destination. This is the guarantee that keeps a full disk or a crash from
        destroying real user data the way an in-place truncate would.
        """
        target = outputs_dir / "precious.png"
        target.write_bytes(b"REAL USER DATA")

        def failing_fsync(_fd: int) -> None:
            msg = "fsync failed"
            raise OSError(msg)

        monkeypatch.setattr("griptape_nodes.utils.file_utils.os.fsync", failing_fsync)

        result = engine.os_manager.engine.handle_request(
            WriteFileRequest(
                file_path=str(target),
                content=b"replacement",
                existing_file_policy=ExistingFilePolicy.OVERWRITE,
            )
        )

        assert isinstance(result, WriteFileResultFailure)
        assert target.read_bytes() == b"REAL USER DATA"
        leftovers = [p for p in outputs_dir.iterdir() if p != target]
        assert leftovers == []


class TestMacroFailureMessageIsReadable:
    """Error messages must name the macro template, not dump the ParsedMacro repr."""

    def test_failure_details_show_template_not_dataclass_repr(self, engine: Engine) -> None:
        template = "{outputs}/{file_name_base}_v{###}.{file_extension}"

        result = engine.os_manager.engine.handle_request(
            WriteFileRequest(
                file_path=MacroPath(ParsedMacro(template), {}),
                content=b"payload",
                existing_file_policy=ExistingFilePolicy.CREATE_NEW,
            )
        )

        assert isinstance(result, WriteFileResultFailure)
        details = str(result.result_details)
        assert template in details
        assert "ParsedMacro(" not in details
        assert "ParsedVariable(" not in details
