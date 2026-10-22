- Sequence scans and directory listings now treat a hyphen before the frame number as part of the
  name, so `PF0044-####.png` finds `PF0044-0001.png` instead of failing. Saving a file sequence
  named like `PF0044-####.exr` no longer fails.
  [#5999](https://github.com/griptape-ai/griptape-nodes-engine/issues/5999)
