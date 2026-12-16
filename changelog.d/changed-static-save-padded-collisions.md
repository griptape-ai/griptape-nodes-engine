- In projects using the current project template, files a node saves to the static files folder
  with the keep-existing-files policy (`create_new`) now get padded names on a collision
  (`image.png` → `image_001.png`) instead of `image_1.png`, matching how dragged-in files are
  named. The default policy for static saves is still overwrite, so most workflows see no change;
  legacy-template projects and existing `_1`-style files are untouched.
  [#6609](https://github.com/griptape-ai/griptape-nodes-engine/issues/6609)
