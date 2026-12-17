- A project template's `environment` entries that set `GTN_CONFIG_*` values now take effect as
  soon as the project activates, instead of waiting for the next unrelated config write. One
  effect: re-selecting a project whose template sets `libraries_directory` or
  `workspace_directory` through the environment no longer spuriously reloads libraries and
  closes open workflows on every re-select.
