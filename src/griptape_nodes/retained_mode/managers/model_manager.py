from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from huggingface_hub import constants as hf_constants
from huggingface_hub import list_models, scan_cache_dir, snapshot_download
from huggingface_hub import model_info as hf_model_info
from huggingface_hub.utils._paths import filter_repo_objects
from huggingface_hub.utils.tqdm import tqdm

from griptape_nodes.exe_types.node_types import BaseNode
from griptape_nodes.files.file import File, FileWriteError
from griptape_nodes.node_library.library_registry import get_declared_models
from griptape_nodes.retained_mode.engine import EngineScoped
from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete, CurrentProjectChanged
from griptape_nodes.retained_mode.events.base_events import ResultDetails
from griptape_nodes.retained_mode.events.model_events import (
    DeclareModelInvocationRequest,
    DeclareModelInvocationResultFailure,
    DeclareModelInvocationResultSuccess,
    DeleteModelDownloadRequest,
    DeleteModelDownloadResultFailure,
    DeleteModelDownloadResultSuccess,
    DeleteModelRequest,
    DeleteModelResultFailure,
    DeleteModelResultSuccess,
    DownloadModelRequest,
    DownloadModelResultFailure,
    DownloadModelResultSuccess,
    GetModelInfoRequest,
    GetModelInfoResultFailure,
    GetModelInfoResultSuccess,
    ListModelDownloadsRequest,
    ListModelDownloadsResultFailure,
    ListModelDownloadsResultSuccess,
    ListModelsRequest,
    ListModelsResultFailure,
    ListModelsResultSuccess,
    ModelDownloadStatus,
    ModelInfo,
    PauseModelDownloadRequest,
    PauseModelDownloadResultFailure,
    PauseModelDownloadResultSuccess,
    QueryInfo,
    ResumeModelDownloadRequest,
    ResumeModelDownloadResultFailure,
    ResumeModelDownloadResultSuccess,
    SearchModelsRequest,
    SearchModelsResultFailure,
    SearchModelsResultSuccess,
)
from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
    AuthorizationCheckpoint,
    CheckpointAction,
    CheckpointAttribute,
    CheckpointSubjectType,
)
from griptape_nodes.retained_mode.managers.settings import MODELS_TO_DOWNLOAD_KEY
from griptape_nodes.retained_mode.request_handlers import handles
from griptape_nodes.utils.async_utils import cancel_subprocess
from griptape_nodes.utils.engine_dirs import engine_data_dir
from griptape_nodes.utils.model_download_errors import (
    RETRYABLE_KINDS,
    DownloadErrorKind,
    DownloadFailure,
    describe,
    parse_error_event,
)

if TYPE_CHECKING:
    from griptape_nodes.node_library.library_declarations import ResolvedModel
    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.events.base_events import ResultPayload
    from griptape_nodes.retained_mode.managers.event_manager import EventManager
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

logger = logging.getLogger("griptape_nodes")


MIN_CACHE_DIR_PARTS = 3


@dataclass
class SearchResultsData:
    """Data class for model search results."""

    models: list[ModelInfo]
    total_results: int
    query_info: QueryInfo


@dataclass
class DownloadParams:
    """Data class for model download parameters."""

    model_id: str
    local_dir: str | None = None
    revision: str | None = None
    allow_patterns: list[str] | None = None
    ignore_patterns: list[str] | None = None


class DownloadPausedError(Exception):
    """Raised by a download task whose subprocess was stopped by a pause request."""


_DOWNLOAD_PROGRESS_EMIT_INTERVAL = 1.0  # seconds between stdout progress events
_PROGRESS_PIPE_ENV_VAR = "GRIPTAPE_NODES_PROGRESS_PIPE"  # set by parent to enable JSON stdout emission
_STATUS_READ_LOCK_ATTEMPTS = 5  # tries before giving up on a status file a writer is holding
_STATUS_READ_TORN_ATTEMPTS = 2  # a torn read clears on the next try; a file malformed on disk never does
_STATUS_READ_RETRY_DELAY = 0.05  # seconds to wait out that writer between tries


def _bytes_already_downloaded(params: DownloadParams) -> int:
    """Sum the sizes of the files a download will skip because they finished on an earlier attempt.

    `snapshot_download` gives a finished file no progress bar, so it counts toward neither the
    bytes downloaded nor the total. Without this, a restarted download reads as starting over.

    Args:
        params: Download parameters, resolved against the same cache `snapshot_download` uses.

    Returns:
        int: Bytes of finished files, or 0 if none are found or the files can't be read.
            The count only drives progress, so it never fails the download.
    """
    try:
        root = _finished_files_root(params)
        if not root.is_dir():
            return 0
        # Snapshot entries are symlinks into blobs/, so is_file() and stat() follow them to the
        # finished file. A local_dir keeps its partial downloads and metadata under .cache/.
        files = {
            path.relative_to(root).as_posix(): path
            for path in root.rglob("*")
            if path.is_file() and path.relative_to(root).parts[0] != ".cache"
        }
        wanted = filter_repo_objects(
            items=files,
            allow_patterns=params.allow_patterns,
            ignore_patterns=params.ignore_patterns,
        )
        return sum(files[relative_path].stat().st_size for relative_path in wanted)
    except (OSError, ValueError) as e:
        # ValueError covers a refs file that isn't UTF-8 and a null byte in the ID or revision.
        logger.debug("Could not size the finished files of '%s': %s", params.model_id, e)
        return 0


def _finished_files_root(params: DownloadParams) -> Path:
    """Return the directory holding the files a download has already finished.

    Args:
        params: Download parameters.

    Returns:
        Path: The local_dir if one is set, otherwise the revision's snapshot in the HF cache.
    """
    if params.local_dir:
        return Path(params.local_dir)
    repo_dir = Path(hf_constants.HF_HUB_CACHE) / f"models--{params.model_id.replace('/', '--')}"
    revision = params.revision or "main"
    # A branch or tag resolves through refs/; a commit hash names the snapshot directly.
    try:
        commit_hash = (repo_dir / "refs" / revision).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        commit_hash = revision
    return repo_dir / "snapshots" / commit_hash


def _create_progress_tracker(model_id: str, already_downloaded: int = 0) -> type[tqdm]:  # noqa: C901
    """Create a tqdm class with model_id pre-configured.

    Args:
        model_id: The model ID to track progress for
        already_downloaded: Bytes of files finished on an earlier attempt, counted as done
            and added to the total of every byte-level bar

    Returns:
        A tqdm class that will track progress for the given model
    """
    logger.info("Creating progress tracker for model: %s", model_id)

    class BoundModelDownloadTracker(tqdm):
        """Tqdm subclass that emits JSON progress events to stdout for the parent process to handle."""

        def __init__(self, *args, **kwargs) -> None:
            # Only emit JSON progress events when spawned by the main process, not on direct CLI invocation.
            # Assigned before tqdm's constructor because that constructor renders, and rendering reads it.
            self._emit_progress = os.environ.get(_PROGRESS_PIPE_ENV_VAR) == "1"
            super().__init__(*args, **kwargs)
            self.model_id = model_id
            self._cumulative_bytes = 0
            self._last_emit_time = 0.0

            # Check if this is a byte-level progress bar or file enumeration bar
            unit = getattr(self, "unit", "")
            desc = getattr(self, "desc", "")

            # Skip file enumeration bars (unit='it', desc='Fetching N files')
            # We only want to track byte-level download progress
            self._should_track = not (unit == "it" and "Fetching" in str(desc))

            if not self._should_track:
                logger.debug(
                    "ModelDownloadTracker skipping file enumeration bar - model_id: %s, desc: '%s'",
                    self.model_id,
                    desc,
                )
                return

            # snapshot_download adds each file's size to this total as that file starts.
            self.total = (self.total or 0) + already_downloaded
            self.n += already_downloaded
            self._cumulative_bytes = already_downloaded

            logger.debug(
                "ModelDownloadTracker instantiated for tracking - model_id: %s, total: %s, unit: %s, desc: '%s'",
                self.model_id,
                self.total,
                unit,
                desc,
            )

        def display(self, *args, **kwargs) -> bool | None:
            """Render nothing while the parent is reading events off the pipe."""
            if self._emit_progress:
                return False
            return super().display(*args, **kwargs)

        def update(self, n: int = 1) -> None:
            """Override update to emit rate-limited JSON progress to stdout."""
            super().update(n)
            self._cumulative_bytes += n

            if not getattr(self, "_should_track", True):
                return

            if not self._emit_progress:
                logger.debug(
                    "ModelDownloadTracker update - model_id: %s, added: %s, now: %s/%s (%.1f%%)",
                    self.model_id,
                    n,
                    self._cumulative_bytes,
                    self.total,
                    (self._cumulative_bytes / self.total * 100) if self.total else 0,
                )
                return

            # Rate-limit stdout emissions to once per second to avoid overwhelming WriteFileRequest
            now = datetime.now(UTC).timestamp()
            if now - self._last_emit_time >= _DOWNLOAD_PROGRESS_EMIT_INTERVAL:
                self._last_emit_time = now
                progress_percent = (self._cumulative_bytes / self.total * 100) if self.total else 0
                # Write a JSON progress event directly to stdout so the parent process can read it
                # from the subprocess stdout pipe and write the status file via File.write_text.
                sys.stdout.write(
                    json.dumps(
                        {
                            "downloaded_bytes": self._cumulative_bytes,
                            "total_bytes": self.total or 0,
                            "progress_percent": progress_percent,
                        }
                    )
                    + "\n"
                )
                sys.stdout.flush()

        def close(self) -> None:
            """Override close to emit a final progress event to stdout."""
            super().close()

            if not getattr(self, "_should_track", True):
                return

            is_complete = self.total > 0 and self._cumulative_bytes >= self.total
            progress_percent = (self._cumulative_bytes / self.total * 100) if self.total else 0

            if not self._emit_progress:
                if is_complete:
                    logger.info(
                        "ModelDownloadTracker closed - model_id: %s, downloaded: %s/%s bytes (COMPLETE)",
                        self.model_id,
                        self._cumulative_bytes,
                        self.total,
                    )
                else:
                    logger.warning(
                        "ModelDownloadTracker closed prematurely - model_id: %s, downloaded: %s/%s bytes (%.1f%%)",
                        self.model_id,
                        self._cumulative_bytes,
                        self.total,
                        progress_percent,
                    )
                return

            # Write a final JSON progress event directly to stdout so the parent process can read it
            # from the subprocess stdout pipe and write the terminal status via File.write_text.
            sys.stdout.write(
                json.dumps(
                    {
                        "downloaded_bytes": self._cumulative_bytes,
                        "total_bytes": self.total or 0,
                        "progress_percent": progress_percent,
                        "completed": is_complete,
                    }
                )
                + "\n"
            )
            sys.stdout.flush()

    return BoundModelDownloadTracker


def _load_status_file(status_file: Path) -> dict | None:
    """Read a download status file, waiting out a write in progress.

    Status files are written under an exclusive lock (`ModelManager._write_download_status`
    -> `File.write_text` -> os_manager's portalocker write) held across the write and the
    fsync, and each platform fails a read inside that lock differently. Windows byte-range
    locks are mandatory, so the reader opens the file and then fails on the locked range with
    `PermissionError: [Errno 13] Permission denied`; the lock is per handle, so the writing
    process is no more exempt than any other reader. POSIX `flock` is advisory, so the reader
    is not stopped at all and parses the rewrite mid-flight instead -- portalocker truncates
    under the lock rather than in `open`, so that read sees an empty or partial file.

    A download rewrites its status file every second and again the moment it completes, so a
    polling reader lands in these millisecond-wide windows regularly. Retrying reads the value
    the writer was committing.

    Args:
        status_file: Path to the status file to read.

    Returns:
        dict | None: The parsed status data, or None if the file is missing, is still
            unreadable after every attempt, or does not hold a status record.
    """
    read_error: OSError | ValueError | None = None
    # A budget per cause, spent only by the cause that failed: sharing one total would let a
    # torn read spend the lock's tries. Either cause can happen on either platform, so
    # neither budget is dead code.
    lock_attempts = 0
    torn_attempts = 0

    while True:
        try:
            with status_file.open(encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return None
        except PermissionError as e:
            # Overwhelmingly the writer's lock, which clears as soon as its fsync returns.
            # A permanently denied file (wrong owner, quarantined) spends the budget for
            # nothing, which is the cheaper of the two ways to be wrong here.
            read_error = e
            lock_attempts += 1
            exhausted = lock_attempts >= _STATUS_READ_LOCK_ATTEMPTS
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            # Indistinguishable here from a file malformed on disk, which no amount of
            # waiting fixes, so this cause gets far fewer tries than the lock.
            read_error = e
            torn_attempts += 1
            exhausted = torn_attempts >= _STATUS_READ_TORN_ATTEMPTS
        else:
            if not isinstance(data, dict):
                logger.warning("Status file '%s' does not contain a download record; ignoring it", status_file)
                return None
            return data

        if exhausted:
            break

        time.sleep(_STATUS_READ_RETRY_DELAY)

    logger.warning(
        "Could not read status file '%s' after %d attempts: %s",
        status_file,
        lock_attempts + torn_attempts,
        read_error,
    )
    return None


def _build_download_status(data: dict, status_file: Path) -> ModelDownloadStatus | None:
    """Build a ModelDownloadStatus from the contents of a status file.

    Args:
        data: Parsed status file data.
        status_file: Path the data came from, to name it when the data is unusable.

    Returns:
        ModelDownloadStatus | None: The status, or None if required fields are missing.
    """
    # An empty value is as unusable as an absent key: `model_id` keys a row in the editor.
    missing_fields = [field for field in ("model_id", "status", "started_at", "updated_at") if not data.get(field)]
    if missing_fields:
        # DEBUG, not WARNING: nothing prunes the status directory, so a single junk file
        # would otherwise log once per poll of the download panel forever.
        logger.debug(
            "Skipping status file '%s' with missing or empty required fields: %s",
            status_file,
            ", ".join(missing_fields),
        )
        return None

    # Get byte counts from status file
    total_bytes = data.get("total_bytes", 0)
    downloaded_bytes = data.get("downloaded_bytes", 0)

    # For simplified tracking, failed_bytes is calculated
    failed_bytes = 0
    if data["status"] == "failed":
        failed_bytes = total_bytes - downloaded_bytes

    return ModelDownloadStatus(
        model_id=data["model_id"],
        status=data["status"],
        started_at=data["started_at"],
        updated_at=data["updated_at"],
        total_bytes=total_bytes,
        completed_bytes=downloaded_bytes,
        failed_bytes=failed_bytes,
        completed_at=data.get("completed_at"),
        local_path=data.get("local_path"),
        failed_at=data.get("failed_at"),
        error_message=data.get("error_message"),
    )


class ModelManager(EngineScoped):
    """A manager for downloading models from Hugging Face Hub.

    This manager provides async handlers for downloading models using the Hugging Face Hub API.
    It supports downloading entire model repositories or specific files, with caching and
    local storage management.
    """

    def __init__(
        self, event_manager: EventManager | None = None, *, engine: Engine | None = None, worker: bool = False
    ) -> None:
        """Initialize the ModelManager.

        Args:
            event_manager: The EventManager instance to use for event handling.
            engine: The owning Engine, used to reach peer managers.
            worker: Whether this engine is a library's worker process. A worker shares the
                orchestrator's config and model status directory, so it never reacts to a
                project switch and (as today) never runs startup downloads.
        """
        super().__init__(engine)
        self._download_tasks = {}
        self._download_processes = {}
        self._pausing_downloads: set[str] = set()
        self._is_worker = worker
        # Set True once on_app_initialization_complete has done its synchronous work, so a
        # CurrentProjectChanged that fires before init (Desktop activates before init) no-ops and
        # leaves the post-switch list for init to read instead.
        self._init_done = False
        # Parsed ids from the last list (init or switch) this manager acted on, so a switch only
        # schedules what is newly listed since then.
        self._last_acted_model_ids: set[str] = set()
        # Outer download tasks keyed by parsed model id, filled at schedule time and cleared when
        # the task ends. Checked by both handlers so neither re-schedules a model the other just
        # scheduled, and holds a strong reference so a task scheduled without being awaited is not
        # garbage-collected before it finishes.
        self._scheduled_ids: dict[str, asyncio.Task] = {}

        if event_manager is not None:
            event_manager.register_request_handlers(self)

            event_manager.add_listener_to_app_event(AppInitializationComplete, self.on_app_initialization_complete)
            event_manager.add_listener_to_app_event(CurrentProjectChanged, self._on_current_project_changed)

    def download_model(
        self,
        model_id: str,
        local_dir: str | None = None,
        revision: str = "main",
        allow_patterns: list[str] | None = None,
        ignore_patterns: list[str] | None = None,
    ) -> str:
        """Direct model download method that can be used without event system.

        This method contains the core download logic without going through
        the event system, avoiding recursion issues. It leverages huggingface_hub v1.1.0+
        aggregated tqdm for clean progress tracking across parallel downloads.

        Args:
            model_id: Model ID to download
            local_dir: Optional local directory to download to
            revision: Git revision to download
            allow_patterns: Optional glob patterns to include
            ignore_patterns: Optional glob patterns to exclude

        Returns:
            str: Local path where the model was downloaded

        Raises:
            Exception: If download fails
        """
        already_downloaded = _bytes_already_downloaded(
            DownloadParams(
                model_id=model_id,
                local_dir=local_dir,
                revision=revision,
                allow_patterns=allow_patterns,
                ignore_patterns=ignore_patterns,
            )
        )

        # Build download kwargs with progress tracking
        download_kwargs = {
            "repo_id": model_id,
            "repo_type": "model",
            "revision": revision,
            "tqdm_class": _create_progress_tracker(model_id, already_downloaded),
        }

        # Add optional parameters
        if local_dir:
            download_kwargs["local_dir"] = local_dir
        if allow_patterns:
            download_kwargs["allow_patterns"] = allow_patterns
        if ignore_patterns:
            download_kwargs["ignore_patterns"] = ignore_patterns

        logger.info("Calling snapshot_download with custom tqdm_class for model: %s", model_id)

        # Execute download with progress tracking
        local_path = snapshot_download(**download_kwargs)  # type: ignore[arg-type]

        return str(local_path)

    def _write_download_status(self, status_file: Path, data: dict) -> None:
        """Write download status data to a file using File.

        Routing all status file writes through File ensures they go through
        os_manager's centralized file I/O with exclusive locking.

        Args:
            status_file: Path to the status file to write
            data: Status data dict to serialize as JSON
        """
        try:
            File(str(status_file)).write_text(json.dumps(data, indent=2))
        except FileWriteError as e:
            logger.warning("Failed to write download status file '%s': %s", status_file, e)

    def _get_status_directory(self) -> Path:
        """Get the status directory path for model downloads.

        Returns:
            Path: Path to the status directory, creating it if needed
        """
        status_dir = engine_data_dir() / "model_downloads"
        status_dir.mkdir(parents=True, exist_ok=True)
        return status_dir

    @handles(DownloadModelRequest)
    async def on_handle_download_model_request(self, request: DownloadModelRequest) -> ResultPayload:
        """Handle model download requests asynchronously.

        This method downloads models from Hugging Face Hub using the provided parameters.
        It supports both model IDs and full URLs, and can download entire repositories
        or specific files based on the patterns provided.

        Args:
            request: The download request containing model ID and options

        Returns:
            ResultPayload: Success result with download completion or failure with error details
        """
        parsed_model_id = self._parse_model_id(request.model_id)
        if parsed_model_id != request.model_id:
            logger.debug("Parsed model ID '%s' from URL '%s'", parsed_model_id, request.model_id)

        # Deliberately no token check: public models download without one, and Hugging Face
        # answers a gated model with a 401 the download reports as a missing-token failure.
        try:
            download_params = DownloadParams(
                model_id=parsed_model_id,
                local_dir=request.local_dir,
                revision=request.revision,
                allow_patterns=request.allow_patterns,
                ignore_patterns=request.ignore_patterns,
            )

            task = asyncio.create_task(self._download_model_task(download_params))
            self._download_tasks[parsed_model_id] = task

            await task
        except DownloadPausedError:
            return DownloadModelResultFailure(
                result_details=ResultDetails(
                    message=f"Download of model '{parsed_model_id}' was paused before it finished.",
                    level=logging.INFO,
                ),
            )
        except asyncio.CancelledError:
            # Handle task cancellation gracefully
            logger.info("Download request cancelled for model '%s'", parsed_model_id)

            return DownloadModelResultSuccess(
                model_id=parsed_model_id,
                result_details=f"Successfully downloaded model '{parsed_model_id}'",
            )

        except Exception as e:
            return DownloadModelResultFailure(
                result_details=str(e),
                exception=e,
            )
        else:
            return DownloadModelResultSuccess(
                model_id=parsed_model_id,
                result_details=f"Successfully downloaded model '{parsed_model_id}'",
            )
        finally:
            # Clean up the task reference
            if parsed_model_id in self._download_tasks:
                del self._download_tasks[parsed_model_id]

    def _get_download_local_path(self, params: DownloadParams) -> str:
        """Get the local path where the model was downloaded.

        Args:
            params: Download parameters

        Returns:
            Local path where the model is stored
        """
        if params.local_dir:
            return params.local_dir

        # Otherwise, use the HuggingFace cache directory
        from huggingface_hub import snapshot_download

        try:
            # Get the path without actually downloading (since it's already downloaded)
            return snapshot_download(
                repo_id=params.model_id,
                repo_type="model",
                revision=params.revision,
                local_files_only=True,  # Only check local cache
            )
        except Exception:
            # Fallback: construct the expected cache path
            from huggingface_hub.constants import HF_HUB_CACHE

            cache_path = Path(HF_HUB_CACHE)
            return str(cache_path / f"models--{params.model_id.replace('/', '--')}")

    async def _stream_download_stdout(
        self,
        process: asyncio.subprocess.Process,
        status_file: Path,
        initial_data: dict,
    ) -> dict | None:
        """Read JSON progress events from subprocess stdout and write to status file.

        Returns the last progress event received, or None if no events were emitted.
        """
        if process.stdout is None:
            return None
        last_progress: dict | None = None
        while True:
            line = await process.stdout.readline()
            if not line:
                break
            try:
                progress = json.loads(line.decode().strip())
                if not isinstance(progress, dict):
                    continue
                last_progress = progress
                updated = {
                    **initial_data,
                    **progress,
                    "status": "downloading",
                    "updated_at": datetime.now(UTC).isoformat(),
                }
                await asyncio.to_thread(self._write_download_status, status_file, updated)
            except json.JSONDecodeError:
                pass
        return last_progress

    async def _collect_download_stderr(self, process: asyncio.subprocess.Process) -> list[str]:
        """Collect stderr lines for error reporting."""
        if process.stderr is None:
            return []
        lines: list[str] = []
        while True:
            line = await process.stderr.readline()
            if not line:
                break
            lines.append(line.decode())
        return lines

    async def _download_model_task(self, download_params: DownloadParams) -> None:
        """Background task for downloading a model in a child process.

        Owns the full status file lifecycle: writes initial status before launching the
        subprocess, streams JSON progress events from subprocess stdout and writes them
        via WriteFileRequest, then writes the final success/failure status after exit.

        Args:
            download_params: Download parameters

        Raises:
            ValueError: If the download subprocess exits with a non-zero return code
        """
        model_id = download_params.model_id
        logger.info("Starting download for model: %s", model_id)

        # Write initial status file before launching subprocess
        status_file = self._get_status_file_path(model_id)
        current_time = datetime.now(UTC).isoformat()
        initial_data: dict = {
            "model_id": model_id,
            "status": "downloading",
            "started_at": current_time,
            "updated_at": current_time,
            "total_bytes": 0,
            "downloaded_bytes": 0,
            "progress_percent": 0.0,
            # Recorded so a resume downloads the same thing. Not part of ModelDownloadStatus.
            "local_dir": download_params.local_dir,
            "revision": download_params.revision,
        }
        await asyncio.to_thread(self._write_download_status, status_file, initial_data)

        cmd = [
            sys.executable,
            "-m",
            "griptape_nodes.retained_mode.managers.model_download_process",
            download_params.model_id,
        ]

        if download_params.local_dir:
            cmd.extend(["--local-dir", download_params.local_dir])
        if download_params.revision and download_params.revision != "main":
            cmd.extend(["--revision", download_params.revision])

        # Start subprocess with progress pipe flag so the tracker emits JSON to stdout
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ, _PROGRESS_PIPE_ENV_VAR: "1"},
        )

        try:
            # Store process for cancellation
            self._download_processes[model_id] = process

            # Stream stdout and stderr concurrently to avoid pipe buffer deadlock
            last_progress, stderr_lines = await asyncio.gather(
                self._stream_download_stdout(process, status_file, initial_data),
                self._collect_download_stderr(process),
            )
            await process.wait()

            # Merge the last seen progress so final status preserves downloaded/total bytes
            last_known = {**initial_data, **(last_progress or {})}
            current_time = datetime.now(UTC).isoformat()
            if process.returncode == 0:
                logger.info("Successfully downloaded model '%s'", model_id)
                final_data = {
                    **last_known,
                    "status": "completed",
                    "updated_at": current_time,
                    "completed_at": current_time,
                    "progress_percent": 100.0,
                }
                await asyncio.to_thread(self._write_download_status, status_file, final_data)
            elif model_id in self._pausing_downloads:
                # Finished files stay in the cache and the next download skips them. Hugging Face
                # restarts the file that was in progress under a new temp name.
                logger.info("Paused download of model '%s'", model_id)
                paused_data = {
                    **last_known,
                    "status": "paused",
                    "updated_at": current_time,
                    "paused_at": current_time,
                }
                await asyncio.to_thread(self._write_download_status, status_file, paused_data)
                msg = f"Download of model '{model_id}' was paused"
                raise DownloadPausedError(msg)
            else:
                # The child's structured event is the only thing here that describes the
                # failure. Its stderr also carries progress frames and library warnings, so
                # text taken from the stream itself would put those in front of the user.
                stderr_output = "".join(stderr_lines)
                failure = parse_error_event(stderr_output) or DownloadFailure(
                    kind=DownloadErrorKind.UNKNOWN, detail=None
                )
                error_msg = describe(failure, model_id=model_id, revision=download_params.revision)
                logger.error(
                    "Failed to download model '%s' (%s). Subprocess stderr:\n%s",
                    model_id,
                    failure.kind.value,
                    stderr_output.strip(),
                )
                final_data = {
                    **last_known,
                    "status": "failed",
                    "updated_at": current_time,
                    "failed_at": current_time,
                    "error_message": error_msg,
                    # Recorded so a resume can tell a failure that will clear on its own from one
                    # that needs the user first. Not part of ModelDownloadStatus: nothing renders it.
                    "error_kind": failure.kind.value,
                }
                await asyncio.to_thread(self._write_download_status, status_file, final_data)
                raise ValueError(error_msg)

        finally:
            self._pausing_downloads.discard(model_id)
            if model_id in self._download_processes:
                del self._download_processes[model_id]

    @handles(PauseModelDownloadRequest)
    async def on_handle_pause_model_download_request(self, request: PauseModelDownloadRequest) -> ResultPayload:
        """Stop an in-progress download, keeping its finished files so a resume skips them.

        The download task, not this handler, writes the "paused" status: it does so after the
        subprocess's last progress event, which would otherwise overwrite it with "downloading".

        Args:
            request: The pause request containing model_id

        Returns:
            ResultPayload: Success once the download is paused, or failure if there was nothing to pause
        """
        model_id = request.model_id
        process = self._download_processes.get(model_id)
        task = self._download_tasks.get(model_id)
        if process is None or task is None:
            return PauseModelDownloadResultFailure(
                result_details=f"Attempted to pause the download of model '{model_id}'. Failed because it is not downloading."
            )

        self._pausing_downloads.add(model_id)
        await cancel_subprocess(process, f"download process for model '{model_id}'")
        # Wait for the task to record the outcome. Its exception belongs to the download request awaiting it.
        await asyncio.wait({task})

        if task.cancelled():
            return PauseModelDownloadResultFailure(
                result_details=f"Attempted to pause the download of model '{model_id}'. Failed because the download was cancelled."
            )
        if not isinstance(task.exception(), DownloadPausedError):
            return PauseModelDownloadResultFailure(
                result_details=f"Attempted to pause the download of model '{model_id}'. Failed because the download finished first."
            )

        return PauseModelDownloadResultSuccess(
            model_id=model_id,
            result_details=f"Paused the download of model '{model_id}'",
        )

    @handles(ResumeModelDownloadRequest)
    async def on_handle_resume_model_download_request(self, request: ResumeModelDownloadRequest) -> ResultPayload:
        """Resume a paused download with the parameters it was started with.

        Args:
            request: The resume request containing model_id

        Returns:
            ResultPayload: Success once the download completes, or failure with error details
        """
        model_id = request.model_id
        data = await asyncio.to_thread(_load_status_file, self._get_status_file_path(model_id))
        if data is None or data.get("status") != "paused":
            return ResumeModelDownloadResultFailure(
                result_details=f"Attempted to resume the download of model '{model_id}'. Failed because it is not paused."
            )
        # Checked with no await before the download registers its task, so a second resume sees it.
        if model_id in self._download_tasks:
            return ResumeModelDownloadResultFailure(
                result_details=f"Attempted to resume the download of model '{model_id}'. Failed because it is already downloading."
            )

        result = await self.on_handle_download_model_request(
            DownloadModelRequest(
                model_id=model_id,
                local_dir=data.get("local_dir"),
                revision=data.get("revision") or "main",
            )
        )
        if isinstance(result, DownloadModelResultFailure):
            return ResumeModelDownloadResultFailure(result_details=result.result_details, exception=result.exception)

        return ResumeModelDownloadResultSuccess(
            model_id=model_id,
            result_details=f"Resumed and finished the download of model '{model_id}'",
        )

    @handles(ListModelsRequest)
    async def on_handle_list_models_request(self, request: ListModelsRequest) -> ResultPayload:  # noqa: ARG002
        """Handle model listing requests asynchronously.

        This method scans the local Hugging Face cache directory to find downloaded models
        and returns information about each model including path, size, and metadata.

        Args:
            request: The list request (no parameters needed)

        Returns:
            ResultPayload: Success result with model list or failure with error details
        """
        try:
            # Get models in a thread to avoid blocking the event loop
            models = await asyncio.to_thread(self._list_models)

            result_details = f"Found {len(models)} cached models"

            return ListModelsResultSuccess(
                models=models,
                result_details=result_details,
            )

        except Exception as e:
            error_msg = f"Failed to list models: {e}"
            return ListModelsResultFailure(
                result_details=error_msg,
                exception=e,
            )

    @handles(DeleteModelRequest)
    async def on_handle_delete_model_request(self, request: DeleteModelRequest) -> ResultPayload:
        """Handle model deletion requests asynchronously.

        This method removes a model from the local Hugging Face cache directory and
        cleans up any associated download tracking records.

        Args:
            request: The delete request containing model_id

        Returns:
            ResultPayload: Success result with deletion confirmation or failure with error details
        """
        # Parse the model ID from potential URL
        model_id = request.model_id

        deleted_items = []

        try:
            deleted_path = await asyncio.to_thread(self._delete_model, model_id)
            deleted_items.append(f"model files from '{deleted_path}'")

        except FileNotFoundError:
            logger.debug("No model files found for '%s' in cache", model_id)

        except Exception as e:
            error_msg = f"Failed to delete model files for '{model_id}': {e}"
            return DeleteModelResultFailure(
                result_details=error_msg,
                exception=e,
            )

        # A leftover paused or failed record would keep nodes treating a later copy of the model as
        # incomplete, so it goes with the files.
        try:
            await asyncio.to_thread(self._delete_model_download_status, model_id)
            deleted_items.append("download record")
        except FileNotFoundError:
            logger.debug("No download record found for '%s'", model_id)

        if not deleted_items:
            error_msg = f"Model '{model_id}' not found (no cached files or download records)"
            return DeleteModelResultFailure(
                result_details=error_msg,
                exception=FileNotFoundError(error_msg),
            )

        deleted_description = " and ".join(deleted_items)
        result_details = f"Successfully deleted {deleted_description} for model '{model_id}'"

        return DeleteModelResultSuccess(
            model_id=model_id,
            deleted_path=deleted_items[0] if deleted_items else "",
            result_details=result_details,
        )

    @handles(SearchModelsRequest)
    async def on_handle_search_models_request(self, request: SearchModelsRequest) -> ResultPayload:
        """Handle model search requests asynchronously.

        This method searches for models on Hugging Face Hub using the provided parameters.
        It supports filtering by query, task, library, author, and tags.

        Args:
            request: The search request containing search parameters

        Returns:
            ResultPayload: Success result with model list or failure with error details
        """
        try:
            # Search models in a thread to avoid blocking the event loop
            search_results = await asyncio.to_thread(self._search_models, request)
        except Exception as e:
            error_msg = f"Failed to search models: {e}"
            return SearchModelsResultFailure(
                result_details=error_msg,
                exception=e,
            )
        else:
            result_details = f"Found {len(search_results.models)} models"
            return SearchModelsResultSuccess(
                models=search_results.models,
                total_results=search_results.total_results,
                query_info=search_results.query_info,
                result_details=result_details,
            )

    @handles(GetModelInfoRequest)
    async def on_handle_get_model_info_request(self, request: GetModelInfoRequest) -> ResultPayload:
        """Fetch detailed info for a specific model from Hugging Face Hub.

        Args:
            request: The request containing the model_id to look up

        Returns:
            ResultPayload: Success with exact size and metadata, or failure with error details
        """
        # Deliberately no token check: a public model answers anonymously, and a gated one
        # answers with a 401 the caller can report. Refusing up front meant a token-less user
        # got no size for any model, gated or not.
        try:
            info = await asyncio.to_thread(hf_model_info, request.model_id)
        except Exception as e:
            error_msg = f"Attempted to get model info for '{request.model_id}'. Failed because: {e}"
            return GetModelInfoResultFailure(
                result_details=error_msg,
                exception=e,
            )

        safetensors = getattr(info, "safetensors", None)
        safetensors_parameters = dict(safetensors.parameters) if safetensors else None

        return GetModelInfoResultSuccess(
            model_id=request.model_id,
            size_bytes=getattr(info, "used_storage", None),
            safetensors_parameters=safetensors_parameters,
            author=getattr(info, "author", None),
            task=getattr(info, "pipeline_tag", None),
            library=getattr(info, "library_name", None),
            tags=getattr(info, "tags", None),
            downloads=getattr(info, "downloads", None),
            likes=getattr(info, "likes", None),
            result_details=f"Retrieved info for '{request.model_id}'",
        )

    @staticmethod
    def _model_checkpoint_attributes(
        request: DeclareModelInvocationRequest, *, workflow: WorkflowRuntime | None
    ) -> dict[str, Any]:
        """Resolve the facts a hook may gate a model invocation on.

        `id` is the stable catalog key the node declared -- always present, so a
        policy can gate on the bare key alone. When the declaration names its node,
        the key is resolved against that node's declared catalog models into the
        `provider_id` and `model_families` facts the `OfferModel` (dropdown) and
        `InstantiateNode` checkpoints already carry, so a provider- or
        family-scoped rule gates an invocation exactly as it gates the picker that
        offered the model -- not only a bare-id rule. Resolution is best-effort: a
        declaration with no node or no workflow, a node not in `workflow`, or a key
        absent from the node's declared models falls back to the bare id.
        """
        attributes: dict[str, Any] = {CheckpointAttribute.ID: request.model_id}
        resolved = ModelManager._resolve_invocation_model(request, workflow=workflow)
        if resolved is not None:
            attributes[CheckpointAttribute.PROVIDER_ID] = resolved.provider_id
            if resolved.model.family:
                attributes[CheckpointAttribute.MODEL_FAMILIES] = [resolved.model.family]
        return attributes

    @staticmethod
    def _resolve_invocation_model(
        request: DeclareModelInvocationRequest, *, workflow: WorkflowRuntime | None
    ) -> ResolvedModel | None:
        """Resolve a declared invocation's stable catalog key to its catalog entry.

        The declaring node names itself, so the key resolves against that node's
        declared catalog models -- the same set the node's model dropdown is built
        from -- keeping the invocation gate consistent with the picker that offered
        the model. Returns None when the declaration carries no node or no workflow,
        the node is not in `workflow`, or the key is not one of the node's declared
        models, leaving the invocation gated on the bare id.
        """
        if request.node_name is None or workflow is None:
            return None
        node = workflow.objects.get_as_type(request.node_name, BaseNode)
        if node is None:
            return None
        return next(
            (resolved for resolved in get_declared_models(node) if resolved.model_id == request.model_id),
            None,
        )

    @handles(DeclareModelInvocationRequest)
    def on_handle_declare_model_invocation_request(
        self, request: DeclareModelInvocationRequest, workflow: WorkflowRuntime | None = None
    ) -> ResultPayload:
        """Acknowledge a node's declaration that it is about to invoke a model.

        This request is how a well-intentioned node opts into the permission
        system: it declares the invocation and the engine decides whether it is
        permitted. Enforcement runs entirely in the event manager's
        pre-dispatch hook chain before this handler is reached, so arriving here
        means the invocation is sanctioned. The node performs the actual
        inference itself; this handler does not run any backend.

        Args:
            request: The declared invocation, identifying the catalog model
            workflow: The workflow the declaring node is in, or None

        Returns:
            ResultPayload: Success, meaning the node is cleared to proceed
        """
        if request.node_name is not None and workflow is None:
            # Without the node, provider- and family-scoped rules can't gate the invocation, so refuse it.
            return DeclareModelInvocationResultFailure(
                result_details=(
                    f"Model invocation denied for '{request.model_id}'. Node '{request.node_name}' could not be "
                    "found because the request names no open workflow."
                )
            )
        # License-policy checkpoint: gate the declared invocation on the stable
        # catalog key, enriched with the provider and family the key resolves to
        # (see _model_checkpoint_attributes) so a provider- or family-scoped rule
        # gates the invocation, not just a bare-id rule. The node already opted in
        # by declaring; a denial returns a failure so the node does not invoke the
        # model.
        denial = self.engine.event_manager.evaluate_authorization_checkpoint(
            AuthorizationCheckpoint(
                action=CheckpointAction.INVOKE_MODEL,
                subject_type=CheckpointSubjectType.MODEL,
                subject_id=request.model_id,
                attributes=self._model_checkpoint_attributes(request, workflow=workflow),
            )
        )
        if denial is not None:
            reason = denial.reason()
            return DeclareModelInvocationResultFailure(
                result_details=f"Model invocation denied for '{request.model_id}'. {reason}"
            )
        return DeclareModelInvocationResultSuccess(
            model_id=request.model_id,
            result_details=f"Model invocation permitted for '{request.model_id}'.",
        )

    def _search_models(self, request: SearchModelsRequest) -> SearchResultsData:
        """Synchronous model search implementation.

        Searches for models on Hugging Face Hub using the huggingface_hub API.

        Args:
            request: The search request parameters

        Returns:
            SearchResultsData: Dataclass containing models list, total results, and query info
        """
        # Build search parameters
        search_params = {}

        if request.query:
            search_params["search"] = request.query
        if request.task:
            search_params["task"] = request.task
        if request.library:
            search_params["library"] = request.library
        if request.author:
            search_params["author"] = request.author
        if request.tags:
            search_params["tags"] = request.tags

        # Validate and set sort parameters
        valid_sorts = ["downloads", "likes", "updated", "created"]
        sort_param = request.sort if request.sort in valid_sorts else "downloads"
        search_params["sort"] = sort_param

        # Only add direction for sorts that support it (downloads only supports descending)
        if sort_param != "downloads":
            # Convert direction to the format expected by HF Hub API (-1 for asc, 1 for desc)
            direction_param = -1 if request.direction == "asc" else 1
            search_params["direction"] = direction_param

        # Limit results (max 100 as per HF Hub API)
        limit = min(max(1, request.limit), 100)

        # Perform the search
        models_iterator = list_models(limit=limit, **search_params)

        # Convert models to list and extract information
        models_list = []
        for model in models_iterator:
            created_at = getattr(model, "created_at", None)
            updated_at = getattr(model, "last_modified", None)

            model_info = ModelInfo(
                model_id=model.id,
                author=getattr(model, "author", None),
                downloads=getattr(model, "downloads", None),
                likes=getattr(model, "likes", None),
                created_at=created_at.isoformat() if created_at else None,
                updated_at=updated_at.isoformat() if updated_at else None,
                task=getattr(model, "pipeline_tag", None),
                library=getattr(model, "library_name", None),
                tags=getattr(model, "tags", None),
            )
            models_list.append(model_info)

        # Prepare query info for response
        query_info = QueryInfo(
            query=request.query,
            task=request.task,
            library=request.library,
            author=request.author,
            tags=request.tags,
            limit=limit,
            sort=sort_param,
            direction=request.direction,  # Keep the original user-friendly format
        )

        return SearchResultsData(
            models=models_list,
            total_results=len(models_list),
            query_info=query_info,
        )

    async def on_app_initialization_complete(self, payload: AppInitializationComplete) -> None:
        """Handle app initialization complete event by downloading configured models and resuming unfinished downloads.

        No-op on a worker. Workers share the orchestrator's config and model status
        directory, so a worker that downloaded too would duplicate every transfer and
        write the same status files the orchestrator is writing. Downloads land in the
        shared cache either way, so a worker still finds the models it needs. Explicit
        DownloadModelRequest handling is unaffected.

        Worker identity comes from the payload rather than LibraryManager.is_worker
        because both managers listen for this event and their tasks run concurrently:
        LibraryManager assigns its flag partway through its own handler, so reading it
        here would see the default False.

        Args:
            payload: The app initialization complete payload
        """
        if payload.is_worker:
            logger.debug("Worker process; the orchestrator owns startup model downloads")
            return

        # Get models to download from configuration. Recorded as last-acted, and init marked
        # done, in this same synchronous step, before the first await below: a CurrentProjectChanged
        # that fires concurrently with init must either see init not done yet (and no-op) or see
        # the list init is about to act on (and skip it), never a window where neither is true.
        config_manager = self.engine.config_manager
        models_to_download = [
            model_id for model_id in config_manager.get_config_value(MODELS_TO_DOWNLOAD_KEY, default=[]) if model_id
        ]
        self._last_acted_model_ids = {self._parse_model_id(model_id) for model_id in models_to_download}
        self._init_done = True

        # Find unfinished downloads to resume
        unfinished_models = await asyncio.to_thread(self._find_unfinished_downloads)

        # A configured model the user paused waits for them to resume it
        models_to_download = await self._filter_paused(models_to_download)

        # Combine new downloads and unfinished ones, avoiding duplicates, and skip anything a
        # switch handler already scheduled while this await chain was running.
        all_models = [
            model_id
            for model_id in dict.fromkeys([*models_to_download, *unfinished_models])
            if self._parse_model_id(model_id) not in self._scheduled_ids
        ]

        if not all_models:
            logger.debug("No models to download or resume")
            return

        logger.info(
            "Starting download/resume of %d models (%d new, %d resuming)",
            len(all_models),
            len(models_to_download),
            len(unfinished_models),
        )

        # Create download tasks for concurrent execution
        download_tasks = [self._schedule_download(model_id, self._parse_model_id(model_id)) for model_id in all_models]

        # Wait for all downloads to complete
        results = await asyncio.gather(*download_tasks, return_exceptions=True)

        # Log summary of results
        successful = sum(1 for result in results if not isinstance(result, DownloadModelResultFailure))
        failed = len(results) - successful

        logger.info("Completed automatic model downloads: %d successful, %d failed", successful, failed)

    async def _on_current_project_changed(self, _payload: CurrentProjectChanged) -> None:
        """Download any model newly listed in `models_to_download` by the project just switched to.

        No-op on a worker (see `on_app_initialization_complete`) and before init has recorded its
        own last-acted list: in that window a plain `gtn` may fire this before init runs, and init
        will read the post-switch list itself once it does.

        Schedules tasks and returns without awaiting them: this listener is awaited before
        `SetCurrentProjectRequest` returns, so awaiting a multi-GB download here would block the
        switch. Only a model newly listed since the last list this manager acted on is scheduled;
        an unfinished download from a previous session is the init handler's concern alone, never
        re-added here.
        """
        if self._is_worker or not self._init_done:
            return

        config_manager = self.engine.config_manager
        models_to_download = [
            model_id for model_id in config_manager.get_config_value(MODELS_TO_DOWNLOAD_KEY, default=[]) if model_id
        ]
        previously_acted_ids = self._last_acted_model_ids
        self._last_acted_model_ids = {self._parse_model_id(model_id) for model_id in models_to_download}

        newly_listed = [
            model_id for model_id in models_to_download if self._parse_model_id(model_id) not in previously_acted_ids
        ]
        if not newly_listed:
            return

        newly_listed = await self._filter_paused(newly_listed)
        to_schedule = [
            model_id for model_id in newly_listed if self._parse_model_id(model_id) not in self._scheduled_ids
        ]

        for model_id in to_schedule:
            self._schedule_download(model_id, self._parse_model_id(model_id))

    async def _filter_paused(self, model_ids: list[str]) -> list[str]:
        """Drop any model id whose download the user paused; they wait for the user to resume it."""
        paused_models = await asyncio.to_thread(self._find_paused_downloads)
        return [model_id for model_id in model_ids if self._parse_model_id(model_id) not in paused_models]

    def _schedule_download(self, model_id: str, parsed_id: str) -> asyncio.Task:
        """Create a download task without awaiting it, tracked in `_scheduled_ids` until it ends."""
        task = asyncio.create_task(
            self.on_handle_download_model_request(
                DownloadModelRequest(
                    model_id=model_id,
                    local_dir=None,
                    revision="main",
                    allow_patterns=None,
                    ignore_patterns=None,
                )
            )
        )
        self._scheduled_ids[parsed_id] = task
        task.add_done_callback(lambda _task, parsed_id=parsed_id: self._scheduled_ids.pop(parsed_id, None))
        return task

    def _get_status_file_path(self, model_id: str) -> Path:
        """Get the path to the status file for a model.

        Args:
            model_id: The model ID to get status file path for

        Returns:
            Path: Path to the status file for this model
        """
        status_dir = self._get_status_directory()

        sanitized_model_id = re.sub(r"[^\w\-_]", "--", model_id)
        return status_dir / f"{sanitized_model_id}.json"

    def _read_model_download_status(self, model_id: str) -> ModelDownloadStatus | None:
        """Read download status for a specific model.

        Args:
            model_id: The model ID to get status for

        Returns:
            ModelDownloadStatus | None: The status if found, None otherwise
        """
        status_file = self._get_status_file_path(model_id)

        data = _load_status_file(status_file)
        if data is None:
            return None

        return _build_download_status(data, status_file)

    def _list_all_download_statuses(self) -> list[ModelDownloadStatus]:
        """List all model download statuses from status files.

        Returns:
            list[ModelDownloadStatus]: List of all download statuses
        """
        status_dir = self._get_status_directory()

        if not status_dir.exists():
            return []

        statuses = []
        for status_file in status_dir.glob("*.json"):
            # Build from this file's own contents; routing through _read_model_download_status
            # would read every file twice and double the exposure to a writer's lock.
            data = _load_status_file(status_file)
            if data is None:
                continue

            status = _build_download_status(data, status_file)
            if status is not None:
                statuses.append(status)

        return statuses

    def _find_unfinished_downloads(self) -> list[str]:
        """Find model IDs worth picking up again from status files.

        A download interrupted mid-transfer always is. A failed one only is when its recorded
        kind is something a later attempt gets past on its own: a gated model with no token, or
        an id that does not exist, reaches the same verdict every time, and resuming it spends a
        subprocess per engine start to log the same error until the user deletes the row. A
        failure written before the kind was recorded is retried, which is what it did before.

        Returns:
            list[str]: List of model IDs to download again
        """
        status_dir = self._get_status_directory()

        if not status_dir.exists():
            return []

        unfinished_models = []
        for status_file in status_dir.glob("*.json"):
            data = _load_status_file(status_file)
            if data is None:
                continue

            status = data.get("status", "")
            model_id = data.get("model_id", "")
            if not model_id:
                continue

            interrupted = status == "downloading"
            retryable_failure = status == "failed" and self._failure_is_worth_retrying(data)
            if interrupted or retryable_failure:
                unfinished_models.append(model_id)

        return unfinished_models

    def _find_paused_downloads(self) -> set[str]:
        """Find model IDs whose download the user paused."""
        return {status.model_id for status in self._list_all_download_statuses() if status.status == "paused"}

    @staticmethod
    def _failure_is_worth_retrying(data: dict) -> bool:
        """Whether a failed download's recorded kind is one a later attempt can get past."""
        recorded_kind = data.get("error_kind")
        if recorded_kind is None:
            return True
        return recorded_kind in RETRYABLE_KINDS

    @handles(ListModelDownloadsRequest)
    async def on_handle_list_model_downloads_request(self, request: ListModelDownloadsRequest) -> ResultPayload:
        """Handle model download status requests asynchronously.

        This method retrieves download status for a specific model or all models
        from the local status files stored in the XDG data directory.

        Args:
            request: The status request containing optional model_id

        Returns:
            ResultPayload: Success result with download status list or failure with error details
        """
        try:
            # Get status information in a thread to avoid blocking the event loop
            downloads = await asyncio.to_thread(self._get_download_statuses, request.model_id)

            if request.model_id and not downloads:
                result_details = f"No download status found for model '{request.model_id}'"
            elif request.model_id:
                result_details = f"Found download status for model '{request.model_id}'"
            else:
                result_details = f"Found {len(downloads)} download status records"

            return ListModelDownloadsResultSuccess(
                downloads=downloads,
                result_details=result_details,
            )

        except Exception as e:
            error_msg = f"Failed to get download status: {e}"
            return ListModelDownloadsResultFailure(
                result_details=error_msg,
                exception=e,
            )

    def _list_models(self) -> list[ModelInfo]:
        """Synchronous model listing implementation using HuggingFace Hub SDK.

        Uses scan_cache_dir to get information about cached models.

        Returns:
            list[ModelInfo]: List of model information
        """
        try:
            cache_info = scan_cache_dir()
            models = []

            for repo in cache_info.repos:
                # Calculate total size across all revisions
                total_size = sum(revision.size_on_disk for revision in repo.revisions)

                model_info = ModelInfo(
                    model_id=repo.repo_id,
                    local_path=str(repo.repo_path),
                    size_bytes=total_size,
                )
                models.append(model_info)

        except Exception as e:
            logger.warning("Failed to scan cache directory: %s", e)
            return []
        else:
            return models

    def _delete_model(self, model_id: str) -> str:
        """Synchronous model deletion implementation using HuggingFace Hub SDK.

        Uses scan_cache_dir to find and delete the model from cache.

        Args:
            model_id: The model ID to delete

        Returns:
            str: Information about what was deleted

        Raises:
            FileNotFoundError: If the model is not found in cache
        """
        cache_info = scan_cache_dir()

        # Find the repo to delete
        repo_to_delete = None
        for repo in cache_info.repos:
            if repo.repo_id == model_id:
                repo_to_delete = repo
                break

        if repo_to_delete is None:
            error_msg = f"Model '{model_id}' not found in cache"
            raise FileNotFoundError(error_msg)

        # Get all revision hashes for this repo
        revision_hashes = [revision.commit_hash for revision in repo_to_delete.revisions]

        if not revision_hashes:
            error_msg = f"No revisions found for model '{model_id}'"
            raise FileNotFoundError(error_msg)

        # Create delete strategy for all revisions of this repo
        delete_strategy = cache_info.delete_revisions(*revision_hashes)

        # Execute the deletion
        delete_strategy.execute()

        return f"Deleted model '{model_id}' (freed {delete_strategy.expected_freed_size_str})"

    def _get_model_info(self, model_dir: Path) -> dict[str, str | int | float] | None:
        """Get information about a cached model.

        Args:
            model_dir: Path to the model directory in cache

        Returns:
            dict | None: Model information or None if not a valid model directory
        """
        try:
            # Extract model_id from directory name
            # HuggingFace cache format: models--{org}--{model}--{hash}
            dir_name = model_dir.name
            if not dir_name.startswith("models--"):
                return None

            # Parse the model ID from the directory name
            parts = dir_name.split("--")
            if len(parts) >= MIN_CACHE_DIR_PARTS:
                # Reconstruct model_id as org/model
                model_id = f"{parts[1]}/{parts[2]}"
            else:
                model_id = dir_name[8:]  # Remove "models--" prefix

            # Calculate directory size
            total_size = sum(f.stat().st_size for f in model_dir.rglob("*") if f.is_file())

            return {
                "model_id": model_id,
                "local_path": str(model_dir),
                "size_bytes": total_size,
                "size_mb": round(total_size / (1024 * 1024), 2),
            }

        except Exception:
            # If we can't parse the directory, skip it
            return None

    def _parse_model_id(self, model_input: str) -> str:
        """Parse model ID from either a direct model ID or a Hugging Face URL.

        Args:
            model_input: Either a model ID (e.g., 'microsoft/DialoGPT-medium')
                        or a Hugging Face URL (e.g., 'https://huggingface.co/microsoft/DialoGPT-medium')

        Returns:
            str: The parsed model ID in the format 'namespace/repo_name' or 'repo_name'
        """
        # If it's already a simple model ID (no URL scheme), return as-is
        if not model_input.startswith(("http://", "https://")):
            return model_input

        # Parse the URL
        parsed = urlparse(model_input)

        # Check if it's a Hugging Face URL
        if parsed.netloc in ("huggingface.co", "www.huggingface.co"):
            # Extract the path and remove leading slash
            path = parsed.path.lstrip("/")

            # Remove any trailing parameters or fragments
            # The model ID should be in the format: namespace/repo_name or just repo_name
            model_id_match = re.match(r"^([^/]+/[^/?#]+|[^/?#]+)", path)
            if model_id_match:
                return model_id_match.group(1)

        # If we can't parse it, return the original input and let huggingface_hub handle the error
        return model_input

    def _get_download_statuses(self, model_id: str | None = None) -> list[ModelDownloadStatus]:
        """Get download statuses for a specific model or all models.

        Args:
            model_id: Optional model ID to get status for. If None, returns all statuses.

        Returns:
            list[ModelDownloadStatus]: List of download statuses
        """
        if model_id:
            # Get status for specific model
            status = self._read_model_download_status(model_id)
            return [status] if status else []
        # Get all download statuses
        return self._list_all_download_statuses()

    @handles(DeleteModelDownloadRequest)
    async def on_handle_delete_model_download_request(self, request: DeleteModelDownloadRequest) -> ResultPayload:
        """Handle model download status deletion requests asynchronously.

        This method removes download tracking records for a specific model
        from the local status files stored in the XDG data directory.
        If the model is currently downloading or failed, it also cancels
        the download task and deletes any cached model files.

        Args:
            request: The delete request containing model_id

        Returns:
            ResultPayload: Success result with deletion confirmation or failure with error details
        """
        model_id = request.model_id

        try:
            # Check current download status first
            download_status = await asyncio.to_thread(self._read_model_download_status, model_id)

            # Cancel active download process if it exists
            if model_id in self._download_processes:
                process = self._download_processes[model_id]
                await cancel_subprocess(process, f"download process for model '{model_id}'")
                del self._download_processes[model_id]

            # Cancel active download task if it exists
            if model_id in self._download_tasks:
                task = self._download_tasks[model_id]
                if not task.done():
                    task.cancel()
                    logger.debug("Cancelled active download task for model '%s'", model_id)
                del self._download_tasks[model_id]

            # Delete status file
            deleted_path = await asyncio.to_thread(self._delete_model_download_status, model_id)

            # Only delete cached model if it's not completed
            if download_status and download_status.status != "completed":
                try:
                    await asyncio.to_thread(self._delete_model, model_id)
                except FileNotFoundError:
                    logger.debug("No cached model files found for '%s'", model_id)

            result_details = f"Successfully deleted download status for model '{model_id}'"

            return DeleteModelDownloadResultSuccess(
                model_id=model_id,
                deleted_path=deleted_path,
                result_details=result_details,
            )

        except FileNotFoundError:
            error_msg = f"Download status for model '{model_id}' not found"
            return DeleteModelDownloadResultFailure(
                result_details=error_msg,
                exception=FileNotFoundError(error_msg),
            )

        except Exception as e:
            error_msg = f"Failed to delete download status for '{model_id}': {e}"
            return DeleteModelDownloadResultFailure(
                result_details=error_msg,
                exception=e,
            )

    def _delete_model_download_status(self, model_id: str) -> str:
        """Delete download status file for a specific model.

        Args:
            model_id: The model ID to remove download status for

        Returns:
            str: Path to the deleted status file

        Raises:
            FileNotFoundError: If the status file is not found
        """
        status_file = self._get_status_file_path(model_id)

        if not status_file.exists():
            msg = f"Download status file not found for model '{model_id}'"
            raise FileNotFoundError(msg)

        # TODO: Replace with DeleteFileRequest https://github.com/griptape-ai/griptape-nodes-engine/issues/3765
        status_file.unlink()
        return str(status_file)
