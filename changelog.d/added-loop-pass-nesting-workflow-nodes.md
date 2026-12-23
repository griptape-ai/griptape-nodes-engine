- `GetLoopPassForNodeRequest` now also returns `nesting`: each node a node runs inside that runs a
  workflow (a workflow a library adds as a node, or a "Workflow Node" (`SubflowWorkflowNode`)),
  outermost first, with the workflow's file, the hash of the file as it ran, the recursion depth and
  the loop passes around each. Nodes inside a nested workflow are named as its file names them, so a
  provenance capture hook can tell apart saves from different levels of a workflow that runs itself.
  [#6584](https://github.com/griptape-ai/griptape-nodes-engine/issues/6584)
