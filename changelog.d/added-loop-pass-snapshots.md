- `GetLoopPassSnapshotsRequest` returns what every pass of a loop's latest run delivered its result
  with: each copy of the loop body serialized as copied nodes are, with the parameter values it held
  when the pass delivered. A pass that failed or was skipped has no snapshot. Each pass's copies are
  deleted when the loop ends, and only the last pass's values are left on the canvas, so a provenance
  capture hook saving after a loop can use it to record every pass. A loop nested in another loop's
  body has its passes kept inside each outer pass.
  [#6581](https://github.com/griptape-ai/griptape-nodes-engine/issues/6581)
