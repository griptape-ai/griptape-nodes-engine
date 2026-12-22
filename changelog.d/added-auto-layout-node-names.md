- `AutoLayoutFlowRequest` has a new `node_names` field that lays out only those nodes and leaves
  every other node where it is: each group of new nodes goes next to the nodes it connects to,
  between the nodes that feed it and the nodes it feeds, follows a top-to-bottom layout when the
  nearby nodes run that way, and takes the nearest free spot instead of the bottom of the flow.
  [#5135](https://github.com/griptape-ai/griptape-nodes-engine/issues/5135)
