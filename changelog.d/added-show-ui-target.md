- The agent and the MCP server can now point you at a part of the editor with `ShowUITargetRequest`,
  such as a menu item, a Settings page, a node's parameter, or a section of the admin dashboard. The
  request succeeds when no editor is connected, and an editor ignores an id it does not know.
  [#6642](https://github.com/griptape-ai/griptape-nodes-engine/issues/6642)
