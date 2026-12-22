"""Build Pydantic AI :class:`MCPToolset` toolsets from engine MCP configs.

The engine speaks ``MCPServerConfig`` (a TypedDict with a ``transport`` plus
transport-specific fields). Pydantic AI exposes a single :class:`MCPToolset`
that takes a FastMCP transport (:class:`StdioTransport`, :class:`SSETransport`,
:class:`StreamableHttpTransport`). This module is the bridge.

Two cross-cutting concerns are layered on with Pydantic AI's toolset
combinators rather than hand-rolled logic:

* **Prefixing** - every tool is exposed under ``<name>_<tool>`` via
  :meth:`AbstractToolset.prefixed` so tools from different servers can't
  collide.
* **Blocklisting** - tools the agent should never see are dropped with
  :meth:`AbstractToolset.filtered`, which runs against the bare (unprefixed)
  tool names.
* **Approval** - calls that spend credits or run work wait for the user via
  :meth:`AbstractToolset.approval_required`, which runs against the prefixed
  names, since those are what grant keys are built from. This is the chat
  sidebar's policy, so :func:`mcp_server_from_config` leaves it off: node
  libraries build agents from it too, and a node run has no one to ask. The
  sidebar applies it with :func:`require_user_tool_approval`, and
  :func:`streamable_http_local` and :func:`streamable_http_library` apply it to
  the engine's own server.

Connection handling is left to Pydantic AI: if a server is unreachable the
run fails. Graceful per-server degradation can be layered on later.

**Transport lifetime.** Pydantic AI enters and exits a toolset per
``Agent.run``, but ``StdioTransport`` defaults to ``keep_alive=True``: the
subprocess outlives the session, so a toolset pins one server launched from the
config it was *built* with until :func:`disconnect_transport` is called. See
:class:`~griptape_nodes.agents.pydantic_ai.mcp_toolset_cache.MCPToolsetCache`.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastmcp.client.transports import ClientTransport, SSETransport, StdioTransport, StreamableHttpTransport
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.messages import ModelResponse

from griptape_nodes.agents.pydantic_ai.tool_approval import needs_approval, needs_workflow_approval

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from pydantic_ai._run_context import RunContext
    from pydantic_ai.messages import ToolCallPart
    from pydantic_ai.tools import ToolDefinition
    from pydantic_ai.toolsets import AbstractToolset


logger = logging.getLogger("griptape_nodes")


DEFAULT_TOOL_MAX_RETRIES = 3
"""How many times Pydantic AI retries a single MCP tool call after a `ModelRetry`.

The Pydantic AI default is 1, which is too tight: when an LLM (especially Claude)
fumbles the args for a tool with a structured `list[dict]` parameter, it usually
gets a validation error, sees the retry message, and corrects on the second
attempt. With `max_retries=1` that second attempt is the last one, so a single
schema misunderstanding kills the whole run.
"""

DEFAULT_CONNECT_TIMEOUT = 5.0
"""Initial-connection timeout (seconds) for HTTP-based transports."""

DEFAULT_GTN_TOOL_BLOCKLIST: frozenset[str] = frozenset()
"""GTN MCP tools the chat-sidebar agent never sees.

Left empty by default; the composer supports arbitrary blocklists for callers
that want to hide specific tools (e.g. tests, alternate harnesses).
"""

GTN_SERVER_NAME = "GriptapeNodes"
"""Prefix the engine's own MCP tools are exposed under."""

GTN_APPROVAL_REQUIRED_REQUESTS: frozenset[str] = frozenset(
    {
        "RunWorkflowWithCurrentStateRequest",
        "ResolveNodeRequest",
        "StartFlowRequest",
        "StartFlowFromNodeRequest",
        "CloseWorkflowRequest",
        "ClearAllObjectStateRequest",
    }
)
"""Engine MCP tools (bare names) that run work or close workflows, so the chat agent asks before calling them.

Closing a workflow discards its unsaved changes, and `ClearAllObjectStateRequest` closes every
open workflow, including the user's other tabs. Every other engine tool only reads or edits the
workflow and runs without asking.
Each name must be a key of ``servers.mcp.SUPPORTED_REQUEST_EVENTS``; a test holds
the two in step.
"""

GTN_WORKFLOW_SWITCHING_REQUESTS: frozenset[str] = frozenset(
    {
        "OpenWorkflowRequest",
        "EnsureWorkflowAndFlowRequest",
        "SetWorkflowContextRequest",
        "RunWorkflowWithCurrentStateRequest",
    }
)
"""Engine MCP tools (bare names) that can move the chat's later calls to another workflow.

Each one's result reports the workflow open after it (``ReportsOpenWorkflow``), and the engine's
MCP server makes that the conversation's workflow. ``SaveWorkflowRequest`` reports one too, but
always the workflow it saved, which is the one it acted on, so it is left out. A test holds this
set to the served requests.

A gated call is checked for approval when it starts, before it reaches the engine, so a switch
that lands in between would run it in another workflow on a grant given for the chat's own. So a
gated call asks when a switch sits beside it: another call in the same model response, since
those run at the same time, or another request in the same batch.
"""

BATCH_TOOL_BARE_NAME = "EventRequestBatch"
"""Bare name of the batch tool the engine's MCP server serves on every address.

Must equal ``servers.mcp.EVENT_REQUEST_BATCH_TOOL_NAME``; a test holds the two in step.
"""

GTN_BATCH_TOOL_NAME = f"{GTN_SERVER_NAME}_{BATCH_TOOL_BARE_NAME}"
"""Prefixed name of the engine's batch tool, whose inner requests are gated one by one."""

_GTN_SWITCHING_TOOL_NAMES: frozenset[str] = frozenset(
    f"{GTN_SERVER_NAME}_{name}" for name in GTN_WORKFLOW_SWITCHING_REQUESTS
)
"""The prefixed names the agent calls :data:`GTN_WORKFLOW_SWITCHING_REQUESTS` by."""

GTN_WORKFLOW_ID_HEADER = "X-Griptape-Workflow-Id"
"""Header naming the open workflow the engine's MCP server acts on for an agent run.

Must equal ``servers.mcp.WORKFLOW_ID_HEADER``; a test holds the two in step.
"""

GTN_CONVERSATION_ID_HEADER = "X-Griptape-Conversation-Id"
"""Header grouping one chat's calls across the engine's toolset and each library's.

A workflow the chat opens becomes the one its later calls act on, in every toolset and later
message, so :data:`GTN_WORKFLOW_ID_HEADER` only names where the chat starts. Must equal
``servers.mcp.CONVERSATION_ID_HEADER``; a test holds the two in step.
"""

GTN_CLIENT_TOPIC_HEADER = "X-Griptape-Client-Topic"
"""Header naming the reply topic of the editor window a run's calls are made for.

The questions the calls put to the editor, such as ``ShowUITargetRequest``'s, go to that window
alone. Must equal ``servers.mcp.CLIENT_TOPIC_HEADER``; a test holds the two in step.
"""


@dataclass(frozen=True)
class BuiltMCPServer:
    """A composed MCP toolset paired with the transport it speaks over.

    The transport is carried alongside the toolset because whoever caches the
    toolset also owns tearing it down, and reaching the transport back through
    the toolset means walking Pydantic AI and FastMCP internals
    (``toolset.wrapped.client.transport``). Returning it explicitly keeps that
    coupling in one place.
    """

    toolset: AbstractToolset[Any]
    transport: ClientTransport


_HTTP_TRANSPORTS: dict[str, type[SSETransport | StreamableHttpTransport]] = {
    "sse": SSETransport,
    "streamable_http": StreamableHttpTransport,
}
"""The URL-based transports, which differ only in the class they instantiate."""


def mcp_server_from_config(name: str, config: Mapping[str, Any]) -> BuiltMCPServer | None:
    """Build a Pydantic AI MCP toolset from an engine ``MCPServerConfig``.

    Never raises: returns ``None`` and logs a warning for any config it cannot
    build from, so one bad server doesn't stop the others being attached. The
    returned toolset is prefixed with ``name`` and runs every call without asking;
    wrap it in :func:`require_user_tool_approval` to attach it to the chat sidebar.
    """
    transport = config.get("transport", "stdio")

    if transport == "stdio":
        return _stdio_server_from_config(name, config)

    if transport in _HTTP_TRANSPORTS:
        return _http_server_from_config(name, config, str(transport))

    logger.warning("MCP server %r: unsupported transport %r; skipping.", name, transport)
    return None


def _stdio_server_from_config(name: str, config: Mapping[str, Any]) -> BuiltMCPServer | None:
    """Build a subprocess-backed MCP server.

    Deliberately no ``init_timeout`` - there is no network handshake to bound.
    """
    command = config.get("command")
    if not command:
        logger.warning("MCP server %r: stdio transport requires `command`; skipping.", name)
        return None
    client = StdioTransport(
        command=command,
        args=list(config.get("args") or []),
        env=_stdio_env(config.get("env")),
        cwd=config.get("cwd"),
    )
    return BuiltMCPServer(
        toolset=_compose(name, MCPToolset(client, max_retries=DEFAULT_TOOL_MAX_RETRIES)),
        transport=client,
    )


def _http_server_from_config(name: str, config: Mapping[str, Any], transport: str) -> BuiltMCPServer | None:
    """Build a URL-backed MCP server (``sse`` or ``streamable_http``)."""
    url = config.get("url")
    if not url:
        logger.warning("MCP server %r: %s transport requires `url`; skipping.", name, transport)
        return None
    try:
        client = _HTTP_TRANSPORTS[transport](url=url, headers=dict(config.get("headers") or {}))
    # The constructor rejects a URL that isn't http(s), and nothing validates
    # the field on the way in, so a typo lands here.
    except ValueError as e:
        logger.warning(
            "Attempted to reach MCP server '%s' at '%s'. That is not a usable web address, so the server "
            "will be skipped. Check it starts with http:// or https://. Failed due to: %s",
            name,
            url,
            e,
        )
        return None
    return BuiltMCPServer(
        toolset=_compose(
            name,
            MCPToolset(client, max_retries=DEFAULT_TOOL_MAX_RETRIES, init_timeout=_connect_timeout(config)),
        ),
        transport=client,
    )


async def disconnect_transport(name: str, transport: ClientTransport) -> None:
    """Tear down ``transport``, if its kind holds anything to tear down.

    Only :class:`StdioTransport` does - it keeps a subprocess alive between
    sessions. A deliberate no-op for the HTTP transports, which hold no process
    and expose no ``disconnect``.
    """
    if not isinstance(transport, StdioTransport):
        return
    try:
        await transport.disconnect()
    # A server that won't shut down cleanly is a warning, not a failed run.
    except Exception as e:
        logger.warning("Attempted to shut down MCP server '%s'. Failed because of: %s", name, e)


def streamable_http_local(
    url: str,
    *,
    token: str | None,
    workflow_id: str | None,
    conversation_id: str | None = None,
    client_topic: str | None = None,
) -> AbstractToolset[Any]:
    """Convenience builder for the engine's own MCP server (streamable HTTP).

    Always prefixed with :data:`GTN_SERVER_NAME`: the approval gate and grant keys
    match the engine's tools by that prefix. ``token`` is the engine access token; None sends no
    ``Authorization`` header, as under ``GTN_REQUIRE_ENGINE_ACCESS_TOKEN=false``.
    ``workflow_id`` names the open workflow the tool calls act on, sent as
    :data:`GTN_WORKFLOW_ID_HEADER`; None sends no header. ``conversation_id``, sent as
    :data:`GTN_CONVERSATION_ID_HEADER`, lets the calls switch to a workflow they open; None sends no
    header, and the calls stay on ``workflow_id``. ``client_topic``, sent as
    :data:`GTN_CLIENT_TOPIC_HEADER`, sends the calls' questions to the editor to that window alone;
    None sends no header, and they go to every editor.
    """
    return _compose(
        GTN_SERVER_NAME,
        MCPToolset(
            StreamableHttpTransport(
                url=url, headers=_engine_server_headers(token, workflow_id, conversation_id, client_topic)
            ),
            max_retries=DEFAULT_TOOL_MAX_RETRIES,
        ),
        tool_blocklist=DEFAULT_GTN_TOOL_BLOCKLIST,
    ).approval_required(_gtn_tool_requires_approval)


def streamable_http_library(  # noqa: PLR0913
    name: str,
    url: str,
    read_only_tools: frozenset[str],
    *,
    token: str | None,
    workflow_id: str | None,
    conversation_id: str | None = None,
    client_topic: str | None = None,
) -> AbstractToolset[Any]:
    """Build the chat agent's toolset for one library's tools on the engine's MCP server.

    Prefixed with ``name``, the library's slug. Calls to tools in ``read_only_tools`` (bare names)
    run without asking and every other call waits for the user. The batch tool is hidden, since
    approving it would approve every library tool inside it. ``workflow_id`` names the open
    workflow the calls act on, ``conversation_id`` lets them switch, ``client_topic`` names the
    window their questions to the editor go to, and ``token`` authenticates them, as for
    :func:`streamable_http_local`.
    """
    toolset = MCPToolset(
        StreamableHttpTransport(
            url=url, headers=_engine_server_headers(token, workflow_id, conversation_id, client_topic)
        ),
        max_retries=DEFAULT_TOOL_MAX_RETRIES,
    )
    return _library_toolset(name, toolset, read_only_tools)


def require_user_tool_approval(toolset: AbstractToolset[Any]) -> AbstractToolset[Any]:
    """Make every call on a user-configured server's toolset wait for the user's approval.

    Takes a toolset from :func:`mcp_server_from_config`. The gate reads the run's
    ``ToolApprovalDeps``, so only a run that carries them may use the result.
    """
    return toolset.approval_required(_user_tool_requires_approval)


def grant_keys_for_call(tool_name: str, args: Mapping[str, Any]) -> list[str]:
    """Return the grant keys for a call that needs approval.

    A grant key names one action by the tool name it has as a standalone call, so
    approving it for the conversation covers that action however it is invoked.
    The engine's batch tool gets one key per gated request type inside it, in
    order and without repeats; every other tool's only key is its own name.
    """
    if tool_name != GTN_BATCH_TOOL_NAME:
        return [tool_name]

    requests = args.get("requests")
    if not isinstance(requests, list):
        return []
    keys: list[str] = []
    for entry in requests:
        if not isinstance(entry, dict):
            continue
        request_type = entry.get("request_type")
        if request_type not in GTN_APPROVAL_REQUIRED_REQUESTS:
            continue
        key = f"{GTN_SERVER_NAME}_{request_type}"
        if key not in keys:
            keys.append(key)
    return keys


def _engine_server_headers(
    token: str | None, workflow_id: str | None, conversation_id: str | None, client_topic: str | None
) -> dict[str, str]:
    """The headers authenticating to the engine's MCP server with `token`, naming the open workflow `workflow_id`, the conversation `conversation_id` and the client `client_topic`, each if any."""
    headers: dict[str, str] = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if workflow_id is not None:
        headers[GTN_WORKFLOW_ID_HEADER] = workflow_id
    if conversation_id is not None:
        headers[GTN_CONVERSATION_ID_HEADER] = conversation_id
    if client_topic is not None:
        headers[GTN_CLIENT_TOPIC_HEADER] = client_topic
    return headers


def _gtn_tool_requires_approval(ctx: RunContext[Any], tool_def: ToolDefinition, tool_args: dict[str, Any]) -> bool:
    """Gate the engine tools that run work, and batches containing any of them."""
    bare_name = tool_def.name.removeprefix(f"{GTN_SERVER_NAME}_")
    if tool_def.name != GTN_BATCH_TOOL_NAME and bare_name not in GTN_APPROVAL_REQUIRED_REQUESTS:
        return False
    return needs_workflow_approval(
        ctx.deps,
        grant_keys_for_call(tool_def.name, tool_args),
        switches_workflow=_batch_switches_beside_gated_request(tool_def.name, tool_args)
        or _sibling_switches_workflow(ctx),
    )


def _sibling_switches_workflow(ctx: RunContext[Any]) -> bool:
    """Whether another call in the model response this call came in can switch workflows.

    See :data:`GTN_WORKFLOW_SWITCHING_REQUESTS` for why that makes a gated call ask.
    """
    if not ctx.messages:
        return False
    response = ctx.messages[-1]
    if not isinstance(response, ModelResponse):
        return False
    for call in response.tool_calls:
        if call.tool_call_id != ctx.tool_call_id and _call_can_switch_workflow(call):
            return True
    return False


def waiting_calls_can_switch_workflow(calls: Sequence[ToolCallPart]) -> bool:
    """Whether a switch among a paused turn's waiting calls can move the others to another workflow.

    The waiting calls run together once answered, so a switch in one batch, or in one waiting call
    beside another, can land before the gated work runs. Where that work runs isn't known until then.
    """
    if any(_batch_switches_beside_gated_request(call.tool_name, call.args_as_dict()) for call in calls):
        return True
    return len(calls) > 1 and any(_call_can_switch_workflow(call) for call in calls)


def _call_can_switch_workflow(call: ToolCallPart) -> bool:
    """Whether a call is, or is a batch holding, a request in :data:`GTN_WORKFLOW_SWITCHING_REQUESTS`."""
    if call.tool_name in _GTN_SWITCHING_TOOL_NAMES:
        return True
    batched = _batch_request_types(call.tool_name, call.args_as_dict())
    return any(request_type in GTN_WORKFLOW_SWITCHING_REQUESTS for request_type in batched)


def _batch_switches_beside_gated_request(tool_name: str, args: Mapping[str, Any]) -> bool:
    """Whether a call is the batch tool holding a request that can switch workflows and a different, gated one."""
    request_types = _batch_request_types(tool_name, args)
    switching = [i for i, request_type in enumerate(request_types) if request_type in GTN_WORKFLOW_SWITCHING_REQUESTS]
    gated = [i for i, request_type in enumerate(request_types) if request_type in GTN_APPROVAL_REQUIRED_REQUESTS]
    return any(i != j for i in switching for j in gated)


def _batch_request_types(tool_name: str, args: Mapping[str, Any]) -> list[str]:
    """The request types inside a call to the engine's batch tool, in order; empty for any other call."""
    if tool_name != GTN_BATCH_TOOL_NAME:
        return []
    requests = args.get("requests")
    if not isinstance(requests, list):
        return []
    request_types: list[str] = []
    for entry in requests:
        if not isinstance(entry, dict):
            continue
        request_type = entry.get("request_type")
        if isinstance(request_type, str):
            request_types.append(request_type)
    return request_types


def _user_tool_requires_approval(ctx: RunContext[Any], tool_def: ToolDefinition, tool_args: dict[str, Any]) -> bool:
    """Gate every tool on a user-configured server: the engine cannot tell what they do."""
    return needs_approval(ctx.deps, grant_keys_for_call(tool_def.name, tool_args))


def _library_toolset(name: str, toolset: AbstractToolset[Any], read_only_tools: frozenset[str]) -> AbstractToolset[Any]:
    """Hide the batch tool, prefix with ``name``, and gate every tool not in ``read_only_tools``."""
    composed = _compose(name, toolset, tool_blocklist=frozenset({BATCH_TOOL_BARE_NAME}))
    return composed.approval_required(_library_tool_approval(name, read_only_tools))


def _library_tool_approval(
    name: str, read_only_tools: frozenset[str]
) -> Callable[[RunContext[Any], ToolDefinition, dict[str, Any]], bool]:
    """Build the approval gate for a library toolset prefixed with ``name``."""

    def requires_approval(ctx: RunContext[Any], tool_def: ToolDefinition, tool_args: dict[str, Any]) -> bool:
        if tool_def.name.removeprefix(f"{name}_") in read_only_tools:
            return False
        return needs_workflow_approval(
            ctx.deps, grant_keys_for_call(tool_def.name, tool_args), switches_workflow=_sibling_switches_workflow(ctx)
        )

    return requires_approval


def _connect_timeout(config: Mapping[str, Any]) -> float:
    return float(config.get("timeout") or DEFAULT_CONNECT_TIMEOUT)


def _stdio_env(config_env: Mapping[str, str] | None) -> dict[str, str]:
    """Build the environment for an stdio MCP subprocess.

    The subprocess inherits the engine's full environment, with the server's
    configured ``env`` layered on top. Without this the MCP SDK forwards only a
    tiny allowlist (``HOME``/``LOGNAME``/``PATH``/``SHELL``/``TERM``/``USER``),
    which strips the toolchain variables a launcher like ``uv`` needs to resolve
    its target command. A launcher that survives but can't find its entry point
    then fails with ``Failed to spawn: <command>`` and the agent sees the MCP
    connection close. Inheriting the parent environment matches both the engine's
    other subprocess spawns and how desktop MCP clients launch stdio servers.
    """
    return {**os.environ, **(config_env or {})}


def _compose(
    name: str,
    toolset: AbstractToolset[Any],
    *,
    tool_blocklist: frozenset[str] = frozenset(),
) -> AbstractToolset[Any]:
    """Apply the optional blocklist and the name prefix to a raw MCP toolset.

    Order matters: the blocklist filter runs on bare tool names, so it must be
    applied *before* :meth:`prefixed` adds the ``<name>_`` prefix. An approval
    gate runs on prefixed names, so callers add it on top of the result.
    """
    if tool_blocklist:
        toolset = toolset.filtered(_blocklist_filter(tool_blocklist))
    return toolset.prefixed(name)


def _blocklist_filter(
    tool_blocklist: frozenset[str],
) -> Callable[[RunContext[Any], ToolDefinition], bool]:
    """Build a `.filtered()` predicate that drops blocklisted tools by bare name."""

    def keep(_ctx: RunContext[Any], tool_def: ToolDefinition) -> bool:
        return tool_def.name not in tool_blocklist

    return keep
