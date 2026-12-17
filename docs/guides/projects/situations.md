# Situations

A situation is a named file-saving scenario. It defines:

- **Where** the file goes (via a macro template)
- **How** to handle the case when a file already exists there (via a collision policy)
- **What to do** if saving fails (via an optional fallback situation)

When a node needs to save a file, it names the situation it's in (for example, `save_node_output`) and the project system resolves the path using that situation's macro and applies the policy.

## Collision policies

| Policy       | Behavior                                                                                                                                                                                                                                                                                                                            |
| ------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `create_new` | Increment a counter in the filename until a non-colliding name is found. The macro can include `{_index?:NN}` (optional — absent on the first save, indexed on collision) or `{_index:NN}` (required — indexed from the first save). If neither is present, the system appends `_1`, `_2`, … to the resolved filename on collision. |
| `overwrite`  | Replace the existing file without asking.                                                                                                                                                                                                                                                                                           |
| `fail`       | Stop and report an error if the file already exists.                                                                                                                                                                                                                                                                                |

The `create_dirs` field controls whether intermediate parent directories are created automatically (`true`, like `mkdir -p`) or whether a missing parent directory causes an error (`false`).

## Fallbacks

A situation can name a fallback situation. If the primary situation cannot resolve its macro (for example, because required variables are missing), the system tries the fallback. The default `save_file` situation is a minimal fallback used by most other situations.

## Default situations

### `save_file`

```
macro:  {file_name_base}{_index?:03}.{file_extension}
policy: create_new, create_dirs: true
```

Generic file save at the project root (or wherever the caller's path context puts it). This is the fallback for most other situations. The `{_index?:03}` variable is zero-padded and optional — omitted on the first save, then `001`, `002`, … on collision (padded width preserved across the sequence).

### `copy_external_file`

```
macro:    {inputs}/{node_name?:_}{parameter_name?:_}{file_name_base}{_index?:03}.{file_extension}
policy:   create_new, create_dirs: true
fallback: save_file
```

Used when a user copies or drags an external file into the project. The file is placed in the `inputs` directory. The node name and parameter name are prepended as optional prefixes to help identify the file's origin.

**Example:**

```
node_name="LoadImage", parameter_name="source", file_name_base="photo", file_extension="jpg"
→ inputs/LoadImage_source_photo.jpg

node_name not provided, file_name_base="photo", file_extension="jpg"
→ inputs/photo.jpg
```

### `download_url`

```
macro:    {inputs}/{sanitized_url}
policy:   overwrite, create_dirs: true
fallback: save_file
```

Used when a node downloads a file from a URL. The URL is sanitized into a safe filename. Files downloaded from the same URL are overwritten rather than duplicated.

### `save_node_output`

```
macro:    {outputs}/{sub_dirs?:/}{node_name?:_}{file_name_base}{_index?:03}.{file_extension}
policy:   create_new, create_dirs: true
fallback: save_file
```

Used when a node generates and saves output. Files go into the `outputs` directory. Optional sub-directories (`{sub_dirs?:/}`) allow nesting within outputs. The node name is an optional prefix.

**Example:**

```
outputs="outputs", node_name="ImageGen", file_name_base="render", _index=1, file_extension="png"
→ outputs/ImageGen_render001.png

sub_dirs="lighting/pass_a", node_name="ImageGen", file_name_base="render", file_extension="exr"
→ outputs/lighting/pass_a/ImageGen_render.exr
```

### `save_output_directory`

```
macro:  {outputs}/{sub_dirs?:/}{dir_name}_v{###}
policy: create_new, create_dirs: true
```

Used when a node writes its output into a folder instead of a single file. Each run creates a new numbered folder, so earlier results are never overwritten. The number counts up from the highest version already on disk and fills any gaps.

**Example:**

```
dir_name="renders"
→ outputs/renders_v001      (first run)
→ outputs/renders_v002      (second run)
```

### `save_file_sequence`

```
macro:  {outputs}/{file_extension_directory?:/}{sub_dirs?:/}{file_name_base}_v{###}/{file_name_base}.####.{file_extension}
policy: create_new, create_dirs: true
```

Used when a node writes a numbered series of files, such as frames extracted from a video. Each run gets its own version folder, and the frames inside it are numbered separately.

The two sets of `#` marks do different jobs. `{###}` inside braces is the version number of the folder. The bare `####` outside braces is where each frame's number goes. Only one `{###}` is allowed in a macro, so use the bare form for frame numbers. See [Sequences](sequences.md) for more on frame numbering.

**Example:**

```
file_name_base="frames", file_extension="png"
→ outputs/images/frames_v001/frames.0001.png
→ outputs/images/frames_v001/frames.0002.png
→ outputs/images/frames_v002/frames.0001.png   (second run)
```

Both situations come with the current project template. Projects created from the legacy template don't include them, so nodes use a built-in macro that produces the same layout.

### `save_preview`

```
macro:    {previews}/{drive_volume_mount?:/}{source_relative_path?:/}{source_file_name}.{preview_format}
policy:   overwrite, create_dirs: true
fallback: save_file
```

Used to generate preview thumbnails. Previews mirror the directory hierarchy of the source file so that each source file has exactly one preview. Previews are overwritten rather than versioned. The `previews` directory defaults to `.griptape-nodes-previews` (a hidden folder).

### `save_static_file`

```
macro:    {workflow_dir?:/}{static_files_dir}/{file_name_base}{###?:^_}.{file_extension}
policy:   overwrite, create_dirs: true
fallback: save_file
```

Used by the static files manager to save static assets. Files go into the `static_files_dir` subdirectory of the current workflow's directory. These files are overwritten when regenerated. A node that saves with the `create_new` policy instead keeps existing files and gets padded names on a collision: `image.png`, then `image_001.png`, `image_002.png`. Projects created from the legacy template use `{file_name_base}.{file_extension}` here, so a collision there is named `image_1.png`.

### `save_temp_file`

```
macro:    {temp}/{node_name?:_}{file_name_base}{_index?:03}.{file_extension}
policy:   overwrite, create_dirs: true
fallback: save_file
```

Used when a node needs to write an intermediate or scratch file during processing (for example, a temporary EXR written between color-space conversion steps). Files go into the `temp` directory and should be deleted by the node after use.

### `save_artifact_provenance`

```
macro:    {griptape-nodes-provenance}/by-path/{drive_volume_mount?:/}{source_relative_path?:/}{source_file_name}/{provenance_record_id}.yaml
policy:   fail, create_dirs: true
fallback: none
```

In the template schema 1.x defaults only. Where a provenance record for a saved file goes, when provenance is recorded (see [Provenance settings](customization.md#provenance-settings)). Each save gets its own record, named by a unique record id, so records are never overwritten. The folders under `by-path` mirror where the saved file lives.

### `save_workflow`

```
macro:    {workspace_dir}/{sub_dirs?:/}{file_name_base}.{file_extension}
policy:   overwrite, create_dirs: true
fallback: save_file
```

Used every time a workflow file is written: when you save, and also when the editor creates a workflow file for you — branching a workflow, or making a copy from a template. Those go through this situation too, so pointing `save_workflow` somewhere else moves all of them, not just explicit saves.

The workflow file goes into the workspace root, preserving any sub-directory hierarchy via the optional `{sub_dirs?:/}` prefix. Saving a workflow overwrites the existing file rather than versioning it; to produce a numbered sequence of saves instead, see [`create_versioned_workflow`](#create_versioned_workflow) below.

**Example:**

```
workspace_dir="/projects/demo", file_name_base="my_workflow", file_extension="py"
→ /projects/demo/my_workflow.py

sub_dirs="archived", file_name_base="my_workflow", file_extension="py"
→ /projects/demo/archived/my_workflow.py
```

### `create_versioned_workflow`

```
macro:    {workspace_dir}/{sub_dirs?:/}{file_name_base}_v{_index:03}.{file_extension}
policy:   create_new, create_dirs: true
fallback: save_file
```

Used when a workflow is saved with the versioned-save intent. Every save produces a new file with the next padded index in the sequence — `my_workflow_v001.py`, `my_workflow_v002.py`, … — so users can keep snapshots without overwriting earlier work.

The version-bump is **macro-driven**: when a versioned save runs, the engine reverse-matches the previous save's path against this situation's macro and extracts every variable the macro defines, including the bound padded slot. The next save reuses those variables verbatim, and the collision walk advances the padded index past any existing files. Because nothing about the version suffix is hardcoded, customizing the macro (e.g. swapping `_v{_index:03}` for `.{_index:04}`) still works — the new pattern becomes the contract for both forward saves and reverse-matches.

> **Tip:** Custom projects can switch the auto-index slot to the more explicit `_v{###}` syntax (see [Sequence slot (`{###}`)](macros.md#sequence-slot)). It behaves identically to `{_index:03}` for the default 3-digit case and overflows naturally past `999` instead of staying zero-padded.

This situation is selected at the API layer by passing `create_versioned=True` on `SaveWorkflowRequest`; the UI exposes it as a separate menu item (e.g. "Save New Version"). See [Macros — Numeric padding](macros.md#numeric-padding) for the auto-index contract.

> **Note**: Customizing `save_workflow` to use `create_new` directly (instead of using `create_versioned_workflow` + the flag) emits a warning at save time. The configuration still works — the first save lands at `_v001` — but every subsequent save hits the in-place overwrite branch and writes back to `_v001` rather than advancing to `_v002`. Use `create_versioned_workflow` for true versioning.

**Example:**

```
workspace_dir="/projects/demo", file_name_base="my_workflow", file_extension="py"
  First save  → /projects/demo/my_workflow_v001.py
  Second save → /projects/demo/my_workflow_v002.py
  Third save  → /projects/demo/my_workflow_v003.py
```

## How nodes use situations

A node's situation is chosen by whoever wrote the node, not by you. Nodes that save files use a `ProjectFileParameter`, and the situation name is baked in when that parameter is built. There is **no situation field on the node face**. The node shows a filename parameter (often called **Output File**), and the situation sits behind it.

The filename parameter *is* the `ProjectFileParameter`. Whatever you type there becomes the `file_name_base` and `file_extension` variables, and the situation's macro decides where the file actually lands. So typing `render.png` into a node using `save_node_output` produces `outputs/MyNode_render.png`, not `render.png` in the project root. The node supplies the filename pieces; the project system supplies everything else (directory paths, built-in variables).

Nearly every generation and save node uses `save_node_output`. The other situations are used by the parts of the system they name: dragging a file in uses `copy_external_file`, a URL download uses `download_url`, thumbnails use `save_preview`, and saving a workflow uses `save_workflow`.

### Sending one node's output somewhere else entirely

Typing a plain name like `render.png` lets the situation decide the destination, which is what you want nearly always. Two other things you can type override that for the one node:

- **A relative folder path** — `lighting/pass_a/render.png` nests the file inside the situation's directory, so `save_node_output` puts it in `outputs/lighting/pass_a/`. The situation still decides the starting point.
- **An absolute path** — `/mnt/studio/renders/render.png`, `C:\renders\render.png`, or the `file:///mnt/studio/renders/render.png` spelling of either. Here you are naming the exact location on disk, so the situation no longer builds the path and the file lands where you said: no `outputs` directory, no node-name prefix, no version number added to the name. The situation still decides what happens when a file is already at that location — under `save_node_output` you get `render_1.png` rather than losing the earlier render — and it still creates any folders in the path that don't exist yet.

A web address is not a destination. A node cannot save to `https://example.com/render.png`, and typing one gives you an error rather than a file in an unexpected place.

Because an absolute path skips the project system, it also skips what the project system gives you: the path is specific to your machine, so a workflow carrying one will not find that location on someone else's computer. A path naming a drive the machine doesn't have — a `C:` path opened on macOS or Linux — gives you an error rather than a folder called `C:` somewhere unexpected. When you want *every* node to write somewhere new, edit the situation in your project file instead.

### Finding out which situation a node uses

Hover the node's filename parameter. Its tooltip names the situation, for example:

```
Output filename (uses 'save_node_output' situation template)
```

There is no panel that lists every node and its situation, so the tooltip is the reliable way to check a specific node. In a custom node's source, it is the `situation=` argument passed to `ProjectFileParameter`.

### Overriding a situation on one node

To change where a single node writes without editing your project file, click the **cog** button on the node's filename parameter. This creates a **File Output Settings** node wired into that parameter, pre-filled with the node's situation and current filename.

The File Output Settings node exposes what the situation had hidden, and each field can be changed:

- **Situation**: pick any situation, including custom ones from your project file. Changing it reloads the macro and collision policy below.
- **Macro**: the path template, editable for this one connection.
- **If File Exists**: the collision policy (Increment Version, Overwrite Existing, or Abort / Error).
- **Auto Create Path**: whether missing parent directories are created.

Anything you set here applies only to the node it is connected to. To change where *every* node writes, edit the situation in your project file instead.

## Putting a file's size, frame rate, or codec in its name

A situation's macro can include facts about the image or video being saved. Add a `media.` variable and the engine reads the value from the file as it saves. Nodes need no changes, and it works in every situation.

| Variable              | What it holds                                                                                                                                                                                                         | Filled in for |
| --------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------- |
| `{media.width}`       | Width in pixels                                                                                                                                                                                                       | Images, video |
| `{media.height}`      | Height in pixels                                                                                                                                                                                                      | Images, video |
| `{media.fps}`         | Frames per second, such as `24` or `23.976`                                                                                                                                                                           | Video         |
| `{media.duration}`    | Length in seconds                                                                                                                                                                                                     | Video         |
| `{media.codec}`       | Codec name, such as `h264`                                                                                                                                                                                            | Video         |
| `{media.channels}`    | Number of color channels, such as `3` for RGB                                                                                                                                                                         | Images        |
| `{media.color_space}` | Pillow image mode (`RGB` or `RGBA`, for example) or the OpenImageIO reader's color-space label (`srgb_rec709_scene` for some JPEGs, `lin_rec709_scene` for some EXRs, or `Unknown` when the reader supplies no label) | Images        |

For example, this macro saves a 1920x1080 image as `render_1920x1080.png`:

```yaml
macro: "{outputs}/{file_name_base}_{media.width}x{media.height}.{file_extension}"
```

A variable has no value when it doesn't apply to the file, such as `{media.fps}` on an image or any `media.` variable on a text file. Mark it optional with `?` so it drops out instead of stopping the save. Put the text around it inside the variable, after a colon, so that text drops out too: `^_` adds `_` before the value, and `fps` adds `fps` after it. This macro adds the size for images and video and the frame rate only for video:

```yaml
macro: "{outputs}/{file_name_base}{media.width?:^_}{media.height?:^x}{media.fps?:fps:^_}.{file_extension}"
```

It saves `render_1920x1080.png`, `render_1920x1080_24fps.mp4`, and `render.txt`. Text typed outside the braces always stays, so `{file_name_base}_{media.width?}x{media.height?}` would save a text file as `render_x.txt`.

Things to know:

- The values come from the file's contents, not its name. If a node saves a PNG under a `.jpg` name, the PNG's size is used.
- The engine must recognise the file format before filling in these variables.
- The project page shows a warning for a `media.` name that isn't in the table. The project still loads, and the misspelled variable has no value.
- `ListMediaVariablesRequest` returns every `media.` name this engine version fills in, each with a short description, for tools that offer the names in a situation's file path template.
- Nodes can't supply their own `media.` values. The prefix is reserved for what the engine reads from the file.
- In a file sequence, each frame is read as it's saved, so `media.` variables work in the frame's file name. They have no value in the sequence's folder name, because the folder is chosen before any frame exists.
- Audio files aren't read yet, so `media.` variables have no value for them.

## Adding custom situations

See [Customization Guide](customization.md) for examples.

Redefining a default situation such as `save_node_output` in your project file changes the destination for every node that uses it, with no node edits required. Adding a *new* situation only takes effect where something selects it: either a custom node passing `situation=` or a **File Output Settings** node pointed at it.
