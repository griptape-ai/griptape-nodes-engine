- `GetLoopPassSnapshotsRequest` returns the parameter values of every node in a loop's body for each
  pass of the loop's latest run that delivered its result, so a provenance capture hook saving after
  a loop can record every pass, not just the last.
  [#6581](https://github.com/griptape-ai/griptape-nodes-engine/issues/6581)
