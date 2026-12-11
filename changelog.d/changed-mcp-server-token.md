- **Breaking:** The engine's MCP server now only accepts apps you've set up: every request must
  send `Authorization: Bearer <token>`, so no other program on your computer can control Griptape
  Nodes. To reconnect Claude Code, Cursor, VS Code or Claude Desktop, open
  "Settings > MCP Servers > Connect Other Apps" and click "Copy Config" for your app. The editor's
  chat agent needs no changes. Set `GTN_REQUIRE_ENGINE_ACCESS_TOKEN=false` for clients that can't
  send headers. The server now listens on `GTN_MCP_SERVER_HOST` and `GTN_MCP_SERVER_PORT`
  exactly: a port already in use stops the engine at startup instead of moving the server to
  another port, and `GTN_MCP_SERVER_PORT=0` and `GTN_MCP_SERVER_LOG_LEVEL` are gone. To run more
  than one engine on a computer, give each its own `GTN_MCP_SERVER_PORT`, such as `8135`. See
  [Connect External MCP Clients](docs/guides/mcp/external_clients.md#token).
