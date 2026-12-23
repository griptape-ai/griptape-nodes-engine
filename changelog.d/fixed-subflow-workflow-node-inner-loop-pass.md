- `GetLoopPassForNodeRequest` now finds the pass of a node in a loop inside a Subflow Workflow
  node's workflow when the Subflow Workflow node itself runs in a loop. It used to report no pass,
  so provenance records from those saves named no loop.
  [#6584](https://github.com/griptape-ai/griptape-nodes-engine/issues/6584)
