# Artifact Provenance

!!! note "Which plans include it"

    Artifact provenance is included with the Professional, Enterprise and Internal plans, and is on by default. On other plans, files save exactly as before and no records are written.

    On Professional, you choose what each project records from the **Provenance** card in **Manage Projects**. On Enterprise and Internal, an organization admin limits it for the whole organization from the Permission Editor; see [Limiting provenance](#limiting-provenance).

When a node saves an image, video or audio file, Griptape Nodes writes a **provenance record** for it in the workspace's provenance folder: a small YAML file that says which node made the file, with which settings, from which other files, and in which workflow. Records are never edited or overwritten, so a file's records are a history of every save that produced it.

Records answer questions like "what prompt and seed made this frame?", "which source image did this edit start from?" and "give me back the workflow that rendered this shot."

## What gets a record

Griptape Nodes decides whether a saved file gets a record from its file extension. Images, video and audio are recorded by default. A node library can add another kind of file, which is recorded only if the project lists it by the name the library gives it; see [Choosing what a project records](#choosing-what-a-project-records). Every other file a node saves, such as a text file, gets no record, and neither do the workflow files you save. A node that writes a file some other way than through Griptape Nodes' own file saving gets no record for it either.

Each save gets its own record, so saving over a file adds a new record next to the old ones rather than replacing them.

## Where records go

Records go in the `griptape-nodes-provenance` folder at the root of your workspace. One folder holds the records for every workflow and project in the workspace, so a file's history stays together when you use **Save As** or move between workflows.

Inside it are two folders that find the same records two ways:

- **`by-path`** mirrors where each saved file lives. The records for `{workspace_dir}/outputs/images/hero_v001.png` are in `griptape-nodes-provenance/by-path/outputs/images/hero_v001.png/`, one `.yaml` file per save. Files saved outside the workspace go under `by-path/_outside_workspace/`, followed by their drive or volume (for example `_outside_workspace/C/renders/...` on Windows or `_outside_workspace/Volumes/Shared/...` on macOS).
- **`by-hash`** files each record under the saved file's content hash. A file you moved or renamed outside Griptape Nodes, without changing its bytes, still finds its record here.

```
griptape-nodes-provenance/
├── by-path/
│   └── outputs/
│       └── images/
│           └── edited_image_v001.png/
│               └── 20261204T213618436196Z-8fe19291.yaml    ← the record
└── by-hash/
    └── d1/
        └── d14a1e49765787d6e1f4179188dd901b4dfc990228f9253acaa1d1d4202fd810/
            └── 20261204T213618436196Z-8fe19291.yaml        ← points to the record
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
    "schema_version": "1.0.0"
    "record": "by-path/outputs/images/edited_image_v001.png/20261204T213618436196Z-8fe19291.yaml"
    "artifact_path": "{outputs}/images/edited_image_v001.png"
    ```

If the folder doesn't exist, no record in this provenance folder matches the file's current bytes: it was edited after it was saved, it came from somewhere else, or it was saved in a project or workspace that keeps its records in a different provenance folder.

## What a record holds

This record is for an image made by an **Edit Image** node that blurred an earlier image. Paths on the capturing machine are shortened to `{workspace_dir}`, and the payload is cut short:

```yaml
# Griptape Nodes artifact provenance record (schema 1.0.0).
# One immutable record per save event; never edited or overwritten.
# The 'payload' block is the ONLY faithful representation of node/workflow state.
# Everything else is identity, lineage, and display-level context.
"schema_version": "1.0.0"
"record_id": "20261204T213618436196Z-8fe19291"
"saved_at": "2026-12-04T21:36:18.440024+00:00"
"capture_policy": "producing_node_only"
"relationship": "produced"
"engine_version": "v0.114.0"
"summary_line": "Edit Image [EditImage, Provenance Demo 0.1.0] in 'provenance_demo_workflow' — output_file='edited_image.png' → {outputs}/images/edited_image_v001.png"

# The saved file's identity: final on-disk truth for this save event.
"artifact":
  "path_at_save": "{workspace_dir}/outputs/images/edited_image_v001.png"
  "macro_path": "{outputs}/images/edited_image_v001.png"
  "file_name": "edited_image_v001.png"
  "content_hash": "blake2b-256:d14a1e49765787d6e1f4179188dd901b4dfc990228f9253acaa1d1d4202fd810"
  "size_bytes": 2866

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
    "id": "b1499552829b4094b518639998c3f854"
    "reference":
    "meta": {}
    "name": "b1499552829b4094b518639998c3f854"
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
  "record_id": "20261204T213618168134Z-dd0a9a9e"
  "content_hash": "blake2b-256:6047963322315c41541387bea2b2ccb8037569d6f6527c48ffb35b2785b24d93"
  "matches_latest_record": true
  "summary": "Make Image [MakeImage, Provenance Demo 0.1.0] in 'provenance_demo_workflow' — output_file='made_image.png' → {outputs}/images/made_image_v001.png"

# Engine-deserializable truth; each field explains itself below.
"payload":
  "serialized_node":
    # ... the Edit Image node and its parameter values, about 130 more lines
```

| Field                   | What it tells you                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `record_id`, `saved_at` | Which save this is, and when it happened (UTC).                                                                                                                                                                                                                                                                                                                                                                                                               |
| `capture_policy`        | How much the record holds, as the project file value of its [capture level](#capture-levels).                                                                                                                                                                                                                                                                                                                                                                 |
| `summary_line`          | One line naming the node, its library, the workflow and the saved file.                                                                                                                                                                                                                                                                                                                                                                                       |
| `artifact`              | The saved file: where it landed, its project path (such as `{outputs}/...`, which works on any machine with the same project), its name, size and content hash. `extension_coerced_from` appears when Griptape Nodes changed the file's extension to match its contents, and holds the extension the node asked for.                                                                                                                                          |
| `producing_node`        | The node that saved the file, its type, and the library and version it came from. `identity_source` is `explicit` when the node named itself, or `inferred_resolving_node` when the save didn't say and the record names the node that was running; that guess can be wrong when several nodes run at once, and it has no library or version. Missing when no node could be identified; the record then has no preview, no `sources` and no copy of the node. |
| `parameters_preview`    | The node's settings at save time, such as the prompt, model, seed or blur radius, in a form that is easy to read. It is for reading only: the payload holds the exact values.                                                                                                                                                                                                                                                                                 |
| `parameters_omitted`    | Settings left out of the preview; see [Settings left out of the preview](#settings-left-out-of-the-preview). Missing when nothing was left out.                                                                                                                                                                                                                                                                                                               |
| `workflow`              | The workflow the node ran in, with its creation and modification dates. Missing when the workflow had never been saved, or the file was saved outside a workflow.                                                                                                                                                                                                                                                                                             |
| `situation`             | The save rule the file went through, and the values it filled in.                                                                                                                                                                                                                                                                                                                                                                                             |
| `sources`               | The files this one was made from; see below.                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `payload`               | A copy of the node that can be pasted back into a workflow, and at **Full workflow** a copy of the whole workflow.                                                                                                                                                                                                                                                                                                                                            |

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

By default, images, video and audio are recorded at **Full workflow**. Kinds of file that node libraries add aren't recorded unless the project asks for them.

A project can set the level for each kind of file, and an admin can cap it for the whole organization. A save uses the lower of the two.

## Choosing what a project records

On the Professional plan, the **Provenance** card in **Manage Projects** sets the level for images, video and audio in the project you're editing; see [Provenance](projects/gui_guide.md#provenance) in the Projects GUI guide. The card is not shown on other plans.

You can also set the level for each kind of file in the project template's `provenance` block, using the project file values from [Capture levels](#capture-levels). The card writes this same block. On plans that don't include provenance, the block has no effect.

```yaml
provenance:
  per_artifact_type:
    image: full_workflow_snapshot
    video: producing_node_only
```

Here images record at **Full workflow**, video at **Producing node only**, and audio, left out of the table, records nothing. A project with no `provenance` block uses the [defaults](#capture-levels). To record a kind a node library adds, add it to the table under the name the library gives it, in lowercase. [Provenance settings](projects/customization.md#provenance-settings) in the customization guide has the details.

A project can't go above an admin's cap: when an admin has capped a level, asking for more in the project has no effect.

## When a record can't be written

A file that should get a record isn't saved without it. If its record can't be written, the save fails. That happens when the provenance folder is on a full or read-only drive, or when a **Full workflow** record can't copy the workflow, for example because the file was saved outside a workflow:

- The node fails, and its error popover says the file was not saved because its provenance record could not be written, followed by the reason.
- A new file is not created, and a file being saved over keeps its previous contents.
- The engine log has an ERROR entry naming the file and the reason.

Fix the cause and run the node again. Saving a workflow never fails this way, because workflow files don't get records.

The one exception is a save cut off partway, when Griptape Nodes quits or crashes in the middle of writing the file: that file can be left without a record.

## Settings left out of the preview

A node library can mark a parameter `exclude_from_metadata`. Its value is left out of the record's `parameters_preview`, and its name is listed in `parameters_omitted` so you can see it was left out.

The value is still in the record's `payload`, in the serialized node and the workflow snapshot, because the payload has to rebuild the node exactly. This matches saved workflow files, which keep these values too; see [#6507](https://github.com/griptape-ai/griptape-nodes-engine/issues/6507). Keep passwords and API keys in the **API Keys & Secrets** settings (**Settings** → **All Settings**), not in parameter values.

## What isn't recorded yet

Some saves don't get records yet, even with provenance on. The files save normally.

- **Nodes running in a library worker.** Files saved by nodes from a library that runs in its own worker process are not recorded.
- **Image sequences.** Frames saved through an image sequence output are not recorded.
- **Files in the system temporary folder.** Files a node saves to the operating system's temporary folder, outside the workspace, are scratch files and get no record.
- **Projects on a 0.x template.** A project file whose `project_template_schema_version` starts with `0.` uses the older defaults, which have no provenance folder or save rule, so nothing is recorded.

To get records in a 0.x project, either:

- **Move it to template schema 1.x**, the current default, with the "Upgrade schema" action in **Manage Projects**; see [Upgrading across a major](projects/projects.md#upgrading-across-a-major). This also moves `outputs`, `inputs` and the other project directories into the folder of the workflow being run; see [Directories](projects/directories.md).

- **Add the provenance folder and save rule** to its project file, which keeps everything else where it is:

    ```yaml
    directories:
      griptape-nodes-provenance:
        path_macro: "{workspace_dir}/griptape-nodes-provenance"

    situations:
      save_artifact_provenance:
        macro: "{griptape-nodes-provenance}/by-path/{drive_volume_mount?:/}{source_relative_path?:/}{source_file_name}/{provenance_record_id}.yaml"
        policy:
          on_collision: fail
          create_dirs: true
    ```

    Records then work the same as in a 1.x project, including `sources`.

## Limiting provenance

On the Enterprise and Internal plans, admins limit provenance for the organization's license keys from the **Provenance** rows of the [Permission Editor](../enterprise/admin_dashboard.md#provenance), or with a `forbid` on the `RecordArtifactProvenance` checkpoint in a [Raw Cedar](../enterprise/cedar_policies.md#limit-provenance-records) template. Each kind of file can be set to **Full workflow**, **Producing node only** or **Off**, the [capture levels](#capture-levels) above.

A limit can only lower what is recorded. The plan decides whether provenance is available, so no template can turn it on for a plan that doesn't include it.
