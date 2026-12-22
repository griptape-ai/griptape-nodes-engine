- The agent and the MCP server can now point you at a part of the editor with `ShowUITargetRequest`,
  such as a menu item, a Settings page, or a node's parameter, and close what it opened with
  `HideUITargetRequest`. The request waits for the editor and
  reports whether it showed the part. When the editor has no such part, the failure lists the ids
  near the one asked for. `ListUITargetsRequest` lists what the editor can show. With two editor
  windows open, the chat agent acts only in the window you asked it from.
  [#6642](https://github.com/griptape-ai/griptape-nodes-engine/issues/6642)
