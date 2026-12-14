- Dragging a file into the editor no longer overwrites a same-named file in the project's
  `inputs/` folder; the upload now gets an incremented name (`foo.mp4` → `foo_1.mp4`), matching
  how node outputs behave. This also fixes the dragged file being destroyed when it was dragged
  from the `inputs/` folder itself.
  [#6592](https://github.com/griptape-ai/griptape-nodes-engine/issues/6592)
