- `GetLoopPassSnapshotsRequest` returns the parameter values of every node in a loop's body for each
  pass of the loop's latest run that delivered its result, so a provenance capture hook saving after
  a loop can record every pass, not just the last. A value with no plain-data form is named in the
  node's `parameters_left_out` instead.
  [#6581](https://github.com/griptape-ai/griptape-nodes-engine/issues/6581)
