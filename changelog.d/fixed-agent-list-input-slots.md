- The chat agent no longer tries to add per-item slots to every list-typed input. Its instructions
  now scope slot-adding to `ParameterList` inputs, identified by `element_type`, and direct it to
  connect a whole list to plain list-typed inputs such as `DisplayImageGrid.images`.
  [#6508](https://github.com/griptape-ai/griptape-nodes-engine/issues/6508)
