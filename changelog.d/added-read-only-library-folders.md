- Libraries registered by path now load from read-only folders. The new
  `library.environments_directory` setting names a folder for their Python environments. Without
  it, on macOS and Linux, the engine builds them in the engine data directory when the library's
  folder is read-only. An environment built ahead of time next to a read-only library is used as
  it is when it already has every package the library needs.
  [#6621](https://github.com/griptape-ai/griptape-nodes-engine/issues/6621)
