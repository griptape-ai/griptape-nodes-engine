- `GetLoopPassForNodeRequest` now also returns `nesting`, which lists the nodes running a nested
  workflow around the node, outermost first. Each level gives the workflow's file, the hash of the
  file as it ran, its nesting depth and the loop passes around it. These are the nodes a library
  adds from a workflow file, and the standard library's "Workflow Node" (`SubflowWorkflowNode`).
  Nodes inside a nested workflow are named as its file names them, so a provenance capture hook can
  tell apart saves from different levels of a workflow that runs itself.
  [#6584](https://github.com/griptape-ai/griptape-nodes-engine/issues/6584)
