- Added a beta "Voice chat" feature. Turn it on under Beta settings, save an ElevenLabs, OpenAI or xAI API
  key as a secret, and a microphone button in the chat panel lets you talk to the agent and hear it answer.
  Voice chat uses your own provider key, or your Google login when the provider is Google Cloud.
  The conversation is saved to the thread when you hang up.
  The voice agent does quick steps on your flow itself, such as creating a node or setting a parameter,
  and hands bigger requests and anything that matches one of your skills to the chat agent. That agent has
  the same tools, MCP servers, skills and personalization text as the text chat, and runs on the model
  chosen for the chat.
