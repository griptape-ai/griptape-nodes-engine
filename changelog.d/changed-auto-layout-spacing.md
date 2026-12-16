- `AutoLayoutFlowRequest` now spaces nodes by their real size, so tall nodes no longer overlap, and
  orders each column to avoid crossing wires. `layer_spacing` and `row_spacing` are now the gaps
  between nodes (defaults 250 and 150). The new `node_names` field lays out only those nodes and
  leaves every other node where it is: each group of new nodes goes next to the nodes it connects
  to, between the nodes that feed it and the nodes it feeds, follows a top-to-bottom layout when
  the nearby nodes run that way, and takes the nearest free spot instead of the bottom of the flow.
  A group moves as one box at its drawn size. Nodes inside a group are arranged inside that group,
  for a whole-flow layout or when you name them; a whole-flow layout includes the nodes inside
  subflow and loop groups.
  [#6503](https://github.com/griptape-ai/griptape-nodes-engine/issues/6503)
  [#5135](https://github.com/griptape-ai/griptape-nodes-engine/issues/5135)
