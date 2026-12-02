- The Griptape Cloud chat provider's default model is `claude-haiku-5-5` instead of `claude-sonnet-5`:
  the `default_model` `ListAgentModelsRequest` reports for it, and the model a run uses when none is
  chosen. A chosen model, even one equal to the current default, is now stored and kept when the
  default changes, and switching back to the default no longer reverts on restart.
