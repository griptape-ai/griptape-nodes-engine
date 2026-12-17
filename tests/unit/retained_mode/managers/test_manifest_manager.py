"""Tests for ManifestManager.on_generate_manifest_request."""

from dataclasses import dataclass
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from griptape_nodes.common.manifests.manifest import MCPServerManifestEntry, MCPToolManifestEntry
from griptape_nodes.node_library.advanced_node_library import MCPTool
from griptape_nodes.node_library.library_registry import LibraryMetadata
from griptape_nodes.retained_mode.events.app_events import GetEngineVersionResultSuccess
from griptape_nodes.retained_mode.events.base_events import RequestPayload
from griptape_nodes.retained_mode.events.library_events import (
    GetLibraryMetadataResultFailure,
    GetLibraryMetadataResultSuccess,
    GetLibrarySourceInfoResultSuccess,
    ListRegisteredLibrariesResultFailure,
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
    ProjectTemplateInfo,
)
from griptape_nodes.retained_mode.managers import manifest_manager as manifest_manager_module
from griptape_nodes.retained_mode.managers.manifest_manager import ManifestManager
from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY
from griptape_nodes.servers.mcp import ENGINE_TOOLS, LibraryMCPTools


@dataclass
class ProbeListShotsRequest(RequestPayload):
    """List the probe library's shots."""


@dataclass
class ProbeRenderShotRequest(RequestPayload):
    """Render one of the probe library's shots."""


def _library_metadata() -> LibraryMetadata:
    return LibraryMetadata(
        author="Author A",
        description="Library A description",
        library_version="1.2.3",
        engine_version="0.86.0",
        tags=["image", "demo"],
    )


def _project_info(
    project_id: str = "/workspace/projectA/griptape-nodes-project.yml",
    *,
    name: str = "Project A",
    parent_project_id: str | None = None,
    project_file_path: str | None = "/workspace/projectA/griptape-nodes-project.yml",
) -> ProjectTemplateInfo:
    info = MagicMock(spec=ProjectTemplateInfo)
    info.project_id = project_id
    info.name = name
    info.project_file_path = project_file_path
    info.parent_project_id = parent_project_id
    return info


class TestManifestManager:
    """Tests for manifest generation."""

    @pytest.fixture
    def manifest_manager(self) -> ManifestManager:
        return ManifestManager(MagicMock(), engine=MagicMock())

    @pytest.mark.asyncio
    async def test_generate_manifest_includes_libraries_and_project_templates(
        self, manifest_manager: ManifestManager
    ) -> None:
        """A full run includes libraries, project templates, engine id, and engine version."""
        mock_engine = cast("MagicMock", manifest_manager.engine)
        mock_engine.engine_identity_manager.engine_id = "engine-uuid-1"
        mock_engine.ahandle_request = AsyncMock(
            side_effect=[
                ListRegisteredLibrariesResultSuccess(libraries=["Lib A"], result_details="ok"),
                GetLibraryMetadataResultSuccess(metadata=_library_metadata(), result_details="ok"),
                GetLibrarySourceInfoResultSuccess(
                    library_name="Lib A",
                    library_json_path="/libs/a/griptape_nodes_library.json",
                    library_directory="/libs/a",
                    result_details="ok",
                ),
                ListProjectTemplatesResultSuccess(
                    successfully_loaded=[_project_info()],
                    failed_to_load=[],
                    result_details="ok",
                ),
                GetEngineVersionResultSuccess(major=1, minor=2, patch=3, result_details="ok"),
            ]
        )

        result = await manifest_manager.on_generate_manifest_request(
            GenerateManifestRequest(include_model_catalog=False)
        )

        assert isinstance(result, GenerateManifestResultSuccess)
        manifest = result.manifest
        assert manifest.engine_id == "engine-uuid-1"
        assert manifest.engine_version == "1.2.3"
        assert manifest.generated_at  # populated with an ISO timestamp

        # Project templates are requested with system builtins included, so the
        # always-loaded default project is part of the manifest.
        list_templates_request = mock_engine.ahandle_request.await_args_list[3].args[0]
        assert isinstance(list_templates_request, ListProjectTemplatesRequest)
        assert list_templates_request.include_system_builtins is True

        assert len(manifest.libraries) == 1
        library = manifest.libraries[0]
        assert library.name == "Lib A"
        assert library.path == "/libs/a/griptape_nodes_library.json"
        assert library.version == "1.2.3"
        assert library.author == "Author A"
        assert library.description == "Library A description"
        assert library.tags == ["image", "demo"]

        assert len(manifest.project_templates) == 1
        project = manifest.project_templates[0]
        assert project.project_id == "/workspace/projectA/griptape-nodes-project.yml"
        assert project.name == "Project A"
        assert project.parent_project_id is None
        assert project.path == "/workspace/projectA/griptape-nodes-project.yml"

    @pytest.mark.asyncio
    async def test_manifest_exposes_id_keyed_parent_for_a_nested_template(
        self, manifest_manager: ManifestManager
    ) -> None:
        """A child's `parent_project_id` joins to a parent entry's `project_id` within the manifest.

        `parent_project_id` is carried so a consumer can rebuild the project hierarchy from the
        manifest alone -- the engine is the only party that knows it. The existing tests only
        assert the None case, so this pins the populated one.
        """
        parent = _project_info("p-1", name="Parent", project_file_path="/workspace/parent/project.yml")
        child = _project_info(
            "c-1", name="Child", parent_project_id="p-1", project_file_path="/workspace/parent/child/project.yml"
        )

        mock_engine = cast("MagicMock", manifest_manager.engine)
        mock_engine.engine_identity_manager.engine_id = "engine-uuid-1"
        mock_engine.ahandle_request = AsyncMock(
            side_effect=[
                ListProjectTemplatesResultSuccess(
                    successfully_loaded=[parent, child],
                    failed_to_load=[],
                    result_details="ok",
                ),
                GetEngineVersionResultSuccess(major=1, minor=2, patch=3, result_details="ok"),
            ]
        )

        result = await manifest_manager.on_generate_manifest_request(
            GenerateManifestRequest(include_libraries=False, include_model_catalog=False)
        )

        assert isinstance(result, GenerateManifestResultSuccess)
        entries = {entry.project_id: entry for entry in result.manifest.project_templates}
        assert entries["p-1"].parent_project_id is None
        assert entries["c-1"].parent_project_id == "p-1"
        # The join has to resolve inside the manifest, which is the whole point of the field.
        assert entries["c-1"].parent_project_id in entries

    @pytest.mark.asyncio
    async def test_generate_manifest_fails_when_library_listing_fails(self, manifest_manager: ManifestManager) -> None:
        """A failure listing libraries surfaces as a manifest generation failure."""
        mock_engine = cast("MagicMock", manifest_manager.engine)
        mock_engine.ahandle_request = AsyncMock(
            side_effect=[ListRegisteredLibrariesResultFailure(result_details="registry down")]
        )

        result = await manifest_manager.on_generate_manifest_request(
            GenerateManifestRequest(include_model_catalog=False)
        )

        assert isinstance(result, GenerateManifestResultFailure)

    @pytest.mark.asyncio
    async def test_generate_manifest_includes_library_with_partial_metadata(
        self, manifest_manager: ManifestManager
    ) -> None:
        """A library whose metadata fails is still included with what could be gathered."""
        mock_engine = cast("MagicMock", manifest_manager.engine)
        mock_engine.engine_identity_manager.engine_id = "engine-uuid-1"
        mock_engine.ahandle_request = AsyncMock(
            side_effect=[
                ListRegisteredLibrariesResultSuccess(libraries=["Lib A"], result_details="ok"),
                GetLibraryMetadataResultFailure(result_details="not loaded"),
                GetLibrarySourceInfoResultSuccess(
                    library_name="Lib A",
                    library_json_path="/libs/a/griptape_nodes_library.json",
                    library_directory="/libs/a",
                    result_details="ok",
                ),
                ListProjectTemplatesResultSuccess(
                    successfully_loaded=[],
                    failed_to_load=[],
                    result_details="ok",
                ),
                GetEngineVersionResultSuccess(major=1, minor=2, patch=3, result_details="ok"),
            ]
        )

        result = await manifest_manager.on_generate_manifest_request(
            GenerateManifestRequest(include_model_catalog=False)
        )

        assert isinstance(result, GenerateManifestResultSuccess)
        assert len(result.manifest.libraries) == 1
        library = result.manifest.libraries[0]
        assert library.name == "Lib A"
        assert library.path == "/libs/a/griptape_nodes_library.json"
        assert library.version is None
        assert library.author is None
        assert library.tags == []

    @pytest.mark.asyncio
    async def test_generate_manifest_includes_system_default_template(self, manifest_manager: ManifestManager) -> None:
        """The system defaults template is included, with no path (it is not file-backed)."""
        default_info = MagicMock(spec=ProjectTemplateInfo)
        default_info.project_id = SYSTEM_DEFAULTS_KEY
        default_info.name = "Default Project"
        default_info.project_file_path = None
        default_info.parent_project_id = None

        mock_engine = cast("MagicMock", manifest_manager.engine)
        mock_engine.engine_identity_manager.engine_id = "engine-uuid-1"
        mock_engine.ahandle_request = AsyncMock(
            side_effect=[
                ListProjectTemplatesResultSuccess(
                    successfully_loaded=[default_info],
                    failed_to_load=[],
                    result_details="ok",
                ),
                GetEngineVersionResultSuccess(major=1, minor=2, patch=3, result_details="ok"),
            ]
        )

        result = await manifest_manager.on_generate_manifest_request(
            GenerateManifestRequest(include_libraries=False, include_model_catalog=False)
        )

        assert isinstance(result, GenerateManifestResultSuccess)
        assert len(result.manifest.project_templates) == 1
        template = result.manifest.project_templates[0]
        assert template.project_id == SYSTEM_DEFAULTS_KEY
        assert template.name == "Default Project"
        assert template.path is None

    @pytest.mark.asyncio
    async def test_generate_manifest_respects_toggles(self, manifest_manager: ManifestManager) -> None:
        """Disabling both toggles only resolves the engine version."""
        mock_engine = cast("MagicMock", manifest_manager.engine)
        mock_engine.engine_identity_manager.engine_id = "engine-uuid-1"
        mock_engine.ahandle_request = AsyncMock(
            side_effect=[GetEngineVersionResultSuccess(major=2, minor=0, patch=0, result_details="ok")]
        )

        result = await manifest_manager.on_generate_manifest_request(
            GenerateManifestRequest(
                include_libraries=False,
                include_project_templates=False,
                include_model_catalog=False,
                include_mcp_tools=False,
            )
        )

        assert isinstance(result, GenerateManifestResultSuccess)
        assert result.manifest.libraries == []
        assert result.manifest.project_templates == []
        assert result.manifest.mcp_servers == []
        assert result.manifest.mcp_tools == []
        assert result.manifest.engine_version == "2.0.0"
        assert mock_engine.ahandle_request.await_count == 1

    @pytest.mark.asyncio
    async def test_generate_manifest_aggregates_model_catalog(self, manifest_manager: ManifestManager) -> None:
        """The model catalog aggregates the engine's own catalog with the loaded libraries' declarations."""
        from griptape_nodes.node_library.library_declarations import (
            KeySupport,
            Model,
            ModelCatalogLibraryProperty,
            ModelProvider,
        )

        metadata = LibraryMetadata(
            author="a",
            description="d",
            library_version="1.0.0",
            engine_version="0.86.0",
            tags=[],
            declarations=[
                ModelCatalogLibraryProperty(
                    providers={
                        "some_vendor": ModelProvider(
                            display_name="Some Vendor",
                            terms_url="https://some-vendor.example/terms",
                            models={
                                "some-model": Model(
                                    display_name="Some Model",
                                    family="Some Family",
                                    key_support=KeySupport.REQUIRES_CUSTOMER_KEY,
                                    terms_url="https://some-vendor.example/model-terms",
                                )
                            },
                        )
                    }
                )
            ],
        )

        mock_engine = cast("MagicMock", manifest_manager.engine)
        mock_engine.engine_identity_manager.engine_id = "engine-uuid-1"
        mock_engine.ahandle_request = AsyncMock(
            side_effect=[
                ListRegisteredLibrariesResultSuccess(libraries=["Lib A"], result_details="ok"),
                GetLibraryMetadataResultSuccess(metadata=metadata, result_details="ok"),
                GetEngineVersionResultSuccess(major=1, minor=0, patch=0, result_details="ok"),
            ]
        )

        result = await manifest_manager.on_generate_manifest_request(
            GenerateManifestRequest(include_libraries=False, include_project_templates=False)
        )

        assert isinstance(result, GenerateManifestResultSuccess)
        provider_ids = {provider.provider_id for provider in result.manifest.model_providers}
        # The library's own provider is present alongside the engine catalog's.
        assert "some_vendor" in provider_ids
        assert "anthropic" in provider_ids
        assert "ollama" in provider_ids
        model_ids = {model.model_id for model in result.manifest.models}
        assert "some-model" in model_ids
        assert "gtc_claude_sonnet_5" in model_ids

    @pytest.mark.asyncio
    async def test_generate_manifest_engine_catalog_wins_first_declaration(
        self, manifest_manager: ManifestManager
    ) -> None:
        """The engine catalog is seeded first, so it wins the first-declaration-wins dedup."""
        from griptape_nodes.node_library.library_declarations import (
            KeySupport,
            Model,
            ModelCatalogLibraryProperty,
            ModelProvider,
        )

        metadata = LibraryMetadata(
            author="a",
            description="d",
            library_version="1.0.0",
            engine_version="0.86.0",
            tags=[],
            declarations=[
                ModelCatalogLibraryProperty(
                    providers={
                        "anthropic": ModelProvider(
                            display_name="A Library's Own Name For Anthropic",
                            models={
                                "gtc_claude_sonnet_5": Model(
                                    display_name="A Library's Own Name For Claude Sonnet 5",
                                    family="Some Other Family",
                                    key_support=KeySupport.REQUIRES_CUSTOMER_KEY,
                                )
                            },
                        )
                    }
                )
            ],
        )

        mock_engine = cast("MagicMock", manifest_manager.engine)
        mock_engine.engine_identity_manager.engine_id = "engine-uuid-1"
        mock_engine.ahandle_request = AsyncMock(
            side_effect=[
                ListRegisteredLibrariesResultSuccess(libraries=["Lib A"], result_details="ok"),
                GetLibraryMetadataResultSuccess(metadata=metadata, result_details="ok"),
                GetEngineVersionResultSuccess(major=1, minor=0, patch=0, result_details="ok"),
            ]
        )

        result = await manifest_manager.on_generate_manifest_request(
            GenerateManifestRequest(include_libraries=False, include_project_templates=False)
        )

        assert isinstance(result, GenerateManifestResultSuccess)
        provider = next(p for p in result.manifest.model_providers if p.provider_id == "anthropic")
        assert provider.display_name == "Anthropic"
        model = next(m for m in result.manifest.models if m.model_id == "gtc_claude_sonnet_5")
        assert model.display_name == "Claude Sonnet 5"
        assert model.family == "Claude 5"
        # Each provider/model id appears exactly once even though both catalogs declare it.
        assert [p.provider_id for p in result.manifest.model_providers].count("anthropic") == 1
        assert [m.model_id for m in result.manifest.models].count("gtc_claude_sonnet_5") == 1

    @pytest.mark.asyncio
    async def test_generate_manifest_lists_mcp_servers_and_tools_by_policy_id(
        self, manifest_manager: ManifestManager
    ) -> None:
        """The engine's server and each library serving tools are listed under the ids policies match."""
        mock_engine = cast("MagicMock", manifest_manager.engine)
        mock_engine.engine_identity_manager.engine_id = "engine-uuid-1"
        mock_engine.ahandle_request = AsyncMock(
            side_effect=[GetEngineVersionResultSuccess(major=2, minor=0, patch=0, result_details="ok")]
        )
        library = LibraryMCPTools(
            library_name="Probe Shots",
            slug="probe_shots",
            tools=[MCPTool(ProbeListShotsRequest, read_only=True), MCPTool(ProbeRenderShotRequest)],
        )

        with patch.object(manifest_manager_module, "list_library_mcp_tools", return_value=[library]):
            result = await manifest_manager.on_generate_manifest_request(
                GenerateManifestRequest(
                    include_libraries=False, include_project_templates=False, include_model_catalog=False
                )
            )

        assert isinstance(result, GenerateManifestResultSuccess)
        assert result.manifest.mcp_servers == [
            MCPServerManifestEntry(server_id="engine", kind="engine", display_name="Griptape Nodes"),
            MCPServerManifestEntry(server_id="library:probe_shots", kind="library", display_name="Probe Shots"),
        ]
        engine_tools = [tool for tool in result.manifest.mcp_tools if tool.server_id == "engine"]
        assert [tool.name for tool in engine_tools] == list(ENGINE_TOOLS)
        assert engine_tools[0].tool_id == f"engine/{engine_tools[0].name}"
        library_tools = [tool for tool in result.manifest.mcp_tools if tool.server_id == "library:probe_shots"]
        assert library_tools == [
            MCPToolManifestEntry(
                tool_id="library:probe_shots/ProbeListShotsRequest",
                server_id="library:probe_shots",
                name="ProbeListShotsRequest",
                read_only=True,
            ),
            MCPToolManifestEntry(
                tool_id="library:probe_shots/ProbeRenderShotRequest",
                server_id="library:probe_shots",
                name="ProbeRenderShotRequest",
                read_only=False,
            ),
        ]
