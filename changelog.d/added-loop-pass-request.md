- `GetLoopPassForNodeRequest` names the node the artist placed and the pass of each loop it is running
  in, for a node running inside a loop. A provenance capture hook can use it to record which pass of a
  loop saved a file. It answers from any thread, including threads a node library starts itself.
  [#6581](https://github.com/griptape-ai/griptape-nodes-engine/issues/6581)
