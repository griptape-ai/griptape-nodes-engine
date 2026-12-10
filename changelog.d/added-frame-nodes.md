- Scripts and the MCP server can now bring nodes into view in the editor with `cmd.frame(...)` or
  `FrameNodesRequest`. By default it zooms to fit the nodes. `center=True` pans to them at the
  current zoom. With no names it uses the selection.
  [#6568](https://github.com/griptape-ai/griptape-nodes-engine/issues/6568)
