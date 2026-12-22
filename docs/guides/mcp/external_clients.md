# Connect External MCP Clients to Griptape Nodes

Griptape Nodes runs its own MCP server so external agents (Claude Desktop, Claude Code, Cursor, VS Code, etc.) can drive the engine. This page is the inverse of the rest of this section: instead of Griptape Nodes consuming external MCP servers, here we expose Griptape Nodes itself as an MCP server.

## URL

By default the engine listens on:

```
http://localhost:8125/mcp/
```

The transport is **Streamable HTTP**. The trailing slash is recommended; the server also answers at `/mcp` for clients that drop it.

## Token

Griptape Nodes only accepts connections from apps you've set up. Every request must carry a token,
sent as an `Authorization` header:

```
Authorization: Bearer <token>
```

The same token admits a connection to the engine's other direct transports, `websocket_direct`
and `http_direct`, not only MCP — see [Credentials](../transports.md#credentials).

The easiest way to set one up is in the editor: open **Settings > MCP Servers**, and under
**Connect Other Apps** copy the token the engine created (**Generate Token** appears only when
there is none). The same section shows the address and token, and
**Copy Config** buttons copy a ready-made configuration for Claude Code, Cursor, VS Code, or
Claude Desktop. A new token works at once, without restarting the engine.

The token is saved as the `GTN_ENGINE_ACCESS_TOKEN` secret. You can also set it yourself, as an
environment variable or on the **Secrets** settings page; an environment variable wins over a
saved secret, and the editor can't change it. Any long random string works, for example the
output of `openssl rand -hex 32`. Keep it private: anything that has the token can drive the
engine.

When Griptape Nodes Desktop runs this engine, Desktop sets the token itself: Connect Other Apps
shows it read-only, and in Desktop's own window links to Desktop's
[Settings > Engine Access Token](../desktop/app_settings.md#engine-access-token), where
**Regenerate** restarts the engine — any workflow running on it stops, and any app still using the
old token needs the new one before it can reconnect.

If no token is set, the engine creates one the first time it starts and saves it as the
`GTN_ENGINE_ACCESS_TOKEN` secret, so Connect Other Apps always has one to show — unless
`GTN_REQUIRE_ENGINE_ACCESS_TOKEN=false`, in which case none is created. The editor's own chat
agent uses the same token. A request without the right token gets `401 Unauthorized`. A web page
can't connect either: the server sends no CORS headers, so a browser won't let a page read its
responses, and it refuses a browser request outright unless it comes from a Griptape Nodes editor
or an origin listed in `transport_allowed_origins`.

For a client that can't send headers, set `GTN_REQUIRE_ENGINE_ACCESS_TOKEN=false`. MCP and the
other direct transports then accept a request without the token that reaches the engine through
loopback, including through a local proxy or tunnel (for MCP, only one whose `Host` is `localhost`
or a loopback address); one that arrives any other way still needs it. Any program on your machine can then drive the engine, so only do this when
you trust everything that runs there.

## Library tools

Some node libraries provide their own MCP tools (see
[`get_mcp_tools`](../../development/custom_nodes/advanced_libraries.md#get_mcp_tools)). These
tools aren't served at the main address above. The editor's chat agent picks them up without
any setup (see [Library tools](../agent/mcp_servers.md#library-tools)).

To use one library's tools, add its address to your client as a separate server. The address
ends with the library's name in lowercase, with underscores in place of spaces and punctuation.
For a library named "Acme Render Tools":

```
http://localhost:8125/mcp/libraries/acme_render_tools/
```

Or, to get the engine's tools and some libraries' tools from one server, add the libraries to the
main address, separated by commas. For "Acme Render Tools" and "Paint & Composite Tools":

```
http://localhost:8125/mcp/?libraries=acme_render_tools,paint_composite_tools
```

## Overrides

The server is controlled by environment variables:

| Variable                          | Default      | Description                                                                                                                       |
| --------------------------------- | ------------ | --------------------------------------------------------------------------------------------------------------------------------- |
| `GTN_MCP_SERVER_HOST`             | `localhost`  | IPv4 interface to bind. Use `127.0.0.1` to be explicit, or `0.0.0.0` for LAN.                                                     |
| `GTN_MCP_SERVER_PORT`             | `8125`       | TCP port. Each engine on the computer needs its own.                                                                              |
| `GTN_ENGINE_ACCESS_TOKEN`         | created once | The token clients send to this server, `websocket_direct`, and `http_direct`. See [Token](#token).                                |
| `GTN_REQUIRE_ENGINE_ACCESS_TOKEN` | `true`       | Set to `false` to accept requests without the token that arrive through loopback, on this server and the other direct transports. |

The engine reads every variable except `GTN_ENGINE_ACCESS_TOKEN` and `GTN_REQUIRE_ENGINE_ACCESS_TOKEN` when it starts, before it loads `.env` files, so set them in the environment the engine is launched from; an entry in a `.env` file or on the Secrets page has no effect. Those two can also come from a `.env` file or the Secrets page. Restart the engine after changing `GTN_REQUIRE_ENGINE_ACCESS_TOKEN`.

The engine listens on exactly this address. If the port is already in use, usually by another engine, the engine stops at startup with an "Address In Use" message. To run more than one engine on a computer, give each its own port, such as `GTN_MCP_SERVER_PORT=8135`, and point that engine's MCP clients at it.

!!! warning "Local-only by default"

    The engine binds to `localhost`, which means only processes on the same machine can reach it. The server refuses browser requests from pages other than the Griptape Nodes editors and the origins in `transport_allowed_origins`, which stops web pages from reaching it, through DNS rebinding or otherwise. Bound to `0.0.0.0` or another interface, the token is the only protection, and it travels unencrypted over plain HTTP. Only expose the port on a network you trust.

## Client configuration

### Claude Code

Add to `~/.claude.json` (or use `claude mcp add`):

```json
{
  "mcpServers": {
    "griptape-nodes": {
      "type": "http",
      "url": "http://localhost:8125/mcp/",
      "headers": { "Authorization": "Bearer <token>" }
    }
  }
}
```

### Cursor

Create `~/.cursor/mcp.json` for global access, or `.cursor/mcp.json` in a workspace:

```json
{
  "mcpServers": {
    "griptape-nodes": {
      "url": "http://localhost:8125/mcp/",
      "headers": { "Authorization": "Bearer <token>" }
    }
  }
}
```

### VS Code

Create `.vscode/mcp.json` in your workspace, or open the user file via **MCP: Open User Configuration**:

```json
{
  "servers": {
    "griptape-nodes": {
      "type": "http",
      "url": "http://localhost:8125/mcp/",
      "headers": { "Authorization": "Bearer <token>" }
    }
  }
}
```

Note that VS Code uses `servers` (not `mcpServers`) and `"type": "http"`.

### Name a workflow in the configuration

To point a client at one workflow, add its id as an `X-Griptape-Workflow-Id` header. See [Choose the workflow](#choose-the-workflow). In Claude Code:

```json
{
  "mcpServers": {
    "griptape-nodes": {
      "type": "http",
      "url": "http://localhost:8125/mcp/",
      "headers": { "Authorization": "Bearer <token>", "X-Griptape-Workflow-Id": "<workflow id>" }
    }
  }
}
```

Cursor and VS Code take the same `headers` object beside `url`.

### Claude Desktop

Claude Desktop's `claude_desktop_config.json` only supports `stdio` servers, and **Settings → Connectors → Add custom connector** can't send the token. Wrap the URL with [`mcp-remote`](https://www.npmjs.com/package/mcp-remote) in the config file instead:

```json
{
  "mcpServers": {
    "griptape-nodes": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "http://localhost:8125/mcp/", "--header", "Authorization:${GTN_AUTH_HEADER}"],
      "env": { "GTN_AUTH_HEADER": "Bearer <token>" }
    }
  }
}
```

The header value goes in `env`, with no spaces in `args`, because on Windows `npx` doesn't keep
spaces inside an argument.

## Verifying the connection

The simplest non-interactive check is the [MCP Inspector](https://github.com/modelcontextprotocol/inspector) CLI. The engine speaks Streamable HTTP, so pass `--transport http`:

```bash
npx -y @modelcontextprotocol/inspector --cli http://localhost:8125/mcp/ \
  --transport http --method tools/list --header "Authorization: Bearer $GTN_ENGINE_ACCESS_TOKEN"
```

Without `--transport http` the inspector defaults to SSE and you'll see `SSE error: Non-200 status code (400)`, which is the engine refusing an SSE-style GET without an MCP session.

The inspector also has a browser UI:

```bash
npx -y @modelcontextprotocol/inspector
```

Paste `http://localhost:8125/mcp/` into the URL field, pick **Streamable HTTP** as the transport, and add the `Authorization` header. If the connection fails with `403 Origin not allowed` or a network error, the browser is calling the server directly. The server refuses that origin and sends no CORS headers, so adding it to `transport_allowed_origins` doesn't help. Use the CLI command above instead.

## Choose the workflow

Tool calls that build or change a workflow act on one open workflow. A client names it in one of two ways:

- **A header.** Send the workflow's id in an `X-Griptape-Workflow-Id` header. Every tool call acts on that workflow, including each request inside `EventRequestBatch`. A workflow keeps its id when it is saved. `ListOpenWorkflowsRequest` lists every open workflow with its id.
- **The session's own workflow.** A client that sends no header can open a workflow with `OpenWorkflowRequest`. Name an open workflow's `workflow_id` to work in it: it comes back with `already_open` set and nothing about it changes. Name none, with `create_flow` set to `true`, to start a new one. Later calls in the same MCP session act on that workflow. Any call that reports the workflow it opened in `open_workflow` does the same, such as `SetWorkflowContextRequest`, or `EnsureWorkflowAndFlowRequest` when it opens one.

A client can send both: add an `X-Griptape-Conversation-Id` header with any id of your own, and the `X-Griptape-Workflow-Id` header names the workflow the conversation starts in. A workflow the conversation opens then becomes the one its later calls act on, in every MCP session that sends the same conversation id. The Griptape Nodes chat agent works this way, with one conversation per chat.

Closing a workflow with changes that aren't saved fails when it comes from a tool call, because closing deletes the workflow's nodes. That covers `CloseWorkflowRequest`, and `ClearAllObjectStateRequest` while any open workflow has unsaved changes. Save the workflow with `SaveWorkflowRequest` first, or close its tab in the editor. To work in another workflow, open it with `OpenWorkflowRequest` instead of closing the one you're in.

When the workflow a call acts on isn't open, such as after its tab was closed, the call fails with `WorkflowNotOpenResultFailure`. Its `open_workflows` lists the workflows that are open, so you can open one of them with `OpenWorkflowRequest`. A session keeps naming its own workflow after it closes, so every call fails this way until the session opens another, unless the session closed it itself with `CloseWorkflowRequest` or `ClearAllObjectStateRequest`. To close a workflow, send `CloseWorkflowRequest` with its `workflow_id`. It closes that workflow whichever one the header or the session names. A call that acts on a workflow, with neither a header nor a workflow of its session's own, fails with `WorkflowNotNamedResultFailure`, even when exactly one workflow is open in the engine. Send the header, or open a workflow with `OpenWorkflowRequest` first.

## Undo

An agent's changes can be undone one tool call at a time, and an `EventRequestBatch` undoes as one step. Call `UndoRequest` and `RedoRequest` to step back and forward, or set the same `undo_group` on several calls to undo them together. See [Undo and redo](../transports.md#undo-and-redo).

## Parameter values

Parameter and flow variable values arrive as plain JSON. Values of types JSON lacks arrive as
their closest JSON form: tuples and sets as lists, enums as their value, paths as text, and
artifacts and other objects as their fields:

```json
{"type": "ImageUrlArtifact", "value": "https://example.com/cat.png"}
```

Send values back as plain JSON too. Two kinds of dict arrive wrapped instead, and go back as they
arrived. A dict with its own `"$type"` key is wrapped so the key isn't read as a type. A dict
whose keys would collide as text, such as `1` and `"1"`, arrives as key-value pairs so no entry is
lost:

```json
{"$type": "builtins:dict", "$value": {"$type": "app.bsky.feed.post", "text": "hi"}}
{"$type": "builtins:dict", "$value": [[1, "a"], ["1", "b"]]}
```

A value that can't be written as JSON, such as an open file, is sent as its Python `str()` in
fields that only show it, for example
`"<_io.TextIOWrapper name='notes.txt' mode='r' encoding='UTF-8'>"`. Anywhere else the result
can't be sent, and the request gets a failure whose message names the value instead.

## Install the workflow-construction skill

The engine ships a [`griptape-nodes-workflows` skill](https://docs.griptapenodes.com/en/stable/skills/griptape-nodes-workflows/SKILL/) that teaches an agent how to drive the MCP tools described above (cold-start recipe, `EventRequestBatch`, common gotchas). Claude Code, Cursor, and VS Code natively load skills with the `name` + `description` frontmatter convention from [agentskills.io](https://agentskills.io), so installation is a directory drop.

The published markdown lives at:

```
https://docs.griptapenodes.com/en/stable/skills/griptape-nodes-workflows/SKILL/index.md
```

Whichever scope you choose, the directory name **must** be `griptape-nodes-workflows` (it has to match the `name` field in the frontmatter) and the file **must** be named `SKILL.md`.

### Per-client install paths

| Client            | Project scope                                      | User scope                                            |
| ----------------- | -------------------------------------------------- | ----------------------------------------------------- |
| Claude Code       | `.claude/skills/griptape-nodes-workflows/SKILL.md` | `~/.claude/skills/griptape-nodes-workflows/SKILL.md`  |
| Cursor            | `.cursor/skills/griptape-nodes-workflows/SKILL.md` | `~/.cursor/skills/griptape-nodes-workflows/SKILL.md`  |
| VS Code (Copilot) | `.github/skills/griptape-nodes-workflows/SKILL.md` | `~/.copilot/skills/griptape-nodes-workflows/SKILL.md` |

Cursor and VS Code also pick up `.agents/skills/` (project) and `~/.agents/skills/` (user), and VS Code additionally recognizes `.claude/skills/` / `~/.claude/skills/`. If you want one folder to serve multiple clients, drop the skill at `~/.agents/skills/griptape-nodes-workflows/SKILL.md`.

### Install in one command

Adjust `DEST` per the table above:

```bash
DEST="$HOME/.claude/skills/griptape-nodes-workflows"
mkdir -p "$DEST" \
  && curl -fsSL https://docs.griptapenodes.com/en/stable/skills/griptape-nodes-workflows/SKILL/index.md \
       -o "$DEST/SKILL.md"
```

Confirm it loaded by typing `/skills` in chat (Claude Code or VS Code) or opening the Skills tab in the customization menu (Cursor).
