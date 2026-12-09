- Organization admins can now allow or block MCP tools in license policy with the `InvokeMCPTool`
  action, by server (`MCPServer::"engine"`, `MCPServer::"library:<slug>"`), by tool id, or by the
  tool's `read_only` flag. Under a closed (Production) license posture, MCP tool calls, including
  the chat agent's, are refused unless a policy permits `InvokeMCPTool`. See
  [Cedar policies](docs/enterprise/cedar_policies.md).
