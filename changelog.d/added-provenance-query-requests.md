- Nodes can now read artifact provenance records with `GetProvenanceForArtifactRequest`,
  `ListProvenanceRecordsForArtifactRequest`, `ListProvenanceRecordsForHashRequest`,
  `ListProvenancedArtifactsRequest` and `GetProvenancePayloadRequest`: which node and source files
  made a file, every save of it, and the saved node or workflow behind each record. See
  [Reading Artifact Provenance](docs/development/custom_nodes/reading_provenance.md).
  [#6671](https://github.com/griptape-ai/griptape-nodes-engine/issues/6671)
