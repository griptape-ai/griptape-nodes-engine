- The parameter values recorded with a saved file (the sidecar JSON and an image's embedded
  metadata) now give an image, audio or other in-memory file as one line with its name and size,
  such as `ImageArtifact 'render.png' (300 KB)`, a media file as its path, and an object with no
  saveable form as its type's name, instead of the file's full contents or the object's memory
  address.
  [#6612](https://github.com/griptape-ai/griptape-nodes-engine/issues/6612)
