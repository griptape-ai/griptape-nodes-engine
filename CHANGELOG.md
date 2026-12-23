# Changelog

All notable changes to Griptape Nodes will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/2.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
**Breaking** marks a change that can stop a saved workflow, a node library, or a client of
the engine's request API from working without edits. Migration steps live in
[MIGRATION.md](MIGRATION.md).

## [Unreleased]

<!-- Entries go in changelog.d/, one file each. See changelog.d/README.md. -->

## [0.121.1] - 2026-12-23

### Added

- The chat agent's approval card now names the workflow a tool call runs in when the agent has moved
  to a different workflow than your tab shows, so you can tell which workflow you are approving a
  change to.
  [#6658](https://github.com/griptape-ai/griptape-nodes-engine/issues/6658)
- A node using `ModelAccessComponent` can let artists type a model its list doesn't offer. Pass
  `allow_custom_values=True`: the list becomes suggestions, and the license is checked for the
  typed model too, so an allowlist refuses a model it doesn't name.
  [griptape-nodes-library-standard#1223](https://github.com/griptape-ai/griptape-nodes-library-standard/issues/1223)

### Fixed

- `GetFlowSummaryRequest` with an empty `flow_name` now summarizes the current flow, as a missing
  name does, instead of failing to find a flow named `''`. The chat agent sends one at times.
- When Griptape Nodes can't check which models a node may use, the run error says the model can't be
  used right now. It used to say the model is not permitted, as if your license blocked it.

## [0.121.0] - 2026-12-22

### Added

- The chat agent can now ask a multiple-choice question when it needs you to pick between options.
  Your next message is the answer, and anything that needs approval waits until after it.
- The chat agent can now move to another open workflow, or start a new one, when you ask, and keeps
  working there for the rest of the chat. The editor stays on the workflow you're viewing unless you
  ask the agent to switch you to it. Tools you allowed for the chat run without asking only in the
  chat's own workflow; elsewhere the agent asks each time.
  [#6653](https://github.com/griptape-ai/griptape-nodes-engine/issues/6653)
- `GetLoopPassForNodeRequest` names the node the artist placed and the pass of each loop it is running
  in, for a node running inside a loop: which pass it is, how many passes the loop is set to run, and
  the item the pass works on (the For Each item or the For loop's number). A provenance capture hook
  can use it to record which pass of a loop saved a file.
  [#6581](https://github.com/griptape-ai/griptape-nodes-engine/issues/6581)
- Libraries registered by path now load from read-only folders. The new
  `library.environments_directory` setting names a folder for their Python environments. Without
  it, on macOS and Linux, the engine builds them in the engine data directory when the library's
  folder is read-only. An environment built ahead of time next to a read-only library is used as
  it is when it already has every package the library needs.
  [#6621](https://github.com/griptape-ai/griptape-nodes-engine/issues/6621)
- `SerializeNodeToCommandsRequest` and `SerializeFlowToCommandsRequest` take an optional
  `parameter_value_overrides`, values to save in place of a node's own under the same saving rules,
  without changing the node.
  [#6580](https://github.com/griptape-ai/griptape-nodes-engine/issues/6580)
- The agent and the MCP server can now point you at a part of the editor with `ShowUITargetRequest`,
  such as a menu item, a Settings page, or a node's parameter, and close what it opened with
  `HideUITargetRequest`. The request waits for the editor and
  reports whether it showed the part. When the editor has no such part, the failure lists the ids
  near the one asked for. `ListUITargetsRequest` lists what the editor can show. With two editor
  windows open, the chat agent acts only in the window you asked it from.
  [#6642](https://github.com/griptape-ai/griptape-nodes-engine/issues/6642)
- The engine now checks that the server behind its image and file URLs serves its own workspace,
  and logs a warning naming both workspaces when it does not. Previously, when two engines ran at
  once and one took the other's static server port, every image in the editor showed a broken
  glyph with nothing saying why.
  [#3740](https://github.com/griptape-ai/griptape-vsl-gui/issues/3740)
- Image, video and audio files saved by nodes running in a library worker, including a worker on
  another computer, now get provenance records in your workspace, holding the settings the node
  ran with.
  [#6580](https://github.com/griptape-ai/griptape-nodes-engine/issues/6580)

### Changed

- **Breaking:** `add_parameter` and `add_node_element` on a node now raise `ValueError` when the new
  parameter or group, or anything inside a new group, has the name of another parameter or group on
  the node. Before, only two parameters with one name raised. A library node that declares a
  parameter and a group with the same name stops building until one of them is renamed. Saved
  workflows that already hold such a pair still open.
  [#6651](https://github.com/griptape-ai/griptape-nodes-engine/issues/6651)
- Deprecated nodes are no longer reported as library problems, so a library whose only issue is
  deprecated nodes loads as healthy instead of with problems.
  `LoadLibraryMetadataFromFileResultSuccess` and the startup library status list them in a new
  `deprecated_nodes` field instead, covering nodes deprecated through `metadata.deprecation` and
  through their own `lifecycle_stage`.
  [#6477](https://github.com/griptape-ai/griptape-nodes-engine/issues/6477)
- MCP tool calls, including the chat agent's, can no longer close a workflow that has unsaved
  changes.
  [#6653](https://github.com/griptape-ai/griptape-nodes-engine/issues/6653)

### Fixed

- `MoveElementToPositionRequest` now refuses a move when a name in it belongs to more than one
  parameter or group on the node, hidden ones included, instead of moving whichever came first.
  `AddParameterToNodeRequest` and `AddParameterGroupToNodeRequest` now refuse a
  `parent_element_name` that isn't a group or is shared, instead of adding at the top level.
  `AddParameterToNodeRequest` now refuses a `parameter_name` that a group already has, and
  `RenameParameterRequest` refuses a name a group already has, so the editor can no longer create
  a name it cannot aim a later request at.
- The chat sidebar's image tool works out of the box again. It offered and defaulted to
  `gpt-image-1.5` and `gpt-image-1-mini`, which OpenAI shut down on 2026-12-01; it now offers
  `gpt-image-2` (the default) and the GPT Image 2.5 and 2.6 Sunburst and Flare models. Saved
  selections of `gpt-image-1.5`, `gpt-image-1-mini`, `gpt-image-1`, and `dall-e-3` load as
  `gpt-image-2`. [#6181](https://github.com/griptape-ai/griptape-nodes-engine/issues/6181)

## [0.120.0] - 2026-12-17

### Changed

- **Breaking:** The engine's MCP server now listens on `GTN_MCP_SERVER_HOST` and
  `GTN_MCP_SERVER_PORT` exactly. A port already in use stops the engine at startup instead of
  moving the server to another port, and `GTN_MCP_SERVER_PORT=0` and `GTN_MCP_SERVER_LOG_LEVEL` are
  gone. To run more than one engine on a computer, give each its own `GTN_MCP_SERVER_PORT`, such as
  `8135`. See [Connect External MCP Clients](docs/guides/mcp/external_clients.md#overrides).
- **Breaking:** A library's MCP tool must now use a request type registered with
  `@PayloadRegistry.register`, because the engine checks every tool call against the license
  policy. A library whose tool's request type isn't registered fails to load its MCP tools, with an
  `MCPToolRegistrationProblem` naming the type.
- A chat run, resume, or `ConfigureAgentRequest` that names a chat provider not in the current
  `agent.providers` list now fails, naming the provider, instead of silently running on Griptape
  Cloud with that provider's model name.
- `ffmpeg_directory` set in a project or workspace config file is now ignored, with a warning; set
  it in your user config or as an environment variable instead. ffmpeg binaries belong to the
  machine running the engine, not to a single project or workspace.

### Fixed

- A chat provider entry in `agent.providers` with no `model` no longer stops the engine from
  starting.
- Chat providers (`agent.providers`) and the active provider now show up when a project or
  workspace config supplies them, instead of only what was present at engine startup.
- Setting `agent.system_prompt` in Settings now applies to the chat agent's next run, instead of
  only the value present when the engine started.
- A custom OpenAI-compatible agent provider now works with no API key, for servers that don't
  check auth. A provider that names an API key secret that isn't set now fails with an error naming
  that secret.
  [#6624](https://github.com/griptape-ai/griptape-nodes-engine/issues/6624)
- Models listed in a project's `models_to_download` now download when that project becomes
  current, including at startup. Before, only the list in effect when the engine started was
  downloaded, so a project's own list could be skipped.
- A project template's `environment` entries that set `GTN_CONFIG_*` values now take effect as
  soon as the project activates, instead of waiting for the next unrelated config write. One
  effect: re-selecting a project whose template sets `libraries_directory` or
  `workspace_directory` through the environment no longer spuriously reloads libraries and
  closes open workflows on every re-select.
- The parameter values recorded with a saved file (the sidecar JSON and an image's embedded
  metadata) now give an image, audio or other in-memory file as one line with its name and size,
  such as `ImageArtifact 'render.png' (300 KB)`, including inside a list, a set or an object a node
  library defines. Other artifacts are recorded as their value, so a media file appears as its path
  and a text artifact as its text. An object that a saved workflow can't save appears as its type's
  name, not its memory address.
  [#6612](https://github.com/griptape-ai/griptape-nodes-engine/issues/6612)

### Security

- The engine's MCP server now refuses browser requests from pages other than the Griptape Nodes
  editors and the origins in `transport_allowed_origins`, so a web page can no longer reach it
  under any host name.
- Requests made by the MCP server's tools, for external MCP clients and the editor's chat agent,
  now pass the license wire policy, as the same requests sent from the editor do. A license policy
  that blocks a request type used to miss it when an MCP tool sent it.

## [0.119.0] - 2026-12-16

### Changed

- The new `image_processing_backend` setting chooses whether the engine generates image thumbnails
  and previews with Pillow or OpenImageIO. It defaults to `pillow`, so installing the
  `openimageio` extra no longer switches the backend on its own. If you installed the extra to use
  OpenImageIO, set `image_processing_backend` to `openimageio` to keep it; existing previews are
  regenerated with Pillow otherwise. Choosing `openimageio` without it installed, or an unknown
  value, logs a warning and uses Pillow.
  [#6625](https://github.com/griptape-ai/griptape-nodes-engine/issues/6625)
- In projects using the current project template, files a node saves to the static files folder
  with the keep-existing-files policy (`create_new`) now get padded names on a collision
  (`image.png` → `image_001.png`) instead of `image_1.png`, matching how dragged-in files are
  named. The default policy for static saves is still overwrite, so most workflows see no change;
  legacy-template projects and existing `_1`-style files are untouched.
  [#6609](https://github.com/griptape-ai/griptape-nodes-engine/issues/6609)

### Fixed

- Dragging a file into the editor no longer overwrites a same-named file in the project's
  `inputs/` folder; the upload now gets an incremented name (`foo.mp4` → `foo_1.mp4`), matching
  how node outputs behave. This also fixes the dragged file being destroyed when it was dragged
  from the `inputs/` folder itself.
  [#6592](https://github.com/griptape-ai/griptape-nodes-engine/issues/6592)
- Files dragged into the editor now use the project template's padded index when the name is taken
  (`foo.png` → `foo_001.png`), as the `copy_external_file` situation promises, instead of
  `foo_1.png`. Any custom situation whose macro carries an index slot (`{###?:^_}`) gets the same
  padded names on collision. Existing `_1`-style files are untouched.
  [#6591](https://github.com/griptape-ai/griptape-nodes-engine/issues/6591)

### Security

- Griptape Nodes Engine now requires griptape 1.14.1 or later, whose web scraper only fetches
  public HTTP(S) addresses.

## [0.118.0] - 2026-12-11

### Added

- `GetEngineAccessRequest` returns the address of the engine's MCP server, its token, and
  whether the token comes from an environment variable or a saved secret, so a client can show an
  artist what to paste into Claude Code, Cursor, or another MCP client.
- Scripts and the MCP server can now bring nodes into view in the editor with `cmd.frame(...)` or
  `FrameNodesRequest`. By default it zooms to fit the nodes. `center=True` pans to them at the
  current zoom. With no names it uses the selection.
  [#6568](https://github.com/griptape-ai/griptape-nodes-engine/issues/6568)
- Organization admins can now allow or block tools on Griptape Nodes' MCP server, the engine's
  own and those libraries serve, in license policy with the `InvokeMCPTool` action: by server
  (`MCPServer::"engine"`, `MCPServer::"library:<slug>"`), by tool id, or by the tool's `read_only`
  flag. Tools on MCP servers added under "Settings > MCP Servers" are not checked. The engine's
  tools that only read state, such as `ListNodesInFlowRequest`, are now marked read-only, which MCP
  clients also see. Under a Production (Deny All) license with a project open, these tools are
  refused unless a policy permits `InvokeMCPTool`. See
  [Cedar policies](docs/enterprise/cedar_policies.md).
- A publish target with a Configuration node can set `library_pre_run_hook` and
  `library_post_run_hook` on `PublishWorkflowRegisteredEventData` to change a published workflow's
  input before it runs and its output before it's returned, without subclassing a workflow
  executor. `WorkflowPackager` also gains `write_templated_file`, for bundling a library's own
  templated file, and `package_to_zip`, for zipping a folder bundle. No library uses these yet.
  [#5179](https://github.com/griptape-ai/griptape-nodes-engine/issues/5179)

### Changed

- **Breaking:** The engine's MCP server now only accepts apps you've set up: every request must
  send `Authorization: Bearer <token>`, so no other program on your computer can control Griptape
  Nodes. To reconnect Claude Code, Cursor, VS Code or Claude Desktop, open
  "Settings > MCP Servers > Connect Other Apps", click "Generate Token", then "Copy Config" for
  your app. The editor's chat agent needs no changes. Set
  `GTN_REQUIRE_ENGINE_ACCESS_TOKEN=false` for clients that can't send headers. See
  [Connect External MCP Clients](docs/guides/mcp/external_clients.md#token).

### Removed

- **Breaking:** `ResolveToolApprovalsRequest` no longer has `additional_mcp_servers`,
  `library_mcp_servers`, `provider_name`, or `model_name`, which 0.117.0 deprecated. A resolve
  continues with the paused run's recorded configuration. When the conversation has no record of
  that run, the resolve fails and asks for a new message, instead of continuing with what the request
  named. Clients that send these fields as JSON keep working, because the engine ignores them;
  Python code that passes them to the request must drop them.
  [#6554](https://github.com/griptape-ai/griptape-nodes-engine/issues/6554)

### Fixed

- Worker processes no longer start their own MCP server. Each one used to bind a random port that
  no client knew about.

### Security

- The engine's MCP server now refuses requests addressed to any host name other than `localhost`
  or `127.0.0.1` while bound to `localhost`, so a web page can no longer reach it through DNS
  rebinding.

## [0.117.0] - 2026-12-09

### Added

- Scripts can now select nodes with `cmd.select(...)` and read the selection back with
  `cmd.ls(selected=True)`. The editor and the MCP server can do the same through
  `SetSelectionRequest` and `GetSelectionRequest`.
  [#384](https://github.com/griptape-ai/griptape-nodes-engine/issues/384)

### Deprecated

- `ResolveToolApprovalsRequest`'s `additional_mcp_servers`, `library_mcp_servers`,
  `provider_name`, and `model_name` are deprecated. A resolve continues with the paused run's
  recorded configuration and ignores them, falling back to them only when the conversation has no
  record of that run. Stop sending them; they will be removed in 0.118.0.
  [#6554](https://github.com/griptape-ai/griptape-nodes-engine/issues/6554)

### Fixed

- A sidebar chat reply that continues after you approve a tool can change the workflow again. Each
  edit it made after the approval used to fail after 30 seconds with a bare "returned an error",
  then appear once the reply ended. `ResolveToolApprovalsRequest` now answers with
  `ResolveToolApprovalsResultSuccess` and `ResolveToolApprovalsResultFailure`, which carry the
  same fields as `RunAgentResultSuccess` and `RunAgentResultFailure`.
  [#6544](https://github.com/griptape-ai/griptape-nodes-engine/issues/6544)
- Updating a library or switching its ref in "Library Management" now restarts the library's
  worker, so its nodes run the new code. Before, the worker kept running the code it had loaded,
  and kept running on the engine `distributed_execution.library_engines` named when it started,
  until the libraries were refreshed or the engine restarted.
- Answering a sidebar chat's tool approval now continues the turn with the provider, model, and MCP
  servers the paused run used. Before, a `ResolveToolApprovalsRequest` that named no servers
  continued without them, so the approved call failed as "Unknown tool name", and one that named
  no provider or model continued on the default ones.
  [#6554](https://github.com/griptape-ai/griptape-nodes-engine/issues/6554)
- A node that runs in its library's worker now runs with the values the editor shows, when setting
  one of its parameters resets another. Before, a reopened workflow could run with a different
  choice, such as `Build Pipeline` building `Wan2.1-I2V-14B-480P` when `Wan2.2-I2V-A14B` was
  selected.
  [#6561](https://github.com/griptape-ai/griptape-nodes-engine/issues/6561)

## [0.116.0] - 2026-12-09

### Added

- Agent Settings → Add Provider offers Anthropic: paste an Anthropic API key and pick from the models
  your key can use, with no base URL to enter. Chat talks to the Anthropic Messages API directly,
  and model policy rules scoped to Anthropic or a Claude family apply to it as they do to Claude
  through Griptape Cloud. Failed model discovery now shows the URL that was actually requested.
  [#6540](https://github.com/griptape-ai/griptape-nodes-engine/issues/6540)
- Applications that embed the engine can record where each saved file came from by installing an
  async artifact capture hook with `EventManager.set_artifact_capture_hook`; with none installed,
  saves are unchanged. A save whose required record can't be written fails with
  `provenance_write_failed` and the file is not saved; the producing node and situation ride
  `WriteFileRequest.provenance` and the record's details come back on
  `WriteFileResultSuccess.provenance`.
- Node authors can mark a parameter deprecated with `deprecation=ParameterDeprecation(...)`, naming
  the parameter that replaces it and an optional message. `DescribeNodeTypeRequest` reports it on
  each parameter, so MCP clients and the built-in chat leave deprecated inputs out of new workflows
  and use the replacement.
  [#6288](https://github.com/griptape-ai/griptape-nodes-engine/issues/6288)
- `ProjectFileDestination.from_situation` accepts `producing_node`, the node saving the file, for its
  provenance record. `ProjectFileParameter.build_file` passes its node, library and library version,
  so a record names the node that saved the file rather than guessing it from the running node.
- Project templates on schema 1.x gain a `provenance` block, a `griptape-nodes-provenance`
  directory and a `save_artifact_provenance` situation, which set what a provenance record holds
  for each kind of file and where records go; they take effect only with a license that records
  provenance. See
  [Provenance settings](https://docs.griptapenodes.com/en/stable/guides/projects/customization/#provenance-settings).
- Node libraries can give a publish target a Configuration node that remembers its publish settings.
  A library subclasses `ConfigurationNode` and names it with `configuration_node_type` in
  `PublishWorkflowRegisteredEventData`. The engine passes the node's values to
  `get_publish_options` and the publisher as `configuration`, adds the node before publishing if
  it isn't there yet, writes back the `configuration` the publisher returns, and saves the
  workflow. A workflow published before this node existed instead kept its settings on a Start
  node's metadata; a library falls back to reading that itself when `configuration` is empty. A
  bundle carries only its own target's Configuration node values: every other target's node goes
  into the bundle at its defaults, while the workflow itself keeps every target's settings. A
  run never executes a Configuration node, and copying or duplicating one is allowed, with a
  warning that the copy won't be used for publishing. Node
  library entries can set `hidden_from_library` to mark a node type as one users should not add
  from the node library or search; the editor does not filter on it yet, so it currently has no
  visible effect. See [Publishing a workflow](docs/guides/publishing.md#for-library-authors).
  [#5179](https://github.com/griptape-ai/griptape-nodes-engine/issues/5179)
- `RemoveParameterGroupFromNodeRequest` removes a group a user added to a node, with the parameters
  inside it, and leaves alone a parameter elsewhere on the node that has the same name. With
  `keep_children`, the group's children move into the group's own container, where the group was,
  instead of being removed.
  [#6549](https://github.com/griptape-ai/griptape-nodes-engine/issues/6549)

### Changed

- Rounded Image Preview Generation uses OpenImageIO when installed, with support for sources such
  as OpenEXR, Radiance HDR and DPX. PNG and WebP keep source transparency, including from GIFs.
  PNG previews keep the precision of 16-bit sources. Rounded previews omit source metadata such as
  GPS and author tags. PNG keeps compatible embedded ICC profiles; JPEG and WebP convert profiled
  colours to sRGB. OpenEXR files containing only an alpha channel render as black with the source
  transparency. Rounded JPEG previews keep the white background when half-float highlights are
  resized and where HDR images contain invalid opacity samples. Standard thumbnails and rounded
  previews of animated WebP show the first frame on its full canvas.

### Fixed

- Standard thumbnails and rounded previews keep the original colours of transparent BMP images
  when using OpenImageIO.
- Standard thumbnails and rounded previews of OpenEXR files show a blank frame when all image
  pixels lie outside the display window, even when the preview is resized.
- OpenImageIO standard thumbnails and rounded previews keep the colours of transparent icons and
  DXT2 or DXT4 DDS textures.
- A ForEach End node's error clears when the loop runs again, instead of staying until the workflow
  is reopened. [#6545](https://github.com/griptape-ai/griptape-nodes-engine/issues/6545)
- MCP clients calling engine tools now get an explanatory error when a dispatch times out,
  instead of an empty message: the text names the tool, says the engine may still complete the
  work late, and tells the caller to verify the flow's state before retrying.
  [#6543](https://github.com/griptape-ai/griptape-nodes-engine/issues/6543)
- OpenImageIO standard thumbnails render readable PNG images even when their optional source text
  is damaged. If source text preservation is enabled, the engine logs a warning and skips that text.
- OpenImageIO standard thumbnails use the image's alpha channel for transparency. OpenEXR depth
  channels no longer make PNG and WebP thumbnails transparent.
- OpenImageIO standard PNG thumbnails retain compatible colour profiles and their colour values.
  Standard JPEG and WebP thumbnails convert profiled colours to sRGB.
- OpenImageIO PNG thumbnails no longer inherit source text, such as notes and workflow details,
  when `preserve_source_metadata_in_thumbnails` is off.
- Removing a parameter now fails, and leaves it in place, when one of its connections can't be
  deleted, instead of removing it and reporting success. Removing a parameter group fails the same
  way, and the group and the parameters not yet removed stay in place. Removing a group that holds a
  parameter the node built fails before any of its parameters are removed.
  [#6549](https://github.com/griptape-ai/griptape-nodes-engine/issues/6549)
- `RemoveParameterFromNodeRequest` now removes the parameter when a group shares its name, and
  removing a group with it removes the group's own parameters even when another element shares one
  of their names.
  [#6549](https://github.com/griptape-ai/griptape-nodes-engine/issues/6549)
- Warnings and other log lines from a node that runs in a worker, such as inside a group set to
  Isolated Execution, appear in that node's Logs panel.
  [#6557](https://github.com/griptape-ai/griptape-nodes-engine/issues/6557)

## [0.115.0] - 2026-12-04

### Added

- `MoveElementToPositionRequest` moves a parameter or group to a new place on a node, such as
  reordering the parameters added to Start Flow. Say where with `position`, or with
  `before_element_name` or `after_element_name`, which stay correct when the editor hides some of a
  node's parameters. With none of them the element goes last. It can also move the element into
  another group (`destination_group_name`) or to the top level (`to_top_level`). The parameter
  keeps its connections and value. Only parameters and groups added to the node can move, and not
  ahead of the node's own. Saved workflows, copies, and undo rebuild the added parameters in the
  new order and groups. Parameter groups now report `is_user_defined` in a node's details, as
  parameters do, so the editor can tell which ones can move.
  [#6509](https://github.com/griptape-ai/griptape-nodes-engine/issues/6509)
- `GeneratePreviewRequest` and `GeneratePreviewFromDefaultsRequest` can generate standard
  thumbnails from formats such as EXR, HDR and DPX when the corresponding OpenImageIO readers
  are installed. Automatic previews keep using a registered specialised provider for formats
  such as EXR. See [standard thumbnail source formats](docs/guides/assets.md#standard-thumbnail-source-formats).
  [#6180](https://github.com/griptape-ai/griptape-nodes-engine/issues/6180)
- `ReadFileRequest` accepts `return_raw_bytes=True` to return the original bytes without text
  decoding or thumbnail conversion. Standard thumbnails can read formats such as PFM even when the
  system has no MIME type for them.
- `RenameParameterGroupRequest` renames a group that a user added to a node, such as a group on
  Start Flow. The group's parameters stay in it. Groups a node builds itself cannot be renamed.

### Changed

- With OpenImageIO installed, image preview metadata reports the reader's colour-space tag and
  uses the display window for cropped EXR images. Save-path macros use the same metadata for
  image formats the engine recognises during writes. Cached image previews refresh when a request
  allows regeneration and the metadata backend has changed.
- Loop groups set to "Run Group Items All at Once" now show **Skip to Next Iteration**, so an
  iteration can leave its item out of **results** without running the group in order. A group
  saved in that mode on an earlier version shows it after switching **Execution Mode** once.
  [#6335](https://github.com/griptape-ai/griptape-nodes-engine/issues/6335)

### Fixed

- Library workers no longer fail to start when the active project declares its own `id` and was
  picked through the `project_file` setting or the workspace's `griptape-nodes-project.yml` rather
  than added to `projects_to_register`. A worker now finds a project by id among every project its
  machine has registered, the same ones the engine loads at startup.
  [#6533](https://github.com/griptape-ai/griptape-nodes-engine/issues/6533)
- When a library's worker fails to start, the node error now says why, such as the worker being
  unable to take on the engine's project, instead of only that the worker stopped while starting
  up. Failures before the worker reaches its engine, and crashes, still point to the engine log.
  [#6534](https://github.com/griptape-ai/griptape-nodes-engine/issues/6534)
- A `SuccessFailureNode` that runs in a worker (a library declaring `pip_dependencies_exec`) now
  follows its Succeeded output after a successful run, instead of following Failed and silently
  dead-ending the workflow.
  [#6505](https://github.com/griptape-ai/griptape-nodes-engine/issues/6505)

## [0.114.1] - 2026-12-03

### Removed

- The chat sidebar and the Griptape Cloud model dropdowns no longer offer `o1` or `o3-mini`, which
  Griptape Cloud no longer serves. Saved selections of `o1` load as `gpt-5`, and `o3-mini` and
  `o1-mini` load as `gpt-5-mini`.

### Fixed

- Loading a workflow no longer reports a `graph-access-while-loading` strict-mode warning for nodes with a
  list parameter that has `max_items`, such as `Nano Banana`'s image inputs. The engine's own item-limit
  check asked whether the list was connected before the load had made its connections.

## [0.114.0] - 2026-12-02

### Added

- `ergo-1-0` (Amazon Ergo 1.0) is available in Griptape Cloud model dropdowns and the chat sidebar.
  [griptape-cloud#2881](https://github.com/griptape-ai/griptape-cloud/issues/2881)
- Admin model policies now apply to the chat sidebar agent, not just node model dropdowns: the
  same `OfferModel` / `InvokeModel` license rules gate chat and image models across all four
  providers, including Ollama, LM Studio, and custom endpoints. A license on a closed
  (deny-by-default) policy loses any chat model its policies don't permit.
  [#6446](https://github.com/griptape-ai/griptape-nodes-engine/issues/6446)
- `ParameterList` now takes `driven_by`, which makes a list hold one row for each row of another
  list on the same node, in the same order. The engine adds, removes and reorders the driven rows
  as the driver's rows change, and removing a driver row also removes the wire into its driven
  row. Requests to add, remove or reorder a row of a driven list are rejected. With
  `label_from_driver_value=True`, a driven row is labelled with its driver row's value.
  [#6456](https://github.com/griptape-ai/griptape-nodes-engine/issues/6456)
- Image metadata drivers can override `BaseImageMetadataDriver.inject_metadata_into_bytes` to
  edit encoded content without decoding pixels. Existing drivers use the default Pillow
  fallback through `inject_metadata`.
- `AdvancedNodeLibrary` subclasses can now override `validate_flow_before_run` to check a whole
  flow, and every node it is about to run, before it starts a flow or resolves a single node.
  Returning exceptions, or raising one, stops the run and reports the failures the same way a
  node's own `validate_before_workflow_run` does.
  [#6441](https://github.com/griptape-ai/griptape-nodes-engine/issues/6441)
- `ListMediaVariablesRequest` lists the `media.*` save-path variables the engine fills in, each
  with a short description, so the editor can offer them in a situation's file path template.
  [#6375](https://github.com/griptape-ai/griptape-nodes-engine/issues/6375)
- `SetNodeMetadataRequest` and `SetFlowMetadataRequest` take `remove_keys`, a list of metadata keys to
  remove. Before, a key could be set but never removed.
- Open workflows, as `ListOpenWorkflowsRequest`, the heartbeat, and the workflow events report them,
  now carry their `description`, thumbnail `image`, and `is_template` flag. A
  `WorkflowDetailsChangedEvent` tells every client when an open workflow's name, file, description,
  thumbnail, or template flag changes, whichever request changed it.
- Standard thumbnails use OpenImageIO when the `openimageio` engine extra is installed and
  Pillow otherwise. Startup logs the selected backend, which remains fixed until restart.
- `ParameterList.add_child_parameter()` now accepts an optional `name` for the new row, so the
  first parameter event carries the final name. A name already used in the node raises
  `ValueError` unless `auto_increment=True`, which numbers rows `_1`, `_2`, and so on, one past
  the highest number currently in the node. Without `name`, rows are named as before.
  [#6455](https://github.com/griptape-ai/griptape-nodes-engine/issues/6455)
- `RenameFileRequest` takes `overwrite`, which replaces an existing destination instead of failing.
  A file onto a file is replaced in one step. When either side is a folder, the existing
  destination is only deleted once the rename succeeds, and is put back if it fails.
  [#6457](https://github.com/griptape-ai/griptape-nodes-engine/issues/6457)
- `SerializeFlowToCommandsRequest` and `SerializeNodeToCommandsRequest` take `include_run_results`.
  Set it to `false` to leave out what runs produced: node results, outputs, and input values that
  connections fed. `DeserializeFlowFromCommandsRequest` takes `existing_nodes`, which lets the
  commands connect to nodes already in the workflow.
- Standard thumbnails support grayscale-alpha and extra-channel sources in PNG, JPEG and WebP
  output. See [thumbnail channel handling](docs/guides/assets.md#thumbnail-precision) for how
  each format selects colour and alpha channels.
  [#6472](https://github.com/griptape-ai/griptape-nodes-engine/issues/6472)
- Direct `OpenImageIOThumbnailGenerator` calls convert scene-linear sources to sRGB with
  the built-in colour configuration. Unsupported colour spaces retain their pixel values and
  produce a warning.
  See [generator-level support](docs/guides/assets.md#generator-level-format-support).
  [#6472](https://github.com/griptape-ai/griptape-nodes-engine/issues/6472)
- Direct `OpenImageIOThumbnailGenerator` calls frame EXR output with the display window,
  preserving cropped-render placement and excluding overscan. Missing pixels are black or
  transparent according to source channels.
  [#6472](https://github.com/griptape-ai/griptape-nodes-engine/issues/6472)
- Direct `OpenImageIOThumbnailGenerator` calls accept additional formats, including EXR,
  HDR and DPX, when their OpenImageIO readers are installed; engine preview requests retain their
  existing formats.
  See [generator-level support](docs/guides/assets.md#generator-level-format-support).
  [#6472](https://github.com/griptape-ai/griptape-nodes-engine/issues/6472)
- `preserve_source_metadata_in_thumbnails` optionally retains PNG source text in PNG thumbnails,
  including Unicode and compressed long values; it defaults to `false`. Automatic workflow
  metadata replaces matching keys while source-only fields remain.
- `max_thumbnail_source_pixels` sets the stored-pixel limit checked before standard thumbnail
  decoding and defaults to `178956970`, matching the previous Pillow refusal threshold.
  Increasing it beyond Pillow's independent ceiling requires the OpenImageIO backend and can
  require substantial memory.
- Workflow edits can be undone and redone with `UndoRequest` and `RedoRequest`. A request is
  undoable when it carries an `undo_group`, and requests sharing one undo as one step. Each MCP tool
  call is its own step. Open workflows report `undo_label` and `redo_label` in their `state`. See
  [Undo and redo](docs/guides/transports.md#undo-and-redo).
- The new `max_workflow_recursion_depth` setting (default 10) limits how deep a Workflow node can
  run its own workflow inside itself. A loop whose body hits the limit stops at that iteration and
  reports the rest as not run (early loop termination does not yet apply to the standard library's
  "Workflow Node").
  [#5665](https://github.com/griptape-ai/griptape-nodes-engine/issues/5665)

### Changed

- **Breaking:** `PILThumbnailParameters` is now `ThumbnailParameters`, shared by both thumbnail
  backends. The built-in `Image` provider selects the standard thumbnail backend at startup.
  For direct calls, use `OpenImageIOThumbnailGenerator` or `PILThumbnailGenerator`.
  See [MIGRATION.md](MIGRATION.md#thumbnail-generator-imports).
- The Griptape Cloud chat provider's default model is `claude-haiku-5-5` instead of `claude-sonnet-5`:
  the `default_model` `ListAgentModelsRequest` reports for it, and the model a run uses when none is
  chosen. A chosen model, even one equal to the current default, is now stored and kept when the
  default changes, and switching back to the default no longer reverts on restart.
- Saving a workflow and copying nodes take up to half as long on large workflows with many nodes of
  the same type. A save now builds one reference copy of each node type instead of one per node.
- The warning that a parameter value "has no plain-data form, so the node will run again when the
  workflow is reopened" now appears only when a workflow is saved, not when nodes are copied or a
  group is published. `SerializeFlowToCommandsResultSuccess` lists those values in `values_left_out`.
- `ParameterList.add_child_parameter()` no longer raises `ValueError` once a list has `max_items`
  rows. An empty item counts nothing toward `max_items`, so the limit is checked when an item gets a
  value, and when an item is added from the editor (`AddParameterToNodeRequest`).
- A `ParameterList` that names a concrete item type next to `list`, such as the image inputs of
  `Nano Banana`, now stores a list connected to one of its items as that list's items.
  `get_parameter_value` returns the same flat list as `get_parameter_list_value`, and `max_items`
  counts exactly those items.
- Sequence scans and directory listings now always read a hyphen as part of the file name, so files
  such as `render.-0005.exr` form their own `render.-####.exr` sequence instead of being dropped as
  negative frame numbers.
  [#5999](https://github.com/griptape-ai/griptape-nodes-engine/issues/5999)
- A sequence template with a frame range before the padding, such as `shot.1-100####.exr`, no
  longer finds `shot.0001.exr`: the text up to and including the hyphen (`shot.1-`) is now the
  name, so it looks for files like `shot.1-0001.exr`. Remove the range (`shot.####.exr`) to match
  `shot.0001.exr`.
  [#5999](https://github.com/griptape-ai/griptape-nodes-engine/issues/5999)
- Standard PNG thumbnails using OpenImageIO preserve 16-bit unsigned source precision; JPEG and
  WebP thumbnails remain 8-bit.
  See [thumbnail precision](docs/guides/assets.md#thumbnail-precision).
  [#6472](https://github.com/griptape-ai/griptape-nodes-engine/issues/6472)

### Deprecated

- `Sequence.dropped_negative_number_count` is deprecated and always 0, because negative frame numbers
  can no longer occur. There is no replacement; the field can be ignored, and it will be removed in a
  future release.
  [#5999](https://github.com/griptape-ai/griptape-nodes-engine/issues/5999)

### Removed

- The node pages are no longer on docs.griptapenodes.com. Each library now ships its own docs in
  its `docs/` folder, and the old node and library URLs redirect to the
  [libraries index](https://docs.griptapenodes.com/en/stable/libraries/), which links to each
  library's docs.
- The chat sidebar and the Griptape Cloud model dropdowns no longer offer `o3`, `o4-mini`,
  `gpt-5.2-chat` or `gemini-3.5-flash`, which Griptape Cloud no longer serves. Saved selections
  of them load as `gpt-5`, `gpt-5-mini`, `gpt-5.2` and `gemini-3.6-flash`.

### Fixed

- Running Python with `RunArbitraryPythonStringRequest` now marks the workflow as having unsaved
  changes, since the code can change the workflow.
- A `ParameterList` with `max_items`, such as the image inputs of `Nano Banana`, now counts the items
  of a connected list toward its limit: a connection that would go over it is refused, adding an item
  is refused once the list is full, and a "Too many items" message appears under the list when a
  connected list later grows past it.
- A second Write Image Metadata write to a JPEG, TIFF, MPO or WEBP keeps the keys from the first and
  only replaces keys with the same name, as it does for PNG.
  [#6459](https://github.com/griptape-ai/griptape-nodes-engine/issues/6459)
- With the `isolated_execution_in_worker` beta on, nodes under a group or loop set to Isolated
  Execution run again. The general-purpose worker now loads every library at startup, where before
  the engine refused it with "it did not finish loading libraries".
  [#6481](https://github.com/griptape-ai/griptape-nodes-engine/issues/6481)
- Deleting a connection to a group's port no longer removes the port, and the connection inside the
  group, while another connection still runs through it.
- The model download button and the model list's refresh button on HuggingFace model parameters,
  such as the diffusers `PipelineBuilder` node's, now work right after a workflow or template
  opens instead of failing with "received message type 'on_click' but no handler was available".
  Picking a different model also shows or hides the download button again.
  [#6468](https://github.com/griptape-ai/griptape-nodes-engine/issues/6468)
- Saving a workflow no longer sometimes leaves out the items of a list parameter, such as
  `input_images`, or writes another parameter's value in their place.
- Locking or unlocking a node now marks the workflow as having unsaved changes, since a saved
  workflow keeps its locks. Setting a lock a node already has does not.
- `NodeStartProcessEvent` and `NodeFinishProcessEvent` for a loop body inside a Workflow node in a
  loop group now name the body node and its flow as they name the workflow's other nodes. This
  applies to Workflow nodes that a node library generates from its declared workflows, not the
  standard library's "Workflow Node".
  [#5665](https://github.com/griptape-ai/griptape-nodes-engine/issues/5665)
- A node using `ModelAccessComponent` can keep a saved model its list doesn't offer, instead of
  having it replaced with the first choice on load. Pass `keep_unlisted_values=True`; the
  parameter shows a "Model Not Available" badge naming the model, and the existing selection gate
  (`query_for_denial` / `raise_if_denied` / `selection_denial` / `raise_if_selection_denied`)
  fails the run naming it. A node that words its own denial message calls
  `selection_denial_message()`, which only says "not permitted" for a license denial.
  [#6461](https://github.com/griptape-ai/griptape-nodes-engine/issues/6461)
- When a node fails inside nested Workflow nodes, the error now shows that node's message once,
  names it and how many nested Workflow nodes it was inside, and lists the nodes in between,
  including groups and one-at-a-time loops, in a "Failed node path" field.
  When a one-at-a-time loop's iterations fail for different reasons, the path ends at the loop
  and the error lists every reason.
  [#5665](https://github.com/griptape-ai/griptape-nodes-engine/issues/5665)
- Saving a workflow no longer drops a parameter's value, and marks its node to run again, when
  another parameter that is set not to be saved holds the same value.
- Adding workflow metadata to a PNG keeps its encoded pixel data and bit depth unchanged,
  including 16-bit RGB and RGBA images.
  [#6141](https://github.com/griptape-ai/griptape-nodes-engine/issues/6141)
- When a run stops because a node refused a value passed from upstream, the error is now one
  sentence that names the parameter as the editor shows it (a list item is named by its list),
  without the repeated "Failed because Exception:" wrapping or an internal item id.
- Setting a parameter, or a flow's metadata, to the value it already has no longer marks the workflow
  as having unsaved changes.
- Sequence scans and directory listings now treat a hyphen before the frame number as part of the
  name, so `PF0044-####.png` finds `PF0044-0001.png` instead of failing. Saving a file sequence
  named like `PF0044-####.exr` no longer fails.
  [#5999](https://github.com/griptape-ai/griptape-nodes-engine/issues/5999)
- Sequence scans no longer pick up a file with an extra extension, such as `shot.0001.proxy.exr`,
  as a frame of `shot.####.exr`, where it could replace `shot.0001.exr`.
- A parameter with more than one control, such as `output_file` with its file picker and button,
  now shows its controls in the same order every time a workflow opens.
- Saving a workflow no longer sometimes writes extra control settings for parameters with more than
  one control, such as `output_file` on image generation nodes, so saving an unchanged workflow
  writes the same file every time.
- A GPU engine now refuses to start a worker for another engine under an ID already in use on it,
  whether that ID names a worker it already runs for a different engine, session, or library, a
  remote start it is still waiting on, or its own engine ID.
- A node whose library runs in a worker now keeps a value it sets on itself while running, such as a
  seed it rolls. Before, turning off the node's randomize setting after a run went back to the seed
  from before that run, and saving the workflow wrote the old seed.
- A Workflow node that points back at the workflow containing it, directly or through other
  workflows such as a saved template, no longer re-imports that workflow until the engine stops.
  It now stops with an error naming the workflow once it is nested deeper than
  `max_workflow_recursion_depth`; the count starts again inside a group or loop set to
  "Isolated Execution".
  [#5665](https://github.com/griptape-ai/griptape-nodes-engine/issues/5665)

## [0.113.0] - 2026-11-23

### Added

- `Subflow Node Group` has an `On Start` port on its left side and a `Group Complete` port on its right,
  like `On Each` and `Loop Complete` on a `ForEach Group`. Wire `On Start` to the first node inside the
  group and the last node inside to `Group Complete`. Grouping a node that is already in a control chain
  wires them for you.
  [#6210](https://github.com/griptape-ai/griptape-nodes-engine/issues/6210)

### Removed

- **Breaking:** `WorkflowNotNamedError` is removed from `griptape_nodes.retained_mode.runtime.binding`.
  The engine stopped raising it, so a node library that imports it fails to load. Remove the import
  and any `except` that names it.

### Fixed

- **Breaking:** Switching projects (`SetCurrentProjectRequest`) now closes every open workflow, so a
  workflow left open, such as in another tab, no longer saves its outputs into the new project's
  folders. Reopen the workflows you need after switching. Switching now fails while a workflow is
  running, so wait for the run to finish or cancel it first.
- The chat agent now asks before it closes a workflow or clears everything. It could do either
  without asking, and clearing everything closes every open workflow, including other tabs with
  unsaved changes.
- Reopening a workflow no longer restores models a node has retired; the model dropdown is rebuilt
  from current models and the selected model moves to its replacement.
  [#6052](https://github.com/griptape-ai/griptape-nodes-engine/issues/6052)
- Nodes wired after a `Subflow Node Group` run. Grouping a node in the middle of a control chain keeps
  its control wires on the group's own ports instead of adding extra ports: outside the group they meet
  `Flow In` / `Flow Out`, inside they run from `On Start` and into `Group Complete`, or `On Each` and
  `Loop Complete` on a `ForEach Group` or `For Loop Group`. The run continues past the group instead of
  ending there and still reporting success. Ungrouping the node puts the chain back when only one wire
  could have been its own. Grouping a node in the editor no longer deletes its data wires.
  Groups saved before this still stop at the group. Ungroup and regroup the node, or wire the group's
  `Flow Out` (`On Complete` on a loop) to the next node by hand; the old extra ports stay on the group.
  Grouping or ungrouping a node, or wiring a control connection across a group boundary by hand, now
  shows the resulting connection immediately instead of only after reopening the workflow.
  [#6210](https://github.com/griptape-ai/griptape-nodes-engine/issues/6210)
  [#5487](https://github.com/griptape-ai/griptape-nodes-engine/issues/5487)
- Wiring a `Subflow Node Group`'s `On Start` to a node other than the one it would pick on its own
  now actually sets where the group enters, both for its own run and for its packaged run under
  Isolated or library execution. Previously the wiring had no effect either way.
  [#6210](https://github.com/griptape-ai/griptape-nodes-engine/issues/6210)
- Opening a workflow and closing it without changes no longer asks "Save Workflow?". Workflows
  built by an agent or a script, and some built in the editor, used to open already marked as having
  unsaved changes.
- When YAML Input rejects text, the error names and quotes the line and, for a value that contains a
  colon followed by a space, says to wrap the value in quotes or use `|` to put the text on its own
  line. It reads "Couldn't set 'Node.param'." and the reason, without the "Failed because
  Exception" wrapper.
  [#6397](https://github.com/griptape-ai/griptape-nodes-engine/issues/6397)

## [0.112.0] - 2026-11-19

### Added

- Situation macros in a project can now use `{media.width}`, `{media.height}`, `{media.fps}`,
  `{media.duration}`, `{media.codec}`, `{media.channels}` and `{media.color_space}`, read from the
  image or video being saved, to name files such as `render_1920x1080.png`. See
  [Situations](docs/guides/projects/situations.md).
  [#6342](https://github.com/griptape-ai/griptape-nodes-engine/issues/6342)
- A node's log lines now name the workflow it ran in, so with several workflows open they show only
  on that workflow.
  [#6379](https://github.com/griptape-ai/griptape-nodes-engine/issues/6379)
- Open workflows now report whether they have unsaved changes, a run in progress or waiting, or a
  failed last run, and `WorkflowStateChangedEvent` announces each change.
  [#6378](https://github.com/griptape-ai/griptape-nodes-engine/issues/6378)
- `RequestClient.request` and `RequestClient.request_batch` now take an `open_workflow_id`
  argument, so a Python script can name the open workflow its requests act on while several
  workflows are open.
  [#6381](https://github.com/griptape-ai/griptape-nodes-engine/issues/6381)
- When a library's worker crashes after loading, for example by running out of memory, the
  library's next node now starts it again instead of failing until the library is reloaded.
- `AppGetSessionResultSuccess` now carries `engine_version`, `engine_run_id`, `engine_os`, and
  `is_initializing`, and `SessionHeartbeatResultSuccess` carries `session_id`, `engine_run_id`, and
  `is_initializing`, so a client can follow the engine's state without engine discovery.

### Changed

- **Breaking:** `FlowManager` methods that read the current workflow, such as
  `check_for_existing_running_flow`, and the `global_*` properties are removed. Use the matching
  `_in(workflow)` method. `WorkflowManager.run_workflow` now requires a `workflow` argument.
- **Breaking:** A request that names no flow now acts on the workflow's top-level flow, because
  requests can no longer make a flow or node current. `set_as_new_context` is ignored, and
  `ContextManager`'s push and pop methods are removed in favor of its `flow()` and `node()` blocks.
  See [MIGRATION.md](MIGRATION.md#flow-and-node-context-belongs-to-the-caller).
- **Breaking:** Requests that work without a workflow, such as resolving a path, now act on no
  workflow when they name none, instead of the only open one. `EnsureWorkflowAndFlowRequest` and
  `RunWorkflowWithCurrentStateRequest` naming no workflow now open a new one. Node code sending one
  from its own thread should use `self.workflow.handle_request(...)`.
  [#6381](https://github.com/griptape-ai/griptape-nodes-engine/issues/6381)
- **Breaking:** Requests that act on a workflow, such as `CreateNodeRequest` or `ListRunsRequest`,
  now fail with `WorkflowNotNamedResultFailure` when they name none, even while only one workflow is
  open. Send `open_workflow_id` on the request, or the `X-Griptape-Workflow-Id` header from MCP
  clients. Node code that sends requests from a thread it starts must use
  `self.workflow.handle_request(...)`.
  [#6381](https://github.com/griptape-ai/griptape-nodes-engine/issues/6381)
- `make run` and `make run/refresh` now run your engine checkout with the app's nightly build
  instead of the published app. Without access to the app's internal repository, use
  `make run/published`.

### Removed

- **Breaking:** Manager methods such as `NodeManager.on_get_parameter_value_request(request)` no
  longer act on the open workflow. Send the request with `GriptapeNodes.handle_request(...)`
  instead. See
  [MIGRATION.md](MIGRATION.md#managers-no-longer-have-ambient-workflow-request-methods).

### Fixed

- `EnsureWorkflowAndFlowRequest` no longer marks a workflow as changed when it already had a flow.
- When another engine has no room for a library's worker, the library's next node now asks again
  instead of failing with the same "no room" reason until the library is reloaded.
- Library environments are now created from the Python that runs Griptape Nodes instead of a
  Python that uv downloads from GitHub, so libraries load on networks that block GitHub
  release downloads.
- A node blocked by your license now lists each rule that blocks it on its placeholder and names its
  real library instead of "Unknown".
- A node whose text holds a `{...}` token, such as `{inputs}/cat.png` on **Load Image**, no longer
  runs again, along with the nodes below it, on every play or Run when nothing changed. It now runs
  again only when its text would read differently.
  [#6249](https://github.com/griptape-ai/griptape-nodes-engine/issues/6249),
  [#6050](https://github.com/griptape-ai/griptape-nodes-engine/issues/6050)
- Previewing a video whose properties ffprobe reports in an unexpected form, such as a malformed
  frame rate, no longer fails. Only the unreadable property is left empty, and a warning names it.
- Running a Workflow node no longer logs strict-mode warnings that blame it for the
  `GriptapeNodes.ContextManager()` calls in the workflow file it runs.
  [#6303](https://github.com/griptape-ai/griptape-nodes-engine/issues/6303)

## [0.111.1] - 2026-11-18

### Fixed

- A node in a library that runs in its own process now names itself when Griptape Cloud refuses its
  `BudgetAccessRequest` and it raises the refusal: the run stops with "Budget stopped this run.
  'Node' was blocked by ...", as for a node in the engine, instead of "The next call was blocked by".
  [#5869](https://github.com/griptape-ai/griptape-nodes-engine/issues/5869)

## [0.111.0] - 2026-11-16

### Changed

- **Breaking:** In a library's worker process, `GRIPTAPE_NODES_LICENSE` and `GT_CLOUD_API_KEY` are
  empty in `os.environ`, and setting a secret fails. Read secrets with
  `GriptapeNodes.SecretsManager().get_secret(...)`, and pass a Griptape Cloud driver its key from
  `resolve_cloud_credential`. See
  [Node isolation with workers](docs/development/custom_nodes/node_isolation_with_workers.md#secrets-and-griptape-cloud-credentials).
- A library's nodes sent to another computer with `distributed_execution.library_engines` now run
  on your workstation's license session instead of that computer's license: your license decides
  what they may do, and their Griptape Cloud calls authenticate as your session. A workstation with
  a Griptape Cloud API key and no license still uses the other computer's `GT_CLOUD_API_KEY` for
  those calls. Two computers can now each run a library for the other.
- A library's worker process now needs only the `griptape-nodes-engine` package and the library's
  own dependencies, not the Griptape Nodes app, and starts as soon as its library loads. See
  [Managed Environments](docs/guides/managed_environment.md#workercommand_prefix).
- A library's worker now asks the engine it works for which project it is on, when it starts and
  whenever that engine switches projects, instead of being sent the project. Several switches in
  quick succession cost the worker at most two project changes, and it lands on the newest.
  `ActivateProjectRequest` no longer has `project_id` or `generation`.

### Removed

- The `worker.heartbeat_interval_s` and `worker.heartbeat_timeout_s` settings are gone, along with
  their `GTN_CONFIG_WORKER__HEARTBEAT_*` environment variables. Library workers are no longer sent
  heartbeats: an engine knows a worker has stopped the moment its process does. A value left in a
  config file is ignored.
- The requests a library's worker used to send its engine are gone: `RegisterWorkerRequest`,
  `UnregisterWorkerRequest`, `WorkerHeartbeatRequest`, `ReportLibraryLoadedRequest` and
  `ReportGeneralPurposeWorkerReadyRequest`. A worker is now its engine's own child process: it
  reports what it loaded in its hello, and the engine knows it stopped the moment its process does.
  No client sends any of these, and nothing replaces them.

### Fixed

- When a workflow fails to import into a Workflow node or into the editor, the flows and nodes it
  had already built are now removed. They no longer stay in your workflow or get written into the
  saved file, and trying again gives the same names instead of higher-numbered ones each time.
  [#5665](https://github.com/griptape-ai/griptape-nodes-engine/issues/5665)
- A library's worker process no longer stops while it starts because the engine it works for is
  busy for more than 30 seconds, which logged "This engine's role failed fatally" and left the
  library's nodes unable to run. A starting worker now waits for as long as that engine is running,
  including a worker one engine runs for another.
- Publishing a workflow or exporting a project no longer copies a library's `.venv-dev` dev
  environment into the bundle, alongside the `.venv` and `.venv-exec` it already left out.
  [#6327](https://github.com/griptape-ai/griptape-nodes-engine/issues/6327)
- Workflow nodes from a library that declares execution dependencies now run, instead of failing
  with an error that a flow doesn't exist.
  [#5665](https://github.com/griptape-ai/griptape-nodes-engine/issues/5665)

## [0.110.0] - 2026-11-13

### Added

- The chat agent can now read library docs.
- Libraries can now ship their own docs in a `docs/` folder next to their manifest. See
  [Writing Docs for Your Library](https://docs.griptapenodes.com/en/stable/development/custom_nodes/library_documentation/).

### Changed

- Scanning workflows (project switch, engine start, registry refresh) now sends at most ten
  `EngineInitializationProgress` events a second instead of two per workflow. Failures and the
  final event are still sent, so clients that counted every per-workflow event receive fewer.

### Fixed

- Load 3D's Save Snapshot fills the node's `image` output again: a serialized artifact dict
  keeps its `metadata` when it's normalized into an artifact.
  [#6311](https://github.com/griptape-ai/griptape-nodes-engine/issues/6311)
- `Workflow Node`s that run at the same time, in parallel branches or in a loop set to
  "Run Group Items All at Once", now each load their workflow into a flow of their own. Before,
  one node could silently load the same copy of the workflow as another node, or load its copy
  into the wrong flow, so the run could use another node's workflow without any error.
  [#5665](https://github.com/griptape-ai/griptape-nodes-engine/issues/5665)
- Deleting a node while its workflow is running, or deleting two nodes at the same time, no longer
  lets other requests see the node being deleted as the current node, or mix up which node each
  delete is working on.
  [#5665](https://github.com/griptape-ai/griptape-nodes-engine/issues/5665)
- The editor can again switch projects, open workflows, and create workflows. Requests that name no
  workflow act on the only open workflow again, instead of failing with "the request names no
  workflow".
- End Flow's `result_details` now shows only the current run's `[SUCCEEDED]` or `[FAILED]` status.
  Before, it added another status line on every run when nothing was connected to it, and saving
  kept the extra lines in the workflow.
  [#6304](https://github.com/griptape-ai/griptape-nodes-engine/issues/6304)
- Running a node again while another node is still running no longer fails with only the node's
  name as the error. Before, the node also refused every later run until the other node finished,
  and then ran by itself anyway.
  [#5562](https://github.com/griptape-ai/griptape-nodes-engine/issues/5562)

## [0.109.0] - 2026-11-11

### Added

- `AppInitializationComplete` now includes `engine_run_id`, so a client can tell when the engine
  restarted without waiting for a heartbeat.
  [#6213](https://github.com/griptape-ai/griptape-nodes-engine/issues/6213)
- `CloseWorkflowRequest`, also an MCP tool, closes an open workflow.
  [#6205](https://github.com/griptape-ai/griptape-nodes-engine/issues/6205)
- `DescribeNodeTypeRequest` takes `include_metadata`, `include_tooltips`, and `include_ui_options`,
  so callers can leave those parts out of the response.
  [#5919](https://github.com/griptape-ai/griptape-nodes-engine/issues/5919)
- `ListOpenWorkflowsRequest`, also an MCP tool, lists the open workflows.
  [#6221](https://github.com/griptape-ai/griptape-nodes-engine/issues/6221)
- ForEach Group and ForLoop Group have a "Flatten Results" setting that merges the lists each
  iteration returns into one flat `results` list. "Flatten Depth" limits how many levels it
  flattens.
  [#6315](https://github.com/griptape-ai/griptape-nodes-engine/issues/6315)
- The engine can keep several workflows open at once, one per editor tab. Opening a workflow no
  longer closes the one already open.
  See [Transports](docs/guides/transports.md#open-workflows).
  [#6231](https://github.com/griptape-ai/griptape-nodes-engine/issues/6231)
- Open workflows reported to clients, such as in the heartbeat's `open_workflows`, now include
  `display_name` and `is_saved`.
  [#6221](https://github.com/griptape-ai/griptape-nodes-engine/issues/6221)
- `OpenWorkflowRequest`, also an MCP tool, opens a saved workflow or a new unsaved one alongside
  any already open.
  [#6221](https://github.com/griptape-ai/griptape-nodes-engine/issues/6221)
  [#6241](https://github.com/griptape-ai/griptape-nodes-engine/issues/6241)
- Results of requests that open, load, or save a workflow now include `open_workflow`, the workflow
  open after the request.
  [#6199](https://github.com/griptape-ai/griptape-nodes-engine/issues/6199)
- `SaveWorkflowRequest` takes `continue_in_copy`, which keeps you working in the new file after a
  Save As or versioned save. See [Transports](docs/guides/transports.md#open-workflows).
  [#6228](https://github.com/griptape-ai/griptape-nodes-engine/issues/6228)
- Requests about a saved workflow, such as `RenameWorkflowRequest` and `DeleteWorkflowRequest`, now
  take a `workflow_id`, which stays the same when the workflow is renamed or moved. See
  [Transports](docs/guides/transports.md#open-workflows) for the full list.
  [#6227](https://github.com/griptape-ai/griptape-nodes-engine/issues/6227)
- Clients now receive `WorkflowOpenedEvent` and `WorkflowClosedEvent` when a workflow opens or
  closes. See [Transports](docs/guides/transports.md#getting-results-back).
  [#6213](https://github.com/griptape-ai/griptape-nodes-engine/issues/6213)
- `WorkflowNotOpenResultFailure` now lists the open workflows in `open_workflows`.
  [#6234](https://github.com/griptape-ai/griptape-nodes-engine/issues/6234)

### Changed

- **Breaking:** `ExecutionEvent` and `ProgressEvent` now name their workflow in `open_workflow_id`
  instead of `workflow_id`, matching results.
  See [MIGRATION.md](MIGRATION.md#execution-events-name-their-workflow-in-open_workflow_id).
  [#6240](https://github.com/griptape-ai/griptape-nodes-engine/issues/6240)
- **Breaking:** `EngineHeartbeatResultSuccess.current_workflow_id` is removed. Read
  `open_workflows` instead.
  [#6261](https://github.com/griptape-ai/griptape-nodes-engine/issues/6261)
- Starting the engine, switching projects, and refreshing the workflow registry are faster on
  projects with many workflows. Scanning 500 workflows takes about 280 ms instead of 770 ms.
- Opening a Griptape-provided workflow now opens an unsaved copy.
  [#6229](https://github.com/griptape-ai/griptape-nodes-engine/issues/6229)
- An MCP session without an `X-Griptape-Workflow-Id` header now stays on the workflow it last used,
  instead of moving to another open workflow when that one closes.
  [#6234](https://github.com/griptape-ai/griptape-nodes-engine/issues/6234)
- `RunWorkflowFromScratchRequest` and `RunWorkflowFromRegistryRequest` now ignore the envelope's
  `open_workflow_id`, so they no longer fail when it names a closed workflow.
  [#6198](https://github.com/griptape-ai/griptape-nodes-engine/issues/6198)
- `RequestClient` now receives results on its own topic instead of the `response` topic every
  connected editor receives.
  [#6240](https://github.com/griptape-ai/griptape-nodes-engine/issues/6240)
- A result's `open_workflow_id` is now `null` for requests about the engine rather than one
  workflow, such as `ClearAllObjectStateRequest`, instead of echoing the id the request was sent
  with. See [Transports](docs/guides/transports.md#getting-results-back).
  [#6213](https://github.com/griptape-ai/griptape-nodes-engine/issues/6213)
- Requests that name no workflow, sent from an MCP session without one or directly to an `Engine`,
  now act on none. Requests that need a workflow fail with `WorkflowNotNamedResultFailure` instead
  of answering as if it were empty. Node library code that reads the current workflow from a thread
  it started itself now finds none. Start the thread with `asyncio.to_thread` to keep the node's
  workflow.
  [#6235](https://github.com/griptape-ai/griptape-nodes-engine/issues/6235)
- `SetWorkflowContextRequest` and `EnsureWorkflowAndFlowRequest` now fail for an unknown `unsaved:`
  name instead of creating a workflow for it.
  [#6221](https://github.com/griptape-ai/griptape-nodes-engine/issues/6221)

### Removed

- **Breaking:** The MCP server and chat agent no longer offer `ExecuteNodeRequest` as a tool. Use
  `ResolveNodeRequest` to run a single node.

### Fixed

- A closed unsaved workflow no longer stays in the workflow list or reopens as an empty canvas.
  [#6232](https://github.com/griptape-ai/griptape-nodes-engine/issues/6232)
- `SetWorkflowContextRequest` and `EnsureWorkflowAndFlowRequest` no longer open a saved workflow
  without its nodes, which made the next save erase the file.
  [#6221](https://github.com/griptape-ai/griptape-nodes-engine/issues/6221)
- Deleting the current flow by name no longer leaves the engine sending requests to the deleted
  flow until it restarts.
  [#6305](https://github.com/griptape-ai/griptape-nodes-engine/issues/6305)
- Directory parameters set to an absolute, `~`, or `file://` path containing `{###}`, such as
  `/renders/shot_v{###}`, now create the next free version folder instead of failing with
  "missing required variables: _index".
  [griptape-nodes-library-standard#945](https://github.com/griptape-ai/griptape-nodes-library-standard/issues/945)
- A workflow file that fails to load no longer stays open half built, blocking the next workflow
  from opening.
  [#6260](https://github.com/griptape-ai/griptape-nodes-engine/issues/6260)
- Renaming a workflow that isn't open no longer saves the open workflow under the new name and
  deletes the renamed workflow's file.
  [#6227](https://github.com/griptape-ai/griptape-nodes-engine/issues/6227)

## [0.108.1] - 2026-11-18

### Changed

- Video features now use `ffmpeg` and `ffprobe` from your `PATH` when both are installed, instead
  of downloading their own copy, so they work on networks that block the download. Binaries
  supplied through the `ffmpeg_directory` setting still take priority over `PATH`.

### Fixed

- Load 3D's Save Snapshot fills the node's `image` output again: a serialized artifact dict
  keeps its `metadata` when it's normalized into an artifact.
  [#6311](https://github.com/griptape-ai/griptape-nodes-engine/issues/6311)
- Reloading libraries, switching projects, or updating a library no longer marks a library that
  registers an artifact provider as flawed with a "duplicate friendly name" error. Unloading a
  library now removes its artifact providers, so the next load registers its current provider code.
  [#6307](https://github.com/griptape-ai/griptape-nodes-engine/issues/6307)
- Deleting the current flow with `DeleteFlowRequest(flow_name=...)` no longer leaves it as the
  current flow, which sent later requests to a flow that no longer existed until the engine
  restarted. [#6305](https://github.com/griptape-ai/griptape-nodes-engine/issues/6305)
- A directory parameter set to an absolute, `~`, or `file://` folder containing `{###}`, such as
  `/renders/shot_v{###}`, now creates the next free version (`shot_v001`, `shot_v002`, ...)
  instead of failing with "missing required variables: _index". A folder without `{###}` is still
  used exactly as given.
  [griptape-nodes-library-standard#945](https://github.com/griptape-ai/griptape-nodes-library-standard/issues/945)
- End Flow's `result_details` now shows only the current run's `[SUCCEEDED]` or `[FAILED]` status.
  Before, it added another status line on every run when nothing was connected to it, and saving
  kept the extra lines in the workflow.
  [#6304](https://github.com/griptape-ai/griptape-nodes-engine/issues/6304)
- Running a node again while another node is still running no longer fails with only the node's
  name as the error. Before, the node also refused every later run until the other node finished,
  and then ran by itself anyway.
  [#5562](https://github.com/griptape-ai/griptape-nodes-engine/issues/5562)
- On Windows, a second Griptape Nodes process no longer takes a port the first one is already
  serving on. Both processes previously advertised the same address while only one answered, so
  files saved by one — a diagnostics bundle, a generated image — could come back as "not found"
  in the editor. A server that has to move to another port because the one it asked for is taken
  now logs a warning naming both ports.
  [#6186](https://github.com/griptape-ai/griptape-nodes-engine/issues/6186)

## [0.108.0] - 2026-11-10

### Added

- Node libraries can read the destination a connected `File Output Settings` node supplies with
  `GetConnectedFileDestinationRequest`, which works in a worker, and rebuild it with
  `file_destination_from_spec`. `GetConnectedDirectoryDestinationRequest` and
  `GetConnectedFileSequenceDestinationRequest` do the same for directory and file sequence outputs.
  [#5971](https://github.com/griptape-ai/griptape-nodes-engine/issues/5971)

### Changed

- `local_objects.drop` and `local_objects.drop_all` now free a library's object as soon as they
  are called, even while nodes are running, instead of waiting until no node is running. A library
  switching models now frees the old model before loading the new one, rather than holding both
  in GPU memory until the run ends.

### Fixed

- Directory parameters built with `ProjectDirectoryParameter` now use an absolute, `~/...`, or
  `file://` path as the destination instead of nesting it inside the outputs directory. A plain
  name still goes through the situation template and is versioned. Web addresses are rejected with
  an error.
  [#6237](https://github.com/griptape-ai/griptape-nodes-engine/issues/6237)
- Nodes running in a worker or inside an Isolated Execution group now save with the name, location
  and "If File Exists" policy from a connected `File Output Settings` node, instead of their own
  defaults.
  [#5971](https://github.com/griptape-ai/griptape-nodes-engine/issues/5971)
- A saved workflow run without `--project-file-path` now fails when its configured project (the
  `project_file` setting, else the workspace's `griptape-nodes-project.yml`) cannot be activated,
  instead of running on system defaults.
  [#6214](https://github.com/griptape-ai/griptape-nodes-engine/issues/6214)
- Running a saved workflow from the command line no longer writes `storage_backend` to your config
  file, so it no longer switches the editor's storage backend. `--storage-backend` now applies to
  the run it is passed to instead of the next one, and leaving it out uses the configured backend
  instead of `local`.
- A loop body copy of a node now keeps every value the canvas node holds, including inputs fed by
  connections, so a node whose parameters depend on an input (such as a diffusers node whose
  `image_references` depends on `pipeline`) no longer loses them when the loop runs. The copy's
  connections are made the way a saved workflow makes them, so they push nothing into nodes while the
  body is still being assembled, and a saved value the copy refuses on a connected input is logged and
  skipped instead of stopping the loop.
  [#6104](https://github.com/griptape-ai/griptape-nodes-engine/issues/6104)
- `ForEach Group`, `For Loop Group` and other loop groups show one way in and one way out, `Start Loop`
  and `On Complete`. The second `Flow In` / `Flow Out` pair, which nothing read at run time, is gone, so a
  chain wired through `Flow Out` no longer stops silently at the loop. Workflows saved with connections on
  `Flow In` or `Flow Out` load unchanged and the connections move to `Start Loop` and `On Complete`.
  [#6250](https://github.com/griptape-ai/griptape-nodes-engine/issues/6250)
- A loop with nodes in its body no longer collects an empty list when the start node's
  `current_item` or `index` is wired straight into the end node's `new_item_to_add`. A ForEach or
  For Loop group whose own `current_item` or `index` is wired into its own `new_item_to_add` now
  runs and collects the items instead of being skipped by the run.
  [#6238](https://github.com/griptape-ai/griptape-nodes-engine/issues/6238)
- `make run` and `make run/refresh` no longer fail with "The syntax of the command is incorrect"
  on Windows when make runs recipes through `cmd.exe`.
  [#6174](https://github.com/griptape-ai/griptape-nodes-engine/issues/6174)
- A node now saves where a `File Output Settings` node wired to it says when the wire crosses a
  group boundary: the node inside the group and the settings node outside it, the other way round,
  or each in its own group. Before, it saved with its own default name, location and
  existing-file policy.
  [#6146](https://github.com/griptape-ai/griptape-nodes-engine/issues/6146)
- A loop run locally with `run_in_order` off no longer collects the item of a pass that exited
  through `skip_iteration`, so filter loops return the filtered list in parallel too. Loops in an
  isolated or published execution environment still collect skipped passes.
  [#6247](https://github.com/griptape-ai/griptape-nodes-engine/issues/6247)
- Agents can fill `ParameterList` inputs such as `items` on Create Image List. A single-item
  connection aimed at the list itself now fails with a message saying to add a slot with
  `AddParameterToNodeRequest(parent_container_name=...)` and connect to the slot it returns. The
  request's tool description and the `griptape-nodes-workflows` skill teach the same steps.
  [#5147](https://github.com/griptape-ai/griptape-nodes-engine/issues/5147)
- A process running the engine no longer risks crashing with a segmentation fault as it exits after
  refreshing a preview or syncing workflows. The threads that watch those files now stop before
  Python shuts down.

## [0.107.0] - 2026-11-06

### Added

- A request envelope (`EventRequest`, and each request in an `EventRequestBatch`) now has an optional
  `open_workflow_id` beside `request_id`, naming the open workflow the request runs in.
  `EventManager.handle_request` and `ahandle_request` read it from `result_context`, as they read
  `request_id`, and echo it on the result envelope, where it stays apart from any `workflow_id` in
  the result itself. A request that acts on a workflow fails with `WorkflowNotOpenResultFailure`
  without running when its `open_workflow_id` names no open workflow, and with
  `WorkflowNotNamedResultFailure` when it leaves the id out while none or several are open; requests
  about the engine, such as `EngineHeartbeatRequest`, ignore it. See
  [Transports](docs/guides/transports.md#sending-requests).
- Execution events, such as the current node, parameter value updates and a run's end, and streamed
  progress events now have a `workflow_id` naming the open workflow they belong to. A result's
  `open_workflow_id` now names the workflow the request acted on even when the request left it out,
  such as the only open workflow, a run's own workflow, or the workflow a load opened. See
  [Transports](docs/guides/transports.md#getting-results-back).
- A `FileFormat` trait marks a parameter's value as a file format of a given kind (`image`, `video`,
  `audio`, `threed`). It renders the kind as the `file_format` UI option, which the editor copies onto
  a Start Flow parameter and the workflow shape reports, so a host running the workflow can offer only
  the formats it can open.
  [#6193](https://github.com/griptape-ai/griptape-nodes-engine/issues/6193)
- `File`, `FileDestination`, `Directory` and `FileSequence` now keep the workflow they were built in,
  or take one as `workflow`, so node code that writes from a `threading.Thread` or thread pool
  resolves `{outputs}` in the node's workflow. `ProjectFileDestination.from_situation_in_workflow`
  does the same for a situation.
- `EngineHeartbeatResultSuccess` now reports `engine_run_id`, which changes every time the engine
  starts. Workflow ids last only until a restart, so a client that sees a new `engine_run_id` drops
  the workflow ids it kept. Unlike `session_id`, it never survives a restart.
- `EngineHeartbeatResultSuccess` now lists every open workflow in `open_workflows`. The
  `current_workflow` fields describe the one opened last.
- Advanced libraries can offer their own request types as tools on the engine's MCP server by
  returning them from `get_mcp_tools()`. The chat sidebar lists loaded libraries with tools under
  "Libraries" in the "MCP servers" dropdown.
- A list parameter's element details now include `row_input_types`, the types a new entry accepts,
  even when the list has no entries yet. An editor can use it instead of copying the engine's rules.
- MCP clients can now name the workflow their tool calls act on with an `X-Griptape-Workflow-Id`
  header. A client that sends none works, for the rest of its MCP session, on the workflow its own
  `EnsureWorkflowAndFlowRequest` or `SetWorkflowContextRequest` opened or selected. Either keeps
  reaching the workflow after saving a Griptape-provided template continues it in a copy. The
  editor's chat agent, including the tools libraries give it, acts on the workflow its message was
  sent from. See [Connect External MCP Clients](docs/guides/mcp/external_clients.md#choose-the-workflow).
- Nodes now have a read-only `workflow` property naming the workflow they were added to, or `None`
  for a node that was never added to one, such as during its `__init__`.
- `RefreshProjectTemplatesRequest` re-checks every path in `projects_to_register` and loads the
  projects that have become reachable since the engine started, such as projects on a network drive
  that mounted late, without restarting the engine.
  [#6134](https://github.com/griptape-ai/griptape-nodes-engine/issues/6134)
- Every request result now carries `engine_id` on its envelope, naming the engine that sent it, so
  a client that reaches an engine through a session topic knows which engine holds the session.
- The sidebar agent leaves out a skill whose `SKILL.md` frontmatter sets
  `disable-model-invocation: true`, so a skill can stay in `.agents/skills` without the agent
  using it.
- The engine log now warns when a skill's `description` is longer than 1,024 characters or its
  frontmatter sets fields that Griptape Nodes ignores, such as `allowed-tools`.
- The `Widget` trait takes a `synced_parameters` list naming other parameters on the node that a
  custom widget reads and writes directly, so a node no longer copies them into the widget's own
  value. See
  [Custom Widgets](https://docs.griptapenodes.com/en/stable/development/custom_nodes/custom_widgets/).
  [#4639](https://github.com/griptape-ai/griptape-nodes-engine/issues/4639)
- Every workflow now has a `workflow_id` that the engine gives it while it runs. It stays the same
  when the workflow is saved, renamed, or moved, and when the engine rescans the workspace, but it
  is not saved in the workflow's file, so a restarted engine gives the workflow a new one. Results
  that name a workflow now also report its id, such as `GetWorkflowContextSuccess.workflow_id` and
  `EngineHeartbeatResultSuccess.current_workflow_id`.

### Changed

- **Breaking:** A saved workflow file's `build_workflow()` no longer opens a workflow. It builds into
  the workflow its caller opened, and `aexecute_workflow()` opens the file when it runs on its own.
  Code that runs a saved file by awaiting `build_workflow()` directly must open the workflow first
  with `GriptapeNodes.ContextManager().push_workflow(file_path=...)`, or call
  `GriptapeNodes.WorkflowManager().run_workflow()`, which opens it when none is open. Files saved
  before keep working unchanged.
- **Breaking:** `SetWorkflowContextRequest` and `EnsureWorkflowAndFlowRequest` now open a new
  unsaved workflow only from a `workflow_name` of `unsaved:` followed by 32 lowercase hex digits,
  the form the engine mints. Any other `unsaved:` name fails. Leave `workflow_name` out to have the
  engine pick one, and read it from the result.
- **Breaking:** The `Workflow` class in `griptape_nodes.node_library.workflow_registry` changed for
  node libraries that use it. `Workflow.file_path` is read-only: move a workflow's file with
  `MoveWorkflowRequest`. The constructor now takes a `workflow_id`, and `Workflow.from_disk` is
  gone: register a workflow file with `RegisterWorkflowRequest`. The registry's
  `clear_all_workflows` is gone: rescan the workspace with `RefreshWorkflowRegistryRequest`.
- **Breaking:** `SetWorkflowContextRequest` and `EnsureWorkflowAndFlowRequest` now fail for a
  `workflow_name` that no registered workflow has, instead of opening a blank workflow under that
  name. To start a new workflow, leave `workflow_name` out and pass `display_name`.
  `ContextManager.push_workflow(workflow_name=...)` with such a name opens a new unsaved workflow
  with that display name and returns its `unsaved:<id>` name. `push_workflow(file_path=...)` with a
  path that has no file opens a new unsaved workflow in that file's folder, whose `absolute_path` on
  `ContextManager.get_current_workflow()` is `None`.
- **Breaking:** `RunWorkflowFromRegistryRequest` with `run_with_clean_slate=False` now fails while
  a workflow is open, instead of loading the second workflow into the open one, since only one
  workflow is open at a time. Clear the open workflow first with `ClearAllObjectStateRequest`, or
  send `run_with_clean_slate=True`. Likewise, `GriptapeNodes.ContextManager().push_workflow()` and
  its `workflow()` block now refuse while a workflow is open.
- A list parameter connected to a whole list now keeps its own entries. The node reads the
  connected list's items first, then the entries added by hand, instead of ignoring the entries.
- "Add Library" now downloads only a library's metadata file when inspecting a Git repository,
  instead of every file in the latest commit. Repositories with large files inspect much faster,
  especially on slow connections.
  [#4836](https://github.com/griptape-ai/griptape-nodes-engine/issues/4836)
- `MergeWorkflowBranchRequest` now fails while the branch or its source is the open workflow. The
  merge removes the branch and rewrites the source's file, which the open workflow's next save
  would write over. Open another workflow first.
- Creating a global variable with `CreateVariableRequest` now fails when no workflow is open,
  instead of storing it for the whole engine.
- The library warning about components older than the ones Griptape Nodes runs on now suggests
  resetting the library when those versions are left over from an earlier install, and links to a
  new troubleshooting section in the Libraries guide.
  [#6098](https://github.com/griptape-ai/griptape-nodes-engine/issues/6098)
- The sidebar agent now reads a skill's bundled files with read-only file tools, so it can look
  through the skill's folder and read scripts, images, and PDFs as well as text. It still can't run
  scripts.
- A node whose library runs in a separate process now fails with "no workflow was open when it was
  sent" when its `ExecuteNodeRequest` names no open workflow (`orchestrator_workflow_id`), instead of
  running outside any workflow. Running a node from an open workflow always names it.

### Deprecated

- The `WorkflowRegistry` classmethods `generate_new_workflow`, `ensure_unsaved`,
  `delete_workflow_by_name`, `clear_user_workflows`, and `rekey_workflow` are deprecated and log a
  warning when called. They will be removed in 0.110.0. Use `RegisterWorkflowRequest`,
  `SetWorkflowContextRequest`, `DeleteWorkflowRequest`, `RefreshWorkflowRegistryRequest`, and
  `MoveWorkflowRequest` or `RenameWorkflowRequest` instead.

### Removed

- **Breaking:** Manager methods that acted on whichever workflow was open are removed. Call the `_in`
  variant with the node's workflow, for example `FlowManager.get_parent_flow_in(self.workflow, name)`.
  `cancel_flow_run` becomes `cancel_all_runs_in(workflow)`, and the `ContextManager` path getters
  become `absolute_path` and `working_directory` on `get_current_workflow()`.
  `FlowManager.cancel_run` now requires `flows`; use `cancel_run_in(workflow, run_id)`.
  Removed: `ObjectManager.add_object_by_name`, `del_obj_by_name`; `FlowManager.get_parent_flow`,
  `reparent_flow`, `flow_state`, `unresolve_all_nodes_in_flow`, `clear_execution_queue`,
  `cancel_flow_run`, `has_connection`, `get_connections_on_node`, `get_connected_output_parameters`,
  `get_connected_input_parameters`, `get_connected_input_from_node`,
  `get_connected_output_from_node`, `get_start_node_queue`, `get_start_node_from_node`,
  `get_prev_node`; `ContextManager.get_current_workflow_file_path`,
  `get_current_workflow_working_directory`.

### Fixed

- The File Browser dialog's file preview no longer sends the entire file as a data URL for images
  over 10 MB that Pillow can't decode, which could hang the engine base64-encoding a large or
  multi-part sequence frame (e.g. EXR). Those files now get no preview instead. Images Pillow can
  decode still get a thumbnail regardless of file size.
- A data node fed by a ForEach or ForLoop Start's `current_item` or `index` now re-evaluates on every
  pass of every run, not only the first. On later runs it kept its value from the last pass of the
  previous run and fed it to every pass.
  [#5751](https://github.com/griptape-ai/griptape-nodes-engine/issues/5751)
- `InspectLibraryRepoRequest` now honors a `url@ref` suffix on `git_url` (for example
  `user/repo@stable`), as `DownloadLibraryRequest` already does, instead of failing to reach the
  repository. `ref` is now optional and overrides the suffix when set.
- Inspecting a library from a Git repository in the Add Library modal no longer blocks the engine
  while the repository is fetched, which could drop the editor's connection on Windows.
  [#4836](https://github.com/griptape-ai/griptape-nodes-engine/issues/4836)
- Saving or copying a node keeps the item types of its lists. A list whose type a node set while
  running, such as Display List's, loads as `list[Thing]` instead of `list[list[Thing]]`, and a row
  the node typed on its own, such as an `int` row beside `str` rows, keeps its value instead of
  failing to load. Workflows saved before this fix still load their list types as saved.
- A data node fed by a node that runs again now recomputes instead of passing on its earlier
  output. Before, pressing Run a second time, or a later pass of a For Loop or For Each group,
  could hand the next node the previous run's value: for example, Merge Texts kept its first
  result while the Agent feeding it wrote new text.
- While, Retry and For Each groups now end, repeat, skip or break the loop according to the branch
  the loop body took. Before, a node on a branch that was not taken could still run, and its exit
  then counted as taken: a group whose body reached "Done" could run again, and a For Each group
  whose body reached "Loop Complete" could break out of the loop.
  When several body nodes are wired into the same exit, every wire is now checked, not only the
  first one drawn, so the result no longer depends on the order the connections were made.
- A loop no longer counts the entries of a list twice when the list is also connected as a whole
  list. After the loop ran, the list read, and saved, its own entries a second time.
- A data node with no control connections that reads, directly or through other data nodes, from a
  node on the control path now shows this run's value when the workflow is run again. Before, in
  "parallel" execution mode it could keep the previous run's value, or read a blank value, because
  it ran at the same time as the node feeding it.
- Renaming the open workflow no longer closes it and reloads it from its file, so its canvas and
  node results are no longer reset. It stays open under the new name.
- Resolving a node downstream of a `ForEach` loop while the loop is still running no longer leaves
  the workflow stuck as running. The downstream node now runs once the loop finishes, and later
  runs of it are no longer refused with "already executing".
  [#5754](https://github.com/griptape-ai/griptape-nodes-engine/issues/5754)
- Resolving a node that reads a `ForEach` or `ForLoop` End's `results`, after editing an input to
  the loop body, now runs the loop again and finishes. Before, the loop never started, the body ran
  once outside the loop with a stale `current_item`, and the resolved node stayed running forever.
- Running a node placed after a `ForEach` loop no longer fails with a `KeyError` naming a node from
  outside the loop, once every iteration has finished, when a node in the loop body reads an input
  from that outside node. The run now completes and the node after the loop gets every iteration's
  results. Other nodes outside the loop that read the same outside node, such as a `Display Text`,
  now show this run's value instead of the previous run's.
  [#5753](https://github.com/griptape-ai/griptape-nodes-engine/issues/5753)
  [#5747](https://github.com/griptape-ai/griptape-nodes-engine/issues/5747)

## [0.106.0] - 2026-11-02

### Added

- `claude-haiku-5-5` is available in Griptape Cloud model dropdowns and the chat sidebar, with
  image input. [#5987](https://github.com/griptape-ai/griptape-nodes-engine/issues/5987)
- `DescribeNodeTypeRequest` now reports each parameter's `element_type` and, for a `ParameterList`, its
  `max_items`, so clients can tell multi-input parameters from plain list inputs without creating a node.
  [#5918](https://github.com/griptape-ai/griptape-nodes-engine/issues/5918)
- A library's nodes can now run on another computer's Griptape Nodes engine while you keep working
  in your own editor. Several people can share that computer: it runs one person's run at a time,
  frees the previous person's models when it passes to the next, and the run toolbar shows a run
  that waits for it as queued. See
  [Running Nodes on Another Computer](https://docs.griptapenodes.com/en/stable/guides/run_nodes_on_another_computer/).
- Node libraries can read the inputs and outputs of an imported workflow's flow with
  `GetWorkflowShapeRequest`, which also works from a node running in a worker.
  [griptape-nodes-library-standard#883](https://github.com/griptape-ai/griptape-nodes-library-standard/issues/883)
- `LoadMetadataForAllLibrariesRequest` now takes `include_git_info`. Pass `false` to skip the git
  lookups behind `git_remote` and `git_ref`, which take several git processes per library, when
  only the library schemas are needed.
  [#5943](https://github.com/griptape-ai/griptape-nodes-engine/issues/5943)
- MCP clients can now call `GetFlowSummaryRequest` to see a flow's nodes, the values set on them,
  their multi-inputs, and their connections in one compact request, instead of
  `ListNodesInFlowRequest` and a full `GetAllNodeInfoRequest` per node. Outputs, run results, and UI
  state are left out. [#5967](https://github.com/griptape-ai/griptape-nodes-engine/issues/5967)
- Model downloads can be paused with `PauseModelDownloadRequest` and resumed with
  `ResumeModelDownloadRequest`, and stay paused across engine restarts. Resuming skips files that
  already finished. Nodes won't run on a paused or failed download.
  [#4563](https://github.com/griptape-ai/griptape-nodes-engine/issues/4563)
- Three strict-mode rules flag node code that behaves differently in a separate process than
  in-process: `graph-access-while-loading` (asking about connections or other nodes while the node
  loads), `state-read-bypassing-requests` (reading a manager instead of sending a request), and
  `state-outside-parameters` (keeping state set by `after_value_set` or a connection hook on the
  node instead of in a parameter). Each warns where the node runs in-process and fails the node's run
  in a separate process.
  [#5955](https://github.com/griptape-ai/griptape-nodes-engine/issues/5955)
- `validate_empty_parameter()` takes a `skip_if_connected` option for use in
  `validate_before_workflow_run`, which runs before connections deliver their values. With it, a
  parameter that a connection feeds is not reported as blank.
  [#5889](https://github.com/griptape-ai/griptape-nodes-engine/issues/5889)

### Changed

- **Breaking:** A node whose library runs in a separate process now runs there on a copy loaded the
  way a saved workflow reopens, with the same parameters and types as the node in the editor,
  including parameters added in the editor, by requests, and by its value hooks. `after_value_set`
  no longer runs in that process, and nothing the node's code sends while the copy loads reaches the
  workflow. A node whose `process` relied on state its `after_value_set` set needs to keep that
  state in a parameter; see
  [Node Isolation with Workers](docs/development/custom_nodes/node_isolation_with_workers.md#the-rules-that-keep-a-worker-identical-to-running-in-process).
  [#5955](https://github.com/griptape-ai/griptape-nodes-engine/issues/5955)
- The built-in chat now starts each message with the available node types and the current flow, so
  it builds a change in one `EventRequestBatch` call instead of first making discovery calls.
  [#5909](https://github.com/griptape-ai/griptape-nodes-engine/issues/5909)
- `StartFlowRequest`, `StartFlowFromNodeRequest`, and `ResolveNodeRequest` sent while another run
  is in progress now wait for that run to finish and then start, instead of failing with "Flow is
  already running". Waiting runs start in the order they were sent, and a new `RunQueuedEvent` tells
  the editor each waiting run's place in line, with the `request_id` of the request that submitted
  it. Their results now carry the run's `run_id`. The new `ListRunsRequest` lists the run in
  progress and the waiting runs, `CancelRunRequest` withdraws a waiting run or stops the run in
  progress, and `CancelAllRunsRequest` cancels every run. Running a node while another node is
  running still adds it to that run, as before.
- A node's `validate_before_node_run` now runs in a worker thread instead of on the engine's event
  loop, so a slow check, such as reading a large or remote file, no longer freezes the editor and
  other flows while it runs. The node still waits for its own checks before it runs, and a failed
  check stops the run as before.
  [#5963](https://github.com/griptape-ai/griptape-nodes-engine/issues/5963)

### Fixed

- Workflow nodes that import their workflows at the same time, in parallel branches or in a loop
  set to "Run Group Items All at Once", no longer mix up which workflow each node's flow came from.
  Before, a node's flow could be saved as a reference to another node's workflow.
  [#5665](https://github.com/griptape-ai/griptape-nodes-engine/issues/5665)
- In a reopened workflow, removing or replacing a connection into a parameter its node rebuilt while
  loading, such as a ControlNet's provider settings, no longer fails with "Connection does not
  exist". Deleting that node no longer fails either. A connection into a parameter its node no
  longer has can also be removed, along with both of its nodes and their flow.
- A `ForEach Group`, `For Loop Group`, or `Retry Group` no longer fails to start with "Failed while
  restoring the saved value of '<node>.<parameter>'" when a body node's connected input holds a value
  that its own range no longer allows, such as a crop coordinate left over from a wider image. The
  loop body copy now leaves out values that its connections supply, in both execution modes. As a
  result, a body node's `validate_before_workflow_run` sees a connected input's default rather than
  the value shown on the canvas, the same as a node at the top level of the workflow.
  [#5889](https://github.com/griptape-ai/griptape-nodes-engine/issues/5889)
- A list fed by a connection keeps its items when its node is pasted together with the node feeding
  it, instead of coming back empty until that node runs again.
  [#5955](https://github.com/griptape-ai/griptape-nodes-engine/issues/5955)
- Setting a parameter that has a hard-limited slider or a min/max range to `None` no longer fails
  with "'>' not supported between instances of 'NoneType' and 'float'". `None` passed over a
  connection into an optional number parameter now goes through instead of stopping the flow.
  [#6063](https://github.com/griptape-ai/griptape-nodes-engine/issues/6063)
- A restarted model download no longer shows progress from 0%. Files finished on an earlier
  attempt now count as downloaded and toward the total.
  [#6087](https://github.com/griptape-ai/griptape-nodes-engine/issues/6087)
- When a saved value cannot be restored while a workflow or loop body is rebuilt, the error now
  includes the reason, such as "must be between 0 and 50", instead of only naming the parameter.
  [#5889](https://github.com/griptape-ai/griptape-nodes-engine/issues/5889)

## [0.105.0] - 2026-10-27

### Added

- Engine processes now read `GTN_APPEND_PYTHONPATH`, a list of folders added to the end of the
  module search path. Modules in those folders can be imported from nodes, but never replace the
  engine's own packages the way `PYTHONPATH` entries can.
- `CreateConnectionResultSuccess` now has a `replaced_connection` field, and its message names the
  connection, when the new connection replaced one on an input or control output that allows only
  one connection.
  [#5912](https://github.com/griptape-ai/griptape-nodes-engine/issues/5912)
- `CreateNodeResultSuccess` now has a `paired_node_name` field naming the End node that creating
  a For Each or For Loop Start node also creates, so clients don't create a second one.
  [#5911](https://github.com/griptape-ai/griptape-nodes-engine/issues/5911)
- A `DatePicker` trait gives a `str` parameter a calendar picker in the editor. The value is an
  ISO 8601 local date such as `2026-10-14`, or `2026-10-14T09:30` with `include_time=True`, so a
  node can read it with `date.fromisoformat`. Optional `min` and `max` bound the allowed dates.
  [#5890](https://github.com/griptape-ai/griptape-nodes-engine/issues/5890)
- Nodes that call a model provider directly, rather than through Griptape Cloud, can now take part
  in Griptape Cloud spending budgets. `BudgetAccessRequest` asks Cloud before the call and fails
  with the same "Budget stopped this run." message when a budget refuses it; if Cloud cannot be
  reached the call goes ahead. `ReportUsageRequest` sends the call's token counts afterwards, in the
  background, and Cloud prices them. See [Budgets for Direct Provider Calls](https://docs.griptapenodes.com/en/stable/development/custom_nodes/direct_provider_budgets/).
  [#5422](https://github.com/griptape-ai/griptape-nodes-engine/issues/5422)
- An "Isolated Execution in a worker" beta feature runs the nodes of groups and loops set to
  "Isolated Execution" in one background process that stays open for the session, instead of
  starting a new process each time the group or loop runs. The group's results no longer travel
  through Griptape Cloud, so Isolated Execution works on installs that can't reach it. Turn it on
  from the editor's Beta settings page.
- Advanced libraries can return execution and app event listeners from
  `get_execution_event_listeners()` and `get_app_event_listeners()`, for example to log or time
  every node a workflow runs. The engine registers them when the library loads and removes them
  when it unloads. See the
  [timing example](docs/development/custom_nodes/advanced_libraries.md#example-a-library-that-times-every-node-run).
  [#5779](https://github.com/griptape-ai/griptape-nodes-engine/issues/5779)
- Each `successful_libraries` entry from `LoadMetadataForAllLibrariesRequest` now reports how the
  engine's last attempt to load that library went, as `lifecycle_state`, `fitness`, `problems`,
  and `execution_env_failure`, so a library that failed to load can be told apart from one waiting
  for a refresh.
  [#5102](https://github.com/griptape-ai/griptape-nodes-engine/issues/5102)
- `ListNodeTypesInLibraryRequest` takes `include_metadata` to also return each node type's category,
  display name, description, and deprecation. MCP clients can survey every library's node types in
  one `EventRequestBatch` instead of reading library manifests off the engine's disk. It reads library
  metadata only, so it loads no node code.
  [#5962](https://github.com/griptape-ai/griptape-nodes-engine/issues/5962)
- New setting `max_loop_iterations_in_parallel` limits how many iterations of a loop set to
  "Run Group Items All at Once" run at the same time. Defaults to 0 (no limit).
  [#5067](https://github.com/griptape-ai/griptape-nodes-engine/issues/5067)
- MCP clients can now call `CancelFlowRequest` to stop a running flow and `UnresolveFlowRequest` to
  reset a flow's nodes, so an agent can recover a stuck run without reloading the workflow.
  [#5754](https://github.com/griptape-ai/griptape-nodes-engine/issues/5754)
- MCP clients can now call `ValidateFlowDependenciesRequest` to run a flow's pre-run checks without
  running it, so an agent can find wiring and configuration errors before spending a run on them.
  [#5917](https://github.com/griptape-ai/griptape-nodes-engine/issues/5917)
- Node libraries can build a `NodeError` for a failed provider call with `NodeError.from_missing_secret`,
  `NodeError.from_http_response` and `NodeError.from_request_exception`, instead of each library
  writing its own helpers. A refused API key links to the secret in Settings, and timeouts and
  failed connections get a plain message.
  [#5899](https://github.com/griptape-ai/griptape-nodes-engine/issues/5899)
- `NodeStartProcessEvent` is sent again before every node runs, and `NodeFinishProcessEvent` after,
  for every node the engine runs: regular nodes, nodes that run in a worker, group and loop nodes,
  and the nodes inside them. Both now carry `node_type`, `specific_library_name`, `flow_name`,
  `execution_id`, and `parent_execution_id`, and `NodeFinishProcessEvent` says how the run ended
  (`outcome`, `error_message`, `error`). Loop body nodes are named as on the canvas.
  [#5779](https://github.com/griptape-ai/griptape-nodes-engine/issues/5779)
- `ParameterList` takes `item_converters`, which convert each item whether it is set in its own row
  or arrives in a whole list. A whole list a node sets on its own list with `set_parameter_value`
  now becomes the list's items, as it does when set by request. See
  [Parameters](docs/development/custom_nodes/parameters.md).
- The engine now watches each local file the editor previews and sends a `StaticFileChanged` event
  when the file is saved, including saves from other apps, so the editor can show the new content.
  Turn it off with the `refresh_previews_on_file_change` setting, and cap how many files are watched
  with `refresh_previews_max_files` (1000 by default).
  [griptape-vsl-gui#3273](https://github.com/griptape-ai/griptape-vsl-gui/issues/3273)
- `ResetLibraryRequest` deletes a library's Python environments (`.venv` and `.venv-exec`) and
  builds them again, so a library whose packages are broken can be recovered without deleting
  folders by hand. When the engine has already loaded packages from the library, the reset finishes
  the next time the engine starts and the result reports `restart_required`.
  `LoadMetadataForAllLibrariesRequest` reports `reset_requires_restart` so a client can say so
  before the reset is confirmed.
  [#5102](https://github.com/griptape-ai/griptape-nodes-engine/issues/5102)

### Changed

- **Breaking:** The chat agent now asks before it runs workflows or nodes, generates images, or uses
  tools from your own MCP servers, so a question no longer spends credits unprompted. Such a turn
  ends `RunAgentRequest` with the calls in `output.pending_approvals` instead of running them, and
  they run only once a client answers with `ResolveToolApprovalsRequest`; see
  [Approvals](docs/guides/agent/approvals.md).
  [#5606](https://github.com/griptape-ai/griptape-nodes-engine/issues/5606)
- **Breaking:** The "Private Execution" option for groups and loops is now called "Isolated
  Execution": it runs them in a separate process, which keeps them apart but does not make them
  private. Workflows saved with "Private Execution" open with "Isolated Execution" selected. A
  workflow saved after this change opens in an older version with "Local Execution" selected. Node
  libraries that import `PRIVATE_EXECUTION` from `griptape_nodes.exe_types.node_types` need to use
  `ISOLATED_EXECUTION` instead.
- Opening, pasting, and editing large workflows spend less time after each request as the workflow
  grows. The engine used to check every node for pending editor updates after each request; it now
  checks only the nodes that changed.
- The editor no longer stalls while the engine saves a large image with its workflow metadata or
  makes an image preview.
- Loading libraries, at engine startup and on a library reload or project switch, no longer runs
  git several times per library or re-reads every package installed in the engine's environment.
  With three libraries installed, a reload takes about 0.2 seconds instead of 1.9.
  [#5940](https://github.com/griptape-ai/griptape-nodes-engine/issues/5940)
- A `NodeError` response over 16 KB now keeps its structure, with base64 data replaced by its length
  and strings over 2000 characters cut, instead of being dropped. It is dropped only if it is still
  too large.
  [#5899](https://github.com/griptape-ai/griptape-nodes-engine/issues/5899)
- Running a workflow spends less time between nodes. Before each node runs, the engine reads the
  project's variables, and it now works out `{workflow_dir}` once per read instead of once for
  every project directory.

### Fixed

- The sidebar agent no longer fails with "Request timed out" behind proxies that hold the TLS
  handshake for longer than 5 seconds. Model requests now allow 60 seconds to connect.
  [#5768](https://github.com/griptape-ai/griptape-nodes-engine/issues/5768)
- A chat message that reaches the agent's limit on steps per message no longer disappears from the
  conversation with an error. The agent's work up to the limit stays in the conversation, and the
  reply says it stopped, so sending "continue" picks up where it left off.
  [#5908](https://github.com/griptape-ai/griptape-nodes-engine/issues/5908)
- Griptape Cloud storage and file requests now keep the path in `GT_CLOUD_BASE_URL`. A base URL like
  `https://example.com/prefix` sent requests to `https://example.com/api/...`, dropping `/prefix`.
  [#5789](https://github.com/griptape-ai/griptape-nodes-engine/issues/5789)
- A value that reaches a node over a connection is no longer run through variable substitution
  again when the node copies it onto its own output. A save node's `Saved to: {outputs}/a.mp4`
  status wired into an End node now stays a macro on the End node too, so the saved workflow
  holds no absolute path. [#5897](https://github.com/griptape-ai/griptape-nodes-engine/issues/5897)
- The `execution_events` panel of a group set to Isolated Execution or to a library's environment
  no longer shows every event twice. It shows a "Starting:" line for each node again, and a
  "Finished:", "Failed:", or "Cancelled:" line when the node ends.
  [#5779](https://github.com/griptape-ai/griptape-nodes-engine/issues/5779)
- The engine reports that it is still initializing from the moment it starts, not only once library
  loading begins. An editor that connects during startup now waits for the engine instead of
  showing a connection error.
  [griptape-nodes-desktop#466](https://github.com/griptape-ai/griptape-nodes-desktop/issues/466)
- Library templates no longer disappear from the editor's library filters after switching
  projects. Switching now re-registers each library's templates against the new project.
  [#5765](https://github.com/griptape-ai/griptape-nodes-engine/issues/5765)
- **Create** on a workflow a library provides now makes a copy in your workspace even when the
  library did not mark it `is_template`, and saving an open library workflow writes a copy instead
  of overwriting the library's file. Before, **Create** opened the library's own file for editing.
- Removing or moving an item of a list parameter now updates the list that
  `GetParameterValueRequest` returns, reruns the nodes that read it, and lets the node react, as
  "Path Join" does when it recomputes its output. A node whose library runs in a separate process
  now receives its list inputs instead of an empty list.
- A row of a list parameter (for example `reference_images` on "Kling Omni Video Generation") now
  accepts a whole list, such as the output of "Create Image List", and adds its items to the list.
  [#2943](https://github.com/griptape-ai/griptape-vsl-gui/issues/2943)
- Workflows with a chain of more than about 1,000 connected nodes now run and accept edits. Before,
  passing a value down the chain failed with "maximum recursion depth exceeded". Passing values
  down long chains also takes less time.
- A `ForEach Group`, `For Loop Group`, or `Retry Group` whose body holds a node with a list
  parameter wired row by row from other nodes, such as `Merge Images`, no longer fails at the end of
  the run with "Attempted to set list ... some of its items are connected to other nodes".
  [#6013](https://github.com/griptape-ai/griptape-nodes-engine/issues/6013)
- Creating a For Each or For Loop Start node with `CreateNodeRequest` and no `position` in its
  `metadata` now creates and connects its End node, instead of failing with `'position'`.
  [#5910](https://github.com/griptape-ai/griptape-nodes-engine/issues/5910)
- Opening a workflow by running a file the registry doesn't know (for example, one outside the
  workspace) no longer shows a "GetWorkflowMetadata Failed" error. Its metadata is read from the
  file's header.
  [#5794](https://github.com/griptape-ai/griptape-nodes-engine/issues/5794)
- A node failing in a parallel run no longer cancels the other nodes running alongside it. Nodes
  that already started finish and show their results, nodes still waiting to start are skipped, and
  the run then reports the failure. Cancelling a run still stops every node.
  [#5893](https://github.com/griptape-ai/griptape-nodes-engine/issues/5893)
- A loop set to "Run Group Items All at Once" no longer floods the editor with events about the
  temporary copies of its body, which could make the editor report the engine as disconnected.
  [#5067](https://github.com/griptape-ai/griptape-nodes-engine/issues/5067)
- Switching projects no longer freezes the editor for about 25 seconds and stops a library's nodes
  from running for the rest of the session, when that library runs its nodes in a separate process
  and the new project's workspace contains saved workflows.
  [#5946](https://github.com/griptape-ai/griptape-nodes-engine/issues/5946)
- Saving a workflow right after updating one of its libraries now keeps parameter values whose
  type comes from that library, such as a node's mode dropdown. Before, the save dropped those
  values with a warning, and engines before 0.104.0 failed to save with "Missing stable
  namespace".
- A node's status no longer has project variables substituted into it during a run, so a status
  such as `Saved to: {outputs}/a.mp4` is saved with the workflow as written instead of as the
  absolute path. [#5897](https://github.com/griptape-ai/griptape-nodes-engine/issues/5897)
- Closing a workflow that contains node groups, such as a ForEach Group, no longer logs a
  "subflow doesn't exist" warning for each group.
  [#5746](https://github.com/griptape-ai/griptape-nodes-engine/issues/5746)
- Setting a whole list on an unconnected list parameter by request (an MCP client, an agent, a
  script) now fills the list's items, the same as entering them one by one in the editor. The
  request used to succeed while the node still read an empty list.
  [#5758](https://github.com/griptape-ai/griptape-nodes-engine/issues/5758)
- A node whose library runs in a separate worker process no longer waits up to 10 minutes when
  that process stops while starting up, for example because no license session was available
  for it. The run now fails right away and says that the process stopped and where to look.
- Running a node whose library runs in a separate process no longer deletes connections when the
  node reacts to a value by changing its wires, such as `Load Pipeline Component` in the Modular
  Diffusion library dropping every wire it fed after a run.
- A library whose nodes run in a worker process now starts its worker as soon as the library
  finishes installing. Its runs no longer fail with a "No module named" error after a first install
  until the engine restarts, and a library installed from Git while the editor is connected no
  longer goes without a worker until **Refresh Libraries**.
- Workflows behind a library's `workflow_nodes`, such as the Modular Diffusion "Preconfigured"
  nodes, are now listed under their library as soon as the library loads. Before, they appeared
  only after the node was placed, and a workspace change removed them again.

## [0.104.2] - 2026-10-20

### Fixed

- The agent chat on Windows no longer fails on every message with "`LocalWorkspaceBackend` only
  supports POSIX platforms" when the workspace has an `.agents/skills` folder. If a platform
  cannot load skills, the chat now answers without them instead of failing.

## [0.104.1] - 2026-10-13

### Fixed

- Unlocking a node that was locked before it ever ran now lets the next downstream run execute it.
  A run passing through a locked node marks it resolved without running it, and that state used
  to outlive the unlock, so the node was skipped until it was run directly.
  [#5766](https://github.com/griptape-ai/griptape-nodes-engine/issues/5766)
- The editor no longer shows a "GetConfigValue Failed" popup for `library.sandbox_enabled` at
  launch or on refresh. `GetConfigValueRequest` now succeeds with an empty value for a setting
  that is unset by default, and fails only for a key that names no setting.

## [0.104.0] - 2026-10-12

### Added

- The editor's "Enable beta features" switch now turns engine and library beta features off too,
  not only editor ones. It is saved as `beta_features.enabled`. Each feature keeps its own setting
  and gets it back when the switch is turned on again. `GTN_CONFIG_BETA_FEATURES__ENABLED=false`
  turns every beta feature off for one session.
  [#5710](https://github.com/griptape-ai/griptape-nodes-engine/issues/5710)
- With Griptape Cloud spending budgets, a node whose call a budget refuses fails with a message
  naming the node and every budget that refused, and the editor's "Run blocked" bar shows it, for
  example: "Budget stopped this run. 'Generate Poster' was blocked by the budget "Marketing Q3".
  Contact your Griptape administrator." A node with its Failure output wired takes that branch, as
  it does for any other error. Sidebar chat replies and the images they generate count against
  the open project's budgets, and a refusal there ends the reply instead. See
  [When a budget stops a run](https://docs.griptapenodes.com/en/stable/guides/editor/running_workflows/#when-a-budget-stops-a-run).
  [#5422](https://github.com/griptape-ai/griptape-nodes-engine/issues/5422)
- `GTN_ENGINE_CONFIG_DIR`, `GTN_ENGINE_DATA_DIR` and `GTN_ENGINE_STATE_DIR` move the engine's
  configuration, data and state directories without changing `XDG_*` for programs the engine
  starts, such as `uv`. Each names the final directory and must be an absolute path; relative
  values are ignored.
- Node libraries can open a file in the viewer application a user picked in the library's settings
  by sending `LaunchExternalViewerRequest`. The engine starts `<category>.viewer_executable` with
  the arguments in `<category>.viewer_args` followed by the file, and does not wait for it. When
  `fallback_to_os_default` is set and no viewer is chosen, it opens the file with the system's
  default application instead. Requests sent from a worker open the viewer on the user's machine.
  [#4942](https://github.com/griptape-ai/griptape-nodes-engine/issues/4942)
- Variables whose value is a list can now be used in `{VAR}` tokens, for example in a `Text` node,
  and are returned by `ListSubstitutablesRequest`. The list is substituted as text with one item
  per line.
  [#5833](https://github.com/griptape-ai/griptape-nodes-engine/issues/5833)
- Studios can run the engine inside an environment their own tools prepare, listing its libraries in
  the `GTN_LIBRARY_PATHS` environment variable and starting each library's worker inside that
  library's own environment with `worker.command_prefix`. Setting `library.provisioned_by` to
  `environment` makes those the only libraries that load, with nothing downloaded and no virtual
  environments built; `library.sandbox_enabled` lets the sandbox library load in that mode (or turns
  it off in any mode), and `ReloadSandboxLibraryRequest` reloads just the sandbox. See
  [Running in a Managed Environment](https://docs.griptapenodes.com/en/stable/guides/managed_environment/).
- `NodeErrorEvent` has an optional `error` field that holds a node failure in parts: the node's own
  message without the engine's "Attempted to execute node" wrapping or a leading node name, the
  exception type, one message per problem when a node fails validation, and anything the node
  attached with `NodeError`. When the engine wrote the failure itself, such as a worker that stopped
  responding, `error.message` is the engine's text. `ExecuteNodeResultFailure.error` carries the
  same parts back from the process the node ran in. `error_message` is unchanged.
  [#5733](https://github.com/griptape-ai/griptape-nodes-engine/issues/5733)
- Nodes can raise `NodeError` from `griptape_nodes.exe_types.core_types` to attach labelled values
  such as a request ID, the provider's response body, and up to three links, instead of putting
  them in the message text. A link is a web page or, when it starts with `#`, a place in the
  editor, such as the API key the node needs. They reach the editor in `NodeErrorEvent.error`, also
  when the node runs in a worker. See
  [Writing Error Messages](docs/development/custom_nodes/error_handling.md#writing-error-messages).
  [#5733](https://github.com/griptape-ai/griptape-nodes-engine/issues/5733)
- Execution events carry run times. `NodeResolvedEvent` and `NodeErrorEvent` have an optional
  `run_seconds` with how long the node ran, and `ControlFlowResolvedEvent` and
  `ControlFlowCancelledEvent` have one with how long the whole run took, so the editor can show where
  a run spent its time. An End Loop node's or group node's time includes the nodes inside it.
  [#5717](https://github.com/griptape-ai/griptape-nodes-engine/issues/5717)
- `PublicArtifactUrlParameter` has `aget_public_url_for_parameter()` and
  `adelete_uploaded_artifact()`. Nodes using them can upload multiple reference images concurrently
  without blocking other nodes or delaying "Stop". Uploads interrupted by "Stop" finish and are
  deleted in the background.
  [#5729](https://github.com/griptape-ai/griptape-nodes-engine/issues/5729)
- The engine installs and runs on Python 3.14 and 3.15.
  [#5863](https://github.com/griptape-ai/griptape-nodes-engine/issues/5863)
- A saved workflow placed in the sandbox library folder now appears as a node in the Sandbox
  Library, with the workflow's Start Flow and End Flow parameters as its inputs and outputs, so it
  can be reused inside another workflow. `RegisterSandboxNodeFromSourceRequest` accepts a saved
  workflow too. See "Turning a workflow into a node" in the libraries guide.
  [#5657](https://github.com/griptape-ai/griptape-nodes-engine/issues/5657)

### Changed

- **Breaking:** `ControlFlowResolvedEvent` sends a parameter value with no plain-data form as `null`
  instead of as its text, and no longer has `unique_parameter_uuid_to_values`.
- **Breaking:** In `SerializeFlowToCommandsResultSuccess` and
  `ExtractFlowCommandsFromImageMetadataResultSuccess`, each node's `element_modification_commands`
  lists `{"request_type": ..., "request": {...}}` entries, the form `EventRequestBatch` takes,
  instead of each request's fields alone, so each request reads back as its own type.
- **Breaking:** A request or event field typed `Any` that holds a griptape object, or a value JSON
  has no form for, fails to send with an error naming the payload. It used to be sent as the
  object's `to_dict()` or as its text. A result that fails to send this way answers its request
  with a generic failure naming the reason, instead of leaving the request without a reply.
  Annotate a field that carries parameter values `Value` so they send, as described in
  [`get_request_handlers`](docs/development/custom_nodes/advanced_libraries.md#get_request_handlers).
  See [MIGRATION.md](MIGRATION.md#parameter-values-keep-their-type).
- Copied nodes, and the workflow embedded in an exported PNG, are stored as JSON instead of pickle,
  and the embedded workflow is compressed, so exported PNG files are smaller. Nodes copied and PNG
  files exported by earlier versions still paste and load. A PNG exported by this version doesn't
  load its workflow in earlier ones.
- Serializing an event now walks its payload once instead of twice, cutting serialization cost —
  most noticeably on events with large parameter values.
- `ExecuteNodeRequest` results are no longer broadcast to clients by default. The request carries
  a node's run between its flow and the process it runs in, and no client uses the result.
- A failed run now reports `Attempted to run flow '<flow>'. Failed due to: ...` instead of
  `Failed to kick off flow with name <flow>. Exception occurred: ...`, and names the failed node
  once instead of twice. The old wording read as if the run never started.
- `GetParameterValueRequest` handled inside the engine, as from node code or
  `RetainedMode.get_value`, returns the parameter's value itself instead of a plain-data copy, so
  an artifact comes back as the artifact.
- Parameter values recorded in an image's workflow provenance name their type when JSON has none.
- A node in a library running in its own process fails with an error naming the parameter when an
  input or output has no plain-data form, instead of receiving or sending it as text. See
  [Parameter values](docs/development/custom_nodes/parameters.md#parameter-values) for the types
  that can cross.
- Image, video, audio, and 3D inputs set from a file path now store a macro path such as
  `{inputs}/cat.png` for files in a project directory or the workspace, and the absolute path
  otherwise, instead of copying the file into `staticfiles/` and storing a `localhost` URL.
  Workflows read those files from disk, so headless and published runs no longer need the
  desktop app running, and values saved as `localhost` URLs by earlier versions are read from
  disk too.
- Each engine now keeps its own workflow registry, reached through `engine.workflow_registry`, so
  engines in one process no longer share registered workflows. `WorkflowRegistry` classmethods
  still work and act on the current engine's registry.
- Nodes that upload media to Griptape Cloud for a public URL now resolve the storage bucket on the
  first upload and reuse it for later uploads. Adding such a node to a workflow no longer contacts
  Griptape Cloud.
  [#5729](https://github.com/griptape-ai/griptape-nodes-engine/issues/5729)
- The engine console no longer prints routine messages, such as library dependency installs,
  `Resolving <node>`, `Flow is complete.`, workflow saves, loop iterations, workflow sync, worker
  and session bookkeeping, and agent prompts and tool calls. A failed node is reported once, by the
  run that hit it, instead of at every layer with a full traceback. Set `log_level` to `DEBUG` to
  see the rest.
- `RunArbitraryPythonStringRequest` failures now start with the exception type, such as
  `ZeroDivisionError: division by zero`, instead of `ERROR: division by zero`. This is the text a
  node that runs Python code shows when the code fails.
  [#5733](https://github.com/griptape-ai/griptape-nodes-engine/issues/5733)
- The sandbox library now loads nodes from folders linked into it, and `~` and environment
  variables in `sandbox_library_directory` are expanded. A value that starts with `$` is still read
  as a secret name.
- Workflows saved by this version do not open in earlier versions. Saved workflow files store
  parameter values as readable data instead of pickle, and saving an unchanged workflow writes the
  same file each time, so saved workflows diff cleanly. Workflows saved by earlier versions still
  open.
  [#5441](https://github.com/griptape-ai/griptape-nodes-engine/issues/5441)
- A class in a request field typed `type`, such as `RegisterArtifactProviderRequest.provider_class`,
  is sent as `module:Qualname` instead of `module.Qualname`, the form parameter values name
  classes by.
- A parameter value with no plain-data form is no longer written to saved workflow files, so its
  node runs again when the workflow reopens. It is also left out of copied nodes, exported images,
  and the copy of a loop's or group's nodes that its iterations run, so those copies use the
  parameter's default. Values flowing into the loop from outside it still arrive. A default value
  with no plain-data form on a parameter added to a node is left out the same way. See
  [Parameter values](docs/development/custom_nodes/parameters.md#parameter-values) for the types
  that are saved, and how to make a class savable.
- Workflow registration at startup, on `RefreshWorkflowRegistryRequest`, and on project switch now
  reads and parses each workflow file's metadata header once instead of twice, and fetches the
  registered library list once per scan instead of once per file. Workspaces holding many workflows
  finish loading sooner.
  [#5770](https://github.com/griptape-ai/griptape-nodes-engine/issues/5770)

### Deprecated

- `pickle_control_flow_result` on `StartFlowRequest`, `StartFlowFromNodeRequest`,
  `StartLocalSubflowRequest`, `SaveWorkflowRequest`, `SaveWorkflowFileFromSerializedFlowRequest`,
  `PublishWorkflowRequest`, and the workflow executors, and the `--pickle-control-flow-result` CLI
  flag, have no effect. Flow results always travel as plain data. They will be removed in a later
  release.
- Nodes copied, and PNG files exported, by earlier versions still paste and load, with a warning,
  but a later release will stop reading them. Export the image again to keep its workflow loadable.
- `safe_unstructure` from `griptape_nodes.retained_mode.events.event_converter` is deprecated and
  will be removed in a later release. Use `encode_value` from `griptape_nodes.serialization.values`
  to turn a parameter value into plain data. It no longer uses a griptape object's `to_dict()`, or
  falls back to a value's text.
- `use_pickling` on `SerializeNodeToCommandsRequest` has no effect. Parameter values are always
  stored as plain data. It will be removed in a later release.

### Removed

- **Breaking:** Events' `json()` and `dict()` raise `TypeError`. `strict_json()`, `failure_json()`
  and `from_dict()` on events, and `to_json()` on payloads, are removed. Use the converters in
  `griptape_nodes.retained_mode.events.converters`: `engine` keeps parameter values' types for
  another engine process, `client` sends them as plain JSON.
  See [MIGRATION.md](MIGRATION.md#events-are-serialized-by-converters).
- **Breaking:** A library's manifest no longer picks where its nodes run. A library that declared
  `SuggestedWorkerMode(WORKER)`, or was set to "Isolated" through `worker_mode_override`, now loads
  into the engine process, and its `pip_dependencies` install into `<library>/.venv` on the engine's
  own import path, where they can conflict with the engine's packages. Declare
  `pip_dependencies_exec` to run its `process` in a worker instead. `WorkerModeCompatibility`,
  `SuggestedWorkerMode`, and `worker_mode_override` still parse but have no effect. See
  [MIGRATION.md](MIGRATION.md#libraries-no-longer-choose-a-worker) for the other removals.
  [#5420](https://github.com/griptape-ai/griptape-nodes-engine/issues/5420)
- **Breaking:** `StartFlowRequest` no longer accepts `wait_for_completion` or `completion_timeout_ms`.
  The request already answers once the run ends, so neither had any effect. Drop them from calls. To
  bound a run, wrap the call in `asyncio.wait_for` and send `CancelFlowRequest` on timeout.

### Fixed

- Directory cleanup now counts files in subfolders toward `max_directory_size_gb` instead of
  failing with a file-not-found error.
  [#5724](https://github.com/griptape-ai/griptape-nodes-engine/issues/5724)
- `DownloadLibraryRequest` now honors a `url@ref` suffix on `git_url`, checking out that branch,
  tag, or commit instead of failing to clone. An explicit `branch_tag_commit` still takes precedence.
- The engine console no longer prints the same error message more than once when a request, a
  node run, a workflow publish, or a cloud file upload or download fails.
- The warning logged when a library's dependencies cannot install under the engine's own versions
  now includes the installer's explanation, naming the requirement that conflicted.
  [#5748](https://github.com/griptape-ai/griptape-nodes-engine/issues/5748)
- Float, bool, and JSON (dict) variables now substitute into `{VAR}` tokens and appear in the
  variable picker. Before, a `{VAR}` token for one of these stayed in the text as typed. A float
  renders as `1.5`, a bool as `true` or `false`, and a dict as compact JSON.
  [#5839](https://github.com/griptape-ai/griptape-nodes-engine/issues/5839)
- The engine now pins `huggingface-hub<2` to prevent dependency conflicts that mark libraries as
  `FLAWED` on fresh installs.
  [#5752](https://github.com/griptape-ai/griptape-nodes-engine/issues/5752)
- Outputs of a node in a library running in its own process reach downstream nodes as the same
  types, instead of as plain dicts. Artifact classes a library defines itself, such as
  `VideoUrlArtifact`, arrive as that class instead of griptape's class of the same name. A value
  whose class belongs to a library the receiving process does not load still arrives as a dict, and
  reaches the next process that does load it unchanged.
  [#4475](https://github.com/griptape-ai/griptape-nodes-engine/issues/4475)
- A node that reports a result with `set_parameter_value` now shows that result when the node runs
  in a library's isolated process, instead of leaving the output empty. A parameter that has an
  output, set while the node is running, now also records the value as a result, and results are what
  travel back from an isolated process. This covers a parameter that is also kept on display, and one
  that declares no modes at all, which is most of the parameters a library writes. Nothing the
  parameter held before is given up: the value is still the parameter's own, so a node that sets one
  mid-run and reads it on the next run, as a randomized seed does, reads what it set. A parameter
  with no output has nowhere to publish, so a value set on it during a run stays in the process that
  set it.
  [#5663](https://github.com/griptape-ai/griptape-nodes-engine/issues/5663)
- Libraries that vendor code as git submodules (such as SAM3 and MiniMax Remover) now get their
  submodules on install, update, and branch or tag switch. Updating them no longer stops with an
  "Uncommitted Changes" prompt that "Overwrite" could not clear. A SAM3 install that already shows
  the prompt needs one "Overwrite".
  [#5784](https://github.com/griptape-ai/griptape-nodes-engine/issues/5784)
- Loading library metadata no longer stalls the engine while it reads each library's git details.
  On Windows, the editor's repeated metadata requests during startup could hold the engine on
  "Starting your engine" for several minutes.
  [#5767](https://github.com/griptape-ai/griptape-nodes-engine/issues/5767)
- A library on a moving tag such as `stable` keeps following that tag when updated, instead of
  switching to `nightly` whenever both tags point at the same commit. The library checkout records
  the tag it follows, and Library Management reports it as the current ref.
  [#5744](https://github.com/griptape-ai/griptape-nodes-engine/issues/5744)
- Updating a library no longer installs a version that needs a newer engine than the one running.
  Before, Library Management could still offer an update it had already found incompatible, and
  installing it left the library unable to load. Checking for updates on an engine too old for
  the newest version now reports the library as up to date instead of showing an error each time.
- `DeserializeFlowFromCommandsRequest` and `SaveWorkflowFileFromSerializedFlowRequest` sent as JSON
  read their nested node, connection, and parameter commands back as commands, instead of as plain
  dicts the request could not use.
- When a node fails to be created because a library raised its own kind of missing-key error with a
  custom message, the error now shows that message instead of only the bare key.
- `UpdateAgentProviderRequest` sent as JSON with only some provider fields set reads back with just
  those fields, instead of failing validation on the ones left out.
  [#5439](https://github.com/griptape-ai/griptape-nodes-engine/issues/5439)
- A workflow embedded in a PNG loads in a later session even when a node holds a value whose class
  a node library defines, such as the library's own enum or artifact. PNG files exported by earlier
  versions with such values load too, instead of failing.
- Saving an image no longer floods the editor with engine bookkeeping: element events for hidden
  copies of every node, and results of the engine's own path and project lookups. A 72-node image
  workflow sent 66 MB over the websocket per run, and now sends 6 MB.
  [#2823](https://github.com/griptape-ai/griptape-vsl-gui/issues/2823)
- Renaming a node or flow to a name that is already taken now names the requested name in its
  warning, instead of printing `{request.requested_name}`.
- Saved workflows in the sandbox library folder are no longer run when the engine starts. Before,
  a workflow saved in an older format could make itself the workflow the editor opened on every
  launch.
  [#5656](https://github.com/griptape-ai/griptape-nodes-engine/issues/5656)
- `ScanSequencesResultFailure`, `ListDirectoryResultFailure`, `ListDirectorySequencesResultFailure`,
  and `DeduceSequencesFromFileListResultFailure` read back from JSON with their `failure_reason`,
  instead of failing because it may come from either of two enums.
  [#5438](https://github.com/griptape-ai/griptape-nodes-engine/issues/5438)
- Saving a workflow with a subflow node group no longer warns about values the group passes
  through from parameters marked `serializable=False`. `AddParameterToNodeRequest` takes a
  `serializable` field so a parameter added this way keeps that setting when the workflow reopens.
  [#5073](https://github.com/griptape-ai/griptape-nodes-engine/issues/5073)
- Loop iterations that run in a separate process receive artifact and other non-JSON inputs as
  the same types, instead of as plain dicts.
- A node group set to "Private Execution" or to a library execution environment now fails right
  away with a message naming the problem when no `GT_CLOUD_API_KEY` is set, instead of failing
  after a rejected or timed-out connection.
  [#5793](https://github.com/griptape-ai/griptape-nodes-engine/issues/5793)
- A loop or subflow run in a separate process no longer hands back one parameter's value in place
  of another's when one is `True` and the other is `1`.
  [#5435](https://github.com/griptape-ai/griptape-nodes-engine/issues/5435)
- Changing a library's branch or tag in "Library Management" now works on a library that failed to
  load, so a library built for a newer engine can be switched back to a version this engine can run.
  Previously the only libraries that could be switched or updated were the ones already loaded.
- A request with a field typed `type`, such as `RegisterArtifactProviderRequest`, reads back from
  JSON into the class it names, instead of failing.
  [#5437](https://github.com/griptape-ai/griptape-nodes-engine/issues/5437)
- The "Conflicting values" warning for a parameter's `ui_options` now names the node, its type, and
  the library that defined it, so it is clear which library author to contact.
  [#5742](https://github.com/griptape-ai/griptape-nodes-engine/issues/5742)
- A library copied into `libraries_directory` without being registered no longer goes missing
  silently. Discovery logs the manifest's path and how to register it, and the
  `libraries_directory` description no longer claims libraries there load on startup: a library
  loads only from `libraries_to_register` (or Add Library) or a `libraries_to_download` entry.
  [#5749](https://github.com/griptape-ai/griptape-nodes-engine/issues/5749)
- Workflows created with `push_workflow(workflow_name=...)` no longer flood the logs with
  "Optional builtin 'workflow_dir' could not be resolved" warnings before their first save.
  `workflow_dir` now uses the default save folder when no working directory was provided.
- A workflow used by a workflow node no longer appears twice in the workflow list when it is inside
  the workspace.

### Security

- A request that fails outside its handler is now logged by type and request ID only. The engine
  used to log the whole request, so a failed `SetSecretValueRequest` wrote the secret value to the
  engine log in plain text.
  [#5739](https://github.com/griptape-ai/griptape-nodes-engine/issues/5739)
- Loading a workflow from a PNG, and pasting nodes, no longer unpickle the data unrestricted, no
  longer run a command in a place serialization never writes that type of command, and no longer
  import a saved control's module from outside Griptape Nodes and its libraries. Each gap let a
  crafted image or clipboard payload run any command or module when loaded. Data from earlier
  versions is read by a reader that builds only saved value types and applies the same checks.

## [0.103.0] - 2026-09-29

### Changed

- **Breaking:** The setting `worker.heartbeat_startup_grace_s` is now `worker.library_load_timeout_s`
  (env `GTN_CONFIG_WORKER__LIBRARY_LOAD_TIMEOUT_S`). With its heartbeat role removed, what it bounds
  is how long a worker may take to load its library, which the new name states. A config file still
  setting the old name silently falls back to the 600 second default.
- Workflows run in a subprocess now verify TLS certificates against the operating system's trust
  store, matching the app.

### Removed

- **Breaking:** The engine no longer patches `httpx`, `httpx2`, and `requests` to read `file://` URLs,
  local paths, and cloud asset URLs in workflows run or published in a subprocess. Nodes that fetched
  those through `httpx`, `httpx2`, or `requests` must read the file directly instead.

### Fixed

- A `Workflow Node` now starts each parameter it exposes from a workflow's `Start Flow` node with
  the value set on that `Start Flow` node, instead of leaving it empty. The value is saved with the
  workflow, so a workflow saved before this release needs saving again to carry it. Values such as
  images keep the parameter's own default.
  [#5698](https://github.com/griptape-ai/griptape-nodes-engine/issues/5698)
- The process a library runs isolated in shuts down within about 35 seconds of losing the engine
  that started it. Before, if that engine exited in the process's first 10 minutes, the process
  stayed up until those 10 minutes had passed. `worker.library_load_timeout_s` no longer delays
  that check; it still bounds how long the engine waits for the process to load its library.
  Setting `worker.heartbeat_timeout_s` below 30 seconds does not shorten this, on purpose: a busy
  engine can be slow to challenge, and a library's process must not read that as an engine that died.
- A library whose isolated process shuts down before loading it now reports that as soon as the
  process goes, instead of waiting out `worker.library_load_timeout_s` and then blaming a library
  load that never finished.
- Installing a library's dependencies no longer gives the engine an older copy of a package the
  engine itself imports. A library's environment comes ahead of the engine's own on the import path,
  so a library that resolved, for instance, an older `griptape` handed that copy to the engine too.
  Library installs now carry the engine's own versions as minimum versions, so such a package
  resolves no older than the engine's. A library that genuinely needs an older one is still
  installed and still works; it is now listed in that library's problems, naming what it supplies
  and what the engine expected, where before nothing connected the two.
  [#5681](https://github.com/griptape-ai/griptape-nodes-engine/issues/5681)
  [#5682](https://github.com/griptape-ai/griptape-nodes-engine/issues/5682)
- Creating or switching to a project whose workspace differs now closes the open workflow, returning
  you to the workflow picker. Before, the engine kept a workflow it no longer had a record of, so the
  next workflow you opened sat on "Checking workflow" and the log filled with "is not registered on
  this engine" warnings until you restarted the engine.
  [#5692](https://github.com/griptape-ai/griptape-nodes-engine/issues/5692)
- Saving a file from a workflow you have not saved yet no longer logs a stream of "Optional builtin
  'workflow_dir' could not be resolved" warnings. `workflow_dir` now answers with the folder your
  first save would default to, read from the project's `save_workflow` situation, so a project that
  points workflow saves outside the workspace root writes those files there rather than at the root.
  [#5669](https://github.com/griptape-ai/griptape-nodes-engine/issues/5669)
- Creating a versioned output folder or file sequence in a project no longer fails with "requires
  at most one unresolved variable" when its path uses a project directory such as `{outputs}`.
  `GetNextVersionIndexRequest` now fills in project directories and built-in variables itself, so
  callers only supply their own variables.
- A parameter that a node both shows and passes on, such as the text on a text node, keeps an edit
  made after the node has run. Before, reopening the workflow or refreshing the page showed the
  value from the last run instead of the edit.
- Renaming a parameter that holds an output value now reports that the old name no longer has one,
  alongside the new name's value. Before, only the new name was reported, so anything tracking
  output values by parameter name kept the old name's value.
- Saving HEIC, AVIF, or ICO bytes no longer rewrites the destination's extension to match the
  detected format, and no longer fails when `coerce_extension_to_match_bytes` is off. The engine
  does not recognize these formats, so the file is written at the extension you asked for and a
  warning is logged.
  [#5614](https://github.com/griptape-ai/griptape-nodes-engine/issues/5614)

### Added

- `claude-sonnet-5-5` is available in Griptape Cloud model dropdowns and the chat sidebar.
- Projects have two new situations for versioned output folders. `save_output_directory` creates
  `{outputs}/renders_v001`, then `renders_v002` on the next run. `save_file_sequence` writes each
  run's frames into a new version folder, such as `frames_v001/frames.0001.png`. Node libraries
  use them through `ProjectDirectoryParameter` and `ProjectFileSequenceParameter`. Projects on
  the legacy template fall back to the same layout. See
  [Situations](https://docs.griptapenodes.com/en/stable/guides/projects/situations/#save_output_directory).

## [0.102.0] - 2026-09-24

### Added

- Libraries can list heavy packages under `pip_dependencies_exec` in their manifest. Those install
  into a separate `.venv-exec` and load only in the library's own process, where its nodes run, so
  libraries with clashing heavy pins can be installed side by side.
- A node in a library that runs isolated in a worker can hand an unserializable value, such as a
  diffusers pipeline or a latent tensor, to the next node. Mark the producing output
  `serializable=False` and the engine holds the object in the worker, sending an opaque key in its
  place that the consuming node's read resolves. See
  [MIGRATION.md](MIGRATION.md#serializablefalse-outputs-are-held-in-their-own-process-across-a-worker-boundary).
- Claude Opus 5.5, GPT-6 Sol, and GPT-6 Luna are in the model catalog.
- Nodes can implement `validate_in_execution_environment()` to run a check where the node itself runs,
  which for a library isolated in its own process is where its heavy packages are importable and its
  inputs are the real objects. A node that fails the check reports why in
  `ExecuteNodeResultFailure.validation_exceptions` instead of crashing partway through.
- You can try new features early by turning them on from the **Beta Features** page in the
  editor's settings, and turn them off again at any time. Node libraries can offer beta features
  of their own. See
  [Beta Features](https://docs.griptapenodes.com/en/stable/guides/editor/beta_features/), and
  [Authoring Libraries](https://docs.griptapenodes.com/en/stable/development/custom_nodes/authoring_libraries/#beta-features)
  to add them to a library.
- The `Slider` trait, and `ParameterInt` and `ParameterFloat` with `slider=True`, take
  `soft_limits=True`. The slider then spans its range, but a value typed outside it is accepted
  instead of rejected, matching soft limits in Nuke, Maya, and Houdini.
  [#5269](https://github.com/griptape-ai/griptape-nodes-engine/issues/5269)
- Custom traits can keep settings a node changes at runtime, such as a narrowed range, when the
  workflow is saved and reopened, by implementing `to_state()` and `apply_state()`. See
  [MIGRATION.md](MIGRATION.md#traits-can-save-runtime-state).

### Changed

- **Breaking:** `WorkflowPackager.package_to_folder` returns a `PackagedBundle` with the bundled
  workflow's path and the library paths, instead of a list of library paths. See
  [MIGRATION.md](MIGRATION.md#package_to_folder-reports-where-it-put-the-workflow).
  [#5326](https://github.com/griptape-ai/griptape-nodes-engine/issues/5326)
- An app event raised in one process is no longer delivered to listeners in another. A library running
  isolated in its own process reports to the engine by sending a request instead.
- **Breaking:** When a parameter's `ui_options` and a custom trait set the same key, the trait's
  value now wins, so node code can no longer override a trait's widget settings through
  `ui_options`. Implement `state_from_ui_options()` on the trait to accept these overrides, or
  change the trait's own attributes instead.
- Setting a value outside a `Slider` range now fails with an error naming the parameter, the value,
  and the allowed range, instead of "Value out of range".
  [#5269](https://github.com/griptape-ai/griptape-nodes-engine/issues/5269)

### Removed

- **Breaking:** `LibraryLoadedNotification` no longer carries `node_schemas`. A library that loaded in
  its own process reports its schemas to the engine with the new `ReportLibraryLoadedRequest`, and the
  notification that follows says only how the load went.
- `TraitRegistry` and `Trait.get_trait_keys()` are removed, with no replacement, since nothing read
  them. Custom traits no longer need to implement `get_trait_keys()`, and existing implementations
  can be deleted.
- The engine no longer runs its own static file server. The Griptape Nodes app serves the
  workspace, as it has since v0.95.0. `STATIC_SERVER_ENABLED` is gone.

### Fixed

- Connecting a video, image, or audio file uploaded through the editor to a node that requires that
  media type no longer fails with a message saying the parameter must be an artifact.
- Image, video, audio, and 3D parameters no longer fail when given an inline `data:` URI longer than
  the operating system's file name limit, which any real image exceeds. The URI is kept as the
  parameter's value.
- Image, video, audio, and 3D inputs given a file path use the file where it already is, instead of
  copying it into `staticfiles/`. The copy could overwrite a different file with the same name. A
  saved workflow now depends on its input files staying put: moving, renaming, or deleting one
  breaks the workflow, and an input outside the workspace is referenced by its absolute path, so the
  project is no longer portable across machines for those inputs.
  [#5647](https://github.com/griptape-ai/griptape-nodes-engine/issues/5647)
- Model dropdowns no longer mark every model "Not permitted by your license" when two installed
  libraries provide a node with the same name.
  [#5618](https://github.com/griptape-ai/griptape-nodes-engine/issues/5618)
- Group nodes in a reopened workflow show the ports and connections of parameters added to the
  group again.
  [#5563](https://github.com/griptape-ai/griptape-nodes-engine/issues/5563)
- A node can be deleted while a workflow is running. Deleting a node the run still needs cancels the
  run; deleting any other node lets it finish.
- Image previews no longer break when several requests regenerate the same preview at once, and
  synced or copied images are no longer treated as changed on every view. When a preview cannot be
  made, the engine reports why.
- Workflows created from a template or by branching are saved where the project saves workflows,
  instead of always in the workspace folder. Branching twice no longer overwrites the first branch.
- Packaging a workflow stops with an error when the workflow or one of its files has the same name
  as a file the bundle reserves.
  [#5323](https://github.com/griptape-ai/griptape-nodes-engine/issues/5323)
- `RunWorkflowWithCurrentStateRequest` fails when a workflow is already open, instead of attaching
  the target as a hidden flow that was saved and run along with the open workflow.
  [#5526](https://github.com/griptape-ai/griptape-nodes-engine/issues/5526)
- A slider range, dropdown choices, or button link that a node changes at runtime now survives
  saving and reopening the workflow. Before, the reopened workflow showed the saved settings, but
  sliders checked the old range, dropdowns the old choices, and buttons opened the old link.
  [#5440](https://github.com/griptape-ai/griptape-nodes-engine/issues/5440)
- Changing a slider's range or a dropdown's choices through `ui_options`, from node code or the
  editor, now also changes which values the parameter accepts. Before, the editor showed the new
  range or choices, but the parameter still checked values against the old ones.
  [#5440](https://github.com/griptape-ai/griptape-nodes-engine/issues/5440)
- Nodes in a library that runs isolated in its own process no longer stop working mid-session while
  the engine is busy. That process is now dropped for leaving heartbeat challenges unanswered rather
  than for elapsed time, so `worker.heartbeat_timeout_s` bounds unanswered challenges instead of
  wall-clock silence.
- A node that writes a list or dictionary to an output and reads it back gets the same object rather
  than a copy of it, and a value that refers to itself no longer fails the node with a
  `RecursionError`. Inline `{VAR}` substitution returns a value it did not rewrite unchanged.

[Unreleased]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.121.1...HEAD
[0.121.1]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.121.0...v0.121.1
[0.121.0]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.120.0...v0.121.0
[0.120.0]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.119.0...v0.120.0
[0.119.0]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.118.0...v0.119.0
[0.118.0]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.117.0...v0.118.0
[0.117.0]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.116.0...v0.117.0
[0.116.0]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.115.0...v0.116.0
[0.115.0]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.114.1...v0.115.0
[0.114.1]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.114.0...v0.114.1
[0.114.0]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.113.0...v0.114.0
[0.113.0]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.112.0...v0.113.0
[0.112.0]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.111.1...v0.112.0
[0.111.1]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.111.0...v0.111.1
[0.111.0]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.110.0...v0.111.0
[0.110.0]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.109.0...v0.110.0
[0.109.0]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.108.0...v0.109.0
[0.108.1]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.108.0...v0.108.1
[0.108.0]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.107.0...v0.108.0
[0.107.0]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.106.0...v0.107.0
[0.106.0]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.105.0...v0.106.0
[0.105.0]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.104.2...v0.105.0
[0.104.2]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.104.1...v0.104.2
[0.104.1]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.104.0...v0.104.1
[0.104.0]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.103.0...v0.104.0
[0.103.0]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.102.0...v0.103.0
[0.102.0]: https://github.com/griptape-ai/griptape-nodes-engine/compare/v0.101.0...v0.102.0
