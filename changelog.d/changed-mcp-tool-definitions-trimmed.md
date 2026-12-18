- The engine's MCP tools no longer list `request_id`, `broadcast_result`, `failure_log_level`,
  `fields`, `undo_group`, or `undo_label` in their input schemas, and no longer repeat each tool's
  description inside its schema. The tool definitions every chat request carries are about half as
  long. Clients that still send those arguments are accepted as before.
  [#6647](https://github.com/griptape-ai/griptape-nodes-engine/issues/6647)
