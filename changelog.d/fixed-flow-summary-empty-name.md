- `GetFlowSummaryRequest` with an empty `flow_name` now summarizes the current flow, as a missing
  name does, instead of failing to find a flow named `''`. The chat agent sends one at times.
