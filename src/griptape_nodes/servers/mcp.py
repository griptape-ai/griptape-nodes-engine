import asyncio
import contextlib
import hmac
import ipaddress
import json
import logging
import os
import socket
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
from mcp.server.transport_security import TransportSecuritySettings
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
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import Response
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
    GetCanvasLayoutRequest,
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
    AddNodesToNodeGroupRequest,
    CreateNodeRequest,
    DeleteNodeRequest,
    GetAllNodeInfoRequest,
    GetNodeMetadataRequest,
    GetNodeResolutionStateRequest,
    ListParametersOnNodeRequest,
    RemoveNodeFromNodeGroupRequest,
    ResetNodeToDefaultsRequest,
    SetLockNodeStateRequest,
    SetNodeMetadataRequest,
)
from griptape_nodes.retained_mode.events.object_events import (
    ClearAllObjectStateRequest,
    FrameNodesRequest,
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
from griptape_nodes.retained_mode.managers.mcp_tool_policy import (
    ENGINE_MCP_SERVER,
    MCPServerIdentity,
    invoke_mcp_tool_checkpoint,
    library_mcp_server,
    mcp_tool_id,
)
from griptape_nodes.retained_mode.managers.secrets_manager import SecretsManager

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
    "GetCanvasLayoutRequest": GetCanvasLayoutRequest,
    "GetNodeResolutionStateRequest": GetNodeResolutionStateRequest,
    "GetNodeMetadataRequest": GetNodeMetadataRequest,
    "SetNodeMetadataRequest": SetNodeMetadataRequest,
    "ResetNodeToDefaultsRequest": ResetNodeToDefaultsRequest,
    "SetLockNodeStateRequest": SetLockNodeStateRequest,
    # Groups: the engine sizes the group around its nodes and keeps their positions relative to it
    "AddNodesToNodeGroupRequest": AddNodesToNodeGroupRequest,
    "RemoveNodeFromNodeGroupRequest": RemoveNodeFromNodeGroupRequest,
    # Objects
    "RenameObjectRequest": RenameObjectRequest,
    "ClearAllObjectStateRequest": ClearAllObjectStateRequest,
    # Selection: what the user has selected on the canvas, and selecting nodes for them
    "GetSelectionRequest": GetSelectionRequest,
    "SetSelectionRequest": SetSelectionRequest,
    # Bring nodes into view in the editor, fit or center
    "FrameNodesRequest": FrameNodesRequest,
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
# Engine tools that only read state. License policy and MCP clients both trust this list, so a
# request belongs here only if handling it never changes a workflow or saved files.
READ_ONLY_ENGINE_REQUESTS: frozenset[str] = frozenset(
    {
        "ListAllWorkflowsRequest",
        "GetWorkflowContextRequest",
        "ListOpenWorkflowsRequest",
        "ListRegisteredLibrariesRequest",
        "ListNodeTypesInLibraryRequest",
        "ListCategoriesInLibraryRequest",
        "ListLibraryDocumentationRequest",
        "GetLibraryDocumentationPageRequest",
        "GetConfigValueRequest",
        "GetWorkspaceRequest",
        "ListFlowsInCurrentContextRequest",
        "ListNodesInFlowRequest",
        "GetFlowSummaryRequest",
        "GetCanvasLayoutRequest",
        "GetNodeResolutionStateRequest",
        "GetNodeMetadataRequest",
        "ListConnectionsForNodeRequest",
        "ListParametersOnNodeRequest",
        "GetParameterValueRequest",
        "GetParameterDetailsRequest",
        "GetConnectionsForParameterRequest",
        "GetAllNodeInfoRequest",
        "GetLibrarySourceInfoRequest",
        "GetEngineSourceInfoRequest",
    }
)
ENGINE_TOOLS: dict[str, MCPTool] = {
    name: MCPTool(request_type, read_only=name in READ_ONLY_ENGINE_REQUESTS)
    for name, request_type in SUPPORTED_REQUEST_EVENTS.items()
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
class ServedTool:
    """A tool an endpoint serves, with the server license policy sees it under."""

    tool: MCPTool
    server: MCPServerIdentity


@dataclass(frozen=True)
class ToolCall:
    """One tool call as the agent sent it, built into its request only once policy permits it.

    Building runs the request class's own code, so a call the policy refuses is never built.
    """

    served: ServedTool
    arguments: dict[str, Any]
    undo_group: str

    def build(self) -> RequestPayload:
        """Build the request this call names, with the agent's limits and its undo group."""
        request_type = self.served.tool.request_type
        try:
            request = _with_agent_limits(request_type(**self.arguments))
        except TypeError as exc:
            msg = (
                f"Attempted to construct {request_type.__name__}. "
                f"Failed with arguments {self.arguments!r} because of {exc}."
            )
            raise ValueError(msg) from exc
        request.undo_group = request.undo_group or self.undo_group
        return request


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
# Secret holding the bearer token every MCP request must carry (`Authorization: Bearer <token>`),
# set as an environment variable or saved from the editor's settings.
GTN_ENGINE_ACCESS_TOKEN_SECRET = "GTN_ENGINE_ACCESS_TOKEN"  # noqa: S105
# "false" accepts requests without the token, for clients that cannot send headers.
GTN_REQUIRE_ENGINE_ACCESS_TOKEN = os.getenv("GTN_REQUIRE_ENGINE_ACCESS_TOKEN", "true").lower() != "false"

config_manager = ConfigManager()
secrets_manager = SecretsManager(config_manager)

mcp_server_logger = logging.getLogger("griptape_nodes_mcp_server")
# The engine's main logger, which the editor shows; the MCP server's own logger defaults to ERROR.
engine_logger = logging.getLogger("griptape_nodes")

_CONNECT_GUIDE_URL = "https://docs.griptapenodes.com/en/stable/guides/mcp/external_clients/#token"
_TOKEN_REFUSED_TEXT = (
    "Attempted to connect to the Griptape Nodes MCP server. Failed because the request had no valid "
    "token. Griptape Nodes only accepts connections from apps you've set up, so nothing else on your "
    "computer can control it. To connect, open Settings > MCP Servers > Connect Other Apps in "
    f"Griptape Nodes and click Copy Config for your app. Guide: {_CONNECT_GUIDE_URL}"
)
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
    rest of the inner `result` object.
    """
    inner = dict(result.get("result") or {})
    result_type = result.get("result_type", "")
    details = _summarize_result_details(inner.pop("result_details", None))

    trimmed: dict = {"ok": result_type.endswith("Success")}
    if details is not None:
        trimmed["details"] = details
    trimmed.update(inner)
    return trimmed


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


def _build_batch_calls(raw_requests: object, tools: dict[str, ServedTool], undo_group: str) -> list[ToolCall]:
    """Validate the inner requests array and read each entry as a call, all in one undo group.

    The shape of the array and of each entry is checked here, so a malformed batch fails before
    anything runs. Each request is built only when it is handled (see `ToolCall`), so an entry
    with arguments its request rejects fails in its own slot.
    """
    if not isinstance(raw_requests, list):
        msg = "Attempted to dispatch EventRequestBatch. Failed because 'requests' must be a list."
        raise TypeError(msg)
    if not raw_requests:
        msg = "Attempted to dispatch EventRequestBatch. Failed because 'requests' was empty."
        raise ValueError(msg)

    calls: list[ToolCall] = []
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

        calls.append(ToolCall(served=tools[request_type], arguments=inner, undo_group=undo_group))

    return calls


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


async def _handle_request_on_engine_loop(call: ToolCall, sender: ToolCallSender) -> dict[str, Any]:
    """Handle a tool call on the engine loop and serialize the result to the wire shape.

    The license policy is asked first whether the call's tool may run; a denied call raises
    PermissionError and its request is never built or handled.

    Must be scheduled onto the engine's event loop (see _dispatch_to_engine). The request goes
    through the same in-memory entry point the engine's own inbound path uses: it dispatches to the
    assigned manager and broadcasts the result so connected clients (e.g. the editor) still observe
    the change. Its envelope names the workflow the sender names (see `_workflow_id_for_sender`). The
    returned ResultPayload is wrapped back into an EventResult purely to reuse its wire serializer,
    producing the same dict shape the WebSocket transport delivered, which _trim_response already
    knows how to collapse.
    """
    _raise_if_policy_denies(call.served)
    request_payload = call.build()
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


def _raise_if_policy_denies(served: ServedTool) -> None:
    """Raise PermissionError when the license policy does not permit calling `served`."""
    tool_name = served.tool.request_type.__name__
    checkpoint = invoke_mcp_tool_checkpoint(served.server, tool_name, read_only=served.tool.read_only)
    denial = GriptapeNodes.EventManager().evaluate_authorization_checkpoint(checkpoint)
    if denial is None:
        return
    msg = f"Attempted to run the MCP tool '{mcp_tool_id(served.server, tool_name)}'. Failed because {denial.reason()}"
    raise PermissionError(msg)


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


async def _dispatch_to_engine(call: ToolCall, sender: ToolCallSender, timeout_ms: int | None = None) -> dict[str, Any]:
    """Dispatch a tool call from the MCP server's loop onto the engine loop and await the result.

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
        asyncio.run_coroutine_threadsafe(_handle_request_on_engine_loop(call, sender), engine_loop)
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
    single_tools = [_tool_definition(served.tool) for served in tools.values()]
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
    name: str, arguments: dict[str, Any], tools: dict[str, ServedTool], sender: ToolCallSender
) -> str:
    """Dispatch one tool call and return its JSON text payload."""
    if name == EVENT_REQUEST_BATCH_TOOL_NAME:
        # A batch is one action, so it undoes as one step.
        calls = _build_batch_calls(arguments.get("requests"), tools, uuid.uuid4().hex)
        timeout_ms = _resolve_batch_timeout_ms(arguments.get("timeout_ms"), len(calls))
        raw_results = await _dispatch_batch_to_engine(calls, sender, timeout_ms)
        mcp_server_logger.debug("Got %d batch results", len(raw_results))
        return json.dumps(_trim_batch_results(raw_results))

    if name not in tools:
        msg = f"Unsupported tool: {name}"
        raise ValueError(msg)

    # Each tool call is an action of its own, so what an agent changes can be undone.
    call = ToolCall(served=tools[name], arguments=arguments, undo_group=uuid.uuid4().hex)
    result = await _dispatch_to_engine(call, sender, timeout_ms=_SINGLE_REQUEST_TIMEOUT_MS)
    mcp_server_logger.debug("Got result: %s", result)
    return json.dumps(_trim_response(result))


async def _dispatch_batch_to_engine(calls: list[ToolCall], sender: ToolCallSender, timeout_ms: int) -> list[Any]:
    """Dispatch a batch of requests concurrently onto the engine loop.

    Mirrors the single-request path, but gathers the per-request futures. Every inner request acts
    on the workflow the batch call names. Failures are returned in their slot (return_exceptions
    semantics) so one bad inner request does not abort the rest; _trim_batch_results maps those
    exceptions to ok=false responses.
    """
    coros = [_dispatch_to_engine(call, sender) for call in calls]
    gather = asyncio.gather(*coros, return_exceptions=True)
    return await asyncio.wait_for(gather, timeout=timeout_ms / 1000)


async def _tools_for_request(ctx: ServerRequestContext[Any]) -> dict[str, ServedTool]:
    """Return the tools, keyed by name, that the endpoint the request arrived on serves."""
    selection = _tool_selection_for_request(ctx.request)
    if not selection.library_slugs:
        return _engine_served_tools()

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

    library_tools: dict[str, ServedTool] = {}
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
            library_tools[name] = ServedTool(tool=tool, server=library_mcp_server(slug))
    if not selection.include_engine_tools:
        return library_tools

    for name in library_tools.keys() & ENGINE_TOOLS.keys():
        mcp_server_logger.warning(
            "Library MCP tool '%s' has the same name as an engine tool; serving the engine's.", name
        )
    return {**library_tools, **_engine_served_tools()}


def _engine_served_tools() -> dict[str, ServedTool]:
    return {name: ServedTool(tool=tool, server=ENGINE_MCP_SERVER) for name, tool in ENGINE_TOOLS.items()}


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


def build_mcp_server_app(bound_host: str, bound_port: int, *, token: Callable[[], str], require_token: bool) -> FastAPI:
    """Build the ASGI app serving the engine's MCP endpoints for a socket bound to `bound_host`:`bound_port`.

    `token` is read on every request, so a token changed in the editor's settings applies at once.
    """
    app = Server("mcp-gtn", on_list_tools=list_tools, on_call_tool=call_tool)

    # Create the session manager with our app and event store
    session_manager = StreamableHTTPSessionManager(
        app=app,
        security_settings=_transport_security(bound_host, bound_port),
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

    # Many MCP clients show only "401" and drop the body, so the first refusal is also logged
    # where the artist sees it. Once per server: an unconfigured client retries constantly.
    refusal_logged = False

    # ASGI handler for streamable HTTP connections
    async def handle_streamable_http(scope: Scope, receive: Receive, send: Send) -> None:
        nonlocal refusal_logged
        if require_token and not _carries_token(scope, token()):
            if not refusal_logged:
                refusal_logged = True
                engine_logger.warning(
                    "Refused a connection to the MCP server from an app that didn't send a valid token. "
                    "Griptape Nodes only accepts connections from apps you've set up. To connect an app, "
                    "open Settings > MCP Servers > Connect Other Apps and copy its config."
                )
            response = Response(_TOKEN_REFUSED_TEXT, status_code=401, headers={"WWW-Authenticate": "Bearer"})
            await response(scope, receive, send)
            return
        await session_manager.handle_request(scope, receive, send)

    mcp_server_app.mount("/mcp", app=handle_streamable_http)
    return mcp_server_app


def _transport_security(bound_host: str, bound_port: int) -> TransportSecuritySettings | None:
    """Host and Origin checks against DNS rebinding, for a server bound to loopback.

    A server bound to another interface is reached under names the engine cannot know,
    so it relies on the token alone. None turns the SDK's checks off.
    """
    if not ipaddress.ip_address(bound_host).is_loopback:
        return None
    # Any port, so a client behind a port forward is served: a rebinding page sends its own host
    # name, never localhost. Browsers send Origin, so it stays tied to the bound port.
    hosts = [f"localhost:{bound_port}", f"127.0.0.1:{bound_port}"]
    return TransportSecuritySettings(
        allowed_hosts=["localhost:*", "127.0.0.1:*"], allowed_origins=[f"http://{host}" for host in hosts]
    )


def _carries_token(scope: Scope, token: str) -> bool:
    """Whether the request authorizes with `token`. The scheme is case-insensitive (RFC 7235)."""
    scheme, _, credentials = Headers(scope=scope).get("authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(credentials.strip().encode(), token.encode())


def start_mcp_server(sock: socket.socket, *, token: Callable[[], str]) -> None:
    """Synchronous version of main entry point for the Griptape Nodes MCP server.

    The socket should already be bound to the desired address and port before calling
    this function. Using a pre-bound socket avoids race conditions when discovering
    the actual port assigned by the OS. `token` returns the token requests must carry.
    """
    bound_host, bound_port = sock.getsockname()[:2]
    mcp_server_logger.info("MCP server listening at http://%s:%d/mcp/", bound_host, bound_port)

    mcp_server_app = build_mcp_server_app(
        bound_host, bound_port, token=token, require_token=GTN_REQUIRE_ENGINE_ACCESS_TOKEN
    )

    try:
        config = uvicorn.Config(mcp_server_app, log_config=None, log_level=GTN_MCP_SERVER_LOG_LEVEL)
        server = uvicorn.Server(config)
        asyncio.run(server.serve(sockets=[sock]))
    except Exception as e:
        mcp_server_logger.error("MCP server failed: %s", e)
        raise
