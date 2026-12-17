- The chat agent and the voice agent now place every node they create to the right of the node that
  feeds it, using that node's position and size, instead of leaving it at (0, 0) on top of the others.
  `GetFlowSummaryRequest` now reports each node's `size` next to its `position`.
