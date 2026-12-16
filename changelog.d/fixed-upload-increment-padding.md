- Files dragged into the editor now use the project template's padded index when the name is taken
  (`foo.png` → `foo_001.png`), as the `copy_external_file` situation promises, instead of
  `foo_1.png`. Any custom situation whose macro carries an index slot (`{###?:^_}`) gets the same
  padded names on collision. Existing `_1`-style files are untouched.
  [#6591](https://github.com/griptape-ai/griptape-nodes-engine/issues/6591)
