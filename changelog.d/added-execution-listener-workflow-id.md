- Library authors: an execution event listener can call
  `current_execution_event_workflow_id()` from `griptape_nodes.retained_mode.managers.event_manager`
  to learn which open workflow the event came from. Several workflows can run at once, and
  listeners hear events from all of them.
  [#5902](https://github.com/griptape-ai/griptape-nodes-engine/issues/5902)
