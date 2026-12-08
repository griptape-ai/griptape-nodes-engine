- A sidebar chat reply that continues after you approve a tool can change the workflow again. Each
  edit it made after the approval used to fail after 30 seconds with a bare "returned an error",
  then appear once the reply ended. `ResolveToolApprovalsRequest` now answers with
  `ResolveToolApprovalsResultSuccess` and `ResolveToolApprovalsResultFailure`, which carry the
  same fields as `RunAgentResultSuccess` and `RunAgentResultFailure`.
  [#6544](https://github.com/griptape-ai/griptape-nodes-engine/issues/6544)
