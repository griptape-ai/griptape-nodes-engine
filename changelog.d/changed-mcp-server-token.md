- **Breaking:** The engine's MCP server now requires every request to send
  `Authorization: Bearer <token>`, using the `GTN_MCP_SERVER_TOKEN` secret or environment
  variable. External clients such as Claude Code, Cursor and VS Code need the header added to
  their configuration; the editor's chat agent needs no changes. Set
  `GTN_MCP_SERVER_REQUIRE_TOKEN=false` for clients that can't send headers. See
  [Connect External MCP Clients](docs/guides/mcp/external_clients.md#token).
