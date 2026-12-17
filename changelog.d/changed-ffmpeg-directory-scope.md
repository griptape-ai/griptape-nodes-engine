- `ffmpeg_directory` set in a project or workspace config file is now ignored, with a warning; set
  it in your user config or as an environment variable instead. ffmpeg binaries belong to the
  machine running the engine, not to a single project or workspace.
