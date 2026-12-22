"""Tests for building Pydantic AI MCP toolsets from engine configs.

These cover two concerns without spinning up a real MCP server:

* config -> transport mapping in :func:`mcp_server_from_config`, and
* the combinator composition (optional blocklist filter -> name prefix) in
  :func:`_compose`, and which builders add the approval gate on top.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp.client.transports import SSETransport, StdioTransport, StreamableHttpTransport
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.toolsets.approval_required import ApprovalRequiredToolset
from pydantic_ai.toolsets.filtered import FilteredToolset
from pydantic_ai.toolsets.prefixed import PrefixedToolset

from griptape_nodes.agents.pydantic_ai.mcp_servers import (
    GTN_CLIENT_TOPIC_HEADER,
    GTN_CONVERSATION_ID_HEADER,
    GTN_WORKFLOW_ID_HEADER,
    BuiltMCPServer,
    _blocklist_filter,
    _compose,
    disconnect_transport,
    mcp_server_from_config,
    require_user_tool_approval,
    streamable_http_library,
    streamable_http_local,
)
from griptape_nodes.servers.mcp import CLIENT_TOPIC_HEADER, CONVERSATION_ID_HEADER, WORKFLOW_ID_HEADER

_TOKEN = "engine-token"  # noqa: S105


def _mcp_toolset(composed: Any) -> MCPToolset:
    """Walk the combinator chain down to the wrapped MCPToolset."""
    node = composed
    while not isinstance(node, MCPToolset):
        node = node.wrapped
    return node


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
    composed = streamable_http_local("http://localhost:9/mcp/", token=_TOKEN, workflow_id=None)
    assert isinstance(composed, ApprovalRequiredToolset)
    assert isinstance(composed.wrapped, PrefixedToolset)
    assert composed.wrapped.prefix == "GriptapeNodes"
    assert isinstance(_mcp_toolset(composed).client.transport, StreamableHttpTransport)


def test_streamable_http_local_names_the_workflow_in_a_header() -> None:
    """The run's workflow travels as a header the engine's server reads."""
    composed = streamable_http_local("http://localhost:9/mcp/", token=_TOKEN, workflow_id="abc123")
    transport = _mcp_toolset(composed).client.transport
    assert isinstance(transport, StreamableHttpTransport)
    assert transport.headers == {"Authorization": f"Bearer {_TOKEN}", GTN_WORKFLOW_ID_HEADER: "abc123"}


def test_streamable_http_local_without_a_workflow_sends_only_the_token() -> None:
    """A run from no workflow names none, but still authenticates."""
    transport = _mcp_toolset(
        streamable_http_local("http://localhost:9/mcp/", token=_TOKEN, workflow_id=None)
    ).client.transport
    assert isinstance(transport, StreamableHttpTransport)
    assert transport.headers == {"Authorization": f"Bearer {_TOKEN}"}


def test_streamable_http_local_with_no_token_sends_no_authorization() -> None:
    """Under the opt-out the engine has no token, and the agent sends none."""
    transport = _mcp_toolset(
        streamable_http_local("http://localhost:9/mcp/", token=None, workflow_id=None)
    ).client.transport
    assert isinstance(transport, StreamableHttpTransport)
    assert transport.headers == {}


def test_streamable_http_library_names_the_workflow_in_a_header() -> None:
    """A library's tools act on the run's workflow, like the engine's own."""
    composed = streamable_http_library(
        "acme", "http://localhost:9/mcp/libraries/acme/", frozenset(), token=_TOKEN, workflow_id="abc"
    )
    transport = _mcp_toolset(composed).client.transport
    assert isinstance(transport, StreamableHttpTransport)
    assert transport.headers == {"Authorization": f"Bearer {_TOKEN}", GTN_WORKFLOW_ID_HEADER: "abc"}


def test_the_workflow_header_is_the_one_the_engine_server_reads() -> None:
    """The agent sends the header the engine's MCP server reads."""
    assert GTN_WORKFLOW_ID_HEADER == WORKFLOW_ID_HEADER


def test_the_conversation_header_is_the_one_the_engine_server_reads() -> None:
    """The agent sends the conversation header the engine's MCP server reads."""
    assert GTN_CONVERSATION_ID_HEADER == CONVERSATION_ID_HEADER


def test_both_toolsets_name_the_conversation_in_a_header() -> None:
    """The engine's tools and a library's share the run's conversation, so a switch applies to both."""
    engine = streamable_http_local("http://localhost:9/mcp/", token=None, workflow_id="abc", conversation_id="reply-1")
    library = streamable_http_library(
        "acme",
        "http://localhost:9/mcp/libraries/acme/",
        frozenset(),
        token=None,
        workflow_id="abc",
        conversation_id="reply-1",
    )
    for toolset in (engine, library):
        transport = _mcp_toolset(toolset).client.transport
        assert isinstance(transport, StreamableHttpTransport)
        assert transport.headers == {GTN_WORKFLOW_ID_HEADER: "abc", GTN_CONVERSATION_ID_HEADER: "reply-1"}


def test_the_client_topic_header_is_the_one_the_engine_server_reads() -> None:
    """The agent sends the client topic header the engine's MCP server reads."""
    assert GTN_CLIENT_TOPIC_HEADER == CLIENT_TOPIC_HEADER


def test_both_toolsets_name_the_client_in_a_header() -> None:
    """The engine's tools and a library's ask the same editor window."""
    topic = "sessions/s1/clients/window-2/response"
    engine = streamable_http_local("http://localhost:9/mcp/", token=None, workflow_id=None, client_topic=topic)
    library = streamable_http_library(
        "acme", "http://localhost:9/mcp/libraries/acme/", frozenset(), token=None, workflow_id=None, client_topic=topic
    )
    for toolset in (engine, library):
        transport = _mcp_toolset(toolset).client.transport
        assert isinstance(transport, StreamableHttpTransport)
        assert transport.headers == {GTN_CLIENT_TOPIC_HEADER: topic}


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
