- Removing a parameter now fails, and leaves it in place, when one of its connections can't be
  deleted, instead of removing it and reporting success. Removing a parameter group fails the same
  way, and the group and the parameters not yet removed stay in place. Removing a group that holds a
  parameter the node built fails before any of its parameters are removed.
  [#6549](https://github.com/griptape-ai/griptape-nodes-engine/issues/6549)
