- Library workers no longer fail to start when the active project declares its own `id` and was
  picked through the `project_file` setting or the workspace's `griptape-nodes-project.yml` rather
  than added to `projects_to_register`. A worker now finds a project by id among every project its
  machine has registered, the same ones the engine loads at startup.
  [#6533](https://github.com/griptape-ai/griptape-nodes-engine/issues/6533)
