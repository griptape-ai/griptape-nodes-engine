"""Tests for ModelManager methods added for model size support.

Covers:
- `on_handle_get_model_info_request` — token guard and HF API delegation
- `on_handle_search_models_request` — search result handling
- `on_handle_declare_model_invocation_request` — clears a declared invocation past the pre-dispatch chain
- `_download_model_task` — the spawned subprocess targets a runnable module, and a failed
  download reports a written message rather than whatever landed in the subprocess pipe
- `on_handle_download_model_request` — a missing Hugging Face token does not block the attempt
- `_load_status_file` — status file reads survive a concurrent status file write
- `on_handle_pause_model_download_request` / `on_handle_resume_model_download_request` — a paused
  download keeps its status until resumed with the parameters it started with
- `on_handle_delete_model_request` — deleting a model clears its download record
- `_on_current_project_changed` — a project switch schedules only newly listed, unpaused models,
  without awaiting them, and no-ops on a worker or before init has run
"""

import asyncio
import contextvars
import importlib.util
import io
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import portalocker
import pytest

from griptape_nodes.exe_types.node_types import BaseNode
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete, CurrentProjectChanged
from griptape_nodes.retained_mode.events.base_events import RequestPayload
from griptape_nodes.retained_mode.events.model_events import (
    DeclareModelInvocationRequest,
    DeclareModelInvocationResultFailure,
    DeclareModelInvocationResultSuccess,
    DeleteModelRequest,
    DeleteModelResultSuccess,
    DownloadModelRequest,
    DownloadModelResultFailure,
    DownloadModelResultSuccess,
    GetModelInfoRequest,
    GetModelInfoResultFailure,
    GetModelInfoResultSuccess,
    ListModelDownloadsRequest,
    ListModelDownloadsResultSuccess,
    PauseModelDownloadRequest,
    PauseModelDownloadResultFailure,
    PauseModelDownloadResultSuccess,
    ResumeModelDownloadRequest,
    ResumeModelDownloadResultFailure,
    ResumeModelDownloadResultSuccess,
    SearchModelsRequest,
    SearchModelsResultFailure,
    SearchModelsResultSuccess,
)
from griptape_nodes.retained_mode.managers.event_manager import EventManager, ResultContext
from griptape_nodes.retained_mode.managers.model_manager import (
    _PROGRESS_PIPE_ENV_VAR,
    _STATUS_READ_LOCK_ATTEMPTS,
    _STATUS_READ_TORN_ATTEMPTS,
    DownloadParams,
    ModelManager,
    _bytes_already_downloaded,
    _create_progress_tracker,
    _load_status_file,
)
from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime


@pytest.fixture
def model_manager() -> ModelManager:
    """Bare ModelManager without event wiring."""
    return ModelManager(worker=False)


# ---------------------------------------------------------------------------
# on_handle_get_model_info_request
# ---------------------------------------------------------------------------


class TestOnHandleGetModelInfoRequest:
    @pytest.mark.asyncio
    async def test_a_public_model_answers_without_a_token(self, model_manager: ModelManager) -> None:
        """Hugging Face serves a public model's metadata anonymously.

        Refusing the lookup without a token left every model in the picker with no size, not
        just the gated ones it was meant to speak for.
        """
        expected_size = 11_125_567_216
        fake_info = SimpleNamespace(used_storage=expected_size, safetensors=None)

        with patch(
            "griptape_nodes.retained_mode.managers.model_manager.hf_model_info",
            return_value=fake_info,
        ) as hf_info:
            result = await model_manager.on_handle_get_model_info_request(
                GetModelInfoRequest(model_id="google/t5-v1_1-xxl")
            )

        assert isinstance(result, GetModelInfoResultSuccess)
        assert result.size_bytes == expected_size
        assert hf_info.called

    @pytest.mark.asyncio
    async def test_returns_success_with_size_and_metadata(self, model_manager: ModelManager) -> None:
        expected_size = 11_125_567_216
        expected_downloads = 123_456
        expected_likes = 789
        fake_info = SimpleNamespace(
            used_storage=expected_size,
            safetensors=SimpleNamespace(parameters={"F16": 2_779_683_840}),
            author="microsoft",
            pipeline_tag="text-generation",
            library_name="transformers",
            tags=["pytorch"],
            downloads=expected_downloads,
            likes=expected_likes,
        )

        with patch(
            "griptape_nodes.retained_mode.managers.model_manager.hf_model_info",
            return_value=fake_info,
        ):
            result = await model_manager.on_handle_get_model_info_request(
                GetModelInfoRequest(model_id="microsoft/phi-2")
            )

        assert isinstance(result, GetModelInfoResultSuccess)
        assert result.model_id == "microsoft/phi-2"
        assert result.size_bytes == expected_size
        assert result.safetensors_parameters == {"F16": 2_779_683_840}
        assert result.author == "microsoft"
        assert result.task == "text-generation"
        assert result.library == "transformers"
        assert result.downloads == expected_downloads
        assert result.likes == expected_likes

    @pytest.mark.asyncio
    async def test_returns_failure_when_hf_api_raises(self, model_manager: ModelManager) -> None:
        with patch(
            "griptape_nodes.retained_mode.managers.model_manager.hf_model_info",
            side_effect=ValueError("model not found"),
        ):
            result = await model_manager.on_handle_get_model_info_request(GetModelInfoRequest(model_id="bad/model"))

        assert isinstance(result, GetModelInfoResultFailure)
        assert "bad/model" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_handles_missing_safetensors_gracefully(self, model_manager: ModelManager) -> None:
        fake_info = SimpleNamespace(
            used_storage=None,
            safetensors=None,
            author=None,
            pipeline_tag=None,
            library_name=None,
            tags=None,
            downloads=None,
            likes=None,
        )

        with patch(
            "griptape_nodes.retained_mode.managers.model_manager.hf_model_info",
            return_value=fake_info,
        ):
            result = await model_manager.on_handle_get_model_info_request(GetModelInfoRequest(model_id="some/model"))

        assert isinstance(result, GetModelInfoResultSuccess)
        assert result.size_bytes is None
        assert result.safetensors_parameters is None


# ---------------------------------------------------------------------------
# on_handle_search_models_request
# ---------------------------------------------------------------------------


class TestOnHandleSearchModelsRequest:
    def _make_hf_model(self, model_id: str) -> object:
        return SimpleNamespace(
            id=model_id,
            author=None,
            downloads=None,
            likes=None,
            created_at=None,
            last_modified=None,
            pipeline_tag=None,
            library_name=None,
            tags=None,
        )

    @pytest.mark.asyncio
    async def test_returns_success_with_model_list(self, model_manager: ModelManager) -> None:
        fake_model = self._make_hf_model("org/model")

        with patch(
            "griptape_nodes.retained_mode.managers.model_manager.list_models",
            return_value=[fake_model],
        ):
            result = await model_manager.on_handle_search_models_request(SearchModelsRequest(query="model"))

        assert isinstance(result, SearchModelsResultSuccess)
        assert len(result.models) == 1
        assert result.models[0].model_id == "org/model"

    @pytest.mark.asyncio
    async def test_returns_failure_when_list_models_raises(self, model_manager: ModelManager) -> None:
        with patch(
            "griptape_nodes.retained_mode.managers.model_manager.list_models",
            side_effect=RuntimeError("network error"),
        ):
            result = await model_manager.on_handle_search_models_request(SearchModelsRequest(query="model"))

        assert isinstance(result, SearchModelsResultFailure)


# ---------------------------------------------------------------------------
# on_handle_declare_model_invocation_request
# ---------------------------------------------------------------------------


class TestOnHandleDeclareModelInvocationRequest:
    def test_clears_the_node_to_proceed(self, model_manager: ModelManager) -> None:
        # Reaching the handler means the pre-dispatch chain did not deny the
        # declaration, so the node is cleared to invoke the model itself.
        result = model_manager.on_handle_declare_model_invocation_request(
            DeclareModelInvocationRequest(model_id="gtc_claude_opus_4_7")
        )

        assert isinstance(result, DeclareModelInvocationResultSuccess)
        assert result.model_id == "gtc_claude_opus_4_7"

    def test_a_node_with_no_workflow_to_find_it_in_is_denied(self, model_manager: ModelManager) -> None:
        # Without the node, provider- and family-scoped rules could not gate the invocation.
        result = model_manager.on_handle_declare_model_invocation_request(
            DeclareModelInvocationRequest(model_id="gtc_claude_opus_4_7", node_name="Agent_1")
        )

        assert isinstance(result, DeclareModelInvocationResultFailure)
        assert "names no open workflow" in str(result.result_details)

    def test_a_denying_pre_dispatch_hook_short_circuits_before_the_handler(self) -> None:
        # End to end: enforcement lives in the pre-dispatch chain, not the
        # handler. A hook that denies the declaration short-circuits with its
        # own failure; an allowed declaration reaches the handler and comes
        # back as a clear-to-proceed success. Policies gate the stable catalog
        # model key, the only handle the declaration carries.
        event_manager = EventManager()
        ModelManager(event_manager, worker=False)

        def deny(request: RequestPayload, _context: object) -> DeclareModelInvocationResultFailure | None:
            if isinstance(request, DeclareModelInvocationRequest) and request.model_id == "blocked_model":
                return DeclareModelInvocationResultFailure(result_details="This model is blocked by your license.")
            return None

        event_manager.add_pre_dispatch_hook(deny)

        denied = event_manager.handle_request(DeclareModelInvocationRequest(model_id="blocked_model"))
        allowed = event_manager.handle_request(DeclareModelInvocationRequest(model_id="gtc_gpt_5"))

        assert isinstance(denied.result, DeclareModelInvocationResultFailure)
        assert "blocked by your license" in str(denied.result.result_details)
        # The allowed declaration reached the handler, which cleared it.
        assert isinstance(allowed.result, DeclareModelInvocationResultSuccess)
        assert allowed.result.model_id == "gtc_gpt_5"

    def test_authorization_checkpoint_denial_blocks_invocation(self, engine: Engine) -> None:
        # The InvokeModel checkpoint gates the declared invocation: a denial from
        # a registered authorization hook turns into a failure so the node does
        # not invoke the model. The handler passes the stable catalog key; the app
        # resolves the provider and family from it.
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
            AuthorizationCheckpoint,
            CheckpointDenial,
            CheckpointFailure,
        )

        seen: dict[str, object] = {}

        def deny(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            seen["action"] = checkpoint.action
            seen["subject_id"] = checkpoint.subject_id
            seen["id"] = checkpoint.attributes.get("id")
            if checkpoint.subject_id == "gtc_claude_opus_4_7":
                return CheckpointDenial(failures=(CheckpointFailure(detail="Anthropic models are not enabled."),))
            return None

        engine.event_manager.add_authorization_hook(deny)
        manager = ModelManager(worker=False)

        denied = manager.on_handle_declare_model_invocation_request(
            DeclareModelInvocationRequest(model_id="gtc_claude_opus_4_7")
        )
        assert isinstance(denied, DeclareModelInvocationResultFailure)
        assert "Anthropic models are not enabled." in str(denied.result_details)
        assert seen == {"action": "InvokeModel", "subject_id": "gtc_claude_opus_4_7", "id": "gtc_claude_opus_4_7"}

        allowed = manager.on_handle_declare_model_invocation_request(
            DeclareModelInvocationRequest(model_id="gtc_gpt_5")
        )
        assert isinstance(allowed, DeclareModelInvocationResultSuccess)

    def test_empty_failure_denial_still_yields_a_reason(self, engine: Engine) -> None:
        # A hook that misuses the contract by returning a denial with no failures
        # (it should return None to allow) must not produce a reason-less message.
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
            AuthorizationCheckpoint,
            CheckpointDenial,
        )

        def deny(_checkpoint: AuthorizationCheckpoint) -> CheckpointDenial:
            return CheckpointDenial(failures=())

        engine.event_manager.add_authorization_hook(deny)
        manager = ModelManager(worker=False)

        denied = manager.on_handle_declare_model_invocation_request(
            DeclareModelInvocationRequest(model_id="gtc_claude_opus_4_7")
        )
        assert isinstance(denied, DeclareModelInvocationResultFailure)
        assert "Denied by the license policy." in str(denied.result_details)


_CATALOG_LIBRARY_NAME = "model-manager-invocation-test-library"


class _ProbeModelNode(BaseNode):
    """Concrete node whose declared catalog models drive invocation enrichment."""

    def __init__(self, name: str, metadata=None) -> None:  # noqa: ANN001
        super().__init__(name=name, metadata=metadata)


class TestDeclareModelInvocationCatalogEnrichment:
    """`_model_checkpoint_attributes` enriches the InvokeModel checkpoint.

    The declared stable catalog key resolves against the declaring node's catalog
    models into the same `provider_id` / `model_families` facts the OfferModel
    (dropdown) and InstantiateNode checkpoints carry, so a provider- or
    family-scoped policy gates an invocation the way it gates the picker.
    """

    @pytest.fixture(autouse=True)
    def _clean_registry(self):  # noqa: ANN202
        from griptape_nodes.node_library.library_registry import LibraryRegistry

        LibraryRegistry._clear()
        yield
        LibraryRegistry._clear()

    @staticmethod
    def _catalog():  # noqa: ANN205
        from griptape_nodes.node_library.library_declarations import (
            KeySupport,
            Model,
            ModelCatalogLibraryProperty,
            ModelProvider,
        )

        return ModelCatalogLibraryProperty(
            providers={
                "openai": ModelProvider(
                    display_name="OpenAI",
                    models={
                        "gtc_gpt_image_1_mini": Model(
                            display_name="GPT Image 1 Mini",
                            family="GPT Image",
                            provider_model_id="gpt-image-1-mini",
                            key_support=KeySupport.SUPPORTS_CUSTOMER_KEY_OR_GRIPTAPE_KEY,
                        ),
                    },
                )
            }
        )

    def _register_node(self, node_name: str, engine: Engine) -> WorkflowRuntime:
        """Register a library + probe node type, then a node instance in a newly opened workflow, which it returns."""
        from griptape_nodes.node_library.library_declarations import ModelUsageNodeProperty
        from griptape_nodes.node_library.library_registry import (
            LibraryMetadata,
            LibraryRegistry,
            LibrarySchema,
            NodeMetadata,
        )

        schema = LibrarySchema(
            name=_CATALOG_LIBRARY_NAME,
            library_schema_version=LibrarySchema.LATEST_SCHEMA_VERSION,
            metadata=LibraryMetadata(
                author="t",
                description="d",
                library_version="1.0.0",
                engine_version="1.0.0",
                tags=[],
                declarations=[self._catalog()],
            ),
            categories=[],
            nodes=[],
        )
        library = LibraryRegistry.generate_new_library(library_data=schema)
        library.register_new_node_type(
            _ProbeModelNode,
            NodeMetadata(
                category="t",
                description="d",
                display_name="Probe",
                declarations=[ModelUsageNodeProperty(model_ids=["gtc_gpt_image_1_mini"])],
            ),
        )
        node = _ProbeModelNode(
            name=node_name,
            metadata={"library": _CATALOG_LIBRARY_NAME, "node_type": _ProbeModelNode.__name__},
        )
        engine.context_manager.push_workflow(workflow_name="model_workflow")
        workflow = engine.current_workflow()
        engine.object_manager.add_object_by_name_in(workflow, node_name, node)
        return workflow

    def test_checkpoint_carries_family_and_provider_for_declared_model(
        self,
        engine: Engine,
    ) -> None:
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
            AuthorizationCheckpoint,
            CheckpointDenial,
        )

        workflow = self._register_node("Probe_1", engine)
        seen: dict[str, object] = {}

        def capture(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            seen["attributes"] = dict(checkpoint.attributes)
            return None

        engine.event_manager.add_authorization_hook(capture)

        result = engine.event_manager.handle_request(
            DeclareModelInvocationRequest(model_id="gtc_gpt_image_1_mini", node_name="Probe_1"),
            result_context=ResultContext(open_workflow_id=workflow.workflow_id),
        ).result

        assert isinstance(result, DeclareModelInvocationResultSuccess)
        # The InvokeModel checkpoint now carries the provider and family the
        # declared catalog key resolves to, not just the bare id.
        assert seen["attributes"] == {
            "id": "gtc_gpt_image_1_mini",
            "provider_id": "openai",
            "model_families": ["GPT Image"],
        }

    def test_a_declaration_from_a_fresh_context_is_denied_while_one_is_open(self, engine: Engine) -> None:
        """As a node declares from its library's own thread pool: no envelope id and no binding."""
        self._register_node("Probe_1", engine)

        result = (
            contextvars.Context()
            .run(
                engine.event_manager.handle_request,
                DeclareModelInvocationRequest(model_id="gtc_gpt_image_1_mini", node_name="Probe_1"),
            )
            .result
        )

        assert isinstance(result, DeclareModelInvocationResultFailure)
        assert "names no open workflow" in str(result.result_details)

    def test_a_declaration_sent_through_the_nodes_workflow_from_a_fresh_context_is_enriched(
        self,
        engine: Engine,
    ) -> None:
        """What a node's own thread pool does instead: send through `self.workflow`."""
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
            AuthorizationCheckpoint,
            CheckpointDenial,
        )

        workflow = self._register_node("Probe_1", engine)
        seen: dict[str, object] = {}

        def capture(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            seen["attributes"] = dict(checkpoint.attributes)
            return None

        engine.event_manager.add_authorization_hook(capture)

        result = contextvars.Context().run(
            workflow.handle_request,
            DeclareModelInvocationRequest(model_id="gtc_gpt_image_1_mini", node_name="Probe_1"),
        )

        assert isinstance(result, DeclareModelInvocationResultSuccess)
        assert seen["attributes"] == {
            "id": "gtc_gpt_image_1_mini",
            "provider_id": "openai",
            "model_families": ["GPT Image"],
        }

    def test_family_scoped_hook_blocks_the_invocation(self, engine: Engine) -> None:
        # Mirrors a license policy that forbids a family via the attribute form
        # `resource.model_families.contains(...)`: with the family now on the
        # InvokeModel checkpoint, that forbid fires at invocation time, not only
        # on the dropdown query.
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
            AuthorizationCheckpoint,
            CheckpointDenial,
            CheckpointFailure,
        )

        workflow = self._register_node("Probe_1", engine)

        def deny(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            if "GPT Image" in (checkpoint.attributes.get("model_families") or []):
                return CheckpointDenial(failures=(CheckpointFailure(detail="GPT Image family is not in your plan."),))
            return None

        engine.event_manager.add_authorization_hook(deny)
        manager = ModelManager(worker=False)

        result = manager.on_handle_declare_model_invocation_request(
            DeclareModelInvocationRequest(model_id="gtc_gpt_image_1_mini", node_name="Probe_1"), workflow
        )

        assert isinstance(result, DeclareModelInvocationResultFailure)
        assert "GPT Image family is not in your plan." in str(result.result_details)

    def test_key_absent_from_node_models_falls_back_to_bare_id(self, engine: Engine) -> None:
        # A key the node does not declare cannot be enriched; the checkpoint
        # carries only the bare id, so a family/provider rule cannot match but a
        # bare-id rule still can.
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
            AuthorizationCheckpoint,
            CheckpointDenial,
        )

        workflow = self._register_node("Probe_1", engine)
        seen: dict[str, object] = {}

        def capture(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            seen["attributes"] = dict(checkpoint.attributes)
            return None

        engine.event_manager.add_authorization_hook(capture)
        manager = ModelManager(worker=False)

        manager.on_handle_declare_model_invocation_request(
            DeclareModelInvocationRequest(model_id="gtc_not_declared", node_name="Probe_1"), workflow
        )

        assert seen["attributes"] == {"id": "gtc_not_declared"}

    def test_a_node_not_in_the_workflow_falls_back_to_bare_id(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
            AuthorizationCheckpoint,
            CheckpointDenial,
        )

        workflow = self._register_node("Probe_1", engine)
        seen: dict[str, object] = {}

        def capture(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            seen["attributes"] = dict(checkpoint.attributes)
            return None

        engine.event_manager.add_authorization_hook(capture)
        manager = ModelManager(worker=False)

        manager.on_handle_declare_model_invocation_request(
            DeclareModelInvocationRequest(model_id="gtc_gpt_image_1_mini", node_name="Probe_2"), workflow
        )

        assert seen["attributes"] == {"id": "gtc_gpt_image_1_mini"}

    def test_missing_node_name_falls_back_to_bare_id(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
            AuthorizationCheckpoint,
            CheckpointDenial,
        )

        seen: dict[str, object] = {}

        def capture(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            seen["attributes"] = dict(checkpoint.attributes)
            return None

        engine.event_manager.add_authorization_hook(capture)
        manager = ModelManager(worker=False)

        manager.on_handle_declare_model_invocation_request(
            DeclareModelInvocationRequest(model_id="gtc_gpt_image_1_mini")
        )

        # No node to resolve against -- only the bare id, as before.
        assert seen["attributes"] == {"id": "gtc_gpt_image_1_mini"}


# ---------------------------------------------------------------------------
# _download_model_task — subprocess entry point
# ---------------------------------------------------------------------------


class TestDownloadModelTaskSubprocess:
    @pytest.mark.asyncio
    async def test_spawns_runnable_module(self, model_manager: ModelManager) -> None:
        """The download subprocess must target a module with a __main__ entry point.

        Regression guard for PR #4731, which removed the engine's top-level CLI
        entry point (`python -m griptape_nodes`) and left this subprocess invoking
        a module that no longer existed, breaking every Model Manager download.
        """
        model_manager._download_tasks = {}
        model_manager._download_processes = {}

        process = SimpleNamespace(
            stdout=None,
            stderr=None,
            returncode=0,
            wait=AsyncMock(return_value=0),
        )

        captured_cmd: list[str] = []

        async def fake_create_subprocess_exec(*cmd: str, **_kwargs: object) -> SimpleNamespace:
            captured_cmd.extend(cmd)
            return process

        with (
            patch("asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec),
            patch.object(model_manager, "_write_download_status"),
        ):
            await model_manager._download_model_task(DownloadParams(model_id="org/model"))

        assert captured_cmd[0] == sys.executable
        assert captured_cmd[1] == "-m"

        # The spawned module must be importable and expose a runnable __main__.
        spawned_module = captured_cmd[2]
        spec = importlib.util.find_spec(spawned_module)
        assert spec is not None, f"spawned module '{spawned_module}' is not importable"

        assert captured_cmd[3] == "org/model"


# ---------------------------------------------------------------------------
# _create_progress_tracker — bars stay off the channel a failure is reported on
# ---------------------------------------------------------------------------


class TestProgressTrackerInPipeMode:
    @pytest.fixture
    def pipe_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(_PROGRESS_PIPE_ENV_VAR, "1")

    def test_a_tracked_bar_draws_nothing_but_still_counts(self, pipe_mode: None) -> None:  # noqa: ARG002
        """Bars must stay off stderr.

        Progress reaches the parent as JSON on stdout, so a drawn bar is only noise the parent
        has to tell apart from a failure report on the same stream.
        """
        downloaded_bytes = 40
        stream = io.StringIO()
        tracker = _create_progress_tracker("org/model")

        # Typed loosely because the factory hands back `type[tqdm]`: the counters this asserts on
        # belong to the subclass it builds, which the annotation cannot name.
        bar: Any = tracker(total=100, unit="B", desc="Downloading bytes", file=stream)
        bar.update(downloaded_bytes)
        bar.close()

        assert stream.getvalue().strip() == ""
        assert bar._cumulative_bytes == downloaded_bytes

    def test_the_file_enumeration_bar_is_still_excluded(self, pipe_mode: None) -> None:  # noqa: ARG002
        """Fences off tqdm's own `disable=True` as a way to stop the drawing.

        A disabled tqdm returns from `tqdm.__init__` before recording `desc` or `unit`, which is
        what this bar is recognized by, so switching to it would flip `_should_track` on and report
        a file count as a byte total. Passes on either implementation today; it exists to fail on
        that refactor.
        """
        tracker = _create_progress_tracker("org/model")

        bar: Any = tracker(total=29, unit="it", desc="Fetching 29 files", file=io.StringIO())
        bar.close()

        assert bar._should_track is False


# ---------------------------------------------------------------------------
# Restarted downloads count the files an earlier attempt finished
# ---------------------------------------------------------------------------

_COMMIT_HASH = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture
def hf_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the Hugging Face cache at an empty temp directory."""
    cache = tmp_path / "hub"
    monkeypatch.setattr("griptape_nodes.retained_mode.managers.model_manager.hf_constants.HF_HUB_CACHE", str(cache))
    return cache


def _write_snapshot(cache: Path, files: dict[str, int]) -> None:
    repo_dir = cache / "models--org--model"
    (repo_dir / "refs").mkdir(parents=True)
    (repo_dir / "refs" / "main").write_text(_COMMIT_HASH)
    for name, size in files.items():
        path = repo_dir / "snapshots" / _COMMIT_HASH / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
    # A partial download lives in blobs/ and never appears in the snapshot.
    (repo_dir / "blobs").mkdir()
    (repo_dir / "blobs" / "abc.incomplete").write_bytes(b"x" * 1000)


class TestBytesAlreadyDownloaded:
    def test_counts_the_finished_files_of_the_revision(self, hf_cache: Path) -> None:
        _write_snapshot(hf_cache, {"config.json": 20, "transformer/model.safetensors": 30})

        assert _bytes_already_downloaded(DownloadParams(model_id="org/model", revision="main")) == 50  # noqa: PLR2004

    def test_a_commit_hash_revision_names_the_snapshot(self, hf_cache: Path) -> None:
        _write_snapshot(hf_cache, {"config.json": 20})

        assert _bytes_already_downloaded(DownloadParams(model_id="org/model", revision=_COMMIT_HASH)) == 20  # noqa: PLR2004

    def test_files_outside_the_patterns_are_not_counted(self, hf_cache: Path) -> None:
        _write_snapshot(hf_cache, {"config.json": 20, "model.safetensors": 30})

        params = DownloadParams(model_id="org/model", revision="main", ignore_patterns=["*.safetensors"])
        assert _bytes_already_downloaded(params) == 20  # noqa: PLR2004

    def test_nothing_downloaded_yet_counts_zero(self, hf_cache: Path) -> None:  # noqa: ARG002
        assert _bytes_already_downloaded(DownloadParams(model_id="org/model", revision="main")) == 0

    def test_a_local_dir_skips_its_partial_downloads(self, tmp_path: Path) -> None:
        (tmp_path / "model.safetensors").write_bytes(b"x" * 30)
        partial = tmp_path / ".cache" / "huggingface" / "download" / "other.safetensors.incomplete"
        partial.parent.mkdir(parents=True)
        partial.write_bytes(b"x" * 1000)

        params = DownloadParams(model_id="org/model", local_dir=str(tmp_path), revision="main")
        assert _bytes_already_downloaded(params) == 30  # noqa: PLR2004


class TestRestartedDownloadProgress:
    def test_finished_files_count_as_downloaded_and_toward_the_total(
        self, hf_cache: Path, model_manager: ModelManager
    ) -> None:
        """Mirrors how snapshot_download drives the bar: created at 0, grown per file still to fetch."""
        _write_snapshot(hf_cache, {"finished.safetensors": 60})
        bars: list[Any] = []

        def fake_snapshot_download(**kwargs: Any) -> str:
            bar = kwargs["tqdm_class"](total=0, unit="B", desc="Downloading bytes", file=io.StringIO())
            bars.append(bar)
            bar.total += 40  # the one file left to download
            bar.update(40)
            bar.close()
            return str(hf_cache)

        with patch(
            "griptape_nodes.retained_mode.managers.model_manager.snapshot_download",
            side_effect=fake_snapshot_download,
        ):
            model_manager.download_model("org/model")

        assert bars[0]._cumulative_bytes == 100  # noqa: PLR2004
        assert bars[0].total == 100  # noqa: PLR2004


# ---------------------------------------------------------------------------
# _download_model_task — what a failed download tells the user
# ---------------------------------------------------------------------------


class _FakeStderr:
    """Subprocess stderr that hands back preloaded chunks, then EOF."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)

    async def readline(self) -> bytes:
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


_TQDM_FRAMES = (
    b"\rFetching 29 files:   0%|          | 0/29 [00:00<?, ?it/s]"
    b"\rFetching 29 files:   7%| | 2/29 [00:00<00:02, 12.14it/s]\n"
)


class TestFailedDownloadMessages:
    """A download failure must report a sentence someone wrote.

    The subprocess pipe also carries tqdm frames and library warnings, so text taken
    from the stream surfaces a progress animation where an explanation belongs (#3126).
    """

    async def _run_failed_download(
        self,
        model_manager: ModelManager,
        stderr_chunks: list[bytes],
        revision: str | None = None,
    ) -> str:
        """Run a download whose subprocess exits non-zero; return the reported message."""
        model_manager._download_tasks = {}
        model_manager._download_processes = {}

        process = SimpleNamespace(
            stdout=None,
            stderr=_FakeStderr(stderr_chunks),
            returncode=1,
            wait=AsyncMock(return_value=1),
        )
        written: list[dict] = []

        async def fake_create_subprocess_exec(*_cmd: str, **_kwargs: object) -> SimpleNamespace:
            return process

        with (
            patch("asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec),
            patch.object(model_manager, "_write_download_status", side_effect=lambda _f, data: written.append(data)),
            pytest.raises(ValueError, match="Attempted to download"),
        ):
            await model_manager._download_model_task(
                DownloadParams(model_id="black-forest-labs/FLUX.1-dev", revision=revision)
            )

        assert written[-1]["status"] == "failed"
        return written[-1]["error_message"]

    @pytest.mark.asyncio
    async def test_progress_frames_never_become_the_error_message(self, model_manager: ModelManager) -> None:
        event = b'\n{"error_type": "gated_unauthenticated", "error_message": "401 Client Error."}\n'

        message = await self._run_failed_download(model_manager, [_TQDM_FRAMES, event])

        assert "Fetching" not in message
        assert "HF_TOKEN" in message

    @pytest.mark.asyncio
    async def test_a_child_that_reported_nothing_still_yields_a_message(self, model_manager: ModelManager) -> None:
        """A killed or crashed child leaves no verdict; the row must still read as English."""
        message = await self._run_failed_download(model_manager, [])

        assert "black-forest-labs/FLUX.1-dev" in message
        assert "engine log" in message

    @pytest.mark.asyncio
    async def test_unreported_failures_do_not_leak_the_stream(self, model_manager: ModelManager) -> None:
        noise = b"Ignored error while writing tree cache file: [Errno 1] Operation not permitted\n"

        message = await self._run_failed_download(model_manager, [noise, _TQDM_FRAMES])

        assert "Errno 1" not in message
        assert "Fetching" not in message

    @pytest.mark.asyncio
    async def test_the_pinned_revision_reaches_the_message(self, model_manager: ModelManager) -> None:
        event = b'\n{"error_type": "revision_not_found", "error_message": "404 Client Error."}\n'

        message = await self._run_failed_download(model_manager, [event], revision="refs/pr/1")

        assert "refs/pr/1" in message


# ---------------------------------------------------------------------------
# on_handle_download_model_request — the token is not a precondition
# ---------------------------------------------------------------------------


class TestDownloadWithoutAToken:
    @pytest.mark.asyncio
    async def test_a_missing_token_does_not_block_the_attempt(
        self, model_manager: ModelManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Public models download anonymously, and a gated one needs the 401 to reach the user.

        Refusing here also returned before any status file existed, leaving the editor's
        download list with no row to show a reason on.
        """
        # No token discoverable from either place `huggingface_hub` looks for one.
        monkeypatch.delenv("HF_TOKEN", raising=False)
        monkeypatch.setenv("HF_TOKEN_PATH", "/nonexistent/hf/token")
        model_manager._download_tasks = {}
        model_manager._download_processes = {}

        process = SimpleNamespace(stdout=None, stderr=None, returncode=0, wait=AsyncMock(return_value=0))
        spawned: list[str] = []

        async def fake_create_subprocess_exec(*cmd: str, **_kwargs: object) -> SimpleNamespace:
            spawned.extend(cmd)
            return process

        with (
            patch("asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec),
            patch.object(model_manager, "_write_download_status"),
        ):
            result = await model_manager.on_handle_download_model_request(
                DownloadModelRequest(
                    model_id="google/t5-v1_1-xxl",
                    local_dir=None,
                    revision="main",
                    allow_patterns=None,
                    ignore_patterns=None,
                )
            )

        assert isinstance(result, DownloadModelResultSuccess)
        assert "google/t5-v1_1-xxl" in spawned


# ---------------------------------------------------------------------------
# _load_status_file — reads that land on a status file being written
# ---------------------------------------------------------------------------


_COMPLETED_RECORD = {
    "model_id": "depth-anything/DA3-SMALL",
    "status": "completed",
    "started_at": "2026-09-03T11:12:30+00:00",
    "updated_at": "2026-09-03T11:13:02+00:00",
    "completed_at": "2026-09-03T11:13:02+00:00",
    "total_bytes": 100,
    "downloaded_bytes": 100,
    "progress_percent": 100.0,
}


class TestStatusFileReadsSurviveConcurrentWrites:
    """A status file mid-write must not turn a poll into a reported failure.

    The terminal `"completed"` write holds the lock while the editor polls for progress.
    """

    @pytest.fixture
    def status_file(self, tmp_path: Path) -> Path:
        path = tmp_path / "depth-anything--DA3-SMALL.json"
        path.write_text(json.dumps(_COMPLETED_RECORD), encoding="utf-8")
        return path

    def test_retries_past_a_locked_file(self, status_file: Path) -> None:
        real_open = Path.open
        attempts = []

        def open_locked_once(self_path: Path, *args: Any, **kwargs: Any) -> Any:
            attempts.append(self_path)
            if len(attempts) == 1:
                raise PermissionError(13, "Permission denied")
            return real_open(self_path, *args, **kwargs)

        with patch.object(Path, "open", open_locked_once):
            data = _load_status_file(status_file)

        # The failed read plus the retry that got the value.
        assert attempts == [status_file, status_file]
        assert data == _COMPLETED_RECORD

    def test_retries_past_a_half_written_file(self, status_file: Path) -> None:
        # Advisory flock does not stop the reader, so it can see the rewrite at zero bytes.
        real_open = Path.open
        attempts = []

        def open_truncated_once(self_path: Path, *args: Any, **kwargs: Any) -> Any:
            attempts.append(self_path)
            if len(attempts) == 1:
                return io.StringIO("")
            return real_open(self_path, *args, **kwargs)

        with patch.object(Path, "open", open_truncated_once):
            data = _load_status_file(status_file)

        # The failed read plus the retry that got the value.
        assert attempts == [status_file, status_file]
        assert data == _COMPLETED_RECORD

    def test_a_file_that_never_frees_up_is_dropped_not_raised(self, status_file: Path) -> None:
        with patch.object(Path, "open", side_effect=PermissionError(13, "Permission denied")) as locked_open:
            assert _load_status_file(status_file) is None

        assert locked_open.call_count == _STATUS_READ_LOCK_ATTEMPTS

    def test_a_permanently_malformed_file_does_not_pay_the_lock_budget(self, status_file: Path) -> None:
        # Nothing distinguishes this from a torn read, and a poll cannot afford to wait on
        # every corrupt file in the directory once per second.
        status_file.write_text("{ truncated", encoding="utf-8")
        real_open = Path.open
        attempts = []

        def count_attempts(self_path: Path, *args: Any, **kwargs: Any) -> Any:
            attempts.append(self_path)
            return real_open(self_path, *args, **kwargs)

        with patch.object(Path, "open", count_attempts):
            assert _load_status_file(status_file) is None

        assert len(attempts) == _STATUS_READ_TORN_ATTEMPTS

    def test_missing_file_reads_as_no_status(self, tmp_path: Path) -> None:
        assert _load_status_file(tmp_path / "never-downloaded.json") is None

    def test_a_real_write_lock_is_contained(self, status_file: Path) -> None:
        # The lock os_manager takes for every status file write, mode included: `"w"` is what
        # makes portalocker truncate under the lock, which is the window a POSIX reader sees.
        with portalocker.Lock(
            str(status_file),
            mode="w",
            timeout=0,
            flags=portalocker.LockFlags.EXCLUSIVE | portalocker.LockFlags.NON_BLOCKING,
        ):
            # Windows fails the read on the locked range; POSIX reads the truncated file.
            assert _load_status_file(status_file) is None

        status_file.write_text(json.dumps(_COMPLETED_RECORD), encoding="utf-8")
        assert _load_status_file(status_file) == _COMPLETED_RECORD

    @pytest.mark.asyncio
    async def test_list_downloads_still_succeeds_when_a_read_fails(
        self, model_manager: ModelManager, status_file: Path
    ) -> None:
        with (
            patch.object(model_manager, "_get_status_directory", return_value=status_file.parent),
            patch.object(Path, "open", side_effect=PermissionError(13, "Permission denied")),
        ):
            result = await model_manager.on_handle_list_model_downloads_request(ListModelDownloadsRequest())

        # An unreadable record drops out of the list; it does not fail the request.
        assert isinstance(result, ListModelDownloadsResultSuccess)
        assert result.downloads == []

    @pytest.mark.asyncio
    async def test_list_downloads_reads_a_settled_file(self, model_manager: ModelManager, status_file: Path) -> None:
        with patch.object(model_manager, "_get_status_directory", return_value=status_file.parent):
            result = await model_manager.on_handle_list_model_downloads_request(ListModelDownloadsRequest())

        assert isinstance(result, ListModelDownloadsResultSuccess)
        assert [download.model_id for download in result.downloads] == ["depth-anything/DA3-SMALL"]
        assert result.downloads[0].status == "completed"


class TestAppInitializationCompleteWorkerGuard:
    """Startup model downloads belong to the orchestrator alone."""

    @pytest.mark.asyncio
    async def test_worker_skips_startup_downloads(self, model_manager: ModelManager) -> None:
        """A worker must not scan or resume downloads.

        Every worker shares the orchestrator's status directory. When workers resumed
        too, they read those files while the orchestrator was writing them, which on
        Windows surfaces as PermissionError from the writer's exclusive lock and took
        down the whole AppInitializationComplete broadcast.
        """
        with (
            patch.object(model_manager, "_find_unfinished_downloads") as find_unfinished,
            patch.object(model_manager, "on_handle_download_model_request") as handle_download,
        ):
            await model_manager.on_app_initialization_complete(AppInitializationComplete(is_worker=True))

        find_unfinished.assert_not_called()
        handle_download.assert_not_called()

    @pytest.mark.asyncio
    async def test_orchestrator_resumes_unfinished_downloads(self, model_manager: ModelManager) -> None:
        """The orchestrator still resumes, so the guard cannot be read as "never resume"."""
        engine = SimpleNamespace(config_manager=SimpleNamespace(get_config_value=lambda *_args, **_kwargs: []))

        with (
            patch.object(type(model_manager), "engine", property(lambda _self: engine)),
            patch.object(model_manager, "_find_unfinished_downloads", return_value=["org/model"]) as find_unfinished,
            patch.object(model_manager, "_find_paused_downloads", return_value=set()),
            patch.object(model_manager, "on_handle_download_model_request", new_callable=AsyncMock) as handle_download,
        ):
            await model_manager.on_app_initialization_complete(AppInitializationComplete(is_worker=False))

        find_unfinished.assert_called_once()
        assert handle_download.await_args_list[0].args[0].model_id == "org/model"


# ---------------------------------------------------------------------------
# _on_current_project_changed
# ---------------------------------------------------------------------------


class TestOnCurrentProjectChanged:
    """A switch downloads whatever models_to_download newly lists, and nothing else."""

    @pytest.mark.asyncio
    async def test_a_newly_listed_model_is_scheduled(self, model_manager: ModelManager) -> None:
        model_manager._init_done = True
        engine = SimpleNamespace(
            config_manager=SimpleNamespace(get_config_value=lambda *_args, **_kwargs: ["org/model"])
        )

        with (
            patch.object(type(model_manager), "engine", property(lambda _self: engine)),
            patch.object(model_manager, "_find_paused_downloads", return_value=set()),
            patch.object(model_manager, "on_handle_download_model_request", new_callable=AsyncMock) as handle_download,
        ):
            await model_manager._on_current_project_changed(CurrentProjectChanged(project_id="p"))
            await asyncio.gather(*model_manager._scheduled_ids.values())

        assert handle_download.await_args_list[0].args[0].model_id == "org/model"
        assert handle_download.await_count == 1

    @pytest.mark.asyncio
    async def test_a_model_already_acted_on_by_init_is_not_rescheduled(self, model_manager: ModelManager) -> None:
        """The same model in init's list and the switch's list downloads once, not twice."""
        engine = SimpleNamespace(
            config_manager=SimpleNamespace(get_config_value=lambda *_args, **_kwargs: ["org/model"])
        )

        with (
            patch.object(type(model_manager), "engine", property(lambda _self: engine)),
            patch.object(model_manager, "_find_unfinished_downloads", return_value=[]),
            patch.object(model_manager, "_find_paused_downloads", return_value=set()),
            patch.object(model_manager, "on_handle_download_model_request", new_callable=AsyncMock) as handle_download,
        ):
            await model_manager.on_app_initialization_complete(AppInitializationComplete(is_worker=False))
            await model_manager._on_current_project_changed(CurrentProjectChanged(project_id="p"))

        assert handle_download.await_count == 1
        assert handle_download.await_args_list[0].args[0].model_id == "org/model"

    @pytest.mark.asyncio
    async def test_a_paused_model_is_not_scheduled(self, model_manager: ModelManager) -> None:
        model_manager._init_done = True
        engine = SimpleNamespace(
            config_manager=SimpleNamespace(get_config_value=lambda *_args, **_kwargs: ["org/model"])
        )

        with (
            patch.object(type(model_manager), "engine", property(lambda _self: engine)),
            patch.object(model_manager, "_find_paused_downloads", return_value={"org/model"}),
            patch.object(model_manager, "on_handle_download_model_request", new_callable=AsyncMock) as handle_download,
        ):
            await model_manager._on_current_project_changed(CurrentProjectChanged(project_id="p"))

        handle_download.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_worker_does_nothing(self) -> None:
        """A worker shares the orchestrator's status directory, so it never reacts to a switch."""
        model_manager = ModelManager(worker=True)
        model_manager._init_done = True

        with patch.object(model_manager, "on_handle_download_model_request") as handle_download:
            await model_manager._on_current_project_changed(CurrentProjectChanged(project_id="p"))

        handle_download.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_switch_before_init_no_ops_and_init_reads_the_post_switch_list(
        self, model_manager: ModelManager
    ) -> None:
        with patch.object(model_manager, "on_handle_download_model_request") as handle_download:
            await model_manager._on_current_project_changed(CurrentProjectChanged(project_id="p"))

        handle_download.assert_not_called()
        assert model_manager._init_done is False
        assert model_manager._last_acted_model_ids == set()

        engine = SimpleNamespace(
            config_manager=SimpleNamespace(get_config_value=lambda *_args, **_kwargs: ["org/post-switch"])
        )
        with (
            patch.object(type(model_manager), "engine", property(lambda _self: engine)),
            patch.object(model_manager, "_find_unfinished_downloads", return_value=[]),
            patch.object(model_manager, "_find_paused_downloads", return_value=set()),
            patch.object(model_manager, "on_handle_download_model_request", new_callable=AsyncMock) as handle_download,
        ):
            await model_manager.on_app_initialization_complete(AppInitializationComplete(is_worker=False))

        assert handle_download.await_args_list[0].args[0].model_id == "org/post-switch"

    @pytest.mark.asyncio
    async def test_switch_handler_returns_without_awaiting_the_download(self, model_manager: ModelManager) -> None:
        """A switch schedules the download and returns; SetCurrentProjectRequest must not wait on it."""
        model_manager._init_done = True
        download_may_finish = asyncio.Event()
        engine = SimpleNamespace(
            config_manager=SimpleNamespace(get_config_value=lambda *_args, **_kwargs: ["org/model"])
        )

        async def fake_download(request: DownloadModelRequest) -> DownloadModelResultSuccess:
            await download_may_finish.wait()
            return DownloadModelResultSuccess(model_id=request.model_id, result_details="done")

        with (
            patch.object(type(model_manager), "engine", property(lambda _self: engine)),
            patch.object(model_manager, "_find_paused_downloads", return_value=set()),
            patch.object(model_manager, "on_handle_download_model_request", side_effect=fake_download),
        ):
            await asyncio.wait_for(
                model_manager._on_current_project_changed(CurrentProjectChanged(project_id="p")), timeout=1
            )

            task = model_manager._scheduled_ids["org/model"]
            assert not task.done()

            download_may_finish.set()
            await task

        assert "org/model" not in model_manager._scheduled_ids


# ---------------------------------------------------------------------------
# _find_unfinished_downloads — which failures are worth another attempt
# ---------------------------------------------------------------------------


class TestFindUnfinishedDownloads:
    """A failure the user has to act on first must not be retried once per engine start."""

    @pytest.fixture
    def status_dir(self, model_manager: ModelManager, tmp_path: Path) -> Iterator[Path]:
        with patch.object(model_manager, "_get_status_directory", return_value=tmp_path):
            yield tmp_path

    def _write(self, status_dir: Path, model_id: str, **fields: Any) -> None:
        record = {"model_id": model_id, "started_at": "s", "updated_at": "u", **fields}
        (status_dir / f"{model_id.replace('/', '--')}.json").write_text(json.dumps(record), encoding="utf-8")

    def test_an_interrupted_download_is_resumed(self, model_manager: ModelManager, status_dir: Path) -> None:
        self._write(status_dir, "org/interrupted", status="downloading")

        assert model_manager._find_unfinished_downloads() == ["org/interrupted"]

    def test_a_failure_that_clears_on_its_own_is_retried(self, model_manager: ModelManager, status_dir: Path) -> None:
        self._write(status_dir, "org/offline", status="failed", error_kind="network_unreachable")

        assert model_manager._find_unfinished_downloads() == ["org/offline"]

    def test_a_failure_needing_the_user_first_is_not_retried(
        self, model_manager: ModelManager, status_dir: Path
    ) -> None:
        """Without a token, this one reached the same 401 on every engine start, forever."""
        self._write(status_dir, "org/gated", status="failed", error_kind="gated_unauthenticated")

        assert model_manager._find_unfinished_downloads() == []

    def test_a_failure_recorded_before_kinds_existed_is_still_retried(
        self, model_manager: ModelManager, status_dir: Path
    ) -> None:
        self._write(status_dir, "org/legacy", status="failed")

        assert model_manager._find_unfinished_downloads() == ["org/legacy"]

    def test_a_completed_download_is_left_alone(self, model_manager: ModelManager, status_dir: Path) -> None:
        self._write(status_dir, "org/done", status="completed")

        assert model_manager._find_unfinished_downloads() == []

    def test_a_paused_download_stays_paused(self, model_manager: ModelManager, status_dir: Path) -> None:
        """The user stopped it on purpose; an engine start must not restart the transfer."""
        self._write(status_dir, "org/paused", status="paused")

        assert model_manager._find_unfinished_downloads() == []


# ---------------------------------------------------------------------------
# Pause and resume
# ---------------------------------------------------------------------------


class _BlockingProcess:
    """Download subprocess that runs until terminated, or until `finish` is called."""

    def __init__(self) -> None:
        self.stdout = None
        self.stderr = None
        self.returncode: int | None = None
        self._exited = asyncio.Event()

    def terminate(self) -> None:
        self.returncode = -15
        self._exited.set()

    def kill(self) -> None:
        self.terminate()

    def finish(self) -> None:
        self.returncode = 0
        self._exited.set()

    async def wait(self) -> int | None:
        await self._exited.wait()
        return self.returncode


class TestPauseAndResume:
    @pytest.fixture
    def status_dir(self, model_manager: ModelManager, tmp_path: Path) -> Iterator[Path]:
        def write(status_file: Path, data: dict) -> None:
            status_file.write_text(json.dumps(data), encoding="utf-8")

        with (
            patch.object(model_manager, "_get_status_directory", return_value=tmp_path),
            patch.object(model_manager, "_write_download_status", side_effect=write),
        ):
            yield tmp_path

    async def _start_download(
        self, model_manager: ModelManager, process: _BlockingProcess, **request_fields: Any
    ) -> asyncio.Task:
        spawned = asyncio.Event()

        async def fake_create_subprocess_exec(*_cmd: str, **_kwargs: object) -> _BlockingProcess:
            spawned.set()
            return process

        with patch("asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec):
            download = asyncio.create_task(
                model_manager.on_handle_download_model_request(
                    DownloadModelRequest(model_id="org/model", **request_fields)
                )
            )
            # The task registers the process before its next await, which is the earliest this wakes.
            await spawned.wait()
        assert "org/model" in model_manager._download_processes
        return download

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("status_dir")
    async def test_pausing_keeps_the_download_paused(self, model_manager: ModelManager) -> None:
        download = await self._start_download(model_manager, _BlockingProcess())

        result = await model_manager.on_handle_pause_model_download_request(
            PauseModelDownloadRequest(model_id="org/model")
        )

        assert isinstance(result, PauseModelDownloadResultSuccess)
        status = model_manager._read_model_download_status("org/model")
        assert status is not None
        assert status.status == "paused"
        # The request that started the download ends without claiming the model downloaded.
        assert isinstance(await download, DownloadModelResultFailure)

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("status_dir")
    async def test_a_download_that_finishes_first_is_not_paused(self, model_manager: ModelManager) -> None:
        process = _BlockingProcess()
        download = await self._start_download(model_manager, process)
        process.finish()
        await download

        result = await model_manager.on_handle_pause_model_download_request(
            PauseModelDownloadRequest(model_id="org/model")
        )

        assert isinstance(result, PauseModelDownloadResultFailure)
        status = model_manager._read_model_download_status("org/model")
        assert status is not None
        assert status.status == "completed"

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("status_dir")
    async def test_resume_downloads_what_was_paused(self, model_manager: ModelManager) -> None:
        download = await self._start_download(
            model_manager, _BlockingProcess(), local_dir="/models/here", revision="refs/pr/1"
        )
        await model_manager.on_handle_pause_model_download_request(PauseModelDownloadRequest(model_id="org/model"))
        await download

        resumed_process = _BlockingProcess()
        resumed_process.finish()
        spawned: list[str] = []

        async def fake_create_subprocess_exec(*cmd: str, **_kwargs: object) -> _BlockingProcess:
            spawned.extend(cmd)
            return resumed_process

        with patch("asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec):
            result = await model_manager.on_handle_resume_model_download_request(
                ResumeModelDownloadRequest(model_id="org/model")
            )

        assert isinstance(result, ResumeModelDownloadResultSuccess)
        assert spawned[spawned.index("--local-dir") + 1] == "/models/here"
        assert spawned[spawned.index("--revision") + 1] == "refs/pr/1"
        status = model_manager._read_model_download_status("org/model")
        assert status is not None
        assert status.status == "completed"

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("status_dir")
    async def test_a_second_resume_does_not_start_a_second_download(self, model_manager: ModelManager) -> None:
        download = await self._start_download(model_manager, _BlockingProcess())
        await model_manager.on_handle_pause_model_download_request(PauseModelDownloadRequest(model_id="org/model"))
        await download

        resumed_process = _BlockingProcess()
        first_resume = await self._start_resume(model_manager, resumed_process)

        second = await model_manager.on_handle_resume_model_download_request(
            ResumeModelDownloadRequest(model_id="org/model")
        )
        resumed_process.finish()

        assert isinstance(second, ResumeModelDownloadResultFailure)
        assert isinstance(await first_resume, ResumeModelDownloadResultSuccess)

    async def _start_resume(self, model_manager: ModelManager, process: _BlockingProcess) -> asyncio.Task:
        spawned = asyncio.Event()

        async def fake_create_subprocess_exec(*_cmd: str, **_kwargs: object) -> _BlockingProcess:
            spawned.set()
            return process

        with patch("asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec):
            resume = asyncio.create_task(
                model_manager.on_handle_resume_model_download_request(ResumeModelDownloadRequest(model_id="org/model"))
            )
            await spawned.wait()
        return resume

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("status_dir")
    async def test_a_paused_configured_model_is_not_downloaded_at_startup(self, model_manager: ModelManager) -> None:
        download = await self._start_download(model_manager, _BlockingProcess())
        await model_manager.on_handle_pause_model_download_request(PauseModelDownloadRequest(model_id="org/model"))
        await download
        engine = SimpleNamespace(
            config_manager=SimpleNamespace(get_config_value=lambda *_args, **_kwargs: ["org/model"])
        )

        with (
            patch.object(type(model_manager), "engine", property(lambda _self: engine)),
            patch.object(model_manager, "on_handle_download_model_request", new_callable=AsyncMock) as handle_download,
        ):
            await model_manager.on_app_initialization_complete(AppInitializationComplete(is_worker=False))

        handle_download.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("status_dir")
    async def test_nothing_to_pause(self, model_manager: ModelManager) -> None:
        result = await model_manager.on_handle_pause_model_download_request(
            PauseModelDownloadRequest(model_id="org/model")
        )

        assert isinstance(result, PauseModelDownloadResultFailure)

    @pytest.mark.asyncio
    async def test_only_a_paused_download_resumes(self, model_manager: ModelManager, status_dir: Path) -> None:
        record = {"model_id": "org/model", "status": "completed", "started_at": "s", "updated_at": "u"}
        (status_dir / "org--model.json").write_text(json.dumps(record), encoding="utf-8")

        result = await model_manager.on_handle_resume_model_download_request(
            ResumeModelDownloadRequest(model_id="org/model")
        )

        assert isinstance(result, ResumeModelDownloadResultFailure)


# ---------------------------------------------------------------------------
# on_handle_delete_model_request
# ---------------------------------------------------------------------------


class TestDeleteModelClearsDownloadRecord:
    """A paused or failed record left behind would mark a later copy of the model incomplete."""

    @pytest.mark.asyncio
    async def test_the_download_record_goes_with_the_files(self, model_manager: ModelManager, tmp_path: Path) -> None:
        record = {"model_id": "org/model", "status": "paused", "started_at": "s", "updated_at": "u"}
        status_file = tmp_path / "org--model.json"
        status_file.write_text(json.dumps(record), encoding="utf-8")

        with (
            patch.object(model_manager, "_get_status_directory", return_value=tmp_path),
            patch.object(model_manager, "_delete_model", return_value="/cache/org--model"),
        ):
            result = await model_manager.on_handle_delete_model_request(DeleteModelRequest(model_id="org/model"))

        assert isinstance(result, DeleteModelResultSuccess)
        assert not status_file.exists()
