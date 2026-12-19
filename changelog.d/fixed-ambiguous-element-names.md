- `MoveElementToPositionRequest` now refuses a move when a name in it belongs to more than one
  parameter or group on the node, hidden ones included, instead of moving whichever came first.
  `AddParameterToNodeRequest` and `AddParameterGroupToNodeRequest` now refuse a
  `parent_element_name` that isn't a group or is shared, instead of adding at the top level.
  `AddParameterToNodeRequest` now gives a new parameter a numbered name such as `settings_1` when
  a group already has its name, and `RenameParameterRequest` refuses a name a group already has,
  so the editor can no longer create a name it cannot aim a later request at.
