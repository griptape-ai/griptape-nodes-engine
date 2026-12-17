- Groups made by the chat agent in the sidebar, or with `CreateNodeRequest` and `node_names_to_add`,
  now surround their nodes instead of opening as an empty box beside them. Adding nodes with
  `AddNodesToNodeGroupRequest` grows a group to fit them but never shrinks a group you sized, and
  nodes taken out with `RemoveNodeFromNodeGroupRequest` stay where they were on the canvas. A group
  that already has nodes grows only to the right and down, so its top-left corner stays where you
  put it. A node added to a group without a position goes beside the node in the group that feeds
  it, or below the other nodes when none does, and moves beside its feeder when it is wired up
  later. When that would make the group grow into a node, group or note next to it, the node goes
  where the group can grow without touching anything, if there is such a spot. In subflow and loop groups, nodes go beside the group's own parameter rows, so wires from
  those rows run straight across to the nodes instead of covering them.
  [#6503](https://github.com/griptape-ai/griptape-nodes-engine/issues/6503)
