- When a library's worker fails to start, the node error now says why, such as the worker being
  unable to take on the engine's project, instead of only that the worker stopped while starting
  up. Failures before the worker reaches its engine, and crashes, still point to the engine log.
  [#6534](https://github.com/griptape-ai/griptape-nodes-engine/issues/6534)
