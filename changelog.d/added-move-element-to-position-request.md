- `MoveElementToPositionRequest` moves a parameter or group to a new position on a node, such as
  reordering the parameters added to Start Flow. It can also move the element into another group
  (`destination_group_name`) or to the top level of the node (`to_top_level`). A position past the
  end means the last place. The parameter keeps its connections and value. Only parameters and
  groups added to the node can move, and not ahead of the node's own. Saved workflows, copies, and
  undo rebuild the added parameters in the new order and groups.
  [#6509](https://github.com/griptape-ai/griptape-nodes-engine/issues/6509)
