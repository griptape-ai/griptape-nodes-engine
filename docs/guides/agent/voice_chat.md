# Voice Chat (Beta)

Voice chat lets you talk to the agent with your microphone and hear it answer out loud. It is a [beta feature](../configuration.md), so it is off until you turn it on.

## What you need

- A microphone and headphones. Use headphones, or the agent hears its own voice and interrupts itself.
- An API key from a voice provider. Voice chat connects to the provider directly with your own key, so it is billed to your account with them and not to Griptape Cloud.

| Provider   | Secret name           | Where to get a key                                |
| ---------- | --------------------- | ------------------------------------------------- |
| ElevenLabs | `ELEVEN_LABS_API_KEY` | Your ElevenLabs profile, under **API Keys**       |
| OpenAI     | `OPENAI_API_KEY`      | The API keys page of your OpenAI platform account |

An ElevenLabs key must be unrestricted or allowed to use realtime voice. The ElevenLabs secret has the same name the ElevenLabs nodes use, so a key you already saved for them works here.

## Turn it on

1. Open **Settings → Beta** and turn on **Voice chat**.
1. Open **Settings → Secrets** and save your provider's key under the secret name in the table above.
1. In the chat settings, turn on **Voice chat** and choose your provider.
1. For ElevenLabs, optionally choose a **Voice model**. **Mini** answers faster and costs less. **Max** thinks before it answers, which helps with multi-step requests and tools, and costs more per minute. The default is Mini.
1. Optionally, choose **Interruption sensitivity**. It sets how easily your voice stops the agent mid-sentence. **Low** waits for about half a second of clear speech, which helps if the microphone picks up typing. **High** stops the agent at the first sound.
1. Optionally, pick a **Voice**. For ElevenLabs, search your voices or use a voice name or the ID of any voice in your account, including a cloned voice. For OpenAI, use a voice name such as `alloy`. Leave it empty for the provider's default voice. Each provider remembers its own voice and model, so switching providers doesn't lose your choices.

A microphone button now appears next to the message box in the chat panel.

## Use a speech server you run yourself

Choose **Local server** as the provider to connect to a speech server on your own computer or network instead of a paid service. This is experimental. The server has to speak OpenAI's realtime protocol, as [Hugging Face speech-to-speech](https://github.com/huggingface/speech-to-speech) does on a Mac, or [vLLM-Omni](https://docs.vllm.ai/projects/vllm-omni/en/latest/serving/realtime_openai_duplex_api/) on a GPU machine.

1. Start the server and note the address it prints. For Hugging Face speech-to-speech on a Mac, install it with `pip install speech-to-speech` in a Python 3.11 environment, then run `speech-to-speech serve --mac-optimal-settings`. It listens on `ws://127.0.0.1:8765/v1/realtime`. The first start downloads the speech models.
1. In the chat settings, leave **Server address** empty to use `http://127.0.0.1:8765/v1`, where Hugging Face speech-to-speech listens. For another server, enter its address. You can paste it as printed, or use the form `http://127.0.0.1:8765/v1`.
1. If the server serves a specific model, such as vLLM-Omni, enter its name under **Voice model**. Many servers ignore it.
1. If the server needs a key, save it under **Settings → Secrets** as `LOCAL_VOICE_API_KEY`. Most local servers need none.
1. Optionally, type the **Voice** name the server expects. Voice chat can't list a local server's voices.

The server decides when you have stopped talking. **Interruption sensitivity** still sets how easily your voice stops the agent. Whether the agent can use tools depends on the server and the model it runs, and a small model often struggles with them.

## Talk to the agent

1. Press the microphone button. The first time, your browser or computer asks to allow the microphone.
1. Start talking. What you say and what the agent says appear in the conversation as you go. The message box shows a label and an animated curve. The curve follows your voice while you talk and the agent's while it speaks. **Thinking** appears while the agent works on your request, and **Waiting for your approval** appears while a tool call needs your answer.
1. Interrupt the agent whenever you like. It stops talking and listens.
1. Press the button again to hang up.

An ElevenLabs call ends on its own after 30 minutes. Press the microphone to start another, and the agent still has the conversation so far from the thread. When you hang up, the conversation is saved to the thread as ordinary messages, so you can read it later or continue it by typing.

## What the agent can do by voice

The agent can use the same tools as in text chat: the engine's own tools, such as looking at your flow or listing node types, and the MCP servers you have switched on for the chat. A tool that needs your [approval](./approvals.md) shows the same approval card in the chat as in a text reply. The agent says it is waiting, and carries on when you choose **Approve once**, **Approve for conversation** or **Deny**. Tools you already chose to **Approve for conversation** run without asking.

The agent also hears the conversation so far, in text, when a call starts. It does not see images or earlier tool results from the thread. It follows the personalization text you set in Agent Settings, as the text chat does. It can load your [skills](./skills.md) and, if you have a Griptape Cloud key saved, generate images, the same as in text chat.

## If it doesn't work

| What you see                              | What to do                                                                                       |
| ----------------------------------------- | ------------------------------------------------------------------------------------------------ |
| "no API key was found"                    | Save your provider's key under **Settings → Secrets** with the exact secret name above.          |
| "did not start a voice session"           | Check that the local server is running and that **Server address** and **Voice model** match it. |
| "refused the API key"                     | The key is wrong or restricted. Create a new unrestricted key and save it again.                 |
| "already replying or talking"             | Wait for the agent to finish its reply, or stop it, then press the microphone again.             |
| The agent says it is waiting for approval | Look in the chat for the approval card and answer it. The agent continues once you do.           |
| The agent never hears you                 | Allow microphone access for the editor in your browser or system privacy settings.               |
