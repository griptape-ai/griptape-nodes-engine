- A chat started with no workflow open builds its nodes again. After the agent opened a workflow,
  every later call failed with "the request names no workflow", because the chat's MCP client sends
  no session id for the engine to remember the workflow by. The chat now names the workflow its
  calls opened on every later call in the turn.
  [#6655](https://github.com/griptape-ai/griptape-nodes-engine/issues/6655)
