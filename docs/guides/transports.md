# Transports: Connecting into the Engine

The Griptape Nodes engine is the program that runs your workflows. The editor is one way to talk to it, but not the only one: pipeline scripts, a panel inside your DCC, a studio dashboard, or a command in a terminal can all send the engine requests and read back the results.

A **transport** is the connection an external program uses to reach the engine. If you have set up an [MCP server](mcp/index.md), you have already picked a transport there (stdio, SSE, streamable HTTP, WebSocket); engine transports are the same idea, pointed the other way. Instead of the engine connecting out to a server, your program connects in to the engine.

## Choosing a transport

| Transport          | Reach it from                    | Talks back? | On by default                             | Good for                                                        |
| ------------------ | -------------------------------- | ----------- | ----------------------------------------- | --------------------------------------------------------------- |
| `local_socket`     | Programs on the same machine     | Yes         | Yes                                       | The `gtn request` command, local agents and scripts             |
| `websocket_direct` | `ws://127.0.0.1:18125`           | Yes         | No                                        | The editor on the same machine, DCC panels, custom frontends    |
| `http_direct`      | `http://127.0.0.1:18126`         | No          | No                                        | Fire-and-forget scripts, webhooks, farm hooks, simple web pages |
| `websocket_api`    | Anywhere, through Griptape Cloud | Yes         | Yes, when a Griptape Cloud API key is set | An editor in a browser driving an engine on a different machine |

A few rules of thumb:

- **Staying on one machine?** Use `local_socket` or `websocket_direct`. Nothing leaves the machine.
- **Just need to kick something off?** Use `http_direct`. Any program that can send an HTTP POST can use it, with nothing to keep open.
- **Need the answer back?** Use `local_socket` or `websocket_direct`. `http_direct` only receives: it confirms your request arrived, and the result is delivered over a transport that can send (see [Getting results back](#getting-results-back)).
- **Editor and engine on different machines?** Use `websocket_api`. See [How the editor reaches the application](../architecture.md#how-the-editor-reaches-the-application).

You can run several transports at once. The engine answers on all of them.

The local transports (`local_socket`, `websocket_direct`, `http_direct`) only start when the engine has a license or a Griptape Cloud API key (`GT_CLOUD_API_KEY`, which `gtn init` sets up). Without either, the engine logs that the transport needs one and leaves it off.

## Credentials

The editor authenticates itself automatically when its own server is on loopback (the default);
there's nothing to set up there. On a non-loopback bind, `/local-config.json` serves
`engineAccessToken: null`, so the editor has no token to send either. The rest of this section is
for your own scripts, DCC panels, and custom frontends.

Every connection to `websocket_direct` or `http_direct` must present a credential: the engine
access token, or a Griptape Cloud connect grant. This keeps out web pages open in your browser
and other computers. It doesn't keep out programs on your computer: when the editor server is bound
to `127.0.0.1`, any program on the computer, including one run by another user account, can read
the token from it.

Get a token from the editor's **Settings > MCP Servers > Connect Other Apps** (see
[Token](mcp/external_clients.md#token)) — it works for every transport, not only MCP.

- **Any client outside a browser** (a script, a DCC panel, a custom frontend) sends it as an
    `Authorization: Bearer <token>` header, on the WebSocket upgrade or the HTTP request. A connect
    grant goes in that header on `http_direct` only: on `websocket_direct` a grant on the upgrade is
    for another engine connecting in, so a client sends its grant in the `authenticate` frame below.

- **A browser connecting to `websocket_direct`** can't set a header on a WebSocket upgrade, so it
    sends the credential as the connection's first frame instead:

    ```json
    {"type": "authenticate", "payload": {"credential": "<token>"}}
    ```

    The engine answers `{"type": "authenticated"}` and processes no other frame until then. A
    browser POSTing to `http_direct` isn't a WebSocket upgrade, so it sends the `Authorization`
    header like any other client.

| Where the credential is sent               | Refusal                                                                                                                                                                                                                                                                                             |
| ------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `websocket_direct`, upgrade `Origin`       | The upgrade is refused with `403` before any credential is checked, when the upgrade names an `Origin` (a browser page) that isn't a Griptape Nodes editor or listed in `transport_allowed_origins`. A client that sends no `Origin`, such as a script or DCC panel, is unaffected.                 |
| `http_direct`, `Authorization` header      | `401`, with `WWW-Authenticate: Bearer`, for a missing or invalid credential. `403` for a connect grant that has expired or is for another engine or organization, or one the engine can't check yet.                                                                                                |
| `websocket_direct`, `Authorization` header | The upgrade is refused before any WebSocket opens: `401` for an invalid token, `403` for a connect grant refused as for `http_direct`. A connect grant here admits only another engine connecting in: a client that sends one is closed with `1008` when it sends anything but an `identify` frame. |
| `websocket_direct`, `authenticate` frame   | The connection closes with `4401`: a missing, invalid or refused credential, a frame other than `authenticate` sent first, or no frame within 5s.                                                                                                                                                   |
| `websocket_direct`, `authenticate` frame   | The connection closes with `1013` when the engine can't check the credential yet: a connect grant before the engine has registered with Griptape Cloud, or a token it couldn't read. Retry the connection.                                                                                          |

For a client that can't send a credential at all, `GTN_REQUIRE_ENGINE_ACCESS_TOKEN=false` admits
a connection with none that reaches the engine through loopback, including through a local proxy
or tunnel; one that arrives any other way still needs a credential.
This is unsafe: any program on this computer can then drive the engine. The origin check below
still applies.

## Turning transports on and off

Transports are set under the `transports` key of a `griptape_nodes_config.json` file, keyed by transport name. Name only the transports you want to change; the rest keep their defaults. For example, to turn on both direct transports:

```json
{
    "transports": {
        "websocket_direct": {"enabled": true},
        "http_direct": {"enabled": true}
    }
}
```

Restart the engine after changing a transport. See [Engine Configuration](configuration.md) for where config files live and the order they load in.

You can also set a transport from the environment, with the [`GTN_CONFIG_` overrides](configuration.md#environment-variable-overrides). The path is `transports`, then the transport name, then the setting, joined with double underscores:

```bash
GTN_CONFIG_TRANSPORTS__HTTP_DIRECT__ENABLED=true gtn
GTN_CONFIG_TRANSPORTS__WEBSOCKET_DIRECT__PORT=19125 gtn
```

`transport_allowed_origins` is a list, so like other list settings it can only be set in a config file. A value set from the environment isn't a list, so it's ignored with an error in the log, and the transports allow only the editor's own origins.

### Settings

| Setting                                     | Default                              | What it does                                                                                                                                                                                                                                                                                                                                                                                         |
| ------------------------------------------- | ------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `transports.local_socket.enabled`           | `true`                               | Serve the local socket (a named pipe on Windows).                                                                                                                                                                                                                                                                                                                                                    |
| `transports.websocket_direct.enabled`       | `false`                              | Serve the local WebSocket.                                                                                                                                                                                                                                                                                                                                                                           |
| `transports.websocket_direct.host`          | `127.0.0.1`                          | Address to listen on.                                                                                                                                                                                                                                                                                                                                                                                |
| `transports.websocket_direct.port`          | `18125`                              | Port to listen on.                                                                                                                                                                                                                                                                                                                                                                                   |
| `transports.websocket_direct.advertise_url` | none                                 | The `ws://` or `wss://` address other programs should use to reach this engine, when that differs from the listen address (see below).                                                                                                                                                                                                                                                               |
| `transports.http_direct.enabled`            | `false`                              | Serve the local HTTP endpoint.                                                                                                                                                                                                                                                                                                                                                                       |
| `transports.http_direct.host`               | `127.0.0.1`                          | Address to listen on.                                                                                                                                                                                                                                                                                                                                                                                |
| `transports.http_direct.port`               | `18126`                              | Port to listen on.                                                                                                                                                                                                                                                                                                                                                                                   |
| `transports.websocket_api.enabled`          | `true` with an API key, else `false` | Connect to Griptape Cloud so a remote editor can reach this engine. Needs `GT_CLOUD_API_KEY`.                                                                                                                                                                                                                                                                                                        |
| `transport_allowed_origins`                 | `[]`                                 | Web pages allowed to call `websocket_direct` or `http_direct` from a browser, in addition to the Griptape Nodes editors. The engine's [MCP server](mcp/external_clients.md) refuses browser pages from origins not on this list too, but sends no CORS headers, so no page can call it. A top-level setting, not nested under `transports`. See [Calling from a web page](#calling-from-a-web-page). |

`advertise_url` matters when the engine listens on one address but is reached at another, such as when it runs in a container, behind port mapping, or listens on `0.0.0.0`. For example, `"advertise_url": "ws://render-node-12.local:18125"`.

!!! warning "Keep the default host unless you need it"

    The default host, `127.0.0.1`, only accepts connections from the same machine. Setting `host` to `0.0.0.0` or a network address lets any machine that can reach that port send requests to your engine. Only do this on a network you trust.

    Even on `127.0.0.1`, any program running on your machine can get the engine access token and connect to the local transports. Turn on only the ones you use.

### When a setting is wrong

The engine checks each transport's settings at startup. A transport with a bad value, such as a port out of range, is **turned off** and the engine logs a warning naming the transport and the problem. A `transport_allowed_origins` entry that isn't an origin is dropped with an error in the log, and the transports stay on. The other transports still start. A misspelled setting name, or a transport name the engine doesn't know, is ignored with a warning.

`websocket_api` stays off if you enable it without a Griptape Cloud API key, again with a warning.

The engine needs at least one transport that can send results: `local_socket`, `websocket_direct`, or `websocket_api`. `http_direct` on its own is not enough.

## Sending requests

Every transport carries the same requests: the ones the editor sends to create nodes, set parameter values, run flows, and so on. A request is a JSON message like this:

```json
{
    "type": "EventRequest",
    "payload": {
        "event_type": "EventRequest",
        "request_type": "ListFlowsInCurrentContextRequest",
        "request_id": "my-request-1",
        "response_topic": "my-app/response",
        "request": {}
    }
}
```

- `request_type` names the request, and `request` holds its fields. For example, `StartFlowRequest` with `{}` runs the flow that's currently open, and `ListFlowsInCurrentContextRequest` lists the flows you can name instead.
- `request_id` is any string you choose. The result carries it back so you can match the two.
- `response_topic` is where the result is sent. Choose a name for your program and listen on it (see the next section).
- `open_workflow_id` is optional. It names the open workflow the request runs in, such as the workflow in your tab. If no open workflow has that id, the request fails with `WorkflowNotOpenResultFailure` and does nothing. Requests about the engine rather than a workflow ignore `open_workflow_id`: `EngineHeartbeatRequest`, the workflow and library lists, `ClearAllObjectStateRequest`, and the requests that open a workflow by name, id or file: `OpenWorkflowRequest`, `SetWorkflowContextRequest`, `RunWorkflowFromRegistryRequest` and `RunWorkflowFromScratchRequest`. `EnsureWorkflowAndFlowRequest` acts on the workflow `open_workflow_id` names, and opens a new one when it is left out. A request that acts on a workflow and leaves it out fails with `WorkflowNotNamedResultFailure`, even when exactly one workflow is open. Name it with `open_workflow_id`. A request that also works without a workflow, such as resolving a path or listing a folder, acts on no workflow when it is left out, so `{workflow_dir}` and `{workflow_name}` don't resolve. A request another engine sends with no `open_workflow_id` acts on no workflow. [Open workflows](#open-workflows) describes how to open and close them. From Python, pass `open_workflow_id` to `RequestClient.request` or `RequestClient.request_batch`.

[Retained Mode Scripting](../development/retained_mode.md) describes the same operations from Python inside the editor.

### Getting results back

Results are delivered on the `response_topic` you named, to every connection that has subscribed to it. On `websocket_direct` and `local_socket`, subscribe by sending:

```json
{"type": "subscribe", "topic": "my-app/response", "payload": {}}
```

Results then arrive as messages whose `type` is `success_result` or `failure_result`, with your `request_id` inside `payload`. A result's `open_workflow_id` names the open workflow the request ran in. That is the one you named, or, when you left it out, a run's own workflow for a request the run sent. It is `null` for a request about the engine rather than one workflow, even if you named one. That includes `EngineHeartbeatRequest` and the requests that open, close, move or delete a workflow, such as `OpenWorkflowRequest`, `CloseWorkflowRequest` and `ClearAllObjectStateRequest`: the events below say which workflow they opened or closed, and an open's result carries the workflow in `open_workflow`. A request that fails before it runs, with `WorkflowNotOpenResultFailure` or `WorkflowNotNamedResultFailure`, names the id you sent, or `null` if you sent none, so you can tell which of your workflows the failure is about.

While a flow runs, the engine also sends execution events: which node is running, parameter values as they change, and the run's end. Each names its workflow in `open_workflow_id`, or `null` when it belongs to none; publishing progress names the workflow being published.

Log lines arrive as `LogHandlerEvent` app events. A line a node logged while running names the node in `node_name` and its workflow in the app event's `open_workflow_id`. The engine's other log lines name no workflow.

The engine tells every connection on the session when any client opens or closes a workflow:

- `WorkflowOpenedEvent` carries it in `open_workflow`, as `ListOpenWorkflowsRequest` lists it. A loaded workflow is announced once built; until then only `ListOpenWorkflowsRequest` and the heartbeat list it, and a failed build closes it without a `WorkflowClosedEvent`.
- `WorkflowClosedEvent` names it in `workflow_id`, one for each workflow closed, even by a library reload or a project switch. It comes before the opened event when a request closes one workflow to open another. Saving sends neither.

It also tells them when an open workflow's `state` changes: `WorkflowStateChangedEvent` names the workflow in `workflow_id` and carries its new `state`, whichever client edited, saved or ran it.

When anything else `ListOpenWorkflowsRequest` lists for an open workflow changes, such as its name, file, description, thumbnail or template flag, `WorkflowDetailsChangedEvent` carries the workflow as it is now in `open_workflow`, whichever request changed it.

### Open workflows

A client with a tab for each workflow uses three requests and the events above:

- `ListOpenWorkflowsRequest` returns `engine_run_id` and the open workflows in `open_workflows`, each with its `workflow_id`, `name`, `display_name`, `workflow_file_path`, `is_saved`, `has_active_flow`, `description`, `image`, `is_template` and `state`. Show `display_name`, which isn't unique, and address the workflow by `workflow_id`. Send it on connect to find your tab's workflow. `workflow_file_path` is `null`, and `is_saved` false, exactly while the workflow is unsaved. `image` names the thumbnail as the workflow's metadata does: a file under the `save_workflow_thumbnail` situation, or a URL.
- `state` says what the workflow is doing:
    - `has_unsaved_changes` is true once a request changes the workflow, and false again once a save writes its own file or a rename moves it. A Save As that leaves the workflow on its original file keeps it true. A workflow opens with it false.
    - `run_state` is `running` while a run of the workflow is in progress, including one paused at a breakpoint, and `idle` otherwise.
    - `queued_run_count` is how many runs wait for the run in progress to end.
    - `last_run_error` says why the latest run failed. It is `null` when that run succeeded or was cancelled, and clears when the next run starts.
    - `undo_label` and `redo_label` name what `UndoRequest` and `RedoRequest` would take back or put back, such as "Set Parameter Value". Each is `null` when there is nothing to undo or redo. See [Undo and redo](#undo-and-redo).
- `OpenWorkflowRequest` opens a workflow by `workflow_id` or `workflow_name`, or a new unsaved one when you name neither. `create_flow` gives a new workflow the top-level flow it needs to be saved, and `working_directory` sets where it writes until then. An open workflow comes back with `already_open` set, once built if another request is still opening it. The request opens it beside the open ones and never closes one. It fails with:
    - `WorkflowNotFoundResultFailure` for an unknown id or name, which an unsaved workflow becomes once closed or after a restart.
    - `OpenWorkflowResultFailure` when its file fails to build.
    - `InvalidWorkingDirectoryResultFailure` when `working_directory` names a file.
- `CloseWorkflowRequest` closes the workflow its `workflow_id` names, or comes back with `already_closed` set if it isn't open. To show another workflow in a tab, close the open one, then open the next.

Opening a Griptape-provided workflow, by any request, opens a new unsaved copy with its own `workflow_id`. The copy's first save is named after the library's file.

Workflow ids last until the engine restarts, which changes the `engine_run_id` that `ListOpenWorkflowsRequest`, `AppGetSessionRequest`, `SessionHeartbeatRequest` and `AppInitializationComplete` report; drop your ids when it changes. `AppInitializationComplete` goes out once, when the engine finishes starting, so only a client that stays connected through the restart, such as one on a relay, receives it. A client whose own connection dropped sends one of the requests after it reconnects. Each worker engine sends its own `AppInitializationComplete`, with `is_worker` set; skip those.

To follow the engine while connected to a session, send `AppGetSessionRequest` when you connect. It reports the `session_id`, `engine_version`, `engine_os`, `engine_run_id` and `is_initializing`, which stays true while the engine loads libraries and workflows, at startup or on a library reload. Then send `SessionHeartbeatRequest` on an interval. It reports the `session_id`, `engine_run_id` and `is_initializing`, and fails when the engine holds no session. When `engine_run_id` changes, send `AppGetSessionRequest` again, since a restarted engine may run another version. When `session_id` names another session, the engine no longer holds yours.

Older requests open and close workflows too:

- `SetWorkflowContextRequest` and `RunWorkflowFromRegistryRequest` open their workflow beside the open ones. Without a clean slate, `RunWorkflowFromRegistryRequest` fails while its workflow is open.
- `RunWorkflowFromScratchRequest`, and `RunWorkflowFromRegistryRequest` with a clean slate, start their workflow over: they close it first if it's open. For a Griptape-provided workflow they close the copy the last clean slate run of it opened, never a copy a tab opened. Other open workflows stay open.
- `ClearAllObjectStateRequest` closes every open workflow.
- `RunWorkflowWithCurrentStateRequest` builds into the workflow `open_workflow_id` names, and opens the file as a new workflow when it is left out.

`RenameWorkflowRequest`, `MoveWorkflowRequest`, `DeleteWorkflowRequest`, `BranchWorkflowRequest`, `MergeWorkflowBranchRequest`, `ResetWorkflowBranchRequest`, `CompareWorkflowsRequest`, `GetWorkflowMetadataRequest`, `SetWorkflowMetadataRequest` and `GetWorkflowInfoRequest` act on the saved workflow they name, not the one `open_workflow_id` names, so a tab can rename or delete a workflow that isn't open. Name it by its `workflow_id`, which stays the same through a rename or a move, or by its `workflow_name`, which changes with them. A request that gives both fails unless they name the same workflow. `CompareWorkflowsRequest` names the second workflow by `compare_workflow_id` or `compare_workflow_name` the same way. `ImportWorkflowAsReferencedSubFlowRequest`, `SaveSubflowToWorkflowRequest`, `GetWorkflowShapeRequest`, `GetWorkflowRunCommandRequest` and `GetPublishOptionsRequest` name a saved or imported workflow while acting on your open one, and take a `workflow_id` the same way. `PublishWorkflowRequest` publishes the workflow `open_workflow_id` names, so a `workflow_id` it gives must be that one. A `workflow_id` inside a request or result names the workflow that request or result is about, which may not be open, such as the copy a Save As creates. Renaming an open workflow saves it to the new file. Renaming one that isn't open moves its file. Either way, a rename never replaces another workflow's file. Results of `EnsureWorkflowAndFlowRequest` and of requests that open, load or save a workflow carry `open_workflow`, the workflow open afterwards, in the form `ListOpenWorkflowsRequest` lists it. After a save, compare its `workflow_id` to the result's own: when they match, the open workflow is the saved file, and when they differ, the save wrote a copy and the original stays open. A Save As or a versioned save with `continue_in_copy` set keeps the open workflow, its `workflow_id` and everything in it, on the new file instead, and registers the original file as a separate workflow with a new id. The result's `open_workflow` then reports the new name and file. A save never writes over the file of another open workflow.

If your organization uses license keys, the engine checks each request against your license. A request your license doesn't permit is refused rather than run.

### Undo and redo

A request becomes undoable when it carries an `undo_group`, any string you choose. Requests that share a group undo as one step, so start a new group for each thing the user does, such as one drag of several nodes. `undo_label` names the step, such as "Move 3 nodes". Without one, the step is named after its first request.

`UndoRequest` takes back the last step in the workflow `open_workflow_id` names, and `RedoRequest` puts it back. Starting a new step drops what could be redone, and so does any other request that changes the workflow, since a redo would rebuild it without that change. A run doesn't, and neither does a request that leaves the workflow as it was. Both fail while the workflow is running or while a request of the step is still running. A request that starts a new step waits until the requests of the step before it finish, so two clients editing at once, such as the editor and an agent, never split each other's steps. A request that never changes the workflow, such as one that only reads it, is part of no step: it neither ends a step nor waits for one.

An undo changes only the nodes the step changed, and brings each back the way a save made before the step would reopen it:

- Nodes the step didn't change are left as they are, with their latest results and anything they hold in memory, such as a loaded model. A node whose position, size or lock the step changed is changed back in place. Any other node the step changed is rebuilt and marked to run again, with every node downstream of it. A group is rebuilt with its members.
- A change made by a request without an `undo_group`, or by a run, is taken back along with the step before it. Running, stepping through, cancelling and resetting a run are never steps.
- Workflow variables are left as they are.
- Each workflow keeps its last 100 steps. Closing it, or restarting the engine, clears them.

An undo changes the workflow without sending the results of the requests that change it. When an `UndoResultSuccess` or `RedoResultSuccess` arrives for a workflow you show, whichever client sent it, read the workflow again. Do the same for an `UndoResultFailure` or `RedoResultFailure` with `workflow_rebuilt` set: the undo could not finish, so the engine rebuilt the workflow as it was before, and its nodes lost their results. Nodes keep their names and parameters keep their element ids, so you can keep what reads the same as before. A change you send only to keep the engine in step with what you show, such as a size you measured, belongs in no `undo_group`. Send it only when it differs from what the engine holds, as one that changes the workflow drops what could be redone.

### Following a workflow

A connection gets only the topics it subscribes to:

| Topic                                                | Carries                                                                                            |
| ---------------------------------------------------- | -------------------------------------------------------------------------------------------------- |
| The `response_topic` you named                       | The results of your own requests                                                                   |
| `sessions/<session_id>/clients/<client_id>/response` | Results for a client that uses it as its `response_topic`, as `gtn request` and `RequestClient` do |
| `sessions/<session_id>/response`                     | Engine events such as `WorkflowOpenedEvent`, execution events, and results a worker engine sends   |

`AppGetSessionRequest` reports the `session_id`, and `EngineHeartbeatRequest` reports the `engine_id`. Without a session, the session topic starts with `engines/<engine_id>/` instead, and a client that knows no session uses `clients/<client_id>/response`.

The session topic carries every open workflow's execution events. To show one workflow, keep the messages whose `open_workflow_id` names it or is `null`, and skip the rest. To see the results of other clients' requests too, name the session topic as your `response_topic` and filter results the same way.

## Examples

### Send a request from the terminal

`local_socket` is easiest to use through the `gtn request` command. For your own scripts and apps, `websocket_direct` is simpler to connect to.

The `gtn request` command sends one request over `local_socket` to the engine running on your machine and prints the result. It finds the engine and handles subscribing for you, so there is nothing to configure:

```bash
gtn request '{"request_type": "ListFlowsInCurrentContextRequest"}'
```

Put the request's fields beside `request_type`. This is the simplest way to try a request before building it into a script, and it works well from shell scripts and local agents.

### Kick off a workflow from a pipeline script

A render-farm post-job script, a publish hook, or a webhook usually only needs to say "go". With `http_direct` turned on, that is one `curl` call (see [Credentials](#credentials) for `<token>`):

```bash
curl -X POST http://127.0.0.1:18126/events \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer <token>" \
  -d '{
        "type": "EventRequest",
        "payload": {
          "event_type": "EventRequest",
          "request_type": "StartFlowRequest",
          "request_id": "farm-job-1042",
          "response_topic": "farm/response",
          "request": {}
        }
      }'
```

The engine answers `202` as soon as it has the request:

```json
{"denials": []}
```

This runs the flow that's currently open in the engine. To run a different loaded flow, add its name to `request`, as in `{"flow_name": "..."}`, using a name from `ListFlowsInCurrentContextRequest`.

`202` means *accepted*, not *finished*. If the flow can't start, the failure goes to `farm/response`, so if the script needs the outcome, have another program subscribed to `farm/response` over `websocket_direct` or `local_socket`.

### Connect a DCC panel or custom frontend

A panel inside Nuke, Maya, Houdini, or your own app can hold a `websocket_direct` connection open, send requests, and receive results and progress as they happen. A minimal Python client, using the `websockets` package, with the credential from [Credentials](#credentials) on the upgrade. `additional_headers` needs `websockets` 14 or later; an older release, still common in Python embedded in a DCC, uses `extra_headers` instead:

```python
import asyncio
import json

import websockets


async def main():
    async with websockets.connect(
        "ws://127.0.0.1:18125",
        additional_headers={"Authorization": "Bearer <token>"},
    ) as ws:
        await ws.send(json.dumps({"type": "subscribe", "topic": "my-panel/response", "payload": {}}))
        await ws.send(
            json.dumps(
                {
                    "type": "EventRequest",
                    "payload": {
                        "event_type": "EventRequest",
                        "request_type": "ListFlowsInCurrentContextRequest",
                        "request_id": "panel-1",
                        "response_topic": "my-panel/response",
                        "request": {},
                    },
                }
            )
        )
        async for raw in ws:
            message = json.loads(raw)
            if message.get("payload", {}).get("request_id") == "panel-1":
                print(message)
                break


asyncio.run(main())
```

Turn on `websocket_direct` first. The [local editor](local_editor.md) and Griptape Nodes Desktop use this transport. Desktop sets `host` and `port` from its **Direct Engine WebSocket URL** setting (see [App Settings](desktop/app_settings.md)) each time it starts the engine, and those values override your config files. To choose them yourself, for example to listen on `0.0.0.0`, run the engine with `gtn` instead.

### Calling from a web page

A browser page, such as a small studio dashboard with a "Run" button, can POST to `http_direct`. Browsers only allow this from origins the engine trusts. The Griptape Nodes editors are always trusted; add your own page's origin to `transport_allowed_origins`:

```json
{
    "transports": {
        "http_direct": {"enabled": true}
    },
    "transport_allowed_origins": ["http://localhost:3000", "https://dashboard.example.com"]
}
```

An origin is the scheme, host, and port only (`https://dashboard.example.com`, not `https://dashboard.example.com/admin/`). `*` is not allowed, since it would let any web page you visit send requests to your engine. An entry that isn't a plain origin, including `*` or one with a path, is left out with an error in the log, so it allows nothing. The rest of the list still applies.

From the page, with a credential from [Credentials](#credentials):

```javascript
await fetch("http://127.0.0.1:18126/events", {
  method: "POST",
  headers: {"Content-Type": "application/json", "Authorization": "Bearer <token>"},
  body: JSON.stringify({
    type: "EventRequest",
    payload: {
      event_type: "EventRequest",
      request_type: "StartFlowRequest",
      request_id: "dashboard-1",
      response_topic: "dashboard/response",
      request: {},
    },
  }),
});
```

The engine refuses a page from any other origin with `403`. The browser reports this to the page as a network error; the browser's developer tools show the `403` and the setting that would allow the page. Scripts and programs outside a browser, such as `curl`, aren't affected by `transport_allowed_origins`, but still need the credential described in [Credentials](#credentials).

### Reach an engine on another machine

To drive an engine on a workstation or server from an editor somewhere else, use `websocket_api`. Both connect out to Griptape Cloud, which relays between them, so no ports need to be opened. It turns on automatically when the engine has a Griptape Cloud API key. See [Architecture](../architecture.md#editor-and-engine-on-different-machines).

## `http_direct` reference

`http_direct` accepts `POST /` or `POST /events` with `Content-Type: application/json`. The body must be the full request message shown in [Sending requests](#sending-requests), not the shorter form `gtn request` takes. A body in another shape still gets `202`, but nothing runs and the engine logs an error.

| Response | Meaning                                                                                                                                                                                                                                          |
| -------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `202`    | Accepted. The body lists any requests your license refused, as `{"denials": [...]}`.                                                                                                                                                             |
| `400`    | The body isn't valid JSON, isn't a JSON object, or is a `subscribe` message, which only the two-way transports accept.                                                                                                                           |
| `401`    | Missing or invalid credential. See [Credentials](#credentials). The response carries `WWW-Authenticate: Bearer`.                                                                                                                                 |
| `403`    | Refused. The page's origin isn't in `transport_allowed_origins`; the connect grant has expired, is for another engine or organization, or can't be checked yet; your license refused the connection; or it refused every request in the message. |
| `404`    | The path isn't `/` or `/events`.                                                                                                                                                                                                                 |
| `405`    | The method isn't `POST`.                                                                                                                                                                                                                         |
| `408`    | The body took more than 30 seconds to arrive.                                                                                                                                                                                                    |
| `413`    | The body is larger than 64 MiB.                                                                                                                                                                                                                  |
| `415`    | `Content-Type` isn't `application/json`.                                                                                                                                                                                                         |
| `503`    | The engine couldn't take the request right now. Try again.                                                                                                                                                                                       |

## Related pages

- [Engine Configuration](configuration.md) covers config files and environment overrides.
- [Architecture](../architecture.md) shows how the editor, engine, and Griptape Cloud connect.
- [MCP](mcp/index.md) covers the engine connecting out to MCP servers, the other direction.
