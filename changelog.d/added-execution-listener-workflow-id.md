- Library authors: an execution event listener can ask to be told which open workflow each event
  came from. Return `ExecutionEventListener(event_type, callback, with_workflow_id=True)` from
  `get_execution_event_listeners()`, or pass `with_workflow_id=True` to
  `add_listener_to_execution_event`, and the callback is called as `callback(event, workflow_id)`.
  Several workflows can run at once, and listeners hear events from all of them.
  [#5902](https://github.com/griptape-ai/griptape-nodes-engine/issues/5902)
