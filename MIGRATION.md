# Unreleased

## `websocket_direct` and `http_direct` need a credential

Affects custom `websocket_direct` or `http_direct` clients — scripts, DCC panels, dashboards,
farm hooks — that connect with no credential. The editor and Griptape Nodes Desktop aren't
affected; they send one automatically.

A connection with no credential now fails. `http_direct` refuses it with `401 Unauthorized`.
`websocket_direct` accepts the upgrade, then closes the connection with code `4401` unless its
first frame, within 5 seconds, is an `authenticate` frame with a valid credential. A wrong
credential in the `Authorization` header is refused before any WebSocket opens, with an HTTP `401`,
or `403` for a connect grant that has expired or is for another engine or organization. A connect
grant the engine can't check yet (for example, before it has registered with Griptape Cloud) closes
the WebSocket with `1013` instead — try the connection again — or answers `403` over HTTP.

Get a token from the editor's **Settings > MCP Servers > Connect Other Apps**, or, when Griptape
Nodes Desktop runs the engine, from its own **Settings > Engine Access Token**. Then send it:

- A client outside a browser (a script, a DCC panel): add an `Authorization: Bearer <token>`
    header to the WebSocket upgrade or the HTTP request.

- A browser connecting to `websocket_direct`: send the credential as the connection's first
    frame instead, since browsers can't set headers on a WebSocket upgrade:

    ```json
    {"type": "authenticate", "payload": {"credential": "<token>"}}
    ```

    A browser POSTing to `http_direct` sends the `Authorization` header like any other client.

See [Credentials](docs/guides/transports.md#credentials) for the full reference.

## `http_direct`'s allowed origins moved to `transport_allowed_origins`

Affects anyone who set `transports.http_direct.allowed_origins` in a `griptape_nodes_config.json`
file.

That key is gone. The replacement, `transport_allowed_origins`, is shared by `websocket_direct`,
`http_direct` and the engine's MCP server, and sits at the top level of the config file instead of nested under
`transports.http_direct`:

Before:

```json
{
    "transports": {
        "http_direct": {
            "enabled": true,
            "allowed_origins": ["https://dashboard.example.com"]
        }
    }
}
```

After:

```json
{
    "transports": {
        "http_direct": {"enabled": true}
    },
    "transport_allowed_origins": ["https://dashboard.example.com"]
}
```

Move the origin list to the new key. For `http_direct` this renames the setting, and also
narrows it: the app no longer trusts the editor's Vite dev-server origins (`http://localhost:5173`
and `:5174`) on the direct transports by default, so a page served from Vite that POSTs to
`http_direct` without an explicit entry now gets `403 Origin not allowed`. Add those origins to
`transport_allowed_origins` if you still need them. For `websocket_direct` the origin check
itself is new: before, the upgrade checked no `Origin` at all; now a browser page's upgrade is
refused with `403`, before any credential is checked, unless its origin is a Griptape Nodes
editor or listed in `transport_allowed_origins`. The browser sees this only as a failed
connection, with no `4401`. A client that sends no `Origin` header, such as a script or DCC
panel, is unaffected — only a browser page sends one.

## Thumbnail generator imports

Startup registers the built-in `Image` provider with the standard thumbnail backend for the
installed engine. Use `GeneratePreviewRequest` or `GeneratePreviewFromDefaultsRequest` with
`Image` for automatic selection.

For direct generator calls, import `PILThumbnailGenerator` from
`preview_generators.pil_thumbnail_generator` or `OpenImageIOThumbnailGenerator` from
`preview_generators.openimageio_thumbnail_generator`. Replace imports of
`PILThumbnailParameters` with `ThumbnailParameters` from `preview_generators.thumbnail_parameters`.
These modules live under `griptape_nodes.retained_mode.managers.artifact_providers.image`.

The generator's friendly name remains "Standard Thumbnail Generation", so existing preview
settings keep the same configuration key. OpenImageIO is optional: install
`griptape-nodes-engine[openimageio]` to prefer it, or use a plain engine installation for Pillow.
The engine logs the selected backend at startup. Pillow retains its existing format and
16-bit colour decoding limitations; PNG metadata injection still preserves encoded pixels.

## Flow and node context belongs to the caller

A request that names no flow acts on the workflow's top-level flow. It no longer acts on a flow an
earlier request made current, because requests can't make a flow or node current anymore.

**Request API clients.** `set_as_new_context` on `CreateFlowRequest` and `CreateNodeRequest` is
ignored. Name the flow or node on the requests that follow:

```python
# Before
handle_request(CreateFlowRequest(parent_flow_name=None, flow_name="inner", set_as_new_context=True))
handle_request(CreateNodeRequest(node_type="Agent"))

# After
handle_request(CreateFlowRequest(parent_flow_name=None, flow_name="inner"))
handle_request(CreateNodeRequest(node_type="Agent", override_parent_flow_name="inner"))
```

`DeserializeFlowFromCommandsRequest` no longer takes `pop_flow_context_after`. Drop the argument;
the request leaves the current flow as it found it.

**Library authors and scripts.** `ContextManager` keeps its `with` blocks and drops the calls that
push and pop by hand. A block applies to the code inside it and to tasks started there, not to other
requests running at the same time:

```python
# Before
context_manager.push_flow(flow)
GriptapeNodes.handle_request(CreateNodeRequest(node_type="Agent"))
context_manager.pop_flow()

# After
with GriptapeNodes.ContextManager().flow(flow):
    GriptapeNodes.handle_request(CreateNodeRequest(node_type="Agent"))
```

`push_flow`, `pop_flow`, `push_node`, `pop_node`, `push_element`, `pop_element`, `element()`,
`has_current_element` and `get_current_element` are gone. Nothing in the engine read the element
context.

**Saved workflow files.** No change needed. Files saved by earlier versions still open and run.
Newly saved files no longer include the `_ensure_workflow_context` function.

## Execution events name their workflow in `open_workflow_id`

**Request API clients.** `ExecutionEvent` and streamed `ProgressEvent` carried the open workflow
they belong to in `workflow_id` in 0.107.0 and 0.108.0. They now carry it in `open_workflow_id`,
the same field a result's envelope uses. Read `open_workflow_id` instead. `workflow_id` is no
longer sent on these events. `open_workflow_id` is `null` for an event that belongs to no
workflow, as `workflow_id` was.

## `worker.heartbeat_startup_grace_s` is now `worker.library_load_timeout_s`

Rename the key in any config file or environment that sets it; the environment variable is
`GTN_CONFIG_WORKER__LIBRARY_LOAD_TIMEOUT_S`. The old name is not read, so a setting left behind
silently reverts to the 600 second default.

What the value bounds is unchanged: how long a worker may take to load its library, covering a node
waiting for its library's worker and a project switch waiting for each worker to adopt it. It no
longer delays heartbeat enforcement, which is what the old name suggested. `worker.heartbeat_timeout_s` and `worker.heartbeat_interval_s` own that.

## Libraries no longer choose a worker

Where a library's nodes execute now follows from its dependencies. A library that declared
`SuggestedWorkerMode(WORKER)`, or that a user set to "Isolated" through `worker_mode_override`, used
to be hosted whole in a worker process. It now loads into the engine process like any other
library, and its `pip_dependencies` install into `<library>/.venv`, which sits on the engine's own
import path. Packages that conflict with the engine's now conflict in that process.

**Library authors.** Move the packages that need isolation into `pip_dependencies_exec`, under
`metadata.dependencies` in `griptape-nodes-library.json`:

```json
"dependencies": {
  "pip_dependencies": ["pillow"],
  "pip_dependencies_exec": ["torch", "diffusers"]
}
```

The library's nodes still load in the engine, so the editor gets their real traits, converters,
and validators. Only `process`/`aprocess` runs in a worker, against `<library>/.venv-exec`, which is
resolved over both sets. A node module must stay importable without the execution set, so import
those packages inside `process`. See
[How to declare execution dependencies](docs/development/custom_nodes/node_isolation_with_workers.md#how-to-declare-execution-dependencies).

`WorkerModeCompatibility`, `SuggestedWorkerMode`, and the `worker_mode_override` key in
`libraries_to_register` still parse, so neither old manifests nor old config files fail to load.
They have no effect. While a library still asks for a worker and declares no
`pip_dependencies_exec`, loading it logs one INFO line saying so.

**Also removed:**

- The `WORKER_DELEGATED` and `WORKER_PENDING` library lifecycle states.
- `requires_worker` on a library's diagnostics.
- `node_schemas` on `ReportLibraryLoadedRequest`, with the `WorkerNodeSchema` and
    `WorkerParameterSchema` payloads it carried.
- The strict-mode rules `reentrant-bus-in-init`, `parameter-behaviors-dropped-in-schema`,
    `connection-hooks-inert-on-worker`, and `value-hooks-execute-only-on-worker`, and the
    `LOAD_PROBE` scope kind. `parameter-mutation-during-aprocess` is the only rule left.
- The fitness problems reporting that request handlers and post-dispatch hooks are unsupported in an
    isolated library. Both now work in every library.

## Managers no longer have ambient-workflow request methods

**Library authors.** `NodeManager.on_get_parameter_value_request`, `on_set_parameter_value_request`
and `on_remove_parameter_from_node_request`, and `FlowManager.on_get_top_level_flow_request`,
`on_list_nodes_in_flow_request`, `on_create_connection_request`, `on_delete_connection_request` and
`on_start_local_subflow_request`, used to take only a request and act on the open workflow. Those
names now belong to the handlers the engine dispatches requests to, which require the workflow as a
second argument. Don't call them, even with a workflow: calling a handler directly skips dispatch,
including its hooks and result broadcast. Send the request instead:

```python
# Before
result = GriptapeNodes.NodeManager().on_get_parameter_value_request(request)

# After
result = GriptapeNodes.handle_request(request)
```

From a node's `process()` or `aprocess()`, or a thread they start, send it through the node's
workflow with `self.workflow.handle_request(request)`, or `await self.workflow.ahandle_request(request)`
in async code. `self.workflow` is `None` until the node is added to a workflow, so don't send
requests from a node's `__init__`.

The two-argument `on_<name>_request_in_workflow` names are gone, renamed to the bare
`on_<name>_request` names with the same arguments. For example,
`on_set_parameter_value_request_in_workflow(request, workflow)` is now
`on_set_parameter_value_request(request, workflow)`. They are dispatch handlers too, so send the
request rather than call them.

## Requests that act on a workflow must name it

**Everyone sending requests.** A request that acts on a workflow, such as `CreateNodeRequest` or
`SaveWorkflowRequest`, used to act on the only open workflow when it named none. It now fails with
`WorkflowNotNamedResultFailure`, even with one workflow open. Send `open_workflow_id` on the request
envelope, or the `X-Griptape-Workflow-Id` header from an MCP client.

**Library authors.** `GriptapeNodes.handle_request(...)` from `process()`, `aprocess()` and the code
they call acts on the node's workflow, as before. From a thread or thread pool you start yourself,
it acts on no workflow. Send through the node's workflow, or start the thread in a copy of the
node's context:

```python
# Before
result = GriptapeNodes.handle_request(request)

# After
result = self.workflow.handle_request(request)
```

The `GriptapeNodes` manager methods that read the current workflow, such as `ContextManager`,
`ObjectManager` lookups, `FlowManager.get_flow_by_name`, `NodeManager.get_node_by_name`,
`StaticFilesManager.save_static_file` and `WorkflowManager.extract_workflow_shape`, find the
workflow the same way. On such a thread they find none.

**Saved workflow files.** `python workflow.py` and the files `ContextManager.push_workflow` opens
need no change: `push_workflow` now binds the workflow it opens, so the calls after it act on that
workflow, and `pop_workflow` ends the binding.

**Library authors.** `WorkflowNotNamedError` is removed from `griptape_nodes.retained_mode.runtime.binding`.
Drop any import or `except` that names it.

## Parameter values keep their type

**Library authors.** A field of your own request, result, or event payload that holds parameter
values must be annotated `Value`. A field typed `Any` that holds a griptape object, or any value
JSON can't represent, now fails to send:

```python
from griptape_nodes.serialization.values import Value


@dataclass
class ColorizeResultSuccess(ResultPayloadSuccess):
    image: Value  # was: Any
```

To make a class you own save, decorate it with `register_value_codec` and
give it `to_state()` and a `from_state()` classmethod. For a class you cannot edit, pass the
conversion functions from your library's `before_library_nodes_loaded`:

```python
import numpy as np

from griptape_nodes.exe_types.core_types import register_value_codec
from griptape_nodes.node_library.advanced_node_library import AdvancedNodeLibrary


@register_value_codec
class Palette:
    def __init__(self, colors: list[str]) -> None:
        self.colors = colors

    def to_state(self) -> dict:
        return {"colors": self.colors}

    @classmethod
    def from_state(cls, state: dict) -> "Palette":
        return cls(state["colors"])


class MyLibrary(AdvancedNodeLibrary):
    def before_library_nodes_loaded(self, library_data, library) -> None:
        register_value_codec(
            np.ndarray,
            to_state=lambda array: {"dtype": str(array.dtype), "shape": list(array.shape), "data": array.tobytes()},
            from_state=lambda state: np.frombuffer(state["data"], state["dtype"]).reshape(state["shape"]),
        )
```

## Events are serialized by converters

**Embedders and request API clients written in Python.** Events and payloads no longer have
wire-format serialization methods. Use the cattrs converters in
`griptape_nodes.retained_mode.events.converters` for the message's reader:

```python
from griptape_nodes.retained_mode.events import converters

converters.client.dumps(event)  # was: event.json()
converters.engine.unstructure(event)  # was: event.dict()
converters.engine.dumps(result)  # was: result.strict_json()
converters.engine.dumps_result(result).text  # was: result.failure_json(error)
converters.engine.dumps(payload)  # was: payload.to_json()
converters.engine.structure(data, EventResultSuccess)  # was: EventResultSuccess.from_dict(data)
```

`engine` preserves parameter types between engine processes; `client` writes plain JSON for
the editor and other clients. `dumps` raises `EventSerializationError` from `converters`.
Use `dumps_result(result).text` to send a failure when a result cannot be serialized.

`event.json()` and `event.dict()` raise `TypeError`.

## `serializable=False` outputs are held in their own process across a worker boundary

`Parameter(serializable=False)` has always kept a value out of saved workflow files. On an **output** it
now also means "hold this object in the process that produced it": when the value would cross a worker
process boundary, the engine keeps the object where it is and sends an opaque key in its place, and the
consuming node's read turns the key back into the object. This is how a library isolated in a worker hands
a pipeline or a latent tensor to its next node. See
[Passing Values That Cannot Be Serialized](docs/development/custom_nodes/passing_unserializable_values.md).

Nothing changes for a graph that stays in one process, for values that are already data, or for values on
a parameter that declares nothing: a string, a number or a dict of them on a declared parameter still
travels as itself, because a key would be unresolvable on the far side.

The cache belongs to the **worker**, not to a library. One worker can host several libraries, and they
share it: a co-hosted library handed a key can resolve it, because they genuinely share a process. Keys a
library chooses through `local_objects.put` are namespaced by that library inside the worker, so
co-tenants cannot collide. What an object cannot do is leave the process that built it.

A list or dictionary parameter is unaffected: declaring `serializable=False` on one still keeps it out of
saved workflows. It adds no holding, because a container builds its value from its children. Put the value
on an ordinary parameter marked `serializable=False` if you want it cached.

## Traits can save runtime state

A trait keeps its existing constructor. To persist runtime changes, implement `to_state()` and
`apply_state()`:

```python
class Threshold(Trait):
    def __init__(self, level: int = 5) -> None:
        super().__init__()
        self.level = level

    def to_state(self) -> dict[str, int]:
        return {"level": self.level}

    def apply_state(self, state: dict[str, int]) -> None:
        if "level" in state:
            self.level = state["level"]
```

The default methods save nothing, so existing traits remain compatible. State must contain plain
JSON-compatible values. The engine applies it to the trait the node already built, preserving
callbacks and other constructor wiring. For a parameter the node declares, only keys that differ
from what the node builds are saved, so changing a constructor default still reaches existing
workflows.

When the node does not build a saved trait, the engine builds it with `from_state()`, which passes
the state to the constructor. Override it when `to_state()` keys are not constructor arguments.
The state can hold only some keys, so fall back to defaults for missing ones.

## Branched workflows show a title instead of a file path

Branching a workflow used to set the new workflow's `metadata.name` — the human-readable display
name — to its registry key, which is derived from the file path. A branch of "Shot 010 Comp" saved
under `shots/sh010/` came back named `shots/sh010/comp_branch_1`, so anywhere the editor shows a
workflow title, a branch read as a path while its own source next to it read as a title.

A branch is now named after the workflow it came from:

|                 | before                      | after                                   |
| --------------- | --------------------------- | --------------------------------------- |
| registry key    | `shots/sh010/comp_branch_1` | `shots/sh010/comp_branch_1` (unchanged) |
| `metadata.name` | `shots/sh010/comp_branch_1` | `Shot 010 Comp (branch 1)`              |

Registry keys are unchanged, so anything that looks workflows up by name keeps working. Merging a
branch no longer overwrites its source's title, and resetting a branch no longer overwrites its own.

`BranchWorkflowRequest` takes an optional `branched_workflow_display_name` if you want to set the
label yourself:

```python
BranchWorkflowRequest(workflow_name="shots/sh010/comp", branched_workflow_display_name="Lighting Test")
```

**Workflows already on disk.** Files written by earlier versions still carry the path in their
header. The engine shows the readable name (just the file name, e.g. `comp_branch_1`) when it loads
one, and the header is rewritten the next time that workflow is saved. Nothing is rewritten during
load, so no files change until you save them. Only a display name that exactly equals its own
registry key is repaired — a title you deliberately wrote with a `/` in it is left alone.

## Agent streaming payloads carry `thread_id`

`AgentStreamEvent`, `AgentThinkingEvent`, `AgentToolCallEvent`, and `AgentToolResultEvent`
now require a `thread_id` naming the conversation they belong to. Execution events are
broadcast to every connected client, so a client with more than one chat surface open
previously had to assume a delta belonged to whichever turn it started last. The id
matches the `thread_id` on the `RunAgentResultSuccess` that ends the turn.

If your code constructs one of these payloads, add the thread id:

```python
AgentStreamEvent(thread_id=thread_id, token=token)
```

Consumers keep working unchanged; `thread_id` is a new field on the wire, not a rename.

## Test isolation for node library test suites

`GriptapeNodes` is no longer built by `SingletonMeta`. Its managers now live on an `Engine`
that is resolved per context, so clearing the metaclass cache no longer resets engine state.

If your library's test suite copied this repo's old isolation pattern:

```python
from griptape_nodes.utils.metaclasses import SingletonMeta

SingletonMeta._instances.clear()
```

replace it with:

```python
from griptape_nodes.retained_mode.engine import reset_root_engine

reset_root_engine()
```

This matters even though the old call still imports and runs: it silently stops resetting the
engine, so a patched `USER_CONFIG_PATH` or `ENV_VAR_PATH` set up per test no longer takes
effect after the first test touches the engine. Tests keep passing while reading config from a
previous test's temporary directory.

A test that needs an engine it can hold, rather than a reset between cases, can use
`engine_scope()` from the same module.

## `package_to_folder` reports where it put the workflow

`WorkflowPackager.package_to_folder` returned a `list[str]` of library paths. It now returns a
`PackagedBundle`:

```python
packaged = packager.package_to_folder(destination, workflow)
packaged.entrypoint_workflow_path  # Path, relative to the bundle root
packaged.library_paths  # tuple[Path, ...], relative to the bundle root
```

# v0.64.0

This guide documents the removal of deprecated nodes from Griptape Nodes libraries in version 0.64.0.

## Overview

Version 0.64.0 removes deprecated nodes that were previously marked for removal. These nodes have been replaced with more flexible and powerful alternatives, primarily the new Diffusion Pipeline Builder system.

### Affected Libraries

| Library                               | Version |
| ------------------------------------- | ------- |
| Griptape Nodes Library                | 0.64.0  |
| Griptape Nodes Advanced Media Library | 0.64.0  |

## Removed Nodes and Replacements

### Image Processing Nodes

| Display Name  | Replacement                                                                                                                                          |
| ------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- |
| Desaturate    | `Grayscale Image` from Griptape Nodes Library<br/>Location: `Image/Edit/Grayscale Image`<br/>[See details ↓](#for-image-processing-nodes)            |
| Gaussian Blur | `Gaussian Blur Image` from Griptape Nodes Library<br/>Location: `Image/Effects/Gaussian Blur Image`<br/>[See details ↓](#for-image-processing-nodes) |
| Rescale Image | `Rescale Image` from Griptape Nodes Library<br/>Location: `Image/Edit/Rescale Image`<br/>[See details ↓](#for-image-processing-nodes)                |

### Diffusion Pipeline Nodes

All diffusion pipeline nodes have been replaced with the **Diffusion Pipeline Builder** system, which provides a more flexible and composable approach to working with diffusion models.

**Replacement:** Use `Diffusion Pipeline Builder` + `Generate Image (Diffusion Pipeline)` nodes

**Documentation:** https://github.com/griptape-ai/griptape-nodes-library-advanced-media/blob/main/docs/nodes/diffusion/DiffusionPipelineBuilderNode.md

**[See migration details ↓](#for-diffusion-pipeline-nodes)**

#### Flux Family

| Display Name      | Category        |
| ----------------- | --------------- |
| Flux              | `image/flux`    |
| Flux Fill         | `image/flux`    |
| Flux Kontext      | `image/flux`    |
| Flux ICEdit       | `image/flux`    |
| Flux Post Upscale | `image/upscale` |

#### Flux ControlNet

| Display Name        | Category                |
| ------------------- | ----------------------- |
| Flux CN Union       | `image/flux/controlnet` |
| Flux CN Union Pro   | `image/flux/controlnet` |
| Flux CN Union Pro 2 | `image/flux/controlnet` |

#### Stable Diffusion Family

| Display Name                       | Category                                   |
| ---------------------------------- | ------------------------------------------ |
| Stable Diffusion                   | `image/stable_diffusion`                   |
| Stable Diffusion 3                 | `image/stable_diffusion_3`                 |
| Stable Diffusion Attend and Excite | `image/stable_diffusion_attend_and_excite` |
| Stable Diffusion DiffEdit          | `image/stable_diffusion_diffedit`          |

#### aMUSEd Family

| Display Name   | Category       |
| -------------- | -------------- |
| aMUSEd         | `image/amused` |
| aMUSEd Img2Img | `image/amused` |
| aMUSEd Inpaint | `image/amused` |

#### Video Generation

| Display Name | Category        |
| ------------ | --------------- |
| Allegro      | `video/allegro` |
| Wan T2V      | `video/wan`     |
| Wan I2V      | `video/wan`     |
| Wan V2V      | `video/wan`     |
| Wan VACE     | `video/wan`     |

#### Audio Generation

| Display Name | Category          |
| ------------ | ----------------- |
| AudioLDM     | `audio/audioldm`  |
| AudioLDM 2   | `audio/audioldm2` |

#### Other Pipelines

| Display Name | Category          |
| ------------ | ----------------- |
| Würstchen    | `image/würstchen` |

### Upscaling Nodes

| Display Name | Replacement                                                                                                                       |
| ------------ | --------------------------------------------------------------------------------------------------------------------------------- |
| SPAN Upscale | Use `Diffusion Pipeline Builder` + `Generate Image (Diffusion Pipeline)` nodes<br/>[See details ↓](#for-diffusion-pipeline-nodes) |

### LoRA Nodes

| Display Name   | Replacement                                                                                                                 |
| -------------- | --------------------------------------------------------------------------------------------------------------------------- |
| Flux LoRA File | `Load LoRA` from Griptape Nodes Advanced Media Library<br/>Location: `LoRAs/Load LoRA`<br/>[See details ↓](#for-lora-nodes) |

### Audio Nodes (from Griptape Nodes Library)

| Display Name            | Replacement                                                                                                                                         |
| ----------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------- |
| Eleven Music Generation | `Eleven Labs Music Generation` from Griptape Nodes Library<br/>Location: `Audio/Eleven Labs Music Generation`<br/>[See details ↓](#for-audio-nodes) |

## Removed Dependencies

The following Python package dependencies were removed from the Advanced Media Library:

- `beautifulsoup4`
- `protobuf` (duplicate entries consolidated)
- `sentencepiece`
- `torchaudio`
- `ftfy`

## Migration Steps

### For Image Processing Nodes

Replace deprecated nodes with these specific nodes from the main Griptape Nodes Library:

![Grayscale Image node](https://github.com/user-attachments/assets/e3799cb9-bb79-485a-8446-aca639b66aa7) ![Gaussian Blur Image node](https://github.com/user-attachments/assets/8a602390-bfd5-4452-873f-0f8e94cc292e) ![Rescale Image node](https://github.com/user-attachments/assets/925cb3e5-cda5-44b0-9132-99e74e98dda2)

1. **Desaturate** → Replace with **`Grayscale Image`**

    - Location: `Image/Edit/Grayscale Image`
    - Same functionality: converts color images to grayscale
    - Additional features: The new node provides more control over output format, allowing you to choose PNG, JPEG, or WEBP, and adjust quality levels

1. **Gaussian Blur** → Replace with **`Gaussian Blur Image`**

    - Location: `Image/Effects/Gaussian Blur Image`
    - Same functionality: applies gaussian blur with configurable radius
    - Additional features: The new node provides more control over output format, allowing you to choose PNG, JPEG, or WEBP, and adjust quality levels

1. **Rescale Image** → Replace with **`Rescale Image`**

    - Location: `Image/Edit/Rescale Image`
    - **Important:** The new Rescale Image node has changed significantly from the deprecated version
    - The old node used an `nx` scaling basis (scale by 2, 3, 4, etc.)
    - The new node offers multiple resize modes:
        - **percentage** - scales via a percentage basis. If the old node was set to 2, set the new one to 200%
        - **width** - allows you to set the target size for the width of the image. It will maintain aspect ratio for the height
        - **height** - allows you to set the target size for the height of the image. It will maintain aspect ratio for the width
        - **width and height** - allows you to specify both width and height, with options for how to fit the image:
            - **fit** - fits the image within the width and height, maintaining aspect ratio
            - **fill** - crops the image to fill the width and height
            - **stretch** - stretches the image to fit the width and height
    - Additional features: More control over output format (PNG, JPEG, or WEBP) and quality levels

    **Example resize modes:**

    ![Fit mode](https://github.com/user-attachments/assets/b3f6c9c7-f4ef-41bb-a9c8-4a52e0229511) ![Fill mode](https://github.com/user-attachments/assets/39249682-59c8-4ba6-a4dc-ac4dc7804a7a) ![Stretch mode](https://github.com/user-attachments/assets/ab3a14a2-ef5f-44a8-bddf-ec53ae01be3e)

The Grayscale Image and Gaussian Blur Image replacement nodes have equivalent functionality to their deprecated counterparts, with additional output format controls.

### For Diffusion Pipeline Nodes

1. Identify all deprecated diffusion pipeline nodes in your flows
1. Replace each with a combination of:
    - **Diffusion Pipeline Builder** node (configure your model and settings)
    - **Generate Image (Diffusion Pipeline)** node (run the generation)
1. Refer to the [Diffusion Pipeline documentation](https://github.com/griptape-ai/griptape-nodes-library-advanced-media/blob/main/docs/nodes/diffusion/DiffusionPipelineBuilderNode.md) for detailed examples
1. The new system offers more flexibility with:
    - Composable pipeline components
    - Reusable pipeline configurations
    - Better control over model loading and optimization

### For LoRA Nodes

1. Replace **Flux LoRA File** with the new `Load LoRA` node
1. The new node is available under `LoRAs/Load LoRA` in the Advanced Media Library
1. Connect the output to your Diffusion Pipeline Builder

### For Audio Nodes

1. Replace **Eleven Music Generation** with **`Eleven Labs Music Generation`**
    - Location: `Audio/Eleven Labs Music Generation` in the main Griptape Nodes Library
    - Same functionality: generates music using the Eleven Labs Music Generation API
    - The replacement node has identical functionality and uses the same underlying API
    - Simply swap the deprecated node for the new one - all parameters work the same way
