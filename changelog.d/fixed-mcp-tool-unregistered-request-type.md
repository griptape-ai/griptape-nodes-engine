- A library's MCP tool whose request type was never passed to `@PayloadRegistry.register` now
  fails to load, reported as an `MCPToolRegistrationProblem`, instead of loading and then failing
  on every call.
