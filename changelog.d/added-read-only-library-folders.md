- Libraries registered by path now load from read-only folders. The new
  `library.environments_directory` setting names a folder for their Python environments. Without
  it, on macOS and Linux, the engine builds them in the engine data directory when the library's
  folder is read-only.
  [#6621](https://github.com/griptape-ai/griptape-nodes-engine/issues/6621)
