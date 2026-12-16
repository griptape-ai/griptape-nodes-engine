- The parameter values recorded with a saved file (the sidecar JSON and an image's embedded
  metadata) now give an image, audio or other in-memory file as one line with its name and size,
  such as `ImageArtifact 'render.png' (300 KB)`, including inside a list, a set or an object a node
  library defines. Other artifacts are recorded as their value, so a media file appears as its path
  and a text artifact as its text. An object that a saved workflow can't save appears as its type's
  name, not its memory address.
  [#6612](https://github.com/griptape-ai/griptape-nodes-engine/issues/6612)
