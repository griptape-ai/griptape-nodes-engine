- **Breaking:** The engine's MCP server now only accepts apps you've set up: every request must
  send `Authorization: Bearer <token>`, so no other program on your computer can control Griptape
  Nodes. To reconnect Claude Code, Cursor, VS Code or Claude Desktop, open
  "Settings > MCP Servers > Connect Other Apps", click "Generate Token", then "Copy Config" for
  your app. The editor's chat agent needs no changes. Set
  `GTN_REQUIRE_ENGINE_ACCESS_TOKEN=false` for clients that can't send headers. See
  [Connect External MCP Clients](docs/guides/mcp/external_clients.md#token).
