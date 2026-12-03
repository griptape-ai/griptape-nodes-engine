- `MoveElementToPositionRequest` moves a parameter or group to a new place on a node, such as
  reordering the parameters added to Start Flow. Say where with `position`, or with
  `before_element_name` or `after_element_name`, which stay correct when the editor hides some of a
  node's parameters. With none of them the element goes last. It can also move the element into
  another group (`destination_group_name`) or to the top level (`to_top_level`). The parameter
  keeps its connections and value. Only parameters and groups added to the node can move, and not
  ahead of the node's own. Saved workflows, copies, and undo rebuild the added parameters in the
  new order and groups. Parameter groups now report `is_user_defined` in a node's details, as
  parameters do, so the editor can tell which ones can move.
  [#6509](https://github.com/griptape-ai/griptape-nodes-engine/issues/6509)
