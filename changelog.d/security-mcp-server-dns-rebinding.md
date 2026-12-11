- The engine's MCP server now refuses requests addressed to any host name other than `localhost`
  or `127.0.0.1` while bound to `localhost`, so a web page can no longer reach it through DNS
  rebinding.
