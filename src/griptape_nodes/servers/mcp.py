import asyncio
import dataclasses
import functools
import json
import logging
import os
import threading
import types
import typing
import uuid
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, fields
from typing import Any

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
from pydantic import BaseModel
from starlette.requests import Request
from starlette.types import Receive, Scope, Send

from griptape_nodes.node_library.advanced_node_library import MCPTool
from griptape_nodes.node_library.library_registry import LibraryRegistry
from griptape_nodes.retained_mode.beta_features import library_config_slug
from griptape_nodes.retained_mode.events import converters
from griptape_nodes.retained_mode.events.app_events import (
    ListUITargetsRequest,
    ReportsOpenWorkflow,
    ShowUITargetRequest,
)
from griptape_nodes.retained_mode.events.base_events import (
    EventRequest,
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
    CloseWorkflowResultFailure,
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
    ClearAllObjectStateResultFailure,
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
from griptape_nodes.retained_mode.events.payload_registry import PayloadRegistry
from griptape_nodes.retained_mode.events.undo_events import RedoRequest, UndoRequest
from griptape_nodes.retained_mode.events.validation_events import ValidateFlowDependenciesRequest
from griptape_nodes.retained_mode.events.workflow_events import (
    ListAllWorkflowsRequest,
    RunWorkflowWithCurrentStateRequest,
    SaveWorkflowRequest,
)
from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes
from griptape_nodes.retained_mode.managers.event_manager import ResultContext
from griptape_nodes.retained_mode.managers.mcp_tool_policy import (
    ENGINE_MCP_SERVER,
    MCPServerIdentity,
    invoke_mcp_tool_checkpoint,
    library_mcp_server,
    mcp_tool_id,
)
from griptape_nodes.retained_mode.runtime.conversation_workflows import conversation_key, session_key
from griptape_nodes.serialization.values import DisplayValue
from griptape_nodes.worker.wire import WireFormatError, event_request_envelope, read_event_request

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
    # Bring nodes into view in the editor, fit or center
    "FrameNodesRequest": FrameNodesRequest,
    # Open a part of the editor and point at it, to show the user where something is, and list what can be shown
    "ShowUITargetRequest": ShowUITargetRequest,
    "ListUITargetsRequest": ListUITargetsRequest,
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
        "ListUITargetsRequest",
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
        """Build the request this call names, structured the way a request arriving over the wire is.

        This gives nested-dataclass and union fields their real types instead of leaving them the
        plain dicts the MCP tool's generated schema produced, so `_admit_through_request_gates` can
        write the request to the wire format without a special case for them.
        """
        request_type = self.served.tool.request_type
        try:
            request = converters.engine.structure(self.arguments, request_type)
        except Exception as exc:  # Structuring raises whatever the arguments provoke; any of it means they don't fit.
            msg = (
                f"Attempted to construct {request_type.__name__}. "
                f"Failed with arguments {self.arguments!r} because of {exc}."
            )
            raise ValueError(msg) from exc
        unknown_keys = self.arguments.keys() - {field.name for field in fields(request_type) if field.init}
        if unknown_keys:
            msg = (
                f"Attempted to construct {request_type.__name__}. Failed with arguments "
                f"{self.arguments!r} because of an unexpected keyword argument {min(unknown_keys)!r}."
            )
            raise ValueError(msg)
        request = _with_agent_limits(request)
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

# Where the app serves the engine's MCP endpoints. Fixed, so external MCP clients (Claude Desktop,
# Cursor, VS Code, ...) can hard-code the URL in their config files.
GTN_MCP_SERVER_HOST = os.getenv("GTN_MCP_SERVER_HOST", "localhost")
GTN_MCP_SERVER_PORT = int(os.getenv("GTN_MCP_SERVER_PORT", "8125"))
# Secret holding the engine access token every MCP request carries (`Authorization: Bearer <token>`),
# set as an environment variable or saved from the editor's settings. The app checks it.
GTN_ENGINE_ACCESS_TOKEN_SECRET = "GTN_ENGINE_ACCESS_TOKEN"  # noqa: S105


def require_engine_access_token() -> bool:
    """Whether a client must send the engine access token. "false" accepts requests without one.

    Read on every call, not once at import: `SecretsManager` copies the engine's `.env` file into
    `os.environ` after this module imports, so a module-level constant would miss a value set there.
    """
    return os.getenv("GTN_REQUIRE_ENGINE_ACCESS_TOKEN", "true").lower() != "false"


# Every MCP endpoint is under this path.
MCP_MOUNT_PATH = "/mcp"

mcp_server_logger = logging.getLogger("griptape_nodes_mcp_server")
mcp_server_logger.setLevel(logging.INFO)

# HTTP header naming the open workflow a client's tool calls act on, by workflow id. With
# `CONVERSATION_ID_HEADER` also sent, it names the workflow the conversation starts in instead.
WORKFLOW_ID_HEADER = "X-Griptape-Workflow-Id"

# HTTP header grouping the tool calls of one conversation, such as one chat with the agent, across
# every MCP session it uses (the engine's tools and each library's are separate sessions). A workflow
# the conversation opens becomes the one its later calls act on, in every session, over its
# `WORKFLOW_ID_HEADER`.
CONVERSATION_ID_HEADER = "X-Griptape-Conversation-Id"


@dataclass(frozen=True)
class ToolCallSender:
    """What a tool call says about who sent it: the workflow its header names, its conversation and its MCP session."""

    header_workflow_id: str | None = None
    session_id: str | None = None
    conversation_id: str | None = None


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
    field reads as null. Nulls are dropped only where a dataclass or pydantic model declares the
    field. The contents of values typed `DisplayValue`, `Any` or a bare `dict` (parameter values,
    node metadata, ui_options) are never touched: they can be the user's own data, where a null
    entry and a missing one differ (a client edits the value and sends it back). When the result
    type is unknown, only the top-level nulls are dropped. Falsy values that are not None
    (False, 0, "", [], {}) are kept.
    """
    hints = _schema_type_hints(payload_type)
    if hints is None:
        return {key: item for key, item in value.items() if item is not None}
    return _drop_none_by_hints(value, hints)


def _drop_none_by_hints(value: dict, hints: dict[str, Any]) -> dict:
    """Drop the declared fields that are None, recursing into each field by its declared type."""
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
    """Drop nulls from `value` only as far as `hint` declares its fields."""
    if hint is DisplayValue or hint is Any:
        return value
    args = [arg for arg in typing.get_args(hint) if arg is not type(None)]
    origin = typing.get_origin(hint)
    if origin in (types.UnionType, typing.Union):
        if any(_holds_display_value(arg) for arg in args):
            return value
        return _drop_none_by_type(value, _union_member_for(value, args))
    if isinstance(value, dict):
        hints = _schema_type_hints(hint)
        if hints is not None:
            return _drop_none_by_hints(value, hints)
        if origin is dict and len(args) == 2:  # noqa: PLR2004
            return {key: _drop_none_by_type(item, args[1]) for key, item in value.items()}
        # A bare `dict` is free-form (node metadata, ui_options): leave it exactly as stored.
        return value
    if isinstance(value, list) and origin is list and args:
        return [_drop_none_by_type(item, args[0]) for item in value]
    return value


def _union_member_for(value: Any, members: list[Any]) -> Any:
    """The union member to read `value` as: its schema or mapping type for a dict, its list type for a list."""
    if isinstance(value, dict):
        dict_members = [
            member for member in members if typing.get_origin(member) is dict or _schema_type_hints(member) is not None
        ]
        if len(dict_members) == 1:
            return dict_members[0]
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


@functools.cache
def _schema_type_hints(schema_type: Any) -> dict[str, Any] | None:
    """Field type hints of a dataclass or pydantic model, or None for anything else or when they can't be read."""
    if typing.get_origin(schema_type) is not None or not isinstance(schema_type, type):
        return None
    if issubclass(schema_type, BaseModel):
        return {name: info.annotation for name, info in schema_type.model_fields.items()}
    if not dataclasses.is_dataclass(schema_type):
        return None
    try:
        return typing.get_type_hints(schema_type)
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

    The license policy is asked first whether the call's tool may run, then whether the request it
    builds may, as the engine request gates ask of any request that reaches the engine without
    crossing the app's transports. A denied call raises PermissionError and its request is never
    handled.

    Must be scheduled onto the engine's event loop (see _dispatch_to_engine). The request goes
    through the same in-memory entry point the engine's own inbound path uses: it dispatches to the
    assigned manager and broadcasts the result so connected clients (e.g. the editor) still observe
    the change. Its envelope names the workflow the sender names (see `_workflow_id_for_sender`). The
    returned ResultPayload is wrapped back into an EventResult purely to reuse its wire serializer,
    producing the same dict shape the WebSocket transport delivered, which _trim_response already
    knows how to collapse.
    """
    _raise_if_policy_denies(call.served)
    request_payload = _admit_through_request_gates(call.build())
    result_payload = _refusal_to_discard_unsaved_work(request_payload)
    acted_on = _workflow_id_for_sender(sender)
    if result_payload is None:
        result_context = ResultContext(open_workflow_id=acted_on)
        result_payload = await GriptapeNodes.get_instance().ahandle_request(
            request_payload, result_context=result_context
        )
    _remember_session_workflow(sender, result_payload, acted_on)
    _forget_session_workflow_the_session_closed(sender, request_payload, result_payload)
    if result_payload.succeeded():
        result_event: EventResultSuccess | EventResultFailure = EventResultSuccess(
            request=request_payload, result=result_payload
        )
    else:
        result_event = EventResultFailure(request=request_payload, result=result_payload)
    return json.loads(converters.client.dumps_result(result_event).text)


def _admit_through_request_gates(request: RequestPayload) -> RequestPayload:
    """The request the engine's request gates admit, as they forward it.

    Raises:
        ValueError: The request's type isn't registered, another type is registered under its name,
            or the request can't be written in or read back from the wire format, so the gates can't
            read it.
        PermissionError: A gate refused it, saying why.
    """
    request_type = type(request).__name__
    if PayloadRegistry.get_type(request_type) is None:
        msg = (
            f"Attempted to run '{request_type}' from an MCP tool call. Failed because '{request_type}' is not a "
            "registered request type, so the engine can't check it against the license policy. The library that "
            "defines it must register it with @PayloadRegistry.register."
        )
        raise ValueError(msg)
    event_manager = GriptapeNodes.EventManager()
    if not event_manager.has_request_gates():
        # No gate to admit through, so there's nothing to round-trip the request for.
        return request
    try:
        envelope = event_request_envelope(EventRequest(request=request))
    except Exception as e:  # Dumping raises whatever the request's fields provoke; any of it means unwritable.
        msg = (
            f"Attempted to run '{request_type}' from an MCP tool call. Failed because the request can't be written "
            f"in the wire format the license policy reads: {e}"
        )
        raise ValueError(msg) from e
    decision = event_manager.evaluate_request_gate(envelope)
    if decision.forward is None:
        msg = f"Attempted to run '{request_type}' from an MCP tool call. Failed because the license policy refused it."
        if decision.denials:
            msg = f"{msg} {' '.join(decision.denials)}"
        raise PermissionError(msg)
    if decision.forward == envelope:
        # Compared by value: a gate may hand back an equal copy. Nothing was rewritten, so the
        # request as built is still correct and is not read back through the wire format.
        return request
    try:
        rewritten = read_event_request(decision.forward).request
    except WireFormatError as e:
        msg = f"Attempted to run '{request_type}' from an MCP tool call. Failed because {e}."
        raise ValueError(msg) from e
    if type(rewritten) is not type(request):
        msg = (
            f"Attempted to run '{request_type}' from an MCP tool call. Failed because another request type is "
            f"registered under the name '{request_type}': the gate's rewrite read back as "
            f"'{type(rewritten).__module__}.{type(rewritten).__qualname__}', not "
            f"'{type(request).__module__}.{type(request).__qualname__}'."
        )
        raise ValueError(msg)
    return rewritten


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
    """The workflow a tool call acts on: the one its conversation opened, else its header's, else none."""
    key = _conversation_key(sender)
    if key is None:
        return sender.header_workflow_id
    workflow_id = GriptapeNodes.get_instance().conversation_workflows.use(key)
    if workflow_id is None:
        return sender.header_workflow_id
    return workflow_id


def _remember_session_workflow(sender: ToolCallSender, result: ResultPayload, acted_on: str | None) -> None:
    """Make the workflow open after a call (`ReportsOpenWorkflow`) its conversation's workflow, when it moved there.

    `acted_on` is the workflow the call ran in. A save or run there reports it too, but moves nothing, and
    must not pin the conversation to it while the user's tab goes elsewhere.

    Forgets the least recently used conversations beyond `MAX_CONVERSATIONS`.
    """
    key = _conversation_key(sender)
    if key is None:
        return
    if not result.succeeded() or not isinstance(result, ReportsOpenWorkflow) or result.open_workflow is None:
        return
    if result.open_workflow.workflow_id == acted_on:
        return
    GriptapeNodes.get_instance().conversation_workflows.remember(key, result.open_workflow.workflow_id)


def _forget_session_workflow_the_session_closed(
    sender: ToolCallSender, request: RequestPayload, result: ResultPayload
) -> None:
    """Forget a conversation's workflow once the conversation's own close or clear-all has closed it.

    A workflow some other client closed stays the conversation's, so its calls keep failing until it
    opens another.
    """
    # A header-only call keeps no workflow of its own, but its session may have kept one before it sent a header.
    key = _conversation_key(sender)
    if key is None and sender.session_id is not None:
        key = session_key(sender.session_id)
    if key is None:
        return
    if not isinstance(request, (CloseWorkflowRequest, ClearAllObjectStateRequest)) or not result.succeeded():
        return
    engine = GriptapeNodes.get_instance()
    workflow_id = engine.conversation_workflows.get(key)
    if workflow_id is None:
        return
    if isinstance(request, CloseWorkflowRequest) and request.workflow_id != workflow_id:
        return
    if engine.open_workflows.is_open(workflow_id):
        return
    engine.conversation_workflows.forget(key)


def _conversation_key(sender: ToolCallSender) -> str | None:
    """What a call's conversation is remembered by, or None when its header alone decides its workflow."""
    if sender.conversation_id is not None:
        return conversation_key(sender.conversation_id)
    if sender.header_workflow_id is not None:
        return None
    if sender.session_id is None:
        return None
    return session_key(sender.session_id)


def _refusal_to_discard_unsaved_work(request: RequestPayload) -> ResultPayload | None:
    """A failure for a close or clear-all that would delete work nobody saved, or None when it would not.

    A tool call can come from an agent acting on its own, and closing deletes a workflow's nodes, so
    only the user closes a workflow that was never saved or has unsaved changes. The editor's own
    requests don't come through here.
    """
    engine = GriptapeNodes.get_instance()
    if isinstance(request, CloseWorkflowRequest):
        if not engine.open_workflows.is_open(request.workflow_id):
            return None
        info = engine.open_workflow_info(engine.open_workflows.get(request.workflow_id))
        reason = _unsaved_work_reason(is_saved=info.is_saved, has_unsaved_changes=info.state.has_unsaved_changes)
        if reason is None:
            return None
        details = (
            f"Attempted to close the workflow '{info.display_name}'. Failed because {reason}. Save it with "
            "SaveWorkflowRequest first, or ask the user to close its tab. To work in another workflow, open "
            "it with OpenWorkflowRequest instead, which leaves this one open."
        )
        return CloseWorkflowResultFailure(result_details=details)
    if isinstance(request, ClearAllObjectStateRequest):
        unsaved = [info.display_name for info in engine.open_workflow_infos() if info.state.has_unsaved_changes]
        if not unsaved:
            return None
        details = (
            "Attempted to close every open workflow. Failed because these have changes that aren't saved, and "
            f"closing them would delete that work: {', '.join(unsaved)}. Save "
            "them with SaveWorkflowRequest first, or ask the user to close their tabs."
        )
        return ClearAllObjectStateResultFailure(result_details=details)
    return None


def _unsaved_work_reason(*, is_saved: bool, has_unsaved_changes: bool) -> str | None:
    """Why closing a workflow would delete work, for a message the agent reads, or None when it would not.

    Every change marks a workflow and only writing its own file clears the mark, so an unmarked workflow
    that was never saved has nothing in it to lose, such as one just opened.
    """
    if not has_unsaved_changes:
        return None
    if not is_saved:
        return "it has never been saved, so closing it would delete its nodes"
    return "it has changes that aren't saved, and closing it would lose them"


async def _dispatch_to_engine(call: ToolCall, sender: ToolCallSender, timeout_ms: int | None = None) -> dict[str, Any]:
    """Dispatch a tool call from the MCP server's loop onto the engine loop and await the result.

    The MCP endpoint runs on its own event loop in a daemon thread (see `MCPEndpoint`), so
    `call_tool` is not on the engine's loop and cannot simply `await ahandle_request` (that would run
    the handler on the endpoint's loop, concurrent with the engine instead of serialized onto it). run_coroutine_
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
        conversation_id=ctx.request.headers.get(CONVERSATION_ID_HEADER) or None,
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


class MCPEndpoint:
    """The engine's MCP endpoints as an ASGI app, for the host that serves them under `MCP_MOUNT_PATH`.

    Runs on an event loop of its own, in a daemon thread, with the MCP session manager running for
    the endpoint's lifetime. The host checks who may call it; the endpoint checks nothing.
    """

    def __init__(self) -> None:
        server = Server("mcp-gtn", on_list_tools=list_tools, on_call_tool=call_tool)
        self._session_manager = StreamableHTTPSessionManager(app=server)
        self._loop = asyncio.new_event_loop()
        self._started: Future[None] = Future()
        threading.Thread(
            target=self._loop.run_until_complete, args=(self._run(),), daemon=True, name="mcp-server"
        ).start()
        self._started.result()

    def handle(self, scope: Scope, receive: Receive, send: Send) -> Future[None]:
        """Handle one ASGI `http` request under `MCP_MOUNT_PATH` on the endpoint's loop. Callable from any thread.

        `receive` and `send` are awaited on the endpoint's own loop, not the caller's, so they must
        not depend on which loop awaits them. That's fine for the app's Rust bridge, but a callable
        tied to another loop (e.g. uvicorn/Starlette's) would hang or raise "attached to a different
        loop".
        """
        return asyncio.run_coroutine_threadsafe(self._handle(scope, receive, send), self._loop)

    async def _run(self) -> None:
        """Run the session manager until the process exits, in one task: its task group must stay in the task that entered it."""
        try:
            async with self._session_manager.run():
                self._started.set_result(None)
                await asyncio.Event().wait()
        except BaseException as e:
            if not self._started.done():
                self._started.set_exception(e)
            raise

    async def _handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        # `_tool_selection_for_request` reads the endpoint's path relative to the mount.
        await self._session_manager.handle_request({**scope, "root_path": MCP_MOUNT_PATH}, receive, send)
