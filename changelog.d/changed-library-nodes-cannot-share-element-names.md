- **Breaking:** `add_parameter` and `add_node_element` on a node now raise `ValueError` when the new
  parameter or group, or anything inside a new group, has the name of another parameter or group on
  the node. Before, only two parameters with one name raised. A library node that declares a
  parameter and a group with the same name stops building until one of them is renamed. Saved
  workflows that already hold such a pair still open.
  [#6651](https://github.com/griptape-ai/griptape-nodes-engine/issues/6651)
