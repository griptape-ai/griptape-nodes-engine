"""ManifestManager - Generates manifests describing engine-local resources."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from griptape_nodes.common.manifests.manifest import (
    LibraryManifestEntry,
    Manifest,
    MCPServerManifestEntry,
    MCPToolManifestEntry,
    ModelManifestEntry,
    ModelProviderManifestEntry,
    ProjectTemplateManifestEntry,
)
from griptape_nodes.drivers.cloud_models import ENGINE_MODEL_CATALOG
from griptape_nodes.node_library.library_declarations import ModelCatalogLibraryProperty
from griptape_nodes.retained_mode.engine import EngineScoped
from griptape_nodes.retained_mode.events.app_events import (
    GetEngineVersionRequest,
    GetEngineVersionResultSuccess,
)
from griptape_nodes.retained_mode.events.library_events import (
    GetLibraryMetadataRequest,
    GetLibraryMetadataResultSuccess,
    GetLibrarySourceInfoRequest,
    GetLibrarySourceInfoResultSuccess,
    ListRegisteredLibrariesRequest,
    ListRegisteredLibrariesResultSuccess,
)
from griptape_nodes.retained_mode.events.manifest_events import (
    GenerateManifestRequest,
    GenerateManifestResultFailure,
    GenerateManifestResultSuccess,
)
from griptape_nodes.retained_mode.events.project_events import (
    ListProjectTemplatesRequest,
    ListProjectTemplatesResultSuccess,
)
from griptape_nodes.retained_mode.managers.mcp_tool_policy import (
    ENGINE_MCP_SERVER,
    MCPServerIdentity,
    library_mcp_server,
    mcp_tool_id,
)
from griptape_nodes.retained_mode.request_handlers import handles
from griptape_nodes.servers.mcp import ENGINE_TOOLS, list_library_mcp_tools

if TYPE_CHECKING:
    from griptape_nodes.node_library.advanced_node_library import MCPTool
    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.events.project_events import ProjectTemplateInfo
    from griptape_nodes.retained_mode.managers.event_manager import EventManager

logger = logging.getLogger("griptape_nodes")


class ManifestManager(EngineScoped):
    """Builds manifests describing the engine's registered libraries and project templates.

    The manager owns no persistent state. It assembles a manifest on demand by
    querying the existing library and project registries through their events.
    """

    def __init__(self, event_manager: EventManager, *, engine: Engine | None = None) -> None:
        """Initialize the ManifestManager.

        Args:
            event_manager: The EventManager instance to use for event handling.
            engine: The owning Engine, used to resolve peer managers.
        """
        super().__init__(engine)
        event_manager.register_request_handlers(self)

    @handles(GenerateManifestRequest)
    async def on_generate_manifest_request(
        self, request: GenerateManifestRequest
    ) -> GenerateManifestResultSuccess | GenerateManifestResultFailure:
        """Build a manifest from the engine's currently registered resources."""
        # Libraries are listed once when either the library entries or the model
        # catalog (aggregated from library declarations) is requested.
        library_names: list[str] = []
        if request.include_libraries or request.include_model_catalog:
            list_result = await self.engine.ahandle_request(ListRegisteredLibrariesRequest(broadcast_result=False))
            if not isinstance(list_result, ListRegisteredLibrariesResultSuccess):
                return GenerateManifestResultFailure(
                    result_details=f"Attempted to generate manifest. Failed to list registered libraries: {list_result.result_details}"
                )
            library_names = list_result.libraries

        libraries: list[LibraryManifestEntry] = []
        if request.include_libraries:
            libraries = await self._build_library_entries(library_names)

        model_providers: list[ModelProviderManifestEntry] = []
        models: list[ModelManifestEntry] = []
        if request.include_model_catalog:
            model_providers, models = await self._build_model_catalog_entries(library_names)

        mcp_servers: list[MCPServerManifestEntry] = []
        mcp_tools: list[MCPToolManifestEntry] = []
        if request.include_mcp_tools:
            mcp_servers, mcp_tools = self._build_mcp_entries()

        projects: list[ProjectTemplateManifestEntry] = []
        if request.include_project_templates:
            # System builtins (the always-loaded default project) are included:
            # they are real templates an engine can be working in, so consumers
            # picking from the manifest must be able to reference them.
            projects_result = await self.engine.ahandle_request(
                ListProjectTemplatesRequest(include_system_builtins=True, broadcast_result=False)
            )
            if not isinstance(projects_result, ListProjectTemplatesResultSuccess):
                return GenerateManifestResultFailure(
                    result_details=f"Attempted to generate manifest. Failed to list project templates: {projects_result.result_details}"
                )
            projects = self._build_project_template_entries(projects_result.successfully_loaded)

        manifest = Manifest(
            generated_at=datetime.now(UTC).isoformat(),
            engine_id=self._resolve_engine_id(),
            engine_version=await self._resolve_engine_version(),
            libraries=libraries,
            project_templates=projects,
            model_providers=model_providers,
            models=models,
            mcp_servers=mcp_servers,
            mcp_tools=mcp_tools,
        )

        return GenerateManifestResultSuccess(
            manifest=manifest,
            result_details=(
                f"Successfully generated manifest with {len(libraries)} library/libraries, "
                f"{len(projects)} project template(s), and {len(model_providers)} model provider(s)."
            ),
        )

    async def _build_library_entries(self, library_names: list[str]) -> list[LibraryManifestEntry]:
        """Build a manifest entry for each registered library.

        A library whose metadata or source path cannot be resolved is still
        included with whatever could be gathered, so one bad library does not
        omit it from the manifest.
        """
        entries: list[LibraryManifestEntry] = []
        for name in library_names:
            metadata_result = await self.engine.ahandle_request(
                GetLibraryMetadataRequest(library=name, broadcast_result=False)
            )
            metadata = None
            if isinstance(metadata_result, GetLibraryMetadataResultSuccess):
                metadata = metadata_result.metadata
            else:
                logger.warning(
                    "Could not load metadata for library '%s' while generating manifest: %s",
                    name,
                    metadata_result.result_details,
                )

            source_result = await self.engine.ahandle_request(
                GetLibrarySourceInfoRequest(library=name, broadcast_result=False)
            )
            path = None
            if isinstance(source_result, GetLibrarySourceInfoResultSuccess):
                path = source_result.library_json_path
            else:
                logger.warning(
                    "Could not resolve source path for library '%s' while generating manifest: %s",
                    name,
                    source_result.result_details,
                )

            entries.append(
                LibraryManifestEntry(
                    name=name,
                    path=path,
                    version=metadata.library_version if metadata else None,
                    author=metadata.author if metadata else None,
                    description=metadata.description if metadata else None,
                    tags=list(metadata.tags) if metadata else [],
                )
            )
        return entries

    async def _build_model_catalog_entries(
        self, library_names: list[str]
    ) -> tuple[list[ModelProviderManifestEntry], list[ModelManifestEntry]]:
        """Aggregate the engine's own model catalog with the one declared across the registered libraries.

        The engine catalog (`ENGINE_MODEL_CATALOG`: chat/image models, plus
        `ollama` / `lmstudio` / `custom_endpoint`) is added first, so it wins
        first-declaration-wins dedup and the manifest shows its metadata for a
        key a library also declares. Each library may then declare its own
        ``ModelCatalogLibraryProperty`` (providers -> models). Providers are
        deduplicated by ``provider_id`` and models by ``model_id``, so the
        manifest carries one entry per handle even when several catalogs
        overlap. A library whose metadata cannot be resolved is skipped with a
        warning rather than failing the whole manifest. Entries are sorted by
        id for stable output.
        """
        providers: dict[str, ModelProviderManifestEntry] = {}
        models: dict[str, ModelManifestEntry] = {}
        self._add_catalog_entries(ENGINE_MODEL_CATALOG, providers, models)
        for name in library_names:
            metadata_result = await self.engine.ahandle_request(
                GetLibraryMetadataRequest(library=name, broadcast_result=False)
            )
            if not isinstance(metadata_result, GetLibraryMetadataResultSuccess):
                logger.warning(
                    "Could not load metadata for library '%s' while aggregating the model catalog: %s",
                    name,
                    metadata_result.result_details,
                )
                continue
            for declaration in metadata_result.metadata.declarations:
                if not isinstance(declaration, ModelCatalogLibraryProperty):
                    continue
                self._add_catalog_entries(declaration, providers, models)
        sorted_providers = [providers[key] for key in sorted(providers)]
        sorted_models = [models[key] for key in sorted(models)]
        return sorted_providers, sorted_models

    def _build_mcp_entries(self) -> tuple[list[MCPServerManifestEntry], list[MCPToolManifestEntry]]:
        """List the engine's MCP server and each loaded library serving MCP tools, with their tools.

        Ids come from `mcp_tool_policy`, the same place the engine's MCP server builds the
        `InvokeMCPTool` checkpoint from, so a policy picked from the manifest matches what is enforced.
        """
        servers = [
            MCPServerManifestEntry(
                server_id=ENGINE_MCP_SERVER.server_id, kind=ENGINE_MCP_SERVER.kind, display_name="Griptape Nodes"
            )
        ]
        tools = self._mcp_tool_entries(ENGINE_MCP_SERVER, list(ENGINE_TOOLS.values()))
        for library in list_library_mcp_tools():
            server = library_mcp_server(library.slug)
            servers.append(
                MCPServerManifestEntry(server_id=server.server_id, kind=server.kind, display_name=library.library_name)
            )
            tools.extend(self._mcp_tool_entries(server, library.tools))
        return servers, tools

    @staticmethod
    def _mcp_tool_entries(server: MCPServerIdentity, tools: list[MCPTool]) -> list[MCPToolManifestEntry]:
        entries: list[MCPToolManifestEntry] = []
        for tool in tools:
            name = tool.request_type.__name__
            entries.append(
                MCPToolManifestEntry(
                    tool_id=mcp_tool_id(server, name), server_id=server.server_id, name=name, read_only=tool.read_only
                )
            )
        return entries

    @staticmethod
    def _add_catalog_entries(
        catalog: ModelCatalogLibraryProperty,
        providers: dict[str, ModelProviderManifestEntry],
        models: dict[str, ModelManifestEntry],
    ) -> None:
        """Add one catalog's providers and models into the running manifest dicts, first-declaration-wins."""
        for provider_id, provider in catalog.providers.items():
            providers.setdefault(
                provider_id,
                ModelProviderManifestEntry(
                    provider_id=provider_id,
                    display_name=provider.display_name,
                    terms_url=provider.terms_url,
                ),
            )
            for model_id, model in provider.models.items():
                models.setdefault(
                    model_id,
                    ModelManifestEntry(
                        model_id=model_id,
                        provider_id=provider_id,
                        display_name=model.display_name,
                        family=model.family,
                        terms_url=model.terms_url,
                    ),
                )

    def _build_project_template_entries(
        self, project_infos: list[ProjectTemplateInfo]
    ) -> list[ProjectTemplateManifestEntry]:
        """Build a manifest entry for each successfully loaded project template.

        ``path`` is populated from the template's file locator. System builtins
        and other non-file-backed templates have no locator, so their ``path``
        stays None. ``path`` is carried separately from ``project_id`` because the
        id is opaque (a GUID or custom string) and must not be assumed to be a path.
        """
        entries: list[ProjectTemplateManifestEntry] = []
        for info in project_infos:
            entries.append(  # noqa: PERF401
                ProjectTemplateManifestEntry(
                    project_id=info.project_id,
                    name=info.name,
                    parent_project_id=info.parent_project_id,
                    path=info.project_file_path,
                )
            )
        return entries

    def _resolve_engine_id(self) -> str | None:
        """Resolve the engine's identifier, or None when it cannot be determined."""
        try:
            return self.engine.engine_identity_manager.engine_id
        except Exception:
            logger.warning("Could not resolve engine id while generating manifest.", exc_info=True)
            return None

    async def _resolve_engine_version(self) -> str | None:
        """Resolve the engine version string, or None when it cannot be determined."""
        version_result = await self.engine.ahandle_request(GetEngineVersionRequest(broadcast_result=False))
        if isinstance(version_result, GetEngineVersionResultSuccess):
            return f"{version_result.major}.{version_result.minor}.{version_result.patch}"
        logger.warning(
            "Could not resolve engine version while generating manifest: %s",
            version_result.result_details,
        )
        return None
