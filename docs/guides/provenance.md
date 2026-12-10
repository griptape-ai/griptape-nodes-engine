# Artifact Provenance

!!! note "Which plans include it"

    Artifact provenance is included with the Professional and Enterprise plans, and is on by default. On other plans, files save exactly as before and no records are written.

    On Professional, you choose what each project records. On Enterprise, an organization admin sets it for the whole organization, and once they do, projects can't change it. See [Choosing what gets recorded](#choosing-what-gets-recorded).

When a node saves an image, video or audio file, Griptape Nodes writes a **provenance record** for it in the workspace's provenance folder: a small YAML file that says which node made the file, with which settings, from which other files, and in which workflow. Records are never edited or overwritten, so a file's records are a history of every save that produced it.

Records answer questions like "what prompt and seed made this frame?", "which source image did this edit start from?" and "give me back the workflow that rendered this shot."

## What gets a record

Griptape Nodes records the image, video and audio files that nodes save through Griptape Nodes. A file a node writes some other way gets no record, and neither do other kinds of file, such as text files and the workflow files you save.

Image sequence frames aren't recorded yet.

Files saved by nodes running in a library worker are recorded by the engine you're working in, with the settings the node ran with, such as a seed it picked during the run. That includes a worker on [another computer](run_nodes_on_another_computer.md) that shares your workspace: the records go in your workspace's provenance folder, under your plan and your project's settings.

Each save gets its own record, so saving over a file adds a new record next to the old ones rather than replacing them.

## Where records go

Records go in the `griptape-nodes-provenance` folder at the root of your workspace. One folder holds the records for every workflow and project in the workspace, so a file's history stays together when you use **Save As** or move between workflows.

Inside it are two folders that find the same records two ways:

- **`by-path`** mirrors where each saved file lives. The records for `{workspace_dir}/outputs/images/hero_v001.png` are in `griptape-nodes-provenance/by-path/outputs/images/hero_v001.png/`, one `.yaml` file per save. Files saved outside the workspace go under `by-path/_outside_workspace/`, followed by their drive or volume (for example `_outside_workspace/C/renders/...` on Windows or `_outside_workspace/Volumes/Shared/...` on macOS).
- **`by-hash`** files each record under the saved file's content hash. A file you moved or renamed outside Griptape Nodes, without changing its bytes, still finds its record here.
- **`other-machines`** holds the records of files that a node running on another computer saved outside every project directory, for example to a folder only that computer has. Your computer can't reach those files by path, so each record is named by its record id alone and says which computer saved the file and where. `by-hash` finds them too.

```
griptape-nodes-provenance/
├── by-path/
│   └── outputs/
│       └── images/
│           └── edited_image_v001.png/
│               └── 20261204T211852892729Z-c82241b9.yaml    ← the record
└── by-hash/
    └── 34/
        └── 347faebaf4a414f369760669e98d3a78af9bc3c873c51df17f836fef2418ab72/
            └── 20261204T211852892729Z-c82241b9.yaml        ← points to the record
```

A record's file name is its **record id**: the time of the save (UTC, to the microsecond) followed by a random suffix. Sorting a folder's records by name sorts them by time, so the last one is the latest save.

The location comes from your project: the `griptape-nodes-provenance` [directory](projects/directories.md) and the [`save_artifact_provenance`](projects/situations.md#save_artifact_provenance) situation. A project can point them somewhere else, for example `{project_dir}/griptape-nodes-provenance` to keep a store per project.

## Finding the record for a file

**By path.** Open `griptape-nodes-provenance/by-path/`, then follow the saved file's path inside your workspace, down to a folder named after the file itself. Each `.yaml` file in that folder is one save of the file; the last one by name is the most recent.

**By content**, for a file that was moved, renamed or copied:

1. Compute the file's BLAKE2b-256 hash. With Python 3:

    ```bash
    python3 -c "import hashlib, sys; print(hashlib.blake2b(open(sys.argv[1], 'rb').read(), digest_size=32).hexdigest())" path/to/file.png
    ```

    On Linux, `b2sum -l 256 path/to/file.png` prints the same hash.

1. Open `griptape-nodes-provenance/by-hash/<first two characters of the hash>/<the whole hash>/`.

1. Each `.yaml` file there is a pointer. Its `record` field is the record's path inside `griptape-nodes-provenance`:

    ```yaml
    "schema_version": "1.2.0"
    "record": "by-path/outputs/images/edited_image_v001.png/20261204T211852892729Z-c82241b9.yaml"
    "artifact_path": "{outputs}/images/edited_image_v001.png"
    ```

If the folder doesn't exist, no record in this provenance folder matches the file's current bytes: it was edited after it was saved, it came from somewhere else, or it was saved in a project or workspace that keeps its records in a different provenance folder.

## What a record holds

This record is for an image saved at **Full workflow**, the default. In its workflow, a **Make Image** node paints a square and an **Edit Image** node blurs it; the record is for the blurred image. Paths on the capturing machine are shortened to `{workspace_dir}`, and the payload is cut short where it says `...`:

```yaml
# Griptape Nodes artifact provenance record (schema 1.2.0).
# One immutable record per save event; never edited or overwritten.
# The 'payload' block is the ONLY faithful representation of node/workflow state.
# Everything else is identity, lineage, and display-level context.
"schema_version": "1.2.0"
"record_id": "20261204T211852892729Z-c82241b9"
"saved_at": "2026-12-04T21:18:52.897205+00:00"
"capture_policy": "full_workflow_snapshot"
"relationship": "produced"
"engine_version": "v0.114.0"
"summary_line": "Edit Image [EditImage, Provenance Demo 0.1.0] in 'provenance_demo_workflow' — output_file='edited_image.png' → {outputs}/images/edited_image_v001.png"

# The engine that wrote this record, and the computer it runs on.
"recorded_by":
  "engine_id": "3f1c9a2e-5b7d-4e8a-9c61-0d2f7b4e8a15"
  "engine_name": "Studio Mac"
  "hostname": "studio-mac.local"

# The engine that saved the file, and its computer: recorded_by itself, or the
# engine on another computer whose library worker saved it.
"ran_on":
  "engine_id": "3f1c9a2e-5b7d-4e8a-9c61-0d2f7b4e8a15"
  "engine_name": "Studio Mac"
  "hostname": "studio-mac.local"

# The saved file's identity: final on-disk truth for this save event.
"artifact":
  "path_at_save": "{workspace_dir}/outputs/images/edited_image_v001.png"
  "macro_path": "{outputs}/images/edited_image_v001.png"
  "file_name": "edited_image_v001.png"
  "content_hash": "blake2b-256:347faebaf4a414f369760669e98d3a78af9bc3c873c51df17f836fef2418ab72"
  "size_bytes": 2914

# Which node performed the save; identity_source says attested vs inferred.
"producing_node":
  "name": "Edit Image"
  "node_type": "EditImage"
  "library_name": "Provenance Demo"
  "library_version": "0.1.0"
  "identity_source": "explicit"

# LOSSY display-only projection of parameter values. Do not rehydrate from this;
# the payload block is the truth. exclude_from_metadata parameters are omitted
# here (and named in parameters_omitted) but present in the payload, when the
# payload holds the node.
"parameters_preview":
  "image":
    "$type": "griptape.artifacts.image_url_artifact:ImageUrlArtifact"
    "type": "ImageUrlArtifact"
    "id": "7aaad6ffbde4410fae20d03b53a74c3c"
    "reference":
    "meta": {}
    "name": "7aaad6ffbde4410fae20d03b53a74c3c"
    "value": "{outputs}/images/made_image_v001.png"
  "blur_radius": 3.0
  "output_file": "edited_image.png"

# Workflow context at save time; absent means the workflow was never saved.
"workflow":
  "name": "provenance_demo_workflow"
  "flow_name": "ControlFlow_1"
  "created": "2026-11-30T12:00:00+00:00"
  "modified": "2026-11-30T12:00:00+00:00"
  "engine_version_created_with": "0.114.0"
"situation":
  "name": "save_node_output"
  "macro": "{outputs}/{file_extension_directory?:/}{sub_dirs?:/}{file_name_base}_v{###}.{file_extension}"
  "policy":
    "on_collision": "create_new"
    "create_dirs": true
  "variables":
    "file_name_base": "edited_image"
    "file_extension": "png"
    "node_name": "Edit Image"

# Lineage: one entry per artifact this save was made from. record_id null =
# chain break (the source has no record). content_hash is the source AS CONSUMED.
"sources":
- "path_at_use": "{workspace_dir}/outputs/images/made_image_v001.png"
  "macro_path": "{outputs}/images/made_image_v001.png"
  "parameter_name": "image"
  "record_id": "20261204T211852415168Z-07f6a497"
  "content_hash": "blake2b-256:92db4156480e1518d59a126efd89c980ca9b698a1b5060eaf2e6c4f40e2ddedd"
  "matches_latest_record": true
  "summary": "Make Image [MakeImage, Provenance Demo 0.1.0] in 'provenance_demo_workflow' — output_file='made_image.png' → {outputs}/images/made_image_v001.png"

# Engine-deserializable truth; each field explains itself below.
"payload":
  "serialized_node":
    # ... the Edit Image node and its parameter values, about 120 lines
# The ENTIRE workflow as a runnable .py workflow file's text.
# Extract workflow_file_content to disk and any Griptape Nodes engine loads it.
  "serialized_workflow":
    "workflow_file_content": |
      # /// script
      # [tool.griptape-nodes]
      # name = "provenance_demo_workflow"
      # engine_version_created_with = "0.114.0"
      # node_libraries_referenced = [["Provenance Demo", "0.1.0"]]
      # ...
      # ///

      async def build_workflow() -> None:
          ...
          with GriptapeNodes.ContextManager().flow(GriptapeNodes.ContextManager().get_current_flow().flow_name):
              node1_name = (await GriptapeNodes.ahandle_request(CreateNodeRequest(node_type='MakeImage', specific_library_name='Provenance Demo', node_name='Make Image', ...))).node_name
              node2_name = (await GriptapeNodes.ahandle_request(CreateNodeRequest(node_type='EditImage', specific_library_name='Provenance Demo', node_name='Edit Image', ...))).node_name
              await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node1_name, source_parameter_name='image', target_node_name=node2_name, target_parameter_name='image', initial_setup=True))
              with GriptapeNodes.ContextManager().node(node2_name):
                  await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='blur_radius', node_name=node2_name, value=decode_value(top_level_unique_values_dict['a416ea84421fa7e1351582da48235bac']), initial_setup=True, is_output=False))
              ...
    "workflow_file_hash": "blake2b-256:fa00655de56cf2eeab6a52ed276427682105d59c9a3fcbcd0af3578e80d7cfbb"
```

| Field                   | What it tells you                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `record_id`, `saved_at` | Which save this is, and when it happened (UTC).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `capture_policy`        | How much the record holds, as the project file value of its [capture level](#capture-levels).                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `summary_line`          | One line naming the node, its library, the workflow and the saved file.                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `recorded_by`, `ran_on` | Which engine wrote the record, and which engine saved the file, each with its ID, its name, and the network name of the computer it runs on. They are the same engine unless a node running in a library worker on another computer saved the file; `ran_on` then names that computer's engine. An engine's name can change later, so each block keeps the name the engine had at save time; when `ran_on` names another engine, it keeps the name that engine had when its library worker started. Missing in records from before schema 1.2.0. |
| `artifact`              | The saved file: where it landed, its project path (such as `{outputs}/...`, which works on any machine with the same project), its name, size and content hash. `extension_coerced_from` appears when Griptape Nodes changed the file's extension to match its contents, and holds the extension the node asked for. `machine` appears when a node on another computer saved the file outside every project directory: it names that computer, `path_at_save` is the path there, and there is no project path.                                   |
| `producing_node`        | The node that saved the file, its type, and the library and version it came from. `identity_source` is `explicit` when the node named itself, or `inferred_resolving_node` when the save didn't say and the record names the node that was running; that guess can be wrong when several nodes run at once, and it has no library or version. Missing when no node could be identified; the record then has no preview, no `sources` and no copy of the node.                                                                                    |
| `parameters_preview`    | The node's settings at save time, such as the prompt, model, seed or blur radius, in a form that is easy to read. It is for reading only: the payload holds the exact values.                                                                                                                                                                                                                                                                                                                                                                    |
| `parameters_omitted`    | The names of settings the node's library keeps out of the preview. Missing when nothing was left out.                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `workflow`              | The workflow the node ran in, with its creation and modification dates. Missing when the workflow had never been saved, or the file was saved outside a workflow.                                                                                                                                                                                                                                                                                                                                                                                |
| `situation`             | The save rule the file went through, and the values it filled in.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `sources`               | The files this one was made from; see below.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `payload`               | A copy of the node that can be pasted back into a workflow, and at **Full workflow** a copy of the whole workflow.                                                                                                                                                                                                                                                                                                                                                                                                                               |

### Sources and lineage

`sources` has one entry for each file the node read to make this one, such as the image a node edited or the clip it extended. Each entry gives the parameter the file came in on, its path and its content hash as the node read it.

When the source file has a record of its own, `record_id` names it and `summary` copies its summary line, so you can follow a file back through every step that made it: open the source's records (in the folder for its `macro_path` or `path_at_use`) and repeat. `matches_latest_record` is `false` when the source file changed after its latest record, so the record describes an earlier version of it.

A `record_id` of `null` is a break in the chain: the source has no record, for example a file you imported or one saved before provenance was on. Its path and hash are still recorded.

### The payload

The `payload` block is the exact state of what made the file:

- `serialized_node`: the producing node with every parameter value, in the same form Griptape Nodes uses to copy and paste a node. It is left out only if the node can't be serialized, and the engine log then has an error naming the node.
- `serialized_workflow`: the whole workflow as the text of a workflow `.py` file (`workflow_file_content`), with its hash. Present only at **Full workflow**.

At **Full workflow**, a record is at least as large as the workflow file it holds.

## Capture levels

Each record is saved at one of three levels, which decide how much it holds:

| Level                   | Project file value       | The record holds                                                                                                                                         |
| ----------------------- | ------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Full workflow**       | `full_workflow_snapshot` | Everything in **Producing node only**, plus a copy of the whole workflow.                                                                                |
| **Producing node only** | `producing_node_only`    | The saved file, the node that made it and its settings, and the files it was made from, plus a copy of the node that can be pasted back into a workflow. |
| **Off**                 | `no_provenance_recorded` | No record is written.                                                                                                                                    |

By default, images, video and audio are recorded at **Full workflow**.

How to choose the level depends on your plan; see [Choosing what gets recorded](#choosing-what-gets-recorded).

## Choosing what gets recorded

Professional and Enterprise set provenance in different places:

|                | Professional                                   | Enterprise                                                                  |
| -------------- | ---------------------------------------------- | --------------------------------------------------------------------------- |
| Who sets it    | Anyone who edits the project                   | An organization admin                                                       |
| Where          | The **Provenance** card in **Manage Projects** | The **Provenance** rows of the Permission Editor                            |
| What it covers | The project you're editing                     | Every license key the template reaches, or only the projects it's scoped to |
| What it can do | Set each kind of file to any level             | Set each kind of file to any level, which projects can't change             |

### Professional: per project

The **Provenance** card in **Manage Projects** sets the level for images, video and audio in the project you're editing; see [Provenance](projects/gui_guide.md#provenance) in the Projects GUI guide.

![The Provenance card in Manage Projects, with Images at Producing node only, Video at Full workflow and Audio at Off](../assets/img/projects/projects-gui-provenance.png)

The card saves to the `provenance` block of the project file, which you can also edit by hand, using the project file values from [Capture levels](#capture-levels):

```yaml
provenance:
  per_artifact_type:
    image: full_workflow_snapshot
    video: producing_node_only
```

Here images record at **Full workflow**, video at **Producing node only**, and audio, left out of the table, records nothing. A project with no `provenance` block uses the [defaults](#capture-levels). [Provenance settings](projects/customization.md#provenance-settings) in the customization guide has the details.

### Enterprise: for the whole organization

An admin sets each kind of file to **Full workflow**, **Producing node only** or **Off** from the **Provenance** rows of the [Permission Editor](../enterprise/admin_dashboard.md#provenance), or with a `forbid` on the `RecordArtifactProvenance` checkpoint in a [Raw Cedar](../enterprise/cedar_policies.md#limit-provenance-records) template.

![The Provenance category of the Permission Editor, with image provenance at Producing node only, and video and audio at Full workflow](../assets/img/enterprise/admin_dashboard-permission_editor-provenance.png)

The **Provenance** card isn't shown on Enterprise, so artists can't change provenance from **Manage Projects**. Once an admin sets any **Provenance** row below **Full workflow**, or a Raw Cedar template names `RecordArtifactProvenance`, the `provenance` block in project files is ignored too: every kind of file starts at **Full workflow**, and the admin's choices lower it. Until then, each project's `provenance` block applies, as on Professional.

A project with nowhere to put records, such as one on a [0.x template](#projects-on-a-0x-template), then can't save a file that needs a record: the node fails and says why.

The plan decides whether provenance is available, so no template can turn it on for a plan that doesn't include it.

## When a record can't be written

If Griptape Nodes can't write a file's record, it doesn't save the file either. The node fails, and its error says why the record couldn't be written, for example because the drive holding the provenance folder is full or read-only. A file being saved over keeps its previous contents.

Fix the problem and run the node again.

## Projects on a 0.x template

A project whose `project_template_schema_version` starts with `0.` gets no records. The 0.x defaults have no provenance folder and no save rule for records, so its files save normally without them. On Enterprise, once an admin sets provenance, its saves that need a record fail instead (see [Enterprise: for the whole organization](#enterprise-for-the-whole-organization)). To get records, upgrade the project to template schema 1.x, the current default, with the "Upgrade schema" action in **Manage Projects**; see [Upgrading across a major](projects/projects.md#upgrading-across-a-major). Upgrading also moves `outputs`, `inputs` and the other project directories into the folder of the workflow being run; see [Directories](projects/directories.md).
