- A sequence template with a frame range before the padding, such as `shot.1-100####.exr`, no
  longer finds `shot.0001.exr`: the text up to and including the hyphen (`shot.1-`) is now the
  name, so it looks for files like `shot.1-0001.exr`. Remove the range (`shot.####.exr`) to match
  `shot.0001.exr`.
  [#5999](https://github.com/griptape-ai/griptape-nodes-engine/issues/5999)
