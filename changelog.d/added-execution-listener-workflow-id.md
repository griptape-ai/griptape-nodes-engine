- Library authors: an execution event listener can ask to be called with the event's envelope,
  whose `open_workflow_id` says which open workflow the event came from. Return
  `ExecutionEventListener(event_type, callback, with_envelope=True)` from
  `get_execution_event_listeners()`, or pass `with_envelope=True` to
  `add_listener_to_execution_event`. Several workflows can run at once, and listeners hear events
  from all of them.
  [#5902](https://github.com/griptape-ai/griptape-nodes-engine/issues/5902)
