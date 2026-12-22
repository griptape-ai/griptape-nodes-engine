import base64
import binascii
import logging
import os
import threading
from functools import partial
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import anyio
import anyio.to_thread
import httpx2

from griptape_nodes.common.macro_parser import MacroSyntaxError, MacroVariables, ParsedMacro
from griptape_nodes.common.project_templates.situation import BuiltInSituation, SituationFilePolicy
from griptape_nodes.drivers.cloud_credentials import MISSING_CREDENTIAL_MESSAGE, resolve_cloud_credential
from griptape_nodes.drivers.storage import StorageBackend
from griptape_nodes.drivers.storage.griptape_cloud_storage_driver import GriptapeCloudStorageDriver
from griptape_nodes.drivers.storage.local_storage_driver import FileFingerprint, LocalStorageDriver
from griptape_nodes.files.path_utils import FilenameParts, canonicalize_expanded_for_identity, resolve_workspace_path
from griptape_nodes.retained_mode.engine import Engine, EngineScoped
from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete, ConfigChanged
from griptape_nodes.retained_mode.events.artifact_events import (
    GetPreviewForArtifactRequest,
    GetPreviewForArtifactResultFailure,
    GetPreviewForArtifactResultSuccess,
    PreviewGenerationPolicy,
)
from griptape_nodes.retained_mode.events.base_events import AppEvent
from griptape_nodes.retained_mode.events.os_events import ExistingFilePolicy
from griptape_nodes.retained_mode.events.project_events import (
    GetPathForMacroRequest,
    GetPathForMacroResultSuccess,
    GetSituationRequest,
    GetSituationResultSuccess,
    MacroPath,
)
from griptape_nodes.retained_mode.events.static_file_events import (
    CreateStaticFileDownloadUrlFromPathRequest,
    CreateStaticFileDownloadUrlFromPathResultSuccess,
    CreateStaticFileDownloadUrlRequest,
    CreateStaticFileDownloadUrlResultFailure,
    CreateStaticFileDownloadUrlResultSuccess,
    CreateStaticFileRequest,
    CreateStaticFileResultFailure,
    CreateStaticFileResultSuccess,
    CreateStaticFileUploadUrlRequest,
    CreateStaticFileUploadUrlResultFailure,
    CreateStaticFileUploadUrlResultSuccess,
    StaticFileChanged,
)
from griptape_nodes.retained_mode.file_metadata.sidecar_metadata import (
    SidecarContent,
    SituationMetadata,
    SituationPolicy,
)
from griptape_nodes.retained_mode.managers.config_manager import ConfigManager
from griptape_nodes.retained_mode.managers.event_manager import EventManager
from griptape_nodes.retained_mode.managers.secrets_manager import SecretsManager
from griptape_nodes.retained_mode.managers.settings import (
    DEFAULT_REFRESH_PREVIEWS_MAX_FILES,
    REFRESH_PREVIEWS_MAX_FILES_KEY,
    coerce_refresh_previews_max_files,
)
from griptape_nodes.retained_mode.managers.static_file_watcher import StaticFileWatcher, WatchedFileChange
from griptape_nodes.retained_mode.request_handlers import handles
from griptape_nodes.servers.static import (
    ORCHESTRATOR_STATIC_SERVER_BASE_URL_ENV,
    STATIC_SERVER_HOST,
    STATIC_SERVER_IDENTITY_PATH,
    STATIC_SERVER_PORT,
    STATIC_SERVER_URL,
    build_server_identity,
)
from griptape_nodes.utils.engine_dirs import engine_config_dir
from griptape_nodes.utils.url_utils import uri_to_path

if TYPE_CHECKING:
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

logger = logging.getLogger("griptape_nodes")

USER_CONFIG_PATH = engine_config_dir() / "griptape_nodes_config.json"


class ResolvedStaticFilePath(NamedTuple):
    """Resolved static file path and its write policy.

    Attributes:
        path: Absolute path where the static file should be written.
        policy: How to handle an existing file at that path.
        file_metadata: Situation context to pass to WriteFileRequest for sidecar generation.
        macro_path: The situation's macro with the same variables bound, index slot left open, so a
            CREATE_NEW write walks the macro's padded index (`foo_001.png`) instead of synthesizing
            `foo_1.png`. None when the out-of-workspace fallback replaced the macro's target.
    """

    path: Path
    policy: ExistingFilePolicy
    file_metadata: SidecarContent | None = None
    macro_path: MacroPath | None = None


class StaticFilePathFailure(NamedTuple):
    """Why a static file's situation path could not be resolved.

    Attributes:
        reason: Completes "Failed because ..." in the caller's message.
    """

    reason: str


class PreviewResolution(NamedTuple):
    """Outcome of resolving which file to serve for a preview-eligible request.

    Attributes:
        path_to_serve: The preview file when one was available or generated,
            otherwise the original file.
        artifact_metadata: Properties extracted from the source file header, when known.
        preview_failure_reason: Why the preview could not be served, when
            path_to_serve fell back to the original file despite a preview being
            requested. None when the preview was served or none was requested.
    """

    path_to_serve: Path
    artifact_metadata: dict | None = None
    preview_failure_reason: str | None = None


class WatchTarget(NamedTuple):
    """A local file to watch for a client, read before its URL was minted.

    Attributes:
        path: Absolute path of the file on disk.
        baseline: Its fingerprint before the preview was resolved and the URL minted, so a save
            landing in between still counts as a change.
    """

    path: Path
    baseline: FileFingerprint | None


REFRESH_PREVIEWS_ON_FILE_CHANGE_KEY = "refresh_previews_on_file_change"


class StaticFilesManager(EngineScoped):
    """A class to manage the creation and management of static files."""

    def __init__(
        self,
        config_manager: ConfigManager,
        secrets_manager: SecretsManager,
        event_manager: EventManager | None = None,
        *,
        engine: Engine | None = None,
    ) -> None:
        """Initialize the StaticFilesManager.

        Args:
            config_manager: The ConfigManager instance to use for accessing the workspace path.
            event_manager: The EventManager instance to use for event handling.
            secrets_manager: The SecretsManager instance to use for accessing secrets.
            engine: The owning Engine, used to resolve peer managers.
        """
        super().__init__(engine)
        self.config_manager = config_manager
        self.secrets_manager = secrets_manager

        self.storage_backend = config_manager.get_config_value("storage_backend", default=StorageBackend.LOCAL)

        # Where the workspace is served, resolved in on_app_initialization_complete. Staying None
        # until then is also what tells that handler it has not settled this yet, so a second
        # initialization pass in the same process keeps the first pass's answer.
        self._static_server_base_url: str | None = None
        # Set once on_app_initialization_complete has decided the URL -- including deciding there
        # is none (cloud storage). App-event listeners fan out as unordered concurrent tasks, so a
        # consumer that needs the answer waits on this instead of sampling mid-race. A
        # threading.Event because waiters and the resolver can sit on different event loops.
        self._base_url_settled = threading.Event()

        # Watches the local files clients mint URLs for, while the refresh_previews_on_file_change
        # setting is on. Its thread starts with the first watched file.
        self.file_watcher = StaticFileWatcher(on_change=self._on_watched_file_changed)

        # Seed the driver with any configured override so URLs built before initialization
        # completes still point at the tunnel or proxy fronting the host's server. The handler re-reads
        # it, so an override from a project activated after this manager was constructed counts.
        configured_base_url = self._configured_base_url()
        base_url = f"{configured_base_url}{STATIC_SERVER_URL}" if configured_base_url is not None else None

        match self.storage_backend:
            case StorageBackend.GTC:
                bucket_id = secrets_manager.get_secret("GT_CLOUD_BUCKET_ID", should_error_on_not_found=False)

                cloud_credential = resolve_cloud_credential(secrets_manager)

                if not bucket_id:
                    logger.warning(
                        "GT_CLOUD_BUCKET_ID secret is not available, falling back to local storage. Run `gtn init` to set it up."
                    )
                    self._storage_driver = LocalStorageDriver(config_manager, self.engine.os_manager, base_url=base_url)
                elif not cloud_credential:
                    # Without this the driver would send "Bearer None" and every
                    # upload would fail with an opaque 401 instead of naming the
                    # missing credential at boot.
                    logger.warning(
                        "Falling back to local storage because %s",
                        MISSING_CREDENTIAL_MESSAGE,
                    )
                    self._storage_driver = LocalStorageDriver(config_manager, self.engine.os_manager, base_url=base_url)
                else:
                    static_files_directory = config_manager.get_config_value(
                        "static_files_directory", default="staticfiles"
                    )
                    self._storage_driver = GriptapeCloudStorageDriver(
                        config_manager,
                        bucket_id=bucket_id,
                        api_key=cloud_credential,
                        static_files_directory=static_files_directory,
                    )
            case StorageBackend.LOCAL:
                self._storage_driver = LocalStorageDriver(config_manager, self.engine.os_manager, base_url=base_url)
            case _:
                msg = f"Invalid storage backend: {self.storage_backend}"
                raise ValueError(msg)

        if event_manager is not None:
            event_manager.register_request_handlers(self)
            event_manager.add_listener_to_app_event(
                AppInitializationComplete,
                self.on_app_initialization_complete,
            )
            event_manager.add_listener_to_app_event(ConfigChanged, self._on_config_changed)

    @property
    def storage_driver(self) -> LocalStorageDriver | GriptapeCloudStorageDriver:
        """The storage driver, carrying the current Griptape Cloud credential when it uses one: a session credential renews."""
        driver = self._storage_driver
        if isinstance(driver, GriptapeCloudStorageDriver):
            driver.api_key = resolve_cloud_credential(self.secrets_manager)
        return driver

    @storage_driver.setter
    def storage_driver(self, driver: LocalStorageDriver | GriptapeCloudStorageDriver) -> None:
        self._storage_driver = driver

    @property
    def static_server_base_url(self) -> str:
        """Base URL of the static server serving this workspace.

        Resolved during ``on_app_initialization_complete`` from the server the host process
        reports, or where that server listens by default when none is reported. Reading it
        before that event fires is a startup-ordering bug.
        """
        if self._static_server_base_url is None:
            msg = "static_server_base_url accessed before on_app_initialization_complete resolved it."
            raise RuntimeError(msg)
        return self._static_server_base_url

    @property
    def static_server_base_url_settled(self) -> bool:
        """Whether initialization has decided the URL yet, including deciding there is none.

        Lets a caller skip the wait when the answer is already in, and tell "decided: no server"
        apart from "never decided" afterwards -- two states that want different diagnostics.

        Pair it with ``wait_for_static_server_base_url(0)``, NOT with ``static_server_base_url``:
        that property raises when the decision was "no server", which is the very case this
        distinguishes.
        """
        return self._base_url_settled.is_set()

    def wait_for_static_server_base_url(self, timeout_s: float) -> str | None:
        """Block until initialization has decided the URL, then return it (None means "no server").

        The deciding listener and a consumer needing its answer run as unordered sibling tasks in
        the AppInitializationComplete fan-out, so sampling the property from another listener's
        call chain is a race. Waiting on the decision makes the ordering structural. Blocking by
        design: call it off-loop (``asyncio.to_thread``) from async code.

        Returns None when initialization decided no server will exist here -- cloud storage serves
        assets itself, or resolution raised -- and also when nothing decided within the bound. Both
        mean "spawn without a URL", but they are different failures: read
        ``static_server_base_url_settled`` to tell them apart, as the spawn path does to pick which
        of two warnings to emit.
        """
        self._base_url_settled.wait(timeout_s)
        return self._static_server_base_url

    async def _generate_preview_if_needed(
        self, file_path: Path, workflow: "WorkflowRuntime | None", source_macro_path: MacroPath | None = None
    ) -> PreviewResolution:
        """Generate preview for a file if needed, in the preview folder of `workflow`.

        Serves the preview when one is available or can be generated; otherwise falls
        back to the original file and says why in preview_failure_reason.

        Args:
            file_path: Path to the original file
            workflow: The workflow whose preview folder the preview goes in, or None
            source_macro_path: The original macro form of file_path, when known. Used
                for the preview request so the generated metadata records the portable
                macro template; without it the resolved absolute path is wrapped as a
                degenerate single-segment macro.

        Returns:
            PreviewResolution naming the file to serve, any extracted source metadata,
            and the failure reason when the preview could not be served.
        """
        extension = file_path.suffix.lstrip(".").lower()
        if not extension:
            return PreviewResolution(path_to_serve=file_path)

        registry = self.engine.artifact_manager._registry
        provider_classes = registry.get_provider_classes_by_format(extension)
        if not provider_classes:
            # Not a failure: formats without a provider (e.g. text) have no previews.
            logger.debug("Skipping preview for unsupported file format: %s", file_path)
            return PreviewResolution(path_to_serve=file_path)

        provider_name = provider_classes[0].get_friendly_name()

        if source_macro_path is not None:
            macro_path = source_macro_path
        else:
            macro_path = MacroPath(ParsedMacro(str(file_path)), {})

        result = await self.engine.artifact_manager.get_preview_for_artifact_in(
            workflow,
            GetPreviewForArtifactRequest(
                macro_path=macro_path,
                artifact_provider_name=provider_name,
                preview_generation_policy=PreviewGenerationPolicy.ONLY_IF_STALE,
                # DEBUG on the inner request so the failure logs once, here, at the
                # layer that knows it is falling back to the original file.
                failure_log_level=logging.DEBUG,
            ),
        )

        if not isinstance(result, GetPreviewForArtifactResultSuccess) or not isinstance(result.paths_to_preview, str):
            failure_reason = str(result.result_details)
            # A vanished source is routine (outputs cleaned up between runs) and
            # fires once per component displaying the artifact — nobody can act
            # on it, so it stays at DEBUG. Everything else (provider error,
            # failed write) is worth an operator's attention.
            source_file_missing = isinstance(result, GetPreviewForArtifactResultFailure) and result.source_file_missing
            fallback_log_level = logging.DEBUG if source_file_missing else logging.WARNING
            logger.log(
                fallback_log_level,
                "Preview unavailable for %s; serving the original file instead. Reason: %s",
                file_path,
                failure_reason,
            )
            return PreviewResolution(path_to_serve=file_path, preview_failure_reason=failure_reason)

        preview_path = Path(result.paths_to_preview)
        logger.debug("Serving preview for %s -> %s", file_path, preview_path)
        return PreviewResolution(path_to_serve=preview_path, artifact_metadata=result.artifact_metadata)

    @handles(CreateStaticFileRequest)
    def on_handle_create_static_file_request(
        self,
        request: CreateStaticFileRequest,
        workflow: "WorkflowRuntime | None" = None,
    ) -> CreateStaticFileResultSuccess | CreateStaticFileResultFailure:
        file_name = request.file_name

        try:
            content_bytes = base64.b64decode(request.content)
        except (binascii.Error, ValueError) as e:
            msg = f"Failed to decode base64 content for file {file_name}: {e}"
            return CreateStaticFileResultFailure(error=msg, result_details=msg)

        try:
            url = self.save_static_file_in(workflow, content_bytes, file_name)
        except Exception as e:
            msg = f"Failed to create static file for file {file_name}: {e}"
            return CreateStaticFileResultFailure(error=msg, result_details=msg)

        return CreateStaticFileResultSuccess(url=url, result_details=f"Successfully created static file: {url}")

    @handles(CreateStaticFileUploadUrlRequest)
    def on_handle_create_static_file_upload_url_request(
        self,
        request: CreateStaticFileUploadUrlRequest,
        workflow: "WorkflowRuntime | None" = None,
    ) -> CreateStaticFileUploadUrlResultSuccess | CreateStaticFileUploadUrlResultFailure:
        """Handle the request to create a presigned URL for uploading a static file.

        Args:
            request: The request object containing the file name.
            workflow: The workflow the situation's `{workflow_dir}` resolves for, or None.

        Returns:
            A result object indicating success or failure.
        """
        file_name = request.file_name
        situation_name = request.situation_name

        resolved = self._resolve_static_file_path(workflow, file_name, situation_name)
        if isinstance(resolved, StaticFilePathFailure):
            msg = f"Attempted to create upload URL for '{file_name}'. Failed because {resolved.reason}."
            return CreateStaticFileUploadUrlResultFailure(error=msg, result_details=msg)

        driver = self.storage_driver
        try:
            response = driver.create_signed_upload_url(
                resolved.path,
                resolved.policy,
                file_metadata=resolved.file_metadata,
                macro_path=resolved.macro_path,
                workflow=workflow,
            )
        except FileExistsError as e:
            # The driver's claim write failed (collision under the fail policy, permissions, ...);
            # `e` is the file writer's complete artist-readable sentence, so pass it through as-is.
            msg = str(e)
            return CreateStaticFileUploadUrlResultFailure(error=msg, result_details=msg)
        except Exception as e:
            msg = f"Failed to create presigned URL for file {file_name}: {e}"
            return CreateStaticFileUploadUrlResultFailure(error=msg, result_details=msg)

        return CreateStaticFileUploadUrlResultSuccess(
            url=response["url"],
            headers=response["headers"],
            method=response["method"],
            file_url=driver.get_asset_url(Path(response["file_path"])),
            result_details="Successfully created static file upload URL",
        )

    @handles(CreateStaticFileDownloadUrlRequest)
    def on_handle_create_static_file_download_url_request(
        self,
        request: CreateStaticFileDownloadUrlRequest,
        workflow: "WorkflowRuntime | None" = None,
    ) -> CreateStaticFileDownloadUrlResultSuccess | CreateStaticFileDownloadUrlResultFailure:
        """Handle the request to create a presigned URL for downloading a static file from the staticfiles directory.

        Args:
            request: The request object containing the file name.
            workflow: The workflow the situation's `{workflow_dir}` resolves for, or None.

        Returns:
            A result object indicating success or failure.
        """
        situation_name = request.situation_name
        resolved = self._resolve_static_file_path(workflow, request.file_name, situation_name)
        if isinstance(resolved, StaticFilePathFailure):
            msg = f"Attempted to create download URL for '{request.file_name}'. Failed because {resolved.reason}."
            return CreateStaticFileDownloadUrlResultFailure(error=msg, result_details=msg)

        driver = self.storage_driver
        try:
            url = driver.create_signed_download_url(resolved.path)
        except Exception as e:
            msg = f"Failed to create presigned URL for file {request.file_name}: {e}"
            return CreateStaticFileDownloadUrlResultFailure(error=msg, result_details=msg)

        return CreateStaticFileDownloadUrlResultSuccess(
            url=url,
            file_url=driver.get_asset_url(resolved.path),
            result_details="Successfully created static file download URL",
        )

    def _create_cloud_storage_driver(self, bucket_id: str) -> GriptapeCloudStorageDriver | None:
        """Create a GriptapeCloudStorageDriver instance for the given bucket_id.

        Args:
            bucket_id: The bucket ID to use

        Returns:
            GriptapeCloudStorageDriver instance if a credential is available, None otherwise
        """
        api_key = resolve_cloud_credential(self.secrets_manager)

        if not api_key:
            return None

        static_files_directory = self.config_manager.get_config_value("static_files_directory", default="staticfiles")

        return GriptapeCloudStorageDriver(
            self.config_manager,
            bucket_id=bucket_id,
            api_key=api_key,
            static_files_directory=static_files_directory,
        )

    async def _extract_metadata_only(self, file_path: Path) -> dict | None:
        """Extract artifact metadata for a file without generating a preview.

        Returns None if the file is not a local file, no provider supports the
        format, or extraction fails -- serving the download URL must never fail
        because metadata could not be read.

        Args:
            file_path: Path to the original file, as handed to the storage driver.

        Returns:
            Extracted metadata dict or None.
        """
        # Probe the same file the local driver will serve: workspace-relative paths are a
        # documented request shape, and the raw path would resolve against the process
        # CWD instead. Cloud URLs arrive here as Path("https:/...") and fail the
        # is_file check -- providers can only probe local files. Under the GTC storage
        # backend the probe reads the local workspace copy, mirroring how preview
        # generation already behaves there.
        probe_path = resolve_workspace_path(file_path, self.config_manager.workspace_path)
        if not await anyio.Path(probe_path).is_file():
            logger.debug("Skipping metadata extraction for non-local file: %s", probe_path)
            return None

        try:
            return await self.engine.artifact_manager.extract_artifact_metadata(str(probe_path))
        except Exception as e:
            logger.warning("Metadata extraction failed for %s: %s", probe_path, e)
            return None

    async def _resolve_preview_path(
        self,
        file_path: Path,
        workflow: "WorkflowRuntime | None",
        *,
        preview: bool,
        metadata_only: bool = False,
        source_macro_path: MacroPath | None = None,
    ) -> PreviewResolution:
        """Return the path to serve and any source metadata, generating a preview when requested.

        Args:
            file_path: Path to the original file.
            workflow: The workflow whose preview folder a generated preview goes in, or None.
            preview: Whether to generate and serve a preview.
            metadata_only: When True, extract metadata without generating a preview. The
                returned path is always the original file. Takes precedence over preview.
            source_macro_path: The original macro form of file_path, when the request
                supplied one. Passed through so preview metadata records the portable
                template instead of this machine's resolved absolute path.

        Returns:
            PreviewResolution naming the file to serve, any extracted source metadata,
            and the failure reason when a requested preview could not be served.
        """
        if metadata_only:
            artifact_metadata = await self._extract_metadata_only(file_path)
            return PreviewResolution(path_to_serve=file_path, artifact_metadata=artifact_metadata)
        if not preview:
            logger.debug("Serving full image for %s", file_path)
            return PreviewResolution(path_to_serve=file_path)
        try:
            resolution = await self._generate_preview_if_needed(
                file_path, workflow, source_macro_path=source_macro_path
            )
        except Exception as e:
            logger.warning("Preview generation failed for %s, using original: %s", file_path, e)
            return PreviewResolution(path_to_serve=file_path, preview_failure_reason=str(e))
        if resolution.path_to_serve == file_path and resolution.preview_failure_reason is None:
            logger.debug("Serving full image (no thumbnail available) for %s", file_path)
        return resolution

    @handles(CreateStaticFileDownloadUrlFromPathRequest)
    async def on_handle_create_static_file_download_url_from_path_request(
        self,
        request: CreateStaticFileDownloadUrlFromPathRequest,
        workflow: "WorkflowRuntime | None" = None,
    ) -> CreateStaticFileDownloadUrlFromPathResultSuccess | CreateStaticFileDownloadUrlResultFailure:
        """Handle request to create download URL from arbitrary file path.

        Args:
            request: Request containing file_path and preview parameters.
            workflow: The workflow a macro path and a generated preview resolve for, or None.

        Returns:
            Result with download URL or failure message.
        """
        file_path = request.file_path
        logger.debug(
            "CreateStaticFileDownloadUrlFromPath: file_path=%s, preview=%s, metadata_only=%s",
            file_path,
            request.preview,
            request.metadata_only,
        )

        # Resolve macro paths (e.g. "{outputs}/file.png") before further processing
        try:
            parsed = ParsedMacro(file_path)
        except MacroSyntaxError as e:
            msg = f"Attempted to create download URL. Failed with file_path='{file_path}' because the path has invalid macro syntax: {e}"
            return CreateStaticFileDownloadUrlResultFailure(error=msg, result_details=msg)

        # Keep the original macro form alongside the resolved path: preview metadata
        # records the macro template, and handing it a resolved absolute path bakes a
        # machine-specific path into a file that lives inside the project.
        source_macro_path: MacroPath | None = None
        if parsed.get_variables():
            resolve_result = self.engine.project_manager.get_path_for_macro_in(
                workflow, GetPathForMacroRequest(parsed_macro=parsed, variables=request.macro_variables)
            )
            if not isinstance(resolve_result, GetPathForMacroResultSuccess):
                msg = f"Attempted to create download URL. Failed with file_path='{file_path}' because macro resolution failed: {resolve_result.result_details}"
                return CreateStaticFileDownloadUrlResultFailure(error=msg, result_details=msg)
            source_macro_path = MacroPath(parsed, request.macro_variables)
            file_path = str(resolve_result.absolute_path)

        # Detect if this is a Griptape Cloud URL and extract bucket_id
        bucket_id = GriptapeCloudStorageDriver.extract_bucket_id_from_url(file_path)

        if bucket_id is not None:
            driver = self._create_cloud_storage_driver(bucket_id)
            if driver is None:
                msg = f"Attempted to create download URL for Griptape Cloud file. Failed with file_path='{file_path}' because {MISSING_CREDENTIAL_MESSAGE}"
                return CreateStaticFileDownloadUrlResultFailure(error=msg, result_details=msg)

            # For cloud URLs, pass the full URL to the driver
            file_path_for_driver = Path(file_path)
        else:
            driver = self.storage_driver
            # For local paths, convert URI to path
            file_path_for_driver = Path(uri_to_path(file_path))

        watch_target: WatchTarget | None = None
        if bucket_id is None:
            watch_target = await self._watch_target(file_path_for_driver)

        # If preview requested, generate preview and get preview path + artifact metadata.
        # If metadata_only requested, extract metadata without generating a preview.
        resolution = await self._resolve_preview_path(
            file_path_for_driver,
            workflow,
            preview=request.preview,
            metadata_only=request.metadata_only,
            source_macro_path=source_macro_path,
        )

        try:
            url = driver.create_signed_download_url(resolution.path_to_serve)
        except Exception as e:
            msg = f"Failed to create presigned URL for file {file_path}: {e}"
            return CreateStaticFileDownloadUrlResultFailure(error=msg, result_details=msg)

        if watch_target is not None:
            # On a worker thread, like the stat in _watch_target, so the engine's loop never waits.
            watch_file = partial(
                self.file_watcher.watch_file, watch_target.path, request.file_path, baseline=watch_target.baseline
            )
            await anyio.to_thread.run_sync(watch_file)

        return CreateStaticFileDownloadUrlFromPathResultSuccess(
            url=url,
            file_url=driver.get_asset_url(file_path_for_driver),
            artifact_metadata=resolution.artifact_metadata,
            preview_failure_reason=resolution.preview_failure_reason,
            result_details="Successfully created static file download URL",
        )

    async def _watch_target(self, file_path: Path) -> WatchTarget | None:
        """The local file to watch for this request and its fingerprint now, or None to watch nothing.

        Called before the preview is resolved and the URL minted. Reading the baseline afterwards
        would take a save landing in between as the starting point, and it would never be reported.

        Args:
            file_path: The path handed to the storage driver, possibly workspace-relative.
        """
        # Under cloud storage, the client's URL points at the uploaded copy, not this file.
        if not isinstance(self._storage_driver, LocalStorageDriver):
            return None
        # Workers mint URLs for their own nodes. The orchestrator is the process the editor talks to.
        if self.engine.library_manager.is_worker:
            return None
        if not self._refresh_previews_on_file_change():
            return None
        # ConfigChanged covers edits while running. A limit set in a config file before the engine
        # started never sends one, so apply the current value here too.
        self.file_watcher.set_max_files(self._refresh_previews_max_files())
        local_path = resolve_workspace_path(file_path, self.config_manager.workspace_path)
        if not await anyio.Path(local_path).is_file():
            return None

        # On a worker thread: a stat can take seconds on a network drive.
        baseline = await anyio.to_thread.run_sync(StaticFileWatcher.read_fingerprint, local_path)
        return WatchTarget(path=local_path, baseline=baseline)

    def _on_config_changed(self, payload: ConfigChanged) -> None:
        # An empty key means the whole config was replaced.
        if payload.key not in ("", REFRESH_PREVIEWS_ON_FILE_CHANGE_KEY, REFRESH_PREVIEWS_MAX_FILES_KEY):
            return
        if not self._refresh_previews_on_file_change():
            # Stop watching now, so turning the setting off sheds the load right away.
            self.file_watcher.clear()
            return
        self.file_watcher.set_max_files(self._refresh_previews_max_files())

    def _on_watched_file_changed(self, change: WatchedFileChange) -> None:
        # A change can be detected just before the watcher is cleared for the setting turning off.
        if not self._refresh_previews_on_file_change():
            return
        # Runs on the watcher's thread. put_event hands the event to the engine's loop.
        payload = StaticFileChanged(file_path=str(change.path), requested_file_paths=change.requested_file_paths)
        self.engine.event_manager.put_event(AppEvent(payload=payload))

    def _refresh_previews_on_file_change(self) -> bool:
        return self.config_manager.get_config_value(REFRESH_PREVIEWS_ON_FILE_CHANGE_KEY, default=True, cast_type=bool)

    def _refresh_previews_max_files(self) -> int:
        # Read without cast_type, which raises on a non-number. The merged config keeps raw values,
        # so apply the same rule as the Settings validator here.
        value = self.config_manager.get_config_value(
            REFRESH_PREVIEWS_MAX_FILES_KEY, default=DEFAULT_REFRESH_PREVIEWS_MAX_FILES
        )
        return coerce_refresh_previews_max_files(value)

    def on_app_initialization_complete(self, payload: AppInitializationComplete) -> None:
        # try/finally rather than settling per branch: whatever resolution reached before raising
        # is what there is going to be, so waking waiters immediately beats making them sit out a
        # full timeout on an initialization that already failed.
        try:
            self._resolve_static_server(payload)
        finally:
            self._base_url_settled.set()

    def _resolve_static_server(self, payload: AppInitializationComplete) -> None:
        if not isinstance(self._storage_driver, LocalStorageDriver):
            return

        base_url_before = self._static_server_base_url

        # The env var outranks the payload: a parent that set it serves the shared workspace on a
        # port outliving this process. Gated on being a worker, because anywhere else the variable is
        # a leaked shell export and adopting it would point every asset URL at an address nothing
        # here controls. Read from the payload, not the engine-level worker flag, which another
        # listener for this same event sets concurrently.
        if payload.is_worker and os.getenv(ORCHESTRATOR_STATIC_SERVER_BASE_URL_ENV):
            adopted = os.environ[ORCHESTRATOR_STATIC_SERVER_BASE_URL_ENV].rstrip("/")
            self._static_server_base_url = adopted
            logger.debug("Adopted the orchestrator's static server at %s", adopted)
        elif payload.static_server_base_url is not None:
            # The host process serves this workspace and told us where.
            self._static_server_base_url = payload.static_server_base_url.rstrip("/")
            logger.debug("Using host-provided static server at %s", self._static_server_base_url)
        elif self._static_server_base_url is not None:
            # Initialization can complete more than once per process: a workflow executor
            # broadcasts it for its own run. Where the workspace is served is already settled.
            logger.debug("Static server already settled at %s", self._static_server_base_url)
        else:
            # No host reported a server, e.g. a workflow run outside the app. The engine serves
            # nothing itself, so point at a configured override or where the app's server listens
            # by default. URLs then load whenever that server runs.
            configured_base_url = self._configured_base_url()
            if configured_base_url is None:
                self._static_server_base_url = f"http://{STATIC_SERVER_HOST}:{STATIC_SERVER_PORT}"
            else:
                self._static_server_base_url = configured_base_url
            logger.debug("No host reported a static server; assuming %s", self._static_server_base_url)

        self._storage_driver.base_url = f"{self._static_server_base_url}{STATIC_SERVER_URL}"

        # Every asset URL this engine mints from now on carries the adopted address, so make sure
        # the server answering there actually serves this workspace. On a thread because this
        # runs inside the AppInitializationComplete fan-out, which must not wait on HTTP.
        # Not on a worker: its URL is for the artist's browser, and from a worker on another
        # computer `localhost` reaches that computer's own server. The orchestrator checks it.
        if self._static_server_base_url != base_url_before and not payload.is_worker:
            threading.Thread(
                target=self._verify_static_server_identity,
                args=(self._static_server_base_url,),
                daemon=True,
                name="static-server-identity-check",
            ).start()

    def _verify_static_server_identity(self, base_url: str) -> None:
        """Warn when the server at `base_url` serves a different workspace than this engine.

        When two engines run at once, the static server port belongs to whichever bound it first,
        and a configured `static_server_base_url` can point minted URLs at the other engine's
        server. Every image and preview then 404s with nothing in the editor saying why. This
        check turns that silence into a warning naming both workspaces.

        Diagnosis only: the adopted URL stays either way. Anything short of a mismatch answer --
        nothing listening yet (a standalone run mints URLs before any server starts), an older app
        without the endpoint, a non-JSON or non-identity reply from an unrelated program squatting
        the port -- is indistinguishable from a setup that works later, so those log at debug.

        Args:
            base_url: The static server base URL this engine just adopted.
        """
        served_workspace = self._served_workspace_at(base_url)
        if served_workspace is None:
            return

        # Canonicalize the served path as an ALREADY-EXPANDED value: a companion server sends it
        # canonicalized, and running the full canonicalizer again would expand `~` or `$NAME`
        # inside a real directory name and false-alarm. The engine's own side is raw config, so
        # it goes through the same builder the server uses. The guard keeps a bad path on the
        # quiet path the docstring promises: an embedded NUL raises ValueError, and on
        # Python 3.12 resolve() turns a symlink loop into RuntimeError rather than OSError.
        try:
            served_identity = str(canonicalize_expanded_for_identity(Path(served_workspace)))
            engine_identity = build_server_identity(self.config_manager.workspace_path)["workspace_directory"]
        except (ValueError, OSError, RuntimeError):
            logger.debug("A workspace path in the identity check for %s did not resolve; skipping it.", base_url)
            return
        if served_identity == engine_identity:
            logger.debug("The static server at %s serves this engine's workspace.", base_url)
            return

        # Whatever branch adopted the URL -- the host payload (an app that read the setting
        # itself), or the engine's own fallback -- when it matches the setting, the setting
        # names this address. Clearing it fixes the case where an app advertised it, and does
        # nothing in the engine's own fallback; those are indistinguishable here, so the remedy
        # offers both actions.
        if self._configured_base_url() == base_url:
            remedy = (
                "Close the other engine, give each engine its own ports, or clear the "
                '"Static Server Base URL" setting so the address is chosen automatically, '
                "then restart."
            )
        else:
            remedy = "Close the other engine, or give each engine its own ports, then restart."
        logger.warning(
            "Files and images may not load in the editor: the server at %s reports a different "
            "workspace (%s) than this engine's workspace (%s). This usually means another engine "
            "or app is using that address. %s",
            base_url,
            served_workspace,
            engine_identity,
            remedy,
        )

    def _served_workspace_at(self, base_url: str) -> str | None:
        """The workspace the server at `base_url` reports serving, or None when it can't say.

        Every None is an inconclusive answer, logged at debug per `_verify_static_server_identity`:
        nothing listening, an app without the endpoint (404), a non-JSON or non-identity reply, or
        an identity reply without a usable `workspace_directory`.

        Args:
            base_url: The static server base URL to ask.
        """
        identity_url = f"{base_url}{STATIC_SERVER_IDENTITY_PATH}"
        try:
            response = httpx2.get(identity_url, timeout=2.0)
        except (httpx2.HTTPError, httpx2.InvalidURL, ImportError, OSError, ValueError) as e:
            # Beyond HTTPError: a malformed configured URL, a SOCKS proxy without `socksio`, and an
            # unreadable SSL_CERT_FILE or unsupported proxy URL all raise before any request is sent.
            logger.debug("Could not ask %s which workspace it serves (%s); skipping the check.", identity_url, e)
            return None
        if response.status_code != HTTPStatus.OK:
            logger.debug(
                "The static server at %s does not support the identity check (HTTP %s); skipping it.",
                base_url,
                response.status_code,
            )
            return None
        try:
            identity = response.json()
        except ValueError:
            logger.debug("The server at %s did not answer the identity check with JSON; skipping it.", base_url)
            return None
        if not isinstance(identity, dict):
            logger.debug("The server at %s answered the identity check with non-identity JSON; skipping it.", base_url)
            return None
        served_workspace = identity.get("workspace_directory")
        if not isinstance(served_workspace, str) or not served_workspace:
            # A 200 JSON object without the field is some other program's reply, not a mismatch.
            logger.debug("The server at %s answered the identity check without a workspace; skipping it.", base_url)
            return None
        return served_workspace

    def _configured_base_url(self) -> str | None:
        """Return the configured static server base URL, normalized, or None when unset.

        A configured value means a tunnel or reverse proxy fronts the host's server, so it is
        what gets advertised rather than the address that server binds to.
        """
        configured_base_url = self.config_manager.get_config_value("static_server_base_url")
        # The merged config keeps raw values (see _refresh_previews_max_files), so a non-string
        # here is malformed config, read as unset rather than raised on -- this runs both at
        # adoption and on the identity-check thread, where a traceback would eat the warning.
        if not isinstance(configured_base_url, str):
            return None
        return configured_base_url.rstrip("/")

    def save_static_file(
        self,
        data: bytes,
        file_name: str,
        existing_file_policy: ExistingFilePolicy | None = None,
        *,
        skip_metadata_injection: bool = False,
    ) -> str:
        """Save a static file for the workflow the caller is bound to; see `save_static_file_in`.

        Edge method for node library code, which is not handed a workflow.
        """
        return self.save_static_file_in(
            self.engine.current_workflow_or_none(),
            data,
            file_name,
            existing_file_policy,
            skip_metadata_injection=skip_metadata_injection,
        )

    def save_static_file_in(
        self,
        workflow: "WorkflowRuntime | None",
        data: bytes,
        file_name: str,
        existing_file_policy: ExistingFilePolicy | None = None,
        *,
        skip_metadata_injection: bool = False,
    ) -> str:
        """Saves a static file to the workspace directory, at the `save_static_file` situation's path for `workflow`.

        This is used to save files that are generated by the node, such as images or other artifacts.

        Args:
            workflow: The workflow the situation's `{workflow_dir}` resolves for, or None.
            data: The file data to save.
            file_name: The name of the file to save.
            existing_file_policy: How to handle existing files. When None, uses the policy from the
                save_static_file situation.
                - OVERWRITE: Replace existing file content
                - CREATE_NEW: Keep existing files; the new name follows the situation macro's index
                  slot (file_001.txt with the default template; file_1.txt when the macro has none)
                - FAIL: Raise FileExistsError if file exists
            skip_metadata_injection: If True, skip automatic workflow metadata injection.

        Returns:
            The URL of the saved file for UI display (with cache-busting). Note: the actual filename
            may differ from the requested file_name when using CREATE_NEW policy.

        Raises:
            FileExistsError: When existing_file_policy is FAIL and file already exists.
            RuntimeError: If the save_static_file situation's path cannot be resolved, or if the file write fails.
        """
        resolved = self._resolve_static_file_path(workflow, file_name)
        if isinstance(resolved, StaticFilePathFailure):
            msg = f"Attempted to save static file '{file_name}'. Failed because {resolved.reason}."
            raise RuntimeError(msg)  # noqa: TRY004

        if existing_file_policy is None:
            effective_policy = resolved.policy
        else:
            effective_policy = existing_file_policy

        return self._save_to_storage(
            resolved.path,
            data,
            effective_policy,
            skip_metadata_injection=skip_metadata_injection,
            file_metadata=resolved.file_metadata,
            macro_path=resolved.macro_path,
            workflow=workflow,
        )

    def save_workspace_static_file(
        self,
        data: bytes,
        file_name: str,
        existing_file_policy: ExistingFilePolicy,
        *,
        skip_metadata_injection: bool = False,
    ) -> str:
        """Save a file in the workspace's static files folder, whatever workflow is open, and return its URL.

        For output that belongs to the engine rather than to a workflow, such as a diagnostics bundle.
        Skips the `save_static_file` situation, whose path is the workflow's folder.

        Raises:
            FileExistsError: When existing_file_policy is FAIL and file already exists.
            RuntimeError: If the file write fails.
        """
        static_files_dir = self.config_manager.get_config_value("static_files_directory", default="staticfiles")
        return self._save_to_storage(
            Path(static_files_dir) / file_name,
            data,
            existing_file_policy,
            skip_metadata_injection=skip_metadata_injection,
            file_metadata=None,
            macro_path=None,
            workflow=None,
        )

    def _save_to_storage(  # noqa: PLR0913
        self,
        file_path: Path,
        data: bytes,
        existing_file_policy: ExistingFilePolicy,
        *,
        skip_metadata_injection: bool,
        file_metadata: SidecarContent | None,
        macro_path: MacroPath | None,
        workflow: "WorkflowRuntime | None",
    ) -> str:
        """Write `data` through the storage driver at `file_path` and return a download URL for what it wrote.

        Raises:
            FileExistsError: When existing_file_policy is FAIL and file already exists.
            RuntimeError: If the file write fails.
        """
        driver = self.storage_driver
        try:
            saved_path = driver.save_file(
                file_path,
                data,
                existing_file_policy,
                skip_metadata_injection=skip_metadata_injection,
                file_metadata=file_metadata,
                macro_path=macro_path,
                workflow=workflow,
            )
        except FileExistsError:
            raise
        except Exception as e:
            msg = f"Failed to save static file {file_path.name}: {e}"
            raise RuntimeError(msg) from e
        return driver.create_signed_download_url(Path(saved_path))

    def _resolve_static_file_path(
        self,
        workflow: "WorkflowRuntime | None",
        file_name: str,
        situation_name: str = BuiltInSituation.SAVE_STATIC_FILE,
    ) -> ResolvedStaticFilePath | StaticFilePathFailure:
        """Resolve the file path for a static file using the given situation, for `workflow`.

        Args:
            workflow: The workflow the situation's `{workflow_dir}` resolves for, or None.
            file_name: The name of the file (e.g., "output.png").
            situation_name: The situation to use for path resolution. Defaults to
                ``save_static_file``.

        Returns:
            ResolvedStaticFilePath if situation resolution succeeds, or StaticFilePathFailure saying why not.
        """
        situation_result = self.engine.handle_request(GetSituationRequest(situation_name=situation_name))
        if not isinstance(situation_result, GetSituationResultSuccess):
            return StaticFilePathFailure(
                reason=f"the project template is missing the '{situation_name}' situation",
            )

        situation = situation_result.situation

        parts = FilenameParts.from_filename(file_name)

        try:
            parsed_macro = ParsedMacro(situation.macro)
        except MacroSyntaxError as e:
            return StaticFilePathFailure(
                reason=f"the '{situation_name}' situation's path '{situation.macro}' is not valid: {e}",
            )

        # One dict feeds the resolver, the forwarded MacroPath, and the sidecar metadata,
        # so the three can't drift apart.
        variables: MacroVariables = {"file_name_base": parts.stem, "file_extension": parts.extension}
        macro_result = self.engine.project_manager.get_path_for_macro_in(
            workflow,
            GetPathForMacroRequest(
                parsed_macro=parsed_macro,
                variables=variables,
            ),
        )
        if not isinstance(macro_result, GetPathForMacroResultSuccess):
            # The resolver's own message names the cause, such as a `{workflow_dir}` with no workflow.
            return StaticFilePathFailure(
                reason=f"the '{situation_name}' situation's path could not be resolved. {macro_result.result_details}",
            )

        workspace_dir = self.config_manager.workspace_path
        try:
            # Resolve both sides to ensure drive letters match on Windows (drive-relative vs absolute paths).
            workspace_relative_path = macro_result.absolute_path.resolve().relative_to(workspace_dir.resolve())
        except ValueError:
            static_files_dir = self.config_manager.get_config_value("static_files_directory", default="staticfiles")
            workspace_relative_path = Path(static_files_dir) / file_name
            # The macro's target was replaced, so the macro no longer describes the write.
            macro_path = None
            logger.warning(
                "Resolved %s situation path %s is outside workspace %s. "
                "Falling back to workspace staticfiles directory: %s",
                situation_name,
                macro_result.absolute_path,
                workspace_dir,
                workspace_relative_path,
            )
        else:
            macro_path = MacroPath(parsed_macro=parsed_macro, variables=variables)

        policy = self._map_situation_policy(situation.policy.on_collision)
        metadata = SidecarContent(
            situation=SituationMetadata(
                name=situation_name,
                macro=situation.macro,
                policy=SituationPolicy(
                    on_collision=situation.policy.on_collision,
                    create_dirs=situation.policy.create_dirs,
                ),
                variables={k: str(v) for k, v in variables.items()},
            ),
        )
        return ResolvedStaticFilePath(
            path=workspace_relative_path, policy=policy, file_metadata=metadata, macro_path=macro_path
        )

    @staticmethod
    def _map_situation_policy(situation_policy: SituationFilePolicy) -> ExistingFilePolicy:
        """Map a SituationFilePolicy to an ExistingFilePolicy.

        Args:
            situation_policy: The situation policy to map.

        Returns:
            The corresponding ExistingFilePolicy.
        """
        match situation_policy:
            case SituationFilePolicy.OVERWRITE:
                return ExistingFilePolicy.OVERWRITE
            case SituationFilePolicy.FAIL:
                return ExistingFilePolicy.FAIL
            case SituationFilePolicy.CREATE_NEW | SituationFilePolicy.PROMPT:
                return ExistingFilePolicy.CREATE_NEW
