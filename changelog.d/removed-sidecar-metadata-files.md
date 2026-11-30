- Saving a file no longer writes a `.griptape-nodes-metadata/*.json` sidecar next to it.
  Provenance records replace sidecars: immutable per-save files under
  `griptape-nodes-provenance/` at the workspace root, carrying the same situation context and
  more. Existing sidecar folders are no longer read or written and can be deleted.
  [#5626](https://github.com/griptape-ai/griptape-nodes-engine/issues/5626)
