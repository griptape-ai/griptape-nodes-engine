- The engine now checks that the server behind its image and file URLs serves its own workspace,
  and logs a warning naming both workspaces when it does not. Previously, when two engines ran at
  once and one took the other's static server port, every image in the editor showed a broken
  glyph with nothing saying why.
  [#3740](https://github.com/griptape-ai/griptape-vsl-gui/issues/3740)
