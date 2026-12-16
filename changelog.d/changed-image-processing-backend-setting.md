- The new `image_processing_backend` setting chooses whether the engine generates image thumbnails
  and previews with Pillow or OpenImageIO. It defaults to `pillow`, so installing the
  `openimageio` extra no longer switches the backend on its own. If you installed the extra to use
  OpenImageIO, set `image_processing_backend` to `openimageio` to keep it; existing previews are
  regenerated with Pillow otherwise. Choosing `openimageio` without it installed, or an unknown
  value, logs a warning and uses Pillow.
  [#6625](https://github.com/griptape-ai/griptape-nodes-engine/issues/6625)
