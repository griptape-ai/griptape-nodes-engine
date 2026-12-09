- `ResolveToolApprovalsRequest`'s `additional_mcp_servers`, `library_mcp_servers`,
  `provider_name`, and `model_name` are deprecated. A resolve continues with the paused run's
  recorded configuration and ignores them, falling back to them only when the conversation has no
  record of that run. Stop sending them; they will be removed in 0.118.0.
  [#6554](https://github.com/griptape-ai/griptape-nodes-engine/issues/6554)
