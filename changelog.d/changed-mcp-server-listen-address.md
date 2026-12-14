- **Breaking:** The engine's MCP server now listens on `GTN_MCP_SERVER_HOST` and
  `GTN_MCP_SERVER_PORT` exactly. A port already in use stops the engine at startup instead of
  moving the server to another port, and `GTN_MCP_SERVER_PORT=0` and `GTN_MCP_SERVER_LOG_LEVEL` are
  gone. To run more than one engine on a computer, give each its own `GTN_MCP_SERVER_PORT`, such as
  `8135`. See [Connect External MCP Clients](docs/guides/mcp/external_clients.md#overrides).
