- Saving an image, video, or audio file now writes an immutable provenance record — what
  produced the file, its content hash, parameter values, and a workflow snapshot — queryable
  through the new `GetProvenanceForArtifactRequest` family. The project's provenance settings
  govern capture per artifact type, so files get provenance without node authors opting in,
  and decide whether a failed record warns or stops the save.
  [#5626](https://github.com/griptape-ai/griptape-nodes-engine/issues/5626)
