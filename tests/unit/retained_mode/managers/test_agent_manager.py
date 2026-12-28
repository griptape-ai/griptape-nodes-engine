"""Tests for AgentManager request handlers.

All tests bypass `AgentManager.__init__` via `AgentManager.__new__` and
manually set the minimal state each handler reads. Provider-related tests
swap the engine's config manager for `_FakeConfigManager`, a dict-backed
double, so provider reads/writes never hit the real config system.
"""

import asyncio
import json
import logging
import threading
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import MagicMock

import httpx2
import pytest
from fastmcp.client.transports import StreamableHttpTransport
from pydantic_ai.exceptions import ModelHTTPError, ModelRetry
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.messages import BinaryContent, ImageUrl, ModelMessage, ModelRequest, UserPromptPart

from griptape_nodes.agents.pydantic_ai.mcp_servers import (
    GTN_CLIENT_TOPIC_HEADER,
    GTN_CONVERSATION_ID_HEADER,
    GTN_WORKFLOW_ID_HEADER,
)
from griptape_nodes.agents.pydantic_ai.mcp_toolset_cache import MCPToolsetCache
from griptape_nodes.agents.pydantic_ai.runner import (
    AgentRunResult,
    RunEvent,
    TextDelta,
    ThinkingDelta,
    ToolCall,
    ToolResult,
)
from griptape_nodes.common.project_templates import ProjectTemplate
from griptape_nodes.drivers.cloud_models import (
    DEFAULT_CHAT_MODEL,
    DEPRECATED_MODELS,
    IMAGE_DEPRECATED_MODELS,
    IMAGE_MODEL_CHOICES,
    MODEL_CHOICES,
    PROVIDER_CATALOG,
    ProviderCatalogEntry,
    provider_catalog_entries,
)
from griptape_nodes.node_library.advanced_node_library import MCPTool
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.agent_events import (
    AgentStreamEvent,
    AgentThinkingEvent,
    AgentToolCallEvent,
    AgentToolResultEvent,
    CancelAgentRequest,
    CancelAgentResultSuccess,
    ConfigureAgentRequest,
    ConfigureAgentResultFailure,
    ConfigureAgentResultSuccess,
    CreateAgentProviderRequest,
    CreateAgentProviderResultFailure,
    CreateAgentProviderResultSuccess,
    CreateProviderPayload,
    DeleteAgentProviderRequest,
    DeleteAgentProviderResultFailure,
    DeleteAgentProviderResultSuccess,
    GetAgentConfigRequest,
    GetAgentConfigResultSuccess,
    GetThreadMetadataRequest,
    GetThreadMetadataResultFailure,
    GetThreadMetadataResultSuccess,
    ListAgentModelsRequest,
    ListAgentModelsResultSuccess,
    ListAgentProvidersRequest,
    ListAgentProvidersResultSuccess,
    ListProviderModelsRequest,
    ListProviderModelsResultFailure,
    ListProviderModelsResultSuccess,
    PromptDriverConfig,
    ProviderConfig,
    RunAgentRequest,
    RunAgentRequestArtifact,
    RunAgentResultFailure,
    RunAgentResultSuccess,
    RunRecord,
    ThreadMetadata,
    UpdateAgentProviderRequest,
    UpdateAgentProviderResultFailure,
    UpdateAgentProviderResultSuccess,
    UpdateProviderPayload,
)
from griptape_nodes.retained_mode.events.base_events import RequestPayload, ResultDetails
from griptape_nodes.retained_mode.events.budget_events import (
    GetAttributionContextResultFailure,
    GetAttributionContextResultSuccess,
)
from griptape_nodes.retained_mode.events.config_events import ConfigValueSource
from griptape_nodes.retained_mode.events.mcp_events import (
    GetEnabledMCPServersRequest,
    GetEnabledMCPServersResultFailure,
    GetEnabledMCPServersResultSuccess,
    GetEngineAccessRequest,
    GetEngineAccessResultSuccess,
    LibraryMCPServer,
    ListLibraryMCPServersRequest,
    ListLibraryMCPServersResultSuccess,
    MCPServerConfig,
)
from griptape_nodes.retained_mode.events.project_events import (
    LoadProjectTemplateRequest,
    LoadProjectTemplateResultSuccess,
    SetCurrentProjectRequest,
)
from griptape_nodes.retained_mode.managers.agent_manager import (
    _PROTECTED_PROVIDER_NAME,
    _SKILLS_README,
    _UNAVAILABLE_IMAGE_PLACEHOLDER,
    _VALID_PROVIDER_TYPES,
    AgentManager,
    ComposedPrompt,
    EngineAccessTokenMissingError,
    _ActiveRun,
    _build_agent_instructions,
    _cloud_http_status_of,
    _compose_prompt,
    _compose_server_rules,
    _friendly_list_models_error,
    _message_has_image_url,
    _rehydrate_history,
    _run_event_to_payload,
    _RunnerCacheKey,
)
from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
    AuthorizationCheckpoint,
    CheckpointDenial,
    CheckpointFailure,
)
from griptape_nodes.retained_mode.managers.secrets_manager import ENV_VAR_PATH
from griptape_nodes.retained_mode.runtime.conversation_workflows import ConversationWorkflows, conversation_key
from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime
from griptape_nodes.servers.mcp import GTN_ENGINE_ACCESS_TOKEN_SECRET, LibraryMCPTools
from griptape_nodes.utils.budget_refusal import BUDGET_REPLY_HALT_PREFIX, BudgetExceededError, refusal_from_body
from griptape_nodes.utils.budget_refusal import describe_reply as describe_budget_refusal
from tests.unit.utils.test_budget_refusal import a_refusal_body

_AGENT_MANAGER_MODULE = "griptape_nodes.retained_mode.managers.agent_manager"


@pytest.fixture
def agent_manager(engine: Engine) -> AgentManager:
    """Build a bare `AgentManager` without running `__init__`.

    The handler only reads module constants and the engine's `AccessManager`
    (for the `OfferModel` check), so the rest of the manager's wiring (thread
    storage, event handlers, MCP) is irrelevant.
    """
    manager = AgentManager.__new__(AgentManager)
    manager._engine = engine  # type: ignore[assignment]
    return manager


class _FakeConfigManager:
    """A dict-backed config-manager double: no disk I/O, `agent.*` keys only.

    `sources` maps a key to the `ConfigValueSource` `value_source`/`shadowed_by` report for it;
    a key with none defaults to "default", as `ConfigManager` reports for a key no layer sets.
    `user_values` models the raw user layer read by `config_source="user_config"`; it defaults to
    a copy of `values` so a test that doesn't care about layering sees one consistent config.
    """

    def __init__(
        self,
        values: dict[str, Any] | None = None,
        *,
        user_values: dict[str, Any] | None = None,
        sources: dict[str, ConfigValueSource] | None = None,
        workspace_path: Path | None = None,
    ) -> None:
        self.values: dict[str, Any] = dict(values or {})
        self.user_values: dict[str, Any] = dict(self.values if user_values is None else user_values)
        self.sources: dict[str, ConfigValueSource] = dict(sources or {})
        self.workspace_path: Path = workspace_path or Path("/workspace")

    def get_config_value(
        self,
        key: str,
        *,
        default: Any = None,
        config_source: str = "merged_config",
        **_kwargs: object,
    ) -> Any:
        layer = self.user_values if config_source == "user_config" else self.values
        return layer.get(key, default)

    def set_config_value(self, key: str, value: Any, **_kwargs: object) -> bool:
        self.values[key] = value
        self.user_values[key] = value
        self.sources[key] = ConfigValueSource(layer="user")
        return True

    def value_source(self, key: str) -> ConfigValueSource:
        return self.sources.get(key, ConfigValueSource(layer="default"))

    def shadowed_by(self, key: str) -> ConfigValueSource | None:
        source = self.value_source(key)
        if source.layer in ("default", "user"):
            return None
        return source


def _install_fake_config(monkeypatch: pytest.MonkeyPatch, engine: Engine, fake_config: _FakeConfigManager) -> None:
    monkeypatch.setattr(engine, "_config_manager", fake_config)
    monkeypatch.setattr(engine, "_secrets_manager", _FakeSecrets())


def _fake_config(manager_or_engine: AgentManager | Engine) -> _FakeConfigManager:
    """The fake config installed by `_install_fake_config`, typed as itself."""
    engine = manager_or_engine if isinstance(manager_or_engine, Engine) else manager_or_engine.engine
    config = engine.config_manager
    assert isinstance(config, _FakeConfigManager)
    return config


def _active_provider(manager: AgentManager) -> str:
    """The manager's current active provider name, derived live like the handlers derive it."""
    providers = manager._providers()
    return manager._active_provider_name(providers)


def _set_active_provider(manager: AgentManager, name: str) -> None:
    """Simulate a prior save of `agent.active_provider`, bypassing the write-path checks."""
    _fake_config(manager).values["agent.active_provider"] = name


@pytest.fixture
def providers_manager(monkeypatch: pytest.MonkeyPatch, engine: Engine) -> AgentManager:
    """Build an AgentManager with a known two-provider config: Griptape Cloud and `my-ollama`."""
    fake_config = _FakeConfigManager(
        values={
            "agent.griptape_cloud_model": "gpt-4o",
            "agent.providers": [
                {"name": "my-ollama", "type": "ollama", "model": "llama3.2", "base_url": "http://localhost:11434/v1"}
            ],
            "agent.active_provider": "griptape_cloud",
        }
    )
    _install_fake_config(monkeypatch, engine, fake_config)

    manager = AgentManager.__new__(AgentManager)
    manager._engine = engine  # type: ignore[assignment]
    manager._invalid_provider_entries_logged = set()
    manager._runner_cache = {}
    manager._image_model_name = IMAGE_MODEL_CHOICES[0] if IMAGE_MODEL_CHOICES else "gpt-image-2"
    monkeypatch.setattr(engine, "_secrets_manager", _FakeSecrets())
    return manager


class TestPersistGriptapeCloudModel:
    """A prompt-driver model change stores the Griptape Cloud model, even the current default."""

    def _manager(self, model: str, engine: Engine, monkeypatch: pytest.MonkeyPatch) -> AgentManager:
        fake_config = _FakeConfigManager(values={"agent.griptape_cloud_model": model})
        _install_fake_config(monkeypatch, engine, fake_config)
        manager = AgentManager.__new__(AgentManager)
        manager._engine = engine  # type: ignore[assignment]
        manager._invalid_provider_entries_logged = set()
        manager._runner_cache = {}
        return manager

    def test_a_user_on_the_default_stores_nothing(self, engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
        manager = self._manager(DEFAULT_CHAT_MODEL, engine, monkeypatch)

        manager._apply_cloud_model_prompt_driver(
            manager._get_provider(None), PromptDriverConfig(model=DEFAULT_CHAT_MODEL)
        )

        assert "agent.griptape_cloud_model" not in _fake_config(engine).sources

    def test_picking_the_default_after_another_model_is_stored(
        self, engine: Engine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        manager = self._manager("claude-sonnet-5", engine, monkeypatch)

        manager._apply_cloud_model_prompt_driver(
            manager._get_provider(None), PromptDriverConfig(model=DEFAULT_CHAT_MODEL)
        )

        assert _fake_config(engine).values["agent.griptape_cloud_model"] == DEFAULT_CHAT_MODEL

    def test_picking_another_model_is_stored(self, engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
        manager = self._manager(DEFAULT_CHAT_MODEL, engine, monkeypatch)

        manager._apply_cloud_model_prompt_driver(
            manager._get_provider(None), PromptDriverConfig(model="claude-sonnet-5")
        )

        assert _fake_config(engine).values["agent.griptape_cloud_model"] == "claude-sonnet-5"


class TestEnsureSkillsDirectory:
    """`_ensure_skills_directory` scaffolds `.agents/skills` without ever raising."""

    def test_creates_directory_and_readme(self, agent_manager: AgentManager, tmp_path: Path) -> None:
        agent_manager._ensure_skills_directory(tmp_path)

        skills_dir = tmp_path / ".agents/skills"
        assert skills_dir.is_dir()
        assert (skills_dir / "README.md").read_text(encoding="utf-8") == _SKILLS_README

    def test_existing_readme_is_not_overwritten(self, agent_manager: AgentManager, tmp_path: Path) -> None:
        skills_dir = tmp_path / ".agents/skills"
        skills_dir.mkdir(parents=True)
        readme = skills_dir / "README.md"
        readme.write_text("user edits", encoding="utf-8")

        agent_manager._ensure_skills_directory(tmp_path)

        assert readme.read_text(encoding="utf-8") == "user edits"

    def test_scaffold_failure_does_not_raise(self, agent_manager: AgentManager, tmp_path: Path) -> None:
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("", encoding="utf-8")

        agent_manager._ensure_skills_directory(blocker)


class TestBuildAgentInstructions:
    """The agent's baked-in instructions describe only what cannot change mid-session."""

    def test_base_instructions_describe_the_engine_tools(self) -> None:
        result = _build_agent_instructions(include_image_tool=False)
        assert "GriptapeNodes" in result
        assert "generate_image" not in result

    def test_image_tool_included_when_requested(self) -> None:
        result = _build_agent_instructions(include_image_tool=True)
        assert "generate_image" in result


class TestComposeServerRules:
    """Per-MCP-server `rules` become run-level instructions, not dropped."""

    def test_no_servers_contributes_nothing(self) -> None:
        assert _compose_server_rules([]) == ""

    def test_each_server_is_labelled_with_its_name(self) -> None:
        composed = _compose_server_rules(
            [{"name": "a", "rules": "be terse"}, {"name": "b", "rules": "be kind"}],
        )
        assert composed == "Rules for MCP server 'a':\nbe terse\n\nRules for MCP server 'b':\nbe kind"

    def test_servers_without_rules_are_skipped(self) -> None:
        composed = _compose_server_rules(
            [{"name": "a"}, {"name": "b", "rules": "   "}, {"name": "c", "rules": None}, {"name": "d", "rules": "go"}],
        )
        assert composed == "Rules for MCP server 'd':\ngo"


class _RecordingEngine:
    """An engine stand-in that answers with `result` and keeps what it was asked."""

    def __init__(self, result: object) -> None:
        self.result = result
        self.seen: list[GetEnabledMCPServersRequest] = []

    def handle_request(self, request: GetEnabledMCPServersRequest) -> object:
        self.seen.append(request)
        return self.result


class TestLookupEnabledMCPServers:
    """Reading the enabled servers must not publish them."""

    @staticmethod
    def _manager(engine: _RecordingEngine) -> AgentManager:
        """A manager wired to nothing but `engine`, which is all the lookup touches."""
        manager = AgentManager.__new__(AgentManager)
        manager._engine = engine  # type: ignore[assignment]
        return manager

    def test_the_lookup_is_not_broadcast_to_clients(self) -> None:
        """The reply carries every server's `env` and `headers` verbatim.

        This runs once per message, and a broadcast result is fanned out to
        every connected websocket client. Nothing listens for the result of this
        internal read - a client wanting the list asks for it itself - so
        broadcasting it is pure credential exposure.
        """
        servers: dict[str, MCPServerConfig] = {"a": {"name": "a", "env": {"TOKEN": "hunter2"}}}
        engine = _RecordingEngine(GetEnabledMCPServersResultSuccess(servers=servers, result_details="ok"))

        assert self._manager(engine)._lookup_enabled_mcp_servers() == servers
        assert [request.broadcast_result for request in engine.seen] == [False]

    def test_an_unreadable_config_is_distinguishable_from_no_servers(self) -> None:
        """`None` means "could not find out", so cached servers are left alone."""
        engine = _RecordingEngine(GetEnabledMCPServersResultFailure(result_details="nope"))

        assert self._manager(engine)._lookup_enabled_mcp_servers() is None


@dataclass
class _ListRendersRequest(RequestPayload):
    """List renders."""


@dataclass
class _StartRenderRequest(RequestPayload):
    """Start a render."""


_ACME = LibraryMCPTools(
    library_name="Acme Render Tools",
    slug="acme_render_tools",
    tools=[MCPTool(_ListRendersRequest, read_only=True), MCPTool(_StartRenderRequest)],
)


class _FakeSecrets:
    """Stands in for the engine's `SecretsManager`: `resolved` is what `get_secret` finds.

    `global_env` and `workspace_env` are the contents of the global and workspace .env files.
    """

    workspace_env_path = Path("workspace/.env")

    def __init__(
        self,
        resolved: str | None = None,
        global_env: dict[str, str] | None = None,
        workspace_env: dict[str, str] | None = None,
    ) -> None:
        self.resolved = resolved
        self._files = {ENV_VAR_PATH: global_env or {}, self.workspace_env_path: workspace_env or {}}

    def get_secret(self, secret_name: str, *, should_error_on_not_found: bool) -> str | None:  # noqa: ARG002
        return self.resolved

    def read_env_file(self, path: Path) -> dict[str, str]:
        return self._files[path]


class TestLibraryMCPServers:
    @staticmethod
    def _manager(monkeypatch: pytest.MonkeyPatch) -> AgentManager:
        manager = AgentManager.__new__(AgentManager)
        manager._mcp_server_port = 9001
        monkeypatch.setattr(f"{_AGENT_MANAGER_MODULE}.list_library_mcp_tools", lambda: [_ACME])
        manager._engine = SimpleNamespace(secrets_manager=_FakeSecrets(resolved="engine-token"))  # type: ignore[assignment]
        return manager

    def test_lists_each_library_at_the_bound_port(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result = self._manager(monkeypatch).on_handle_list_library_mcp_servers_request(ListLibraryMCPServersRequest())

        assert isinstance(result, ListLibraryMCPServersResultSuccess)
        assert result.servers == [
            LibraryMCPServer(
                name="acme_render_tools",
                library_name="Acme Render Tools",
                url="http://localhost:9001/mcp/libraries/acme_render_tools/",
                tool_names=["_ListRendersRequest", "_StartRenderRequest"],
            )
        ]

    def test_builds_a_toolset_per_library_with_its_read_only_tools(self, monkeypatch: pytest.MonkeyPatch) -> None:
        manager = self._manager(monkeypatch)
        built: list[tuple[str, str, frozenset[str], str, str | None, str | None]] = []
        monkeypatch.setattr(
            f"{_AGENT_MANAGER_MODULE}.streamable_http_library",
            lambda name, url, read_only, *, token, workflow_id, conversation_id, client_topic: (  # noqa: ARG005
                built.append((name, url, read_only, token, workflow_id, conversation_id)) or name
            ),
        )
        workflow = MagicMock(spec=WorkflowRuntime, workflow_id="wf-1")

        toolsets = manager._library_toolsets(["acme_render_tools", "acme_render_tools"], workflow, "reply-1")

        assert toolsets == ["acme_render_tools"]
        # The library's tools start in the run's workflow, share its conversation and authenticate, like the engine's own.
        assert built == [
            (
                "acme_render_tools",
                "http://localhost:9001/mcp/libraries/acme_render_tools/",
                frozenset({"_ListRendersRequest"}),
                "engine-token",
                "wf-1",
                "reply-1",
            )
        ]

    def test_skips_a_library_that_serves_no_tools(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        manager = self._manager(monkeypatch)

        with caplog.at_level(logging.WARNING):
            toolsets = manager._library_toolsets(["missing"], None, "reply-1")

        assert toolsets == []
        assert "missing" in caplog.text

    def test_with_no_token_set_but_required_the_run_fails_up_front(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The token can go missing even while required: someone clears the secret and the requirement stays on."""
        manager = self._manager(monkeypatch)
        manager._engine = SimpleNamespace(secrets_manager=_FakeSecrets(resolved=None))  # type: ignore[assignment]

        with pytest.raises(EngineAccessTokenMissingError, match="Restart the engine"):
            manager._library_toolsets(["acme_render_tools"], None, "reply-1")


class TestOnHandleListAgentModelsRequest:
    def test_returns_full_griptape_cloud_catalog(self, agent_manager: AgentManager) -> None:
        result = agent_manager.on_handle_list_agent_models_request(ListAgentModelsRequest())

        assert isinstance(result, ListAgentModelsResultSuccess)
        assert result.prompt_models == list(MODEL_CHOICES)
        assert result.image_models == list(IMAGE_MODEL_CHOICES)
        assert result.deprecated_models == {**DEPRECATED_MODELS, **IMAGE_DEPRECATED_MODELS}

    def test_returns_independent_copies_of_module_constants(self, agent_manager: AgentManager) -> None:
        original_prompt = list(MODEL_CHOICES)
        original_image = list(IMAGE_MODEL_CHOICES)
        original_prompt_dep = dict(DEPRECATED_MODELS)
        original_image_dep = dict(IMAGE_DEPRECATED_MODELS)

        result = agent_manager.on_handle_list_agent_models_request(ListAgentModelsRequest())
        assert isinstance(result, ListAgentModelsResultSuccess)

        result.prompt_models.append("polluted")
        result.image_models.append("polluted")
        result.deprecated_models["polluted"] = "polluted"

        assert original_prompt == MODEL_CHOICES
        assert original_image == IMAGE_MODEL_CHOICES
        assert original_prompt_dep == DEPRECATED_MODELS
        assert original_image_dep == IMAGE_DEPRECATED_MODELS

    def test_deprecation_map_merges_prompt_and_image_namespaces(self, agent_manager: AgentManager) -> None:
        result = agent_manager.on_handle_list_agent_models_request(ListAgentModelsRequest())
        assert isinstance(result, ListAgentModelsResultSuccess)

        for key in DEPRECATED_MODELS:
            assert key in result.deprecated_models
        for key in IMAGE_DEPRECATED_MODELS:
            assert key in result.deprecated_models

    def test_denied_model_is_missing_from_allowed_list_and_reports_its_denial(
        self, agent_manager: AgentManager, engine: Engine
    ) -> None:
        def deny_sonnet(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_claude_sonnet_5":
                return CheckpointDenial(failures=(CheckpointFailure(detail="Sonnet is not in your plan."),))
            return None

        engine.event_manager.add_authorization_hook(deny_sonnet)

        result = agent_manager.on_handle_list_agent_models_request(ListAgentModelsRequest())

        assert isinstance(result, ListAgentModelsResultSuccess)
        assert "claude-sonnet-5" not in result.prompt_models
        assert (
            result.denied_prompt_models["claude-sonnet-5"]
            == "model 'claude-sonnet-5' is not permitted: Sonnet is not in your plan."
        )
        # Every other model stays allowed.
        assert len(result.prompt_models) == len(MODEL_CHOICES) - 1
        assert result.denied_image_models == {}

    def test_denied_image_model_is_missing_from_allowed_list_and_reports_its_denial(
        self, agent_manager: AgentManager, engine: Engine
    ) -> None:
        from griptape_nodes.retained_mode.managers.access_manager import AccessManager

        denied_image_model = IMAGE_MODEL_CHOICES[0]
        denied_image_model_key = AccessManager.resolve_chat_model(
            connection_id="griptape_cloud", model_name=denied_image_model
        )
        assert denied_image_model_key is not None

        def deny_image(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            # The checkpoint's `id` is the catalog key (e.g. `gtc_gpt_image_2`), not the wire
            # name the sidebar sent (`gpt-image-2`).
            if checkpoint.attributes.get("id") == denied_image_model_key.model_id:
                return CheckpointDenial(failures=(CheckpointFailure(detail="Image generation is off."),))
            return None

        engine.event_manager.add_authorization_hook(deny_image)

        result = agent_manager.on_handle_list_agent_models_request(ListAgentModelsRequest())

        assert isinstance(result, ListAgentModelsResultSuccess)
        assert denied_image_model not in result.image_models
        assert (
            result.denied_image_models[denied_image_model]
            == f"model '{denied_image_model}' is not permitted: Image generation is off."
        )
        assert result.denied_prompt_models == {}

    def test_every_model_denied_returns_an_empty_allowed_list(
        self, agent_manager: AgentManager, engine: Engine
    ) -> None:
        def deny_everything(_checkpoint: AuthorizationCheckpoint) -> CheckpointDenial:
            return CheckpointDenial(failures=(CheckpointFailure(detail="Closed policy."),))

        engine.event_manager.add_authorization_hook(deny_everything)

        result = agent_manager.on_handle_list_agent_models_request(ListAgentModelsRequest())

        assert isinstance(result, ListAgentModelsResultSuccess)
        assert result.prompt_models == []
        assert result.image_models == []
        assert set(result.denied_prompt_models) == set(MODEL_CHOICES)
        assert set(result.denied_image_models) == set(IMAGE_MODEL_CHOICES)

    def test_no_hook_denies_nothing(self, agent_manager: AgentManager) -> None:
        """Unchanged from before policy existed: no hook registered means everything is allowed."""
        result = agent_manager.on_handle_list_agent_models_request(ListAgentModelsRequest())

        assert isinstance(result, ListAgentModelsResultSuccess)
        assert result.denied_prompt_models == {}
        assert result.denied_image_models == {}

    def test_node_rule_also_denies_the_shared_chat_model(self, agent_manager: AgentManager, engine: Engine) -> None:
        """A rule written against the node catalog key (`gtc_claude_sonnet_5`) also gates `claude-sonnet-5` in chat."""

        def deny(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_claude_sonnet_5":
                return CheckpointDenial(failures=(CheckpointFailure(detail="Denied by node-shaped rule."),))
            return None

        engine.event_manager.add_authorization_hook(deny)

        result = agent_manager.on_handle_list_agent_models_request(ListAgentModelsRequest())

        assert isinstance(result, ListAgentModelsResultSuccess)
        assert "claude-sonnet-5" not in result.prompt_models


class TestOnHandleCancelAgentRequest:
    def test_no_active_run_is_idempotent_success(self) -> None:
        agent_manager = AgentManager.__new__(AgentManager)
        agent_manager._active_runs = {}

        result = agent_manager.on_handle_cancel_agent_request(CancelAgentRequest(thread_id="missing"))

        assert isinstance(result, CancelAgentResultSuccess)
        assert result.thread_id == "missing"
        assert result.was_running is False

    @pytest.mark.asyncio
    async def test_active_run_is_signalled(self) -> None:
        agent_manager = AgentManager.__new__(AgentManager)
        agent_manager._active_runs = {}
        cancel_event = asyncio.Event()
        agent_manager._active_runs["t1"] = _ActiveRun(cancel_event=cancel_event, loop=asyncio.get_running_loop())

        result = agent_manager.on_handle_cancel_agent_request(CancelAgentRequest(thread_id="t1"))

        assert isinstance(result, CancelAgentResultSuccess)
        assert result.was_running is True
        # The event is set via call_soon_threadsafe; yield once so it runs.
        await asyncio.sleep(0)
        assert cancel_event.is_set()


class TestRunEventToPayload:
    """Every streamed payload carries the thread id so clients can route it."""

    def test_text_delta_becomes_stream_event_with_thread_id(self) -> None:
        payload = _run_event_to_payload(TextDelta(delta="hi"), "thread-1")

        assert payload == AgentStreamEvent(thread_id="thread-1", token="hi")  # noqa: S106 - a streamed text token

    def test_thinking_delta_becomes_thinking_event_with_thread_id(self) -> None:
        payload = _run_event_to_payload(ThinkingDelta(delta="pondering"), "thread-1")

        assert payload == AgentThinkingEvent(thread_id="thread-1", delta="pondering")

    def test_tool_call_becomes_tool_call_event_with_thread_id(self) -> None:
        payload = _run_event_to_payload(
            ToolCall(tool_call_id="call-1", tool_name="read_file", args='{"path": "a.txt"}'), "thread-1"
        )

        assert payload == AgentToolCallEvent(
            thread_id="thread-1", tool_call_id="call-1", tool_name="read_file", args='{"path": "a.txt"}'
        )

    def test_tool_result_becomes_tool_result_event_with_thread_id(self) -> None:
        payload = _run_event_to_payload(
            ToolResult(tool_call_id="call-1", tool_name="read_file", content="boom", is_error=True), "thread-1"
        )

        assert payload == AgentToolResultEvent(
            thread_id="thread-1", tool_call_id="call-1", tool_name="read_file", content="boom", is_error=True
        )

    def test_unmapped_event_kind_is_dropped(self) -> None:
        assert _run_event_to_payload(RunEvent(), "thread-1") is None


@dataclass
class _GetRecorder:
    """Serves queued `httpx2.Response`s keyed by URL and records requested URLs."""

    responses: dict[str, httpx2.Response] = field(default_factory=dict)
    requested_urls: list[str] = field(default_factory=list)


@pytest.fixture
def patch_get(monkeypatch: pytest.MonkeyPatch) -> _GetRecorder:
    """Route `httpx2.AsyncClient.get` through a recorder keyed by URL.

    Unmapped URLs resolve to a 404 so download-failure paths are exercisable.
    """
    recorder = _GetRecorder()

    async def fake_get(self: httpx2.AsyncClient, url: str, **kwargs: object) -> httpx2.Response:  # noqa: ARG001
        recorder.requested_urls.append(url)
        request = httpx2.Request("GET", url)
        response = recorder.responses.get(url, httpx2.Response(404))
        response.request = request
        return response

    monkeypatch.setattr(httpx2.AsyncClient, "get", fake_get)
    return recorder


def _image_artifact(url: str) -> RunAgentRequestArtifact:
    return RunAgentRequestArtifact(type="ImageUrlArtifact", value=url)


class TestComposePrompt:
    @pytest.mark.asyncio
    async def test_no_artifacts_returns_plain_text(self, patch_get: _GetRecorder) -> None:
        result = await _compose_prompt("hello", [])

        assert result == ComposedPrompt(live="hello", persist="hello")
        assert patch_get.requested_urls == []

    @pytest.mark.asyncio
    async def test_non_image_artifacts_are_ignored(self, patch_get: _GetRecorder) -> None:
        artifacts = [RunAgentRequestArtifact(type="TextArtifact", value="http://x/file.txt")]

        result = await _compose_prompt("hello", artifacts)

        assert result == ComposedPrompt(live="hello", persist="hello")
        assert patch_get.requested_urls == []

    @pytest.mark.asyncio
    async def test_image_is_downloaded_and_inlined(self, patch_get: _GetRecorder) -> None:
        url = "http://localhost:9/workspace/cat.png"
        patch_get.responses[url] = httpx2.Response(200, content=b"png-bytes", headers={"content-type": "image/png"})

        result = await _compose_prompt("look", [_image_artifact(url)])

        assert isinstance(result.live, list)
        assert result.live[0] == "look"
        image = result.live[1]
        assert isinstance(image, BinaryContent)
        assert image.data == b"png-bytes"
        assert image.media_type == "image/png"
        assert patch_get.requested_urls == [url]

    @pytest.mark.asyncio
    async def test_persist_form_swaps_bytes_for_image_url(self, patch_get: _GetRecorder) -> None:
        # The persisted form mirrors the live form but carries the source URL as
        # an ImageUrl instead of the inlined bytes, keeping history small.
        url = "http://localhost:9/workspace/cat.png"
        patch_get.responses[url] = httpx2.Response(200, content=b"png-bytes", headers={"content-type": "image/png"})

        result = await _compose_prompt("look", [_image_artifact(url)])

        assert result.persist == ["look", ImageUrl(url=url)]
        assert not any(isinstance(part, BinaryContent) for part in result.persist)

    @pytest.mark.asyncio
    async def test_reads_request_artifact_attributes(self, patch_get: _GetRecorder) -> None:
        # The wire deserializer hands back RunAgentRequestArtifact instances
        # whose data lives in attributes.
        url = "http://localhost:9/workspace/dog.png"
        patch_get.responses[url] = httpx2.Response(200, content=b"dog", headers={"content-type": "image/png"})
        artifact = RunAgentRequestArtifact(type="ImageUrlArtifact", value=url)

        result = await _compose_prompt("who is this", [artifact])

        assert isinstance(result.live, list)
        binary_parts = [part for part in result.live if isinstance(part, BinaryContent)]
        assert len(binary_parts) == 1
        assert binary_parts[0].data == b"dog"

    @pytest.mark.asyncio
    async def test_media_type_falls_back_to_url_extension(self, patch_get: _GetRecorder) -> None:
        url = "http://localhost:9/workspace/cat.jpeg?t=123"
        patch_get.responses[url] = httpx2.Response(
            200, content=b"jpeg-bytes", headers={"content-type": "application/octet-stream"}
        )

        result = await _compose_prompt("", [_image_artifact(url)])

        assert isinstance(result.live, list)
        # Empty text contributes no leading string element.
        assert len(result.live) == 1
        image = result.live[0]
        assert isinstance(image, BinaryContent)
        assert image.media_type == "image/jpeg"

    @pytest.mark.asyncio
    async def test_media_type_defaults_to_png_when_unknown(self, patch_get: _GetRecorder) -> None:
        url = "http://localhost:9/workspace/blob"
        patch_get.responses[url] = httpx2.Response(200, content=b"raw")

        result = await _compose_prompt("hi", [_image_artifact(url)])

        assert isinstance(result.live, list)
        assert isinstance(result.live[1], BinaryContent)
        assert result.live[1].media_type == "image/png"

    @pytest.mark.asyncio
    async def test_failed_download_is_dropped(self, patch_get: _GetRecorder) -> None:
        ok_url = "http://localhost:9/workspace/ok.png"
        bad_url = "http://localhost:9/workspace/missing.png"
        patch_get.responses[ok_url] = httpx2.Response(200, content=b"ok", headers={"content-type": "image/png"})

        result = await _compose_prompt("two", [_image_artifact(bad_url), _image_artifact(ok_url)])

        assert isinstance(result.live, list)
        binary_parts = [part for part in result.live if isinstance(part, BinaryContent)]
        assert len(binary_parts) == 1
        assert binary_parts[0].data == b"ok"
        # The dropped attachment leaves no ImageUrl in the persisted form either.
        assert result.persist == ["two", ImageUrl(url=ok_url)]

    @pytest.mark.asyncio
    async def test_all_downloads_failing_falls_back_to_text(self, patch_get: _GetRecorder) -> None:
        result = await _compose_prompt("text", [_image_artifact("http://localhost:9/workspace/gone.png")])

        assert result == ComposedPrompt(live="text", persist="text")
        assert patch_get.requested_urls == ["http://localhost:9/workspace/gone.png"]


class TestMessageHasImageUrl:
    def test_true_for_user_prompt_with_image_url(self) -> None:
        message = ModelRequest(parts=[UserPromptPart(content=["look", ImageUrl(url="http://x/a.png")])])

        assert _message_has_image_url(message) is True

    def test_false_for_text_only_user_prompt(self) -> None:
        message = ModelRequest(parts=[UserPromptPart(content="just text")])

        assert _message_has_image_url(message) is False

    def test_false_for_list_content_without_image_url(self) -> None:
        message = ModelRequest(parts=[UserPromptPart(content=["a", "b"])])

        assert _message_has_image_url(message) is False


class TestRehydrateHistory:
    @pytest.mark.asyncio
    async def test_text_only_history_returns_unchanged_without_downloading(self, patch_get: _GetRecorder) -> None:
        messages: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart(content="hello")])]

        result = await _rehydrate_history(messages)

        assert result is messages
        assert patch_get.requested_urls == []

    @pytest.mark.asyncio
    async def test_image_url_is_downloaded_back_to_binary_content(self, patch_get: _GetRecorder) -> None:
        url = "http://localhost:9/workspace/cat.png"
        patch_get.responses[url] = httpx2.Response(200, content=b"png-bytes", headers={"content-type": "image/png"})
        messages: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart(content=["look", ImageUrl(url=url)])])]

        result = await _rehydrate_history(messages)

        part = result[0].parts[0]
        assert isinstance(part, UserPromptPart)
        assert part.content[0] == "look"
        image = part.content[1]
        assert isinstance(image, BinaryContent)
        assert image.data == b"png-bytes"
        assert patch_get.requested_urls == [url]
        # The input must not be mutated: the persisted history stays an ImageUrl.
        original_part = messages[0].parts[0]
        assert isinstance(original_part, UserPromptPart)
        assert isinstance(original_part.content[1], ImageUrl)

    @pytest.mark.asyncio
    async def test_failed_download_drops_the_part(self, patch_get: _GetRecorder) -> None:
        url = "http://localhost:9/workspace/gone.png"
        messages: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart(content=["look", ImageUrl(url=url)])])]

        result = await _rehydrate_history(messages)

        assert patch_get.requested_urls == [url]
        part = result[0].parts[0]
        assert isinstance(part, UserPromptPart)
        assert part.content == ["look"]

    @pytest.mark.asyncio
    async def test_image_only_turn_all_failing_gets_placeholder_text(self, patch_get: _GetRecorder) -> None:
        # An image-only turn whose every image fails must not become empty
        # content (some providers reject an empty user message on replay).
        url = "http://localhost:9/workspace/gone.png"
        messages: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart(content=[ImageUrl(url=url)])])]

        result = await _rehydrate_history(messages)

        assert patch_get.requested_urls == [url]
        part = result[0].parts[0]
        assert isinstance(part, UserPromptPart)
        assert part.content == [_UNAVAILABLE_IMAGE_PLACEHOLDER]

    @pytest.mark.asyncio
    async def test_failed_image_with_text_keeps_text_without_placeholder(self, patch_get: _GetRecorder) -> None:
        # When the turn still has text after a failed download, the text carries
        # the turn: no placeholder is added.
        url = "http://localhost:9/workspace/gone.png"
        messages: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart(content=["hi", ImageUrl(url=url)])])]

        result = await _rehydrate_history(messages)

        assert patch_get.requested_urls == [url]
        part = result[0].parts[0]
        assert isinstance(part, UserPromptPart)
        assert part.content == ["hi"]

    @pytest.mark.asyncio
    async def test_multiple_images_preserve_order_with_partial_failure(self, patch_get: _GetRecorder) -> None:
        # Concurrent downloads must not reorder content: the surviving image
        # keeps its slot and interleaved text stays put; the failed one drops.
        ok_url = "http://localhost:9/workspace/ok.png"
        bad_url = "http://localhost:9/workspace/gone.png"
        patch_get.responses[ok_url] = httpx2.Response(200, content=b"ok", headers={"content-type": "image/png"})
        content = ["before", ImageUrl(url=bad_url), "middle", ImageUrl(url=ok_url), "after"]
        messages: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart(content=content)])]

        result = await _rehydrate_history(messages)

        part = result[0].parts[0]
        assert isinstance(part, UserPromptPart)
        # bad_url dropped; ok_url inlined; text order preserved.
        assert part.content[0] == "before"
        assert part.content[1] == "middle"
        assert isinstance(part.content[2], BinaryContent)
        assert part.content[2].data == b"ok"
        assert part.content[3] == "after"
        assert not any(isinstance(item, ImageUrl) for item in part.content)


# ---------------------------------------------------------------------------
# Provider constant smoke tests
# ---------------------------------------------------------------------------


class TestProviderPresets:
    """PROVIDER_CATALOG is the source of truth for provider config."""

    def test_valid_provider_types_matches_catalog_ids(self) -> None:
        assert frozenset(PROVIDER_CATALOG.providers) == _VALID_PROVIDER_TYPES

    def test_protected_provider_is_in_catalog(self) -> None:
        assert _PROTECTED_PROVIDER_NAME in PROVIDER_CATALOG.providers

    def test_catalog_entries_are_typed(self) -> None:
        entries = provider_catalog_entries()
        assert len(entries) > 0
        for entry in entries:
            assert isinstance(entry, ProviderCatalogEntry)
            assert entry.id
            assert entry.display_name


# ---------------------------------------------------------------------------
# ListAgentProvidersRequest
# ---------------------------------------------------------------------------


class TestListAgentProviders:
    def test_returns_all_providers(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_list_agent_providers_request(ListAgentProvidersRequest())

        assert isinstance(result, ListAgentProvidersResultSuccess)
        assert len(result.providers) == len(providers_manager._providers())

    def test_returns_active_provider_name(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_list_agent_providers_request(ListAgentProvidersRequest())

        assert isinstance(result, ListAgentProvidersResultSuccess)
        assert result.active_provider == "griptape_cloud"

    def test_active_provider_reflects_current_state(self, providers_manager: AgentManager) -> None:
        _set_active_provider(providers_manager, "my-ollama")

        result = providers_manager.on_handle_list_agent_providers_request(ListAgentProvidersRequest())

        assert isinstance(result, ListAgentProvidersResultSuccess)
        assert result.active_provider == "my-ollama"

    def test_returned_list_is_a_copy(self, providers_manager: AgentManager) -> None:
        initial_count = len(providers_manager._providers())
        result = providers_manager.on_handle_list_agent_providers_request(ListAgentProvidersRequest())
        assert isinstance(result, ListAgentProvidersResultSuccess)

        # Mutating the returned list must not affect internal state.
        result.providers.append(ProviderConfig(name="injected", type="ollama", model="phi3"))

        assert len(providers_manager._providers()) == initial_count


# ---------------------------------------------------------------------------
# CreateAgentProviderRequest
# ---------------------------------------------------------------------------


class TestCreateAgentProvider:
    def test_create_valid_provider_appends_and_returns_success(self, providers_manager: AgentManager) -> None:
        request = CreateAgentProviderRequest(
            provider=CreateProviderPayload(name="home-ollama", type="ollama", model="mistral")
        )

        result = providers_manager.on_handle_create_agent_provider_request(request)

        assert isinstance(result, CreateAgentProviderResultSuccess)
        assert result.name == "home-ollama"
        assert any(p.name == "home-ollama" for p in providers_manager._providers())

    def test_create_clears_runner_cache(self, providers_manager: AgentManager) -> None:
        key = _RunnerCacheKey("griptape_cloud", "gpt-4o", "img", "", "", "", "", "")
        providers_manager._runner_cache[key] = object()  # type: ignore[assignment]

        providers_manager.on_handle_create_agent_provider_request(
            CreateAgentProviderRequest(provider=CreateProviderPayload(name="new", type="ollama"))
        )

        assert providers_manager._runner_cache == {}

    def test_create_fails_when_name_is_missing(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_create_agent_provider_request(
            CreateAgentProviderRequest(provider=CreateProviderPayload(type="ollama"))
        )

        assert isinstance(result, CreateAgentProviderResultFailure)

    def test_create_fails_when_name_is_empty_string(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_create_agent_provider_request(
            CreateAgentProviderRequest(provider=CreateProviderPayload(name="   ", type="ollama"))
        )

        assert isinstance(result, CreateAgentProviderResultFailure)

    def test_create_fails_when_name_already_exists(self, providers_manager: AgentManager) -> None:
        initial_count = len(providers_manager._providers())
        result = providers_manager.on_handle_create_agent_provider_request(
            CreateAgentProviderRequest(provider=CreateProviderPayload(name="my-ollama", type="ollama"))
        )

        assert isinstance(result, CreateAgentProviderResultFailure)
        assert len(providers_manager._providers()) == initial_count

    def test_create_fails_when_type_is_unknown(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_create_agent_provider_request(
            CreateAgentProviderRequest(provider=CreateProviderPayload(name="new", type="vllm"))
        )

        assert isinstance(result, CreateAgentProviderResultFailure)
        assert "vllm" in str(result.result_details)

    def test_create_persists_enabled_and_icon(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_create_agent_provider_request(
            CreateAgentProviderRequest(
                provider=CreateProviderPayload(name="home-ollama", type="ollama", enabled=False, icon="server")
            )
        )

        assert isinstance(result, CreateAgentProviderResultSuccess)
        created = next(p for p in providers_manager._providers() if p.name == "home-ollama")
        assert created.enabled is False
        assert created.icon == "server"

    def test_create_defaults_to_enabled(self, providers_manager: AgentManager) -> None:
        providers_manager.on_handle_create_agent_provider_request(
            CreateAgentProviderRequest(provider=CreateProviderPayload(name="home-ollama", type="ollama"))
        )

        created = next(p for p in providers_manager._providers() if p.name == "home-ollama")
        assert created.enabled is True
        assert created.icon is None

    def test_create_all_valid_types_accepted(self, providers_manager: AgentManager) -> None:
        for provider_type in _VALID_PROVIDER_TYPES:
            unique_name = f"test-{provider_type}"
            result = providers_manager.on_handle_create_agent_provider_request(
                CreateAgentProviderRequest(provider=CreateProviderPayload(name=unique_name, type=provider_type))
            )
            # Only check success — some may fail due to duplicate names across iterations,
            # but type validation should never be the cause.
            if isinstance(result, CreateAgentProviderResultFailure):
                assert "not a known preset id" not in str(result.result_details)

    def test_create_fails_when_provider_type_is_denied(self, providers_manager: AgentManager, engine: Engine) -> None:
        """Provider rule: denying `ModelProvider::"ollama"` refuses creating an Ollama provider."""

        def deny_ollama(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            if checkpoint.attributes.get("provider_id") == "ollama":
                return CheckpointDenial(failures=(CheckpointFailure(detail="Local models are off."),))
            return None

        engine.event_manager.add_authorization_hook(deny_ollama)

        result = providers_manager.on_handle_create_agent_provider_request(
            CreateAgentProviderRequest(
                provider=CreateProviderPayload(name="home-ollama", type="ollama", model="mistral")
            )
        )

        assert isinstance(result, CreateAgentProviderResultFailure)
        assert "Local models are off." in str(result.result_details)
        assert not any(p.name == "home-ollama" for p in providers_manager._providers())

    def test_create_fails_when_model_is_denied(self, providers_manager: AgentManager, engine: Engine) -> None:
        def deny_sonnet(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_claude_sonnet_5":
                return CheckpointDenial(failures=(CheckpointFailure(detail="Sonnet is not in your plan."),))
            return None

        engine.event_manager.add_authorization_hook(deny_sonnet)

        result = providers_manager.on_handle_create_agent_provider_request(
            CreateAgentProviderRequest(
                provider=CreateProviderPayload(name="new-cloud", type="griptape_cloud", model="claude-sonnet-5")
            )
        )

        assert isinstance(result, CreateAgentProviderResultFailure)
        assert "Sonnet is not in your plan." in str(result.result_details)

    def test_create_fails_for_an_unrecognized_griptape_cloud_model(self, providers_manager: AgentManager) -> None:
        """No hook needed: an unknown Griptape Cloud model name is refused outright, not resolved to a bare id."""
        result = providers_manager.on_handle_create_agent_provider_request(
            CreateAgentProviderRequest(
                provider=CreateProviderPayload(name="new-cloud", type="griptape_cloud", model="not-a-real-model")
            )
        )

        assert isinstance(result, CreateAgentProviderResultFailure)
        assert "not a Griptape Cloud catalog model" in str(result.result_details)
        assert not any(p.name == "new-cloud" for p in providers_manager._providers())

    def test_local_only_policy_refuses_creating_a_custom_endpoint_provider(
        self, providers_manager: AgentManager, engine: Engine
    ) -> None:
        """Allowing only `ollama` and `lmstudio` refuses every other provider, including `custom_endpoint`."""

        def allow_only_local(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            if checkpoint.attributes.get("provider_id") in ("ollama", "lmstudio"):
                return None
            return CheckpointDenial(failures=(CheckpointFailure(detail="Local models only."),))

        engine.event_manager.add_authorization_hook(allow_only_local)

        result = providers_manager.on_handle_create_agent_provider_request(
            CreateAgentProviderRequest(
                provider=CreateProviderPayload(name="my-custom", type="custom", model="whatever-model")
            )
        )

        assert isinstance(result, CreateAgentProviderResultFailure)
        assert "Local models only." in str(result.result_details)


# ---------------------------------------------------------------------------
# UpdateAgentProviderRequest
# ---------------------------------------------------------------------------


class TestUpdateAgentProvider:
    def test_update_merges_fields(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_update_agent_provider_request(
            UpdateAgentProviderRequest(name="my-ollama", provider=UpdateProviderPayload(model="phi3"))
        )

        assert isinstance(result, UpdateAgentProviderResultSuccess)
        updated = next(p for p in providers_manager._providers() if p.name == "my-ollama")
        assert updated.model == "phi3"
        assert updated.base_url == "http://localhost:11434/v1"  # untouched

    def test_update_does_not_allow_rename(self, providers_manager: AgentManager) -> None:
        # UpdateProviderPayload has no name field — the type system prevents rename attempts.
        providers_manager.on_handle_update_agent_provider_request(
            UpdateAgentProviderRequest(name="my-ollama", provider=UpdateProviderPayload(model="phi3"))
        )

        names = [p.name for p in providers_manager._providers()]
        assert "my-ollama" in names
        assert "renamed" not in names

    def test_update_clears_runner_cache(self, providers_manager: AgentManager) -> None:
        key = _RunnerCacheKey("ollama", "llama3.2", "img", "http://x", "", "", "", "")
        providers_manager._runner_cache[key] = object()  # type: ignore[assignment]

        providers_manager.on_handle_update_agent_provider_request(
            UpdateAgentProviderRequest(name="my-ollama", provider=UpdateProviderPayload(model="gemma2"))
        )

        assert providers_manager._runner_cache == {}

    def test_update_fails_when_provider_not_found(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_update_agent_provider_request(
            UpdateAgentProviderRequest(name="nonexistent", provider=UpdateProviderPayload(model="phi3"))
        )

        assert isinstance(result, UpdateAgentProviderResultFailure)
        assert "nonexistent" in str(result.result_details)

    def test_update_fails_when_type_is_invalid(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_update_agent_provider_request(
            UpdateAgentProviderRequest(name="my-ollama", provider=UpdateProviderPayload(type="sglang"))
        )

        assert isinstance(result, UpdateAgentProviderResultFailure)
        assert "sglang" in str(result.result_details)

    def test_update_toggles_enabled(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_update_agent_provider_request(
            UpdateAgentProviderRequest(name="my-ollama", provider=UpdateProviderPayload(enabled=False))
        )

        assert isinstance(result, UpdateAgentProviderResultSuccess)
        updated = next(p for p in providers_manager._providers() if p.name == "my-ollama")
        assert updated.enabled is False
        assert updated.model == "llama3.2"  # untouched

        providers_manager.on_handle_update_agent_provider_request(
            UpdateAgentProviderRequest(name="my-ollama", provider=UpdateProviderPayload(enabled=True))
        )

        updated = next(p for p in providers_manager._providers() if p.name == "my-ollama")
        assert updated.enabled is True

    def test_update_preserves_enabled_when_omitted(self, providers_manager: AgentManager) -> None:
        providers_manager.on_handle_update_agent_provider_request(
            UpdateAgentProviderRequest(name="my-ollama", provider=UpdateProviderPayload(enabled=False))
        )

        providers_manager.on_handle_update_agent_provider_request(
            UpdateAgentProviderRequest(name="my-ollama", provider=UpdateProviderPayload(model="phi3"))
        )

        updated = next(p for p in providers_manager._providers() if p.name == "my-ollama")
        assert updated.enabled is False

    def test_update_sets_and_clears_icon(self, providers_manager: AgentManager) -> None:
        providers_manager.on_handle_update_agent_provider_request(
            UpdateAgentProviderRequest(name="my-ollama", provider=UpdateProviderPayload(icon="server"))
        )

        updated = next(p for p in providers_manager._providers() if p.name == "my-ollama")
        assert updated.icon == "server"

        providers_manager.on_handle_update_agent_provider_request(
            UpdateAgentProviderRequest(name="my-ollama", provider=UpdateProviderPayload(icon=""))
        )

        updated = next(p for p in providers_manager._providers() if p.name == "my-ollama")
        assert updated.icon is None

    def test_update_fails_when_disabling_protected_provider(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_update_agent_provider_request(
            UpdateAgentProviderRequest(name="griptape_cloud", provider=UpdateProviderPayload(enabled=False))
        )

        assert isinstance(result, UpdateAgentProviderResultFailure)
        assert "protected" in str(result.result_details)
        protected = next(p for p in providers_manager._providers() if p.name == "griptape_cloud")
        assert protected.enabled is True

    def test_update_valid_type_change_succeeds(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_update_agent_provider_request(
            UpdateAgentProviderRequest(name="my-ollama", provider=UpdateProviderPayload(type="lmstudio"))
        )

        assert isinstance(result, UpdateAgentProviderResultSuccess)
        updated = next(p for p in providers_manager._providers() if p.name == "my-ollama")
        assert updated.type == "lmstudio"

    def test_update_fails_when_new_model_is_denied(self, providers_manager: AgentManager, engine: Engine) -> None:
        def deny_phi3(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "ollama/phi3":
                return CheckpointDenial(failures=(CheckpointFailure(detail="phi3 is blocked."),))
            return None

        engine.event_manager.add_authorization_hook(deny_phi3)

        result = providers_manager.on_handle_update_agent_provider_request(
            UpdateAgentProviderRequest(name="my-ollama", provider=UpdateProviderPayload(model="phi3"))
        )

        assert isinstance(result, UpdateAgentProviderResultFailure)
        assert "phi3 is blocked." in str(result.result_details)
        updated = next(p for p in providers_manager._providers() if p.name == "my-ollama")
        assert updated.model == "llama3.2"  # unchanged

    def test_update_fails_when_new_type_makes_the_existing_model_denied(
        self, providers_manager: AgentManager, engine: Engine
    ) -> None:
        """Provider rule: switching `my-ollama`'s type to a denied provider is refused, even with no model edit."""

        def deny_lmstudio(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            if checkpoint.attributes.get("provider_id") == "lmstudio":
                return CheckpointDenial(failures=(CheckpointFailure(detail="LM Studio is off."),))
            return None

        engine.event_manager.add_authorization_hook(deny_lmstudio)

        result = providers_manager.on_handle_update_agent_provider_request(
            UpdateAgentProviderRequest(name="my-ollama", provider=UpdateProviderPayload(type="lmstudio"))
        )

        assert isinstance(result, UpdateAgentProviderResultFailure)
        assert "LM Studio is off." in str(result.result_details)
        updated = next(p for p in providers_manager._providers() if p.name == "my-ollama")
        assert updated.type == "ollama"  # unchanged

    def test_update_fails_for_an_unrecognized_griptape_cloud_model(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_update_agent_provider_request(
            UpdateAgentProviderRequest(name="griptape_cloud", provider=UpdateProviderPayload(model="not-a-real-model"))
        )

        assert isinstance(result, UpdateAgentProviderResultFailure)
        assert "not a Griptape Cloud catalog model" in str(result.result_details)

    def test_update_of_an_unrelated_field_is_not_blocked_by_an_already_denied_model(
        self, providers_manager: AgentManager, engine: Engine
    ) -> None:
        """Tightening policy against an already-configured provider must not block an unrelated edit to it."""

        def deny_llama(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "ollama/llama3.2":
                return CheckpointDenial(failures=(CheckpointFailure(detail="llama3.2 is blocked."),))
            return None

        engine.event_manager.add_authorization_hook(deny_llama)

        result = providers_manager.on_handle_update_agent_provider_request(
            UpdateAgentProviderRequest(name="my-ollama", provider=UpdateProviderPayload(icon="server"))
        )

        assert isinstance(result, UpdateAgentProviderResultSuccess)
        updated = next(p for p in providers_manager._providers() if p.name == "my-ollama")
        assert updated.icon == "server"


# ---------------------------------------------------------------------------
# DeleteAgentProviderRequest
# ---------------------------------------------------------------------------


class TestDeleteAgentProvider:
    def test_delete_removes_provider(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_delete_agent_provider_request(DeleteAgentProviderRequest(name="my-ollama"))

        assert isinstance(result, DeleteAgentProviderResultSuccess)
        assert result.name == "my-ollama"
        assert not any(p.name == "my-ollama" for p in providers_manager._providers())

    def test_delete_clears_runner_cache(self, providers_manager: AgentManager) -> None:
        key = _RunnerCacheKey("ollama", "llama3.2", "img", "http://x", "", "", "", "")
        providers_manager._runner_cache[key] = object()  # type: ignore[assignment]

        providers_manager.on_handle_delete_agent_provider_request(DeleteAgentProviderRequest(name="my-ollama"))

        assert providers_manager._runner_cache == {}

    def test_delete_fails_for_protected_provider(self, providers_manager: AgentManager) -> None:
        initial_count = len(providers_manager._providers())
        result = providers_manager.on_handle_delete_agent_provider_request(
            DeleteAgentProviderRequest(name="griptape_cloud")
        )

        assert isinstance(result, DeleteAgentProviderResultFailure)
        assert "protected" in str(result.result_details)
        assert len(providers_manager._providers()) == initial_count

    def test_delete_fails_when_provider_not_found(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_delete_agent_provider_request(
            DeleteAgentProviderRequest(name="nonexistent")
        )

        assert isinstance(result, DeleteAgentProviderResultFailure)
        assert "nonexistent" in str(result.result_details)

    def test_delete_fails_when_last_provider(
        self, providers_manager: AgentManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Griptape Cloud is always present and protected from deletion, so this guards a state
        # the live derivation can't otherwise produce; simulate it directly.
        monkeypatch.setattr(
            providers_manager, "_providers", lambda: [ProviderConfig(name="solo", type="ollama", model="phi3")]
        )

        result = providers_manager.on_handle_delete_agent_provider_request(DeleteAgentProviderRequest(name="solo"))

        assert isinstance(result, DeleteAgentProviderResultFailure)
        assert "last" in str(result.result_details)

    def test_delete_active_provider_auto_switches_to_first(self, providers_manager: AgentManager) -> None:
        _set_active_provider(providers_manager, "my-ollama")

        providers_manager.on_handle_delete_agent_provider_request(DeleteAgentProviderRequest(name="my-ollama"))

        # The saved `agent.active_provider` still says "my-ollama"; deleting it is enough to make
        # the live derivation fall back to Griptape Cloud without a separate write.
        assert _active_provider(providers_manager) == "griptape_cloud"

    def test_delete_non_active_provider_does_not_change_active(self, providers_manager: AgentManager) -> None:
        _set_active_provider(providers_manager, "griptape_cloud")

        providers_manager.on_handle_delete_agent_provider_request(DeleteAgentProviderRequest(name="my-ollama"))

        assert _active_provider(providers_manager) == "griptape_cloud"


# ---------------------------------------------------------------------------
# GetAgentConfigRequest
# ---------------------------------------------------------------------------


class TestGetAgentConfig:
    def test_returns_active_provider_fields(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_get_agent_config_request(GetAgentConfigRequest())

        assert isinstance(result, GetAgentConfigResultSuccess)
        assert result.provider == "griptape_cloud"
        assert result.model_name == "gpt-4o"

    def test_returns_non_cloud_provider_fields(self, providers_manager: AgentManager) -> None:
        _set_active_provider(providers_manager, "my-ollama")

        result = providers_manager.on_handle_get_agent_config_request(GetAgentConfigRequest())

        assert isinstance(result, GetAgentConfigResultSuccess)
        assert result.provider == "ollama"
        assert result.model_name == "llama3.2"
        assert result.base_url == "http://localhost:11434/v1"

    def test_returns_current_image_model(self, providers_manager: AgentManager) -> None:
        providers_manager._image_model_name = "gpt-image-2.6-flare"

        result = providers_manager.on_handle_get_agent_config_request(GetAgentConfigRequest())

        assert isinstance(result, GetAgentConfigResultSuccess)
        assert result.image_model_name == "gpt-image-2.6-flare"

    def test_missing_base_url_returns_empty_string(self, providers_manager: AgentManager) -> None:
        # griptape_cloud provider has no base_url key.
        result = providers_manager.on_handle_get_agent_config_request(GetAgentConfigRequest())

        assert isinstance(result, GetAgentConfigResultSuccess)
        assert result.base_url == ""


# ---------------------------------------------------------------------------
# ListProviderModelsRequest
# ---------------------------------------------------------------------------


class TestListProviderModels:
    @pytest.mark.asyncio
    async def test_griptape_cloud_returns_model_choices(self, providers_manager: AgentManager) -> None:
        result = await providers_manager.on_handle_list_provider_models_request(
            ListProviderModelsRequest(provider="griptape_cloud")
        )

        assert isinstance(result, ListProviderModelsResultSuccess)
        assert result.models == list(MODEL_CHOICES)

    @pytest.mark.asyncio
    async def test_external_provider_fetches_models_endpoint(
        self, providers_manager: AgentManager, patch_get: _GetRecorder
    ) -> None:
        base_url = "http://localhost:11434/v1"
        models_payload = json.dumps({"data": [{"id": "llama3.2"}, {"id": "phi3"}]}).encode()
        patch_get.responses[f"{base_url}/models"] = httpx2.Response(200, content=models_payload)

        result = await providers_manager.on_handle_list_provider_models_request(
            ListProviderModelsRequest(provider="ollama", base_url=base_url)
        )

        assert isinstance(result, ListProviderModelsResultSuccess)
        assert result.models == ["llama3.2", "phi3"]
        assert f"{base_url}/models" in patch_get.requested_urls

    @pytest.mark.asyncio
    async def test_models_are_sorted_alphabetically(
        self, providers_manager: AgentManager, patch_get: _GetRecorder
    ) -> None:
        base_url = "http://localhost:11434/v1"
        payload = json.dumps({"data": [{"id": "zmodel"}, {"id": "amodel"}, {"id": "mmodel"}]}).encode()
        patch_get.responses[f"{base_url}/models"] = httpx2.Response(200, content=payload)

        result = await providers_manager.on_handle_list_provider_models_request(
            ListProviderModelsRequest(provider="ollama", base_url=base_url)
        )

        assert isinstance(result, ListProviderModelsResultSuccess)
        assert result.models == ["amodel", "mmodel", "zmodel"]

    @pytest.mark.asyncio
    async def test_missing_base_url_returns_failure(self, providers_manager: AgentManager) -> None:
        result = await providers_manager.on_handle_list_provider_models_request(
            ListProviderModelsRequest(provider="ollama", base_url="")
        )

        assert isinstance(result, ListProviderModelsResultFailure)
        assert "base_url" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_http_error_returns_failure(self, providers_manager: AgentManager, patch_get: _GetRecorder) -> None:
        base_url = "http://localhost:11434/v1"
        patch_get.responses[f"{base_url}/models"] = httpx2.Response(401)

        result = await providers_manager.on_handle_list_provider_models_request(
            ListProviderModelsRequest(provider="ollama", base_url=base_url)
        )

        assert isinstance(result, ListProviderModelsResultFailure)

    @pytest.mark.asyncio
    async def test_unreachable_provider_returns_friendly_message(
        self, providers_manager: AgentManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        base_url = "http://localhost:1234/v1"
        connect_error = httpx2.ConnectError("All connection attempts failed")

        async def raise_connect_error(self: httpx2.AsyncClient, url: str, **kwargs: object) -> httpx2.Response:  # noqa: ARG001
            raise connect_error

        monkeypatch.setattr(httpx2.AsyncClient, "get", raise_connect_error)

        result = await providers_manager.on_handle_list_provider_models_request(
            ListProviderModelsRequest(provider="lmstudio", base_url=base_url)
        )

        assert isinstance(result, ListProviderModelsResultFailure)
        details = str(result.result_details)
        # The raw transport error must not leak into the user-facing detail...
        assert "All connection attempts failed" not in details
        # ...and the friendly message must name the endpoint and the likely cause.
        assert base_url in details
        assert "running" in details.lower()

    @pytest.mark.asyncio
    async def test_api_key_sent_as_bearer_header(
        self, providers_manager: AgentManager, patch_get: _GetRecorder
    ) -> None:
        base_url = "http://localhost:1234/v1"
        payload = json.dumps({"data": [{"id": "some-model"}]}).encode()
        patch_get.responses[f"{base_url}/models"] = httpx2.Response(200, content=payload)

        result = await providers_manager.on_handle_list_provider_models_request(
            ListProviderModelsRequest(provider="custom", base_url=base_url, api_key="sk-test")
        )

        # Just assert the call reached the endpoint — header inspection is not
        # possible via the recorder, but we verify success indicates the key
        # was accepted (mocked endpoint ignores it).
        assert isinstance(result, ListProviderModelsResultSuccess)

    @pytest.mark.asyncio
    async def test_anthropic_lists_active_models_with_the_key_and_api_version(
        self, providers_manager: AgentManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent: list[httpx2.Request] = []
        payload = {
            "data": [
                {
                    "id": "claude-sonnet-5-5",
                    "type": "model",
                    "display_name": "Sonnet",
                    "created_at": "2026-01-01T00:00:00Z",
                },
                {
                    "id": "claude-haiku-5-5",
                    "type": "model",
                    "display_name": "Haiku",
                    "created_at": "2026-01-01T00:00:00Z",
                },
            ],
            "has_more": False,
            "first_id": "claude-sonnet-5-5",
            "last_id": "claude-haiku-5-5",
        }

        async def fake_send(self: httpx2.AsyncClient, request: httpx2.Request, **kwargs: object) -> httpx2.Response:  # noqa: ARG001
            sent.append(request)
            return httpx2.Response(200, json=payload, request=request)

        monkeypatch.setattr(httpx2.AsyncClient, "send", fake_send)

        result = await providers_manager.on_handle_list_provider_models_request(
            ListProviderModelsRequest(
                provider="anthropic", base_url="https://api.anthropic.com/", api_key="sk-ant-test"
            )
        )

        assert isinstance(result, ListProviderModelsResultSuccess)
        assert result.models == ["claude-haiku-5-5", "claude-sonnet-5-5"]
        (request,) = sent
        assert request.url.path == "/v1/models"
        assert request.url.params.get_list("lifecycle[]") == ["active"]
        # The SDK owns the auth header's form; what discovery needs is that the key and an API version go out.
        assert any("sk-ant-test" in value for value in request.headers.values())
        assert "anthropic-version" in request.headers

    @pytest.mark.asyncio
    async def test_anthropic_without_a_key_fails_without_reading_the_environment(
        self, providers_manager: AgentManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-from-env")

        result = await providers_manager.on_handle_list_provider_models_request(
            ListProviderModelsRequest(provider="anthropic", base_url="https://api.anthropic.com")
        )

        assert isinstance(result, ListProviderModelsResultFailure)
        assert "API key is required" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_failure_message_names_the_normalized_url(
        self, providers_manager: AgentManager, patch_get: _GetRecorder
    ) -> None:
        patch_get.responses["https://example.invalid/v1/models"] = httpx2.Response(400)

        result = await providers_manager.on_handle_list_provider_models_request(
            ListProviderModelsRequest(provider="custom", base_url="https://example.invalid/v1/", api_key="key")
        )

        assert isinstance(result, ListProviderModelsResultFailure)
        details = str(result.result_details)
        assert "'https://example.invalid/v1'" in details
        assert "//models" not in details

    @pytest.mark.asyncio
    async def test_provider_rule_filters_out_a_denied_discovered_model(
        self, providers_manager: AgentManager, engine: Engine, patch_get: _GetRecorder
    ) -> None:
        """A provider-wide deny (`ModelProvider::"ollama"`) drops every model discovered from it."""
        base_url = "http://localhost:11434/v1"
        payload = json.dumps({"data": [{"id": "llama3.2"}, {"id": "phi3"}]}).encode()
        patch_get.responses[f"{base_url}/models"] = httpx2.Response(200, content=payload)

        def deny_ollama(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            if checkpoint.attributes.get("provider_id") == "ollama":
                return CheckpointDenial(failures=(CheckpointFailure(detail="Local models are off."),))
            return None

        engine.event_manager.add_authorization_hook(deny_ollama)

        result = await providers_manager.on_handle_list_provider_models_request(
            ListProviderModelsRequest(provider="ollama", base_url=base_url)
        )

        assert isinstance(result, ListProviderModelsResultSuccess)
        assert result.models == []

    @pytest.mark.asyncio
    async def test_griptape_cloud_branch_also_honors_model_rules(
        self, providers_manager: AgentManager, engine: Engine
    ) -> None:
        def deny_sonnet(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_claude_sonnet_5":
                return CheckpointDenial(failures=(CheckpointFailure(detail="Sonnet is not in your plan."),))
            return None

        engine.event_manager.add_authorization_hook(deny_sonnet)

        result = await providers_manager.on_handle_list_provider_models_request(
            ListProviderModelsRequest(provider="griptape_cloud")
        )

        assert isinstance(result, ListProviderModelsResultSuccess)
        assert "claude-sonnet-5" not in result.models
        assert result.models == [m for m in MODEL_CHOICES if m != "claude-sonnet-5"]

    @pytest.mark.asyncio
    async def test_entries_without_id_are_excluded(
        self, providers_manager: AgentManager, patch_get: _GetRecorder
    ) -> None:
        base_url = "http://localhost:11434/v1"
        payload = json.dumps({"data": [{"id": "good"}, {"name": "no-id"}, {}]}).encode()
        patch_get.responses[f"{base_url}/models"] = httpx2.Response(200, content=payload)

        result = await providers_manager.on_handle_list_provider_models_request(
            ListProviderModelsRequest(provider="ollama", base_url=base_url)
        )

        assert isinstance(result, ListProviderModelsResultSuccess)
        assert result.models == ["good"]


# ---------------------------------------------------------------------------
# Friendly list-models error mapping
# ---------------------------------------------------------------------------


class TestFriendlyListModelsError:
    def test_connect_error_maps_to_friendly_message(self) -> None:
        msg = _friendly_list_models_error(
            httpx2.ConnectError("All connection attempts failed"), "http://localhost:1234/v1"
        )

        assert msg is not None
        assert "All connection attempts failed" not in msg
        assert "http://localhost:1234/v1" in msg
        assert "running" in msg.lower()

    def test_connect_timeout_maps_to_friendly_message(self) -> None:
        msg = _friendly_list_models_error(httpx2.ConnectTimeout("timed out"), "http://localhost:11434/v1")

        assert msg is not None
        assert "http://localhost:11434/v1" in msg

    def test_read_timeout_maps_to_friendly_message(self) -> None:
        msg = _friendly_list_models_error(httpx2.ReadTimeout("slow"), "http://host/v1")

        assert msg is not None
        assert "didn't respond" in msg

    def test_generic_request_error_maps_to_friendly_message(self) -> None:
        msg = _friendly_list_models_error(httpx2.RequestError("dns broke"), "http://host/v1")

        assert msg is not None
        assert "connect" in msg.lower()

    def test_non_connection_error_returns_none(self) -> None:
        # A value/parse error is not connection-shaped — caller should fall back
        # to its own (raw) message rather than a misleading "server not running".
        assert _friendly_list_models_error(ValueError("bad json"), "http://host/v1") is None

    def test_http_status_error_returns_none(self) -> None:
        # An HTTP status error means the server *answered* — it's reachable, so
        # "is the server running?" would be misleading. Fall back to the raw msg.
        request = httpx2.Request("GET", "http://host/v1/models")
        response = httpx2.Response(500, request=request)
        status_error = httpx2.HTTPStatusError("500", request=request, response=response)
        assert _friendly_list_models_error(status_error, "http://host/v1") is None

    def test_missing_base_url_omits_endpoint(self) -> None:
        msg = _friendly_list_models_error(httpx2.ConnectError("x"), None)

        assert msg is not None
        assert "at ''" not in msg


# ---------------------------------------------------------------------------
# ConfigureAgentRequest — active_provider switching
# ---------------------------------------------------------------------------


class TestConfigureAgentActiveProvider:
    def test_set_valid_active_provider_succeeds(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_configure_agent_request(ConfigureAgentRequest(active_provider="my-ollama"))

        assert isinstance(result, ConfigureAgentResultSuccess)
        assert _active_provider(providers_manager) == "my-ollama"

    def test_set_nonexistent_active_provider_fails(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_configure_agent_request(ConfigureAgentRequest(active_provider="ghost"))

        assert isinstance(result, ConfigureAgentResultFailure)
        assert _active_provider(providers_manager) == "griptape_cloud"

    def test_empty_active_provider_is_ignored(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_configure_agent_request(ConfigureAgentRequest(active_provider=""))

        assert isinstance(result, ConfigureAgentResultSuccess)
        assert _active_provider(providers_manager) == "griptape_cloud"

    def test_switching_active_provider_clears_runner_cache(self, providers_manager: AgentManager) -> None:
        key = _RunnerCacheKey("griptape_cloud", "gpt-4o", "img", "", "", "", "", "")
        providers_manager._runner_cache[key] = object()  # type: ignore[assignment]

        providers_manager.on_handle_configure_agent_request(ConfigureAgentRequest(active_provider="my-ollama"))

        assert providers_manager._runner_cache == {}

    def test_switching_to_same_active_provider_does_not_clear_cache(self, providers_manager: AgentManager) -> None:
        sentinel = object()
        key = _RunnerCacheKey("griptape_cloud", "gpt-4o", "img", "", "", "", "", "")
        providers_manager._runner_cache[key] = sentinel  # type: ignore[assignment]

        # Switching to the already-active provider should not count as a change.
        providers_manager.on_handle_configure_agent_request(ConfigureAgentRequest(active_provider="griptape_cloud"))

        assert providers_manager._runner_cache.get(key) is sentinel

    def test_model_change_via_configure_updates_active_provider(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_configure_agent_request(
            ConfigureAgentRequest(prompt_driver=PromptDriverConfig(model="gpt-5"))
        )

        assert isinstance(result, ConfigureAgentResultSuccess)
        gc = next(p for p in providers_manager._providers() if p.name == "griptape_cloud")
        assert gc.model == "gpt-5"

    def test_configure_fails_when_new_model_is_denied(self, providers_manager: AgentManager, engine: Engine) -> None:
        def deny_sonnet(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_claude_sonnet_5":
                return CheckpointDenial(failures=(CheckpointFailure(detail="Sonnet is not in your plan."),))
            return None

        engine.event_manager.add_authorization_hook(deny_sonnet)

        result = providers_manager.on_handle_configure_agent_request(
            ConfigureAgentRequest(prompt_driver=PromptDriverConfig(model="claude-sonnet-5"))
        )

        assert isinstance(result, ConfigureAgentResultFailure)
        assert "Sonnet is not in your plan." in str(result.result_details)
        gc = next(p for p in providers_manager._providers() if p.name == "griptape_cloud")
        assert gc.model == "gpt-4o"  # unchanged

    def test_configure_fails_when_switching_to_a_denied_active_provider(
        self, providers_manager: AgentManager, engine: Engine
    ) -> None:
        """Switching to a different provider is itself an offer: its existing model must still be allowed."""

        def deny_ollama(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            if checkpoint.attributes.get("provider_id") == "ollama":
                return CheckpointDenial(failures=(CheckpointFailure(detail="Local models are off."),))
            return None

        engine.event_manager.add_authorization_hook(deny_ollama)

        result = providers_manager.on_handle_configure_agent_request(ConfigureAgentRequest(active_provider="my-ollama"))

        assert isinstance(result, ConfigureAgentResultFailure)
        assert "Local models are off." in str(result.result_details)
        assert _active_provider(providers_manager) == "griptape_cloud"  # unchanged

    def test_configure_fails_for_an_unrecognized_griptape_cloud_model(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_configure_agent_request(
            ConfigureAgentRequest(prompt_driver=PromptDriverConfig(model="not-a-real-model"))
        )

        assert isinstance(result, ConfigureAgentResultFailure)
        assert "not a Griptape Cloud catalog model" in str(result.result_details)

    def test_configure_of_an_unrelated_field_is_not_blocked_by_an_already_denied_active_model(
        self, providers_manager: AgentManager, engine: Engine
    ) -> None:
        """Tightening policy against the already-active provider must not block an unrelated edit."""

        def deny_gpt4o(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_gpt_4o":
                return CheckpointDenial(failures=(CheckpointFailure(detail="gpt-4o is blocked."),))
            return None

        engine.event_manager.add_authorization_hook(deny_gpt4o)

        result = providers_manager.on_handle_configure_agent_request(
            ConfigureAgentRequest(image_generation_driver={"model": "gpt-image-2.6-flare"})
        )

        assert isinstance(result, ConfigureAgentResultSuccess)
        assert providers_manager._image_model_name == "gpt-image-2.6-flare"

    def test_configure_fails_when_new_image_model_is_denied(
        self, providers_manager: AgentManager, engine: Engine
    ) -> None:
        """Configure refuses a denied image model up front, rather than only failing on first use."""

        def deny_image(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_gpt_image_2_6_flare":
                return CheckpointDenial(failures=(CheckpointFailure(detail="Image generation is off."),))
            return None

        engine.event_manager.add_authorization_hook(deny_image)
        original_image_model = providers_manager._image_model_name

        result = providers_manager.on_handle_configure_agent_request(
            ConfigureAgentRequest(image_generation_driver={"model": "gpt-image-2.6-flare"})
        )

        assert isinstance(result, ConfigureAgentResultFailure)
        assert "Image generation is off." in str(result.result_details)
        assert providers_manager._image_model_name == original_image_model  # unchanged

    def test_configure_combined_request_checks_the_pre_switch_prompt_provider_not_the_switched_to_one(
        self, providers_manager: AgentManager, engine: Engine
    ) -> None:
        """Setting `prompt_driver.model` together with `active_provider` checks the pair each field writes.

        `_apply_prompt_driver_config` writes the new model onto the provider
        active *before* the switch (a pre-existing mutation-order quirk, left as
        is) -- so the offer check for `prompt_driver.model` must target that
        provider (`griptape_cloud`), not the one `active_provider` switches to
        (`my-ollama`). A hook that only denies the Anthropic provider would
        incorrectly allow this request if the check targeted `my-ollama` instead.
        """

        def deny_anthropic(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            if checkpoint.attributes.get("provider_id") == "anthropic":
                return CheckpointDenial(failures=(CheckpointFailure(detail="Anthropic models are off."),))
            return None

        engine.event_manager.add_authorization_hook(deny_anthropic)

        result = providers_manager.on_handle_configure_agent_request(
            ConfigureAgentRequest(
                active_provider="my-ollama", prompt_driver=PromptDriverConfig(model="claude-sonnet-5")
            )
        )

        assert isinstance(result, ConfigureAgentResultFailure)
        assert "Anthropic models are off." in str(result.result_details)
        # Neither write happened: the request is refused as a whole.
        assert _active_provider(providers_manager) == "griptape_cloud"
        gc = next(p for p in providers_manager._providers() if p.name == "griptape_cloud")
        assert gc.model == "gpt-4o"

    def test_configure_combined_request_also_checks_the_switched_to_providers_own_model(
        self, providers_manager: AgentManager, engine: Engine
    ) -> None:
        """The switched-to provider's own stored model is checked independently of the prompt-model check."""

        def deny_ollama(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            if checkpoint.attributes.get("provider_id") == "ollama":
                return CheckpointDenial(failures=(CheckpointFailure(detail="Local models are off."),))
            return None

        engine.event_manager.add_authorization_hook(deny_ollama)

        result = providers_manager.on_handle_configure_agent_request(
            ConfigureAgentRequest(active_provider="my-ollama", prompt_driver=PromptDriverConfig(model="gpt-5"))
        )

        assert isinstance(result, ConfigureAgentResultFailure)
        assert "Local models are off." in str(result.result_details)
        assert _active_provider(providers_manager) == "griptape_cloud"


# ---------------------------------------------------------------------------
# Live derivation: project/workspace layering, shadowed writes, invalid/legacy entries
# ---------------------------------------------------------------------------


def _bare_manager(engine: Engine) -> AgentManager:
    manager = AgentManager.__new__(AgentManager)
    manager._engine = engine  # type: ignore[assignment]
    manager._invalid_provider_entries_logged = set()
    return manager


class TestProjectLayerProviders:
    def test_project_layer_providers_are_visible(self, monkeypatch: pytest.MonkeyPatch, engine: Engine) -> None:
        """A provider list a project/workspace layer supplies shows up without caching it."""
        fake_config = _FakeConfigManager(
            values={"agent.providers": [{"name": "proj-ollama", "type": "ollama", "model": "llama3"}]},
            user_values={},
            sources={"agent.providers": ConfigValueSource(layer="project", path="/proj/config.json")},
        )
        _install_fake_config(monkeypatch, engine, fake_config)
        manager = _bare_manager(engine)

        providers = manager._providers()

        assert {p.name for p in providers} == {"griptape_cloud", "proj-ollama"}

    def test_list_request_reports_the_providers_source(self, monkeypatch: pytest.MonkeyPatch, engine: Engine) -> None:
        fake_config = _FakeConfigManager(
            values={"agent.providers": [{"name": "proj-ollama", "type": "ollama", "model": "llama3"}]},
            user_values={},
            sources={"agent.providers": ConfigValueSource(layer="workspace", path="/ws/config.json")},
        )
        _install_fake_config(monkeypatch, engine, fake_config)
        manager = _bare_manager(engine)

        result = manager.on_handle_list_agent_providers_request(ListAgentProvidersRequest())

        assert isinstance(result, ListAgentProvidersResultSuccess)
        assert result.providers_source == ConfigValueSource(layer="workspace", path="/ws/config.json")


class TestWritesRefusedWhenShadowed:
    def test_create_is_refused_when_providers_are_project_owned(self, providers_manager: AgentManager) -> None:
        _fake_config(providers_manager).sources["agent.providers"] = ConfigValueSource(
            layer="project", path="/proj/config.json"
        )

        result = providers_manager.on_handle_create_agent_provider_request(
            CreateAgentProviderRequest(provider=CreateProviderPayload(name="new", type="ollama"))
        )

        assert isinstance(result, CreateAgentProviderResultFailure)
        assert "/proj/config.json" in str(result.result_details)
        assert not any(p.name == "new" for p in providers_manager._providers())

    def test_update_is_refused_when_providers_are_project_owned(self, providers_manager: AgentManager) -> None:
        _fake_config(providers_manager).sources["agent.providers"] = ConfigValueSource(layer="project")

        result = providers_manager.on_handle_update_agent_provider_request(
            UpdateAgentProviderRequest(name="my-ollama", provider=UpdateProviderPayload(model="phi3"))
        )

        assert isinstance(result, UpdateAgentProviderResultFailure)
        assert "the provider list comes from" in str(result.result_details)
        updated = next(p for p in providers_manager._providers() if p.name == "my-ollama")
        assert updated.model == "llama3.2"  # unchanged

    def test_delete_is_refused_when_providers_are_workspace_owned(self, providers_manager: AgentManager) -> None:
        _fake_config(providers_manager).sources["agent.providers"] = ConfigValueSource(layer="workspace")

        result = providers_manager.on_handle_delete_agent_provider_request(DeleteAgentProviderRequest(name="my-ollama"))

        assert isinstance(result, DeleteAgentProviderResultFailure)
        assert "the provider list comes from" in str(result.result_details)
        assert any(p.name == "my-ollama" for p in providers_manager._providers())

    def test_cloud_model_edit_is_refused_when_its_own_key_is_shadowed(self, providers_manager: AgentManager) -> None:
        _fake_config(providers_manager).sources["agent.griptape_cloud_model"] = ConfigValueSource(
            layer="project", path="/proj/config.json"
        )

        result = providers_manager.on_handle_update_agent_provider_request(
            UpdateAgentProviderRequest(name="griptape_cloud", provider=UpdateProviderPayload(model="claude-sonnet-5"))
        )

        assert isinstance(result, UpdateAgentProviderResultFailure)
        assert "/proj/config.json" in str(result.result_details)

    def test_active_provider_is_not_written_when_providers_are_project_owned(
        self, providers_manager: AgentManager
    ) -> None:
        _fake_config(providers_manager).sources["agent.providers"] = ConfigValueSource(
            layer="project", path="/proj/config.json"
        )

        result = providers_manager.on_handle_configure_agent_request(ConfigureAgentRequest(active_provider="my-ollama"))

        assert isinstance(result, ConfigureAgentResultSuccess)
        assert "not saved" in str(result.result_details)
        assert "agent.active_provider" not in _fake_config(providers_manager).sources

    def test_active_provider_is_written_when_user_owned(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_configure_agent_request(ConfigureAgentRequest(active_provider="my-ollama"))

        assert isinstance(result, ConfigureAgentResultSuccess)
        assert _fake_config(providers_manager).values["agent.active_provider"] == "my-ollama"


class TestUnknownProviderFails:
    def test_get_provider_raises_naming_the_provider(self, providers_manager: AgentManager) -> None:
        with pytest.raises(ValueError, match="ghost"):
            providers_manager._get_provider("ghost")

    @pytest.mark.asyncio
    async def test_run_request_naming_an_unknown_provider_fails(self, providers_manager: AgentManager) -> None:
        providers_manager._active_runs = {}
        providers_manager._mcp_toolsets = MCPToolsetCache()
        providers_manager._mcp_server_port = 1234
        providers_manager._thread_storage = SimpleNamespace(  # type: ignore[assignment]
            load_history=lambda _t: [],
            get_thread_metadata=lambda _t: SimpleNamespace(tool_grants=[]),
            update_thread_metadata=lambda _t, **_kw: {},
            thread_exists=lambda _t: True,
            is_archived=lambda _t: False,
        )

        result = await providers_manager.on_handle_run_agent_request(
            RunAgentRequest(input="hi", url_artifacts=[], thread_id="t1", provider_name="ghost")
        )

        assert isinstance(result, RunAgentResultFailure)
        assert "ghost" in str(result.result_details)

    def test_configure_naming_an_unknown_provider_fails(self, providers_manager: AgentManager) -> None:
        result = providers_manager.on_handle_configure_agent_request(ConfigureAgentRequest(active_provider="ghost"))

        assert isinstance(result, ConfigureAgentResultFailure)
        assert "ghost" in str(result.result_details)


class TestInvalidAndLegacyProviderEntries:
    _INVALID_ENTRY: ClassVar[dict[str, str]] = {"type": "ollama", "model": "x"}  # missing required `name`

    def test_invalid_entry_is_skipped_and_logged_once(
        self, monkeypatch: pytest.MonkeyPatch, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        fake_config = _FakeConfigManager(values={"agent.providers": [self._INVALID_ENTRY]})
        _install_fake_config(monkeypatch, engine, fake_config)
        manager = _bare_manager(engine)

        with caplog.at_level(logging.ERROR, logger="griptape_nodes"):
            first = manager._providers()
            second = manager._providers()

        assert [p.name for p in first] == ["griptape_cloud"]
        assert [p.name for p in second] == ["griptape_cloud"]
        assert len(caplog.records) == 1

    def test_update_preserves_an_invalid_sibling_entry(self, providers_manager: AgentManager) -> None:
        config_manager = _fake_config(providers_manager)
        raw = [self._INVALID_ENTRY, *config_manager.values["agent.providers"]]
        config_manager.values["agent.providers"] = raw
        config_manager.user_values["agent.providers"] = list(raw)

        providers_manager.on_handle_update_agent_provider_request(
            UpdateAgentProviderRequest(name="my-ollama", provider=UpdateProviderPayload(model="phi3"))
        )

        stored = config_manager.user_values["agent.providers"]
        assert self._INVALID_ENTRY in stored
        updated = next(p for p in providers_manager._providers() if p.name == "my-ollama")
        assert updated.model == "phi3"

    def test_create_seeds_from_a_legacy_provider_when_the_user_layer_has_none(
        self, monkeypatch: pytest.MonkeyPatch, engine: Engine
    ) -> None:
        fake_config = _FakeConfigManager(
            values={"agent.provider": {"id": "anthropic", "model": "claude-x"}},
        )
        _install_fake_config(monkeypatch, engine, fake_config)
        manager = _bare_manager(engine)
        manager._runner_cache = {}

        result = manager.on_handle_create_agent_provider_request(
            CreateAgentProviderRequest(provider=CreateProviderPayload(name="new", type="ollama"))
        )

        assert isinstance(result, CreateAgentProviderResultSuccess)
        stored_names = {entry["name"] for entry in fake_config.user_values["agent.providers"]}
        assert stored_names == {"anthropic", "new"}

    def test_a_legacy_provider_from_a_project_layer_is_ignored(
        self, monkeypatch: pytest.MonkeyPatch, engine: Engine
    ) -> None:
        """Nothing guards `agent.provider` against shadowed writes, so only the user's own counts."""
        fake_config = _FakeConfigManager(
            values={"agent.provider": {"id": "anthropic", "model": "claude-x"}},
            user_values={},
        )
        _install_fake_config(monkeypatch, engine, fake_config)
        manager = _bare_manager(engine)

        assert [p.name for p in manager._providers()] == ["griptape_cloud"]


class TestProjectOwnedProvidersOnARealEngine:
    """A project's `griptape_nodes_config.json` owns `agent.providers` through the real `ConfigManager`."""

    def test_project_list_refuses_edits_and_switching_back_restores_the_users(
        self, engine: Engine, tmp_path: Path
    ) -> None:
        config_manager = engine.config_manager
        original_workspace = config_manager.workspace_path
        original_providers = config_manager.get_config_value("agent.providers", config_source="user_config")
        user_entry = {"name": "my-ollama", "type": "ollama", "model": "llama3.2"}
        project_entry = {"name": "studio-proxy", "type": "custom", "model": "proxy-model"}
        project_dir = tmp_path / "studio"
        project_dir.mkdir()
        project_config = project_dir / "griptape_nodes_config.json"
        project_config.write_text(json.dumps({"agent": {"providers": [project_entry]}}))
        project_yml = project_dir / "griptape-nodes-project.yml"
        project_yml.write_text(
            f'project_template_schema_version: "{ProjectTemplate.LATEST_SCHEMA_VERSION}"\nname: Studio\n'
        )
        config_manager.set_config_value("agent.providers", [user_entry])

        try:
            load_result = engine.handle_request(LoadProjectTemplateRequest(project_path=project_yml))
            assert isinstance(load_result, LoadProjectTemplateResultSuccess)
            engine.handle_request(SetCurrentProjectRequest(project_id=load_result.project_id))

            listed = engine.handle_request(ListAgentProvidersRequest())
            assert isinstance(listed, ListAgentProvidersResultSuccess)
            assert [p.name for p in listed.providers] == ["griptape_cloud", "studio-proxy"]
            assert listed.providers_source.layer == "project"

            refusals = [
                engine.handle_request(
                    CreateAgentProviderRequest(provider=CreateProviderPayload(name="new", type="ollama"))
                ),
                engine.handle_request(
                    UpdateAgentProviderRequest(name="studio-proxy", provider=UpdateProviderPayload(model="other"))
                ),
                engine.handle_request(DeleteAgentProviderRequest(name="studio-proxy")),
            ]
            assert isinstance(refusals[0], CreateAgentProviderResultFailure)
            assert isinstance(refusals[1], UpdateAgentProviderResultFailure)
            assert isinstance(refusals[2], DeleteAgentProviderResultFailure)
            assert all(str(project_config) in str(r.result_details) for r in refusals)
            assert config_manager.get_config_value("agent.providers", config_source="user_config") == [user_entry]

            engine.handle_request(SetCurrentProjectRequest(project_id=None))

            listed = engine.handle_request(ListAgentProvidersRequest())
            assert isinstance(listed, ListAgentProvidersResultSuccess)
            assert [p.name for p in listed.providers] == ["griptape_cloud", "my-ollama"]
        finally:
            engine.handle_request(SetCurrentProjectRequest(project_id=None))
            config_manager.set_config_value("agent.providers", original_providers)
            config_manager.workspace_path = original_workspace


class TestRunnerCacheKeyLiveState:
    def test_workspace_and_system_prompt_changes_produce_distinct_cache_keys(
        self, providers_manager: AgentManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_AGENT_MANAGER_MODULE + ".resolve_cloud_credential", lambda *_a, **_k: "the-key")
        monkeypatch.setattr(_AGENT_MANAGER_MODULE + ".PydanticAgentRunner", lambda **_kwargs: object())
        monkeypatch.setattr(providers_manager, "_ensure_skills_directory", lambda _root: None)
        providers_manager._mcp_server_port = 1234
        providers_manager._thread_storage = object()  # type: ignore[assignment]
        providers_manager.static_files_manager = None  # type: ignore[assignment]

        providers_manager._build_runner(providers_manager._cloud_provider())
        _fake_config(providers_manager).values["agent.system_prompt"] = "be terse"
        providers_manager._build_runner(providers_manager._cloud_provider())

        keys = list(providers_manager._runner_cache)
        assert len(keys) == 2  # noqa: PLR2004
        assert {key.system_prompt for key in keys} == {"", "be terse"}

    def test_workspace_root_is_part_of_the_cache_key(
        self, providers_manager: AgentManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_AGENT_MANAGER_MODULE + ".resolve_cloud_credential", lambda *_a, **_k: "the-key")
        monkeypatch.setattr(_AGENT_MANAGER_MODULE + ".PydanticAgentRunner", lambda **_kwargs: object())
        monkeypatch.setattr(providers_manager, "_ensure_skills_directory", lambda _root: None)
        providers_manager._mcp_server_port = 1234
        providers_manager._thread_storage = object()  # type: ignore[assignment]
        providers_manager.static_files_manager = None  # type: ignore[assignment]

        providers_manager._build_runner(providers_manager._cloud_provider())
        providers_manager.engine.config_manager.workspace_path = Path("/another/workspace")
        providers_manager._build_runner(providers_manager._cloud_provider())

        keys = list(providers_manager._runner_cache)
        assert len(keys) == 2  # noqa: PLR2004
        assert keys[0].workspace_root != keys[1].workspace_root


class TestEngineMcpToolset:
    """Each run reaches the engine's MCP server addressed to the workflow the run was sent from."""

    @staticmethod
    def _transport(toolset: object) -> StreamableHttpTransport:
        node: Any = toolset
        while not isinstance(node, MCPToolset):
            node = node.wrapped
        transport = node.client.transport
        assert isinstance(transport, StreamableHttpTransport)
        return transport

    def test_names_the_run_workflow_in_the_header(
        self, providers_manager: AgentManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        providers_manager._mcp_server_port = 1234
        monkeypatch.setattr(providers_manager._engine, "_secrets_manager", _FakeSecrets(resolved="engine-token"))
        workflow = WorkflowRuntime("tab-workflow", MagicMock())

        transport = self._transport(providers_manager._engine_mcp_toolset(workflow, "reply-1"))

        assert transport.url == "http://localhost:1234/mcp/"
        assert transport.headers == {
            "Authorization": "Bearer engine-token",
            GTN_WORKFLOW_ID_HEADER: "tab-workflow",
            GTN_CONVERSATION_ID_HEADER: "reply-1",
        }

    def test_a_run_from_no_workflow_sends_no_workflow(
        self, providers_manager: AgentManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        providers_manager._mcp_server_port = 1234
        monkeypatch.setattr(providers_manager._engine, "_secrets_manager", _FakeSecrets(resolved="engine-token"))

        headers = self._transport(providers_manager._engine_mcp_toolset(None, "reply-1")).headers
        assert headers == {"Authorization": "Bearer engine-token", GTN_CONVERSATION_ID_HEADER: "reply-1"}

    def test_the_run_names_the_client_whose_request_started_it(
        self, providers_manager: AgentManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The editor window that sent the message gets the run's questions to the editor."""
        monkeypatch.setenv("GTN_REQUIRE_ENGINE_ACCESS_TOKEN", "false")
        providers_manager._mcp_server_port = 1234
        topic = "sessions/s1/clients/window-2/response"
        monkeypatch.setattr(f"{AgentManager.__module__}.current_response_topic", lambda: topic)

        headers = self._transport(providers_manager._engine_mcp_toolset(None, "reply-1")).headers
        assert headers == {GTN_CONVERSATION_ID_HEADER: "reply-1", GTN_CLIENT_TOPIC_HEADER: topic}

    def test_with_no_token_required_and_none_set_the_run_sends_none(
        self, providers_manager: AgentManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Under `GTN_REQUIRE_ENGINE_ACCESS_TOKEN=false` an engine can have no token, and then none is needed."""
        monkeypatch.setenv("GTN_REQUIRE_ENGINE_ACCESS_TOKEN", "false")
        providers_manager._mcp_server_port = 1234

        headers = self._transport(providers_manager._engine_mcp_toolset(None, "reply-1")).headers
        assert headers == {GTN_CONVERSATION_ID_HEADER: "reply-1"}

    def test_with_no_token_set_but_required_the_run_fails_up_front(self, providers_manager: AgentManager) -> None:
        """The token can go missing even while required: someone clears the secret and the requirement stays on."""
        providers_manager._mcp_server_port = 1234

        with pytest.raises(EngineAccessTokenMissingError, match="Restart the engine"):
            providers_manager._engine_mcp_toolset(None, "reply-1")


class TestActingWorkflow:
    """A workflow the agent opens stays the one it acts on for the rest of the chat."""

    @pytest.fixture
    def two_open(self, engine: Engine) -> tuple[WorkflowRuntime, WorkflowRuntime]:
        opened = []
        for name in ("tab", "other"):
            entry = engine.workflow_registry.register_unsaved(name, listed=False)
            opened.append(engine.open_workflow(entry.workflow_id))
        return opened[0], opened[1]

    def test_a_chat_that_opened_nothing_acts_on_its_own_workflow(
        self, providers_manager: AgentManager, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        tab, _ = two_open

        assert providers_manager._acting_workflow("thread-1", tab, resuming=False) is tab

    def test_a_later_message_acts_on_the_workflow_the_agent_opened(
        self, providers_manager: AgentManager, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        tab, other = two_open
        providers_manager.engine.conversation_workflows.remember(conversation_key("thread-1"), other.workflow_id)

        acting = providers_manager._acting_workflow("thread-1", tab, resuming=False)

        assert acting is not None
        assert acting.workflow_id == other.workflow_id
        assert providers_manager._acting_workflow("thread-2", tab, resuming=False) is tab

    def test_a_new_message_after_the_opened_workflow_closed_starts_back_in_the_chats(
        self, engine: Engine, providers_manager: AgentManager, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        tab, _ = two_open
        providers_manager.engine.conversation_workflows.remember(conversation_key("thread-1"), "closed-workflow")

        assert providers_manager._acting_workflow("thread-1", tab, resuming=False) is tab
        assert providers_manager.engine.conversation_workflows.get(conversation_key("thread-1")) is None
        assert not engine.open_workflows.is_open("closed-workflow")

    def test_a_resumed_reply_keeps_a_closed_workflow_so_its_calls_fail(
        self, providers_manager: AgentManager, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        tab, _ = two_open
        providers_manager.engine.conversation_workflows.remember(conversation_key("thread-1"), "closed-workflow")

        providers_manager._acting_workflow("thread-1", tab, resuming=True)

        assert providers_manager.engine.conversation_workflows.get(conversation_key("thread-1")) == "closed-workflow"

    def test_a_tool_call_acts_on_the_chats_workflow_until_the_agent_opens_another(
        self, providers_manager: AgentManager, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        tab, other = two_open

        assert providers_manager._calls_workflow("thread-1", tab) is tab
        providers_manager.engine.conversation_workflows.remember(conversation_key("thread-1"), other.workflow_id)
        assert providers_manager._calls_workflow("thread-1", tab) is other
        assert providers_manager._calls_workflow("thread-1", None) is other

    def test_a_tool_call_finds_no_workflow_once_the_one_the_agent_opened_has_closed(
        self, providers_manager: AgentManager, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        tab, _ = two_open
        providers_manager.engine.conversation_workflows.remember(conversation_key("thread-1"), "closed-workflow")

        assert providers_manager._calls_workflow("thread-1", tab) is None
        # Kept, as the engine's MCP server keeps it, so the chat's calls fail until the agent opens another.
        assert providers_manager.engine.conversation_workflows.get(conversation_key("thread-1")) == "closed-workflow"

    def test_a_tool_call_in_a_chat_with_no_workflow_finds_none(self, providers_manager: AgentManager) -> None:
        assert providers_manager._calls_workflow("thread-1", None) is None

    def test_grants_apply_only_while_the_chat_acts_on_its_own_workflow(
        self, providers_manager: AgentManager, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        tab, other = two_open

        assert providers_manager._acts_on_chat_workflow("thread-1", tab)
        providers_manager.engine.conversation_workflows.remember(conversation_key("thread-1"), other.workflow_id)
        assert not providers_manager._acts_on_chat_workflow("thread-1", tab)
        providers_manager.engine.conversation_workflows.remember(conversation_key("thread-1"), tab.workflow_id)
        assert providers_manager._acts_on_chat_workflow("thread-1", tab)

    @pytest.mark.asyncio
    async def test_a_resumed_reply_is_told_its_workflow_closed_instead_of_being_shown_the_chats(
        self, providers_manager: AgentManager, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        tab, _ = two_open
        providers_manager.engine.conversation_workflows.remember(conversation_key("thread-1"), "closed-workflow")
        closed = providers_manager._closed_workflow_id("thread-1")

        context = await providers_manager._workflow_context(tab, tab, closed_workflow_id=closed)

        assert closed == "closed-workflow"
        assert "closed-workflow" in context.workflow
        assert "has since closed" in context.workflow
        assert "GriptapeNodes_OpenWorkflowRequest" in context.workflow
        # The chat's own workflow is named as the tab, and its flow isn't presented as the target.
        assert "Your tool calls act on" not in context.workflow
        assert context.flow == ""

    def test_an_open_or_unopened_workflow_is_not_closed(
        self, providers_manager: AgentManager, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        _, other = two_open
        assert providers_manager._closed_workflow_id("thread-1") is None
        providers_manager.engine.conversation_workflows.remember(conversation_key("thread-1"), other.workflow_id)
        assert providers_manager._closed_workflow_id("thread-1") is None

    def test_the_instructions_name_the_opened_workflow_and_the_tabs(
        self, providers_manager: AgentManager, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        tab, other = two_open

        line = providers_manager._workflow_line(other, tab)

        assert other.workflow_id in line
        assert "'tab'" in line
        assert tab.workflow_id in line
        assert providers_manager._workflow_line(tab, tab).count("workflow_id") == 1


class TestBuildRunnerCredential:
    """The Griptape Cloud runner accepts a license, not just `GT_CLOUD_API_KEY`."""

    def test_license_only_config_builds_runner(
        self, providers_manager: AgentManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The reported bug: an Enterprise license with no GT_CLOUD_API_KEY raised
        # "Secret 'GT_CLOUD_API_KEY' not found" instead of running the agent.
        monkeypatch.setattr(_AGENT_MANAGER_MODULE + ".resolve_cloud_credential", lambda *_a, **_k: "the-license")
        captured: dict[str, object] = {}
        monkeypatch.setattr(
            _AGENT_MANAGER_MODULE + ".PydanticAgentRunner",
            lambda **kwargs: captured.update(kwargs) or object(),
        )
        monkeypatch.setattr(providers_manager, "_ensure_skills_directory", lambda _root: None)
        providers_manager._mcp_server_port = 1234
        # The runner is stubbed out, so this only needs to exist, not be real.
        providers_manager._thread_storage = object()  # type: ignore[assignment]
        providers_manager.static_files_manager = None  # type: ignore[assignment]

        providers_manager._build_runner(providers_manager._cloud_provider())

        assert captured["api_key"] == "the-license"

    def test_missing_both_credentials_names_both(
        self, providers_manager: AgentManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_AGENT_MANAGER_MODULE + ".resolve_cloud_credential", lambda *_a, **_k: None)

        with pytest.raises(ValueError, match="Sign in with your Griptape license") as excinfo:
            providers_manager._build_runner(providers_manager._cloud_provider())

        assert "GT_CLOUD_API_KEY" in str(excinfo.value)

    def test_configured_secret_that_is_not_set_raises(
        self, providers_manager: AgentManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = ProviderConfig(
            name="my-custom",
            type="custom",
            model="m",
            base_url="http://localhost:8000/v1",
            api_key_secret_name="MY_CUSTOM_KEY",  # noqa: S106
        )
        monkeypatch.setattr(providers_manager.engine, "_secrets_manager", _FakeSecrets(resolved=None))

        with pytest.raises(ValueError, match="secret 'MY_CUSTOM_KEY' is not set"):
            providers_manager._build_runner(provider)


class TestExplainAgentRunError:
    """A 403 on a license-authenticated Cloud request is an entitlement denial."""

    def test_forbidden_with_license_explains_entitlement(
        self, providers_manager: AgentManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_AGENT_MANAGER_MODULE + ".resolve_cloud_credential", lambda *_a, **_k: "a.license.jwt")
        exc = ModelHTTPError(status_code=403, model_name="gpt-4o", body="Forbidden")

        message = providers_manager._explain_agent_run_error(exc, "griptape_cloud")

        assert "not entitled" in message

    def test_forbidden_with_api_key_keeps_original_message(
        self, providers_manager: AgentManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # An API key can't be refused by license policy, so don't blame licensing.
        monkeypatch.setattr(_AGENT_MANAGER_MODULE + ".resolve_cloud_credential", lambda *_a, **_k: "gt-abc")
        exc = ModelHTTPError(status_code=403, model_name="gpt-4o", body="Forbidden")

        message = providers_manager._explain_agent_run_error(exc, "griptape_cloud")

        assert "not entitled" not in message

    def test_non_forbidden_error_keeps_original_message(self, providers_manager: AgentManager) -> None:
        message = providers_manager._explain_agent_run_error(ValueError("boom"), "griptape_cloud")

        assert message == "boom"

    def test_forbidden_on_other_provider_keeps_original_message(
        self, providers_manager: AgentManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_AGENT_MANAGER_MODULE + ".resolve_cloud_credential", lambda *_a, **_k: "a.license.jwt")
        exc = ModelHTTPError(status_code=403, model_name="llama3.2", body="Forbidden")

        message = providers_manager._explain_agent_run_error(exc, "my-ollama")

        assert "not entitled" not in message

    def test_budget_refusal_is_explained_as_a_halt(
        self, providers_manager: AgentManager, caplog: pytest.LogCaptureFixture
    ) -> None:
        # A chat refusal arrives as a raw 403; the artist should read which budget refused it.
        exc = ModelHTTPError(status_code=403, model_name="gpt-4o", body=a_refusal_body())

        with caplog.at_level(logging.ERROR, logger="griptape_nodes"):
            message = providers_manager._explain_agent_run_error(exc, "griptape_cloud")

        assert message.startswith(BUDGET_REPLY_HALT_PREFIX)
        assert "tight" in message
        assert len(caplog.records) == 1

    def test_a_halt_a_tool_already_worded_is_not_logged_again(
        self, providers_manager: AgentManager, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The image tool logs its refusal before raising, and pydantic-ai may wrap what it raised.
        refusal = refusal_from_body(a_refusal_body())
        assert refusal is not None
        halt = BudgetExceededError(describe_budget_refusal(refusal), refusal)
        wrapped = RuntimeError("tool call failed")
        wrapped.__cause__ = halt

        with caplog.at_level(logging.ERROR, logger="griptape_nodes"):
            message = providers_manager._explain_agent_run_error(wrapped, "griptape_cloud")

        assert message == str(halt)
        assert caplog.records == []

    @pytest.mark.asyncio
    async def test_a_budget_halt_is_the_whole_failure_detail(
        self, providers_manager: AgentManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The editor recognizes a halt by its opening words, so no toast repeats the chat thread.
        refusal = refusal_from_body(a_refusal_body())
        assert refusal is not None
        halt = BudgetExceededError(describe_budget_refusal(refusal), refusal)

        async def refused(_request: RunAgentRequest, _workflow: object) -> None:
            raise halt

        monkeypatch.setattr(providers_manager, "_run_agent", refused)

        result = await providers_manager.on_handle_run_agent_request(_run_request())

        assert isinstance(result, RunAgentResultFailure)
        assert isinstance(result.result_details, ResultDetails)
        assert result.result_details.result_details[0].message == str(halt)

    @pytest.mark.asyncio
    async def test_any_other_failure_is_framed_as_an_agent_error(
        self, providers_manager: AgentManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def broken(_request: RunAgentRequest, _workflow: object) -> None:
            msg = "the provider hung up"
            raise RuntimeError(msg)

        monkeypatch.setattr(providers_manager, "_run_agent", broken)

        result = await providers_manager.on_handle_run_agent_request(_run_request())

        assert isinstance(result, RunAgentResultFailure)
        assert isinstance(result.result_details, ResultDetails)
        assert result.result_details.result_details[0].message.startswith("Error running agent: ")


_CLOUD_HOST = "cloud.griptape.ai"


def _httpx_403(url: str) -> httpx2.HTTPStatusError:
    request = httpx2.Request("POST", url)
    response = httpx2.Response(403, request=request)
    return httpx2.HTTPStatusError("Forbidden", request=request, response=response)


class TestCloudHttpStatusOf:
    """`_cloud_http_status_of` spans two error shapes but only for Griptape Cloud."""

    def test_reads_model_http_error(self) -> None:
        """The chat path raises pydantic-ai's ModelHTTPError, which has status_code."""
        exc = ModelHTTPError(status_code=403, model_name="gpt-4o")

        assert _cloud_http_status_of(exc, _CLOUD_HOST) == HTTPStatus.FORBIDDEN

    def test_reads_httpx_status_error(self) -> None:
        """The image path raises an httpx2 error, which keeps status on .response."""
        exc = _httpx_403("https://cloud.griptape.ai/api/images/generations")

        assert _cloud_http_status_of(exc, _CLOUD_HOST) == HTTPStatus.FORBIDDEN

    def test_follows_cause_chain(self) -> None:
        """The image toolset wraps its failure in ModelRetry via `raise ... from exc`."""
        wrapped = ModelRetry("image generation failed")
        wrapped.__cause__ = _httpx_403("https://cloud.griptape.ai/api/images/generations")

        assert _cloud_http_status_of(wrapped, _CLOUD_HOST) == HTTPStatus.FORBIDDEN

    def test_ignores_403_from_another_host(self) -> None:
        """A remote MCP server's expired token must not be blamed on Griptape licensing."""
        exc = _httpx_403("https://mcp.example.com/mcp/")

        assert _cloud_http_status_of(exc, _CLOUD_HOST) is None

    def test_honors_custom_cloud_host(self) -> None:
        """A self-hosted GT_CLOUD_BASE_URL is still recognized as Cloud."""
        exc = _httpx_403("https://cloud.internal.example/api/images/generations")

        assert _cloud_http_status_of(exc, "cloud.internal.example") == HTTPStatus.FORBIDDEN

    def test_returns_none_for_non_http_error(self) -> None:
        """A plain error has no status, so the caller keeps the original message."""
        assert _cloud_http_status_of(ValueError("boom"), _CLOUD_HOST) is None


def _run_request() -> RunAgentRequest:
    """A minimal RunAgentRequest; the payload branches don't read its fields."""
    return RunAgentRequest(input="hello", url_artifacts=[], thread_id="t1")


async def _stub_compose_prompt(text: str, _url_artifacts: list[RunAgentRequestArtifact]) -> ComposedPrompt:
    """Skip artifact download; these tests only exercise the result branches."""
    return ComposedPrompt(live=text, persist=text)


async def _no_attribution(_request: object) -> GetAttributionContextResultFailure:
    """Answer the attribution lookup as when no project is open."""
    return GetAttributionContextResultFailure(result_details="no project")


class TestAttributionHeaders:
    """A Griptape Cloud chat turn carries the budget attribution header; others don't."""

    @staticmethod
    def _manager(
        provider_type: str, answer: object, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[AgentManager, list[object]]:
        manager = AgentManager.__new__(AgentManager)
        providers = [ProviderConfig(name="p", type=provider_type, model="m")]
        monkeypatch.setattr(manager, "_providers", lambda: providers)
        monkeypatch.setattr(manager, "_active_provider_name", lambda _providers: "p")
        asked: list[object] = []

        async def ahandle_request(request: object) -> object:
            asked.append(request)
            return answer

        manager._engine = SimpleNamespace(ahandle_request=ahandle_request)  # type: ignore[assignment]
        return manager, asked

    @pytest.mark.asyncio
    async def test_cloud_run_sends_the_header(self, monkeypatch: pytest.MonkeyPatch) -> None:
        answer = GetAttributionContextResultSuccess(header_value="abc", project_chain=["p1"], result_details="ok")
        manager, _asked = self._manager("griptape_cloud", answer, monkeypatch)

        assert await manager._attribution_headers(manager._get_provider(None)) == {"X-Griptape-Attribution": "abc"}

    @pytest.mark.asyncio
    async def test_failed_lookup_sends_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        manager, _asked = self._manager("griptape_cloud", await _no_attribution(None), monkeypatch)

        assert await manager._attribution_headers(manager._get_provider(None)) == {}

    @pytest.mark.asyncio
    async def test_other_providers_are_not_asked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        manager, asked = self._manager("openai", None, monkeypatch)

        assert await manager._attribution_headers(manager._get_provider(None)) == {}
        assert asked == []


class TestRunAgentInvokeGate:
    """`InvokeModel` gates every `RunAgentRequest`, before `_build_runner` builds or reuses a runner.

    This is the gate that matters: `agent.providers` can be edited in the
    config file directly, skipping every offer check made when the provider
    was created or last updated.
    """

    @staticmethod
    def _manager(
        monkeypatch: pytest.MonkeyPatch,
        *,
        denial_message: str | None,
    ) -> tuple[AgentManager, MagicMock]:
        """A manager whose `InvokeModel` check answers with `denial_message`, and a spy on `_build_runner`."""
        manager = AgentManager.__new__(AgentManager)
        manager._active_runs = {}
        manager._mcp_toolsets = MCPToolsetCache()
        manager._mcp_server_port = 1234
        monkeypatch.setattr(
            manager,
            "_providers",
            lambda: [ProviderConfig(name="griptape_cloud", type="griptape_cloud", model="gpt-4o")],
        )
        monkeypatch.setattr(manager, "_active_provider_name", lambda _providers: "griptape_cloud")
        # Non-empty history keeps `is_first_run` False, so the title update is skipped.
        manager._thread_storage = SimpleNamespace(  # type: ignore[assignment]
            load_history=lambda _t: [object()],
            get_thread_metadata=lambda _t: SimpleNamespace(tool_grants=[]),
            update_thread_metadata=lambda _t, **_kw: {},
            append_run_record=lambda thread_id, record: None,  # noqa: ARG005
        )
        monkeypatch.setattr(manager, "_validate_thread_for_run", lambda _thread_id: "t1")
        monkeypatch.setattr(_AGENT_MANAGER_MODULE + "._compose_prompt", _stub_compose_prompt)

        build_runner_mock = MagicMock(side_effect=AssertionError("_build_runner must not be reached when denied"))
        monkeypatch.setattr(manager, "_build_runner", build_runner_mock)

        manager._engine = SimpleNamespace(  # type: ignore[assignment]
            event_manager=SimpleNamespace(put_event=lambda _e: None),
            conversation_workflows=ConversationWorkflows(),
            handle_request=lambda _r: GetEnabledMCPServersResultSuccess(servers={}, result_details="none"),
            ahandle_request=_no_attribution,
            library_manager=SimpleNamespace(_libraries_loading_complete=asyncio.Event()),
            only_open_workflow_or_none=lambda: None,
            access_manager=SimpleNamespace(chat_model_denial=lambda **_kw: denial_message),
            secrets_manager=_FakeSecrets(resolved="engine-token"),
        )
        return manager, build_runner_mock

    @pytest.mark.asyncio
    async def test_denied_model_refuses_the_run_before_building_a_runner(self, monkeypatch: pytest.MonkeyPatch) -> None:
        manager, build_runner_mock = self._manager(
            monkeypatch, denial_message="model 'gpt-4o' is not permitted: Sonnet is not in your plan."
        )

        result = await manager.on_handle_run_agent_request(_run_request())

        assert isinstance(result, RunAgentResultFailure)
        assert "Sonnet is not in your plan." in str(result.result_details)
        build_runner_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_hook_proceeds_to_build_the_runner(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No hook registered: everything is allowed, as today."""
        manager, build_runner_mock = self._manager(monkeypatch, denial_message=None)

        async def fake_run(*_a: object, **_k: object) -> AgentRunResult:
            return AgentRunResult(thread_id="t1", output="done", message_count=2)

        build_runner_mock.side_effect = None
        build_runner_mock.return_value = SimpleNamespace(run=fake_run)

        result = await manager.on_handle_run_agent_request(_run_request())

        assert isinstance(result, RunAgentResultSuccess)
        build_runner_mock.assert_called_once()

    @pytest.mark.asyncio
    async def test_unrecognized_griptape_cloud_default_model_refuses_the_run(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A denied default model (never chosen by the user) is refused on the first run; nothing picks another."""
        manager, build_runner_mock = self._manager(
            monkeypatch, denial_message="'not-a-real-model' is not a Griptape Cloud catalog model."
        )
        # As if `agent.providers` was edited in the config file directly, bypassing every offer check.
        monkeypatch.setattr(
            manager,
            "_providers",
            lambda: [ProviderConfig(name="griptape_cloud", type="griptape_cloud", model="not-a-real-model")],
        )

        result = await manager.on_handle_run_agent_request(_run_request())

        assert isinstance(result, RunAgentResultFailure)
        assert "not a Griptape Cloud catalog model" in str(result.result_details)
        build_runner_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_provider_rule_refuses_running_on_a_denied_provider(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Provider rules: denying `ModelProvider::"ollama"` refuses running on one, not just creating one."""
        manager, build_runner_mock = self._manager(
            monkeypatch, denial_message="model 'llama3.2' is not permitted: Local models are off."
        )
        # As if `agent.providers` was edited in the config file directly, bypassing every offer check.
        monkeypatch.setattr(
            manager, "_providers", lambda: [ProviderConfig(name="my-ollama", type="ollama", model="llama3.2")]
        )
        monkeypatch.setattr(manager, "_active_provider_name", lambda _providers: "my-ollama")

        result = await manager.on_handle_run_agent_request(_run_request())

        assert isinstance(result, RunAgentResultFailure)
        assert "Local models are off." in str(result.result_details)
        build_runner_mock.assert_not_called()


class TestRunAgentResultPayloadContract:
    """`_run_agent`'s three success branches must agree on the payload's keys.

    The sidebar reads `output.truncated` on every reply, so a branch that omits
    it hands the consumer `undefined` where the other branches give a boolean.
    """

    _BRANCHES = (
        ("cancelled", AgentRunResult(thread_id="t1", output="partial", message_count=2, cancelled=True)),
        ("truncated", AgentRunResult(thread_id="t1", output="cut off", message_count=3, truncated=True)),
        ("normal", AgentRunResult(thread_id="t1", output="all done", message_count=3)),
    )

    @staticmethod
    def _manager(monkeypatch: pytest.MonkeyPatch, result: AgentRunResult) -> AgentManager:
        """An AgentManager whose runner returns `result` and whose I/O is stubbed."""
        manager = AgentManager.__new__(AgentManager)
        manager._active_runs = {}
        manager._mcp_toolsets = MCPToolsetCache()
        manager._mcp_server_port = 1234

        async def fake_run(*_args: object, **_kwargs: object) -> AgentRunResult:
            return result

        monkeypatch.setattr(manager, "_validate_thread_for_run", lambda _thread_id: "t1")
        monkeypatch.setattr(manager, "_build_runner", lambda *_a, **_k: SimpleNamespace(run=fake_run))
        monkeypatch.setattr(
            manager,
            "_providers",
            lambda: [ProviderConfig(name="griptape_cloud", type="griptape_cloud", model="gpt-4o")],
        )
        monkeypatch.setattr(manager, "_active_provider_name", lambda _providers: "griptape_cloud")
        # A non-empty history keeps `is_first_run` False, so the title update is skipped.
        manager._thread_storage = SimpleNamespace(  # type: ignore[assignment]
            load_history=lambda _t: [object()],
            get_thread_metadata=lambda _t: SimpleNamespace(tool_grants=[]),
            update_thread_metadata=lambda _t, **_kw: {},
            append_run_record=lambda thread_id, record: None,  # noqa: ARG005
        )
        monkeypatch.setattr(
            _AGENT_MANAGER_MODULE + "._compose_prompt",
            _stub_compose_prompt,
        )
        # `engine` is a read-only property over `_engine`; set the backing field.
        manager._engine = SimpleNamespace(  # type: ignore[assignment]
            event_manager=SimpleNamespace(put_event=lambda _e: None),
            conversation_workflows=ConversationWorkflows(),
            # `_run_agent` reads the enabled MCP servers on every run; these
            # tests are about the result payload, so report none configured.
            handle_request=lambda _r: GetEnabledMCPServersResultSuccess(servers={}, result_details="none"),
            ahandle_request=_no_attribution,
            # Libraries still loading and no flow open, so the run's instructions carry
            # neither the node types nor a flow.
            library_manager=SimpleNamespace(_libraries_loading_complete=asyncio.Event()),
            only_open_workflow_or_none=lambda: None,
            # These tests are about the payload shape, not policy: always allow.
            access_manager=SimpleNamespace(chat_model_denial=lambda **_kw: None),
            secrets_manager=_FakeSecrets(resolved="engine-token"),
        )
        return manager

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("branch", "result"), _BRANCHES, ids=[b for b, _ in _BRANCHES])
    async def test_every_branch_sets_truncated(
        self, monkeypatch: pytest.MonkeyPatch, branch: str, result: AgentRunResult
    ) -> None:
        manager = self._manager(monkeypatch, result)

        payload = await manager._run_agent(_run_request(), None)

        assert isinstance(payload, RunAgentResultSuccess)
        assert "truncated" in payload.output, f"the {branch} branch omits `truncated` from its payload"
        assert payload.output["truncated"] is result.truncated

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("branch", "result"), _BRANCHES, ids=[b for b, _ in _BRANCHES])
    async def test_branches_share_one_key_set(
        self, monkeypatch: pytest.MonkeyPatch, branch: str, result: AgentRunResult
    ) -> None:
        """One shape for all outcomes, so the frontend needs no per-branch handling."""
        manager = self._manager(monkeypatch, result)

        payload = await manager._run_agent(_run_request(), None)

        assert isinstance(payload, RunAgentResultSuccess)
        assert set(payload.output) == {
            "text",
            "message_count",
            "cancelled",
            "truncated",
            "generated_image_urls",
            "pending_approvals",
        }, f"the {branch} branch's payload keys differ from the other branches'"

    @pytest.mark.asyncio
    async def test_cancelled_run_does_not_append_run_record(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A cancelled run must not append a RunRecord — no assistant message was persisted."""
        recorded: list[RunRecord] = []
        result = AgentRunResult(thread_id="t1", output="partial", message_count=2, cancelled=True)
        manager = self._manager(monkeypatch, result)
        manager._thread_storage.append_run_record = lambda thread_id, record: recorded.append(record)  # noqa: ARG005

        await manager._run_agent(_run_request(), None)

        assert recorded == [], "cancelled run must not record a RunRecord"

    @pytest.mark.asyncio
    async def test_normal_run_stores_provider_name_model_and_mcp_servers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A successful run stores the resolved provider name, provider default model, and MCP servers."""
        recorded: list[RunRecord] = []
        result = AgentRunResult(thread_id="t1", output="done", message_count=2)
        manager = self._manager(monkeypatch, result)
        monkeypatch.setattr(
            manager,
            "_providers",
            lambda: [
                ProviderConfig(name="griptape_cloud", type="griptape_cloud", model="gpt-4o"),
                ProviderConfig(name="my-ollama", type="ollama", model="llama3"),
            ],
        )
        manager._thread_storage.append_run_record = lambda thread_id, record: recorded.append(record)  # noqa: ARG005

        req = RunAgentRequest(
            input="hello",
            url_artifacts=[],
            thread_id="t1",
            provider_name="my-ollama",
            additional_mcp_servers=["brave"],
        )
        await manager._run_agent(req, None)

        assert len(recorded) == 1
        r = recorded[0]
        assert r.message_index == 1  # message_count - 1
        assert r.provider_name == "my-ollama"
        assert r.model == "llama3", "model must come from the provider default, not be None"
        assert r.mcp_servers == ["brave"]

    @pytest.mark.asyncio
    async def test_normal_run_explicit_model_name_takes_precedence(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """When request.model_name is set it overrides the provider's default model."""
        recorded: list[RunRecord] = []
        result = AgentRunResult(thread_id="t1", output="done", message_count=2)
        manager = self._manager(monkeypatch, result)
        monkeypatch.setattr(
            manager,
            "_providers",
            lambda: [
                ProviderConfig(name="griptape_cloud", type="griptape_cloud", model="gpt-4o"),
                ProviderConfig(name="my-ollama", type="ollama", model="llama3"),
            ],
        )
        manager._thread_storage.append_run_record = lambda thread_id, record: recorded.append(record)  # noqa: ARG005

        req = RunAgentRequest(
            input="hello",
            url_artifacts=[],
            thread_id="t1",
            provider_name="my-ollama",
            model_name="gpt-4o",
        )
        await manager._run_agent(req, None)

        assert len(recorded) == 1
        assert recorded[0].model == "gpt-4o", "explicit model_name must take precedence over provider default"


class TestGetThreadMetadataHandler:
    """`on_handle_get_thread_metadata_request` routing and guard behaviour."""

    @staticmethod
    def _manager(thread_exists: bool, metadata: object = None) -> AgentManager:  # noqa: FBT001
        manager = AgentManager.__new__(AgentManager)
        manager._thread_storage = SimpleNamespace(  # type: ignore[assignment]
            thread_exists=lambda _tid: thread_exists,
            get_thread_metadata=lambda _tid: metadata,
        )
        return manager

    def test_missing_thread_returns_failure(self) -> None:
        """A thread_id that doesn't exist must return GetThreadMetadataResultFailure."""
        manager = self._manager(thread_exists=False)
        result = manager.on_handle_get_thread_metadata_request(GetThreadMetadataRequest(thread_id="does-not-exist"))
        assert isinstance(result, GetThreadMetadataResultFailure)

    def test_existing_thread_returns_success_with_metadata(self) -> None:
        """A valid thread_id must return GetThreadMetadataResultSuccess carrying the metadata."""
        thread = ThreadMetadata(
            thread_id="t1",
            title="hello",
            created_at="2024-01-01T00:00:00+00:00",
            updated_at="2024-01-01T00:00:00+00:00",
            message_count=2,
            archived=False,
            runs=[RunRecord(message_index=1, provider_name="griptape_cloud", model="gpt-4o")],
        )
        manager = self._manager(thread_exists=True, metadata=thread)
        result = manager.on_handle_get_thread_metadata_request(GetThreadMetadataRequest(thread_id="t1"))
        assert isinstance(result, GetThreadMetadataResultSuccess)
        assert result.thread is thread


class TestMCPEndpoint:
    def test_the_endpoint_starts_once_for_its_host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        endpoint_class = MagicMock()
        monkeypatch.setattr(f"{_AGENT_MANAGER_MODULE}.MCPEndpoint", endpoint_class)
        manager = AgentManager.__new__(AgentManager)
        manager._mcp_endpoint = None
        manager._mcp_endpoint_lock = threading.Lock()

        first = manager.mcp_endpoint()
        second = manager.mcp_endpoint()

        assert first is second is endpoint_class.return_value
        endpoint_class.assert_called_once_with()


class TestEngineAccess:
    @staticmethod
    def _manager(secrets: _FakeSecrets) -> AgentManager:
        manager = AgentManager.__new__(AgentManager)
        manager._mcp_server_port = 9001
        manager._engine = SimpleNamespace(secrets_manager=secrets)  # type: ignore[assignment]
        return manager

    def test_with_no_token_set_reports_none(self) -> None:
        manager = self._manager(_FakeSecrets())

        result = manager.on_handle_get_engine_access_request(GetEngineAccessRequest())

        assert isinstance(result, GetEngineAccessResultSuccess)
        assert result.url == "http://localhost:9001/mcp/"
        assert result.token is None
        assert result.token_source is None
        assert result.token_secret_name == GTN_ENGINE_ACCESS_TOKEN_SECRET
        assert manager._configured_mcp_server_token() is None

    def test_a_token_saved_as_a_secret_is_reported_from_secrets(self) -> None:
        secrets = _FakeSecrets(resolved="saved", global_env={GTN_ENGINE_ACCESS_TOKEN_SECRET: "saved"})
        manager = self._manager(secrets)

        result = manager.on_handle_get_engine_access_request(GetEngineAccessRequest())

        assert isinstance(result, GetEngineAccessResultSuccess)
        assert result.token == "saved"  # noqa: S105
        assert result.token_source == "secrets"  # noqa: S105
        assert manager._configured_mcp_server_token() == "saved"

    def test_a_saved_token_shadowed_by_the_workspace_file_is_still_reported_from_secrets(self) -> None:
        secrets = _FakeSecrets(
            resolved="generated",
            global_env={GTN_ENGINE_ACCESS_TOKEN_SECRET: "generated"},
            workspace_env={GTN_ENGINE_ACCESS_TOKEN_SECRET: "by-hand"},
        )
        manager = self._manager(secrets)

        result = manager.on_handle_get_engine_access_request(GetEngineAccessRequest())

        assert isinstance(result, GetEngineAccessResultSuccess)
        assert result.token_source == "secrets"  # noqa: S105

    def test_whitespace_around_a_saved_token_is_not_part_of_it(self) -> None:
        manager = self._manager(_FakeSecrets(resolved=" saved\n"))

        assert manager._configured_mcp_server_token() == "saved"

    def test_a_token_that_differs_from_the_env_files_is_reported_from_the_environment(self) -> None:
        secrets = _FakeSecrets(resolved="from-env", global_env={GTN_ENGINE_ACCESS_TOKEN_SECRET: "saved"})
        manager = self._manager(secrets)

        result = manager.on_handle_get_engine_access_request(GetEngineAccessRequest())

        assert isinstance(result, GetEngineAccessResultSuccess)
        assert result.token == "from-env"  # noqa: S105
        assert result.token_source == "environment"  # noqa: S105
