- Node libraries can give a publish target a Configuration node that remembers its publish settings.
  A library subclasses `ConfigurationNode` and names it with `configuration_node_type` in
  `PublishWorkflowRegisteredEventData`. The engine passes the node's values to
  `get_publish_options` and the publisher as `configuration`, adds the node before publishing if
  it isn't there yet, writes back the `configuration` the publisher returns, and saves the
  workflow. A workflow published before this node existed instead kept its settings on a Start
  node's metadata; a library falls back to reading that itself when `configuration` is empty. A
  bundle packages the whole saved workflow, so every other target's Configuration node is blanked
  to its parameters' defaults before packaging and restored once publishing is done, keeping one
  target's remembered settings out of a different target's bundle. A
  run never executes a Configuration node, and copying or duplicating one is allowed, with a
  warning that the copy won't be used for publishing. Node
  library entries can set `hidden_from_library` to mark a node type as one users should not add
  from the node library or search; the editor does not filter on it yet, so it currently has no
  visible effect. See [Publishing a workflow](docs/guides/publishing.md#for-library-authors).
  [#5179](https://github.com/griptape-ai/griptape-nodes-engine/issues/5179)
