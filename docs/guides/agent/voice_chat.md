# Voice Chat (Beta)

Voice chat lets you talk to the agent with your microphone and hear it answer out loud. It is a [beta feature](../editor/beta_features.md), so it is off until you turn it on.

## What you need

- A microphone and headphones. Use headphones, or the agent hears its own voice and interrupts itself.
- An API key from a voice provider, or a Google Cloud login. Voice chat connects to the provider directly, so it is billed to your account with them and not to Griptape Cloud.

| Provider     | Secret name           | Where to get a key                                                          |
| ------------ | --------------------- | --------------------------------------------------------------------------- |
| ElevenLabs   | `ELEVEN_LABS_API_KEY` | Your ElevenLabs profile, under **API Keys**                                 |
| OpenAI       | `OPENAI_API_KEY`      | The API keys page of your OpenAI platform account                           |
| xAI (Grok)   | `GROK_API_KEY`        | The [xAI console](https://console.x.ai), as described in the Grok key guide |
| Google Cloud | None                  | Your Google login, as described in [Use Google Cloud](#use-google-cloud)    |

An ElevenLabs key must be unrestricted or allowed to use realtime voice. The ElevenLabs and xAI secrets have the same names the ElevenLabs and Grok nodes use, so a key you already saved for them works here. See [How to get and use an xAI Grok API key](../integrations/grok.md) for the xAI steps.

## Turn it on

1. Open **Settings → All Settings → Beta Features** and turn on **Voice chat**.
1. Open **Settings → API Keys & Secrets** and save your provider's key under the secret name in the table above.
1. In the chat settings, turn on **Voice chat** and choose your provider.
1. For Google Cloud, follow [Use Google Cloud](#use-google-cloud) instead of saving a key.
1. For ElevenLabs, optionally choose a **Voice model**. **Mini** answers faster and costs less. **Max** thinks before it answers, which helps with multi-step requests and tools, and costs more per minute. The default is Mini.
1. Optionally, choose **Interruption sensitivity**. It sets how easily your voice stops the agent mid-sentence. **Low** waits for about half a second of clear speech, which helps if the microphone picks up typing. **High** stops the agent at the first sound.
1. Optionally, pick a **Voice**. For ElevenLabs, search your voices or use a voice name or the ID of any voice in your account, including a cloned voice. For OpenAI, use a voice name such as `alloy`. For xAI, the default voice is `eve`, and you can type the ID of a custom voice you created with xAI. For Google Cloud, use a Gemini voice name such as `Puck`. Leave it empty for the provider's default voice. Each provider remembers its own voice and model, so switching providers doesn't lose your choices.

A microphone button now appears next to the message box in the chat panel.

## Use Google Cloud

Google Cloud runs Gemini Live on Vertex AI. It needs no API key. It signs in with the Google login on your computer, so a computer already set up for Google Cloud works as it is.

1. Install the [Google Cloud CLI](https://cloud.google.com/sdk/docs/install) and run `gcloud auth application-default login` in a terminal. Sign in with the Google account that can use your project.
1. In the Google Cloud console, check that the **Vertex AI API** is turned on for your project and that billing is enabled.
1. In the chat settings, choose **Google Cloud** as the provider.
1. Enter your project ID in **Google Cloud project**, unless it is the project your login or the `GOOGLE_CLOUD_PROJECT` environment variable already names. Change **Google Cloud region** only if you want a region other than `us-central1`.

In the **Voice** list, press the play button beside a voice to hear it. Google has no ready-made samples, so the engine asks Gemini's text-to-speech model for a short one. The first press of each voice takes a few seconds and costs a small fraction of a cent. The engine saves each sample on this computer, so a voice is only generated once.

The default model is Gemini 3.8 Live. The **Voice model** setting also offers Gemini Live 2.5 Flash (native audio). Both are listed for `us-central1`. Some regions, such as `global`, have only the second.

## Talk to the agent

1. Press the microphone button. The first time, your browser or computer asks to allow the microphone.
1. Start talking. What you say and what the agent says appear in the conversation as you go. The message box shows a label and an animated curve. The curve follows your voice while you talk and the agent's while it speaks. **Thinking** appears while the agent works on your request, and **Waiting for your approval** appears while a tool call needs your answer.
1. Interrupt the agent whenever you like. It stops talking and listens.
1. Press the button again to hang up.

An ElevenLabs call ends on its own after 30 minutes. Press the microphone to start another, and the agent still has the conversation so far from the thread. When you hang up, the conversation is saved to the thread as ordinary messages, so you can read it later or continue it by typing. If you reload or close the editor during a call, the engine notices the missing microphone audio and ends the call about 15 seconds later, saving the conversation the same way.

## What the agent can do by voice

The voice agent works on your flow in two ways. For a quick step it calls the engine's tools itself: looking at your flow, creating or deleting a node, connecting or disconnecting two nodes, reading or setting a parameter, running the flow, moving or resizing a node, and framing or selecting nodes. It knows the node types you can create and your current flow, including where each node sits and how big it is, so these steps happen right away. A node it creates goes to the right of the node it connects to, so new nodes don't pile up on top of each other.

For anything bigger, it says what it is about to do and hands your request to the chat agent. The chat agent runs on the model chosen for the chat and has everything it has in text chat: every engine tool, the MCP servers you have switched on for the chat, your [skills](./skills.md), and the personalization text you set in Agent Settings. The voice agent uses the chat agent when your request matches a skill, takes several steps, needs an MCP server, asks about a library, or when a quick step failed twice. The voice agent knows the name and description of each skill in your workspace, so a request that matches one is handed over with the skill named, and the chat agent loads it. A skill you add to your workspace shows up the next time you start a call.

What either agent does shows up as tool cards in the conversation, and it is saved to the thread like a typed message. A request handed to the chat agent takes as long as the same message would in text chat. To keep that wait short, the chat agent reads only the last few messages of the thread, plus your current flow. Name the nodes or details a request depends on if you talked about them a while ago.

A tool that needs your [approval](./approvals.md) shows the same approval card in the chat as in a text reply. The agent says it is waiting, and carries on when you choose **Approve once**, **Approve for conversation** or **Deny**. Tools you already chose to **Approve for conversation** run without asking. If you hang up before answering, the waiting tool calls are denied.

The agent also hears the conversation so far, in text, when a call starts. It does not see images or earlier tool results from the thread. It knows you attached an image, but it can't see it, so describe the picture out loud or ask about it in a typed message after the call. If you have a Griptape Cloud key saved, the voice agent can also generate images, the same as in text chat.

## If it doesn't work

| What you see                              | What to do                                                                                                                                               |
| ----------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| "no API key was found"                    | Save your provider's key under **Settings → API Keys & Secrets** with the exact secret name above.                                                       |
| "refused the API key"                     | The key is wrong or restricted. Create a new unrestricted key and save it again.                                                                         |
| "could not find a Google login"           | Run `gcloud auth application-default login` in a terminal, then try again. Run it again if Google Cloud says it no longer accepts your login.            |
| "does not know which project to use"      | Enter your project ID in **Google Cloud project** in the chat settings.                                                                                  |
| "refused the call" from Google Cloud      | Turn on the Vertex AI API and billing for the project, and check that your Google login may use it.                                                      |
| "already replying or talking"             | Wait for the agent to finish its reply, or stop it, then press the microphone again. After a page reload, wait about 15 seconds for the old call to end. |
| The agent says it is waiting for approval | Look in the chat for the approval card and answer it. The agent continues once you do.                                                                   |
| The agent never hears you                 | Allow microphone access for the editor in your browser or system privacy settings.                                                                       |
