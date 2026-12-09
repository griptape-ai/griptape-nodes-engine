- Answering a sidebar chat's tool approval now continues the turn with the provider, model, and MCP
  servers the paused run used. Before, a `ResolveToolApprovalsRequest` that named no servers
  continued without them, so the approved call failed as "Unknown tool name", and one that named
  no provider or model continued on the default ones.
  [#6554](https://github.com/griptape-ai/griptape-nodes-engine/issues/6554)
