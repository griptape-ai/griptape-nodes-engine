- With OpenImageIO installed, image preview metadata reports the reader's colour-space tag and
  uses the display window for cropped EXR images. Save-path macros use the same metadata for
  image formats the engine recognises during writes. Cached image previews refresh when a request
  allows regeneration and the metadata backend has changed.
