- `ListAgentModelsRequest` reports `default_prompt_model`, the chat model a new chat starts on
  (`claude-haiku-5-5` unless policy doesn't offer it), and `recommended_prompt_models`, which maps
  each recommended chat model to a one-line note for the model picker. `claude-haiku-5-5` is
  recommended for building and editing workflows.
  [#6108](https://github.com/griptape-ai/griptape-nodes-engine/issues/6108)
