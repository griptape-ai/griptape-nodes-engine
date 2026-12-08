- A `ResolveToolApprovalsRequest` that names no MCP servers now continues the paused turn with
  the servers the run started with, so the approved tool call no longer fails as "Unknown tool
  name" for clients that don't re-state their server selection on every approval.
  [#6554](https://github.com/griptape-ai/griptape-nodes-engine/issues/6554)
