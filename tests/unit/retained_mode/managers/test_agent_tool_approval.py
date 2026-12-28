"""Tests for the approval card round trip through `AgentManager`.

A real `PydanticAgentRunner` on real thread storage talks to a scripted
`FunctionModel`, so pausing, resuming, grants, and denials are checked against
the history the editor would reload, while the engine around the manager is a
stand-in.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic_ai import Tool
from pydantic_ai.messages import ModelRequest, ToolReturnPart, UserPromptPart
from pydantic_ai.toolsets import FunctionToolset

from griptape_nodes.agents.pydantic_ai.ask_user import ASK_USER_INSTRUCTIONS, ASK_USER_TOOL_NAME
from griptape_nodes.agents.pydantic_ai.mcp_toolset_cache import MCPToolsetCache
from griptape_nodes.agents.pydantic_ai.parameter_controls import (
    PARAMETER_CONTROLS_INSTRUCTIONS,
    PARAMETER_CONTROLS_TOOL_NAME,
)
from griptape_nodes.agents.pydantic_ai.tool_approval import (
    QUESTION_ANSWERED_BY_NEW_MESSAGE,
    TOOL_DENIED_BY_NEW_MESSAGE,
    TOOL_DENIED_BY_USER_MESSAGE,
    TOOL_HELD_FOR_QUESTION_MESSAGE,
    TOOL_STOPPED_WHILE_RUNNING_MESSAGE,
)
from griptape_nodes.drivers.thread_storage.local_thread_storage_driver import LocalThreadStorageDriver
from griptape_nodes.retained_mode.events import converters
from griptape_nodes.retained_mode.events.agent_events import (
    CancelAgentRequest,
    CancelAgentResultSuccess,
    ClearToolGrantsRequest,
    ClearToolGrantsResultFailure,
    ClearToolGrantsResultSuccess,
    ProviderConfig,
    ResolveToolApprovalsRequest,
    ResolveToolApprovalsResultFailure,
    RunAgentRequest,
    RunAgentResultFailure,
    RunAgentResultSuccess,
    ToolApprovalDecision,
)
from griptape_nodes.retained_mode.events.budget_events import GetAttributionContextResultFailure
from griptape_nodes.retained_mode.events.mcp_events import GetEnabledMCPServersResultSuccess
from griptape_nodes.retained_mode.events.node_events import ListParametersOnNodeResultSuccess
from griptape_nodes.retained_mode.managers.agent_manager import AgentManager, ComposedPrompt
from griptape_nodes.retained_mode.runtime.conversation_workflows import ConversationWorkflows, conversation_key
from griptape_nodes.retained_mode.runtime.open_workflow_set import OpenWorkflowSet
from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime
from tests.unit.agents.pydantic_ai.test_tool_approval import ScriptedModel, ToolGate, runner_with

if TYPE_CHECKING:
    from pathlib import Path

    from griptape_nodes.agents.pydantic_ai.runner import PydanticAgentRunner
    from griptape_nodes.retained_mode.events.agent_events import RunAgentRequestArtifact

_AGENT_MANAGER_MODULE = "griptape_nodes.retained_mode.managers.agent_manager"

START = "GriptapeNodes_StartFlowRequest"
LIST = "GriptapeNodes_ListFlowsInCurrentContextRequest"
BATCH = "GriptapeNodes_EventRequestBatch"
OPEN = "GriptapeNodes_OpenWorkflowRequest"


async def _plain_prompt(text: str, _url_artifacts: list[RunAgentRequestArtifact]) -> ComposedPrompt:
    return ComposedPrompt(live=text, persist=text)


async def _no_attribution(_request: object) -> GetAttributionContextResultFailure:
    return GetAttributionContextResultFailure(result_details="no project")


class _Harness:
    """An `AgentManager` wired to one runner on real thread storage."""

    def __init__(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: ScriptedModel, gate: ToolGate | None = None
    ) -> None:
        self.ran: list[str] = []
        self.model = model
        self.runner: PydanticAgentRunner = runner_with(tmp_path, model, self.ran, gate)
        self.storage: LocalThreadStorageDriver = self.runner.storage  # type: ignore[assignment]
        self.manager = _manager_on(self.storage, self.runner, monkeypatch)

    def thread(self) -> str:
        thread_id, _ = self.storage.create_thread()
        return thread_id

    async def send(self, thread_id: str, text: str, workflow: WorkflowRuntime | None = None) -> RunAgentResultSuccess:
        result = await self.manager.on_handle_run_agent_request(
            RunAgentRequest(input=text, url_artifacts=[], thread_id=thread_id), workflow
        )
        assert isinstance(result, RunAgentResultSuccess), result
        return result

    async def resolve(self, thread_id: str, workflow: WorkflowRuntime | None = None, **decisions: str) -> Any:
        return await self.manager.on_handle_resolve_tool_approvals_request(
            ResolveToolApprovalsRequest(
                thread_id=thread_id,
                decisions=[ToolApprovalDecision(tool_call_id=key, decision=value) for key, value in decisions.items()],
            ),
            workflow,
        )

    def tool_returns(self, thread_id: str) -> dict[str, str]:
        return {
            part.tool_call_id: str(part.content)
            for message in self.storage.load_history(thread_id)
            if isinstance(message, ModelRequest)
            for part in message.parts
            if isinstance(part, ToolReturnPart)
        }


def _use_providers(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch, providers: list[ProviderConfig], *, active: str
) -> None:
    """Stand in for the provider list and active provider the manager derives from config."""
    monkeypatch.setattr(manager, "_providers", lambda: providers)
    monkeypatch.setattr(manager, "_active_provider_name", lambda _providers: active)


def _manager_on(
    storage: LocalThreadStorageDriver,
    runner: PydanticAgentRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> AgentManager:
    manager = AgentManager.__new__(AgentManager)
    manager._active_runs = {}
    manager._mcp_toolsets = MCPToolsetCache()
    manager._thread_storage = storage
    _use_providers(
        manager,
        monkeypatch,
        [ProviderConfig(name="griptape_cloud", type="griptape_cloud", model="claude-haiku-5-5")],
        active="griptape_cloud",
    )
    monkeypatch.setattr(manager, "_build_runner", lambda *_a, **_k: runner)
    # The runner's agent already carries the stand-in for the engine's MCP server.
    monkeypatch.setattr(manager, "_engine_mcp_toolset", lambda _workflow, _conversation_id: FunctionToolset())
    monkeypatch.setattr(_AGENT_MANAGER_MODULE + "._compose_prompt", _plain_prompt)
    manager._engine = SimpleNamespace(  # type: ignore[assignment]
        event_manager=SimpleNamespace(put_event=lambda _e: None),
        handle_request=lambda _r: GetEnabledMCPServersResultSuccess(servers={}, result_details="none"),
        ahandle_request=_no_attribution,
        # Libraries still loading and no flow open, so the run's instructions carry
        # neither the node types nor a flow.
        library_manager=SimpleNamespace(_libraries_loading_complete=asyncio.Event()),
        conversation_workflows=ConversationWorkflows(),
        only_open_workflow_or_none=lambda: None,
        open_workflow_info=lambda workflow: SimpleNamespace(display_name=workflow.workflow_id),
        # These tests are about the approval round trip, not policy: always allow.
        access_manager=SimpleNamespace(chat_model_denial=lambda **_kw: None),
        # No Cloud base URL override, so explaining a failure resolves the default Cloud host.
        secrets_manager=SimpleNamespace(get_secret=lambda *_args, **_kwargs: None),
    )
    return manager


@pytest.mark.asyncio
class TestRunWorkflow:
    async def test_a_message_and_its_answer_address_the_engine_tools_to_the_workflow_they_came_from(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(START, {}, "c1")], "Started."))
        addressed: list[WorkflowRuntime | None] = []

        def engine_toolset(workflow: WorkflowRuntime | None, _conversation_id: str) -> FunctionToolset:
            addressed.append(workflow)
            return FunctionToolset()

        monkeypatch.setattr(harness.manager, "_engine_mcp_toolset", engine_toolset)
        workflow = WorkflowRuntime("tab-workflow", MagicMock())
        thread_id = harness.thread()

        await harness.send(thread_id, "Run the flow.", workflow)
        await harness.resolve(thread_id, workflow, c1="approve_once")

        assert addressed == [workflow, workflow]


@pytest.mark.asyncio
class TestPausing:
    async def test_a_gated_call_pauses_with_a_card_to_answer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(START, {"flow_name": "main"}, "c1")]))

        result = await harness.send(harness.thread(), "Run the flow.")

        assert harness.ran == []
        assert result.output["pending_approvals"] == [
            {
                "tool_call_id": "c1",
                "tool_name": START,
                "args": '{"flow_name": "main"}',
                "grant_keys": [START],
                "workflow_name": None,
                "switches_workflow": False,
            }
        ]
        assert result.output["cancelled"] is False
        assert result.output["truncated"] is False

    async def test_the_agent_is_told_to_answer_questions_in_text(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel("It wires nodes."))

        await harness.send(harness.thread(), "How does this work?")

        instructions = harness.model.requests[0][0].instructions or ""  # type: ignore[union-attr]
        assert "need the user's approval" in instructions
        assert "answer in text" in instructions
        assert "If the user later asks for it again, call it again" in instructions


@pytest.mark.asyncio
class TestResolving:
    async def test_approve_once_runs_it_and_remembers_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(START, {}, "c1")], "Started.", [(START, {}, "c2")]))
        thread_id = harness.thread()
        await harness.send(thread_id, "Run the flow.")

        result = await harness.resolve(thread_id, c1="approve_once")

        assert isinstance(result, RunAgentResultSuccess)
        assert result.output["text"] == "Started."
        assert result.output["pending_approvals"] == []
        assert harness.ran == ["StartFlowRequest"]
        assert harness.storage.get_thread_metadata(thread_id).tool_grants == []
        # The next time, it asks again.
        again = await harness.send(thread_id, "Run it again.")
        assert [card["tool_call_id"] for card in again.output["pending_approvals"]] == ["c2"]

    async def test_approve_for_conversation_stops_asking_in_this_thread(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = _Harness(
            tmp_path,
            monkeypatch,
            ScriptedModel([(START, {}, "c1")], "Started.", [(START, {}, "c2")], "Started again."),
        )
        thread_id = harness.thread()
        await harness.send(thread_id, "Run the flow.")

        await harness.resolve(thread_id, c1="approve_for_conversation")
        again = await harness.send(thread_id, "Run it again.")

        assert harness.storage.get_thread_metadata(thread_id).tool_grants == [START]
        assert again.output["pending_approvals"] == []
        assert harness.ran == ["StartFlowRequest", "StartFlowRequest"]

    async def test_deny_tells_the_agent_not_to_retry(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(START, {}, "c1")], "Understood."))
        thread_id = harness.thread()
        await harness.send(thread_id, "Run the flow.")

        result = await harness.resolve(thread_id, c1="deny")

        assert isinstance(result, RunAgentResultSuccess)
        assert harness.ran == []
        assert harness.tool_returns(thread_id)["c1"] == TOOL_DENIED_BY_USER_MESSAGE

    async def test_a_conversation_grant_also_approves_a_covered_sibling(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        batch_args = {"requests": [{"request_type": "StartFlowRequest", "request": {}}]}
        model = ScriptedModel([(LIST, {}, "c0"), (START, {}, "c1"), (BATCH, batch_args, "c2")], "All done.")
        harness = _Harness(tmp_path, monkeypatch, model)
        thread_id = harness.thread()
        paused = await harness.send(thread_id, "Run everything.")
        assert [card["tool_call_id"] for card in paused.output["pending_approvals"]] == ["c1", "c2"]

        result = await harness.resolve(thread_id, c1="approve_for_conversation")

        assert isinstance(result, RunAgentResultSuccess)
        assert result.output["text"] == "All done."
        # The read-only call ran once, before the pause, and is not run again. The
        # resumed calls run in parallel, so their order is not fixed.
        assert harness.ran[0] == "ListFlowsInCurrentContextRequest"
        assert sorted(harness.ran[1:]) == ["EventRequestBatch", "StartFlowRequest"]

    async def test_survives_an_engine_restart(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(START, {}, "c1")], "Started."))
        thread_id = harness.thread()
        await harness.send(thread_id, "Run the flow.")

        reopened = LocalThreadStorageDriver(harness.storage.threads_directory, None, None)  # type: ignore[arg-type]
        harness.runner.storage = reopened
        restarted = _manager_on(reopened, harness.runner, monkeypatch)
        result = await restarted.on_handle_resolve_tool_approvals_request(
            ResolveToolApprovalsRequest(
                thread_id=thread_id, decisions=[ToolApprovalDecision(tool_call_id="c1", decision="approve_once")]
            )
        )

        assert isinstance(result, RunAgentResultSuccess)
        assert harness.ran == ["StartFlowRequest"]

    async def test_a_resolve_continues_with_the_paused_runs_servers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(START, {}, "c1")], "Started."))
        thread_id = harness.thread()
        acquired: list[list[str]] = []
        real_acquire = harness.manager._acquire_mcp_toolsets

        async def record(server_names: list[str]) -> Any:
            acquired.append(list(server_names))
            return await real_acquire([])

        monkeypatch.setattr(harness.manager, "_acquire_mcp_toolsets", record)
        run = await harness.manager.on_handle_run_agent_request(
            RunAgentRequest(
                input="Run the flow.",
                url_artifacts=[],
                thread_id=thread_id,
                additional_mcp_servers=["engine-kb", "conventions-kb"],
            ),
            None,
        )
        assert isinstance(run, RunAgentResultSuccess)
        assert run.output["pending_approvals"] != []

        result = await harness.resolve(thread_id, c1="approve_once")

        assert isinstance(result, RunAgentResultSuccess)
        assert harness.ran == ["StartFlowRequest"]
        assert acquired == [["engine-kb", "conventions-kb"], ["engine-kb", "conventions-kb"]]

    async def test_a_resolve_continues_with_the_paused_runs_provider_and_model(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(START, {}, "c1")], "Started."))
        thread_id = harness.thread()
        await harness.send(thread_id, "Run the flow.")
        paused = harness.storage.get_thread_metadata(thread_id).runs
        assert paused
        continued_with: list[tuple[str | None, str | None]] = []
        real_run_turn = harness.manager._run_turn

        async def record(**kwargs: Any) -> Any:
            continued_with.append((kwargs["provider_name"], kwargs["model_name"]))
            return await real_run_turn(**kwargs)

        monkeypatch.setattr(harness.manager, "_run_turn", record)

        result = await harness.manager.on_handle_resolve_tool_approvals_request(
            ResolveToolApprovalsRequest(
                thread_id=thread_id,
                decisions=[ToolApprovalDecision(tool_call_id="c1", decision="approve_once")],
            )
        )

        assert isinstance(result, RunAgentResultSuccess), result
        assert continued_with == [(paused[-1].provider_name, paused[-1].model)]

    async def test_a_thread_with_no_recorded_run_fails_to_resume(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Its runs file is missing or unreadable, so nothing says which servers the approved calls need."""
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(START, {}, "c1")], "Started."))
        thread_id = harness.thread()
        await harness.send(thread_id, "Run the flow.")
        harness.storage._runs_path(thread_id).unlink()

        result = await harness.resolve(thread_id, c1="approve_once")

        assert isinstance(result, ResolveToolApprovalsResultFailure)
        assert "no record of the run that paused" in result.error["message"]
        assert "Send a new message to continue" in result.error["message"]
        assert harness.ran == []

    async def test_a_failed_resume_is_explained_for_the_provider_it_ran_on(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Not the active provider: a Griptape Cloud refusal reads as one only when explained for Cloud."""
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(START, {}, "c1")], "Started."))
        thread_id = harness.thread()
        await harness.send(thread_id, "Run the flow.")
        _use_providers(
            harness.manager,
            monkeypatch,
            [
                ProviderConfig(name="griptape_cloud", type="griptape_cloud", model="claude-haiku-5-5"),
                ProviderConfig(name="my-openai", type="openai", model="gpt-x"),
            ],
            active="my-openai",
        )

        async def fails(**_kwargs: Any) -> Any:
            msg = "Forbidden"
            raise RuntimeError(msg)

        explained_for: list[str | None] = []
        real_failure = harness.manager._agent_run_failure

        def record_failure(exc: Exception, provider_name: str | None) -> Any:
            explained_for.append(provider_name)
            return real_failure(exc, provider_name)

        monkeypatch.setattr(harness.manager, "_run_turn", fails)
        monkeypatch.setattr(harness.manager, "_agent_run_failure", record_failure)

        result = await harness.resolve(thread_id, c1="approve_once")

        assert isinstance(result, RunAgentResultFailure)
        assert explained_for == ["griptape_cloud"]

    async def test_a_record_for_another_message_is_not_the_paused_runs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The write recording the paused run failed, so the last record is an earlier run's."""
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(START, {}, "c1")], "Started."))
        thread_id = harness.thread()
        acquired: list[list[str]] = []
        real_acquire = harness.manager._acquire_mcp_toolsets

        async def record(server_names: list[str]) -> Any:
            acquired.append(list(server_names))
            return await real_acquire([])

        monkeypatch.setattr(harness.manager, "_acquire_mcp_toolsets", record)
        await harness.manager.on_handle_run_agent_request(
            RunAgentRequest(
                input="Run the flow.",
                url_artifacts=[],
                thread_id=thread_id,
                additional_mcp_servers=["engine-kb"],
            ),
            None,
        )
        _rewrite_runs(harness, thread_id, message_index=0)

        result = await harness.resolve(thread_id, c1="approve_once")

        assert isinstance(result, ResolveToolApprovalsResultFailure)
        assert "no record of the run that paused" in result.error["message"]
        assert acquired == [["engine-kb"]]

    async def test_a_resolve_whose_provider_was_removed_continues_on_the_active_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The removed provider's model means nothing to another provider, so the active one's default is used."""
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(START, {}, "c1")], "Started."))
        thread_id = harness.thread()
        await harness.send(thread_id, "Run the flow.")
        _rewrite_runs(harness, thread_id, provider_name="a-removed-provider", model="its-model")
        continued_with: list[tuple[str | None, str | None]] = []
        real_run_turn = harness.manager._run_turn

        async def record(**kwargs: Any) -> Any:
            continued_with.append((kwargs["provider_name"], kwargs["model_name"]))
            return await real_run_turn(**kwargs)

        monkeypatch.setattr(harness.manager, "_run_turn", record)

        result = await harness.resolve(thread_id, c1="approve_once")

        assert isinstance(result, RunAgentResultSuccess), result
        assert continued_with == [("griptape_cloud", None)]

    async def test_a_cancelled_resume_that_answered_some_calls_keeps_the_paused_runs_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A cancelled resume saves the results it settled after the paused response, and records no run."""
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(START, {}, "c1"), (START, {}, "c2")], "Started."))
        thread_id = harness.thread()
        acquired: list[list[str]] = []
        real_acquire = harness.manager._acquire_mcp_toolsets

        async def record(server_names: list[str]) -> Any:
            acquired.append(list(server_names))
            return await real_acquire([])

        monkeypatch.setattr(harness.manager, "_acquire_mcp_toolsets", record)
        await harness.manager.on_handle_run_agent_request(
            RunAgentRequest(
                input="Run the flow.",
                url_artifacts=[],
                thread_id=thread_id,
                additional_mcp_servers=["engine-kb"],
            ),
            None,
        )
        denial = ToolReturnPart(tool_name=START, content="The user declined.", tool_call_id="c1", outcome="denied")
        harness.storage.save_history(
            thread_id, [*harness.storage.load_history(thread_id), ModelRequest(parts=[denial])]
        )

        result = await harness.manager.on_handle_resolve_tool_approvals_request(
            ResolveToolApprovalsRequest(
                thread_id=thread_id,
                decisions=[ToolApprovalDecision(tool_call_id="c2", decision="approve_once")],
            )
        )

        assert isinstance(result, RunAgentResultSuccess), result
        assert acquired == [["engine-kb"], ["engine-kb"]]

    async def test_a_resolve_after_calls_that_ran_without_asking_keeps_the_paused_runs_servers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The paused run saved the results of the call that ran without asking, so its record is one past the response."""
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(LIST, {}, "c0"), (START, {}, "c1")], "Started."))
        thread_id = harness.thread()
        acquired: list[list[str]] = []
        real_acquire = harness.manager._acquire_mcp_toolsets

        async def record(server_names: list[str]) -> Any:
            acquired.append(list(server_names))
            return await real_acquire([])

        monkeypatch.setattr(harness.manager, "_acquire_mcp_toolsets", record)
        run = await harness.manager.on_handle_run_agent_request(
            RunAgentRequest(
                input="List the flows, then run one.",
                url_artifacts=[],
                thread_id=thread_id,
                additional_mcp_servers=["engine-kb"],
            ),
            None,
        )
        assert isinstance(run, RunAgentResultSuccess)
        assert [card["tool_call_id"] for card in run.output["pending_approvals"]] == ["c1"]

        result = await harness.manager.on_handle_resolve_tool_approvals_request(
            ResolveToolApprovalsRequest(
                thread_id=thread_id,
                decisions=[ToolApprovalDecision(tool_call_id="c1", decision="approve_once")],
            )
        )

        assert isinstance(result, RunAgentResultSuccess), result
        assert acquired == [["engine-kb"], ["engine-kb"]]

    async def test_a_resolve_whose_recorded_model_is_no_longer_allowed_continues_on_the_active_provider(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Otherwise every answer would fail on the refused model, and the conversation could not go on."""
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(START, {}, "c1")], "Started."))
        thread_id = harness.thread()
        await harness.send(thread_id, "Run the flow.")
        _rewrite_runs(harness, thread_id, model="a-retired-model")

        def refuses_the_retired_model(**kwargs: Any) -> str | None:
            if kwargs["model_name"] == "a-retired-model":
                return "that model is no longer offered"
            return None

        monkeypatch.setattr(harness.manager.engine.access_manager, "chat_model_denial", refuses_the_retired_model)
        continued_with: list[tuple[str | None, str | None]] = []
        real_run_turn = harness.manager._run_turn

        async def record(**kwargs: Any) -> Any:
            continued_with.append((kwargs["provider_name"], kwargs["model_name"]))
            return await real_run_turn(**kwargs)

        monkeypatch.setattr(harness.manager, "_run_turn", record)

        result = await harness.resolve(thread_id, c1="approve_once")

        assert isinstance(result, RunAgentResultSuccess), result
        assert continued_with == [("griptape_cloud", None)]

    async def test_a_resolve_whose_provider_was_turned_off_continues_on_the_active_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The editor offers only enabled providers, so one turned off after the pause is not continued on."""
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(START, {}, "c1")], "Started."))
        _use_providers(
            harness.manager,
            monkeypatch,
            [
                ProviderConfig(name="griptape_cloud", type="griptape_cloud", model="claude-haiku-5-5"),
                ProviderConfig(name="my-openai", type="openai", model="gpt-x", enabled=False),
            ],
            active="griptape_cloud",
        )
        thread_id = harness.thread()
        await harness.send(thread_id, "Run the flow.")
        _rewrite_runs(harness, thread_id, provider_name="my-openai", model="gpt-x")
        continued_with: list[tuple[str | None, str | None]] = []
        real_run_turn = harness.manager._run_turn

        async def record(**kwargs: Any) -> Any:
            continued_with.append((kwargs["provider_name"], kwargs["model_name"]))
            return await real_run_turn(**kwargs)

        monkeypatch.setattr(harness.manager, "_run_turn", record)

        result = await harness.resolve(thread_id, c1="approve_once")

        assert isinstance(result, RunAgentResultSuccess), result
        assert continued_with == [("griptape_cloud", None)]

    async def test_a_resolve_whose_active_provider_was_turned_off_continues_on_griptape_cloud(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Falling back to the active provider would land on the very provider that was turned off."""
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(START, {}, "c1")], "Started."))
        _use_providers(
            harness.manager,
            monkeypatch,
            [
                ProviderConfig(name="griptape_cloud", type="griptape_cloud", model="claude-haiku-5-5"),
                ProviderConfig(name="my-openai", type="openai", model="gpt-x", enabled=False),
            ],
            active="my-openai",
        )
        thread_id = harness.thread()
        await harness.send(thread_id, "Run the flow.")
        _rewrite_runs(harness, thread_id, provider_name="my-openai", model="gpt-x")
        continued_with: list[tuple[str | None, str | None]] = []
        real_run_turn = harness.manager._run_turn

        async def record(**kwargs: Any) -> Any:
            continued_with.append((kwargs["provider_name"], kwargs["model_name"]))
            return await real_run_turn(**kwargs)

        monkeypatch.setattr(harness.manager, "_run_turn", record)

        result = await harness.resolve(thread_id, c1="approve_once")

        assert isinstance(result, RunAgentResultSuccess), result
        assert continued_with == [("griptape_cloud", None)]


@pytest.mark.asyncio
class TestInAnotherWorkflow:
    """Cards for calls in a workflow the agent moved to name it, and chat-wide grants don't reach them."""

    @staticmethod
    def _harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: ScriptedModel) -> tuple[_Harness, str]:
        harness = _Harness(tmp_path, monkeypatch, model)
        harness.manager._engine.open_workflows = SimpleNamespace(  # type: ignore[attr-defined]
            is_open=lambda _workflow_id: True, get=lambda workflow_id: WorkflowRuntime(workflow_id, MagicMock())
        )
        thread_id = harness.thread()
        harness.manager.engine.conversation_workflows.remember(conversation_key(thread_id), "Untitled")
        return harness, thread_id

    async def test_the_card_names_the_workflow_the_call_runs_in(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness, thread_id = self._harness(tmp_path, monkeypatch, ScriptedModel([(START, {}, "c1")]))

        result = await harness.send(thread_id, "Run the flow.", WorkflowRuntime("tab", MagicMock()))

        assert [card["workflow_name"] for card in result.output["pending_approvals"]] == ["Untitled"]

    async def test_approve_for_conversation_there_grants_nothing_and_approves_no_sibling(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        batch_args = {"requests": [{"request_type": "StartFlowRequest", "request": {}}]}
        model = ScriptedModel([(START, {}, "c1"), (BATCH, batch_args, "c2")], "All done.")
        harness, thread_id = self._harness(tmp_path, monkeypatch, model)
        tab = WorkflowRuntime("tab", MagicMock())
        await harness.send(thread_id, "Run everything.", tab)

        left_out = await harness.resolve(thread_id, tab, c1="approve_for_conversation")
        assert isinstance(left_out, RunAgentResultFailure)
        assert "still waiting for you to approve or deny" in left_out.error["message"]

        result = await harness.resolve(thread_id, tab, c1="approve_for_conversation", c2="approve_once")
        assert isinstance(result, RunAgentResultSuccess)
        assert sorted(harness.ran) == ["EventRequestBatch", "StartFlowRequest"]
        assert harness.storage.get_thread_metadata(thread_id).tool_grants == []


@pytest.mark.asyncio
class TestBesideASwitch:
    """A call that a switch beside it can move to another workflow gets no chat-wide grant either."""

    async def test_the_card_says_it_can_switch_and_approve_for_conversation_grants_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        batch_args = {
            "requests": [
                {"request_type": "OpenWorkflowRequest", "request": {}},
                {"request_type": "StartFlowRequest", "request": {}},
            ]
        }
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(BATCH, batch_args, "c1")], "All done."))
        thread_id = harness.thread()

        paused = await harness.send(thread_id, "Open it and run the flow.", WorkflowRuntime("tab", MagicMock()))
        cards = paused.output["pending_approvals"]
        assert [(card["workflow_name"], card["switches_workflow"]) for card in cards] == [(None, True)]

        result = await harness.resolve(thread_id, WorkflowRuntime("tab", MagicMock()), c1="approve_for_conversation")
        assert isinstance(result, RunAgentResultSuccess), result
        assert harness.storage.get_thread_metadata(thread_id).tool_grants == []


def _rewrite_runs(harness: _Harness, thread_id: str, **changes: Any) -> None:
    """Change every recorded run of `thread_id`, as a damaged or out-of-date runs file would hold it."""
    runs_path = harness.storage._runs_path(thread_id)
    runs = json.loads(runs_path.read_text(encoding="utf-8"))
    for run in runs:
        run.update(changes)
    runs_path.write_text(json.dumps(runs), encoding="utf-8")


@pytest.mark.asyncio
class TestResolvingFailures:
    @staticmethod
    async def _paused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[_Harness, str]:
        model = ScriptedModel([(START, {}, "c1"), (START, {"flow_name": "other"}, "c2")])
        harness = _Harness(tmp_path, monkeypatch, model)
        thread_id = harness.thread()
        await harness.send(thread_id, "Run both.")
        return harness, thread_id

    async def test_a_call_left_undecided_fails(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        harness, thread_id = await self._paused(tmp_path, monkeypatch)

        result = await harness.resolve(thread_id, c1="approve_once")

        assert isinstance(result, RunAgentResultFailure)
        assert "still waiting for you to approve or deny" in result.error["message"]
        assert harness.ran == []

    async def test_an_unknown_call_fails(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        harness, thread_id = await self._paused(tmp_path, monkeypatch)

        result = await harness.resolve(thread_id, c1="approve_once", c2="approve_once", nope="deny")

        assert isinstance(result, RunAgentResultFailure)
        assert "not waiting on that call" in result.error["message"]

    async def test_an_unknown_choice_fails_without_saving_grants(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness, thread_id = await self._paused(tmp_path, monkeypatch)

        result = await harness.resolve(thread_id, c1="approve_for_conversation", c2="maybe")

        assert isinstance(result, RunAgentResultFailure)
        assert "'maybe' is not a choice" in result.error["message"]
        assert harness.storage.get_thread_metadata(thread_id).tool_grants == []

    async def test_a_thread_that_is_not_paused_fails(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel("Hi."))
        thread_id = harness.thread()
        await harness.send(thread_id, "Hello.")

        result = await harness.resolve(thread_id, c1="approve_once")

        assert isinstance(result, RunAgentResultFailure)
        assert "not waiting for approval" in result.error["message"]

    async def test_a_missing_thread_fails(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel())

        result = await harness.resolve("missing", c1="approve_once")

        assert isinstance(result, RunAgentResultFailure)
        assert "does not exist" in result.error["message"]


@pytest.mark.asyncio
async def test_a_new_message_declines_what_was_pending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Sending a message instead of answering the card declines it, and the agent answers the message."""
    harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(START, {}, "c1")], "Here is how."))
    thread_id = harness.thread()
    await harness.send(thread_id, "Run the flow.")

    result = await harness.send(thread_id, "Wait, how does this work?")

    assert result.output["text"] == "Here is how."
    assert result.output["pending_approvals"] == []
    assert harness.ran == []
    assert harness.tool_returns(thread_id)["c1"] == TOOL_DENIED_BY_NEW_MESSAGE
    # The decline and the new message reach the model together.
    last_request = harness.model.requests[-1][-1]
    assert isinstance(last_request, ModelRequest)
    assert [type(part) for part in last_request.parts] == [ToolReturnPart, UserPromptPart]


def _question(description: str = "Loose and textured") -> dict[str, Any]:
    return {
        "questions": [
            {
                "header": "Style",
                "question": "Which style?",
                "options": [{"label": "Oil", "description": description}, {"label": "Ink", "description": "Crisp"}],
            }
        ]
    }


@pytest.mark.asyncio
class TestAskingTheUser:
    async def test_a_question_pauses_the_turn_and_the_next_message_answers_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = _Harness(
            tmp_path, monkeypatch, ScriptedModel([(ASK_USER_TOOL_NAME, _question(), "q1")], "Ink it is.")
        )
        thread_id = harness.thread()

        asked = await harness.send(thread_id, "Make a picture.")
        answered = await harness.send(thread_id, "Ink")

        (card,) = asked.output["pending_approvals"]
        assert (card["tool_call_id"], card["tool_name"], card["grant_keys"]) == ("q1", ASK_USER_TOOL_NAME, [])
        assert json.loads(card["args"]) == _question()
        assert "waiting for your answer" in str(asked.result_details)
        assert answered.output["text"] == "Ink it is."
        assert answered.output["pending_approvals"] == []
        assert harness.tool_returns(thread_id) == {"q1": QUESTION_ANSWERED_BY_NEW_MESSAGE}
        # The model reads the answer in the same request as the result pointing to it.
        last_request = harness.model.requests[-1][-1]
        assert [type(part) for part in last_request.parts] == [ToolReturnPart, UserPromptPart]
        answer = last_request.parts[-1]
        assert isinstance(answer, UserPromptPart)
        assert answer.content == "Ink"

    async def test_a_question_holds_back_the_gated_call_beside_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The held call never shows a card; the agent proposes it again once it has the answer."""
        harness = _Harness(
            tmp_path,
            monkeypatch,
            ScriptedModel(
                [(START, {}, "c1"), (ASK_USER_TOOL_NAME, _question(), "q1"), (LIST, {}, "c2")],
                [(START, {}, "c3")],
                "Started.",
            ),
        )
        thread_id = harness.thread()

        asked = await harness.send(thread_id, "Make a picture.")
        answered = await harness.send(thread_id, "Ink")

        assert [card["tool_call_id"] for card in asked.output["pending_approvals"]] == ["q1"]
        returns = harness.tool_returns(thread_id)
        assert returns["q1"] == QUESTION_ANSWERED_BY_NEW_MESSAGE
        assert returns["c1"] == TOOL_HELD_FOR_QUESTION_MESSAGE
        assert [card["tool_call_id"] for card in answered.output["pending_approvals"]] == ["c3"]
        assert harness.ran == ["ListFlowsInCurrentContextRequest"]

        await harness.resolve(thread_id, c3="approve_once")

        assert harness.ran == ["ListFlowsInCurrentContextRequest", "StartFlowRequest"]

    async def test_a_switch_held_back_beside_a_question_does_not_flag_the_question(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        batch_args = {
            "requests": [
                {"request_type": "OpenWorkflowRequest", "request": {}},
                {"request_type": "StartFlowRequest", "request": {}},
            ]
        }
        harness = _Harness(
            tmp_path,
            monkeypatch,
            ScriptedModel([(BATCH, batch_args, "c1"), (ASK_USER_TOOL_NAME, _question(), "q1")], "Ink it is."),
        )
        thread_id = harness.thread()

        asked = await harness.send(thread_id, "Open it and run the flow.")

        (card,) = asked.output["pending_approvals"]
        assert (card["tool_call_id"], card["switches_workflow"]) == ("q1", False)

    async def test_a_question_cannot_be_approved(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        harness = _Harness(
            tmp_path, monkeypatch, ScriptedModel([(ASK_USER_TOOL_NAME, _question(), "q1")], "Ink it is.")
        )
        thread_id = harness.thread()
        await harness.send(thread_id, "Make a picture.")

        result = await harness.resolve(thread_id, q1="approve_once")

        assert isinstance(result, RunAgentResultFailure)
        assert "waiting for an answer to its question" in result.error["message"]
        # The question is still open, so a message still answers it.
        answered = await harness.send(thread_id, "Ink")
        assert answered.output["text"] == "Ink it is."

    async def test_cancelling_the_answer_leaves_the_question_open(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gate = ToolGate()
        harness = _Harness(
            tmp_path, monkeypatch, ScriptedModel([(ASK_USER_TOOL_NAME, _question(), "q1")], "Ink it is."), gate
        )
        thread_id = harness.thread()
        await harness.send(thread_id, "Make a picture.")

        gate.stall_before_tools = True
        answering = asyncio.create_task(harness.send(thread_id, "Oil"))
        await gate.reached.wait()
        harness.manager.on_handle_cancel_agent_request(CancelAgentRequest(thread_id=thread_id))
        cancelled = await answering
        gate.stall_before_tools = False

        assert cancelled.output["cancelled"] is True
        assert [card["tool_call_id"] for card in cancelled.output["pending_approvals"]] == ["q1"]
        assert harness.tool_returns(thread_id) == {}
        answered = await harness.send(thread_id, "Ink")
        assert answered.output["text"] == "Ink it is."

    async def test_a_long_question_is_sent_whole(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        args = _question(description="x" * 200)
        args["questions"] = [{**args["questions"][0], "header": f"Style {n}", "question": "y" * 500} for n in range(8)]
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(ASK_USER_TOOL_NAME, args, "q1")]))

        asked = await harness.send(harness.thread(), "Make a picture.")

        assert json.loads(asked.output["pending_approvals"][0]["args"]) == args

    async def test_the_agent_is_told_to_keep_ordinary_questions_in_text(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel("Hello."))

        await harness.send(harness.thread(), "Hi.")

        instructions = harness.model.requests[0][0].instructions or ""  # type: ignore[union-attr]
        assert ASK_USER_INSTRUCTIONS.strip() in instructions
        assert "burying the question in prose" not in instructions


@pytest.mark.asyncio
class TestParameterControls:
    async def test_the_agent_is_offered_controls_and_told_when_to_show_them(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel("Hello."))

        await harness.send(harness.thread(), "Hi.")

        assert PARAMETER_CONTROLS_TOOL_NAME in {tool.name for tool in harness.model.infos[0].function_tools}
        instructions = harness.model.requests[0][0].instructions or ""  # type: ignore[union-attr]
        assert PARAMETER_CONTROLS_INSTRUCTIONS.strip() in instructions

    async def test_controls_are_shown_from_the_workflow_the_agent_opened_earlier_in_the_reply(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        shown = {"parameters": [{"node_name": "eq", "parameter_name": "gamma"}]}
        model = ScriptedModel([(OPEN, {}, "o1")], [(PARAMETER_CONTROLS_TOOL_NAME, shown, "p1")], "Drag it.")
        harness = _Harness(tmp_path, monkeypatch, model)
        engine = MagicMock()
        engine.ahandle_request = AsyncMock(
            return_value=ListParametersOnNodeResultSuccess(parameter_names=["gamma"], result_details="listed")
        )
        open_workflows = OpenWorkflowSet(engine)
        tab = open_workflows.open("tab")
        opened = open_workflows.open("other")
        harness.manager._engine.open_workflows = open_workflows  # type: ignore[attr-defined]

        def engine_toolset(_workflow: WorkflowRuntime | None, conversation_id: str) -> FunctionToolset:
            async def open_workflow() -> str:
                harness.manager.engine.conversation_workflows.remember(
                    conversation_key(conversation_id), opened.workflow_id
                )
                return "opened"

            return FunctionToolset([Tool(open_workflow, name=OPEN, takes_ctx=False)])

        monkeypatch.setattr(harness.manager, "_engine_mcp_toolset", engine_toolset)
        thread_id = harness.thread()

        result = await harness.send(thread_id, "Open the other one and let me change its gamma.", tab)

        assert result.output["pending_approvals"] == []
        (returned,) = [
            part.model_response_object()
            for message in harness.storage.load_history(thread_id)
            if isinstance(message, ModelRequest)
            for part in message.parts
            if isinstance(part, ToolReturnPart) and part.tool_call_id == "p1"
        ]
        assert returned["workflow_id"] == opened.workflow_id


class TestClearToolGrants:
    @pytest.mark.asyncio
    async def test_clearing_makes_the_agent_ask_again(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(START, {}, "c1")], "Started.", [(START, {}, "c2")]))
        thread_id = harness.thread()
        await harness.send(thread_id, "Run the flow.")
        await harness.resolve(thread_id, c1="approve_for_conversation")

        cleared = harness.manager.on_handle_clear_tool_grants_request(ClearToolGrantsRequest(thread_id=thread_id))
        again = await harness.send(thread_id, "Run it again.")

        assert isinstance(cleared, ClearToolGrantsResultSuccess)
        assert cleared.thread_id == thread_id
        assert harness.storage.get_thread_metadata(thread_id).tool_grants == []
        assert [card["tool_call_id"] for card in again.output["pending_approvals"]] == ["c2"]

    def test_a_missing_thread_fails(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel())

        result = harness.manager.on_handle_clear_tool_grants_request(ClearToolGrantsRequest(thread_id="missing"))

        assert isinstance(result, ClearToolGrantsResultFailure)


@pytest.mark.asyncio
class TestOneReplyAtATime:
    """Two requests on one thread must not both resume the same paused calls."""

    async def test_a_second_answer_to_the_same_card_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(START, {}, "c1")], "Started."))
        thread_id = harness.thread()
        await harness.send(thread_id, "Run the flow.")

        first, second = await asyncio.gather(
            harness.resolve(thread_id, c1="approve_once"),
            harness.resolve(thread_id, c1="approve_once"),
        )

        assert isinstance(first, RunAgentResultSuccess)
        assert isinstance(second, RunAgentResultFailure)
        assert "a reply is already in progress in this conversation" in second.error["message"]
        assert harness.ran == ["StartFlowRequest"]

    async def test_a_message_during_an_answer_is_refused(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(START, {}, "c1")], "Started."))
        thread_id = harness.thread()
        await harness.send(thread_id, "Run the flow.")

        resolved, sent = await asyncio.gather(
            harness.resolve(thread_id, c1="approve_once"),
            harness.manager.on_handle_run_agent_request(
                RunAgentRequest(input="Never mind.", url_artifacts=[], thread_id=thread_id)
            ),
        )

        assert isinstance(resolved, RunAgentResultSuccess)
        assert isinstance(sent, RunAgentResultFailure)
        assert "a reply is already in progress in this conversation" in sent.error["message"]
        assert harness.ran == ["StartFlowRequest"]
        assert TOOL_DENIED_BY_NEW_MESSAGE not in harness.tool_returns(thread_id).values()

    async def test_a_rejected_answer_frees_the_conversation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(START, {}, "c1")], "Started."))
        thread_id = harness.thread()
        await harness.send(thread_id, "Run the flow.")

        rejected = await harness.resolve(thread_id, c1="maybe")
        accepted = await harness.resolve(thread_id, c1="approve_once")

        assert isinstance(rejected, RunAgentResultFailure)
        assert isinstance(accepted, RunAgentResultSuccess)
        assert harness.manager._active_runs == {}

    async def test_a_failed_run_frees_the_conversation(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        harness = _Harness(tmp_path, monkeypatch, ScriptedModel("Hello."))
        thread_id = harness.thread()
        real_run = harness.runner.run
        calls = 0

        async def fail_once(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls == 1:
                msg = "the model went away"
                raise RuntimeError(msg)
            return await real_run(*args, **kwargs)

        monkeypatch.setattr(harness.runner, "run", fail_once)

        failed = await harness.manager.on_handle_run_agent_request(
            RunAgentRequest(input="Hi.", url_artifacts=[], thread_id=thread_id)
        )
        retried = await harness.send(thread_id, "Hi again.")

        assert isinstance(failed, RunAgentResultFailure)
        assert retried.output["text"] == "Hello."
        assert harness.manager._active_runs == {}


@pytest.mark.asyncio
async def test_cancelling_an_answer_mid_run_never_runs_the_call_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A flow keeps running after Cancel, so the call must not stay answerable or read as never run."""
    gate = ToolGate(blocked=frozenset({"StartFlowRequest"}))
    harness = _Harness(tmp_path, monkeypatch, ScriptedModel([(START, {}, "c1")], "It may still be running."), gate)
    thread_id = harness.thread()
    await harness.send(thread_id, "Run the flow.")

    answering = asyncio.ensure_future(harness.resolve(thread_id, c1="approve_for_conversation"))
    await asyncio.wait_for(gate.reached.wait(), timeout=5)
    cancel = harness.manager.on_handle_cancel_agent_request(CancelAgentRequest(thread_id=thread_id))
    cancelled = await asyncio.wait_for(answering, timeout=5)

    assert isinstance(cancel, CancelAgentResultSuccess)
    assert cancel.was_running is True
    assert isinstance(cancelled, RunAgentResultSuccess)
    assert cancelled.output["cancelled"] is True
    assert cancelled.output["pending_approvals"] == []

    again = await harness.resolve(thread_id, c1="approve_once")
    assert isinstance(again, RunAgentResultFailure)
    assert "not waiting for approval" in again.error["message"]

    follow_up = await harness.send(thread_id, "Did it run?")
    assert follow_up.output["text"] == "It may still be running."
    assert harness.tool_returns(thread_id)["c1"] == TOOL_STOPPED_WHILE_RUNNING_MESSAGE
    assert harness.ran == ["StartFlowRequest"]


@pytest.mark.parametrize("converter", [converters.engine, converters.client])
def test_a_resolve_still_carrying_the_removed_run_config_fields_is_accepted(converter: Any) -> None:
    """Editors before griptape-vsl-gui#3686 still send them, and an engine that ignores them keeps working."""
    request = converter.structure(
        {
            "thread_id": "t",
            "decisions": [{"tool_call_id": "c1", "decision": "approve_once"}],
            "additional_mcp_servers": ["engine-kb"],
            "library_mcp_servers": ["my-library"],
            "provider_name": "my-provider",
            "model_name": "my-model",
        },
        ResolveToolApprovalsRequest,
    )

    assert request == ResolveToolApprovalsRequest(
        thread_id="t", decisions=[ToolApprovalDecision(tool_call_id="c1", decision="approve_once")]
    )
