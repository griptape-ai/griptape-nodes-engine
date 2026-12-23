- `GetLoopPassForNodeRequest` now finds the pass of a node in a loop inside the workflow a
  "Workflow Node" (`SubflowWorkflowNode`) runs, when that "Workflow Node" itself runs in a loop. It
  used to report no pass, so provenance records from those saves named no loop.
  [#6584](https://github.com/griptape-ai/griptape-nodes-engine/issues/6584)
