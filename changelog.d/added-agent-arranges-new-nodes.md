- The chat agent in the sidebar now arranges each node it adds right after adding it, next to the
  nodes it connects to, and leaves the nodes you placed where they are. Nodes it adds to a group
  are arranged inside that group, and a node that replaces one it deleted takes the old node's
  spot, or the nearest free spot when it's too big. A node it connects in a later step is placed
  again once connected, and a node that overlaps something once the editor measures it is placed
  again, when the agent finishes or as the measurement arrives up to 30 seconds later. It re-arranges the whole workflow only when you ask, and if a node it added still overlaps
  something at the end, its reply says which.
  See [Checking the canvas layout](docs/guides/agent/canvas_layout.md#where-the-agent-puts-new-nodes).
  [#6503](https://github.com/griptape-ai/griptape-nodes-engine/issues/6503)
  [#5135](https://github.com/griptape-ai/griptape-nodes-engine/issues/5135)
