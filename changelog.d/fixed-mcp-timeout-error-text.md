- MCP clients calling engine tools now get an explanatory error when a dispatch times out,
  instead of an empty message: the text names the tool, says the engine may still complete the
  work late, and tells the caller to verify the flow's state before retrying.
  [#6543](https://github.com/griptape-ai/griptape-nodes-engine/issues/6543)
