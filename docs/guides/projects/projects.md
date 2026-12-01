# Projects

A project template is a configuration that defines how files are organized and saved. It is the combination of [situations](situations.md), [directories](directories.md), and [environment variables](environment.md) that every node consults when it needs to save a file.

By default, Griptape Nodes ships with a built-in project template that handles the common cases — saving images, audio, and other outputs to an `outputs` folder in your workspace. A project file lets you change any of that: redirect where a particular kind of file is saved, add a new named location (like `renders/4k`), or inject environment variables specific to your project. You only write down the things you want to change; everything else continues to use the [default situations](situations.md#default-situations) and [default directories](directories.md#default-directories).

## The project file

Your workspace-level customizations live in a file named:

```
griptape-nodes-project.yml
```

Place this file in your workspace directory. It is optional — if absent, the [system defaults](#the-system-defaults) apply.

## Project file structure

```yaml
project_template_schema_version: "1.0.0"
name: "My Project"
description: "Optional description"

directories:
  outputs:
    path_macro: "renders"       # override the outputs directory path
  renders_4k:                   # add a new directory
    path_macro: "renders/4k"

situations:
  save_node_output:             # override an existing situation
    macro: "{outputs}/{workflow_name?:_}{file_name_base}{_index?:03}.{file_extension}"
  archive_render:               # add a new situation
    macro: "{renders_4k}/{workflow_name?:_}{file_name_base}.{file_extension}"
    policy:
      on_collision: overwrite
      create_dirs: true

environment:
  PROJECT_CODENAME: "aurora"

file_extension_directories:
  png: "images"
  mp4: "{outputs}/videos"
```

### Fields reference

| Field                             | Required | Description                                                                                                                                                                                                                                                                                          |
| --------------------------------- | -------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `project_template_schema_version` | Yes      | The project's schema version. Its **major** selects the defaults baseline (see [Schema versions](#schema-versions)); new projects are created at the latest (`"1.1.0"`). Older majors (e.g. `"0.5.1"`) still load against their own baseline.                                                        |
| `name`                            | Yes      | Human-readable name for this project                                                                                                                                                                                                                                                                 |
| `description`                     | No       | Optional description                                                                                                                                                                                                                                                                                 |
| `parent_project_path`             | No       | Path to a parent project YAML; the parent's merged template becomes the base for this one. See [Parent projects](#parent-projects).                                                                                                                                                                  |
| `workspace_dir`                   | No       | Directory this project uses as its workspace; the highest-priority workspace source. A string (absolute or relative to this YAML) or a per-platform mapping. Not inherited from a parent. See [Workspace directory](#workspace-directory).                                                           |
| `libraries_dir`                   | No       | Directory this project installs and resolves its libraries under. A string (absolute or relative to this YAML) or a per-platform mapping. **Inherited** down the parent chain (unlike `workspace_dir`), so children can share a parent's libraries. See [Libraries directory](#libraries-directory). |
| `situations`                      | No       | Dict of situation overrides and additions                                                                                                                                                                                                                                                            |
| `directories`                     | No       | Dict of directory overrides and additions                                                                                                                                                                                                                                                            |
| `environment`                     | No       | Dict of custom key-value variables                                                                                                                                                                                                                                                                   |
| `file_extension_directories`      | No       | Extension-to-folder routing; see [File Extension Directories](file_extension_directories.md)                                                                                                                                                                                                         |
| `provenance`                      | No       | What a provenance record holds for each kind of file, and whether a save fails when its record can't be written; see [Provenance settings](customization.md#provenance-settings)                                                                                                                     |

### Situation fields

Each entry under `situations` is keyed by situation name. You can provide any subset of these fields:

| Field                 | Required for new | Description                                        |
| --------------------- | ---------------- | -------------------------------------------------- |
| `macro`               | Yes              | Macro template string for the file path            |
| `policy`              | Yes              | Must include both `on_collision` and `create_dirs` |
| `policy.on_collision` | Yes              | One of: `create_new`, `overwrite`, `fail`          |
| `policy.create_dirs`  | Yes              | `true` to create missing directories automatically |
| `fallback`            | No               | Name of another situation to use if this one fails |
| `description`         | No               | Human-readable description                         |

When *modifying* an existing situation, you only need to provide the fields you want to change. When *adding* a new situation, `macro` and `policy` are required.

### Directory fields

Each entry under `directories` is keyed by the logical name:

| Field        | Required for new | Description                                                                                                                                           |
| ------------ | ---------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| `path_macro` | Yes              | Path string (may contain macros or environment variable references), or a per-platform mapping. See [Directories](directories.md#per-platform-paths). |

## The merge model

The project system uses a layered model:

1. **System defaults** — a complete, built-in project template that ships with Griptape Nodes. It defines all default situations and directories and is always loaded first.

1. **Parent chain** (optional) — when a project declares `parent_project_path`, the parent's merged template is loaded recursively and replaces the system defaults as this project's base. See [Parent projects](#parent-projects).

1. **This project's overlay** — the contents of this `griptape-nodes-project.yml`. It is merged *on top of* whatever base resolved above.

The merge behavior is additive and field-level:

- Situations and directories from the overlay are merged into the base. An overlay situation with the same name as a base situation changes only the fields you specify (e.g., just the macro, or just the policy). An overlay situation with a new name is added alongside the base.
- Environment entries in the overlay override entries with the same key in the base. New keys are added.
- `file_extension_directories` entries merge per-key the same way as environment entries. A `null` value tombstones the base entry.
- The `name` field is always taken from the overlay (required).

You never need to repeat inherited values. Your project file only needs to contain the things you want to change.

## Parent projects

A project can declare another project as its parent. The parent's fully merged template (after the parent has resolved its *own* parent chain) becomes the base, and this project's overlay is applied on top. This lets you keep a shared base configuration in one place — a team-wide directory layout, a fixed set of environment variables, a custom situation — and let derived projects inherit from it instead of restating every field.

```yaml
project_template_schema_version: "1.0.0"
name: "Marketing Renders"
parent_project_path: "../team-base/griptape-nodes-project.yml"

# Only the diffs against the parent need to be listed.
directories:
  outputs:
    path_macro: "renders/marketing"
```

### Path forms

`parent_project_path` accepts two forms:

| Form     | Example                                                      | Notes                                                                                                                          |
| -------- | ------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------ |
| Relative | `../team-base/griptape-nodes-project.yml`                    | Preferred. Resolved against the directory of *this* project's YAML file, so the link survives moves between machines and OSes. |
| Absolute | `/Users/alice/projects/team-base/griptape-nodes-project.yml` | Bakes in a per-machine path; works locally but does not travel.                                                                |

No macros are expanded inside `parent_project_path`. Tokens like `{workspace_dir}`, `{project_dir}`, and `{outputs}` are not substituted here. Macros belong in `path_macro` and `situations.*.macro` fields. `~` and environment variables *are* expanded — see [Path values](#path-values-in-workspace_dir-libraries_dir-and-parent_project_path).

### Inheritance and tombstones

The parent chain is resolved before merge. A grandchild → child → parent → defaults chain composes the same way the workspace overlay composes onto defaults: each level's fields override or extend the level beneath it.

To **drop** an inherited entry rather than override it, set the value to `null`:

```yaml
directories:
  scratch: null   # remove the parent's `scratch` directory entirely
```

Setting `parent_project_path: null` explicitly clears an inherited link, falling the project back to the system defaults as its base. Omitting the field entirely inherits the parent's link (which is rarely what you want — typically you set `parent_project_path` on each child explicitly).

A project whose base *is* the system defaults should leave `parent_project_path` out entirely — absence already means "system defaults are the base," so there is nothing to point at. Only set the field when the parent is a *different* project file. This matters for sharing: writing a parent path into a project saved to shared or synced storage bakes in a machine-specific link that will not resolve on another person's machine, so a default-derived project should carry no path at all.

### Parents load with their children

You never have to register a parent separately. Loading a child loads every project in its
chain, so a parent named only by `parent_project_path` becomes a project the engine knows
about and appears in the projects list alongside its children — even when the child is the
only project you opened or pointed `project_file` at.

Parents are loaded, not *added*: they are not written into your saved project list, so
opening a child does not permanently accumulate its ancestors. A parent that you had
already registered yourself keeps the entry it already had.

This happens only when the child itself loads. If the child turns out to be unusable, or you
do not have permission to open it, nothing from its chain is left in the projects list.

### Cycles and missing parents

The engine refuses to load a project whose parent chain contains a cycle. A direct self-reference, A → B → A, and longer cycles are all caught and reported as a validation error on the child being loaded.

A parent that cannot be read or parsed surfaces as a validation error on the child as well. The child is not silently downgraded to the system defaults — the load fails so the problem is visible.

### Sharing across machines

A workspace zipped on one machine and unpacked on another will keep parent links intact as long as the parent is referenced with a relative path and travels alongside the child inside the workspace. Absolute paths break across machines (different home directories, different drive letters); the relative form is what makes parent chains portable.

## Path values in `workspace_dir`, `libraries_dir`, and `parent_project_path`

These three fields all accept a path, and all three read it the same way, in this order:

1. **`~` and environment variables expand first.** `~` becomes your home directory, and `${NAME}` (or `%NAME%` on Windows) is replaced with that variable's value.
1. **A path that is still relative** after expansion resolves against the directory of the project file that declared it, so the value travels with the project.
1. The result is normalized, so two spellings of the same folder mean the same folder.

Expansion happening *first* is what makes this work: `${STUDIO_LIBS}/griptape-libraries` is an absolute path once `STUDIO_LIBS` is filled in, and is treated as one rather than being tacked onto the project folder.

```yaml
libraries_dir: "${STUDIO_LIBS}/griptape-libraries"   # absolute once STUDIO_LIBS is set
workspace_dir: "~/Projects/marketing"                # your home directory
```

**Which variables count.** Only the environment the engine was launched with — what your shell, launcher, or studio pipeline exported before Griptape Nodes started. A project's own `environment:` block is deliberately **not** consulted here: those variables are applied when the project is *activated*, which happens after these fields have already been resolved. If a project's own environment could change what its workspace and libraries folders mean, a field's meaning would depend on which project happened to be open at the time.

**`{macro}` tokens are not expanded.** `{workspace_dir}`, `{project_dir}`, `{outputs}`, and any other macro token is rejected rather than substituted — the engine reports the field as unresolvable instead of creating a folder literally named `{outputs}`. Macros belong in `path_macro` and `situations.*.macro` fields, which resolve against runtime state these fields cannot depend on.

**One variable is always available: `${GTN_DEFAULT_LIBRARIES_ROOT}`.** The engine publishes it at startup, so unlike `${STUDIO_LIBS}` above it needs no setup on any machine. It holds the absolute directory libraries install under by default — the same place `griptape-nodes init` puts the standard library — which makes it the portable way to point a project at this engine's existing library tree instead of downloading a second copy:

```yaml
libraries_dir: "${GTN_DEFAULT_LIBRARIES_ROOT}/shared"
```

It does not follow a project's own `libraries_dir`, since that is the field reading it. See [Variables the engine publishes](../configuration.md#variables-the-engine-publishes).

Three things worth knowing before you rely on a variable:

- `%NAME%` expands **only on Windows**. For a value that has to work everywhere, use `${NAME}` or the per-platform mapping form.
- A bare `$NAME` (no braces) is **not** a variable here. It is indistinguishable from a real folder name such as `$Recycle.Bin`, so it stays literal — always write `${NAME}`.
- A variable only makes a path portable if every machine defines it. A relative path needs no such agreement, so prefer relative when the target travels with the project.

### A path that cannot be resolved is an error

Leaving one of these fields **out** is always fine — the project simply falls back to the next source (a parent's value, the config, the global default). But a field that *is* written and cannot produce a path means the project is asking for something this machine cannot give it, and the engine will not quietly substitute somewhere else. **The project fails to load**, reports [`UNUSABLE`](#validation-status), and its validation problems name the field, the line, and the reason. Any project that lists it as a parent fails too, with a problem pointing at its `parent_project_path`.

Three things trip this:

- `${STUDIO_LIBS}/libraries` when `STUDIO_LIBS` is not set — no literal `${STUDIO_LIBS}` folder is created.
- `{outputs}/libraries` or any other `{macro}` token.
- A per-platform mapping with no entry for the machine you are on and no `default`.

That last one is the case worth planning for, and `default` is the fix. A mapping that names only `windows` says nothing about what a teammate on Linux should get, so the honest answer on their machine is a failed load rather than a guess:

```yaml
libraries_dir:
  windows: "D:/shared-libraries"      # the fast local volume, Windows only
  default: "./libraries"              # everyone else: beside the project
```

The failure is deliberately loud, because the alternative is worse: a shared project pinning `${STUDIO_LIBS}` would otherwise load for every teammate who has not set that variable and silently install a second copy of every library somewhere they never chose. Set the variable, add a `default`, or remove the field.

## Workspace directory

The optional `workspace_dir` field names the directory this project uses as its [workspace](workspace.md). When set, it is the **highest-priority** workspace source — it overrides the per-user `project_workspaces` mapping, the `GTN_CONFIG_WORKSPACE_DIRECTORY` env var, the project-adjacent config, parent inheritance, and the global default.

When you create a **v1** project, the creation UI writes `workspace_dir: "./"` into it, which makes it self-contained: the workspace resolves to the project's own folder. It is still an ordinary, optional field — clear it (or set it to `null`) to fall back to inheriting the workspace from a parent or the global default. **v0** projects are not given a default `workspace_dir`. (The engine's default template itself leaves `workspace_dir` unset for every major; the `./` is supplied at creation, not inherited from the default.)

The value takes one of two forms:

```yaml
# A string: absolute, or relative to this project file's directory.
workspace_dir: "./workspace"

# Or a per-platform mapping with optional linux / darwin / windows / default keys.
workspace_dir:
  darwin: "/Volumes/fast/ProjectA"
  windows: "D:/ProjectA"
  default: "./workspace"
```

A relative path resolves against the directory of *this* project's YAML file — the same rule `parent_project_path` uses — so a relative value travels with the project across machines and operating systems. `~` and environment variables are expanded (see [Path values](#path-values-in-workspace_dir-libraries_dir-and-parent_project_path)). The raw value is stored verbatim and only resolved to an absolute path at workspace-resolution time; it is never absolutized on save. The target directory does not need to contain a `griptape_nodes_config.json`; an empty directory is valid.

For the per-platform form, the engine picks the entry matching the current platform. When that platform's key is unset it falls back to `default`. If neither the platform key nor `default` is set, the project does not load on that platform — see [A path that cannot be resolved is an error](#a-path-that-cannot-be-resolved-is-an-error). Otherwise the resolved value feeds [Workspace resolution](workspace.md#workspace-resolution) as its highest-priority source.

Unlike most fields, `workspace_dir` is **not inherited** from a parent project. It describes this project's own workspace and is taken from this project's overlay alone — a child does not adopt its parent's `workspace_dir`. (Cross-project workspace inheritance is handled separately by the resolution ladder's parent-chain step, not by the merge model.) Setting `workspace_dir: null` or omitting the field both leave the project with no declared workspace.

## Libraries directory

The optional `libraries_dir` field names the directory this project installs and resolves its libraries under, decoupled from the workspace. Use it so a group of related projects can share one library install location — a library is downloaded once and every project that points at the same directory reuses it instead of re-downloading.

The value takes one of two forms:

```yaml
# A string: absolute, or relative to this project file's directory.
libraries_dir: "./libraries"

# Or a per-platform mapping with optional linux / darwin / windows / default keys.
libraries_dir:
  darwin: "/Volumes/fast/shared-libraries"
  windows: "D:/shared-libraries"
  default: "./libraries"
```

A relative path resolves against the directory of *this* project's YAML file — the same rule `parent_project_path` and `workspace_dir` use — so a relative value travels with the project across machines. `~` and environment variables are expanded (see [Path values](#path-values-in-workspace_dir-libraries_dir-and-parent_project_path)). The raw value is stored verbatim and only resolved to an absolute path at resolution time; it is never absolutized on save. For the per-platform form, the engine picks the entry matching the current platform, falling back to `default`; with neither present the project does not load on that platform (see [A path that cannot be resolved is an error](#a-path-that-cannot-be-resolved-is-an-error)).

### Inheritance and resolution

`libraries_dir` resolves by the following order, **highest priority first**:

1. The project's **own** `libraries_dir` field.
1. The nearest ancestor that declares a `libraries_dir`, walking the [parent-project chain](#parent-projects) — resolved against **that ancestor's** directory. This is what lets a child adopt its parent's library tree.
1. No declared value anywhere in the chain: libraries fall back to the workspace-relative `libraries_directory` config value (default `libraries`, i.e. `<workspace>/libraries`). See [Configuration](../configuration.md#separating-libraries-from-the-workspace).

This is the **key difference from `workspace_dir`**: `workspace_dir` is never inherited from a parent, but `libraries_dir` **is**. A child that declares no `libraries_dir` of its own adopts the nearest ancestor that declares one (only an *explicit* value is inheritable — a parent that leaves the field unset contributes nothing, and the walk continues past it). This is why the creation UI writes `libraries_dir: "./libraries"` into a **top-level** project (whose parent is the system defaults) but leaves it unset on a child: the top-level project declares an explicit, inheritable library root, and each child under it shares that root by default. A child can still declare its own `libraries_dir` to opt out, or set `libraries_dir: null` to tombstone an inherited value and fall back to the workspace-relative default.

Like `workspace_dir`, `libraries_dir` is **not merge-inherited**: it is taken from this project's overlay alone and a child does not pick up the base's value through the [merge model](#the-merge-model). Cross-project inheritance is handled by the resolution order above (the parent-chain walk), not by merge.

### Seeing where the paths ended up

Because the answer can come from any of the three places above, you do not have to work it out yourself. `ListProjectTemplatesRequest` reports each project's effective `workspace_dir` and `libraries_root` as absolute paths, resolved exactly the way activating the project resolves them — including inheritance from a parent, so a parent and its children show the same libraries root.

Both are reported for every project that loaded from a file, and are `null` only for an entry with no backing project file (the system defaults) or one that failed to load. They are never `null` because resolution gave up: a project whose declared paths cannot be resolved does not load at all.

## Validation status

When a project file is loaded, it receives one of four statuses:

| Status     | Meaning                                                                                |
| ---------- | -------------------------------------------------------------------------------------- |
| `GOOD`     | Loaded and fully valid                                                                 |
| `FLAWED`   | Loaded but has warnings (e.g., behind the latest version for its major) — still usable |
| `UNUSABLE` | Errors prevent the template from being used                                            |
| `MISSING`  | The project file was not found                                                         |

When a project file has `UNUSABLE` or `MISSING` status, Griptape Nodes falls back to the system defaults. You can inspect validation problems (with field paths and line numbers) to diagnose issues.

## The system defaults

The system defaults define these situations and directories out of the box. See [Situations](situations.md) and [Directories](directories.md) for full details.

## Schema versions

`project_template_schema_version` is read as a [semantic version](https://semver.org); its **major** component selects which defaults baseline the project merges onto. This lets the defaults change in a breaking way under a new major while existing projects keep the behavior they were written against:

- **v0 (`0.x`)** — the legacy baseline. File destinations are workspace-root-relative and files are not routed into per-type subfolders by default.
- **v1 (`1.x`)** — the current baseline. File destinations are workflow-relative, output files route through [file-extension directories](file_extension_directories.md), and a new project is **self-contained by default** — the creation UI writes [`workspace_dir`](#workspace-directory): `./` into a new v1 project so it resolves its workspace to its own folder (the field is an ordinary, removable override, not baked into the default template). A new **top-level** v1 project also gets [`libraries_dir`](#libraries-directory): `./libraries` so its child projects can inherit and share its library tree. New projects are created at `1.1.0`.

A project always merges onto the baseline for **its own** major, so opening an older-major project never silently shifts its layout.

### Saving and version roll-forward

Saving a project rolls its version forward to the latest **within its own major** (an additive change — e.g. a `0.4.0` project becomes `0.5.2` on save). Saving never crosses a major: a v0 project is never silently turned into v1, because that would change where its files land. A project behind the latest version for its major loads with a `FLAWED` warning (still fully usable).

### Upgrading across a major

Moving a project to a new major is **explicit and opt-in** (in the GUI, the "Upgrade schema" action in [Manage Projects](gui_guide.md)). Upgrading re-bases the project on the new major's defaults: only the values you explicitly overrode are kept; everything else adopts the new defaults. This is a **breaking** change — the project's effective workspace, library, and file locations can move — which is why it never happens automatically.
