"""Identity of MCP servers and tools as license policy sees them, and the `InvokeMCPTool` checkpoint.

Policies name a server by its id (`MCPServer::"library:nuke"`) and a tool by `<server id>/<tool name>`.
A server id carries where the server comes from, so a server whose name a user chooses can never match
a rule written for the engine's own server or a library's. Every MCP tool checkpoint is built here, so
the engine's MCP server and any later caller (an outbound connection to another MCP server) produce the
same entity a policy is written against.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
    AuthorizationCheckpoint,
    CheckpointAction,
    CheckpointAttribute,
    CheckpointSubjectType,
)


class MCPServerKind(StrEnum):
    """Where an MCP server's tools come from. The value prefixes the server's policy id."""

    ENGINE = "engine"
    LIBRARY = "library"


@dataclass(frozen=True)
class MCPServerIdentity:
    """An MCP server as license policy names it.

    Build one with `ENGINE_MCP_SERVER` or `library_mcp_server`, never by hand: the id format is what
    admins write into policies.
    """

    kind: MCPServerKind
    server_id: str


ENGINE_MCP_SERVER = MCPServerIdentity(kind=MCPServerKind.ENGINE, server_id=MCPServerKind.ENGINE.value)
"""The engine's own MCP server, serving the engine's request tools."""


def library_mcp_server(slug: str) -> MCPServerIdentity:
    """The MCP server a loaded library's tools are served under, by the library's slug."""
    return MCPServerIdentity(kind=MCPServerKind.LIBRARY, server_id=f"{MCPServerKind.LIBRARY.value}:{slug}")


def mcp_tool_id(server: MCPServerIdentity, tool_name: str) -> str:
    """The policy id of one tool on `server`, e.g. ``library:nuke/make_python_call``."""
    return f"{server.server_id}/{tool_name}"


def invoke_mcp_tool_checkpoint(
    server: MCPServerIdentity, tool_name: str, *, read_only: bool | None
) -> AuthorizationCheckpoint:
    """The `InvokeMCPTool` checkpoint for calling `tool_name` on `server`.

    `read_only` is the tool's own declaration, passed only where the engine or a library sets it.
    None leaves the attribute off, for a server whose self-description policy must not trust.
    """
    attributes: dict[str, object] = {
        CheckpointAttribute.ID: mcp_tool_id(server, tool_name),
        CheckpointAttribute.NAME: tool_name,
        CheckpointAttribute.SERVER_ID: server.server_id,
        CheckpointAttribute.SERVER_KIND: server.kind.value,
    }
    if read_only is not None:
        attributes[CheckpointAttribute.READ_ONLY] = read_only
    return AuthorizationCheckpoint(
        action=CheckpointAction.INVOKE_MCP_TOOL,
        subject_type=CheckpointSubjectType.MCP_TOOL,
        subject_id=mcp_tool_id(server, tool_name),
        attributes=attributes,
    )
