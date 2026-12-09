- Reloading or updating a library now picks up new code in the helper modules its nodes import,
  not just the node files, so nodes no longer fail with missing attributes or parameters until the
  engine is restarted. When an open workflow already has nodes from the updated library, the engine
  keeps their helper code so the nodes you add next still connect to them, and the update reports
  `restart_required`; save the workflow and use "Refresh Libraries" to run the new code.
  [#6526](https://github.com/griptape-ai/griptape-nodes-engine/issues/6526)
