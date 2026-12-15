- `GetLoopPassForNodeRequest` names the node the artist placed and the pass of each loop it is running
  in, for a node running inside a loop: which pass it is, how many passes the loop is set to run, and
  the item the pass works on (the For Each item or the For loop's number). A provenance capture hook can use it
  to record which pass of a loop saved a file.
  [#6581](https://github.com/griptape-ai/griptape-nodes-engine/issues/6581)
