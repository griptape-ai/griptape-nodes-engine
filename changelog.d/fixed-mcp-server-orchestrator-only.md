- Worker processes no longer start their own MCP server. Each one used to bind a random port that
  no client knew about; only the engine you connect to serves MCP now.
