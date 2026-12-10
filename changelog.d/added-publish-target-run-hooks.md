- A publish target with a Configuration node can set `library_pre_run_hook` and
  `library_post_run_hook` on `PublishWorkflowRegisteredEventData` to change a published workflow's
  input before it runs and its output before it's returned, without subclassing a workflow
  executor. `WorkflowPackager` also gains `write_templated_file`, for bundling a library's own
  templated file, and `package_to_zip`, for zipping a folder bundle. No library uses these yet.
  [#5179](https://github.com/griptape-ai/griptape-nodes-engine/issues/5179)
