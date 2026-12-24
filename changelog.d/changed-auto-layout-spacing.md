- `AutoLayoutFlowRequest` now spaces nodes by their real size, so tall nodes no longer overlap, and
  orders each column to avoid crossing wires. `layer_spacing` and `row_spacing` are now the gaps
  between nodes (defaults 250 and 150).
  [#6503](https://github.com/griptape-ai/griptape-nodes-engine/issues/6503)
