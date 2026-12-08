# Running a Fully Local Pipeline

You can build workflows where every model runs on your own machine: a local LLM for text and the Diffusion Library for images and video. Prompts, generated images and workflows then stay on that machine. This page walks through the setup in order and links to the page that covers each step in detail.

## What stays online

Griptape Nodes needs a license session while it runs. It gets one from Griptape Cloud, or from your studio's [Admin Server](../enterprise/admin_server.md), at startup and renews it periodically. No workflow content is part of that exchange. [What talks to Griptape Cloud](../architecture.md#what-talks-to-griptape-cloud) lists everything that does.

Setup also needs the internet: installing a library, its Python packages and each model is a download. Once those are on the machine, you can block further downloads, as described in [Cut the network after setup](#cut-the-network-after-setup).

## 1. Run the editor on your machine

If you use Griptape Nodes Desktop, this is already done: the desktop app runs the editor on your machine and connects it straight to the engine.

If you run the engine with `gtn`, follow [Running the Editor Locally](local_editor.md). Otherwise the editor loads from `nodes.griptape.ai` and its events pass through Griptape Cloud.

## 2. Set up a local LLM

Install [Ollama](agent/providers/ollama.md) or [LM Studio](agent/providers/lm_studio.md), download a model in it, and add it as a provider under **Settings → Agent Settings**. Both pages walk through it.

The Agent sidebar starts out on Griptape Cloud, which sends your messages to a hosted model. Pick a model under your Ollama or LM Studio provider in its **Model** dropdown to keep them local. In a workflow, set the Agent node's `provider` parameter the same way.

## 3. Install the Diffusion Library

The [Diffusion Library](../libraries/diffusers/index.md) runs image and video models with Hugging Face Diffusers. It needs an NVIDIA graphics card (CUDA) or an Apple silicon Mac (MPS).

1. Open **Manage → Library Management**.
1. Click **Add Library** and paste `https://github.com/griptape-ai/griptape-nodes-library-diffusers`.
1. Click **Install**.

The first install downloads PyTorch and the rest of the library's dependencies, which takes a while.

## 4. Make your first image

Open the **Text2Image** template. Its Build Pipeline node shows an **Open Model Manager to Download** button until the model is on your disk. Click it, wait for the download, type a prompt and run the workflow. [Text2Image](../libraries/diffusers/workflows/Text2Image.md) explains each node in it.

Some models, such as FLUX.1 dev, are gated: you accept their terms on Hugging Face and add an `HF_TOKEN` before Model Manager can download them. See [Hugging Face and Diffusers](../libraries/diffusers/guides/hugging-face-and-diffusers.md).

## 5. Fit the model to your graphics card

Image and video models are large, and the most common failure is running out of graphics card memory. The [Estimate Pipeline Memory](../libraries/diffusers/nodes/PipelineMemoryEstimateNode.md) node tells you how much a run needs before you start it.

If a model doesn't fit, Build Pipeline has settings that trade speed or quality for memory, such as quantization, fp8 casting and CPU offload. What works depends on your hardware, and NVIDIA cards and Macs behave differently. [Memory settings](../libraries/diffusers/guides/how-pipelines-work.md#memory-settings) explains each setting and gives starting points for both. It also explains why using the Advanced Media Library in the same session can run you out of memory.

## Cut the network after setup

With your models downloaded, set `HF_HUB_OFFLINE=1` before starting Griptape Nodes. Cached models keep working, and nothing more is fetched from Hugging Face. Model Manager can't search or download while it's set. [Block downloads](integrations/hugging_face.md#block-downloads) covers what else changes, and [Use a shared or managed cache](integrations/hugging_face.md#use-a-shared-or-managed-cache) covers keeping models on a network drive.

For a machine with no internet access at all, [Offline and Proxy Installs](../offline_and_proxy_installs.md#without-internet-access) explains how to bring libraries, packages and models onto it.

## Keeping a workflow local

A workflow is only as local as its nodes. Nodes that call a hosted provider, such as OpenAI or Griptape Cloud, send their inputs to that provider wherever the editor runs. Use Diffusion Library nodes for images and video, and Agent nodes set to Ollama or LM Studio for text.

Build Pipeline loads models only from Hugging Face repos in the Diffusers format, so a single `.safetensors` checkpoint from a model site won't load as a whole model. [Hugging Face and Diffusers](../libraries/diffusers/guides/hugging-face-and-diffusers.md#how-the-two-fit-together) explains the format and what to do instead.
