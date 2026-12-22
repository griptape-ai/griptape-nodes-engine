from __future__ import annotations

import asyncio
import json
import threading
import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar, cast
from unittest.mock import MagicMock, patch

import pytest
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolRequestParams, ToolAnnotations
from starlette.requests import Request

from griptape_nodes.node_library.advanced_node_library import MCPTool
from griptape_nodes.retained_mode.events.base_events import RequestPayload
from griptape_nodes.retained_mode.events.context_events import CloseWorkflowRequest
from griptape_nodes.retained_mode.events.payload_registry import PayloadRegistry
from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
    AuthorizationCheckpoint,
    CheckpointAction,
    CheckpointAttribute,
    CheckpointDenial,
    CheckpointFailure,
    CheckpointSubjectType,
)
from griptape_nodes.retained_mode.managers.event_manager import RequestGateDecision
from griptape_nodes.retained_mode.managers.mcp_tool_policy import ENGINE_MCP_SERVER
from griptape_nodes.retained_mode.runtime.conversation_workflows import (
    ConversationWorkflows,
    conversation_key,
    session_key,
)
from griptape_nodes.servers import mcp as mcp_module
from griptape_nodes.servers.mcp import (
    _BATCH_MAX_AUTO_TIMEOUT_MS,
    _BATCH_PER_REQUEST_TIMEOUT_MS,
    ENGINE_TOOLS,
    EVENT_REQUEST_BATCH_TOOL_NAME,
    MCP_DOC_PAGE_LIMIT_CHARS,
    SUPPORTED_REQUEST_EVENTS,
    MCPEndpoint,
    ServedTool,
    ToolCall,
    ToolCallSender,
    _build_batch_calls,
    _dispatch_to_engine,
    _engine_served_tools,
    _event_request_batch_input_schema,
    _resolve_batch_timeout_ms,
    _summarize_result_details,
    _tool_selection_for_request,
    _tools_for_request,
    _trim_batch_results,
    _trim_response,
    call_tool,
    list_tools,
    require_engine_access_token,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from mcp.server.context import ServerRequestContext
    from starlette.types import Message

    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

# A context with no HTTP request, which the handlers serve the engine tools to.
_NO_CONTEXT = cast("ServerRequestContext[Any]", SimpleNamespace(request=None))
_ENGINE_LIST_LIBRARIES = ServedTool(tool=ENGINE_TOOLS["ListRegisteredLibrariesRequest"], server=ENGINE_MCP_SERVER)


class TestSummarizeResultDetails:
    def test_returns_none_for_none(self) -> None:
        assert _summarize_result_details(None) is None

    def test_passes_strings_through(self) -> None:
        assert _summarize_result_details("already a string") == "already a string"

    def test_joins_messages_from_nested_result_details(self) -> None:
        payload = {
            "result_details": [
                {"level": 20, "message": "first"},
                {"level": 10, "message": "second"},
            ]
        }

        assert _summarize_result_details(payload) == "first\nsecond"

    def test_returns_inner_list_when_all_messages_empty(self) -> None:
        payload = {"result_details": [{"level": 20, "message": ""}]}

        # Fall back to the raw list so we never hide data we did not recognize.
        assert _summarize_result_details(payload) == [{"level": 20, "message": ""}]

    def test_returns_input_unchanged_for_unrecognized_shape(self) -> None:
        payload = {"something_else": 1}

        assert _summarize_result_details(payload) == payload


class TestTrimResponse:
    def test_drops_envelope_noise_and_flattens_details(self) -> None:
        raw = {
            "request": {"node_type": "Probe", "library": "demo"},
            "request_id": "abc",
            "response_topic": "response",
            "retained_mode": "cmd.create_node(...)",
            "event_type": "EventResultSuccess",
            "request_type": "CreateNodeRequest",
            "result_type": "CreateNodeResultSuccess",
            "result": {
                "result_details": {
                    "result_details": [
                        {"level": 10, "message": "Created node 'Probe_1'"},
                    ]
                },
                "altered_workflow_state": True,
                "node_name": "Probe_1",
            },
        }

        trimmed = _trim_response(raw)

        assert trimmed == {
            "ok": True,
            "details": "Created node 'Probe_1'",
            "altered_workflow_state": True,
            "node_name": "Probe_1",
        }

    def test_marks_failures_with_ok_false(self) -> None:
        raw = {
            "result_type": "CreateNodeResultFailure",
            "result": {
                "result_details": {
                    "result_details": [{"level": 40, "message": "boom"}],
                },
                "altered_workflow_state": False,
            },
        }

        trimmed = _trim_response(raw)

        assert trimmed["ok"] is False
        assert trimmed["details"] == "boom"
        assert trimmed["altered_workflow_state"] is False

    def test_handles_missing_result_gracefully(self) -> None:
        trimmed = _trim_response({"result_type": "SomethingSuccess"})

        assert trimmed == {"ok": True}

    def test_drops_null_fields_of_nested_descriptions(self) -> None:
        raw = {
            "result_type": "DescribeNodeTypeResultSuccess",
            "result": {
                "result_details": None,
                "library": "Probe Library",
                "node_type": "Probe",
                "metadata": None,
                "parameters": [
                    {
                        "name": "prompt",
                        "type": "str",
                        "default_value": None,
                        "tooltip": None,
                        "ui_options": {"display_name": "Prompt", "placeholder_text": None},
                        "parent_container_name": None,
                        "max_items": None,
                    },
                ],
            },
        }

        trimmed = _trim_response(raw)

        assert trimmed == {
            "ok": True,
            "library": "Probe Library",
            "node_type": "Probe",
            "parameters": [
                {"name": "prompt", "type": "str", "ui_options": {"display_name": "Prompt", "placeholder_text": None}}
            ],
        }

    def test_keeps_null_entries_inside_node_metadata(self) -> None:
        # SetNodeMetadataRequest replaces each top-level key whole, so a nested null dropped on the
        # way out would be lost when the agent edits the dict and writes it back.
        metadata = {"position": {"x": 0, "y": None}, "custom": {"a": 1, "b": None}, "note": None}
        for result_type, extra in (
            ("GetNodeMetadataResultSuccess", {}),
            ("GetAllNodeInfoResultSuccess", {"node_resolution_state": "UNRESOLVED", "locked": False}),
        ):
            raw = {"result_type": result_type, "result": {"metadata": metadata, **extra}}

            trimmed = _trim_response(raw)

            assert trimmed["metadata"] == metadata

    def test_drops_null_fields_of_library_node_metadata(self) -> None:
        raw = {
            "result_type": "ListNodeTypesInLibraryResultSuccess",
            "result": {
                "node_types": ["Probe"],
                "node_metadata": {
                    "Probe": {
                        "category": "probes",
                        "description": "A probe",
                        "display_name": "Probe",
                        "tags": None,
                        "icon": None,
                        "deprecation": None,
                        "declarations": [],
                    },
                },
            },
        }

        trimmed = _trim_response(raw)

        assert trimmed["node_metadata"] == {
            "Probe": {"category": "probes", "description": "A probe", "display_name": "Probe", "declarations": []},
        }

    def test_keeps_null_entries_inside_parameter_values(self) -> None:
        # A client edits the value and sends it back whole, so a dropped null key would be lost.
        raw = {
            "result_type": "GetParameterValueResultSuccess",
            "result": {
                "input_types": ["dict"],
                "type": "dict",
                "output_type": "dict",
                "value": {"prompt": "x", "seed": None, "nested": {"steps": None}},
            },
        }

        trimmed = _trim_response(raw)

        assert trimmed["value"] == {"prompt": "x", "seed": None, "nested": {"steps": None}}

    def test_keeps_null_entries_inside_description_defaults_and_options(self) -> None:
        raw = {
            "result_type": "DescribeNodeTypeResultSuccess",
            "result": {
                "library": "Probe Library",
                "node_type": "Probe",
                "parameters": [
                    {"name": "config", "default_value": {"seed": None}, "options": [None, "a"]},
                ],
            },
        }

        trimmed = _trim_response(raw)

        assert trimmed["parameters"] == [{"name": "config", "default_value": {"seed": None}, "options": [None, "a"]}]

    def test_drops_only_top_level_nulls_for_an_unknown_result_type(self) -> None:
        raw = {
            "result_type": "SomethingSuccess",
            "result": {"tooltip": None, "nested": {"value": None}},
        }

        trimmed = _trim_response(raw)

        assert trimmed == {"ok": True, "nested": {"value": None}}

    def test_keeps_falsy_values_that_are_not_null(self) -> None:
        raw = {
            "result_type": "SomethingSuccess",
            "result": {
                "altered_workflow_state": False,
                "count": 0,
                "label": "",
                "items": [],
                "settings": {},
                "nested": {"enabled": False, "values": [0, "", None]},
            },
        }

        trimmed = _trim_response(raw)

        assert trimmed == {
            "ok": True,
            "altered_workflow_state": False,
            "count": 0,
            "label": "",
            "items": [],
            "settings": {},
            "nested": {"enabled": False, "values": [0, "", None]},
        }


class TestEventRequestBatchInputSchema:
    def test_enumerates_every_supported_request_type(self) -> None:
        schema = _event_request_batch_input_schema(["CreateNodeRequest", "ListRegisteredLibrariesRequest"])

        request_type_enum = schema["properties"]["requests"]["items"]["properties"]["request_type"]["enum"]
        assert request_type_enum == ["CreateNodeRequest", "ListRegisteredLibrariesRequest"]

    def test_marks_requests_required_and_non_empty(self) -> None:
        schema = _event_request_batch_input_schema(sorted(ENGINE_TOOLS))

        assert schema["required"] == ["requests"]
        assert schema["properties"]["requests"]["minItems"] == 1


class TestBuildBatchPairs:
    def test_builds_pairs_for_valid_inner_requests(self) -> None:
        raw = [
            {"request_type": "CreateNodeRequest", "request": {"node_type": "TextInput"}},
            {
                "request_type": "CreateConnectionRequest",
                "request": {
                    "source_parameter_name": "text",
                    "target_parameter_name": "prompt",
                    "source_node_name": "TextInput_1",
                    "target_node_name": "Agent_1",
                },
            },
        ]

        requests = [call.build() for call in _build_batch_calls(raw, _engine_served_tools(), "batch")]

        assert [type(request).__name__ for request in requests] == ["CreateNodeRequest", "CreateConnectionRequest"]
        assert requests[0].node_type == "TextInput"  # type: ignore[attr-defined]
        assert requests[1].source_node_name == "TextInput_1"  # type: ignore[attr-defined]

    def test_rejects_non_list_requests(self) -> None:
        with pytest.raises(TypeError, match="must be a list"):
            _build_batch_calls("not a list", _engine_served_tools(), "batch")

    def test_rejects_empty_list(self) -> None:
        with pytest.raises(ValueError, match="empty"):
            _build_batch_calls([], _engine_served_tools(), "batch")

    def test_rejects_non_dict_entry(self) -> None:
        with pytest.raises(TypeError, match="entry 0"):
            _build_batch_calls(["not a dict"], _engine_served_tools(), "batch")

    def test_rejects_unknown_request_type(self) -> None:
        with pytest.raises(ValueError, match="is not a supported tool"):
            _build_batch_calls([{"request_type": "NopeRequest", "request": {}}], _engine_served_tools(), "batch")

    def test_rejects_non_dict_request_payload(self) -> None:
        with pytest.raises(TypeError, match="must be an object"):
            _build_batch_calls(
                [{"request_type": "ListRegisteredLibrariesRequest", "request": "bad"}], _engine_served_tools(), "batch"
            )

    def test_unknown_kwargs_fail_when_the_entry_is_built(self) -> None:
        (call,) = _build_batch_calls(
            [{"request_type": "CreateNodeRequest", "request": {"node_type": "X", "bogus_field": 1}}],
            _engine_served_tools(),
            "batch",
        )
        with pytest.raises(ValueError, match="Attempted to construct CreateNodeRequest"):
            call.build()


CALLER_LIMIT = 500


class TestLibraryDocsTools:
    def test_the_docs_requests_are_tools_the_agent_can_call(self) -> None:
        for name in (
            "GetNodeDocumentationRequest",
            "ListLibraryDocumentationRequest",
            "GetLibraryDocumentationPageRequest",
        ):
            assert name in SUPPORTED_REQUEST_EVENTS
            assert name in ENGINE_TOOLS

    @pytest.mark.asyncio
    async def test_a_page_read_without_a_limit_comes_back_in_a_capped_part(self) -> None:
        seen: dict[str, object] = {}

        async def fake_dispatch(
            call: ToolCall,
            _sender: object,
            timeout_ms: int | None = None,  # noqa: ARG001
        ) -> dict[str, Any]:
            seen["payload"] = call.build()
            return {"result_type": "GetLibraryDocumentationPageResultSuccess", "result": {}}

        with patch.object(mcp_module, "_dispatch_to_engine", fake_dispatch):
            await call_tool(
                _NO_CONTEXT,
                CallToolRequestParams(
                    name="GetLibraryDocumentationPageRequest", arguments={"library": "Lib", "path": "index.md"}
                ),
            )

        assert seen["payload"].limit == MCP_DOC_PAGE_LIMIT_CHARS  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_a_limit_the_caller_sets_is_kept(self) -> None:
        seen: dict[str, object] = {}

        async def fake_dispatch(
            call: ToolCall,
            _sender: object,
            timeout_ms: int | None = None,  # noqa: ARG001
        ) -> dict[str, Any]:
            seen["payload"] = call.build()
            return {"result_type": "GetNodeDocumentationResultSuccess", "result": {}}

        with patch.object(mcp_module, "_dispatch_to_engine", fake_dispatch):
            await call_tool(
                _NO_CONTEXT,
                CallToolRequestParams(
                    name="GetNodeDocumentationRequest", arguments={"node_type": "Agent", "limit": CALLER_LIMIT}
                ),
            )

        assert seen["payload"].limit == CALLER_LIMIT  # type: ignore[attr-defined]

    def test_a_batched_docs_read_gets_the_same_cap(self) -> None:
        (call,) = _build_batch_calls(
            [{"request_type": "GetNodeDocumentationRequest", "request": {"node_type": "Agent"}}],
            _engine_served_tools(),
            "batch",
        )
        request = call.build()

        assert request.limit == MCP_DOC_PAGE_LIMIT_CHARS  # type: ignore[attr-defined]

    def test_the_listing_is_left_alone(self) -> None:
        (call,) = _build_batch_calls(
            [{"request_type": "ListLibraryDocumentationRequest", "request": {"library": "Lib"}}],
            _engine_served_tools(),
            "batch",
        )
        request = call.build()

        assert not hasattr(request, "limit")


class TestResolveBatchTimeoutMs:
    _BATCH_OF_FOUR = 4
    _LARGE_BATCH = 100
    _EXPLICIT_OVERRIDE_MS = 15000

    def test_scales_default_with_batch_size(self) -> None:
        assert (
            _resolve_batch_timeout_ms(None, self._BATCH_OF_FOUR) == _BATCH_PER_REQUEST_TIMEOUT_MS * self._BATCH_OF_FOUR
        )

    def test_caps_default_at_ceiling(self) -> None:
        # A 100-call batch would scale past the cap; the helper clamps it.
        assert _resolve_batch_timeout_ms(None, self._LARGE_BATCH) == _BATCH_MAX_AUTO_TIMEOUT_MS

    def test_passes_through_explicit_override(self) -> None:
        assert _resolve_batch_timeout_ms(self._EXPLICIT_OVERRIDE_MS, self._BATCH_OF_FOUR) == self._EXPLICIT_OVERRIDE_MS

    def test_rejects_non_int_override(self) -> None:
        with pytest.raises(TypeError, match="must be a positive integer"):
            _resolve_batch_timeout_ms("15s", self._BATCH_OF_FOUR)

    def test_rejects_zero_or_negative_override(self) -> None:
        with pytest.raises(ValueError, match="must be a positive integer"):
            _resolve_batch_timeout_ms(0, self._BATCH_OF_FOUR)
        with pytest.raises(ValueError, match="must be a positive integer"):
            _resolve_batch_timeout_ms(-1, self._BATCH_OF_FOUR)

    def test_rejects_bool_override(self) -> None:
        # bools are technically ints in Python; reject explicitly so True does not become 1ms.
        with pytest.raises(TypeError, match="must be a positive integer"):
            _resolve_batch_timeout_ms(True, self._BATCH_OF_FOUR)


class TestTrimBatchResults:
    def test_trims_each_inner_response(self) -> None:
        raw = [
            {
                "result_type": "CreateNodeResultSuccess",
                "result": {
                    "result_details": {"result_details": [{"level": 10, "message": "a"}]},
                    "node_name": "A_1",
                },
            },
            {
                "result_type": "CreateNodeResultSuccess",
                "result": {
                    "result_details": {"result_details": [{"level": 10, "message": "b"}]},
                    "node_name": "B_1",
                },
            },
        ]

        trimmed = _trim_batch_results(raw)

        assert trimmed == [
            {"ok": True, "details": "a", "node_name": "A_1"},
            {"ok": True, "details": "b", "node_name": "B_1"},
        ]

    def test_drops_null_fields_from_each_inner_response(self) -> None:
        raw = [
            {
                "result_type": "DescribeNodeTypeResultSuccess",
                "result": {"node_type": "A", "tooltip": None, "parameters": [{"name": "x", "ui_options": None}]},
            },
            Exception("boom"),
            {
                "result_type": "DescribeNodeTypeResultFailure",
                "result": {"result_details": "Missing", "node_type": None},
            },
        ]

        trimmed = _trim_batch_results(raw)

        assert trimmed == [
            {"ok": True, "node_type": "A", "parameters": [{"name": "x"}]},
            {"ok": False, "details": "boom"},
            {"ok": False, "details": "Missing"},
        ]

    def test_maps_exception_slots_to_failure_responses(self) -> None:
        raw = [
            Exception("boom"),
            {
                "result_type": "CreateNodeResultSuccess",
                "result": {
                    "result_details": {"result_details": [{"level": 10, "message": "ok"}]},
                    "node_name": "A_1",
                },
            },
        ]

        trimmed = _trim_batch_results(raw)

        assert trimmed[0] == {"ok": False, "details": "boom"}
        assert trimmed[1]["ok"] is True
        assert trimmed[1]["node_name"] == "A_1"


class TestEventRequestBatchToolName:
    def test_is_not_a_supported_request_event(self) -> None:
        # The batch tool is intentionally synthetic; gating it on SUPPORTED_REQUEST_EVENTS would
        # require a fake RequestPayload subclass and break call_tool's payload-class lookup.
        assert EVENT_REQUEST_BATCH_TOOL_NAME not in SUPPORTED_REQUEST_EVENTS


class TestRequireEngineAccessToken:
    def test_defaults_true(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("GTN_REQUIRE_ENGINE_ACCESS_TOKEN", raising=False)

        assert require_engine_access_token() is True

    def test_honors_a_value_the_environment_gets_after_this_module_imported(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GTN_REQUIRE_ENGINE_ACCESS_TOKEN", "false")

        assert require_engine_access_token() is False


class TestListTools:
    @pytest.mark.asyncio
    async def test_advertises_every_request_event_plus_the_batch_envelope(self) -> None:
        result = await list_tools(_NO_CONTEXT, None)

        names = {tool.name for tool in result.tools}
        assert names == set(SUPPORTED_REQUEST_EVENTS) | {EVENT_REQUEST_BATCH_TOOL_NAME}

    @pytest.mark.asyncio
    async def test_advertises_flow_recovery_requests(self) -> None:
        result = await list_tools(_NO_CONTEXT, None)

        names = {tool.name for tool in result.tools}
        assert {"CancelFlowRequest", "UnresolveFlowRequest"} <= names

    @pytest.mark.asyncio
    async def test_runs_a_node_with_resolve_node_request_not_execute_node_request(self) -> None:
        """ExecuteNodeRequest skips the handling NodeExecutor gives groups and loops by type."""
        result = await list_tools(_NO_CONTEXT, None)

        names = {tool.name for tool in result.tools}
        assert "ResolveNodeRequest" in names
        assert "ExecuteNodeRequest" not in names

    @pytest.mark.asyncio
    async def test_advertises_flow_validation_request(self) -> None:
        result = await list_tools(_NO_CONTEXT, None)

        names = {tool.name for tool in result.tools}
        assert "ValidateFlowDependenciesRequest" in names

    @pytest.mark.asyncio
    async def test_list_node_types_tool_offers_optional_include_metadata(self) -> None:
        result = await list_tools(_NO_CONTEXT, None)

        tools_by_name = {tool.name: tool for tool in result.tools}
        list_tool = tools_by_name["ListNodeTypesInLibraryRequest"]
        assert "include_metadata" in list_tool.input_schema["properties"]
        assert "include_metadata" not in list_tool.input_schema.get("required", [])

    @pytest.mark.asyncio
    async def test_every_tool_carries_an_object_input_schema(self) -> None:
        result = await list_tools(_NO_CONTEXT, None)

        assert all(tool.input_schema.get("type") == "object" for tool in result.tools)


class TestCallTool:
    """The 2.x low-level server no longer converts a handler raise into an error result.

    `call_tool` catches its own failures so a bad tool name or bad arguments still reach the
    client as `CallToolResult(is_error=True)` text it can read and retry from, rather than a
    JSON-RPC protocol error that carries no actionable message.
    """

    @pytest.mark.asyncio
    async def test_returns_trimmed_payload_as_text_content(self) -> None:
        async def fake_dispatch(
            _call: object,
            _sender: object,
            timeout_ms: int | None = None,  # noqa: ARG001
        ) -> dict[str, Any]:
            return {"result_type": "ListRegisteredLibrariesResultSuccess", "result": {"libraries": ["demo"]}}

        with patch.object(mcp_module, "_dispatch_to_engine", fake_dispatch):
            result = await call_tool(
                _NO_CONTEXT, CallToolRequestParams(name="ListRegisteredLibrariesRequest", arguments={})
            )

        assert result.is_error is False
        assert json.loads(result.content[0].text) == {"ok": True, "libraries": ["demo"]}  # type: ignore[union-attr]

    @pytest.mark.asyncio
    async def test_treats_missing_arguments_as_empty(self) -> None:
        seen: dict[str, object] = {}

        async def fake_dispatch(
            call: ToolCall,
            _sender: object,
            timeout_ms: int | None = None,  # noqa: ARG001
        ) -> dict[str, Any]:
            seen["payload"] = call.build()
            return {"result_type": "ListRegisteredLibrariesResultSuccess", "result": {}}

        with patch.object(mcp_module, "_dispatch_to_engine", fake_dispatch):
            result = await call_tool(_NO_CONTEXT, CallToolRequestParams(name="ListRegisteredLibrariesRequest"))

        assert result.is_error is False
        assert isinstance(seen["payload"], SUPPORTED_REQUEST_EVENTS["ListRegisteredLibrariesRequest"])

    @pytest.mark.asyncio
    async def test_dispatch_timeout_reports_the_shielding_contract(self) -> None:
        """TimeoutError stringifies to nothing; the error must still tell the client what to do.

        The engine-side work is shielded from client timeouts, so the message warns that the
        work may still complete and to verify before retrying (#6543: an agent that verified,
        retried, and was still beaten by late-landing creates minted 11 duplicate nodes).
        """

        async def timing_out(
            _call: object,
            _sender: object,
            timeout_ms: int | None = None,  # noqa: ARG001
        ) -> dict[str, Any]:
            raise TimeoutError

        with patch.object(mcp_module, "_dispatch_to_engine", timing_out):
            result = await call_tool(
                _NO_CONTEXT, CallToolRequestParams(name="ListRegisteredLibrariesRequest", arguments={})
            )

        assert result.is_error is True
        text = result.content[0].text  # type: ignore[union-attr]
        assert "ListRegisteredLibrariesRequest" in text
        assert "may still complete" in text
        assert "verify" in text

    @pytest.mark.asyncio
    async def test_an_exception_with_no_message_still_reports_its_type(self) -> None:
        async def failing(
            _call: object,
            _sender: object,
            timeout_ms: int | None = None,  # noqa: ARG001
        ) -> dict[str, Any]:
            raise ValueError

        with patch.object(mcp_module, "_dispatch_to_engine", failing):
            result = await call_tool(
                _NO_CONTEXT, CallToolRequestParams(name="ListRegisteredLibrariesRequest", arguments={})
            )

        assert result.is_error is True
        text = result.content[0].text  # type: ignore[union-attr]
        assert text  # never empty
        assert "ValueError" in text

    @pytest.mark.asyncio
    async def test_reports_unsupported_tool_as_error_result(self) -> None:
        result = await call_tool(_NO_CONTEXT, CallToolRequestParams(name="NopeRequest", arguments={}))

        assert result.is_error is True
        assert "Unsupported tool: NopeRequest" in result.content[0].text  # type: ignore[union-attr]

    @pytest.mark.asyncio
    async def test_reports_bad_arguments_as_error_result(self) -> None:
        result = await call_tool(
            _NO_CONTEXT, CallToolRequestParams(name="CreateNodeRequest", arguments={"bogus_field": 1})
        )

        assert result.is_error is True
        assert result.content[0].text  # type: ignore[union-attr]

    @pytest.mark.asyncio
    async def test_reports_dispatch_timeout_as_error_result(self) -> None:
        async def timing_out_dispatch(
            _call: object,
            _sender: object,
            timeout_ms: int | None = None,  # noqa: ARG001
        ) -> dict[str, Any]:
            raise TimeoutError

        with patch.object(mcp_module, "_dispatch_to_engine", timing_out_dispatch):
            result = await call_tool(
                _NO_CONTEXT, CallToolRequestParams(name="ListRegisteredLibrariesRequest", arguments={})
            )

        assert result.is_error is True

    @pytest.mark.asyncio
    async def test_dispatches_the_batch_envelope(self) -> None:
        async def fake_batch_dispatch(
            calls: list[ToolCall],
            _sender: object,
            timeout_ms: int,  # noqa: ARG001
        ) -> list[Any]:
            return [{"result_type": "CreateNodeResultSuccess", "result": {"node_name": "A_1"}} for _ in calls]

        with patch.object(mcp_module, "_dispatch_batch_to_engine", fake_batch_dispatch):
            result = await call_tool(
                _NO_CONTEXT,
                CallToolRequestParams(
                    name=EVENT_REQUEST_BATCH_TOOL_NAME,
                    arguments={"requests": [{"request_type": "CreateNodeRequest", "request": {"node_type": "X"}}]},
                ),
            )

        assert result.is_error is False
        assert json.loads(result.content[0].text) == [{"ok": True, "node_name": "A_1"}]  # type: ignore[union-attr]

    @pytest.mark.asyncio
    async def test_reports_malformed_batch_as_error_result(self) -> None:
        result = await call_tool(
            _NO_CONTEXT, CallToolRequestParams(name=EVENT_REQUEST_BATCH_TOOL_NAME, arguments={"requests": []})
        )

        assert result.is_error is True
        assert "empty" in result.content[0].text  # type: ignore[union-attr]


class TestDispatchToEngineShield:
    """A client-side timeout must not cancel the in-flight engine operation.

    Regression coverage for griptape-nodes-engine#4883: when a multi-node resolve runs
    longer than the MCP dispatch timeout, cancelling the engine coroutine strands the node
    it is executing in RESOLVING forever. _dispatch_to_engine shields the engine-side future
    so the timeout raises here while the engine runs to completion on its own loop.
    """

    @staticmethod
    def _a_call() -> ToolCall:
        # _handle_request_on_engine_loop is patched in these tests, so the call is never handled.
        return ToolCall(served=_ENGINE_LIST_LIBRARIES, arguments={}, undo_group="test")

    @staticmethod
    def _run_engine_loop_in_thread() -> tuple[asyncio.AbstractEventLoop, threading.Thread]:
        engine_loop = asyncio.new_event_loop()
        thread = threading.Thread(target=engine_loop.run_forever, daemon=True, name="test-engine-loop")
        thread.start()
        return engine_loop, thread

    @staticmethod
    def _stop_engine_loop(engine_loop: asyncio.AbstractEventLoop, thread: threading.Thread) -> None:
        engine_loop.call_soon_threadsafe(engine_loop.stop)
        thread.join(timeout=2)
        engine_loop.close()

    @pytest.mark.asyncio
    async def test_timeout_does_not_cancel_engine_work(self) -> None:
        engine_loop, thread = self._run_engine_loop_in_thread()
        completed = threading.Event()
        cancelled = threading.Event()

        async def slow_engine_handler(_call: object, _sender: object) -> dict[str, bool]:
            try:
                await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            completed.set()
            return {"ok": True}

        event_manager = MagicMock()
        event_manager.event_loop = engine_loop
        try:
            with (
                patch.object(mcp_module.GriptapeNodes, "EventManager", return_value=event_manager),
                patch.object(mcp_module, "_handle_request_on_engine_loop", slow_engine_handler),
            ):
                with pytest.raises(TimeoutError):
                    await _dispatch_to_engine(self._a_call(), ToolCallSender(), timeout_ms=50)

                # The shielded engine coroutine keeps running on its own loop after the
                # wait times out; wait long enough for its 0.5s body to finish.
                await asyncio.sleep(0.75)

            assert completed.is_set(), "engine work should run to completion after a client timeout"
            assert not cancelled.is_set(), "engine work must not be cancelled by a client timeout"
        finally:
            self._stop_engine_loop(engine_loop, thread)

    @pytest.mark.asyncio
    async def test_returns_result_when_engine_finishes_before_timeout(self) -> None:
        engine_loop, thread = self._run_engine_loop_in_thread()

        async def fast_engine_handler(_call: object, _sender: object) -> dict[str, bool]:
            return {"ok": True}

        event_manager = MagicMock()
        event_manager.event_loop = engine_loop
        try:
            with (
                patch.object(mcp_module.GriptapeNodes, "EventManager", return_value=event_manager),
                patch.object(mcp_module, "_handle_request_on_engine_loop", fast_engine_handler),
            ):
                result = await _dispatch_to_engine(self._a_call(), ToolCallSender(), timeout_ms=5000)

            assert result == {"ok": True}
        finally:
            self._stop_engine_loop(engine_loop, thread)


@dataclass
class ProbeListRendersRequest(RequestPayload):
    """List the probe library's renders."""


@dataclass
class ProbeStartRenderRequest(RequestPayload):
    """Start a probe render."""

    frame: int = 1


@dataclass
class _ProbeOpts:
    """A nested dataclass field, the shape an MCP tool's generated schema produces as a plain dict."""

    a: int = 0


@dataclass
class ProbeOptsRequest(RequestPayload):
    """A request whose field is a nested dataclass the request's own class does not structure."""

    opts: _ProbeOpts | None = None


_PROBE_LIBRARY_NAME = "Probe Render Library"
_PROBE_LIBRARY_SLUG = "probe_render_library"
_PROBE_TOOLS = [MCPTool(ProbeListRendersRequest, read_only=True), MCPTool(ProbeStartRenderRequest)]


def _context_for(url_path: str, query_string: bytes = b"") -> ServerRequestContext[Any]:
    """A context whose HTTP request arrived at url_path on the server's /mcp mount."""
    request = Request(
        {"type": "http", "path": url_path, "root_path": "/mcp", "query_string": query_string, "headers": []}
    )
    return cast("ServerRequestContext[Any]", SimpleNamespace(request=request))


@pytest.fixture
def probe_library() -> Iterator[None]:
    """Load a library exposing _PROBE_TOOLS, read on the calling thread instead of the engine loop."""
    library = MagicMock()
    library.get_mcp_tools.return_value = list(_PROBE_TOOLS)

    async def run_inline(func: Callable[[], Any]) -> Any:
        return func()

    with (
        patch.object(mcp_module, "_run_on_engine_loop", run_inline),
        patch.object(mcp_module.LibraryRegistry, "list_libraries", return_value=[_PROBE_LIBRARY_NAME]),
        patch.object(mcp_module.LibraryRegistry, "get_library", return_value=library),
    ):
        yield


class TestToolSelectionForRequest:
    def test_engine_endpoint_serves_engine_tools_only(self) -> None:
        selection = _tool_selection_for_request(_context_for("/mcp/").request)

        assert selection.include_engine_tools is True
        assert selection.library_slugs == ()

    def test_libraries_query_adds_libraries_to_engine_tools(self) -> None:
        selection = _tool_selection_for_request(_context_for("/mcp/", b"libraries=b,%20a,,b").request)

        assert selection.include_engine_tools is True
        assert selection.library_slugs == ("b", "a")

    @pytest.mark.parametrize("url_path", ["/mcp/libraries/acme/", "/mcp/libraries/acme"])
    def test_library_endpoint_serves_one_library_only(self, url_path: str) -> None:
        selection = _tool_selection_for_request(_context_for(url_path).request)

        assert selection.include_engine_tools is False
        assert selection.library_slugs == ("acme",)

    def test_non_http_request_gets_engine_tools(self) -> None:
        selection = _tool_selection_for_request(None)

        assert selection.include_engine_tools is True
        assert selection.library_slugs == ()


@pytest.mark.usefixtures("probe_library")
class TestLibraryTools:
    @pytest.mark.asyncio
    async def test_library_endpoint_lists_only_its_library_tools(self) -> None:
        result = await list_tools(_context_for(f"/mcp/libraries/{_PROBE_LIBRARY_SLUG}/"), None)

        names = {tool.name for tool in result.tools}
        assert names == {"ProbeListRendersRequest", "ProbeStartRenderRequest", EVENT_REQUEST_BATCH_TOOL_NAME}

    @pytest.mark.asyncio
    async def test_engine_endpoint_hides_library_tools(self) -> None:
        result = await list_tools(_context_for("/mcp/"), None)

        names = {tool.name for tool in result.tools}
        assert "ProbeListRendersRequest" not in names

    @pytest.mark.asyncio
    async def test_libraries_query_adds_library_tools_to_engine_tools(self) -> None:
        result = await list_tools(_context_for("/mcp/", f"libraries={_PROBE_LIBRARY_SLUG}".encode()), None)

        names = {tool.name for tool in result.tools}
        assert names == set(ENGINE_TOOLS) | {
            "ProbeListRendersRequest",
            "ProbeStartRenderRequest",
            EVENT_REQUEST_BATCH_TOOL_NAME,
        }

    @pytest.mark.asyncio
    async def test_marks_only_read_only_tools_with_the_hint(self) -> None:
        result = await list_tools(_context_for(f"/mcp/libraries/{_PROBE_LIBRARY_SLUG}/"), None)

        tools_by_name = {tool.name: tool for tool in result.tools}
        assert tools_by_name["ProbeListRendersRequest"].annotations == ToolAnnotations(read_only_hint=True)
        assert tools_by_name["ProbeStartRenderRequest"].annotations is None

    @pytest.mark.asyncio
    async def test_batch_tool_enumerates_the_endpoints_tools(self) -> None:
        result = await list_tools(_context_for(f"/mcp/libraries/{_PROBE_LIBRARY_SLUG}/"), None)

        batch_tool = next(tool for tool in result.tools if tool.name == EVENT_REQUEST_BATCH_TOOL_NAME)
        request_type_schema = batch_tool.input_schema["properties"]["requests"]["items"]["properties"]["request_type"]
        assert request_type_schema["enum"] == ["ProbeListRendersRequest", "ProbeStartRenderRequest"]

    @pytest.mark.asyncio
    async def test_unknown_library_endpoint_fails_with_its_name(self) -> None:
        with pytest.raises(MCPError, match="library 'missing'"):
            await list_tools(_context_for("/mcp/libraries/missing/"), None)

    @pytest.mark.asyncio
    async def test_unknown_library_in_query_fails_with_its_name(self) -> None:
        query = f"libraries={_PROBE_LIBRARY_SLUG},missing".encode()
        with pytest.raises(MCPError, match="library 'missing'"):
            await list_tools(_context_for("/mcp/", query), None)

    @pytest.mark.asyncio
    async def test_calls_a_library_tool(self) -> None:
        seen: dict[str, object] = {}

        async def fake_dispatch(
            call: ToolCall,
            _sender: object,
            timeout_ms: int | None = None,  # noqa: ARG001
        ) -> dict[str, Any]:
            seen["payload"] = call.build()
            return {"result_type": "ProbeStartRenderResultSuccess", "result": {}}

        with patch.object(mcp_module, "_dispatch_to_engine", fake_dispatch):
            result = await call_tool(
                _context_for(f"/mcp/libraries/{_PROBE_LIBRARY_SLUG}/"),
                CallToolRequestParams(name="ProbeStartRenderRequest", arguments={"frame": 7}),
            )

        assert result.is_error is False
        payload = cast("ProbeStartRenderRequest", seen["payload"])
        assert payload == ProbeStartRenderRequest(frame=7, undo_group=payload.undo_group)

    @pytest.mark.asyncio
    async def test_library_endpoint_rejects_engine_tools(self) -> None:
        result = await call_tool(
            _context_for(f"/mcp/libraries/{_PROBE_LIBRARY_SLUG}/"),
            CallToolRequestParams(name="ListRegisteredLibrariesRequest", arguments={}),
        )

        assert result.is_error is True
        assert "Unsupported tool: ListRegisteredLibrariesRequest" in result.content[0].text  # type: ignore[union-attr]

    @pytest.mark.asyncio
    async def test_engine_tool_wins_a_name_clash(self) -> None:
        clashing = MCPTool(type("ListRegisteredLibrariesRequest", (ProbeStartRenderRequest,), {}))
        tools_by_slug = {"anything": [clashing]}

        with patch.object(mcp_module, "_collect_library_tools", return_value=tools_by_slug):
            served = await _tools_for_request(_context_for("/mcp/", b"libraries=anything"))

        assert served["ListRegisteredLibrariesRequest"].tool is ENGINE_TOOLS["ListRegisteredLibrariesRequest"]

    @pytest.mark.asyncio
    async def test_first_listed_library_wins_a_name_clash(self) -> None:
        first = MCPTool(ProbeStartRenderRequest)
        second = MCPTool(ProbeStartRenderRequest, read_only=True)
        tools_by_slug = {"first": [first], "second": [second]}

        with patch.object(mcp_module, "_collect_library_tools", return_value=tools_by_slug):
            served = await _tools_for_request(_context_for("/mcp/", b"libraries=first,second"))

        assert served["ProbeStartRenderRequest"].tool is first


def _http_context(headers: dict[str, str]) -> ServerRequestContext[Any]:
    """A tool call that came over an HTTP request carrying `headers`, on the engine's own endpoint."""
    raw_headers = [(name.lower().encode(), value.encode()) for name, value in headers.items()]
    request = Request({"type": "http", "path": "/mcp/", "query_string": b"", "headers": raw_headers})
    return cast("ServerRequestContext[Any]", SimpleNamespace(request=request))


def _create_flow_call(flow_name: str) -> CallToolRequestParams:
    return CallToolRequestParams(
        name="CreateFlowRequest",
        arguments={"parent_flow_name": None, "flow_name": flow_name, "set_as_new_context": False},
    )


def _payload(result: Any) -> Any:
    return json.loads(result.content[0].text)


class TestToolCallWorkflow:
    """A tool call acts on the workflow its header names, else the one its MCP session opened, else fails."""

    @pytest.fixture(autouse=True)
    def dispatch_on_this_loop(self) -> Iterator[None]:
        """Run tool calls on the test's loop, which stands in for the engine loop, with no sessions."""

        async def dispatch_inline(
            call: ToolCall,
            sender: ToolCallSender,
            timeout_ms: int | None = None,  # noqa: ARG001
        ) -> dict[str, Any]:
            return await mcp_module._handle_request_on_engine_loop(call, sender)

        with patch.object(mcp_module, "_dispatch_to_engine", dispatch_inline):
            yield

    @pytest.fixture
    def two_open(self, engine: Engine) -> tuple[WorkflowRuntime, WorkflowRuntime]:

        opened = []
        for name in ("first", "second"):
            entry = engine.workflow_registry.register_unsaved(name, listed=False)
            opened.append(engine.open_workflow(entry.workflow_id))
        return opened[0], opened[1]

    @pytest.mark.asyncio
    async def test_a_call_naming_no_workflow_fails_even_with_one_open(self, engine: Engine) -> None:
        entry = engine.workflow_registry.register_unsaved("only", listed=False)
        only = engine.open_workflow(entry.workflow_id)

        result = await call_tool(_NO_CONTEXT, _create_flow_call("canvas"))

        assert not _payload(result)["ok"]
        assert "names no workflow" in result.content[0].text  # type: ignore[union-attr]
        assert "canvas" not in only.flows.name_to_parent_name

    @pytest.mark.asyncio
    async def test_a_call_naming_no_workflow_fails_with_several_open(
        self, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        result = await call_tool(_NO_CONTEXT, _create_flow_call("canvas"))

        assert not _payload(result)["ok"]
        assert "did not name one" in result.content[0].text  # type: ignore[union-attr]
        assert all("canvas" not in workflow.flows.name_to_parent_name for workflow in two_open)

    @pytest.mark.asyncio
    async def test_the_header_names_the_workflow(self, two_open: tuple[WorkflowRuntime, WorkflowRuntime]) -> None:
        first, second = two_open

        result = await call_tool(
            _http_context({"X-Griptape-Workflow-Id": second.workflow_id}), _create_flow_call("canvas")
        )

        assert _payload(result)["ok"], result
        assert "canvas" in second.flows.name_to_parent_name
        assert "canvas" not in first.flows.name_to_parent_name

    @pytest.mark.asyncio
    async def test_a_header_naming_a_workflow_that_is_not_open_fails_and_lists_the_open_ones(
        self, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        result = await call_tool(_http_context({"X-Griptape-Workflow-Id": "0" * 32}), _create_flow_call("canvas"))

        assert not _payload(result)["ok"]
        assert "isn't open" in result.content[0].text  # type: ignore[union-attr]
        listed = [info["workflow_id"] for info in _payload(result)["open_workflows"]]
        assert listed == [workflow.workflow_id for workflow in two_open]

    @pytest.mark.asyncio
    async def test_the_header_names_the_workflow_of_every_request_in_a_batch(
        self, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        first, second = two_open
        batch = CallToolRequestParams(
            name=EVENT_REQUEST_BATCH_TOOL_NAME,
            arguments={
                "requests": [
                    {"request_type": "CreateFlowRequest", "request": {"parent_flow_name": None, "flow_name": name}}
                    for name in ("one", "two")
                ]
            },
        )

        result = await call_tool(_http_context({"X-Griptape-Workflow-Id": second.workflow_id}), batch)

        assert [entry["ok"] for entry in _payload(result)] == [True, True]
        assert {"one", "two"} <= set(second.flows.name_to_parent_name)
        assert not {"one", "two"} & set(first.flows.name_to_parent_name)

    @pytest.mark.asyncio
    async def test_a_session_acts_on_the_workflow_it_opened(
        self, engine: Engine, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        session = _http_context({"mcp-session-id": "session-a"})

        opened = await call_tool(
            session, CallToolRequestParams(name="SetWorkflowContextRequest", arguments={"display_name": "third"})
        )
        result = await call_tool(session, _create_flow_call("canvas"))

        assert _payload(opened)["ok"], opened
        third = engine.open_workflows.all_open()[-1]
        assert third not in two_open
        assert _payload(result)["ok"], result
        assert "canvas" in third.flows.name_to_parent_name

    @pytest.mark.asyncio
    async def test_a_session_acts_on_the_workflow_open_workflow_request_opened(
        self, engine: Engine, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        session = _http_context({"mcp-session-id": "session-a"})

        opened = await call_tool(
            session, CallToolRequestParams(name="OpenWorkflowRequest", arguments={"display_name": "third"})
        )
        result = await call_tool(session, _create_flow_call("canvas"))

        assert _payload(opened)["ok"], opened
        third = engine.open_workflows.all_open()[-1]
        assert third not in two_open
        assert _payload(opened)["open_workflow"]["workflow_id"] == third.workflow_id
        assert _payload(result)["ok"], result
        assert "canvas" in third.flows.name_to_parent_name

    @pytest.mark.asyncio
    async def test_a_session_acts_on_an_open_workflow_it_opens_again(
        self, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        """Opening a workflow that's already open changes nothing but makes it the session's."""
        first, second = two_open
        session = _http_context({"mcp-session-id": "session-a"})

        opened = await call_tool(
            session, CallToolRequestParams(name="OpenWorkflowRequest", arguments={"workflow_id": second.workflow_id})
        )
        result = await call_tool(session, _create_flow_call("canvas"))

        assert _payload(opened)["already_open"], opened
        assert _payload(result)["ok"], result
        assert "canvas" in second.flows.name_to_parent_name
        assert "canvas" not in first.flows.name_to_parent_name

    @pytest.mark.asyncio
    async def test_a_failed_open_leaves_the_sessions_workflow(
        self, engine: Engine, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        _, second = two_open
        session = _http_context({"mcp-session-id": "session-a"})
        await call_tool(
            session, CallToolRequestParams(name="OpenWorkflowRequest", arguments={"workflow_id": second.workflow_id})
        )

        failed = await call_tool(
            session, CallToolRequestParams(name="OpenWorkflowRequest", arguments={"workflow_id": "0" * 32})
        )
        await call_tool(session, _create_flow_call("canvas"))

        assert not _payload(failed)["ok"]
        assert len(engine.open_workflows.all_open()) == len(two_open)
        assert "canvas" in second.flows.name_to_parent_name

    @pytest.mark.asyncio
    async def test_sessions_that_opened_different_workflows_do_not_cross(
        self,
        engine: Engine,
        two_open: tuple[WorkflowRuntime, WorkflowRuntime],  # noqa: ARG002
    ) -> None:
        session_a = _http_context({"mcp-session-id": "session-a"})
        session_b = _http_context({"mcp-session-id": "session-b"})

        await call_tool(session_a, CallToolRequestParams(name="SetWorkflowContextRequest", arguments={}))
        workflow_a = engine.open_workflows.all_open()[-1]
        await call_tool(session_b, CallToolRequestParams(name="SetWorkflowContextRequest", arguments={}))
        workflow_b = engine.open_workflows.all_open()[-1]
        await call_tool(session_a, _create_flow_call("canvas_a"))
        await call_tool(session_b, _create_flow_call("canvas_b"))

        assert set(workflow_a.flows.name_to_parent_name) == {"canvas_a"}
        assert set(workflow_b.flows.name_to_parent_name) == {"canvas_b"}

    @pytest.mark.asyncio
    async def test_a_session_whose_workflow_closed_fails_saying_so_until_it_opens_another(
        self, engine: Engine, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        first, _ = two_open
        session = _http_context({"mcp-session-id": "session-a"})
        await call_tool(session, CallToolRequestParams(name="SetWorkflowContextRequest", arguments={}))
        third = engine.open_workflows.all_open()[-1]
        engine.close_workflow(third)

        results = [await call_tool(session, _create_flow_call(name)) for name in ("canvas", "again")]
        await call_tool(
            session, CallToolRequestParams(name="OpenWorkflowRequest", arguments={"workflow_id": first.workflow_id})
        )
        reopened = await call_tool(session, _create_flow_call("after"))

        # Each call fails for the closed workflow, and lists the open ones to pick from.
        for result in results:
            assert not _payload(result)["ok"]
            assert third.workflow_id in _payload(result)["details"]
            listed = [info["workflow_id"] for info in _payload(result)["open_workflows"]]
            assert listed == [workflow.workflow_id for workflow in two_open]
        assert all("canvas" not in workflow.flows.name_to_parent_name for workflow in two_open)
        assert _payload(reopened)["ok"], reopened
        assert "after" in first.flows.name_to_parent_name

    @pytest.mark.asyncio
    @pytest.mark.parametrize("close_sends_header", [False, True])
    async def test_a_session_that_closed_its_own_workflow_can_ensure_a_new_one(
        self, engine: Engine, *, close_sends_header: bool
    ) -> None:
        session_headers = {"mcp-session-id": "session-a"}
        session = _http_context(session_headers)
        await call_tool(session, CallToolRequestParams(name="OpenWorkflowRequest", arguments={"display_name": "own"}))
        own = engine.open_workflows.all_open()[-1]
        close_headers = dict(session_headers)
        if close_sends_header:
            close_headers["X-Griptape-Workflow-Id"] = own.workflow_id

        closed = await call_tool(
            _http_context(close_headers),
            CallToolRequestParams(name="CloseWorkflowRequest", arguments={"workflow_id": own.workflow_id}),
        )
        ensured = await call_tool(session, CallToolRequestParams(name="EnsureWorkflowAndFlowRequest", arguments={}))

        assert _payload(closed)["ok"], closed
        assert own.closed
        assert _payload(ensured)["ok"], ensured
        assert _payload(ensured)["open_workflow"]["workflow_id"] != own.workflow_id

    @pytest.mark.asyncio
    async def test_a_session_that_cleared_all_state_can_ensure_a_new_workflow(self, engine: Engine) -> None:
        session = _http_context({"mcp-session-id": "session-a"})
        await call_tool(session, CallToolRequestParams(name="OpenWorkflowRequest", arguments={"display_name": "own"}))
        own = engine.open_workflows.all_open()[-1]

        cleared = await call_tool(
            session,
            CallToolRequestParams(name="ClearAllObjectStateRequest", arguments={"i_know_what_im_doing": True}),
        )
        ensured = await call_tool(session, CallToolRequestParams(name="EnsureWorkflowAndFlowRequest", arguments={}))

        assert _payload(cleared)["ok"], cleared
        assert own.closed
        assert _payload(ensured)["ok"], ensured
        assert _payload(ensured)["open_workflow"]["workflow_id"] != own.workflow_id

    @pytest.mark.asyncio
    async def test_another_sessions_close_fails_the_session_whose_workflow_it_closed(self, engine: Engine) -> None:
        session_a = _http_context({"mcp-session-id": "session-a"})
        await call_tool(session_a, CallToolRequestParams(name="OpenWorkflowRequest", arguments={"display_name": "own"}))
        own = engine.open_workflows.all_open()[-1]

        closed = await call_tool(
            _http_context({"mcp-session-id": "session-b"}),
            CallToolRequestParams(name="CloseWorkflowRequest", arguments={"workflow_id": own.workflow_id}),
        )
        ensured = await call_tool(session_a, CallToolRequestParams(name="EnsureWorkflowAndFlowRequest", arguments={}))

        assert _payload(closed)["ok"], closed
        assert not _payload(ensured)["ok"]
        assert own.workflow_id in _payload(ensured)["details"]
        assert engine.open_workflows.all_open() == []

    @pytest.mark.asyncio
    async def test_a_sessions_close_of_another_workflow_keeps_its_closed_workflow(self, engine: Engine) -> None:
        session = _http_context({"mcp-session-id": "session-a"})
        await call_tool(session, CallToolRequestParams(name="OpenWorkflowRequest", arguments={"display_name": "own"}))
        own = engine.open_workflows.all_open()[-1]
        engine.close_workflow(own)

        closed = await call_tool(
            session, CallToolRequestParams(name="CloseWorkflowRequest", arguments={"workflow_id": "some-other-id"})
        )
        ensured = await call_tool(session, CallToolRequestParams(name="EnsureWorkflowAndFlowRequest", arguments={}))

        assert _payload(closed)["ok"], closed
        assert not _payload(ensured)["ok"]
        assert own.workflow_id in _payload(ensured)["details"]

    @pytest.mark.asyncio
    async def test_another_sessions_open_leaves_a_closed_sessions_workflow(
        self,
        engine: Engine,
        two_open: tuple[WorkflowRuntime, WorkflowRuntime],  # noqa: ARG002
    ) -> None:
        session_a = _http_context({"mcp-session-id": "session-a"})
        await call_tool(session_a, CallToolRequestParams(name="SetWorkflowContextRequest", arguments={}))
        closed = engine.open_workflows.all_open()[-1]
        engine.close_workflow(closed)
        await call_tool(
            _http_context({"mcp-session-id": "session-b"}),
            CallToolRequestParams(name="SetWorkflowContextRequest", arguments={}),
        )

        result = await call_tool(session_a, _create_flow_call("canvas"))

        assert not _payload(result)["ok"]
        assert closed.workflow_id in _payload(result)["details"]

    @pytest.mark.asyncio
    async def test_a_host_call_leaves_a_closed_sessions_workflow(
        self, engine: Engine, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        session = _http_context({"mcp-session-id": "session-a"})
        await call_tool(session, CallToolRequestParams(name="SetWorkflowContextRequest", arguments={}))
        closed = engine.open_workflows.all_open()[-1]
        engine.close_workflow(closed)

        listed = await call_tool(session, CallToolRequestParams(name="ListOpenWorkflowsRequest", arguments={}))
        result = await call_tool(session, _create_flow_call("canvas"))

        assert _payload(listed)["ok"], listed
        assert not _payload(result)["ok"]
        assert closed.workflow_id in _payload(result)["details"]
        assert all("canvas" not in workflow.flows.name_to_parent_name for workflow in two_open)

    @pytest.mark.asyncio
    async def test_every_request_in_a_batch_fails_for_a_closed_sessions_workflow(
        self, engine: Engine, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        session = _http_context({"mcp-session-id": "session-a"})
        await call_tool(session, CallToolRequestParams(name="SetWorkflowContextRequest", arguments={}))
        closed = engine.open_workflows.all_open()[-1]
        engine.close_workflow(closed)
        batch = CallToolRequestParams(
            name=EVENT_REQUEST_BATCH_TOOL_NAME,
            arguments={
                "requests": [
                    {"request_type": "CreateFlowRequest", "request": {"parent_flow_name": None, "flow_name": name}}
                    for name in ("one", "two", "three")
                ]
            },
        )

        result = await call_tool(session, batch)

        for entry in _payload(result):
            assert not entry["ok"]
            assert closed.workflow_id in entry["details"]
        assert all(not {"one", "two", "three"} & set(workflow.flows.name_to_parent_name) for workflow in two_open)

    @pytest.mark.asyncio
    async def test_only_the_most_recently_used_sessions_keep_their_workflow(
        self,
        engine: Engine,
        two_open: tuple[WorkflowRuntime, WorkflowRuntime],
    ) -> None:
        """Sessions end without telling the server, so the least recently used are forgotten."""
        first, _ = two_open
        open_first = CallToolRequestParams(name="OpenWorkflowRequest", arguments={"workflow_id": first.workflow_id})

        with patch.object(engine, "_conversation_workflows", ConversationWorkflows(limit=2)):
            await call_tool(_http_context({"mcp-session-id": "oldest"}), open_first)
            await call_tool(_http_context({"mcp-session-id": "used"}), open_first)
            await call_tool(_http_context({"mcp-session-id": "oldest"}), _create_flow_call("canvas"))
            await call_tool(_http_context({"mcp-session-id": "newest"}), open_first)

            assert engine.conversation_workflows.keys() == [session_key("oldest"), session_key("newest")]

    @pytest.mark.asyncio
    async def test_a_header_naming_a_closed_workflow_does_not_stop_a_close_naming_its_workflow(
        self, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        """A close names its workflow in the body and ignores the header, as every host request does."""
        first, _ = two_open
        stale = "0" * 32

        result = await call_tool(
            _http_context({"X-Griptape-Workflow-Id": stale}),
            CallToolRequestParams(name="CloseWorkflowRequest", arguments={"workflow_id": stale}),
        )
        closed = await call_tool(
            _http_context({"X-Griptape-Workflow-Id": stale}),
            CallToolRequestParams(name="CloseWorkflowRequest", arguments={"workflow_id": first.workflow_id}),
        )

        assert _payload(result)["ok"], result
        assert _payload(result)["already_closed"]
        assert _payload(closed)["ok"], closed
        assert first.closed

    @pytest.mark.asyncio
    async def test_a_session_that_sends_a_header_keeps_no_workflow_of_its_own(
        self, engine: Engine, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        first, _ = two_open

        opened = await call_tool(
            _http_context({"mcp-session-id": "session-a", "X-Griptape-Workflow-Id": first.workflow_id}),
            CallToolRequestParams(name="SetWorkflowContextRequest", arguments={}),
        )

        assert _payload(opened)["ok"], opened
        assert engine.conversation_workflows.keys() == []

    @pytest.mark.asyncio
    async def test_a_header_keeps_reaching_its_workflow_after_a_save_as_continues_in_the_copy(
        self, engine: Engine, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        """The open workflow keeps its id through any save, so a header never has to follow it."""
        _, second = two_open
        header = _http_context({"X-Griptape-Workflow-Id": second.workflow_id})
        await call_tool(header, _create_flow_call("canvas"))
        stem = f"mcp_{uuid.uuid4().hex}"
        first_save = await call_tool(
            header, CallToolRequestParams(name="SaveWorkflowRequest", arguments={"file_name": stem})
        )
        assert _payload(first_save)["ok"], first_save

        copy = await call_tool(
            header,
            CallToolRequestParams(
                name="SaveWorkflowRequest", arguments={"file_name": f"{stem}_copy", "continue_in_copy": True}
            ),
        )
        context = await call_tool(header, CallToolRequestParams(name="GetWorkflowContextRequest", arguments={}))

        assert _payload(copy)["ok"], copy
        assert _payload(context)["ok"], context
        assert engine.open_workflows.find(second.workflow_id) is second
        assert engine.workflow_registry.get(second.workflow_id).name == f"{stem}_copy"

    @pytest.mark.asyncio
    async def test_the_header_wins_over_the_sessions_workflow(
        self, engine: Engine, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        first, _ = two_open
        await call_tool(
            _http_context({"mcp-session-id": "session-a"}),
            CallToolRequestParams(name="SetWorkflowContextRequest", arguments={}),
        )
        third = engine.open_workflows.all_open()[-1]

        result = await call_tool(
            _http_context({"mcp-session-id": "session-a", "X-Griptape-Workflow-Id": first.workflow_id}),
            _create_flow_call("canvas"),
        )

        assert _payload(result)["ok"], result
        assert "canvas" in first.flows.name_to_parent_name
        assert "canvas" not in third.flows.name_to_parent_name


class TestConversationSwitchesWorkflow:
    """A conversation starts in its header's workflow and moves to any workflow it opens, in every session."""

    @pytest.fixture(autouse=True)
    def dispatch_on_this_loop(self) -> Iterator[None]:
        async def dispatch_inline(
            call: ToolCall,
            sender: ToolCallSender,
            timeout_ms: int | None = None,  # noqa: ARG001
        ) -> dict[str, Any]:
            return await mcp_module._handle_request_on_engine_loop(call, sender)

        with patch.object(mcp_module, "_dispatch_to_engine", dispatch_inline):
            yield

    @pytest.fixture
    def two_open(self, engine: Engine) -> tuple[WorkflowRuntime, WorkflowRuntime]:
        opened = []
        for name in ("first", "second"):
            entry = engine.workflow_registry.register_unsaved(name, listed=False)
            opened.append(engine.open_workflow(entry.workflow_id))
        return opened[0], opened[1]

    @staticmethod
    def _agent(start: WorkflowRuntime, conversation: str, session: str) -> Any:
        """A call from one of an agent run's toolsets: its own MCP session, the run's start and conversation."""
        return _http_context(
            {
                "mcp-session-id": session,
                "X-Griptape-Workflow-Id": start.workflow_id,
                "X-Griptape-Conversation-Id": conversation,
            }
        )

    @pytest.mark.asyncio
    async def test_a_conversation_starts_in_its_headers_workflow(
        self, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        first, second = two_open

        result = await call_tool(self._agent(first, "reply-1", "engine-tools"), _create_flow_call("canvas"))

        assert _payload(result)["ok"], result
        assert "canvas" in first.flows.name_to_parent_name
        assert "canvas" not in second.flows.name_to_parent_name

    @pytest.mark.asyncio
    async def test_opening_another_workflow_moves_every_later_call_in_every_session(
        self, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        first, second = two_open
        opened = await call_tool(
            self._agent(first, "reply-1", "engine-tools"),
            CallToolRequestParams(name="OpenWorkflowRequest", arguments={"workflow_id": second.workflow_id}),
        )

        engine_call = await call_tool(self._agent(first, "reply-1", "engine-tools"), _create_flow_call("from_engine"))
        # A library's tools are another MCP session in the same run.
        library_call = await call_tool(
            self._agent(first, "reply-1", "library-tools"), _create_flow_call("from_library")
        )

        assert _payload(opened)["ok"], opened
        assert _payload(opened)["already_open"]
        assert _payload(engine_call)["ok"], engine_call
        assert _payload(library_call)["ok"], library_call
        assert {"from_engine", "from_library"} <= set(second.flows.name_to_parent_name)
        assert not {"from_engine", "from_library"} & set(first.flows.name_to_parent_name)
        assert not first.closed

    @pytest.mark.asyncio
    async def test_a_new_workflow_the_conversation_opens_is_the_one_it_builds_into(
        self, engine: Engine, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        first, _ = two_open
        agent = self._agent(first, "reply-1", "engine-tools")
        opened = await call_tool(
            agent, CallToolRequestParams(name="OpenWorkflowRequest", arguments={"display_name": "new"})
        )
        new = engine.open_workflows.all_open()[-1]

        result = await call_tool(agent, _create_flow_call("canvas"))

        assert _payload(opened)["ok"], opened
        assert _payload(result)["ok"], result
        assert "canvas" in new.flows.name_to_parent_name
        assert "canvas" not in first.flows.name_to_parent_name

    @pytest.mark.asyncio
    async def test_a_call_that_stays_in_its_workflow_does_not_pin_the_conversation_there(
        self, engine: Engine, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        """A save or run in the chat's own workflow reports it too, but the user's tab can still move on."""
        first, second = two_open
        stayed = await call_tool(
            self._agent(first, "reply-1", "engine-tools"),
            CallToolRequestParams(name="EnsureWorkflowAndFlowRequest", arguments={}),
        )
        assert _payload(stayed)["ok"], stayed
        assert engine.conversation_workflows.get(conversation_key("reply-1")) is None

        # The next message of the same chat comes from the other tab.
        result = await call_tool(self._agent(second, "reply-1", "engine-tools"), _create_flow_call("canvas"))

        assert _payload(result)["ok"], result
        assert "canvas" in second.flows.name_to_parent_name
        assert "canvas" not in first.flows.name_to_parent_name

    @pytest.mark.asyncio
    async def test_the_workflow_a_conversation_opened_is_kept_on_the_engine_under_its_key(
        self, engine: Engine, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        """The agent manager reads the engine's store by conversation key, so a call's header must record there."""
        first, second = two_open
        assert engine.conversation_workflows.get(conversation_key("reply-1")) is None

        await call_tool(
            self._agent(first, "reply-1", "engine-tools"),
            CallToolRequestParams(name="OpenWorkflowRequest", arguments={"workflow_id": second.workflow_id}),
        )

        assert engine.conversation_workflows.get(conversation_key("reply-1")) == second.workflow_id
        engine.conversation_workflows.forget(conversation_key("reply-1"))
        assert engine.conversation_workflows.get(conversation_key("reply-1")) is None

    @pytest.mark.asyncio
    async def test_another_conversation_stays_in_its_own_start(
        self, two_open: tuple[WorkflowRuntime, WorkflowRuntime]
    ) -> None:
        first, second = two_open
        await call_tool(
            self._agent(first, "reply-1", "engine-tools"),
            CallToolRequestParams(name="OpenWorkflowRequest", arguments={"workflow_id": second.workflow_id}),
        )

        result = await call_tool(self._agent(first, "reply-2", "engine-tools-2"), _create_flow_call("canvas"))

        assert _payload(result)["ok"], result
        assert "canvas" in first.flows.name_to_parent_name
        assert "canvas" not in second.flows.name_to_parent_name


class TestCloseKeepsUnsavedWork:
    """A tool call never closes a workflow with changes nobody saved, since closing deletes its nodes."""

    @pytest.fixture(autouse=True)
    def dispatch_on_this_loop(self) -> Iterator[None]:
        async def dispatch_inline(
            call: ToolCall,
            sender: ToolCallSender,
            timeout_ms: int | None = None,  # noqa: ARG001
        ) -> dict[str, Any]:
            return await mcp_module._handle_request_on_engine_loop(call, sender)

        with patch.object(mcp_module, "_dispatch_to_engine", dispatch_inline):
            yield

    @pytest.fixture
    def changed(self, engine: Engine) -> WorkflowRuntime:
        """An unsaved workflow named Sketch, with nothing in it yet."""
        entry = engine.workflow_registry.register_unsaved("Sketch", listed=False)
        return engine.open_workflow(entry.workflow_id)

    @staticmethod
    async def _change(workflow: WorkflowRuntime) -> None:
        result = await call_tool(
            _http_context({"X-Griptape-Workflow-Id": workflow.workflow_id}), _create_flow_call("canvas")
        )
        assert _payload(result)["ok"], result
        assert workflow.has_unsaved_changes

    @pytest.mark.asyncio
    async def test_a_never_saved_workflow_with_changes_is_not_closed(self, changed: WorkflowRuntime) -> None:
        await self._change(changed)

        result = await call_tool(
            _NO_CONTEXT,
            CallToolRequestParams(name="CloseWorkflowRequest", arguments={"workflow_id": changed.workflow_id}),
        )

        assert not _payload(result)["ok"]
        details = result.content[0].text  # type: ignore[union-attr]
        assert "never been saved" in details
        assert "SaveWorkflowRequest" in details
        assert not changed.closed

    @pytest.mark.asyncio
    async def test_a_saved_workflow_with_changes_since_is_not_closed(self, changed: WorkflowRuntime) -> None:
        header = _http_context({"X-Griptape-Workflow-Id": changed.workflow_id})
        await self._change(changed)
        saved = await call_tool(
            header,
            CallToolRequestParams(name="SaveWorkflowRequest", arguments={"file_name": f"mcp_{uuid.uuid4().hex}"}),
        )
        assert _payload(saved)["ok"], saved
        await call_tool(header, _create_flow_call("after_save"))

        result = await call_tool(
            _NO_CONTEXT,
            CallToolRequestParams(name="CloseWorkflowRequest", arguments={"workflow_id": changed.workflow_id}),
        )

        assert not _payload(result)["ok"]
        assert "changes that aren't saved" in result.content[0].text  # type: ignore[union-attr]
        assert not changed.closed

    @pytest.mark.asyncio
    async def test_a_saved_workflow_with_no_changes_closes(self, changed: WorkflowRuntime) -> None:
        header = _http_context({"X-Griptape-Workflow-Id": changed.workflow_id})
        await self._change(changed)
        await call_tool(
            header,
            CallToolRequestParams(name="SaveWorkflowRequest", arguments={"file_name": f"mcp_{uuid.uuid4().hex}"}),
        )

        result = await call_tool(
            _NO_CONTEXT,
            CallToolRequestParams(name="CloseWorkflowRequest", arguments={"workflow_id": changed.workflow_id}),
        )

        assert _payload(result)["ok"], result
        assert changed.closed

    @pytest.mark.asyncio
    async def test_clearing_everything_is_refused_while_a_workflow_has_unsaved_changes(
        self, changed: WorkflowRuntime
    ) -> None:
        await self._change(changed)

        result = await call_tool(
            _NO_CONTEXT,
            CallToolRequestParams(name="ClearAllObjectStateRequest", arguments={"i_know_what_im_doing": True}),
        )

        assert not _payload(result)["ok"]
        text = result.content[0].text  # type: ignore[union-attr]
        assert "Sketch" in text
        # A workflow that was saved and then edited is not "never saved", so the message doesn't claim it.
        assert "never saved" not in text
        assert not changed.closed

    @pytest.mark.asyncio
    async def test_the_editor_can_still_close_it(self, engine: Engine, changed: WorkflowRuntime) -> None:
        """Only tool calls are guarded. The editor closes a tab after asking the user."""
        await self._change(changed)

        result = await engine.ahandle_request(CloseWorkflowRequest(workflow_id=changed.workflow_id))

        assert result.succeeded()
        assert changed.closed


class TestUndoGroups:
    """What an agent changes can be undone, one tool call at a time."""

    def test_undo_and_redo_are_tools(self) -> None:
        assert "UndoRequest" in ENGINE_TOOLS
        assert "RedoRequest" in ENGINE_TOOLS

    @pytest.mark.asyncio
    async def test_each_tool_call_is_a_step_of_its_own(self) -> None:
        seen: list[RequestPayload] = []

        async def fake_dispatch(
            call: ToolCall,
            _sender: object,
            timeout_ms: int | None = None,  # noqa: ARG001
        ) -> dict:
            seen.append(call.build())
            return {"result_type": "SetNodeMetadataResultSuccess", "result": {}}

        params = CallToolRequestParams(name="SetNodeMetadataRequest", arguments={"node_name": "a", "metadata": {}})
        with patch.object(mcp_module, "_dispatch_to_engine", fake_dispatch):
            await call_tool(_NO_CONTEXT, params)
            await call_tool(_NO_CONTEXT, params)

        first, second = seen
        assert first.undo_group is not None
        assert second.undo_group is not None
        assert first.undo_group != second.undo_group

    @pytest.mark.asyncio
    async def test_a_batch_is_one_step(self) -> None:
        seen: list[RequestPayload] = []

        async def fake_dispatch(
            call: ToolCall,
            _sender: object,
            timeout_ms: int | None = None,  # noqa: ARG001
        ) -> dict:
            seen.append(call.build())
            return {"result_type": "SetNodeMetadataResultSuccess", "result": {}}

        inner = {"request_type": "SetNodeMetadataRequest", "request": {"node_name": "a", "metadata": {}}}
        params = CallToolRequestParams(name=EVENT_REQUEST_BATCH_TOOL_NAME, arguments={"requests": [inner, inner]})
        with patch.object(mcp_module, "_dispatch_to_engine", fake_dispatch):
            await call_tool(_NO_CONTEXT, params)

        first, second = seen
        assert first.undo_group is not None
        assert first.undo_group == second.undo_group

    @pytest.mark.asyncio
    async def test_a_group_the_agent_names_is_kept(self) -> None:
        seen: list[RequestPayload] = []

        async def fake_dispatch(
            call: ToolCall,
            _sender: object,
            timeout_ms: int | None = None,  # noqa: ARG001
        ) -> dict:
            seen.append(call.build())
            return {"result_type": "SetNodeMetadataResultSuccess", "result": {}}

        arguments = {"node_name": "a", "metadata": {}, "undo_group": "layout"}
        with patch.object(mcp_module, "_dispatch_to_engine", fake_dispatch):
            await call_tool(_NO_CONTEXT, CallToolRequestParams(name="SetNodeMetadataRequest", arguments=arguments))

        assert seen[0].undo_group == "layout"


class TestReadOnlyEngineTools:
    def test_every_read_only_name_is_an_engine_tool(self) -> None:
        assert ENGINE_TOOLS.keys() >= mcp_module.READ_ONLY_ENGINE_REQUESTS

    def test_getters_are_read_only_and_changes_are_not(self) -> None:
        assert ENGINE_TOOLS["ListNodesInFlowRequest"].read_only
        assert not ENGINE_TOOLS["CreateNodeRequest"].read_only
        assert not ENGINE_TOOLS["DescribeNodeTypeRequest"].read_only
        assert not ENGINE_TOOLS["GetNodeDocumentationRequest"].read_only


class TestInvokeMCPToolPolicy:
    """Every tool call asks the license policy first, as the tool it was called as."""

    @pytest.fixture(autouse=True)
    def dispatch_on_this_loop(self) -> Iterator[None]:
        async def dispatch_inline(
            call: ToolCall,
            sender: ToolCallSender,
            timeout_ms: int | None = None,  # noqa: ARG001
        ) -> dict[str, Any]:
            return await mcp_module._handle_request_on_engine_loop(call, sender)

        with patch.object(mcp_module, "_dispatch_to_engine", dispatch_inline):
            yield

    @pytest.fixture
    def checkpoints(self, engine: Engine) -> Iterator[list[AuthorizationCheckpoint]]:
        """Record every MCP tool checkpoint, denying the ones whose tool name is in `denied_names`."""
        seen: list[AuthorizationCheckpoint] = []

        def hook(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            if checkpoint.action != CheckpointAction.INVOKE_MCP_TOOL:
                return None
            seen.append(checkpoint)
            if checkpoint.attributes[CheckpointAttribute.NAME] not in self.denied_names:
                return None
            return CheckpointDenial(failures=(CheckpointFailure(detail="Arbitrary tools are off for this show."),))

        self.denied_names: set[str] = set()
        engine.event_manager.add_authorization_hook(hook)
        yield seen
        engine.event_manager.remove_authorization_hook(hook)

    @pytest.mark.asyncio
    async def test_an_engine_tool_is_checked_as_the_engine_servers(
        self, checkpoints: list[AuthorizationCheckpoint]
    ) -> None:
        await call_tool(_NO_CONTEXT, CallToolRequestParams(name="ListRegisteredLibrariesRequest", arguments={}))

        (checkpoint,) = checkpoints
        assert checkpoint.subject_type == CheckpointSubjectType.MCP_TOOL
        assert checkpoint.subject_id == "engine/ListRegisteredLibrariesRequest"
        assert checkpoint.attributes == {
            CheckpointAttribute.ID: "engine/ListRegisteredLibrariesRequest",
            CheckpointAttribute.NAME: "ListRegisteredLibrariesRequest",
            CheckpointAttribute.SERVER_ID: "engine",
            CheckpointAttribute.SERVER_KIND: "engine",
            CheckpointAttribute.READ_ONLY: True,
        }

    @pytest.mark.usefixtures("probe_library")
    @pytest.mark.asyncio
    async def test_a_library_tool_is_checked_under_its_library(
        self, checkpoints: list[AuthorizationCheckpoint]
    ) -> None:
        self.denied_names = {"ProbeListRendersRequest"}

        await call_tool(
            _context_for(f"/mcp/libraries/{_PROBE_LIBRARY_SLUG}/"),
            CallToolRequestParams(name="ProbeListRendersRequest", arguments={}),
        )

        (checkpoint,) = checkpoints
        assert checkpoint.subject_id == f"library:{_PROBE_LIBRARY_SLUG}/ProbeListRendersRequest"
        assert checkpoint.attributes[CheckpointAttribute.SERVER_ID] == f"library:{_PROBE_LIBRARY_SLUG}"
        assert checkpoint.attributes[CheckpointAttribute.SERVER_KIND] == "library"
        assert checkpoint.attributes[CheckpointAttribute.READ_ONLY] is True

    @pytest.mark.asyncio
    async def test_a_denied_call_is_refused_with_the_policy_reason_and_never_built_or_handled(
        self, checkpoints: list[AuthorizationCheckpoint]
    ) -> None:
        self.denied_names = {"ListRegisteredLibrariesRequest"}

        with (
            patch.object(mcp_module.ToolCall, "build") as build,
            patch.object(mcp_module.GriptapeNodes, "get_instance") as get_instance,
        ):
            result = await call_tool(
                _NO_CONTEXT, CallToolRequestParams(name="ListRegisteredLibrariesRequest", arguments={})
            )

        assert len(checkpoints) == 1
        assert result.is_error is True
        assert result.content[0].text == (  # type: ignore[union-attr]
            "Attempted to run the MCP tool 'engine/ListRegisteredLibrariesRequest'. "
            "Failed because Arbitrary tools are off for this show."
        )
        build.assert_not_called()
        get_instance.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_denied_batch_entry_fails_in_its_slot_and_the_rest_run(
        self, checkpoints: list[AuthorizationCheckpoint]
    ) -> None:
        self.denied_names = {"ListRegisteredLibrariesRequest"}
        batch = {
            "requests": [
                {"request_type": "ListRegisteredLibrariesRequest", "request": {}},
                {"request_type": "ListOpenWorkflowsRequest", "request": {}},
            ]
        }

        result = await call_tool(
            _NO_CONTEXT, CallToolRequestParams(name=EVENT_REQUEST_BATCH_TOOL_NAME, arguments=batch)
        )

        assert [checkpoint.subject_id for checkpoint in checkpoints] == [
            "engine/ListRegisteredLibrariesRequest",
            "engine/ListOpenWorkflowsRequest",
        ]
        denied, permitted = json.loads(result.content[0].text)  # type: ignore[union-attr]
        assert denied == {
            "ok": False,
            "details": "Attempted to run the MCP tool 'engine/ListRegisteredLibrariesRequest'. "
            "Failed because Arbitrary tools are off for this show.",
        }
        assert permitted["ok"] is True


class TestRequestGates:
    """Every tool call's request passes the engine's request gates, as a worker's request does."""

    @pytest.fixture(autouse=True)
    def dispatch_on_this_loop(self) -> Iterator[None]:
        async def dispatch_inline(
            call: ToolCall,
            sender: ToolCallSender,
            timeout_ms: int | None = None,  # noqa: ARG001
        ) -> dict[str, Any]:
            return await mcp_module._handle_request_on_engine_loop(call, sender)

        with patch.object(mcp_module, "_dispatch_to_engine", dispatch_inline):
            yield

    @pytest.fixture
    def gated(self, engine: Engine) -> Iterator[list[dict]]:
        """Record every envelope the gate sees, refusing the request types in `refused`."""
        seen: list[dict] = []

        def gate(envelope: dict) -> RequestGateDecision:
            seen.append(envelope)
            request_type = envelope["payload"]["request_type"]
            if request_type in self.refused:
                return RequestGateDecision(forward=None, denials=[f"{request_type} is off for this show."])
            return RequestGateDecision(forward=self.rewrite(envelope), denials=[])

        self.refused: set[str] = set()
        self.rewrite: Callable[[dict], dict] = lambda envelope: envelope
        engine.event_manager.add_request_gate(gate)
        yield seen
        engine.event_manager.remove_request_gate(gate)

    @pytest.mark.asyncio
    async def test_a_tool_calls_request_reaches_the_gate_as_its_wire_envelope(self, gated: list[dict]) -> None:
        result = await call_tool(
            _NO_CONTEXT, CallToolRequestParams(name="ListRegisteredLibrariesRequest", arguments={})
        )

        assert result.is_error is False
        [envelope] = gated
        assert envelope["type"] == "EventRequest"
        assert envelope["payload"]["request_type"] == "ListRegisteredLibrariesRequest"

    @pytest.mark.asyncio
    async def test_a_refused_request_is_an_error_naming_it_and_the_reason_and_is_never_handled(
        self, gated: list[dict]
    ) -> None:
        self.refused = {"ListRegisteredLibrariesRequest"}

        with patch.object(mcp_module.GriptapeNodes, "get_instance") as get_instance:
            result = await call_tool(
                _NO_CONTEXT, CallToolRequestParams(name="ListRegisteredLibrariesRequest", arguments={})
            )

        assert len(gated) == 1
        assert result.is_error is True
        assert result.content[0].text == (  # type: ignore[union-attr]
            "Attempted to run 'ListRegisteredLibrariesRequest' from an MCP tool call. Failed because the license "
            "policy refused it. ListRegisteredLibrariesRequest is off for this show."
        )
        get_instance.assert_not_called()

    @pytest.mark.usefixtures("probe_library")
    @pytest.mark.asyncio
    async def test_an_unregistered_request_type_is_reported_as_such_not_as_a_refusal(self, gated: list[dict]) -> None:
        result = await call_tool(
            _context_for(f"/mcp/libraries/{_PROBE_LIBRARY_SLUG}/"),
            CallToolRequestParams(name="ProbeListRendersRequest", arguments={}),
        )

        assert gated == []
        assert result.is_error is True
        text = result.content[0].text  # type: ignore[union-attr]
        assert "'ProbeListRendersRequest' is not a registered request type" in text
        assert "refused" not in text

    @pytest.mark.asyncio
    async def test_each_batch_entry_is_gated_and_a_refused_one_fails_in_its_slot(self, gated: list[dict]) -> None:
        self.refused = {"ListRegisteredLibrariesRequest"}
        batch = {
            "requests": [
                {"request_type": "ListRegisteredLibrariesRequest", "request": {}},
                {"request_type": "ListOpenWorkflowsRequest", "request": {}},
            ]
        }

        result = await call_tool(
            _NO_CONTEXT, CallToolRequestParams(name=EVENT_REQUEST_BATCH_TOOL_NAME, arguments=batch)
        )

        assert sorted(envelope["payload"]["request_type"] for envelope in gated) == [
            "ListOpenWorkflowsRequest",
            "ListRegisteredLibrariesRequest",
        ]
        refused, permitted = json.loads(result.content[0].text)  # type: ignore[union-attr]
        assert refused["ok"] is False
        assert "ListRegisteredLibrariesRequest is off for this show." in refused["details"]
        assert permitted["ok"] is True

    @pytest.mark.asyncio
    async def test_the_request_handled_is_the_one_the_gate_forwards(self, gated: list[dict]) -> None:
        def relabel(envelope: dict) -> dict:
            forwarded = json.loads(json.dumps(envelope))
            forwarded["payload"]["request"]["undo_label"] = "from the gate"
            return forwarded

        self.rewrite = relabel
        engine_instance = mcp_module.GriptapeNodes.get_instance()
        handle = engine_instance.ahandle_request
        handled: list[RequestPayload] = []

        async def spy(request: RequestPayload, **kwargs: Any) -> Any:
            handled.append(request)
            return await handle(request, **kwargs)

        with patch.object(engine_instance, "ahandle_request", spy):
            await call_tool(_NO_CONTEXT, CallToolRequestParams(name="ListRegisteredLibrariesRequest", arguments={}))

        assert len(gated) == 1
        [request] = handled
        assert request.undo_label == "from the gate"

    @pytest.mark.asyncio
    async def test_the_request_handled_is_the_one_built_when_no_gate_rewrites_it(self, gated: list[dict]) -> None:
        built: list[RequestPayload] = []
        original_build = mcp_module.ToolCall.build

        def spy_build(self: ToolCall) -> RequestPayload:
            request = original_build(self)
            built.append(request)
            return request

        engine_instance = mcp_module.GriptapeNodes.get_instance()
        handle = engine_instance.ahandle_request
        handled: list[RequestPayload] = []

        async def spy_handle(request: RequestPayload, **kwargs: Any) -> Any:
            handled.append(request)
            return await handle(request, **kwargs)

        with (
            patch.object(mcp_module.ToolCall, "build", spy_build),
            patch.object(engine_instance, "ahandle_request", spy_handle),
        ):
            await call_tool(_NO_CONTEXT, CallToolRequestParams(name="ListRegisteredLibrariesRequest", arguments={}))

        assert len(gated) == 1
        [request] = built
        [handled_request] = handled
        assert handled_request is request


class TestAdmitThroughRequestGatesPreservesStructuredFields:
    """A request a gate doesn't rewrite, or no gate is registered for, is handed on as built."""

    @pytest.fixture(autouse=True)
    def registered(self) -> Iterator[None]:
        PayloadRegistry.register(ProbeOptsRequest)
        try:
            yield
        finally:
            del PayloadRegistry._registry[ProbeOptsRequest.__name__]

    def test_build_structures_a_nested_dataclass_field(self) -> None:
        call = ToolCall(
            served=ServedTool(tool=MCPTool(ProbeOptsRequest), server=ENGINE_MCP_SERVER),
            arguments={"opts": {"a": 1}},
            undo_group="test",
        )

        request = call.build()

        assert isinstance(request.opts, _ProbeOpts)  # type: ignore[attr-defined]
        assert request.opts.a == 1  # type: ignore[attr-defined]

    def test_admitted_without_a_gate_registered(self) -> None:
        request = ProbeOptsRequest(opts=_ProbeOpts(a=1))

        admitted = mcp_module._admit_through_request_gates(request)

        assert admitted is request

    def test_admitted_under_a_pass_through_gate(self, engine: Engine) -> None:
        def gate(envelope: dict) -> RequestGateDecision:
            return RequestGateDecision(forward=envelope, denials=[])

        engine.event_manager.add_request_gate(gate)
        try:
            request = ProbeOptsRequest(opts=_ProbeOpts(a=1))

            admitted = mcp_module._admit_through_request_gates(request)

            assert admitted is request
        finally:
            engine.event_manager.remove_request_gate(gate)


@dataclass
class ProbeUnwritableRequest(RequestPayload):
    """A request whose field holds a value cattrs has no hook for, so it can't reach the wire format."""

    val: Any = None


class TestAdmitThroughRequestGatesWireFormatError:
    @pytest.fixture(autouse=True)
    def registered(self) -> Iterator[None]:
        PayloadRegistry.register(ProbeUnwritableRequest)
        try:
            yield
        finally:
            del PayloadRegistry._registry[ProbeUnwritableRequest.__name__]

    def test_a_value_the_wire_format_cant_write_is_a_format_error_under_a_gate(self, engine: Engine) -> None:
        def gate(envelope: dict) -> RequestGateDecision:
            return RequestGateDecision(forward=envelope, denials=[])

        engine.event_manager.add_request_gate(gate)
        try:
            with pytest.raises(ValueError, match="wire format"):
                mcp_module._admit_through_request_gates(ProbeUnwritableRequest(val=object()))
        finally:
            engine.event_manager.remove_request_gate(gate)


@dataclass
class _ProbeClashRequestFirst(RequestPayload):
    """Registered under the same name as `_ProbeClashRequestSecond`, simulating a name clash."""


@dataclass
class _ProbeClashRequestSecond(RequestPayload):
    """Registered under the same name as `_ProbeClashRequestFirst`, simulating a name clash."""


_ProbeClashRequestFirst.__name__ = _ProbeClashRequestFirst.__qualname__ = "ProbeClashRequest"
_ProbeClashRequestSecond.__name__ = _ProbeClashRequestSecond.__qualname__ = "ProbeClashRequest"


class TestAdmitThroughRequestGatesNameClash:
    """Two request classes registered under the same name: the registry only ever holds one.

    A built request whose class isn't the one currently registered under its name is still
    admitted as long as nothing re-reads it from the wire format: the registered-name check only
    asks whether the name is registered to anything, and a gate that doesn't rewrite the envelope
    hands the built request back unchanged.
    """

    @pytest.fixture(autouse=True)
    def registered(self) -> Iterator[None]:
        PayloadRegistry.register(_ProbeClashRequestSecond)
        try:
            yield
        finally:
            del PayloadRegistry._registry[_ProbeClashRequestFirst.__name__]

    def test_admitted_without_a_gate_registered(self) -> None:
        request = _ProbeClashRequestFirst()

        admitted = mcp_module._admit_through_request_gates(request)

        assert admitted is request

    def test_admitted_under_a_pass_through_gate(self, engine: Engine) -> None:
        def gate(envelope: dict) -> RequestGateDecision:
            return RequestGateDecision(forward=envelope, denials=[])

        engine.event_manager.add_request_gate(gate)
        try:
            request = _ProbeClashRequestFirst()

            admitted = mcp_module._admit_through_request_gates(request)

            assert admitted is request
        finally:
            engine.event_manager.remove_request_gate(gate)

    def test_admitted_under_a_gate_that_forwards_an_equal_copy(self, engine: Engine) -> None:
        def gate(envelope: dict) -> RequestGateDecision:
            return RequestGateDecision(forward=json.loads(json.dumps(envelope)), denials=[])

        engine.event_manager.add_request_gate(gate)
        try:
            request = _ProbeClashRequestFirst()

            admitted = mcp_module._admit_through_request_gates(request)

            assert admitted is request
        finally:
            engine.event_manager.remove_request_gate(gate)


class TestMCPEndpoint:
    _INITIALIZE: ClassVar[dict[str, Any]] = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}},
    }

    @pytest.mark.asyncio
    async def test_the_endpoint_answers_a_request_its_host_hands_it_with_no_check_of_its_own(self) -> None:
        endpoint = MCPEndpoint()
        body = json.dumps(self._INITIALIZE).encode()
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/mcp/",
            "raw_path": b"/mcp/",
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"accept", b"application/json, text/event-stream"),
                (b"content-type", b"application/json"),
            ],
            "client": ("127.0.0.1", 50000),
            "server": ("127.0.0.1", 8125),
        }
        # receive and send run on the endpoint's own loop, so they share state through threading primitives.
        sent: list[Message] = []
        response_ended = threading.Event()
        body_sent = threading.Event()

        async def receive() -> Message:
            if not body_sent.is_set():
                body_sent.set()
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.to_thread(response_ended.wait)
            return {"type": "http.disconnect"}

        async def send(message: Message) -> None:
            sent.append(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                response_ended.set()

        await asyncio.wait_for(asyncio.wrap_future(endpoint.handle(scope, receive, send)), timeout=10)

        start = sent[0]
        assert start["type"] == "http.response.start"
        assert start["status"] == 200  # noqa: PLR2004
        assert any(name == b"mcp-session-id" for name, _ in start["headers"])
        response_body = b"".join(message.get("body", b"") for message in sent[1:])
        assert b"serverInfo" in response_body
