- Removing a parameter or parameter group now fails, and leaves it in place, when one of its
  connections can't be deleted, instead of removing it and reporting success. Removing a group that
  holds a parameter the node built fails before any of its parameters are removed.
  [#6550](https://github.com/griptape-ai/griptape-nodes-engine/pull/6550)
