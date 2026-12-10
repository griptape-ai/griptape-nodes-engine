import asyncio
import contextlib
import dataclasses
import functools
import json
import logging
import os
import socket
import types
import typing
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

import uvicorn
from fastapi import FastAPI
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.streamable_http import MCP_SESSION_ID_HEADER
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.shared.exceptions import MCPError
from mcp.types import (
    INVALID_REQUEST,
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
    ToolAnnotations,
)
from starlette.requests import Request
from starlette.types import Receive, Scope, Send

from griptape_nodes.node_library.advanced_node_library import MCPTool
from griptape_nodes.node_library.library_registry import LibraryRegistry
from griptape_nodes.retained_mode.beta_features import library_config_slug
from griptape_nodes.retained_mode.events import converters
from griptape_nodes.retained_mode.events.app_events import ReportsOpenWorkflow
from griptape_nodes.retained_mode.events.base_events import (
    EventResultFailure,
    EventResultSuccess,
    RequestPayload,
    ResultPayload,
)
from griptape_nodes.retained_mode.events.config_events import (
    GetConfigValueRequest,
    GetWorkspaceRequest,
)
from griptape_nodes.retained_mode.events.connection_events import (
    CreateConnectionRequest,
    DeleteConnectionRequest,
    ListConnectionsForNodeRequest,
)
from griptape_nodes.retained_mode.events.context_events import (
    CloseWorkflowRequest,
    EnsureWorkflowAndFlowRequest,
    GetWorkflowContextRequest,
    ListOpenWorkflowsRequest,
    OpenWorkflowRequest,
    SetWorkflowContextRequest,
)
from griptape_nodes.retained_mode.events.execution_events import (
    CancelFlowRequest,
    ResolveNodeRequest,
    StartFlowFromNodeRequest,
    StartFlowRequest,
    UnresolveFlowRequest,
)
from griptape_nodes.retained_mode.events.flow_events import (
    AutoLayoutFlowRequest,
    CreateFlowRequest,
    DeleteFlowRequest,
    GetFlowSummaryRequest,
    ListFlowsInCurrentContextRequest,
    ListNodesInFlowRequest,
)
from griptape_nodes.retained_mode.events.library_documentation_events import (
    GetLibraryDocumentationPageRequest,
    GetNodeDocumentationRequest,
    ListLibraryDocumentationRequest,
)
from griptape_nodes.retained_mode.events.library_events import (
    DescribeNodeTypeRequest,
    GetEngineSourceInfoRequest,
    GetLibrarySourceInfoRequest,
    ListCategoriesInLibraryRequest,
    ListNodeTypesInLibraryRequest,
    ListRegisteredLibrariesRequest,
    RegisterSandboxNodeFromSourceRequest,
)
from griptape_nodes.retained_mode.events.node_events import (
    CreateNodeRequest,
    DeleteNodeRequest,
    GetAllNodeInfoRequest,
    GetNodeMetadataRequest,
    GetNodeResolutionStateRequest,
    ListParametersOnNodeRequest,
    ResetNodeToDefaultsRequest,
    SetLockNodeStateRequest,
    SetNodeMetadataRequest,
)
from griptape_nodes.retained_mode.events.object_events import (
    ClearAllObjectStateRequest,
    GetSelectionRequest,
    RenameObjectRequest,
    SetSelectionRequest,
)
from griptape_nodes.retained_mode.events.parameter_events import (
    AddParameterToNodeRequest,
    GetConnectionsForParameterRequest,
    GetParameterDetailsRequest,
    GetParameterValueRequest,
    SetParameterValueRequest,
)
from griptape_nodes.retained_mode.events.payload_registry import PayloadRegistry
from griptape_nodes.retained_mode.events.undo_events import RedoRequest, UndoRequest
from griptape_nodes.retained_mode.events.validation_events import ValidateFlowDependenciesRequest
from griptape_nodes.retained_mode.events.workflow_events import (
    ListAllWorkflowsRequest,
    RunWorkflowWithCurrentStateRequest,
    SaveWorkflowRequest,
)
from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes
from griptape_nodes.retained_mode.managers.config_manager import ConfigManager
from griptape_nodes.retained_mode.managers.event_manager import ResultContext
from griptape_nodes.retained_mode.managers.secrets_manager import SecretsManager
from griptape_nodes.serialization.values import DisplayValue

SUPPORTED_REQUEST_EVENTS: dict[str, type[RequestPayload]] = {
    # Workflows
    "RunWorkflowWithCurrentStateRequest": RunWorkflowWithCurrentStateRequest,
    "ListAllWorkflowsRequest": ListAllWorkflowsRequest,
    # Workflow context
    "SetWorkflowContextRequest": SetWorkflowContextRequest,
    "GetWorkflowContextRequest": GetWorkflowContextRequest,
    "EnsureWorkflowAndFlowRequest": EnsureWorkflowAndFlowRequest,
    "OpenWorkflowRequest": OpenWorkflowRequest,
    "CloseWorkflowRequest": CloseWorkflowRequest,
    "ListOpenWorkflowsRequest": ListOpenWorkflowsRequest,
    # Libraries
    "ListRegisteredLibrariesRequest": ListRegisteredLibrariesRequest,
    "ListNodeTypesInLibraryRequest": ListNodeTypesInLibraryRequest,
    "ListCategoriesInLibraryRequest": ListCategoriesInLibraryRequest,
    "RegisterSandboxNodeFromSourceRequest": RegisterSandboxNodeFromSourceRequest,
    "DescribeNodeTypeRequest": DescribeNodeTypeRequest,
    # Library docs (read-only): what a node is for, what a library ships, and the pages it wrote
    "GetNodeDocumentationRequest": GetNodeDocumentationRequest,
    "ListLibraryDocumentationRequest": ListLibraryDocumentationRequest,
    "GetLibraryDocumentationPageRequest": GetLibraryDocumentationPageRequest,
    # Configuration
    "GetConfigValueRequest": GetConfigValueRequest,
    "GetWorkspaceRequest": GetWorkspaceRequest,
    # Execution
    "ResolveNodeRequest": ResolveNodeRequest,
    "StartFlowRequest": StartFlowRequest,
    "StartFlowFromNodeRequest": StartFlowFromNodeRequest,
    "CancelFlowRequest": CancelFlowRequest,
    "UnresolveFlowRequest": UnresolveFlowRequest,
    "ValidateFlowDependenciesRequest": ValidateFlowDependenciesRequest,
    # Flows
    "CreateFlowRequest": CreateFlowRequest,
    "DeleteFlowRequest": DeleteFlowRequest,
    "ListFlowsInCurrentContextRequest": ListFlowsInCurrentContextRequest,
    # Nodes
    "CreateNodeRequest": CreateNodeRequest,
    "DeleteNodeRequest": DeleteNodeRequest,
    "ListNodesInFlowRequest": ListNodesInFlowRequest,
    "GetFlowSummaryRequest": GetFlowSummaryRequest,
    "AutoLayoutFlowRequest": AutoLayoutFlowRequest,
    "GetNodeResolutionStateRequest": GetNodeResolutionStateRequest,
    "GetNodeMetadataRequest": GetNodeMetadataRequest,
    "SetNodeMetadataRequest": SetNodeMetadataRequest,
    "ResetNodeToDefaultsRequest": ResetNodeToDefaultsRequest,
    "SetLockNodeStateRequest": SetLockNodeStateRequest,
    # Objects
    "RenameObjectRequest": RenameObjectRequest,
    "ClearAllObjectStateRequest": ClearAllObjectStateRequest,
    # Selection: what the user has selected on the canvas, and selecting nodes for them
    "GetSelectionRequest": GetSelectionRequest,
    "SetSelectionRequest": SetSelectionRequest,
    # Connections
    "CreateConnectionRequest": CreateConnectionRequest,
    "DeleteConnectionRequest": DeleteConnectionRequest,
    "ListConnectionsForNodeRequest": ListConnectionsForNodeRequest,
    # Parameters
    "ListParametersOnNodeRequest": ListParametersOnNodeRequest,
    "GetParameterValueRequest": GetParameterValueRequest,
    "SetParameterValueRequest": SetParameterValueRequest,
    "GetParameterDetailsRequest": GetParameterDetailsRequest,
    "GetConnectionsForParameterRequest": GetConnectionsForParameterRequest,
    # Expander-style ParameterList parameters (e.g. input_images on OpenAiImageGeneration) require
    # a slot to be created before a connection can be made. AddParameterToNodeRequest creates that
    # slot and returns its UUID name, which can then be used as the target of CreateConnectionRequest.
    "AddParameterToNodeRequest": AddParameterToNodeRequest,
    # Batch node info (metadata + state + connections + params in one call)
    "GetAllNodeInfoRequest": GetAllNodeInfoRequest,
    # Workflow persistence
    "SaveWorkflowRequest": SaveWorkflowRequest,
    # Undo history
    "UndoRequest": UndoRequest,
    "RedoRequest": RedoRequest,
    # Library / engine source discovery (read-only)
    "GetLibrarySourceInfoRequest": GetLibrarySourceInfoRequest,
    "GetEngineSourceInfoRequest": GetEngineSourceInfoRequest,
}
ENGINE_TOOLS: dict[str, MCPTool] = {
    name: MCPTool(request_type) for name, request_type in SUPPORTED_REQUEST_EVENTS.items()
}

# Libraries expose tools through AdvancedNodeLibrary.get_mcp_tools(). They are kept off the engine's
# endpoint by default so a client only pays the context cost of the products it uses:
#   /mcp/                        engine tools
#   /mcp/?libraries=<slug>,...   engine tools plus the named libraries' tools
#   /mcp/libraries/<slug>/       one library's tools only
LIBRARIES_PATH_SEGMENT = "libraries"
LIBRARIES_QUERY_PARAM = "libraries"


@dataclass(frozen=True)
class LibraryMCPTools:
    """The MCP tools one loaded library exposes."""

    library_name: str
    # The library's name in the address it is served at, /mcp/libraries/<slug>/.
    slug: str
    tools: list[MCPTool]


@dataclass(frozen=True)
class _ToolSelection:
    """Which tools the endpoint a request arrived on serves."""

    include_engine_tools: bool
    # In the order the client listed them, which decides who wins a name clash between libraries.
    library_slugs: tuple[str, ...]


# Synthetic MCP tool name for the batch envelope. Not a request payload (and so not a member of
# SUPPORTED_REQUEST_EVENTS); the call_tool dispatch special-cases it onto _dispatch_batch_to_engine.
EVENT_REQUEST_BATCH_TOOL_NAME = "EventRequestBatch"
EVENT_REQUEST_BATCH_DESCRIPTION = (
    "Send N requests in a single round trip and gather their responses.\n\n"
    "Each inner request is validated and dispatched as if it were its own MCP tool call, but\n"
    "they all travel as a single transport frame to the engine, so this collapses an N-call\n"
    "build phase down to one round trip. Use it whenever you already know the shape of what\n"
    "you want to build (e.g. several CreateNodeRequest + SetParameterValueRequest +\n"
    "CreateConnectionRequest calls in a row).\n\n"
    "Args:\n"
    "    requests: ordered list of inner calls. Each entry is\n"
    "        {request_type: <name of a supported tool>, request: <that tool's argument object>}.\n"
    "    timeout_ms: overall timeout for the whole batch in milliseconds. Defaults to\n"
    "        30000 ms per inner request, capped at 300000 ms.\n\n"
    "Returns:\n"
    "    list of trimmed responses in submission order. Each entry has the same shape as a\n"
    "    single tool call ({ok, details, ...payload fields}). Failures appear as\n"
    "    {ok: false, details: ...} in their slot rather than aborting the rest of the batch.\n"
)
# Timeout applied to a single (non-batch) tool call.
_SINGLE_REQUEST_TIMEOUT_MS = 30000
# Per-inner-request timeout used when the caller does not pass timeout_ms. Mirrors the timeout the
# single-request path applies so a batch of one behaves identically.
_BATCH_PER_REQUEST_TIMEOUT_MS = _SINGLE_REQUEST_TIMEOUT_MS
# Hard ceiling for an auto-computed batch timeout. Long enough to accommodate a large build phase
# without letting a runaway batch hold the connection open indefinitely.
_BATCH_MAX_AUTO_TIMEOUT_MS = 300000

GTN_MCP_SERVER_HOST = os.getenv("GTN_MCP_SERVER_HOST", "localhost")
# Port of the MCP server (where uvicorn binds). Stable by default so external MCP clients
# (Claude Desktop, Cursor, VS Code, ...) can hard-code the URL in their config files.
# Set to 0 to let the OS assign a free port; set to any other value to pin the port.
GTN_MCP_SERVER_PORT = int(os.getenv("GTN_MCP_SERVER_PORT", "8125"))
GTN_MCP_SERVER_LOG_LEVEL = os.getenv("GTN_MCP_SERVER_LOG_LEVEL", "ERROR").lower()

config_manager = ConfigManager()
secrets_manager = SecretsManager(config_manager)

mcp_server_logger = logging.getLogger("griptape_nodes_mcp_server")
mcp_server_logger.setLevel(logging.INFO)

# HTTP header naming the open workflow a client's tool calls act on, by workflow id.
WORKFLOW_ID_HEADER = "X-Griptape-Workflow-Id"

# The workflow each MCP session's calls act on when they send no header: the one the session's
# latest call opened, by MCP session id, least recently used first. A session keeps its workflow
# after it closes, so each call fails saying so until the session opens another, unless the session
# closed it itself. Sessions end without telling the server, so only the `_MAX_SESSION_WORKFLOWS`
# most recently used are kept. Read and written only on the engine loop.
_MAX_SESSION_WORKFLOWS = 1000
_session_workflow_ids: OrderedDict[str, str] = OrderedDict()


@dataclass(frozen=True)
class ToolCallSender:
    """What a tool call says about who sent it: the workflow its header names and its MCP session."""

    header_workflow_id: str | None = None
    session_id: str | None = None


def _summarize_result_details(result_details: object) -> str | list[dict] | None:
    """Collapse the engine's nested result_details payload into something terse.

    The engine emits `result_details` as a dict wrapping a list of ResultDetail entries,
    e.g. ``{"result_details": [{"level": 10, "message": "..."}, ...]}``. For the MCP
    surface we only really need the messages, joined on newlines. Anything we do not
    recognize is returned as-is so we never hide information we did not intend to hide.
    """
    if result_details is None:
        return None
    if isinstance(result_details, str):
        return result_details
    if isinstance(result_details, dict):
        inner = result_details.get("result_details")
        if isinstance(inner, list):
            messages = [entry.get("message", "") for entry in inner if isinstance(entry, dict)]
            joined = "\n".join(message for message in messages if message)
            if joined:
                return joined
            return inner
    return result_details  # type: ignore[return-value]


# Docs pages can run to a megabyte, which would fill an agent's context in one call. Over MCP a page
# comes back in parts this size unless the caller sets its own limit. The response says `truncated`
# and gives `total_chars`, and the caller reads on with `offset`.
MCP_DOC_PAGE_LIMIT_CHARS = 64_000


def _with_agent_limits(request: RequestPayload) -> RequestPayload:
    """Give a docs request that left `limit` unset a default one, so a long page arrives in parts."""
    if isinstance(request, (GetNodeDocumentationRequest, GetLibraryDocumentationPageRequest)) and request.limit is None:
        request.limit = MCP_DOC_PAGE_LIMIT_CHARS
    return request


def _trim_response(result: dict) -> dict:
    """Strip envelope noise from an engine response before we hand it back to the MCP client.

    The raw response wraps the real payload in engine/session/routing metadata and an echoed
    request. Agents only need to know whether the call succeeded and the payload fields the
    handler produced, so we surface a success discriminator, a terse `details` string, and the
    rest of the inner `result` object with its null-valued fields left out.
    """
    inner = dict(result.get("result") or {})
    result_type = result.get("result_type", "")
    details = _summarize_result_details(inner.pop("result_details", None))

    trimmed: dict = {"ok": result_type.endswith("Success")}
    if details is not None:
        trimmed["details"] = details
    trimmed.update(_drop_none_fields(inner, PayloadRegistry.get_type(result_type)))
    return trimmed


def _drop_none_fields(value: dict, payload_type: type | None) -> dict:
    """Leave out the payload's null fields, guided by the result dataclass's type hints.

    Optional fields left unset make up a large share of some responses (a node type description
    is about 40% nulls), and they cost the model tokens without telling it anything; a missing
    field reads as null. Values typed `DisplayValue` are the user's own data, where a null entry
    and a missing one differ (a client edits the value and sends it back whole), so their contents
    are never touched. When the result type is unknown, only the top-level nulls are dropped.
    Falsy values that are not None (False, 0, "", [], {}) are kept.
    """
    hints = _payload_type_hints(payload_type)
    if hints is None:
        return {key: item for key, item in value.items() if item is not None}
    return _drop_none_by_hints(value, hints)


def _drop_none_by_hints(value: dict, hints: dict[str, Any]) -> dict:
    """Drop the dataclass fields that are None, recursing into each field by its declared type."""
    kept: dict = {}
    for key, item in value.items():
        if item is None:
            continue
        if key not in hints:
            kept[key] = item
            continue
        kept[key] = _drop_none_by_type(item, hints[key])
    return kept


def _drop_none_by_type(value: Any, hint: Any) -> Any:  # noqa: PLR0911
    """Drop nulls from `value` as far as `hint` says it is schema data, not user data."""
    if hint is DisplayValue or hint is Any:
        return value
    args = [arg for arg in typing.get_args(hint) if arg is not type(None)]
    origin = typing.get_origin(hint)
    if origin in (types.UnionType, typing.Union):
        if any(_holds_display_value(arg) for arg in args):
            return value
        return _drop_none_by_type(value, _union_member_for(value, args))
    if isinstance(value, dict):
        hints = _payload_type_hints(hint if dataclasses.is_dataclass(hint) else None)
        if hints is not None:
            return _drop_none_by_hints(value, hints)
        if origin is dict and len(args) == 2:  # noqa: PLR2004
            return {key: _drop_none_by_type(item, args[1]) for key, item in value.items()}
        return _drop_none_untyped(value)
    if isinstance(value, list):
        item_hint = Any
        if origin is list and args:
            item_hint = args[0]
        elif origin is None:
            item_hint = dict
        return [_drop_none_by_type(item, item_hint) for item in value]
    return value


def _union_member_for(value: Any, members: list[Any]) -> Any:
    """The union member to read `value` as: its dataclass for a dict, its list type for a list."""
    if isinstance(value, dict):
        dataclass_members = [member for member in members if dataclasses.is_dataclass(member)]
        if len(dataclass_members) == 1:
            return dataclass_members[0]
        return dict
    if isinstance(value, list):
        for member in members:
            if member is list or typing.get_origin(member) is list:
                return member
    return Any


def _holds_display_value(hint: Any) -> bool:
    """Whether a value of this type can carry user data (`DisplayValue`) at any depth."""
    if hint is DisplayValue or hint is Any:
        return True
    return any(_holds_display_value(arg) for arg in typing.get_args(hint))


def _drop_none_untyped(value: Any) -> Any:
    """Drop None-valued keys at every depth of plain schema data (e.g. `ui_options`)."""
    if isinstance(value, dict):
        return {key: _drop_none_untyped(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [_drop_none_untyped(item) for item in value]
    return value


@functools.cache
def _payload_type_hints(payload_type: type | None) -> dict[str, Any] | None:
    """Field type hints of a result dataclass, or None when they can't be read."""
    if payload_type is None or not dataclasses.is_dataclass(payload_type):
        return None
    try:
        return typing.get_type_hints(payload_type)
    except NameError:
        # A few payloads annotate fields with names only imported under TYPE_CHECKING.
        return None


def _event_request_batch_input_schema(tool_names: list[str]) -> dict[str, Any]:
    """JSON schema for the synthetic EventRequestBatch tool.

    The `request` payload of each inner entry is left as a free-form object because JSON Schema
    cannot easily express "validate this against the dataclass selected by request_type"; the
    server-side handler validates each payload by instantiating the matching RequestPayload
    class, mirroring the single-request dispatch path.
    """
    return {
        "type": "object",
        "properties": {
            "requests": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {
                        "request_type": {
                            "type": "string",
                            "enum": tool_names,
                            "description": "Name of one of the supported single-request tools (e.g. CreateNodeRequest).",
                        },
                        "request": {
                            "type": "object",
                            "description": "Argument object that tool would accept individually.",
                        },
                    },
                    "required": ["request_type", "request"],
                },
            },
            "timeout_ms": {
                "type": "integer",
                "minimum": 1,
                "description": "Overall timeout for the batch in milliseconds.",
            },
        },
        "required": ["requests"],
    }


def _build_batch_requests(raw_requests: object, tools: dict[str, MCPTool]) -> list[RequestPayload]:
    """Validate the inner requests array and build the request for each entry.

    Mirrors the single-request dispatch: each inner request is validated by instantiating the
    matching RequestPayload class so missing required fields and unknown kwargs fail fast,
    before anything reaches the wire.
    """
    if not isinstance(raw_requests, list):
        msg = "Attempted to dispatch EventRequestBatch. Failed because 'requests' must be a list."
        raise TypeError(msg)
    if not raw_requests:
        msg = "Attempted to dispatch EventRequestBatch. Failed because 'requests' was empty."
        raise ValueError(msg)

    requests: list[RequestPayload] = []
    for index, entry in enumerate(raw_requests):
        if not isinstance(entry, dict):
            msg = f"Attempted to dispatch EventRequestBatch entry {index}. Failed because the entry was not an object."
            raise TypeError(msg)
        request_type = entry.get("request_type")
        if not isinstance(request_type, str) or request_type not in tools:
            msg = (
                f"Attempted to dispatch EventRequestBatch entry {index}. "
                f"Failed because request_type {request_type!r} is not a supported tool."
            )
            raise ValueError(msg)
        inner = entry.get("request", {})
        if not isinstance(inner, dict):
            msg = (
                f"Attempted to dispatch EventRequestBatch entry {index} ({request_type}). "
                f"Failed because 'request' must be an object."
            )
            raise TypeError(msg)

        payload_cls = tools[request_type].request_type
        try:
            payload_obj = _with_agent_limits(payload_cls(**inner))
        except TypeError as exc:
            msg = (
                f"Attempted to construct {request_type} for EventRequestBatch entry {index}. "
                f"Failed with arguments {inner!r} because of {exc}."
            )
            raise ValueError(msg) from exc

        requests.append(payload_obj)

    return requests


def _resolve_batch_timeout_ms(override: object, num_requests: int) -> int:
    """Return the timeout_ms to apply to a batch, validating any caller override.

    Without an override, scales the per-request timeout linearly with batch size and clamps to a
    ceiling so a malformed call cannot hold the connection open indefinitely.
    """
    if override is None:
        return min(_BATCH_PER_REQUEST_TIMEOUT_MS * num_requests, _BATCH_MAX_AUTO_TIMEOUT_MS)
    # bool is a subclass of int; reject explicitly so True does not get treated as 1ms.
    if not isinstance(override, int) or isinstance(override, bool):
        msg = (
            "Attempted to dispatch EventRequestBatch. "
            f"Failed because timeout_ms must be a positive integer, got {override!r}."
        )
        raise TypeError(msg)
    if override <= 0:
        msg = (
            "Attempted to dispatch EventRequestBatch. "
            f"Failed because timeout_ms must be a positive integer, got {override!r}."
        )
        raise ValueError(msg)
    return override


def _trim_batch_results(raw_results: list[Any]) -> list[dict[str, Any]]:
    """Trim each inner response, mapping exceptions returned by request_batch to ok=false slots."""
    trimmed: list[dict[str, Any]] = []
    for raw in raw_results:
        if isinstance(raw, BaseException):
            trimmed.append({"ok": False, "details": str(raw)})
        else:
            trimmed.append(_trim_response(raw))
    return trimmed


async def _handle_request_on_engine_loop(request_payload: RequestPayload, sender: ToolCallSender) -> dict[str, Any]:
    """Handle a request on the engine loop and serialize the result to the wire shape.

    Must be scheduled onto the engine's event loop (see _dispatch_to_engine). The request goes
    through the same in-memory entry point the engine's own inbound path uses: it dispatches to the
    assigned manager and broadcasts the result so connected clients (e.g. the editor) still observe
    the change. Its envelope names the workflow the sender names (see `_workflow_id_for_sender`). The
    returned ResultPayload is wrapped back into an EventResult purely to reuse its wire serializer,
    producing the same dict shape the WebSocket transport delivered, which _trim_response already
    knows how to collapse.
    """
    result_context = ResultContext(open_workflow_id=_workflow_id_for_sender(sender))
    result_payload = await GriptapeNodes.get_instance().ahandle_request(request_payload, result_context=result_context)
    _remember_session_workflow(sender, result_payload)
    _forget_session_workflow_the_session_closed(sender, request_payload, result_payload)
    if result_payload.succeeded():
        result_event: EventResultSuccess | EventResultFailure = EventResultSuccess(
            request=request_payload, result=result_payload
        )
    else:
        result_event = EventResultFailure(request=request_payload, result=result_payload)
    return json.loads(converters.client.dumps_result(result_event).text)


def _workflow_id_for_sender(sender: ToolCallSender) -> str | None:
    """The workflow a tool call acts on: its header's, else its session's, else none."""
    if sender.header_workflow_id is not None:
        return sender.header_workflow_id
    if sender.session_id is None:
        return None
    workflow_id = _session_workflow_ids.get(sender.session_id)
    if workflow_id is None:
        return None
    _session_workflow_ids.move_to_end(sender.session_id)
    return workflow_id


def _remember_session_workflow(sender: ToolCallSender, result: ResultPayload) -> None:
    """Make the workflow open after a headerless call (`ReportsOpenWorkflow`) its session's workflow.

    Forgets the least recently used sessions beyond `_MAX_SESSION_WORKFLOWS`.
    """
    if sender.session_id is None or sender.header_workflow_id is not None:
        return
    if not result.succeeded() or not isinstance(result, ReportsOpenWorkflow) or result.open_workflow is None:
        return
    _session_workflow_ids[sender.session_id] = result.open_workflow.workflow_id
    _session_workflow_ids.move_to_end(sender.session_id)
    while len(_session_workflow_ids) > _MAX_SESSION_WORKFLOWS:
        _session_workflow_ids.popitem(last=False)


def _forget_session_workflow_the_session_closed(
    sender: ToolCallSender, request: RequestPayload, result: ResultPayload
) -> None:
    """Forget a session's workflow once the session's own close or clear-all has closed it.

    Applies whether the call sent a header or not. A workflow some other client closed stays the
    session's, so its calls keep failing until it opens another.
    """
    if sender.session_id is None:
        return
    if not isinstance(request, (CloseWorkflowRequest, ClearAllObjectStateRequest)) or not result.succeeded():
        return
    workflow_id = _session_workflow_ids.get(sender.session_id)
    if workflow_id is None:
        return
    if isinstance(request, CloseWorkflowRequest) and request.workflow_id != workflow_id:
        return
    if GriptapeNodes.get_instance().open_workflows.is_open(workflow_id):
        return
    del _session_workflow_ids[sender.session_id]


async def _dispatch_to_engine(
    request_payload: RequestPayload, sender: ToolCallSender, timeout_ms: int | None = None
) -> dict[str, Any]:
    """Dispatch a request from the MCP server's loop onto the engine loop and await the result.

    The MCP server runs uvicorn on its own event loop in a daemon thread, so `call_tool` is not
    on the engine's loop and cannot simply `await ahandle_request` (that would run the handler
    on uvicorn's loop, concurrent with the engine instead of serialized onto it). run_coroutine_
    threadsafe schedules the work on the engine loop; wrap_future binds the cross-thread future
    back to the MCP server's loop so it can be awaited and timed out here without blocking.

    The wrapped future is wrapped again in ``asyncio.shield`` so that a client-side timeout
    (the ``wait_for`` below) or a sibling cancellation in a batch ``gather`` cancels only this
    coroutine's wait, never the engine-side operation already running on the engine loop. A
    bare ``wait_for(response_future)`` would, on timeout, cancel ``response_future`` and thereby
    cancel the engine coroutine mid-flight; for a multi-node resolve that strands the node it
    was executing in ``RESOLVING`` forever while the orphaned execution task keeps running
    (griptape-nodes-engine#4883). The pre-in-process WebSocket transport let the engine run a
    request to completion even after the client stopped waiting, and shielding preserves that
    contract: the caller still sees a ``TimeoutError`` and can poll for state afterwards.
    """
    engine_loop = GriptapeNodes.EventManager().event_loop
    if engine_loop is None:
        msg = (
            "Attempted to dispatch an MCP request to the engine. "
            "Failed because the engine event loop is not running yet."
        )
        raise RuntimeError(msg)
    response_future = asyncio.wrap_future(
        asyncio.run_coroutine_threadsafe(_handle_request_on_engine_loop(request_payload, sender), engine_loop)
    )
    if timeout_ms:
        return await asyncio.wait_for(asyncio.shield(response_future), timeout=timeout_ms / 1000)
    return await asyncio.shield(response_future)


async def list_tools(ctx: ServerRequestContext[Any], _params: PaginatedRequestParams | None) -> ListToolsResult:
    """Advertise one tool per request the endpoint serves, plus the synthetic batch envelope.

    A failure to work out the endpoint's tools is raised as an MCPError, so the client sees its
    message rather than a generic internal error.
    """
    try:
        tools = await _tools_for_request(ctx)
    except ValueError as exc:
        raise MCPError(INVALID_REQUEST, str(exc)) from exc
    single_tools = [_tool_definition(tool) for tool in tools.values()]
    batch_tool = Tool(
        name=EVENT_REQUEST_BATCH_TOOL_NAME,
        description=EVENT_REQUEST_BATCH_DESCRIPTION,
        input_schema=_event_request_batch_input_schema(sorted(tools)),
    )
    return ListToolsResult(tools=[*single_tools, batch_tool])


async def call_tool(ctx: ServerRequestContext[Any], params: CallToolRequestParams) -> CallToolResult:
    """Validate a tool call, dispatch it onto the engine loop, and return the trimmed response.

    Argument validation, unsupported tool names, and dispatch timeouts all raise, and every raise
    is reported as a tool-level error result rather than a JSON-RPC protocol error. Clients can
    read the message and retry with corrected arguments, which a protocol error does not allow.
    """
    try:
        tools = await _tools_for_request(ctx)
        payload = await _call_tool_payload(params.name, params.arguments or {}, tools, _tool_call_sender(ctx))
    except TimeoutError:
        return CallToolResult(content=[TextContent(text=_timeout_error_text(params.name))], is_error=True)
    except Exception as exc:
        # `str(exc)` is empty for some exception types; an error result must always say something.
        text = str(exc) or f"{type(exc).__name__} while handling {params.name}."
        return CallToolResult(content=[TextContent(text=text)], is_error=True)
    return CallToolResult(content=[TextContent(text=payload)])


def _timeout_error_text(tool_name: str) -> str:
    """The message a dispatch timeout reports, including the shielding contract.

    `asyncio.TimeoutError` stringifies to an empty string, which clients render as a generic
    "returned an error" with nothing to act on. The engine-side work is deliberately shielded
    from client timeouts (see `_dispatch_to_engine`), so a timed-out request may still complete
    after this message is sent; a client that verifies-then-retries can otherwise double-apply
    the work (griptape-ai/griptape-nodes-engine#6543).
    """
    return (
        f"Attempted to dispatch {tool_name}. Failed because the engine did not answer within the "
        "timeout. The engine may still complete this work: verify the flow's state again before "
        "retrying, and expect results to land late."
    )


def _tool_call_sender(ctx: ServerRequestContext[Any]) -> ToolCallSender:
    """Read the workflow header and MCP session id off the HTTP request that carried a tool call."""
    if not isinstance(ctx.request, Request):
        return ToolCallSender()
    return ToolCallSender(
        header_workflow_id=ctx.request.headers.get(WORKFLOW_ID_HEADER) or None,
        session_id=ctx.request.headers.get(MCP_SESSION_ID_HEADER) or None,
    )


async def _call_tool_payload(
    name: str, arguments: dict[str, Any], tools: dict[str, MCPTool], sender: ToolCallSender
) -> str:
    """Dispatch one tool call and return its JSON text payload."""
    if name == EVENT_REQUEST_BATCH_TOOL_NAME:
        requests = _build_batch_requests(arguments.get("requests"), tools)
        timeout_ms = _resolve_batch_timeout_ms(arguments.get("timeout_ms"), len(requests))
        raw_results = await _dispatch_batch_to_engine(requests, sender, timeout_ms)
        mcp_server_logger.debug("Got %d batch results", len(raw_results))
        return json.dumps(_trim_batch_results(raw_results))

    if name not in tools:
        msg = f"Unsupported tool: {name}"
        raise ValueError(msg)

    request_payload = _with_agent_limits(tools[name].request_type(**arguments))
    # Each tool call is an action of its own, so what an agent changes can be undone.
    request_payload.undo_group = request_payload.undo_group or uuid.uuid4().hex
    result = await _dispatch_to_engine(request_payload, sender, timeout_ms=_SINGLE_REQUEST_TIMEOUT_MS)
    mcp_server_logger.debug("Got result: %s", result)
    return json.dumps(_trim_response(result))


async def _dispatch_batch_to_engine(
    requests: list[RequestPayload], sender: ToolCallSender, timeout_ms: int
) -> list[Any]:
    """Dispatch a batch of requests concurrently onto the engine loop.

    Mirrors the single-request path, but gathers the per-request futures. Every inner request acts
    on the workflow the batch call names. Failures are returned in their slot (return_exceptions
    semantics) so one bad inner request does not abort the rest; _trim_batch_results maps those
    exceptions to ok=false responses.
    """
    # A batch is one action, so it undoes as one step.
    undo_group = uuid.uuid4().hex
    for request in requests:
        request.undo_group = request.undo_group or undo_group
    coros = [_dispatch_to_engine(request, sender) for request in requests]
    gather = asyncio.gather(*coros, return_exceptions=True)
    return await asyncio.wait_for(gather, timeout=timeout_ms / 1000)


async def _tools_for_request(ctx: ServerRequestContext[Any]) -> dict[str, MCPTool]:
    """Return the tools, keyed by name, that the endpoint the request arrived on serves."""
    selection = _tool_selection_for_request(ctx.request)
    if not selection.library_slugs:
        return dict(ENGINE_TOOLS)

    tools_by_slug = await _run_on_engine_loop(lambda: _collect_library_tools(selection.library_slugs))
    missing = [slug for slug in selection.library_slugs if slug not in tools_by_slug]
    if missing:
        names = ", ".join(f"'{slug}'" for slug in missing)
        msg = (
            f"Attempted to list the MCP tools of library {names}. Failed because no loaded library "
            f"with that name exposes MCP tools. Check the library is loaded and the address uses its "
            f"name in lowercase, with underscores for spaces."
        )
        raise ValueError(msg)

    library_tools: dict[str, MCPTool] = {}
    for slug in selection.library_slugs:
        for tool in tools_by_slug[slug]:
            name = tool.request_type.__name__
            if name in library_tools:
                mcp_server_logger.warning(
                    "Library MCP tool '%s' from '%s' has the same name as one from an earlier library; "
                    "serving the earlier one.",
                    name,
                    slug,
                )
                continue
            library_tools[name] = tool
    if not selection.include_engine_tools:
        return library_tools

    for name in library_tools.keys() & ENGINE_TOOLS.keys():
        mcp_server_logger.warning(
            "Library MCP tool '%s' has the same name as an engine tool; serving the engine's.", name
        )
    return {**library_tools, **ENGINE_TOOLS}


def _tool_selection_for_request(request: object) -> _ToolSelection:
    """Read which tools to serve from the request's path and query.

    Anything other than an HTTP request (such as a test calling a handler directly) gets the
    engine tools.
    """
    if not isinstance(request, Request):
        return _ToolSelection(include_engine_tools=True, library_slugs=())

    # The path relative to the /mcp mount, so "/mcp/libraries/acme/" reads as ["libraries", "acme"].
    route_path = request.scope["path"].removeprefix(request.scope.get("root_path", ""))
    segments = [segment for segment in route_path.split("/") if segment]
    library_path_length = 2
    if len(segments) == library_path_length and segments[0] == LIBRARIES_PATH_SEGMENT:
        return _ToolSelection(include_engine_tools=False, library_slugs=(segments[1],))

    requested = request.query_params.get(LIBRARIES_QUERY_PARAM, "")
    stripped = (slug.strip() for slug in requested.split(","))
    slugs = tuple(dict.fromkeys(slug for slug in stripped if slug))
    return _ToolSelection(include_engine_tools=True, library_slugs=slugs)


def list_library_mcp_tools() -> list[LibraryMCPTools]:
    """Return the loaded libraries that expose MCP tools, with their tools.

    Must run on the engine loop: libraries load and unload there, and reading the registry from
    another thread can catch it mid-change.
    """
    libraries: list[LibraryMCPTools] = []
    for library_name in LibraryRegistry.list_libraries():
        tools = LibraryRegistry.get_library(library_name).get_mcp_tools()
        if tools:
            libraries.append(
                LibraryMCPTools(library_name=library_name, slug=library_config_slug(library_name), tools=tools)
            )
    return libraries


def _collect_library_tools(slugs: tuple[str, ...]) -> dict[str, list[MCPTool]]:
    """Return the MCP tools of the loaded libraries whose slugs are given, keyed by slug.

    Slugs whose libraries expose no tools are left out. Must run on the engine loop.
    """
    tools_by_slug: dict[str, list[MCPTool]] = {}
    for library in list_library_mcp_tools():
        if library.slug in slugs:
            tools_by_slug.setdefault(library.slug, []).extend(library.tools)
    return tools_by_slug


def _tool_definition(tool: MCPTool) -> Tool:
    """Describe a request type as an MCP tool."""
    request_type = tool.request_type
    annotations = None
    if tool.read_only:
        annotations = ToolAnnotations(read_only_hint=True)
    return Tool(
        name=request_type.__name__,
        description=request_type.__doc__,
        input_schema=tool.input_schema(),
        annotations=annotations,
    )


async def _run_on_engine_loop[T](func: Callable[[], T]) -> T:
    """Run a synchronous function on the engine loop and await its result from the server's loop."""
    engine_loop = GriptapeNodes.EventManager().event_loop
    if engine_loop is None:
        msg = "Attempted to read engine state for the MCP server. Failed because the engine is not running yet."
        raise RuntimeError(msg)

    async def run() -> T:
        return func()

    return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(run(), engine_loop))


def start_mcp_server(sock: socket.socket) -> None:
    """Synchronous version of main entry point for the Griptape Nodes MCP server.

    The socket should already be bound to the desired address and port before calling
    this function. Using a pre-bound socket avoids race conditions when discovering
    the actual port assigned by the OS.
    """
    bound_host, bound_port = sock.getsockname()[:2]
    mcp_server_logger.info("MCP server listening at http://%s:%d/mcp/", bound_host, bound_port)

    app = Server("mcp-gtn", on_list_tools=list_tools, on_call_tool=call_tool)

    # Create the session manager with our app and event store
    session_manager = StreamableHTTPSessionManager(
        app=app,
    )

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        """Run the StreamableHTTP session manager for the lifetime of the FastAPI app.

        Requests are dispatched straight into the engine's event loop (see _dispatch_to_engine),
        so there is no transport client to set up or tear down here.
        """
        async with session_manager.run():
            mcp_server_logger.debug("GTN MCP server started with StreamableHTTP session manager!")
            try:
                yield
            finally:
                mcp_server_logger.debug("GTN MCP server shutting down...")

    mcp_server_app = FastAPI(lifespan=lifespan)

    # ASGI handler for streamable HTTP connections
    async def handle_streamable_http(scope: Scope, receive: Receive, send: Send) -> None:
        await session_manager.handle_request(scope, receive, send)

    mcp_server_app.mount("/mcp", app=handle_streamable_http)

    try:
        config = uvicorn.Config(mcp_server_app, log_config=None, log_level=GTN_MCP_SERVER_LOG_LEVEL)
        server = uvicorn.Server(config)
        asyncio.run(server.serve(sockets=[sock]))
    except Exception as e:
        mcp_server_logger.error("MCP server failed: %s", e)
        raise
