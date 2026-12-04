- A `SuccessFailureNode` that runs in a worker (a library declaring `pip_dependencies_exec`) now
  follows its Succeeded output after a successful run, instead of following Failed and silently
  dead-ending the workflow.
  [#6505](https://github.com/griptape-ai/griptape-nodes-engine/issues/6505)
