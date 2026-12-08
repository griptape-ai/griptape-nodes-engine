- `ProjectFileDestination.from_situation` accepts `producing_node`, the node saving the file, for its
  provenance record. `ProjectFileParameter.build_file` passes its node, library and library version,
  so a record names the node that saved the file rather than guessing it from the running node.
