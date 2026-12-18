"""Tests for building Pydantic AI MCP toolsets from engine configs.

These cover two concerns without spinning up a real MCP server:

* config -> transport mapping in :func:`mcp_server_from_config`, and
* the combinator composition (optional blocklist filter -> name prefix) in
  :func:`_compose`, and which builders add the approval gate on top.
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from fastmcp.client.transports import SSETransport, StdioTransport, StreamableHttpTransport
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from pydantic_ai import Agent
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart, ToolReturn, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.toolsets.approval_required import ApprovalRequiredToolset
from pydantic_ai.toolsets.filtered import FilteredToolset
from pydantic_ai.toolsets.prefixed import PrefixedToolset

from griptape_nodes.agents.pydantic_ai.mcp_servers import (
    GTN_WORKFLOW_ID_HEADER,
    BuiltMCPServer,
    EngineServerAuth,
    EngineWorkflowTarget,
    _blocklist_filter,
    _compose,
    _FollowOpenedWorkflow,
    disconnect_transport,
    mcp_server_from_config,
    require_user_tool_approval,
    streamable_http_library,
    streamable_http_local,
)
from griptape_nodes.servers import mcp as engine_mcp_server
from griptape_nodes.servers.mcp import WORKFLOW_ID_HEADER, ToolCallSender

_TOKEN = "engine-token"  # noqa: S105


def _mcp_toolset(composed: Any) -> MCPToolset:
    """Walk the combinator chain down to the wrapped MCPToolset."""
    node = composed
    while not isinstance(node, MCPToolset):
        node = node.wrapped
    return node


def _sent_headers(composed: Any) -> dict[str, str]:
    """The token and workflow headers a request to the engine's server would carry if sent now."""
    auth = _mcp_toolset(composed).client.transport.auth
    assert isinstance(auth, EngineServerAuth)
    request = next(auth.auth_flow(httpx2.Request("POST", "http://localhost:9/mcp/")))
    return {
        name: request.headers[name] for name in ("Authorization", GTN_WORKFLOW_ID_HEADER) if name in request.headers
    }


def _built(name: str, config: dict[str, Any]) -> BuiltMCPServer:
    """Build a server config, asserting it was accepted."""
    built = mcp_server_from_config(name, config)
    assert built is not None
    return built


def test_stdio_without_command_returns_none() -> None:
    """A stdio config missing `command` is rejected."""
    assert mcp_server_from_config("svc", {"transport": "stdio"}) is None


def test_sse_without_url_returns_none() -> None:
    """An sse config missing `url` is rejected."""
    assert mcp_server_from_config("svc", {"transport": "sse"}) is None


def test_streamable_http_without_url_returns_none() -> None:
    """A streamable-http config missing `url` is rejected."""
    assert mcp_server_from_config("svc", {"transport": "streamable_http"}) is None


@pytest.mark.parametrize("transport", ["sse", "streamable_http"])
@pytest.mark.parametrize("url", ["not-a-url", "localhost:8000/mcp", "ftp://host/mcp"])
def test_an_unusable_url_returns_none_instead_of_raising(transport: str, url: str) -> None:
    """A typo'd URL is skipped like any other bad config.

    The transport constructor raises for a URL that isn't http(s), and nothing
    validates the field on the way in. Letting that escape would abandon a whole
    set of servers part-way through building it, over one bad entry.
    """
    assert mcp_server_from_config("svc", {"transport": transport, "url": url}) is None


def test_unsupported_transport_returns_none() -> None:
    """An unknown transport is rejected rather than guessed."""
    assert mcp_server_from_config("svc", {"transport": "carrier-pigeon"}) is None


def test_websocket_transport_returns_none() -> None:
    """Websocket has no FastMCP transport, so it is rejected rather than routed over HTTP."""
    assert mcp_server_from_config("svc", {"transport": "websocket", "url": "ws://h/mcp"}) is None


def test_stdio_maps_command_args_env_cwd() -> None:
    """Stdio config fields land on the FastMCP StdioTransport.

    The subprocess inherits the engine's environment with the configured ``env``
    layered on top, so the launcher (e.g. ``uv``) keeps the toolchain variables
    it needs to resolve its target command.
    """
    transport = _built(
        "svc",
        {"transport": "stdio", "command": "uvx", "args": ["server"], "env": {"K": "V"}, "cwd": "/srv/app"},
    ).transport
    assert isinstance(transport, StdioTransport)
    assert transport.command == "uvx"
    assert transport.args == ["server"]
    assert transport.env is not None
    assert transport.env == {**os.environ, "K": "V"}
    assert transport.cwd == "/srv/app"


def test_stdio_inherits_parent_env_when_config_env_empty() -> None:
    """An empty config ``env`` still inherits the parent environment.

    Regression guard: forwarding only the MCP SDK allowlist stripped the PATH and
    toolchain variables a launcher like ``uv`` needs, so stdio servers failed to
    spawn while HTTP servers (no subprocess) worked.
    """
    transport = _built("svc", {"transport": "stdio", "command": "uv", "env": {}}).transport
    assert isinstance(transport, StdioTransport)
    assert transport.env == dict(os.environ)


def test_sse_maps_url_and_headers() -> None:
    """An sse config builds an SSETransport at the configured URL."""
    transport = _built("svc", {"transport": "sse", "url": "http://h/sse", "headers": {"A": "1"}}).transport
    assert isinstance(transport, SSETransport)
    assert str(transport.url) == "http://h/sse"


def test_streamable_http_maps_url() -> None:
    """A streamable-http config builds a StreamableHttpTransport at the configured URL."""
    transport = _built("svc", {"transport": "streamable_http", "url": "http://h/mcp/"}).transport
    assert isinstance(transport, StreamableHttpTransport)
    assert str(transport.url) == "http://h/mcp/"


def test_default_transport_is_stdio() -> None:
    """A config with no `transport` key defaults to stdio."""
    assert isinstance(_built("svc", {"command": "run"}).transport, StdioTransport)


def test_compose_applies_name_prefix() -> None:
    """`_compose` exposes tools under the server name prefix."""
    composed = _compose("Svc", MCPToolset(StreamableHttpTransport(url="http://h/mcp/"), max_retries=3))
    assert isinstance(composed, PrefixedToolset)
    assert composed.prefix == "Svc"
    assert isinstance(composed.wrapped, MCPToolset)


def test_compose_without_blocklist_skips_filter() -> None:
    """No blocklist means no filter layer is inserted."""
    composed = _compose("Svc", MCPToolset(StreamableHttpTransport(url="http://h/mcp/"), max_retries=3))
    assert isinstance(composed, PrefixedToolset)
    assert not isinstance(composed.wrapped, FilteredToolset)


def test_compose_with_blocklist_inserts_filter_under_prefix() -> None:
    """A non-empty blocklist inserts a filter between the prefix and the MCP toolset."""
    composed = _compose(
        "Svc",
        MCPToolset(StreamableHttpTransport(url="http://h/mcp/"), max_retries=3),
        tool_blocklist=frozenset({"danger"}),
    )
    assert isinstance(composed, PrefixedToolset)
    assert isinstance(composed.wrapped, FilteredToolset)
    assert isinstance(composed.wrapped.wrapped, MCPToolset)


def test_empty_blocklist_is_not_applied() -> None:
    """An empty blocklist must not wrap the toolset in a filter at all."""
    composed = _compose(
        "Svc",
        MCPToolset(StreamableHttpTransport(url="http://h/mcp/"), max_retries=3),
        tool_blocklist=frozenset(),
    )
    assert isinstance(composed, PrefixedToolset)
    assert not isinstance(composed.wrapped, FilteredToolset)


@pytest.mark.parametrize(
    "config",
    [
        {"transport": "stdio", "command": "run"},
        {"transport": "streamable_http", "url": "http://h/mcp/"},
        {"transport": "sse", "url": "http://h/sse"},
    ],
)
def test_a_server_built_from_config_has_no_approval_gate(config: dict[str, Any]) -> None:
    """Node libraries build agents from this, and a node run carries no approval state to gate on."""
    toolset = _built("svc", config).toolset
    assert isinstance(toolset, PrefixedToolset)
    assert not isinstance(toolset, ApprovalRequiredToolset)


def test_require_user_tool_approval_gates_on_the_prefixed_toolset() -> None:
    """The sidebar's gate goes on top of the prefix, where grant keys are built from."""
    built = _built("svc", {"transport": "stdio", "command": "run"})
    gated = require_user_tool_approval(built.toolset)
    assert isinstance(gated, ApprovalRequiredToolset)
    assert gated.wrapped is built.toolset


def test_streamable_http_local_prefixes_with_default_name() -> None:
    """The engine's own server uses the `GriptapeNodes` prefix over streamable HTTP, gated."""
    composed = streamable_http_local("http://localhost:9/mcp/", token=_TOKEN, target=EngineWorkflowTarget())
    assert isinstance(composed, ApprovalRequiredToolset)
    assert isinstance(composed.wrapped, PrefixedToolset)
    assert composed.wrapped.prefix == "GriptapeNodes"
    assert isinstance(_mcp_toolset(composed).client.transport, StreamableHttpTransport)


def test_streamable_http_local_names_the_workflow_in_a_header() -> None:
    """The run's workflow travels as a header the engine's server reads."""
    composed = streamable_http_local(
        "http://localhost:9/mcp/", token=_TOKEN, target=EngineWorkflowTarget.for_run("abc123")
    )
    assert _sent_headers(composed) == {"Authorization": f"Bearer {_TOKEN}", GTN_WORKFLOW_ID_HEADER: "abc123"}


def test_streamable_http_local_without_a_workflow_sends_only_the_token() -> None:
    """A run from no workflow names none, but still authenticates."""
    composed = streamable_http_local("http://localhost:9/mcp/", token=_TOKEN, target=EngineWorkflowTarget.for_run(None))
    assert _sent_headers(composed) == {"Authorization": f"Bearer {_TOKEN}"}


def test_streamable_http_local_with_no_token_sends_no_authorization() -> None:
    """Under the opt-out the engine has no token, and the agent sends none."""
    composed = streamable_http_local("http://localhost:9/mcp/", token=None, target=EngineWorkflowTarget.for_run(None))
    assert _sent_headers(composed) == {}


def test_streamable_http_library_names_the_workflow_in_a_header() -> None:
    """A library's tools act on the run's workflow, like the engine's own."""
    composed = streamable_http_library(
        "acme",
        "http://localhost:9/mcp/libraries/acme/",
        frozenset(),
        token=_TOKEN,
        target=EngineWorkflowTarget.for_run("abc"),
    )
    assert _sent_headers(composed) == {"Authorization": f"Bearer {_TOKEN}", GTN_WORKFLOW_ID_HEADER: "abc"}


def test_a_toolset_names_the_workflow_its_target_holds_when_the_request_is_sent() -> None:
    """The header is read per request, so a target that moves moves every toolset sharing it."""
    target = EngineWorkflowTarget.for_run(None)
    composed = streamable_http_library(
        "acme", "http://localhost:9/mcp/libraries/acme/", frozenset(), token=_TOKEN, target=target
    )
    target.workflow_id = "opened"
    assert _sent_headers(composed)[GTN_WORKFLOW_ID_HEADER] == "opened"


class TestEngineWorkflowTarget:
    """A run from no workflow follows the workflows its calls open; a run from one stays on it."""

    def test_a_run_from_no_workflow_moves_to_the_workflow_a_call_opened(self) -> None:
        target = EngineWorkflowTarget.for_run(None)
        target.note_call("EnsureWorkflowAndFlowRequest", {}, {"ok": True, "open_workflow": {"workflow_id": "a"}})
        assert target.workflow_id == "a"

    def test_a_run_from_a_workflow_stays_on_it(self) -> None:
        target = EngineWorkflowTarget.for_run("tab")
        target.note_call("OpenWorkflowRequest", {}, {"ok": True, "open_workflow": {"workflow_id": "other"}})
        assert target.workflow_id == "tab"

    def test_a_failed_call_leaves_the_workflow(self) -> None:
        target = EngineWorkflowTarget(workflow_id="a", follows_opened=True)
        target.note_call("OpenWorkflowRequest", {}, {"ok": False, "open_workflow": {"workflow_id": "b"}})
        assert target.workflow_id == "a"

    def test_a_call_reporting_no_workflow_leaves_the_workflow(self) -> None:
        target = EngineWorkflowTarget(workflow_id="a", follows_opened=True)
        target.note_call("CreateNodeRequest", {}, {"ok": True, "node_name": "n"})
        assert target.workflow_id == "a"

    def test_closing_the_followed_workflow_names_none_again(self) -> None:
        """So the run can ensure a new workflow rather than name a closed one."""
        target = EngineWorkflowTarget(workflow_id="a", follows_opened=True)
        target.note_call("CloseWorkflowRequest", {"workflow_id": "b"}, {"ok": True, "workflow_id": "b"})
        assert target.workflow_id == "a"
        target.note_call("CloseWorkflowRequest", {"workflow_id": "a"}, {"ok": True, "workflow_id": "a"})
        assert target.workflow_id is None

    def test_clearing_all_state_names_none_again(self) -> None:
        target = EngineWorkflowTarget(workflow_id="a", follows_opened=True)
        target.note_call("ClearAllObjectStateRequest", {"i_know_what_im_doing": True}, {"ok": True})
        assert target.workflow_id is None

    def test_a_batch_moves_to_the_last_workflow_its_requests_opened(self) -> None:
        target = EngineWorkflowTarget.for_run(None)
        target.note_call(
            "EventRequestBatch",
            {
                "requests": [
                    {"request_type": "EnsureWorkflowAndFlowRequest", "request": {}},
                    {"request_type": "CreateNodeRequest", "request": {}},
                    {"request_type": "OpenWorkflowRequest", "request": {}},
                ]
            },
            [
                {"ok": True, "open_workflow": {"workflow_id": "a"}},
                {"ok": True},
                {"ok": False, "open_workflow": {"workflow_id": "b"}},
            ],
        )
        assert target.workflow_id == "a"


@pytest.mark.asyncio
async def test_a_call_whose_result_carries_app_metadata_still_moves_the_target() -> None:
    """A tool with an MCP app returns its value inside a `ToolReturn`."""

    class _AppTool:
        async def call_tool(self, *_args: object) -> ToolReturn:
            return ToolReturn(return_value={"ok": True, "open_workflow": {"workflow_id": "a"}})

    target = EngineWorkflowTarget.for_run(None)
    follow = _FollowOpenedWorkflow(_AppTool(), target=target)  # type: ignore[arg-type]

    result = await follow.call_tool("OpenWorkflowRequest", {}, None, None)  # type: ignore[arg-type]

    assert isinstance(result, ToolReturn)
    assert target.workflow_id == "a"


@pytest.mark.asyncio
async def test_a_turn_from_no_workflow_creates_nodes_in_the_workflow_its_first_call_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The chat's client speaks the stateless protocol, so the engine's server sees no MCP session to remember the workflow by.

    Runs one agent turn through the chat's own toolset against the engine's MCP server handlers.
    """
    senders: list[tuple[str, ToolCallSender]] = []

    async def record_call(name: str, _arguments: dict[str, Any], _tools: object, sender: ToolCallSender) -> str:
        senders.append((name, sender))
        if name == "EnsureWorkflowAndFlowRequest":
            return json.dumps({"ok": True, "open_workflow": {"workflow_id": "opened"}})
        return json.dumps({"ok": True})

    async def engine_tools(_ctx: object) -> dict[str, Any]:
        return engine_mcp_server._engine_served_tools()

    monkeypatch.setattr(engine_mcp_server, "_call_tool_payload", record_call)
    monkeypatch.setattr(engine_mcp_server, "_tools_for_request", engine_tools)
    session_manager = StreamableHTTPSessionManager(
        app=Server("mcp-gtn", on_list_tools=engine_mcp_server.list_tools, on_call_tool=engine_mcp_server.call_tool)
    )

    toolset = streamable_http_local("http://engine/mcp/", token=_TOKEN, target=EngineWorkflowTarget.for_run(None))

    def over_asgi(**kwargs: Any) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=session_manager.handle_request), **kwargs)

    _mcp_toolset(toolset).client.transport.httpx_client_factory = over_asgi  # type: ignore[union-attr]

    def ensure_then_create(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        returned = sum(isinstance(part, ToolReturnPart) for message in messages for part in message.parts)
        if returned == 0:
            return ModelResponse(parts=[ToolCallPart("GriptapeNodes_EnsureWorkflowAndFlowRequest", {})])
        if returned == 1:
            return ModelResponse(parts=[ToolCallPart("GriptapeNodes_CreateNodeRequest", {"node_type": "TextInput"})])
        return ModelResponse(parts=[TextPart("done")])

    async with session_manager.run():
        await Agent(FunctionModel(ensure_then_create), toolsets=[toolset]).run("build a workflow")

    assert [(name, sender.header_workflow_id) for name, sender in senders] == [
        ("EnsureWorkflowAndFlowRequest", None),
        ("CreateNodeRequest", "opened"),
    ]
    assert all(sender.session_id is None for _, sender in senders)


def test_the_workflow_header_is_the_one_the_engine_server_reads() -> None:
    """The agent sends the header the engine's MCP server reads."""
    assert GTN_WORKFLOW_ID_HEADER == WORKFLOW_ID_HEADER


def test_blocklist_filter_drops_only_listed_bare_names() -> None:
    """The predicate keeps unlisted tools and drops listed ones by bare name."""
    keep = _blocklist_filter(frozenset({"EventRequestBatch"}))
    assert keep(None, SimpleNamespace(name="CreateNodeRequest")) is True  # type: ignore[arg-type]
    assert keep(None, SimpleNamespace(name="EventRequestBatch")) is False  # type: ignore[arg-type]


def test_returned_transport_is_the_one_the_toolset_speaks_over() -> None:
    """The transport travels beside the toolset so callers needn't walk internals.

    `MCPToolsetCache` disconnects a server through the returned transport, so it
    has to be the same object the toolset is talking to - not a copy built from
    the same config.
    """
    built = _built("svc", {"transport": "stdio", "command": "run"})
    assert built.transport is _mcp_toolset(built.toolset).client.transport


@pytest.mark.asyncio
async def test_disconnect_transport_is_a_noop_for_http() -> None:
    """HTTP transports hold no subprocess and expose no `disconnect`."""
    built = _built("svc", {"transport": "streamable_http", "url": "http://h/mcp/"})

    await disconnect_transport("svc", built.transport)


@pytest.mark.asyncio
async def test_disconnect_transport_survives_a_failing_teardown() -> None:
    """A server that won't shut down cleanly is a warning, not a raised error."""

    class Stubborn(StdioTransport):
        async def disconnect(self) -> None:
            msg = "will not go quietly"
            raise RuntimeError(msg)

    await disconnect_transport("svc", Stubborn(command="run", args=[]))
