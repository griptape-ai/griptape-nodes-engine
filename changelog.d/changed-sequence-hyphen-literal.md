- Sequence scans and directory listings now always read a hyphen as part of the file name, so files
  such as `render.-0005.exr` form their own `render.-####.exr` sequence instead of being dropped as
  negative frame numbers.
  [#5999](https://github.com/griptape-ai/griptape-nodes-engine/issues/5999)
