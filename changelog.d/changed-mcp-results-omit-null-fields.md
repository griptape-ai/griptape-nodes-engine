- MCP tool results, including the built-in chat's tools, now leave out fields whose value is
  null, such as unset tooltips and options in node type descriptions. A missing field means
  null; `false`, `0`, and empty strings, lists, and objects are still sent. Free-form data,
  such as parameter values, node metadata, and `ui_options`, comes back exactly as stored,
  null entries included.
  [#6287](https://github.com/griptape-ai/griptape-nodes-engine/issues/6287)
