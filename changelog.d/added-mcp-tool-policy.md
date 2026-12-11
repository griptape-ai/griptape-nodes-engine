- Organization admins can now allow or block tools on Griptape Nodes' MCP server, the engine's
  own and those libraries serve, in license policy with the `InvokeMCPTool` action: by server
  (`MCPServer::"engine"`, `MCPServer::"library:<slug>"`), by tool id, or by the tool's `read_only`
  flag. Tools on MCP servers added under "Settings > MCP Servers" are not checked. The engine's
  tools that only read state, such as `ListNodesInFlowRequest`, are now marked read-only, which MCP
  clients also see. Under a Production (Deny All) license with a project open, these tools are
  refused unless a policy permits `InvokeMCPTool`. See
  [Cedar policies](docs/enterprise/cedar_policies.md).
