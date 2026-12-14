from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, TypedDict

import httpx2

from griptape_nodes.retained_mode.events.os_events import ExistingFilePolicy

if TYPE_CHECKING:
    from pathlib import Path

    from griptape_nodes.retained_mode.events.project_events import MacroPath
    from griptape_nodes.retained_mode.file_metadata.sidecar_metadata import SidecarContent
    from griptape_nodes.retained_mode.managers.config_manager import ConfigManager
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime


class CreateSignedUploadUrlResponse(TypedDict):
    """Response type for create_signed_upload_url method."""

    url: str
    file_path: str
    headers: dict
    method: str


class BaseStorageDriver(ABC):
    """Base class for storage drivers.

    All path arguments accepted by this driver's methods must be workspace-relative
    (e.g., ``outputs/image.png``), not absolute paths. Callers are responsible for
    converting absolute paths to workspace-relative before calling driver methods.
    """

    def __init__(self, config_manager: ConfigManager) -> None:
        """Initialize the storage driver.

        Args:
            config_manager: Reports the current workspace directory.
        """
        self._config_manager = config_manager

    @property
    def workspace_directory(self) -> Path:
        """Get the workspace directory in force right now.

        Returns the workspace path fresh on each access to handle dynamic workspace
        changes (e.g., project switches, workspace_dir overrides).
        """
        return self._config_manager.workspace_path

    @abstractmethod
    def create_signed_upload_url(
        self,
        path: Path,
        existing_file_policy: ExistingFilePolicy,
        *,
        file_metadata: SidecarContent | None = None,
        macro_path: MacroPath | None,
        workflow: WorkflowRuntime | None,
    ) -> CreateSignedUploadUrlResponse:
        """Create a signed upload URL for the given path.

        Args:
            path: Workspace-relative path of the file (e.g., ``outputs/image.png``).
            existing_file_policy: How to handle existing files. Required so a caller that resolves
                a collision policy cannot silently drop it and fall back to overwriting.
            file_metadata: Optional caller-provided context for sidecar metadata generation.
            macro_path: The situation macro `path` was resolved from, index slot unbound. Drivers
                that claim the target through `WriteFileRequest` pass it as the write's
                `file_path` so a CREATE_NEW collision walks the macro's padded index
                (`foo_001.png`) instead of synthesizing `foo_1.png`. Ignored by drivers that
                cannot resolve macros.
            workflow: The workflow `macro_path` resolves for. Callers on a plain thread or in a
                thread pool carry no ambient workflow binding, so macro-claiming drivers dispatch
                the write through this handle. Ignored by drivers that cannot resolve macros.

        Returns:
            CreateSignedUploadUrlResponse: A dictionary containing the signed URL, headers, and operation type.
        """
        ...

    @abstractmethod
    def create_signed_download_url(self, path: Path) -> str:
        """Create a signed download URL for the given path.

        Args:
            path: Workspace-relative path of the file (e.g., ``outputs/image.png``).

        Returns:
            str: The signed URL for downloading the file.
        """
        ...

    @abstractmethod
    def delete_file(self, path: Path) -> None:
        """Delete a file from storage.

        Deleting a path that is already absent is a successful no-op: the requested end
        state already holds, so implementations must return normally rather than raising.
        Real failures (permission denied, server errors, timeouts) still raise.

        Args:
            path: Workspace-relative path of the file (e.g., ``outputs/image.png``).
        """
        ...

    @abstractmethod
    def list_files(self) -> list[str]:
        """List all files in storage.

        Returns:
            A list of file names in storage.
        """
        ...

    @abstractmethod
    def get_asset_url(self, path: Path) -> str:
        """Get the permanent unsigned URL for an asset.

        Args:
            path: Workspace-relative path of the file (e.g., ``outputs/image.png``).

        Returns:
            Permanent URL for accessing the asset
        """
        ...

    @abstractmethod
    def save_file(  # noqa: PLR0913
        self,
        path: Path,
        file_content: bytes,
        existing_file_policy: ExistingFilePolicy,
        *,
        skip_metadata_injection: bool = False,
        file_metadata: SidecarContent | None = None,
        macro_path: MacroPath | None,
        workflow: WorkflowRuntime | None,
    ) -> str:
        """Save a file to storage.

        Args:
            path: Workspace-relative path of the file (e.g., ``outputs/image.png``).
            file_content: The file content as bytes.
            existing_file_policy: How to handle existing files. Required so a caller that
                resolves a collision policy cannot silently drop it and fall back to overwriting.
            skip_metadata_injection: If True, skip automatic workflow metadata injection.
            file_metadata: Optional caller-provided context for sidecar metadata generation.
                           Passed through to WriteFileRequest; ignored by cloud storage drivers.
            macro_path: The situation macro `path` was resolved from, index slot unbound; see
                `create_signed_upload_url`. Ignored by drivers that cannot resolve macros.
            workflow: The workflow `macro_path` resolves for; see `create_signed_upload_url`.

        Returns:
            The absolute file path where the file was saved.

        Raises:
            FileExistsError: When existing_file_policy is FAIL and file already exists.
            RuntimeError: If file save fails.
        """
        ...

    def upload_file(
        self,
        path: Path,
        file_content: bytes,
        existing_file_policy: ExistingFilePolicy = ExistingFilePolicy.OVERWRITE,
        timeout: float | None = None,
    ) -> str:
        """Upload a file to storage.

        Args:
            path: Workspace-relative path of the file (e.g., ``outputs/image.png``).
            file_content: The file content as bytes.
            existing_file_policy: How to handle existing files. Defaults to OVERWRITE for backward compatibility.
            timeout: Optional timeout in seconds for upload request, None falls back to the httpx2 default.

        Returns:
            The URL where the file can be accessed.

        Raises:
            RuntimeError: If file upload fails.
        """
        try:
            # Get signed upload URL
            upload_response = self.create_signed_upload_url(path, existing_file_policy, macro_path=None, workflow=None)

            # Upload the file using the signed URL
            response = httpx2.request(
                upload_response["method"],
                upload_response["url"],
                content=file_content,
                headers=upload_response["headers"],
                timeout=timeout,
            )
            response.raise_for_status()

            # Return the download URL
            return self.create_signed_download_url(path)
        except httpx2.HTTPStatusError as e:
            msg = f"Failed to upload file {path}: {e}"
            raise RuntimeError(msg) from e
        except Exception as e:
            msg = f"Unexpected error uploading file {path}: {e}"
            raise RuntimeError(msg) from e

    def download_file(self, path: Path, timeout: float | None = None) -> bytes:
        """Download a file from storage.

        Args:
            path: Workspace-relative path of the file (e.g., ``outputs/image.png``).
            timeout: Optional timeout in seconds for download request, None falls back to the httpx2 default.

        Returns:
            The file content as bytes.

        Raises:
            RuntimeError: If file download fails.
        """
        try:
            # Get signed download URL
            download_url = self.create_signed_download_url(path)

            # Download the file
            response = httpx2.get(download_url, timeout=timeout)
            response.raise_for_status()
        except httpx2.HTTPStatusError as e:
            msg = f"Failed to download file {path}: {e}"
            raise RuntimeError(msg) from e
        except Exception as e:
            msg = f"Unexpected error downloading file {path}: {e}"
            raise RuntimeError(msg) from e
        else:
            return response.content
