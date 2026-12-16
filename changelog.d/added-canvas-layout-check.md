- The chat agent and other MCP clients can check a flow's layout with the new
  `GetCanvasLayoutRequest`. It returns every node's box in canvas coordinates and reports nodes,
  notes, and group boxes that overlap, grouped nodes that reach past their group's box, and grouped
  nodes covering the parameter rows of a subflow or loop group. The flow
  summary the agent reads now gives each node's size and says when a position is relative to its
  group. See [Checking the canvas layout](docs/guides/agent/canvas_layout.md).
  [#6503](https://github.com/griptape-ai/griptape-nodes-engine/issues/6503)
