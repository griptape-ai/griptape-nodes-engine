from __future__ import annotations

import logging
import time
from hashlib import blake2b
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import urljoin

import httpx2

from griptape_nodes.drivers.storage.base_storage_driver import BaseStorageDriver, CreateSignedUploadUrlResponse
from griptape_nodes.files.path_utils import canonicalize_to_posix, strip_windows_long_path_prefix
from griptape_nodes.retained_mode.events.os_events import ExistingFilePolicy, WriteFileRequest, WriteFileResultSuccess
from griptape_nodes.servers.static import STATIC_SERVER_HOST, STATIC_SERVER_PORT, STATIC_SERVER_URL
from griptape_nodes.utils import resolve_workspace_path

if TYPE_CHECKING:
    from griptape_nodes.retained_mode.events.base_events import ResultPayload
    from griptape_nodes.retained_mode.events.project_events import MacroPath
    from griptape_nodes.retained_mode.file_metadata.sidecar_metadata import SidecarContent
    from griptape_nodes.retained_mode.managers.config_manager import ConfigManager
    from griptape_nodes.retained_mode.managers.os_manager import OSManager
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

logger = logging.getLogger("griptape_nodes")


class FileFingerprint(NamedTuple):
    """The file identity local download URLs are versioned by.

    A new inode, size, or modification time gives the next minted URL a new ``?v=``. The preview
    watcher compares the same fingerprint to decide whether a change is worth reporting, so both
    stay in step when the identity changes.
    """

    inode: int
    size: int
    mtime_ns: int


def fingerprint_file(path: Path) -> FileFingerprint | None:
    """Read a file's fingerprint, or None when it can't be stat'ed (missing, unreachable mount)."""
    try:
        stat_result = path.stat()
    except OSError:
        return None
    return FileFingerprint(inode=stat_result.st_ino, size=stat_result.st_size, mtime_ns=stat_result.st_mtime_ns)


class LocalStorageDriver(BaseStorageDriver):
    """Stores files in the local workspace, served by the host's static file server."""

    def __init__(
        self,
        config_manager: ConfigManager,
        os_manager: OSManager,
        base_url: str | None = None,
    ) -> None:
        """Initialize the LocalStorageDriver.

        Args:
            config_manager: Reports the current workspace directory.
            os_manager: Performs the policy-aware writes this driver delegates to.
            base_url: The base URL for the static file server. If not provided, it will be constructed
        """
        super().__init__(config_manager)
        self._os_manager = os_manager

        if base_url is None:
            # Default to localhost - the storage driver creator can pass a proxy URL if needed
            self.base_url = f"http://{STATIC_SERVER_HOST}:{STATIC_SERVER_PORT}{STATIC_SERVER_URL}"
        else:
            self.base_url = base_url

    def create_signed_upload_url(
        self,
        path: Path,
        existing_file_policy: ExistingFilePolicy,
        *,
        file_metadata: SidecarContent | None = None,  # noqa: ARG002
        macro_path: MacroPath | None,
        workflow: WorkflowRuntime | None,
    ) -> CreateSignedUploadUrlResponse:
        # Always delegate the write for file path resolution and policy handling.
        # Creating an empty file before the upload url gives us a chance to claim ownership
        # of that particular file when creating the upload url. The file policy is not
        # checked when actually uploading the file, it will always overwrite.
        write_request = WriteFileRequest(
            file_path=self._write_target(path, macro_path),
            content=b"",  # Empty content for URL generation
            existing_file_policy=existing_file_policy,
            skip_metadata_injection=True,
        )
        result = self._dispatch_write(write_request, workflow)

        if not result.succeeded():
            # result_details already carries the artist-readable cause from the file writer.
            msg = str(result.result_details)
            raise FileExistsError(msg)

        # Use the resolved filename from OSManager
        # Type checker: result is WriteFileResultSuccess when succeeded() is True
        resolved_path = Path(result.final_file_path)  # type: ignore[attr-defined]

        # WriteFileRequest always returns an absolute path; convert back to workspace-relative
        # since the static server upload handler prepends the workspace directory itself.
        # Resolve both sides to ensure drive letters match on Windows (drive-relative vs absolute paths).
        resolved_path = resolved_path.resolve().relative_to(self.workspace_directory.resolve())

        static_url = urljoin(self.base_url, "/static-upload-urls")
        try:
            response = httpx2.post(static_url, json={"file_path": str(resolved_path)})
            response.raise_for_status()
        except httpx2.HTTPStatusError as e:
            msg = f"Failed to create upload URL for file {resolved_path}: {e}"
            raise RuntimeError(msg) from e

        response_data = response.json()
        url = response_data.get("url")
        if url is None:
            msg = f"Failed to get upload URL for file {resolved_path}: {response_data}"
            raise ValueError(msg)

        return {
            "url": url,
            "headers": response_data.get("headers", {}),
            "method": "PUT",
            "file_path": str(resolved_path),
        }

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
        """Save a file to local storage by writing directly to disk.

        Args:
            path: The path of the file to save.
            file_content: The file content as bytes.
            existing_file_policy: How to handle existing files. Required; see the base driver.
            skip_metadata_injection: If True, skip automatic workflow metadata injection.
            file_metadata: Optional caller-provided context for sidecar metadata generation.
            macro_path: The situation macro `path` was resolved from, index slot unbound; when
                present it becomes the write's `file_path` so CREATE_NEW walks the macro's
                padded index.
            workflow: The workflow `macro_path` resolves for; see `_dispatch_write`.

        Returns:
            The absolute file path where the file was saved.

        Raises:
            FileExistsError: When existing_file_policy is FAIL and file already exists.
            RuntimeError: If file write fails.
        """
        result = self._dispatch_write(
            WriteFileRequest(
                file_path=self._write_target(path, macro_path),
                content=file_content,
                existing_file_policy=existing_file_policy,
                skip_metadata_injection=skip_metadata_injection,
                file_metadata=file_metadata,
            ),
            workflow,
        )

        if not isinstance(result, WriteFileResultSuccess):
            msg = f"Failed to write file {path}: {result.result_details}"
            raise ValueError(msg)  # noqa: TRY004

        return result.final_file_path

    def _write_target(self, path: Path, macro_path: MacroPath | None) -> str | MacroPath:
        """Pick what the claim/save write's `file_path` should be.

        The macro, when the caller has one, keeps the index slot open so FileWriter walks the
        macro's padded index on a CREATE_NEW collision. A plain path is absolutized because
        WriteFileRequest works most reliably with absolute paths.

        `macro_path` and `path` must describe the same file: `path` is the macro's own resolution
        with the index slot unbound. The pair exists because not every driver can resolve a macro
        (Griptape Cloud cannot), so callers always supply the plain path and capable drivers
        prefer the macro. Build both from one source, as `_resolve_static_file_path` does.
        """
        if macro_path is not None:
            return macro_path
        return str(resolve_workspace_path(path, self.workspace_directory))

    def _dispatch_write(self, write_request: WriteFileRequest, workflow: WorkflowRuntime | None) -> ResultPayload:
        """Send the write through `workflow`, or as the calling code is bound.

        A caller on a plain thread or in a thread pool carries no ambient workflow binding, so a
        macro-path write dispatched bare would resolve workflow-scoped variables against nothing.
        Dispatching through the caller's workflow handle binds it, mirroring `handle_request_in`.

        The binding covers every workflow-scoped step of the write, not just macro resolution:
        metadata injection, the sidecar, and provenance capture all follow `workflow`, including
        for plain-path writes.
        """
        if workflow is not None:
            return workflow.handle_request(write_request)
        return self._os_manager.engine.handle_request(write_request)

    def create_signed_download_url(self, path: Path) -> str:
        # Resolve path, treating relative paths as workspace-relative
        resolved_path = resolve_workspace_path(path, self.workspace_directory)

        # Drop the Windows \\?\ long-path prefix before it reaches either branch below.
        # canonicalize_for_io applies it unconditionally on Windows, and it breaks both of them:
        # relative_to() reads the prefix as a different anchor, so a file inside the workspace
        # takes the /external/ branch; and the '?' then terminates the URL path, so the browser
        # sends everything after it as a query string and the real path never reaches the server
        # (`/external//?/C:/...` parses as path `/external//`). The result is a broken image.
        stripped_path_str = strip_windows_long_path_prefix(resolved_path)
        absolute_path = Path(stripped_path_str)
        workspace_directory = Path(strip_windows_long_path_prefix(self.workspace_directory))

        # Automatically determine if the file is external to the workspace
        try:
            workspace_relative_path = absolute_path.relative_to(workspace_directory.resolve())
            # Internal files: use workspace-relative path
            url = f"{self.base_url}/{workspace_relative_path.as_posix()}"
        except ValueError:
            # For external files, use /external path and strip leading slash from absolute path.
            # Normalize backslashes to forward slashes for URLs via canonicalize_to_posix rather than
            # Path(...).as_posix(): a Windows-shaped path can be stored in project metadata and read
            # back on macOS/Linux, where Path() parses "C:\Users\foo\image.png" as one POSIX
            # component and as_posix() hands the backslashes straight through into the URL.
            # canonicalize_to_posix goes via PureWindowsPath, so it converts on any host OS.
            path_str = canonicalize_to_posix(stripped_path_str).removeprefix("/")
            # Build URL with /external prefix, replacing the /workspace part of base_url
            base_without_workspace = self.base_url.rsplit("/workspace", 1)[0]
            url = f"{base_without_workspace}/external/{path_str}"

        # Version the URL by the served file's identity rather than by mint time:
        # unchanged content yields the same URL on every mint, so the browser's
        # cache HITS instead of refetching, and a rewrite changes the URL.
        # mtime alone cannot carry that guarantee — kernels write timestamps from
        # a coarse clock (millisecond-scale ticks on Linux, regardless of the
        # nanosecond field ext4 stores), so a same-size rewrite lands inside one
        # tick roughly half the time. st_ino closes that for the engine's own
        # writes: every OVERWRITE promotes a scratch file by rename, which
        # allocates a fresh inode per rewrite. The residual bound — an external
        # tool rewriting IN PLACE, same size, within one clock tick — is what
        # #5607's content-identity design exists to close.
        # Stat the pre-strip path: on Windows, a >MAX_PATH file can only be
        # stat'ed with the \\?\ prefix that the URL branches above had to drop.
        fingerprint = fingerprint_file(resolved_path)
        if fingerprint is None:
            # Nothing to fingerprint yet (file still being staged, unreachable
            # mount): fall back to mint time so the URL still busts caches.
            return f"{url}?v={time.time_ns() // 1_000_000}"
        identity = f"{fingerprint.inode}:{fingerprint.size}:{fingerprint.mtime_ns}"
        version = blake2b(identity.encode(), digest_size=8).hexdigest()
        return f"{url}?v={version}"

    def delete_file(self, path: Path) -> None:
        """Delete a file from local storage.

        Deleting a file that is already absent is a successful no-op: the static server
        answers 404 for a missing file, which means the requested end state already holds.
        Any other HTTP error still raises.

        Args:
            path: The path of the file to delete.
        """
        # Use the static server's delete endpoint
        delete_url = urljoin(self.base_url, f"/static-files/{path.as_posix()}")

        try:
            response = httpx2.delete(delete_url)
            response.raise_for_status()
        except httpx2.HTTPStatusError as e:
            if e.response.status_code == HTTPStatus.NOT_FOUND:
                logger.debug("File %s is already absent from local storage; nothing to delete", path)
                return
            msg = f"Failed to delete file {path}: {e}"
            raise RuntimeError(msg) from e

    def list_files(self) -> list[str]:
        """List all files in local storage.

        Returns:
            A list of file names in storage.
        """
        # Use the static server's list endpoint
        list_url = urljoin(self.base_url, "/static-uploads/")

        try:
            response = httpx2.get(list_url)
            response.raise_for_status()
        except httpx2.HTTPStatusError as e:
            msg = f"Failed to list files: {e}"
            raise RuntimeError(msg) from e

        response_data = response.json()
        return response_data.get("files", [])

    def get_asset_url(self, path: Path) -> str:
        """Get the permanent URL for a local asset.

        The caller hands in the file's actual location (already resolved via its
        situation where one applies); this must not re-derive a location from a
        write situation, which would point at where a hypothetical new file would
        land rather than where this file is.

        Args:
            path: The path of the file, workspace-relative or absolute

        Returns:
            Absolute path string for the asset
        """
        return str(resolve_workspace_path(path, self.workspace_directory))
