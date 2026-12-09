- Scripts can now select nodes with `cmd.select(...)` and read the selection back with
  `cmd.ls(selected=True)`. The editor and the MCP server can do the same through
  `SetSelectionRequest` and `GetSelectionRequest`.
  [#384](https://github.com/griptape-ai/griptape-nodes-engine/issues/384)
