- A node using `ModelAccessComponent` can let artists type a model its list doesn't offer. Pass
  `allow_custom_values=True`: the list becomes suggestions, and the license is checked for the
  typed model too, so an allowlist refuses a model it doesn't name.
  [griptape-nodes-library-standard#1223](https://github.com/griptape-ai/griptape-nodes-library-standard/issues/1223)
