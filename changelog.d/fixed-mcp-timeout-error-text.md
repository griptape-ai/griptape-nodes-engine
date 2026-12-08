- When a request to the engine's MCP server times out, the agent now gets a message naming the
  request, the timeout, and that the engine may still finish the work, instead of an empty error.
  Agents can check state before retrying rather than retrying blind and creating duplicate nodes.
  [#6543](https://github.com/griptape-ai/griptape-nodes-engine/issues/6543)
