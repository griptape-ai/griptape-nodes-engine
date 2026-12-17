# Running a Library on a Remote Engine Through Griptape Cloud

This guide sets up a second computer, such as a Windows machine with a large GPU, to run one library's nodes for you. You keep working in Griptape Nodes Desktop on your own computer, and the two engines connect through Griptape Cloud, so they don't need to reach each other over your network. The examples use the Diffusion Library, but the steps are the same for any library whose nodes run in a worker.

Your own computer is the **workstation** and the other one is the **remote computer**. [Running Nodes on Another Computer](run_nodes_on_another_computer.md) explains how this works and what each setting does. This page is the order to do it in.

```mermaid
flowchart LR
    subgraph WS["Workstation"]
        D["Griptape Nodes Desktop<br/>editor and engine"]
        WC[("Hugging Face cache")]
    end
    subgraph GC["Griptape Cloud"]
        R["Engine registry<br/>and relay"]
    end
    subgraph RC["Remote computer"]
        E["gtn engine"]
        W["Library worker"]
        RCache[("Hugging Face cache")]
    end
    S[("Shared storage<br/>workspace and projects")]

    D -- "library's nodes, results" --- R
    R --- E
    E -- starts --> W
    D -. checks models .-> WC
    W -. loads models .-> RCache
    D --- S
    W --- S
```

Your workstation sends the library's nodes through Griptape Cloud to the remote engine, which runs them in a worker. Each computer reads models from its own cache and files from the shared workspace.

Before you start, put the workspace both computers will use on shared storage, such as a network drive, and make sure both can open it. Files never travel between the engines.

## On the remote computer

### 1. Install Griptape Nodes from the command line

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then:

```bash
uv tool install griptape-nodes
```

Install the same version of Griptape Nodes that your workstation runs. Run the remote engine with `gtn`, not under Griptape Nodes Desktop. Desktop sets the engine's connection settings itself every time it starts the engine, and those override your config files, so settings you make for the remote engine would be ignored.

### 2. Sign in to the same organization as your workstation

The two engines find each other only within one Griptape Cloud organization, so the remote engine's credential has to belong to the organization your workstation uses. When you sign in to Desktop with your Griptape account, that's the organization selected in Desktop. Any API key from that organization works; it doesn't have to be the key Desktop uses. If your workstation runs on a Griptape Nodes license, give the remote engine a license as well.

With an API key, set it and the shared workspace in one command:

```bash
gtn init --no-interactive --api-key <your-api-key> --workspace-directory <path-to-shared-workspace>
```

With a license, run `gtn init --no-interactive --workspace-directory <path-to-shared-workspace>`, then set `GRIPTAPE_NODES_LICENSE` to your license key in the environment the remote engine starts in.

The remote engine also has to know every project you'll use with the library, because its worker switches to whichever project your workstation has open, including after you switch projects. If a project's `griptape-nodes-project.yml` is in the shared workspace folder itself, the command above covers it. For any other projects, list them, or a folder that contains them, under `projects_to_register` in the remote engine's config file, using paths as the remote computer sees them. `gtn config list` shows which file that is:

```json
{
  "projects_to_register": ["<path-to-shared-projects-folder>"]
}
```

If a project has a parent project, register the parent as well.

### 3. Install the library and download its models

```bash
gtn libraries download https://github.com/griptape-ai/griptape-nodes-library-diffusers
gtn models download <hugging-face-model-id>
```

Use the same library version as your workstation. Download every model your workflows use; `gtn models list` shows what's in the remote computer's Hugging Face cache. The remote engine loads models only from that cache and never downloads them while a workflow runs. Your workstation needs the models too; see [step 8](#8-download-the-same-models).

### 4. Leave the connection settings at their defaults

Through Griptape Cloud, the remote engine needs no transport settings. Its `websocket_api` transport is on by default whenever it has a credential, and `transports.websocket_direct.advertise_url` must stay unset. If `advertise_url` is set, your workstation tries to connect to it directly instead of through Griptape Cloud.

If you do change transport settings on either computer, put them in that computer's own config file, usually `~/.config/griptape_nodes/griptape_nodes_config.json`; `gtn config list` shows where it is. A config file in a shared project is read by both computers while the project is open, and it [overrides each computer's own](configuration.md#configuration-loading).

### 5. Copy the remote engine's ID

`gtn self info` prints a full report about the engine, and loads its libraries first, so it takes a moment. To get just the ID:

```bash
# macOS and Linux
gtn self info | grep "Engine ID"
```

```powershell
# PowerShell: print the line
gtn self info | Select-String "Engine ID"
# PowerShell: copy only the ID to the clipboard
(gtn self info | Select-String "Engine ID").Line.Split(":")[1].Trim() | Set-Clipboard
```

```bat
:: Command Prompt
gtn self info | findstr /C:"Engine ID"
```

The ID stays the same when the engine restarts.

### 6. Start the engine and leave it running

```bash
gtn
```

Start the remote engine before Desktop, and leave it running whenever your workstation runs the library's nodes. If it wasn't running when Desktop started, click **Refresh Libraries** in the editor once it is.

## On the workstation

### 7. Sign in to Desktop

Open Griptape Nodes Desktop and sign in, or activate it with a license, in the organization you used in [step 2](#2-sign-in-to-the-same-organization-as-your-workstation). Desktop connects its engine to Griptape Cloud on its own; you don't change any connection settings here. Install the same library at the same version.

### 8. Download the same models

Your workstation checks a node's model before it sends the node to the remote computer, and it checks its own Hugging Face cache. If the model isn't there, the node fails on your workstation with "Model '...' not found in available models!" or "not in the local HF cache", and nothing reaches the remote computer. The **Model Management** window and the nodes' model lists also show your workstation's cache.

So download each model on both computers. Or point both at one cache on shared storage by setting `HF_HOME` to the same folder on each, as described in [Use a shared or managed cache](integrations/hugging_face.md#use-a-shared-or-managed-cache).

### 9. Send the library to the remote engine

Add the library to `distributed_execution.library_engines` in a `griptape_nodes_config.json`, paired with the ID from step 5:

```json
{
  "distributed_execution": {
    "library_engines": {
      "Griptape Modular Diffusion Nodes Library": "3f2c8e1a-5b7d-4c9e-a0f1-2b3c4d5e6f70"
    }
  }
}
```

The library name must match the editor's Libraries list exactly. A name that matches no loaded library is ignored without an error, and the library runs on your workstation.

Put the setting in your workstation's own config file. Desktop keeps its engine's config in its own app data folder, not in `~/.config/griptape_nodes`:

- macOS: `~/Library/Application Support/Griptape Nodes/xdg_config_home/griptape_nodes/griptape_nodes_config.json`
- Windows: `%APPDATA%\Griptape Nodes\xdg_config_home\griptape_nodes\griptape_nodes_config.json`
- Linux: `~/.config/Griptape Nodes/xdg_config_home/griptape_nodes/griptape_nodes_config.json`

To share it through a project instead, put it in the `griptape_nodes_config.json` next to the project's `griptape-nodes-project.yml`. Both engines read that file while the project is open, and the remote computer sees its own ID there and runs the library itself. Without an open project, neither engine reads a config file in the workspace. Keep transport settings out of a shared file, as in step 4.

### 10. Refresh the libraries and check it works

Click **Refresh Libraries** in the editor, or restart Desktop. Your workstation's engine log then shows a line like:

```text
Asking 3f2c8e1a-5b7d-4c9e-a0f1-2b3c4d5e6f70 to start worker ... for library 'Griptape Modular Diffusion Nodes Library'.
```

Run a workflow that uses the library. Its nodes run on the remote computer, and the results, progress and previews show up in your editor. The first node waits while the remote computer loads the library, which can take a while for a library as large as Diffusers.

If that line doesn't appear, the library runs on your workstation: check the library name and which config file the setting is in, as described in step 9.

If a node fails, look up its message in [Troubleshooting](run_nodes_on_another_computer.md#troubleshooting).
