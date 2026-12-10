- **Breaking:** `ResolveToolApprovalsRequest` no longer has `additional_mcp_servers`,
  `library_mcp_servers`, `provider_name`, or `model_name`, which 0.117.0 deprecated. A resolve
  continues with the paused run's recorded configuration. When the conversation has no record of
  that run, the resolve fails and asks for a new message, instead of continuing with what the request
  named. Clients that send these fields as JSON keep working, because the engine ignores them;
  Python code that passes them to the request must drop them.
  [#6554](https://github.com/griptape-ai/griptape-nodes-engine/issues/6554)
