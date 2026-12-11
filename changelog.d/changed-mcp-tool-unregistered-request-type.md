- **Breaking:** A library's MCP tool must now use a request type registered with
  `@PayloadRegistry.register`, because the engine checks every tool call against the license
  policy. A library whose tool's request type isn't registered fails to load its MCP tools, with an
  `MCPToolRegistrationProblem` naming the type.
