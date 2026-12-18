- `MoveElementToPositionRequest` now refuses a move when a name in it belongs to more than one
  parameter or group on the node, hidden ones included, instead of moving whichever came first.
  `AddParameterToNodeRequest` and `AddParameterGroupToNodeRequest` now refuse a
  `parent_element_name` that isn't a group or is shared, instead of adding at the top level.
