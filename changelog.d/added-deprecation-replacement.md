- A deprecated node can name the nodes that replace it with `deprecation.replacements` in its
  manifest metadata, each a `node_type` plus a `library` when it's in another library. Once every
  library has loaded, and whenever one registers or unloads, the engine marks the library flawed
  when a replacement's library isn't loaded, has no such node type, or the replacement is deprecated
  too (through `metadata.deprecation` or its own `lifecycle_stage`) or is the deprecated node
  itself. The workflow deprecation notice names the replacements by display name, the agent's node
  type list names the ones it can create, and each entry in `deprecated_nodes` carries the node's
  `replacements`. Library schema `0.16.0`.
  [#6478](https://github.com/griptape-ai/griptape-nodes-engine/issues/6478)
