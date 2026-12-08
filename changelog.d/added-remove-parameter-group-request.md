- `RemoveParameterGroupFromNodeRequest` removes a group a user added to a node, with the parameters
  inside it, and leaves alone a parameter elsewhere on the node that has the same name. With
  `keep_children`, the group's children move into the group's own container, where the group was,
  instead of being removed.
  [#6549](https://github.com/griptape-ai/griptape-nodes-engine/issues/6549)
