- The engine's MCP server now refuses browser requests from pages other than the Griptape Nodes
  editors and the origins in `transport_allowed_origins`, so a web page can no longer reach it,
  including through DNS rebinding.
