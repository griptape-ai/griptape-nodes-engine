- `CreateNodeRequest` has a new `members_positioned` field for groups created with
  `node_names_to_add`. Set it to `true` when you already placed those nodes, so the engine keeps
  their positions as relative to the group and leaves the group's box alone, or `false` to have the
  engine fit the group around them. Left unset, the engine fits the group unless you give it a
  size, as before. `CreateNodeResultSuccess` and `AddNodesToNodeGroupResultSuccess` now report
  `positions_converted`: whether the engine stored the added nodes' positions relative to the group.
  Opening a saved workflow never refits its groups, including groups saved without a size.
  [#6503](https://github.com/griptape-ai/griptape-nodes-engine/issues/6503)
