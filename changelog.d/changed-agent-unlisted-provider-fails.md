- A chat run, resume, or `ConfigureAgentRequest` that names a chat provider not in the current
  `agent.providers` list now fails, naming the provider, instead of silently running on Griptape
  Cloud with that provider's model name.
