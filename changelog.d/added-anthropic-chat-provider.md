- Agent Settings → Add Provider offers Anthropic: paste an Anthropic API key and pick from the models
  your key can use, with no base URL to enter. Chat talks to the Anthropic Messages API directly,
  and model policy rules scoped to Anthropic or a Claude family apply to it as they do to Claude
  through Griptape Cloud. Failed model discovery now shows the URL that was actually requested.
  [#6540](https://github.com/griptape-ai/griptape-nodes-engine/issues/6540)
