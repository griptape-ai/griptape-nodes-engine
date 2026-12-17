- `AutoLayoutFlowRequest` now spaces nodes by their real size, so tall nodes no longer overlap, and
  orders each column to avoid crossing wires. `layer_spacing` and `row_spacing` are now the gaps
  between nodes (defaults 250 and 150), and the new `node_names` field lays out only those nodes,
  next to the nodes that feed them, leaving every other node where it is. A group moves as one box
  at its drawn size. Nodes inside a group are arranged inside that group, for a whole-flow layout or
  when you name them; a whole-flow layout includes the nodes inside subflow and loop groups.
  [#6503](https://github.com/griptape-ai/griptape-nodes-engine/issues/6503)
  [#5135](https://github.com/griptape-ai/griptape-nodes-engine/issues/5135)
