# Nuke host API integration reference

Wire-level reference for the host side of the protocol: a Nuke NDK plugin, a Python panel,
or any process driving a Griptape Nodes engine. Assumes this library is installed in the
engine. The JSON below is illustrative, not a captured transcript; field names and shapes
are authoritative, values are examples.

Design rationale lives in `nuke_host_api/README.md`. This document covers only what a host
sends, receives, and must handle.

## Contents

- [Bound surface](#bound-surface)
- [Connecting](#connecting)
- [Frame formats](#frame-formats)
- [Read loop](#read-loop)
- [Verbs](#verbs)
- [Notifications](#notifications)
- [Value descriptors](#value-descriptors)
- [Errors](#errors)
- [Transport limits](#transport-limits)
- [Version compatibility](#version-compatibility)

## Bound surface

Defined in `nuke_host_api/protocol.py`. Version 1's surface is recorded in
`tests/unit/fixtures/host_api_contract_v1.json`, and a test fails if it stops being a subset of the
current surface.

| Category | Members |
|---|---|
| Verbs | `NukeConnectRequest`, `NukeDisconnectRequest`, `NukePingRequest`, `NukeListWorkflowsRequest`, `NukeDescribeWorkflowRequest`, `NukeLoadWorkflowRequest`, `NukeExecuteWorkflowRequest`, `NukeGetExecutionStateRequest`, `NukeGetParameterValuesRequest`, `NukeSetParameterValuesRequest`, `NukeCancelExecutionRequest`, `NukeListProjectsRequest`, `NukeGetCurrentProjectRequest`, `NukeSetCurrentProjectRequest`, `NukeDescribeProjectRequest` |
| Notifications | `NukeNodeStateEvent`, `NukeParameterValueEvent`, `NukeExecutionStateEvent`, `NukeExecutionNodesEvent`, `NukeHostDisconnectEvent` |
| Value types | `GTImage`, `GTMovie`, `GTFile`, `GTText`, `GTInt`, `GTFloat`, `GTBool`, `GTUnknown` |
| Parameter sections | `inputs`, `outputs` |
| Node states | `unresolved`, `running`, `resolved`, `failed` |
| Execution states | `succeeded`, `failed`, `cancelled` |
| Disconnect causes | `claim_taken` |

Binding rules:

| Rule | Reason |
|---|---|
| Bind to nothing outside the table above | Engine request and event types travel the same connection and change every release |
| Ignore unknown fields | Fields are added without a version bump; a strict parser breaks on a routine engine upgrade |
| Ignore unknown enum values, never treat as fatal | A node or execution state may gain a member within a version, and a plugin binary outlives the version bump a new value type costs |
| Never branch on `engine_version` or `engine_type` | Both are diagnostic only |

### Which verbs need a loaded workflow

`NukeListWorkflowsRequest` and `NukeDescribeWorkflowRequest` read the engine's registry and
answer for any registered workflow, loaded or not. The execution and parameter-value verbs
answer for a graph the host has loaded and need `NukeLoadWorkflowRequest` first. The project
verbs read and change engine-wide project state and need no loaded workflow:

| Verb | Needs a loaded workflow | Takes a `workflow_id` |
|---|---|---|
| `NukeConnectRequest` | no | no |
| `NukeDisconnectRequest` | no | no |
| `NukePingRequest` | no | no |
| `NukeListWorkflowsRequest` | no | no |
| `NukeDescribeWorkflowRequest` | no | yes, required |
| `NukeListProjectsRequest` | no | no |
| `NukeGetCurrentProjectRequest` | no | no |
| `NukeSetCurrentProjectRequest` | no | no |
| `NukeDescribeProjectRequest` | no | no |
| `NukeLoadWorkflowRequest` | no, it is what loads one | yes, or a `file_path` |
| `NukeExecuteWorkflowRequest` | yes | optional; selects among several loaded, required if more than one is loaded |
| `NukeGetParameterValuesRequest` | yes | optional; same rule as execute |
| `NukeSetParameterValuesRequest` | yes | optional; same rule as execute |
| `NukeGetExecutionStateRequest` | yes | optional; same rule as execute |
| `NukeCancelExecutionRequest` | yes | optional; same rule as execute |

A parameter's live value exists on a loaded node, so no read verb can select one by
`workflow_id`: for an unloaded workflow there is nothing to read. Loading is the only way to
make one readable.

**How many workflows a host has loaded depends on the version it negotiated.** Under version 1 a
load replaces what the host loaded, so it holds at most one, and a verb that omits `workflow_id`
acts on it. Under version 2 (`MULTI_WORKFLOW_PROTOCOL_VERSION`) a load adds to what the host
loaded, replacing only an earlier load of the same name, so it can hold several. A verb that omits
`workflow_id` still means the one loaded workflow when there is one; with several it is refused,
because there is no one to mean. See [Version compatibility](#version-compatibility).

## Connecting

This section and [Transport limits](#transport-limits) are read from the app layer's own
`websocket_direct` implementation (the `griptape-nodes` app package, v0.97.0 and later; the
transport is served by the app's Rust IPC manager, not by `griptape-nodes-engine`). The live
smoke suite (`make test/integration/host-api`) drives `local_socket` instead, and only the
config below is exercised by hand. Treat accepted paths, handshake behaviour, control frames,
and queueing as documented app behaviour rather than as behaviour this library pins.

A host connects over `websocket_direct`, a WebSocket server the engine binds on loopback.
There are two other transports and neither is the one to build a plugin on:
`websocket_api` is the outbound link to the hosted service and accepts no local
connections, and `local_socket` (Unix socket, named pipe on Windows) drops a slow reader
permanently and serializes its writes under one lock. It routes by topic the same way
`websocket_direct` does, so the subscribe-then-connect order in step 3 holds on either.

### 1. Enable the transport, once per machine

`websocket_direct` ships disabled. Add it to the engine config at
`$XDG_CONFIG_HOME/griptape_nodes/griptape_nodes_config.json` (`~/.config` on macOS and
Linux unless overridden), then restart the engine:

```json
{
  "transports": {
    "websocket_direct": { "enabled": true, "host": "127.0.0.1", "port": 18125 }
  }
}
```

Transports are keyed by name, and one the config omits keeps its default, so naming
`websocket_direct` alone leaves `websocket_api` and `local_socket` as they were.
`websocket_api` defaults to enabled whenever a cloud credential is present, and an
`enabled: true` it cannot authenticate is refused rather than honoured.

`host` and `port` are the defaults, spelled out because a second engine on one machine
needs a second port: the engine refuses to start when the port is already bound. Keep
`host` on loopback. There is no TLS, so a routable bind address sends the
[access token](#2-open-the-connection) and everything after it over the network in the clear.

A field name the transport does not define is dropped and logged on its own, and a known
field with an unusable value disables that transport instead of falling back to its default.
Either way the engine starts and the port is simply not there, so check the engine log rather
than reading a failed connection as a host bug.

Do **not** try to read this config over the wire. A host has no connection yet, so
`GetConfigValueRequest` cannot answer where to connect.

### 2. Open the connection

```
ws://127.0.0.1:18125/
Authorization: Bearer <engine access token>
```

The server accepts `/` and `/ws/engines/events`, with or without a query string, and
rejects any other path with a 404 during the handshake. A completed handshake that carried
the token is the liveness check: connection refused means no engine is listening on that port
with the driver enabled.

**Send the engine access token on the upgrade.** `griptape-nodes` 0.111.0 and later refuses a
connection without it. The artist copies the token from the editor's **Settings > MCP Servers >
Connect Other Apps**. A studio can instead set `GTN_ENGINE_ACCESS_TOKEN` in the engine's
environment and give the host the same value. Anything holding the token can drive the engine,
so store it as a secret and keep it out of Nuke scripts and logs.

| Refusal | Meaning | What the host does |
|---|---|---|
| `401` on the upgrade | The token is wrong, or was regenerated | Ask the artist for the current token. Do not retry with the same one |
| `403` on the upgrade, body starts `Origin not allowed` | The upgrade carried an `Origin` the engine does not trust, which some WebSocket libraries add by default | Send no `Origin` header |
| `403` on the upgrade, any other body | The engine could not read its own token to check this one | Retry after a delay |
| Upgrade succeeds, then close code `4401` | No `Authorization` header was sent | Send the token |

A WebSocket library that cannot set upgrade headers sends the token as its first frame instead,
within 5 seconds, and waits for `{ "type": "authenticated" }` before sending anything else:

```json
{ "type": "authenticate", "payload": { "credential": "<engine access token>" } }
```

This path also closes with `4401` when the token is wrong, and with `1013` when the engine cannot
check it yet, which is worth retrying.

`griptape-nodes` before 0.111.0 has no token check and can refuse an upgrade that carries one with
`403`, where retrying does not help. Make the token an optional setting, and send the header only
when it is set.

**Take the URL as configuration, do not discover it.** Host and port belong in a host-side
setting (a plugin preference, a knob, an environment variable the host defines) defaulted
to `ws://127.0.0.1:18125/`. The engine does write files that look like a registry,
`engines.json` and `sessions.json` under `$XDG_DATA_HOME/griptape_nodes`, and they are
app-layer internals: their path, shape, and existence carry no compatibility promise from
this protocol, so a host that parses them binds to the one surface here that is explicitly
unversioned. The result envelope carries `engine_id` and `session_id` too, but the same
rule applies: envelope shape belongs to the wire protocol shared by the engine and every
client, not to this library, so it makes no promise either. `NukeConnectResultSuccess`
carries the engine and library versions, plus `engine_id`, `engine_name`, and `session_id`
(the engine's active session, shared engine state rather than a per-connection identity),
so what a plugin binds to comes from the one place this protocol actually versions.

### 3. Subscribe, then connect

Outbound frames are topic-routed: a connection receives a frame only if it subscribed to
that frame's topic. Two topics matter.

| Topic | Where it comes from | Carries |
|---|---|---|
| The host's reply topic | The host invents it, e.g. `nuke/reply`, and sets `response_topic` to it on every request | Results for the requests this host sent |
| `event_topic` | `NukeConnectResultSuccess.event_topic` | Every notification |

Subscribe with a text frame:

```json
{ "type": "subscribe", "topic": "nuke/reply" }
```

Order matters, because nothing is replayed:

1. Subscribe to the host's reply topic.
2. Send `NukeConnectRequest` with `response_topic` set to that topic.
3. Read the reply, then subscribe to the `event_topic` it names.

`{ "type": "unsubscribe", "topic": ... }` reverses either one. Subscriptions live on the
connection, not on the engine, so a reconnect starts again at step 1.

A request sent with no `response_topic` is not addressed to this host: its reply is
published to the engine's default response topic, the same one `event_topic` names and the
editor reads.

### 4. Filter what arrives

Topic routing narrows the stream; it does not make the stream yours.

- `event_topic` is the engine's default response topic. Every library's app events,
  execution progress, and engine chatter land there too.
- The engine subscribes every direct connection to a session's request topic when a session
  starts, so frames can arrive on a topic this host never asked for.

So the discard rule stands: drop any frame whose `request_id` is not one this host sent and
whose `payload_type` does not begin with `Nuke`.

### 5. Deciding whether this is the engine to drive

| Question | Where the answer is |
|---|---|
| Which engines exist | Configured URLs ([step 2](#2-open-the-connection)); a completed handshake that carried the token checks liveness |
| Which engine is this, and is it busy | `NukeConnectResultSuccess` for id, name, version, and session, then `NukeGetExecutionStateRequest` for what is running |
| Is a Nuke session already driving it | The claim holder named in a connect success or refusal. A refusal also reports `running` and `workflow_id`. Before connecting, the `clients` list in engine discovery is a hint only: an empty list does not mean the engine is unclaimed |

The engine's `EngineHeartbeatRequest` returns engine identity, session id, and active workflow
in one round trip without requiring this library. It is outside the [bound surface](#bound-surface)
and follows the engine's release cadence. Its `clients` list carries the claim holder as
`{"client_id": <trimmed client_name>, "client_type": "nuke", "connected_at": <ISO time>}`.
The list and the claim drift: a crashed host stays listed until a disconnect, a `force`
takeover, or the session ending removes it, and a host on an engine with no session, or whose
session the editor has since replaced, holds the claim without being listed. Treat the list as
a hint and the connect reply or refusal as the answer.

## Frame formats

One JSON object per WebSocket text message. No newline framing, no length prefix: the
message boundary is the frame boundary. A binary frame carrying UTF-8 JSON is also
accepted.

Frames are discriminated by the top-level `type` field, absent on outbound requests.

| `type` | Direction | Discriminator for dispatch |
|---|---|---|
| absent | host to engine | `payload.request_type` |
| `subscribe`, `unsubscribe`, `ping` | host to engine | control frames, no `payload` |
| `success_result`, `failure_result` | engine to host | `payload.request_id`, then `payload.result_type` |
| `app_event` | engine to host | `payload.payload_type` |
| `pong` | engine to host | answer to `ping`, echoes `id` |

Transport heartbeat: send `{ "type": "ping", "id": "..." }` and the transport answers
`{ "type": "pong", "id": "..." }`. A pong proves the connection is up, not the engine. To
check the engine, send [`NukePingRequest`](#nukepingrequest).

### Requests

`request_id` is host-generated and echoed back; any value unique per in-flight request
works. `response_topic` names the topic the reply is published on, and the engine puts it
on the reply envelope. It is load-bearing: subscribe to that topic first, or the reply goes
somewhere this host is not listening.

```json
{
  "payload": {
    "event_type": "EventRequest",
    "request_type": "NukeConnectRequest",
    "request": {
      "client_protocol_versions": [1],
      "client_name": "Nuke 16.0v7 shot_040 dan"
    },
    "request_id": "9f2c...",
    "response_topic": "nuke/reply"
  }
}
```

### Batching many requests in one frame

`EventRequestBatch` is the engine's wire-only envelope for sending several requests in one
WebSocket message instead of one message each. It fans out into individual `EventRequest`
frames on ingest, so nothing here needs a batch-aware verb: each inner request still carries
its own `request_id` and `response_topic`, and results come back as ordinary
`success_result`/`failure_result` frames correlated by `request_id`, exactly as if each had
been sent separately. There is no batched reply to wait for.

```json
{
  "payload": {
    "event_type": "EventRequestBatch",
    "requests": [
      {
        "event_type": "EventRequest",
        "request_type": "NukeGetParameterValuesRequest",
        "request": { "sections": ["inputs"] },
        "request_id": "batch-1a",
        "response_topic": "nuke/reply"
      },
      {
        "event_type": "EventRequest",
        "request_type": "NukeGetExecutionStateRequest",
        "request": {},
        "request_id": "batch-1b",
        "response_topic": "nuke/reply"
      }
    ]
  }
}
```

`EventRequestBatch` belongs to the engine's own wire envelope
(`retained_mode/events/base_events.py`), not to this protocol: it appears in neither the `Verb`
list nor the Bound surface table, so its shape can change without a `PROTOCOL_VERSION` bump.
The shape above comes from the envelope's `dict()`/`from_dict()` contract and has not been exercised through `websocket_direct`. A host must tolerate engine-level envelope changes. Batching can answer several verbs in one network round trip, such as reading parameter values and execution state on one poll tick.

### Results

Outcome in `payload.result`, concrete type in `payload.result_type`, original request
echoed in `payload.request`.

```json
{
  "type": "success_result",
  "topic": "nuke/reply",
  "payload": {
    "engine_id": "a69c283e-...",
    "session_id": "50c24f47-...",
    "request": { "...echoed..." },
    "request_id": "9f2c...",
    "result_type": "NukeConnectResultSuccess",
    "result": { "...payload..." }
  }
}
```

### App events

Unsolicited. Other libraries and the engine broadcast on the same topic, so filter for
`payload_type` values beginning with `Nuke`.

```json
{
  "type": "app_event",
  "topic": "sessions/50c24f47.../response",
  "payload": {
    "payload_type": "NukeNodeStateEvent",
    "event_type": "AppEvent",
    "payload": {
      "node_name": "Start Flow",
      "state": "unresolved",
      "detail": ""
    }
  }
}
```

## Read loop

Results and notifications arrive interleaved on one connection. A client that reads until
it finds its reply and discards everything else drops every notification.

Required loop:

1. Read a frame.
2. If it is a notification, dispatch it and keep reading.
3. If it carries the awaited `request_id`, it is the reply.
4. Otherwise discard it.

Implement this as a pump that owns the connection, not as a request-response helper that
returns after one read.

## Verbs

### NukeConnectRequest

Subscribe to a reply topic first, then connect. Required before expecting notifications; the
other verbs answer without it.

| Request field | Type | Default | Notes |
|---|---|---|---|
| `client_protocol_versions` | `list[int]` | `[]` | Every version the host can speak. Empty means "assume current" |
| `client_name` | `str` | `""` | Required, nonblank claim key. Trimmed before use; choose a per-session name. It is published verbatim as `client_id` in engine discovery, visible to the whole organization, so pick it knowing that |
| `force` | `bool` | `false` | Take another host's claim after artist confirmation |

| `NukeConnectResultSuccess` field | Type | Notes |
|---|---|---|
| `protocol_version` | `int` | Highest mutual version. Use only this version's vocabulary for the session |
| `supported_protocol_versions` | `list[int]` | The versions this engine can serve, diagnostic |
| `engine_version` | `str` | Display only |
| `library_version` | `str` | Display only |
| `event_topic` | `str` | The topic notifications are published on. Subscribe to it or receive none |
| `value_types` | `list[str]` | Closed value type set for this version |
| `engine_id` | `str` | The engine's own id. Empty when the engine has not set one |
| `session_id` | `str` | The engine's active session, shared engine state, not this connection's own. Empty when no session is open; a host never opens one |
| `engine_name` | `str` | Human-readable. Empty when the engine could not report one |
| `host_client_name` | `str` | This host's trimmed `client_name` |
| `host_connected_at` | `float` | Epoch seconds of this handshake |
| `displaced_client_name` | `str` | Host displaced by `force`, otherwise empty. Display to the artist |

**The host claim is advisory and checked only at connect.** The first connect claims the
engine under its trimmed `client_name`. A different name is refused unless `force: true`.
Other verbs carry no host identity and remain usable without the claim.

The same name reconnects without forcing, including after a dropped socket or a successful
`NukeSetCurrentProjectRequest`. Identical names bypass conflict detection; include a script
name, user, or pid to distinguish sessions.

A forced takeover publishes [`NukeHostDisconnectEvent`](#nukehostdisconnectevent) naming the
displaced host. The transport cannot close one socket, so that host must close its own.

The transport provides no disconnect signal, so a host releases its claim with
[`NukeDisconnectRequest`](#nukedisconnectrequest) before closing. Otherwise claims survive
library reloads and last until engine restart, even if the host crashes; use `force` to
reclaim such an engine.

A granted connect also joins the engine's active session, if there is one, and lists the host
on it under its trimmed `client_name` so engine discovery can show the engine as held (see
[step 5](#5-deciding-whether-this-is-the-engine-to-drive)). A host never opens a session. A
`force` takeover delists the displaced host. Neither step can fail the handshake.

**Connect before expecting notifications.** The outbound event bridge installs on the first
`NukeConnectRequest` rather than at library load, so an engine no host has spoken to does not
pay to translate and re-emit every execution event it runs. A host that skips connect and
goes straight to executing gets replies and no events, with no error to explain it.
Subscribing to `event_topic` without connecting fails the same way: nothing is publishing
yet.

```json
{
  "protocol_version": 1,
  "supported_protocol_versions": [1],
  "engine_version": "0.99.0",
  "library_version": "0.3.0",
  "event_topic": "sessions/50c24f4744a4463084ea3a701644993a/response",
  "value_types": ["GTImage", "GTMovie", "GTFile", "GTText", "GTInt", "GTFloat", "GTBool", "GTUnknown"],
  "engine_id": "a69c283e-...",
  "session_id": "50c24f47-...",
  "engine_name": "Dan's workstation",
  "host_client_name": "Nuke 16.0v7 shot_040 dan",
  "host_connected_at": 1763596991.183,
  "displaced_client_name": ""
}
```

`NukeConnectResultFailure` names the claim holder on a claim refusal, and reports what the
engine is doing so the artist can decide whether to take it over. A blank-name or version
refusal names no host; a version refusal reports the support window:

| `NukeConnectResultFailure` field | Type | Notes |
|---|---|---|
| `supported_protocol_versions` | `list[int]` | The versions this engine can serve |
| `host_client_name` | `str` | The claim holder on a claim refusal, otherwise empty |
| `host_connected_at` | `float` | Epoch seconds the holder connected, otherwise `0.0` |
| `running` | `bool` | On a claim refusal, whether any workflow the holder loaded is executing or about to. Otherwise `false` |
| `workflow_id` | `str` | On a claim refusal, the holder's loaded workflow. Empty when it loaded none or several, and on other refusals |
| `running_workflow_ids` | `list[str]` | On a claim refusal, every workflow the holder loaded that is executing or about to. The only field that can name more than one |

```json
{
  "supported_protocol_versions": [1],
  "host_client_name": "",
  "host_connected_at": 0.0,
  "running": false,
  "workflow_id": "",
  "result_details": {
    "result_details": [
      {
        "level": 40,
        "message": "Attempted to connect a host speaking protocol version(s) [99]. Failed because this library supports [1]. Update the host plugin, or install a library version that still supports it."
      }
    ]
  }
}
```

Show a claim refusal to the artist, and warn when `running` is true, since forcing asks the host
driving that run to disconnect. A "connect anyway" action re-sends with `force: true`:

```json
{
  "supported_protocol_versions": [1],
  "host_client_name": "Nuke 16.0v7 shot_040 dan",
  "host_connected_at": 1763596991.183,
  "running": true,
  "workflow_id": "wf1",
  "result_details": {
    "result_details": [
      {
        "level": 40,
        "message": "Attempted to connect Nuke 16.0v7 shot_112 amy. Failed because Nuke 16.0v7 shot_040 dan connected to this engine at 2025-11-19 15:03:11 and is the host it reports. A workflow (wf1) is running now. Send force=true to become that host instead. The other host is not disconnected, keeps its own event subscription, and can still drive this engine."
      }
    ]
  }
}
```

### NukeDisconnectRequest

Send before closing the socket, on script close and on Nuke exit. It releases the host claim
so the next host connects without `force`, and delists the host from the engine's session so
discovery stops showing it. It does not close the connection, unsubscribe the host, or stop
notifications.

| Request field | Type | Default | Notes |
|---|---|---|---|
| `client_name` | `str` | `""` | Required, nonblank. The `client_name` this host connected with; trimmed before use |

| `NukeDisconnectResultSuccess` field | Type | Notes |
|---|---|---|
| `released` | `bool` | Whether this request released the claim |
| `host_client_name` | `str` | The claim holder after the request, empty when none |

The claim is released only when this host holds it. A host displaced by `force` gets
`released: false` and leaves its successor's claim in place, so it is safe to send
unconditionally. Sending it twice succeeds the second time with `released: false`.

```json
{
  "released": true,
  "host_client_name": ""
}
```

`NukeDisconnectResultFailure` means the request had a blank `client_name`. The claim is
unchanged.

A library older than this verb answers with the engine's failure for an unknown request type.
Treat that as nothing to release and close anyway.

### NukePingRequest

Checks that the engine is alive. A reply means it is, and no reply within the host's timeout
means it is not. Works before `NukeConnectRequest` and changes nothing.

No request or result fields. This library never returns `NukePingResultFailure`.

### NukeListWorkflowsRequest

| Request field | Type | Default | Notes |
|---|---|---|---|
| `runnable_only` | `bool` | `true` | `false` returns unavailable workflows too, for diagnostic lists |
| `templates_only` | `bool` | `false` | `true` returns only entries whose `template` is true |

Workflows the engine marks internal, such as a library's test workflows, are never listed.

`NukeListWorkflowsResultSuccess.workflows` entries:

| Field | Type | Notes |
|---|---|---|
| `id` | `str` | Opaque key for every later call. Do not parse or display |
| `name` | `str` | Display label |
| `description` | `str` | |
| `runnable` | `bool` | True when the workflow declares an input/output shape and its file is still on disk |
| `unavailable_reason` | `str` | Why an entry is greyed out. Empty when runnable |
| `template` | `bool` | True when the engine opens the workflow as a copy, leaving the original untouched. Every `library_provided` workflow is a template, and a user can mark their own |
| `library_provided` | `bool` | True when an installed library ships the workflow, from Griptape or anyone else. The user cannot edit it in place |
| `library_name` | `str` | The library that ships a `library_provided` workflow, as the engine names it. Empty for the user's own workflows, and when no registered library lists the file |

```json
{
  "workflows": [
    {
      "id": "nuke_api_smoke",
      "name": "Nuke API Smoke",
      "description": "",
      "runnable": true,
      "unavailable_reason": "",
      "template": true,
      "library_provided": true,
      "library_name": "Griptape Nodes Library"
    }
  ]
}
```

### NukeDescribeWorkflowRequest

| Request field | Type | Notes |
|---|---|---|
| `workflow_id` | `str` | Required |

| `NukeDescribeWorkflowResultSuccess` field | Type | Notes |
|---|---|---|
| `workflow_id` | `str` | Echoed |
| `name` | `str` | |
| `description` | `str` | |
| `inputs` | `list[dict]` | Parameter descriptors |
| `outputs` | `list[dict]` | Parameter descriptors. The only definition of "outputs" in this protocol |

Parameter descriptor fields:

| Field | Notes |
|---|---|
| `node` | Node name. Addresses inputs in `NukeExecuteWorkflowRequest` |
| `parameter` | Parameter name. Addresses inputs in `NukeExecuteWorkflowRequest` |
| `name` | Author's display label, or `parameter` when absent. Never prefixed with `node` |
| `type` | Always one of the value types in `value_types`. For a list parameter, the type of each item |
| `is_list` | `true` for a list parameter, `false` for a single one, `null` when the declaration says neither (`any`). Decides whether a value is an array. See [Value descriptors](#value-descriptors) |
| `is_sequence` | `true` for a declared `Sequence` or `list[Sequence]`, whose `type` is `GTImage`. Its value is a `####` pattern with `first` and `last`. See [Setting a sequence](#setting-a-sequence) |
| `default_value` | The workflow author's default, in the same shape as a value descriptor's `value`, macros resolved. What a reset-to-default button sends |
| `choices` | The values a dropdown parameter offers, in author order. Empty for every parameter that is not one |
| `file_format` | `image`, `video`, `audio`, or `threed` when the parameter's value names a file format of that kind, so `choices` are format names. `null` otherwise. See [File format choices](#file-format-choices) |
| `tooltip` | Help text for the knob. Empty when the author wrote none |
| `settable` | False means the engine will refuse a value. Build the knob read-only |
| `hidden` | True when the author hid the parameter in the editor. Still declared, still settable |
| `multiline` | True when the author marked the parameter multiline in the editor, such as a prompt. Build a multiline text knob. See [Multiline text](#multiline-text) |

`default_value` has the same shape as a value descriptor's `value`, so one parser reads both,
and sending it back through `NukeSetParameterValuesRequest` resets the knob. It is `null`, or
`[]` for a list parameter, when the author set no default or the default has no host form.

Non-empty `choices` is the set of values the workflow author offers, so build an
`Enumeration_Knob` from them. Treat the list as what to offer, not as a guarantee: the engine can
repopulate a dropdown while the graph holds an older value, so a value outside `choices` can be
read back, and setting one the engine rejects is reported in `rejected_inputs`. Multi-select
parameters report no choices.

### File format choices

A parameter whose node marks it with the engine's `FileFormat` trait reports its kind in
`file_format`. The trait renders the kind as the parameter's `file_format` UI option, and the editor
copies a parameter's UI options onto the Start Flow parameter it builds when the author drags a
connection out of Start Flow, so the Start Flow parameter reports the same kind. A Start Flow
parameter the author built by hand reports `null` unless they set the option themselves. Use it to
drop choices the host cannot open; leave `choices` alone when `file_format` is `null`, since an
ordinary dropdown can hold anything. A marked parameter can still
offer a choice that is not an extension, such as `auto`, so decide whether to keep unrecognized
choices rather than dropping everything that is not a known extension. Compare case-insensitively
and treat `jpeg` and `jpg` as one format: some nodes offer `PNG`, others `png`.

A workflow saved before its nodes declared the trait reports `null` until it is saved again.

A hidden parameter is still declared, readable, and settable. Build it as a hidden or advanced
knob, or leave it off the panel and set it programmatically.

`hidden` is the parameter's own flag. It excludes `hide_property`, which hides the editor's value
widget but leaves the port connectable, and it excludes a hidden parameter group, which the
workflow shape does not describe at all. Either reports `hidden: false`, so read the field as "the
author hid this parameter" rather than "the editor shows nothing here".

### Multiline text

`multiline` is the parameter's `multiline` UI option. The editor copies it onto the Start Flow
parameter it builds when the author drags a connection out of a multiline input, so that parameter
reports `true`. A Start Flow parameter the author built by hand reports `false` unless they set the
option themselves. It is a display hint only: it does not change the parameter's `type` or the
shape of its value.

Every field is always present. A parameter the engine gave no metadata for reports a `null`
default, `is_list: null`, no choices, `file_format: null`, an empty tooltip, `settable: true`,
`hidden: false`, and `multiline: false` rather than omitting keys.

**`type` can be narrower at runtime.** `type` is built from the declared type name, before any
value exists; a descriptor's `value_type` is built from the value itself. They differ in one
direction only, by narrowing:

| Declared type says | `type` reports | A value may arrive as |
|---|---|---|
| A media type or scalar (`ImageUrlArtifact`, `Sequence`, `int`, `bool`) | that type | that type, or one of the two overrides below |
| An artifact class this version does not map (`GenericArtifact`) | `GTFile` | `GTFile`, `GTImage`, `GTMovie`, or one of the two overrides below |
| `str` / `string`, `python`, `yaml`, `json`, a wildcard (`any`, `all`), a bare `list`, or no type | `GTText` | anything: a local path classifies from its extension, since only a `GTImage`- or `GTMovie`-declared parameter keeps its declared type |
| A class that is not an artifact and that this version does not map (`dict`, `PromptDriver`) | `GTUnknown` | `GTUnknown` while unset, or whatever type the value itself classifies as |
| `float` | `GTFloat` | `GTFloat`, whatever the value holds: a float parameter the engine happens to hold `4` in is still a float parameter |
| `int` | `GTInt` | `GTInt`, or `GTFloat` when the engine hands over a float, because reporting `GTInt` would invite a host to truncate it |

Two rules apply to every parameter, whatever it declares:

- **Unset keeps its declared type.** An image parameter holding nothing reports `GTImage` with a
  `null` value, or `[]` for a list parameter. An empty string on a media parameter is unset.
- **Pointing at no file is `GTText`.** A string that is not a local path reports `GTText`,
  because prose on an image parameter is still prose. So `GTImage`, `GTMovie`, and `GTFile`
  always carry a path.

A `GenericArtifact` parameter holding `/show/still.jpg` is genuinely an image, and nothing at
describe time can know that, because no value exists yet. So build the knob
from `type` and always switch on the descriptor's `value_type` when a value actually
arrives. Never branch on the declared type at runtime.

```json
{
  "workflow_id": "nuke_api_smoke",
  "name": "Nuke API Smoke",
  "description": "",
  "inputs": [
    {
      "node": "Start Flow",
      "parameter": "topic",
      "name": "Topic",
      "type": "GTText",
      "is_list": false,
      "is_sequence": false,
      "default_value": "a quiet harbour at dusk",
      "choices": [],
      "file_format": null,
      "tooltip": "What the shot is about.",
      "settable": true,
      "hidden": false,
      "multiline": false
    },
    {
      "node": "Start Flow",
      "parameter": "size",
      "name": "Size",
      "type": "GTText",
      "is_list": false,
      "is_sequence": false,
      "default_value": "1024x1024",
      "choices": ["1024x1024", "1536x1024", "1024x1536"],
      "file_format": null,
      "tooltip": "",
      "settable": true,
      "hidden": false,
      "multiline": false
    },
    {
      "node": "Start Flow",
      "parameter": "frame_rate",
      "name": "Frame Rate",
      "type": "GTFloat",
      "is_list": false,
      "is_sequence": false,
      "default_value": 23.976,
      "choices": [],
      "file_format": null,
      "tooltip": "",
      "settable": true,
      "hidden": false,
      "multiline": false
    }
  ],
  "outputs": [
    {
      "node": "End Flow",
      "parameter": "was_successful",
      "name": "was_successful",
      "type": "GTBool",
      "is_list": false,
      "is_sequence": false,
      "default_value": null,
      "choices": [],
      "file_format": null,
      "tooltip": "",
      "settable": true,
      "hidden": false,
      "multiline": false
    },
    {
      "node": "End Flow",
      "parameter": "result_details",
      "name": "result_details",
      "type": "GTText",
      "is_list": false,
      "is_sequence": false,
      "default_value": null,
      "choices": [],
      "file_format": null,
      "tooltip": "",
      "settable": true,
      "hidden": false,
      "multiline": false
    },
    {
      "node": "End Flow",
      "parameter": "summary",
      "name": "summary",
      "type": "GTText",
      "is_list": false,
      "is_sequence": false,
      "default_value": null,
      "choices": [],
      "file_format": null,
      "tooltip": "",
      "settable": true,
      "hidden": false,
      "multiline": false
    }
  ]
}
```

Build host knobs from this. Control-flow parameters are already removed, so every listed parameter
carries data.

### NukeLoadWorkflowRequest

Puts a workflow in the engine and returns everything needed to build and initialize knobs:
the declared parameters and their current values, for both sides, in one reply. Required
before `NukeExecuteWorkflowRequest`, `NukeGetParameterValuesRequest`, or
`NukeGetExecutionStateRequest` can answer for the workflow a host means.

**Replaces a workflow the host loaded.** Under version 1 it replaces whatever the host loaded.
Under version 2 it replaces only an earlier load of the same name, and every other workflow the
host loaded stays loaded. A load is refused while a workflow it would replace is executing.

Loading opens the requested workflow from its file, so loading the one this host opened again
resets its values and picks up changes on disk. A workflow an editor user already has open is
taken as it is, unsaved edits included, and never closed. Any other workflow this load replaces
that this host opened is closed once the new one is open; if the engine refuses, the load still
succeeds and `result_details` says so. Other open workflows stay open. Confirm with the artist
before sending it. A failed load leaves what was loaded before loaded, unless it was a reload
(see below).

The `inputs` and `outputs` a load reports are read from the graph as it stands, so an editor
user's unsaved Start Flow and End Flow edits count. `NukeDescribeWorkflowRequest` reads the
saved file instead, so the two can differ. Each input's `default_value` is still the one last
saved; one added since has its current value. Execute and the parameter-value verbs check against
the graph as it stands too.

One case still loses work. If an editor user opens the workflow this host loaded after the host
opened it, both act on the same open workflow, and the host's next load closes it, with any edits
made in the editor. The engine doesn't yet report who has a workflow open or whether it has
unsaved changes (griptape-ai/griptape-nodes-engine#6378), so the host can't tell.

| Request field | Type | Default | Notes |
|---|---|---|---|
| `workflow_id` | `str` | `""` | From `NukeListWorkflowsRequest`. Mutually exclusive with `file_path` |
| `file_path` | `str` | `""` | Absolute path to a workflow file the engine has not registered. Imported, registered, then loaded. Mutually exclusive with `workflow_id` |

Send exactly one. Both is refused rather than resolved, because they can name different
workflows; neither is refused too.

| `NukeLoadWorkflowResultSuccess` field | Type | Notes |
|---|---|---|
| `workflow_id` | `str` | The loaded workflow's id. Resolved from `file_path` when that is what was sent, so this is how a host learns the id to use afterwards |
| `name` | `str` | Display label |
| `inputs` | `list[dict]` | Declared start-flow parameter descriptors, identical to `NukeDescribeWorkflowResultSuccess.inputs`. Build knobs from these |
| `outputs` | `list[dict]` | Declared end-flow parameter descriptors |
| `input_values` | `dict` | `{node: {parameter: value_descriptor}}`, identical in shape to `NukeGetParameterValuesResultSuccess.inputs`. Initialize knobs to these |
| `output_values` | `dict` | Same shape, end-flow side. Carries real values for a workflow that has run before, empty descriptors for one that has not |
| `unavailable` | `list[dict]` | `{section, node, parameter, reason}` for declared parameters the engine would not read, or whose value has no host form. Reported, not omitted |

Four fields separate declarations, which are fixed for the workflow, from values, which change on every run. Their shapes match the describe and bulk-read verbs.

**Initialize knobs from `input_values`, not from `default_value`.** `default_value` is the
workflow author's value; `input_values` is what the graph currently holds. They differ for any
workflow whose inputs have been touched.

```json
{ "workflow_id": "nuke_api_smoke" }
```

```json
{
  "workflow_id": "nuke_api_smoke",
  "name": "Nuke API Smoke",
  "inputs": [
    {
      "node": "Start Flow",
      "parameter": "topic",
      "name": "Topic",
      "type": "GTText",
      "is_list": false,
      "is_sequence": false,
      "default_value": "a quiet harbour at dusk",
      "choices": [],
      "file_format": null,
      "tooltip": "What the shot is about.",
      "settable": true,
      "hidden": false,
      "multiline": false
    }
  ],
  "outputs": [
    {
      "node": "End Flow",
      "parameter": "was_successful",
      "name": "was_successful",
      "type": "GTBool",
      "is_list": false,
      "is_sequence": false,
      "default_value": null,
      "choices": [],
      "file_format": null,
      "tooltip": "",
      "settable": true,
      "hidden": false,
      "multiline": false
    }
  ],
  "input_values": {
    "Start Flow": {
      "topic": {
        "value_type": "GTText",
        "value": "[SUCCEEDED] the run reported no failures",
        "engine_type": "str"
      }
    }
  },
  "output_values": {
    "End Flow": {
      "was_successful": {
        "value_type": "GTBool",
        "value": null,
        "engine_type": "NoneType"
      }
    }
  },
  "unavailable": []
}
```

Loading a file the engine has never seen:

```json
{ "file_path": "/shots/sq010/comp_v012.py" }
```

Refused, and nothing is loaded:

| Condition | `because` names |
|---|---|
| Both `workflow_id` and `file_path` | that they may name different workflows |
| Neither | that there is nothing to load |
| The loaded workflow is running | that loading replaces the workflow in use, and `NukeCancelExecutionRequest` |
| The file cannot be imported | the engine's own reason |
| The id is not registered | that no workflow with that name exists |
| The registry cannot be read | that the engine could not read it, which is worth retrying |
| The engine would not close this host's copy to reopen it | the engine's own reason |
| The engine could not open the workflow | the engine's own reason |

Every row leaves the loaded graph exactly as it was, so the knobs a host is showing still match
what the engine holds and a retry is free, with one exception: a reload closes this host's
workflow before reopening it, so a reopen that fails leaves nothing loaded. A `file_path` request
is the one that touches anything else: the file is imported and registered before the rows below it are checked, so a
refusal there can leave a new registry entry behind.

| `NukeLoadWorkflowResultFailure` field | Type | Notes |
|---|---|---|
| `workflow_id` | `str` | The id asked for, or the one resolved from `file_path`. Empty when the request never got far enough to name one |
| `engine_state_cleared` | `bool` | `true` only when a reload closed this host's workflow and the reopen failed, so nothing is loaded. Drop the knobs and tell the artist |

### NukeExecuteWorkflowRequest

Applies inputs to the loaded workflow and starts it. Loads nothing: call
`NukeLoadWorkflowRequest` first. The reply lands at kickoff, not at the end of the run, so
progress and outcome are the notification stream, not this result.

The engine's `StartFlowRequest` resolves only when the flow ends, so the handler detaches it and
replies at kickoff. A normal request timeout is enough, and the reply itself signals that the run
began. The run's verdict arrives later as exactly one
`NukeExecutionStateEvent`: `succeeded`, `failed`, or `cancelled`.

| Request field | Type | Default | Notes |
|---|---|---|---|
| `workflow_id` | `str` | `""` | Optional while exactly one workflow is loaded, where empty means that one. Required once more than one is loaded; naming one not loaded is refused |
| `inputs` | `dict[str, dict[str, Any]]` | `{}` | `{node: {parameter: value}}` keyed by describe's `node` and `parameter`. Plain JSON values, or a value in the shape a read returns: a media entry is sent to the engine as its `path`. See [Setting a sequence](#setting-a-sequence) |
| `unresolve_first` | `bool` | `false` | Unresolve every node in the flow before starting, so nodes left resolved by an earlier run compute again instead of being reused |

Send `workflow_id` if the host tracks what it loaded. It costs nothing and turns a graph
swapped out from under the host, by an editor user or another tool, into a refusal instead of a
run of the wrong workflow.

An unchanged re-run needs `unresolve_first`. Control flow unresolves each control node as it
enters it, so those run every time, but a data node that is already resolved is reused rather
than computed again. A run leaves every node resolved, so the second execution of the same
inputs produces the previous run's values from every generative node upstream of the control
chain. Set `unresolve_first` when the artist asks for another take: the same prompt is expected
to produce a different image, and a host has no input to nudge.

Leave it `false` when the host has just set inputs. Setting a parameter already unresolves that
node and everything downstream, so the run recomputes what the change reached and reuses the
rest; unresolving first pays for every generation in the flow again.

The unresolve pushes no notifications and clears no values, so the knobs a host is showing keep
the previous run's values until the new ones arrive. An engine that refuses the unresolve fails
the request instead of starting a run that would hand those same values back.

| `NukeExecuteWorkflowResultSuccess` field | Type | Notes |
|---|---|---|
| `workflow_id` | `str` | The workflow that started. Always the loaded one, so a host that sent no id still learns what it started |
| `applied_inputs` | `list[dict]` | `{node, parameter}` the engine accepted |
| `rejected_inputs` | `list[dict]` | `{node, parameter, reason}` |

```json
{
  "workflow_id": "nuke_api_smoke",
  "inputs": {
    "Start Flow": {
      "topic": "a quiet harbour at dusk"
    }
  }
}
```

```json
{
  "workflow_id": "nuke_api_smoke",
  "applied_inputs": [
    {
      "node": "Start Flow",
      "parameter": "topic"
    }
  ],
  "rejected_inputs": []
}
```

Check `rejected_inputs` on every execution. A rejection does not fail the execution: the
workflow executes with whatever value was already present and returns plausible output
computed from the wrong input. Surface rejections immediately.

Two kinds are turned away before the engine sees them, and both are the host's own to fix. A
`node` whose value is not an object of parameters is rejected with
`"Expected an object of parameters."` and `parameter` set to `"*"`, since no single parameter
was named; do not look `"*"` up in what describe returned. A pair that is not a declared input
parameter is rejected with `"Not a declared input parameter of this workflow."`; address inputs
only by the `node` and `parameter` `NukeDescribeWorkflowRequest` or `NukeLoadWorkflowRequest`
returned.

Any other reason is the engine's own, on a declared pair that was already forwarded when it was
refused. Split on that rather than on counting kinds: a reason the host did not write above is
the engine's.

Sending inputs to a loaded graph that declares no input parameters is refused instead, rather
than rejecting every one of them. A graph declares its inputs as parameters on a Start Flow node,
and declares none without both a Start Flow and an End Flow node. Rejecting each input there
would hand the host its own parameter names back as if they were wrong, while the run went ahead
on the author's values. The refusal says what the graph needs, or to send no inputs and run it as
it stands.

The refusal doesn't fire when `inputs` carries no parameters, whether it is `{}` or only empty
node entries like `{"Start Flow": {}}`. With nothing to check, what the workflow declares
does not bear on the run, so a graph that declares nothing still executes.

A `workflow_id` naming a workflow the host has not loaded is refused, not loaded. Honouring it
would make execute destructive; ignoring it would run a workflow the host did not ask for while
reporting success. The refusal names what is loaded and says to load first.

Nothing loaded is also a refusal, naming `NukeLoadWorkflowRequest`. So is omitting `workflow_id`
once more than one workflow is loaded: with more than one candidate, there is no "whatever the
host loaded" to default to.

One execution at a time **per loaded workflow**. Starting a run while one is already in progress
for that same `workflow_id` returns `NukeExecuteWorkflowResultFailure` rather than displacing it,
because the engine threads no execution identifier through its execution events: a second run of
the same workflow's notifications would be indistinguishable from the first's, and a cancel could
not say which to stop. A different loaded workflow may run at the same time; its notifications
carry its own `workflow_id`. The guard covers the first execute's preflight and the gap before the
engine reports the flow running, so a racing execute of the same workflow is refused before
writing any input. Since a run no longer occupies the engine, this refusal is what a second host
gets mid-run rather than a request that waits. An execution id would arrive as an added field,
which a tolerant parser already handles.

Inputs are applied before the flow starts, so a refusal to unresolve carries the same
`applied_inputs`/`rejected_inputs` a success would have, reporting what is now live on the
graph despite the run not happening. Every earlier refusal returns both empty: nothing was
applied yet.

| `NukeExecuteWorkflowResultFailure` field | Type | Notes |
|---|---|---|
| `workflow_id` | `str` | The ID the request named, until the loaded-workflow guard passes; the loaded ID after. Empty when the host named none |
| `applied_inputs` | `list[dict]` | `{node, parameter}` already written to the graph when the refusal happened. Empty unless the refusal is the unresolve refusal |
| `rejected_inputs` | `list[dict]` | `{node, parameter, reason}`, same emptiness rule as `applied_inputs` |

### NukeGetExecutionStateRequest

The running-state recovery path. Notifications have no replay, so a host that connected
mid-execution or dropped its connection has permanently missed events; this call returns
current truth read live from the engine, with no cache that could disagree. It is also how
a host checks whether it may start another run.

| Request field | Type | Default | Notes |
|---|---|---|---|
| `workflow_id` | `str` | `""` | Optional while exactly one workflow is loaded, where empty means that one. Required once more than one is loaded |

Reports execution state only; a workflow's parameter values are a separate
read, `NukeGetParameterValuesRequest`, because each one costs an engine round trip per parameter and
a host polling only for liveness should not pay for it.

| `NukeGetExecutionStateResultSuccess` field | Type | Notes |
|---|---|---|
| `running` | `bool` | Whether anything is executing. True from the moment `NukeExecuteWorkflowRequest` replies, which is before the engine has a node to report, and while `NukeLoadWorkflowRequest` is loading |
| `active_nodes` | `list[str]` | Nodes currently resolving. Empty in the gap between a started run and the engine's first node |
| `involved_nodes` | `list[str]` | Nodes in the current execution |
| `workflow_id` | `str` | Loaded workflow, empty when none |
| `last_outcome` | `str` | State of the most recent `NukeExecutionStateEvent`: `succeeded`, `failed`, or `cancelled`. Empty before any run ends, or when the latest verdict was for a workflow other than the loaded one. While `running` is true it describes the previous run |
| `last_outcome_detail` | `str` | That event's `detail` |

```json
{
  "running": false,
  "active_nodes": [],
  "involved_nodes": [],
  "workflow_id": "nuke_api_smoke",
  "last_outcome": "succeeded",
  "last_outcome_detail": "Workflow finished."
}
```

### NukeGetParameterValuesRequest

The bulk value-reading path. Reads every declared start-flow or end-flow parameter's
current value in one call instead of one `GetParameterValueRequest`-per-parameter round trip a
host would otherwise have to issue itself. Values exist only for a loaded graph, so `workflow_id`
selects which loaded workflow to read, the same way it does for execute.

`NukeLoadWorkflowRequest` already returns these values once. This is the verb for reading them
again: after a run finishes, or after a reconnect that missed every notification. Both go
through one reader in the library, so they cannot disagree.

| Request field | Type | Default | Notes |
|---|---|---|---|
| `sections` | `list[str]` | `[]` | One or more of `inputs`, `outputs`. Empty means both. An unrecognized name is refused, not silently ignored |
| `workflow_id` | `str` | `""` | Optional while exactly one workflow is loaded, where empty means that one. Required once more than one is loaded |

| `NukeGetParameterValuesResultSuccess` field | Type | Notes |
|---|---|---|
| `workflow_id` | `str` | The workflow these values belong to |
| `requested_sections` | `list[str]` | The sections actually read, so a host can tell "not asked for" from "asked for, got nothing" |
| `inputs` | `dict` | `{node: {parameter: value_descriptor}}` for the start-flow side, matching describe's `inputs`. Empty when `inputs` was not requested or the workflow declares none |
| `outputs` | `dict` | Same shape, for the end-flow side, matching describe's `outputs` |
| `unavailable` | `list[dict]` | `{section, node, parameter, reason}` for declared parameters the engine would not answer for, or whose value has no host form. Reported, not omitted: an absent entry and an empty one mean different things to a host building a knob |

```json
{
  "workflow_id": "nuke_api_smoke",
  "requested_sections": ["inputs", "outputs"],
  "inputs": {
    "Start Flow": {
      "topic": {
        "value_type": "GTText",
        "value": "a quiet harbour at dusk",
        "engine_type": "str"
      }
    }
  },
  "outputs": {
    "End Flow": {
      "was_successful": {
        "value_type": "GTBool",
        "value": true,
        "engine_type": "bool"
      },
      "result_details": {
        "value_type": "GTText",
        "value": "[SUCCEEDED] the run reported no failures",
        "engine_type": "str"
      },
      "summary": {
        "value_type": "GTText",
        "value": "the run wrote 1 image",
        "engine_type": "str"
      }
    }
  },
  "unavailable": []
}
```

Asking for only one side:

```json
{ "sections": ["inputs"] }
```

A name outside `inputs`/`outputs` fails rather than answering with nothing:

```json
{ "sections": ["sideways"] }
```

```json
{
  "result_details": {
    "result_details": [
      {
        "level": 40,
        "message": "Attempted to read declared parameter values. Failed because section(s) ['sideways'] are not recognized. Use one or more of ['inputs', 'outputs']."
      }
    ]
  }
}
```

### NukeSetParameterValuesRequest

The write half of `NukeGetParameterValuesRequest`: sets values on a loaded workflow's
declared inputs without starting a run, for a host that wants to stay live with the engine as
an artist edits a knob rather than only diverging locally until the next
`NukeExecuteWorkflowRequest`. Loaded-state-addressed like the read verb: `workflow_id` selects
which loaded workflow to write to.

| Request field | Type | Default | Notes |
|---|---|---|---|
| `inputs` | `dict[str, dict[str, Any]]` | `{}` | `{node: {parameter: value}}` keyed by describe's `node` and `parameter`. Plain JSON values, or a value in the shape a read returns: a media entry is sent to the engine as its `path`. See [Setting a sequence](#setting-a-sequence). A request with no pair to act on is refused, not answered as a trivial success: that covers an empty `inputs` and one where every node maps to an empty parameter dict |
| `workflow_id` | `str` | `""` | Optional while exactly one workflow is loaded, where empty means that one. Required once more than one is loaded |

| `NukeSetParameterValuesResultSuccess` field | Type | Notes |
|---|---|---|
| `workflow_id` | `str` | The workflow the values were applied to |
| `applied_inputs` | `list[dict]` | `{node, parameter}` the engine accepted |
| `rejected_inputs` | `list[dict]` | `{node, parameter, reason}` |

```json
{
  "inputs": {
    "Start Flow": {
      "topic": "a quiet harbour at dusk"
    }
  }
}
```

```json
{
  "workflow_id": "nuke_api_smoke",
  "applied_inputs": [
    {
      "node": "Start Flow",
      "parameter": "topic"
    }
  ],
  "rejected_inputs": []
}
```

Same allow-list, same two host-side rejection reasons, and the same rule that a rejection is
not a failure of the request, as `NukeExecuteWorkflowRequest`: see that verb's section above
for `"Expected an object of parameters."`, `"Not a declared input parameter of this
workflow."`, and how the engine's own reason for refusing a declared pair reaches the host.
Sending a request with no pair to act on is refused here, unlike execute, because there is
nothing else for this verb to do; `NukeExecuteWorkflowRequest` treats empty inputs as "run the
graph as it stands." A loaded graph that declares no input parameters is refused for the
same cause execute refuses it for, worded without the fallback execute offers: execute's version
ends with "or send no inputs to run the graph as it stands," and this verb's does not, since
sending no inputs is exactly what this verb's own empty-request refusal turns away.

Refused while the engine is executing. The engine's own scheduler decides when a node's
parameter is actually read, so a value set mid-run cannot be told apart from one that lands
before the node that consumes it or one that lands after, and this layer must not answer as if
it knows which. Wait for `NukeGetExecutionStateRequest` to report `running: false`, or the
terminal `NukeExecutionStateEvent`, or cancel with `NukeCancelExecutionRequest`, then retry.

### NukeCancelExecutionRequest

Cancels a loaded workflow's running execution.

| Request field | Type | Default | Notes |
|---|---|---|---|
| `workflow_id` | `str` | `""` | Optional while exactly one workflow is loaded, where empty means that one. Required once more than one is loaded |

| Behaviour | Detail |
|---|---|
| Success reply | Cancellation requested only. Not confirmation that execution stopped |
| Terminal state | Arrives as `NukeExecutionStateEvent` with `state: "cancelled"` |
| Nothing running | Returns `NukeCancelExecutionResultFailure` rather than a silent no-op |

### NukeListProjectsRequest

Workflows are registered per workspace and a project decides the workspace, so this and
the next three verbs let a host see which project the engine is on and change it.

| Request field | Type | Default | Notes |
|---|---|---|---|
| `include_system_builtins` | `bool` | `false` | `true` also lists the system defaults entry |

`NukeListProjectsResultSuccess.projects` entries:

| Field | Type | Notes |
|---|---|---|
| `id` | `str` | Opaque. Feed to `NukeSetCurrentProjectRequest` or `NukeDescribeProjectRequest`. Do not parse or display |
| `name` | `str` | Display label. Empty for a failed entry rather than falling back to the opaque `id` |
| `file_path` | `str` | Absolute path to the project's YAML. Empty only for a project with no backing file (the system defaults); a failed entry's `id` is already that path, so it is reused here |
| `current` | `bool` | True for the project the engine is on right now |
| `available` | `bool` | False when the template failed validation, or when its adjacent config requires an engine version this engine fails |
| `unavailable_reason` | `str` | Why an entry is greyed out. Empty when `available` |

```json
{
  "projects": [
    {
      "id": "proj-1",
      "name": "Nuke Smoke Project",
      "file_path": "/projects/proj-1/griptape-nodes-project.yml",
      "current": true,
      "available": true,
      "unavailable_reason": ""
    }
  ]
}
```

### NukeGetCurrentProjectRequest

No arguments.

| `NukeGetCurrentProjectResultSuccess` field | Type | Notes |
|---|---|---|
| `project_id` | `str` | Same opaque id as `NukeListProjectsRequest`'s `id`, including the system defaults' id. Do not parse or display |
| `name` | `str` | |
| `workspace_dir` | `str` | The workspace directory the engine is actually using right now, read live. Never empty, including on the system defaults project |
| `validation_status` | `str` | One of `GOOD`, `FLAWED`, `UNUSABLE`, `MISSING`. `GOOD` and `FLAWED` are usable; the other two are not |
| `problems` | `list[str]` | Human-readable validation messages, for display. Empty when `validation_status` is `GOOD` |

`NukeGetCurrentProjectResultFailure` means no current project is set at all, which the
engine treats as distinct from being on the system defaults project.

```json
{
  "project_id": "proj-1",
  "name": "Nuke Smoke Project",
  "workspace_dir": "/workspace/proj-1",
  "validation_status": "GOOD",
  "problems": []
}
```

### NukeSetCurrentProjectRequest

| Request field | Type | Default | Notes |
|---|---|---|---|
| `project_id` | `str \| null` | `null` | Id from `NukeListProjectsRequest`. `null` requests the system defaults, mirroring the engine's own request exactly |

| `NukeSetCurrentProjectResultSuccess` field | Type | Notes |
|---|---|---|
| `project_id` | `str` | The id actually activated, resolved from a requested `null` to the engine's system-defaults id |
| `workspace_changed` | `bool` | Whether the engine's live workspace directory differs from the one active immediately before this call |

Refuses while the engine is executing, with `NukeSetCurrentProjectResultFailure` worded like
`NukeExecuteWorkflowRequest`'s running-guard: reloading libraries under a live run is worse
than refusing, since the very library driving the run could be torn down and rebuilt
mid-flight. The engine also leaves the previously active project active on any failure.

**Always reconnect after a successful switch, whatever `workspace_changed` says.** Beyond
re-registering workflows on a workspace change, the engine separately reloads every
library, this one included, whenever the target project's library-affecting config differs
from the outgoing project's, and that decision is made independently of
`workspace_changed`: a switch can reload every library while its workspace stays the same,
or leave every library untouched while its workspace changes. The engine exposes no field
for that decision, so this result cannot say after the fact whether it happened. A reload
tears down this library's request handlers and its outbound event bridge and rebuilds
both, so a host that keeps talking on its old connection without reconnecting may find
every notification has silently stopped, and its cached results from `NukeListWorkflowsRequest`
and `NukeDescribeWorkflowRequest` are stale regardless of whether the reload happened. Send
`NukeConnectRequest` again immediately after reading this result, then re-run
`NukeListWorkflowsRequest` and `NukeDescribeWorkflowRequest` for anything the host plans to
run next.

The reload behaviour above is read from the engine's project manager, not pinned by a test in
this repo: this handler only sends `SetCurrentProjectRequest` and compares the engine's live
workspace directory before and after. That the reply survives a reload has the same standing,
and rests on the engine reloading synchronously while handling the request, before the reply is
built. Reconnecting unconditionally is what makes a host correct either way.

If the target project's workspace does not configure this library at all, the reload
removes this library's verbs entirely, and every request after that, including the
reconnect, fails at the engine's own dispatch layer with an error this layer never shaped,
because it no longer owns the verb table to shape one. There is nothing a host can do about
that beyond restoring a project that does configure this library, from outside this
protocol.

```json
{ "project_id": "proj-2" }
```

```json
{ "project_id": "proj-2", "workspace_changed": true }
```

### NukeDescribeProjectRequest

Preview a project's workspace and validation before activating it with
`NukeSetCurrentProjectRequest`.

| Request field | Type | Notes |
|---|---|---|
| `project_id` | `str` | Required. From `NukeListProjectsRequest` |

| `NukeDescribeProjectResultSuccess` field | Type | Notes |
|---|---|---|
| `description` | `str` | Empty when the author wrote none |
| `workspace_dir` | `str` | The workspace directory this project would resolve to if activated, empty when the id resolves to no readable project file |
| `validation_status` | `str` | One of `GOOD`, `FLAWED`, `UNUSABLE`, `MISSING` |
| `problems` | `list[str]` | Human-readable validation messages |

```json
{
  "description": "",
  "workspace_dir": "/workspace/proj-2",
  "validation_status": "GOOD",
  "problems": []
}
```

## Notifications

Pushed without a request, labelled with `event_topic`. Nine engine execution event types
collapse into four notifications; `NukeHostDisconnectEvent` is library-generated.

### NukeNodeStateEvent

| Field | Type | Notes |
|---|---|---|
| `node_name` | `str` | |
| `state` | `str` | `unresolved`, `running`, `resolved`, `failed` |
| `detail` | `str` | Error text when failed, otherwise empty |
| `workflow_id` | `str` | The loaded workflow it is about, as `NukeLoadWorkflowResultSuccess.workflow_id` named it. Empty when it can't be attributed: nothing loaded, on an engine that can't name the event's workflow |

```json
{
  "node_name": "Start Flow",
  "state": "unresolved",
  "detail": "",
  "workflow_id": "wf1"
}
```

### NukeParameterValueEvent

| Field | Type | Notes |
|---|---|---|
| `node_name` | `str` | |
| `parameter_name` | `str` | |
| `value` | `dict` | Normalized value descriptor. Never a raw engine artifact. A value with no host form is not notified; `NukeGetParameterValuesRequest` reports it in `unavailable` |
| `workflow_id` | `str` | The loaded workflow it is about, as `NukeLoadWorkflowResultSuccess.workflow_id` named it. Empty when it can't be attributed: nothing loaded, on an engine that can't name the event's workflow |

```json
{
  "node_name": "End Flow",
  "parameter_name": "was_successful",
  "value": {
    "value_type": "GTBool",
    "value": true,
    "engine_type": "bool"
  },
  "workflow_id": "wf1"
}
```

### NukeExecutionStateEvent

The run's verdict. Exactly one per run started with `NukeExecuteWorkflowRequest`, unless the
editor cancels it (see below).

| Field | Type | Notes |
|---|---|---|
| `state` | `str` | `succeeded`, `failed`, or `cancelled`. A successful execute reply is what reports a run as begun |
| `terminal_node` | `str` | Node control flow ended on. Diagnostic, often not a declared output node. Empty when the flow never resolved |
| `detail` | `str` | Human-readable reason. For `failed`, the engine's error, or which node the run stopped at before reaching a declared output node |
| `workflow_id` | `str` | The loaded workflow the run belongs to, as for `NukeNodeStateEvent` |

```json
{
  "state": "succeeded",
  "terminal_node": "End Flow",
  "detail": "Workflow finished.",
  "workflow_id": "wf1"
}
```

`NukeGetExecutionStateRequest` reports `running: true` until the verdict has been published,
then carries it as `last_outcome`, so a host that reconnects or misses the notification can
still read it. Declared outputs are readable with `NukeGetParameterValuesRequest` once the
verdict is `succeeded`.

A run started with `NukeExecuteWorkflowRequest` is `failed` when none of the nodes in the
workflow's declared outputs ran, even though the engine reported no error. The engine treats a
control chain that stops early as a finished run, which would otherwise leave a `succeeded` run
with no outputs. A workflow that declares no outputs is not held to this.

A run started from the editor also gets a verdict, but a best-effort one. The engine's
completion event carries no outcome, so the verdict is `failed` when a node errored since the
last verdict and `succeeded` otherwise. It is not checked against the declared outputs, because
an editor run may stop short on purpose. A node run on its own from the editor emits no
verdict, so its error makes the next editor run report `failed`. The engine fires completion
before cancellation on its cancel path, so an editor run cancelled mid-node can report
`succeeded` followed by `cancelled`; let `cancelled` replace it. A run started with `NukeExecuteWorkflowRequest` and
cancelled with `NukeCancelExecutionRequest` reports `cancelled` once. Cancelled from the editor
instead, it can report `succeeded` then `cancelled` the same way.

Carries no outputs by design. Outputs mean exactly one thing in this protocol: the parameters
`NukeDescribeWorkflowRequest` declared. Read them with `NukeGetParameterValuesRequest`.

### NukeExecutionNodesEvent

Node lists for progress tracking.

| Field | Type | Notes |
|---|---|---|
| `involved_nodes` | `list[str]` | Nodes declared by an executing flow |
| `workflow_id` | `str` | The loaded workflow it is about, as `NukeLoadWorkflowResultSuccess.workflow_id` named it. Empty when it can't be attributed: nothing loaded, on an engine that can't name the event's workflow |

```json
{
  "involved_nodes": ["Start Flow", "Blur", "End Flow"],
  "workflow_id": "wf1"
}
```

The first non-empty list describes the top-level flow. Later lists describe subflows, but the
payload contains no flow identifier. An empty list marks top-level completion.

Lists include nodes on untaken branches, so resolved-node progress may finish below the list's
length. A flow whose start is also its end emits no non-empty list.

Subscribe to `event_topic` before executing: a run's events can arrive as soon as its execute
reply does. If an event is missed while a run is live,
`NukeGetExecutionStateRequest` returns the top-level `involved_nodes` list.

### NukeHostDisconnectEvent

Requests that the displaced host close its connection after a forced takeover.

| Field | Type | Notes |
|---|---|---|
| `client_name` | `str` | The host that must act. Compare it to the `host_client_name` the connect reply echoed, not to the raw string sent |
| `cause` | `str` | `claim_taken`. Ignore an unknown value rather than treating it as fatal |
| `reason` | `str` | Written for display to an artist |
| `replaced_by` | `str` | The host that took the claim. Empty for a cause that is not a takeover |

```json
{
  "client_name": "Nuke 16.0v7 shot_040 dan",
  "cause": "claim_taken",
  "reason": "Nuke 16.0v7 shot_112 amy connected with force and is the host this engine now reports. Disconnect, and connect again with force to take it back.",
  "replaced_by": "Nuke 16.0v7 shot_112 amy"
}
```

When `client_name` matches this host's echoed `host_client_name`, stop polling, close the
socket, and show `reason`. Sending `NukeDisconnectRequest` first is harmless; it releases
nothing. Disable automatic reconnect; let the artist decide whether to
reconnect with `force`.

The event is sent on the shared `event_topic` to every subscriber and is never replayed.
A host that misses or ignores it can keep driving the engine. Hosts sharing a `client_name`
both receive the request to disconnect.

## Value descriptors

Every value, in a notification or in `inputs`/`outputs` from `NukeGetParameterValuesRequest`,
has this shape:

```json
{
  "value_type": "GTImage",
  "value": {"path": "/proj/outputs/hero_v003.png", "format": "png", "first": null, "last": null},
  "engine_type": "str"
}
```

| Field | Notes |
|---|---|
| `value_type` | What each value is. The only field to switch on |
| `value` | The value. An array for a list parameter, a single value otherwise, `null` when unset |
| `engine_type` | Support diagnostics only. Will change; never branch on it |

A parameter declared `is_list: true` always carries an array, `[]` when empty, so its shape is
known before a value arrives. `is_list: false` always carries a single value or `null`. Only a
wildcard (`is_list: null`) decides per value, so check whether it is an array.

```json
{
  "value_type": "GTInt",
  "value": [42, 43, 44],
  "engine_type": "list"
}
```

### Value types

| `value_type` | Each value is |
|---|---|
| `GTImage` | A media entry. A sequence is one entry with a frame range |
| `GTMovie` | A media entry |
| `GTFile` | A media entry for a file this protocol version does not classify, including audio |
| `GTText` | A string |
| `GTInt` | A whole number. An Int_Knob on the host side |
| `GTFloat` | A real number. A Double_Knob on the host side. JSON writes `4.0` as `4`, so read the type rather than the literal |
| `GTBool` | A bool |
| `GTUnknown` | Only ever unset (`null`, or `[]` for a list). Describe reports it for a declared type this protocol has no knob for, so show the parameter as unsupported |

### Media entries

| Field | Notes |
|---|---|
| `path` | Absolute or relative local path, forward slashes, macros resolved. Feed to a Read node |
| `format` | The path's extension, lowercased. Null when there is none. Sniff locally if certainty is required |
| `first` | A sequence's first frame. Null for anything that is not a sequence |
| `last` | A sequence's last frame, inclusive. Null for anything that is not a sequence |

A `####` run in a path is frame padding, whether literal or rendered from an unfilled `{###}`
slot. It is correct for a Read node `file` knob and invalid for a direct file open.

A `Sequence` parameter is not a list. Its value is one entry whose `path` is the pattern, with
any `%04d`, `@@@@`, or `$F4` token written as `####`, and whose `first` and `last` give the
range, so it maps onto one Read node:

```json
{
  "value_type": "GTImage",
  "value": {"path": "/proj/outputs/nuke/Read1/plate/frame_####.png", "format": "png", "first": 1001, "last": 1002},
  "engine_type": "Sequence"
}
```

```python
nuke.nodes.Read(file=entry["path"], first=entry["first"], last=entry["last"])
```

Frames inside the range can be missing on disk. Set the Read's `on_error` for them. A `####`
path with a null range came from a template rather than a scan, so the range is unknown: scan
the directory or ask the artist. A `list[Sequence]` parameter is an array of these entries.

### Setting a sequence

A host holds no `Sequence` to send back, so on a `Sequence` input the engine rescans what the
host sends with `ScanSequencesRequest`. A range with gaps stays one sequence. Send the entry a
read returned, any `{path, first, last}`, or a bare pattern string to take every frame on disk:

```json
{"Start Flow": {"plate": {"path": "/show/plate/frame_####.exr", "first": 1001, "last": 1100}}}
```

A scan that finds no frames, or a pattern the engine cannot parse, is reported in
`rejected_inputs` with the reason. `null` or `""` unsets the parameter.

### Values with no host form

This protocol version reports local paths only. A parameter whose value is none of the above is
reported in `unavailable` with a reason rather than guessed at:

- A URL on a media parameter. On a text parameter a URL is text.
- Bytes the engine never saved to a file, such as an unsaved `ImageArtifact`.
- A path template that did not resolve.
- A list on a single parameter, a nested list, a dict, or a list mixing text with media.
- If any list item has no host form, the whole parameter is unavailable; items are never dropped.

## Errors

Every failure is a typed result, never a dropped frame or a raw exception.

| Step | Detail |
|---|---|
| Detect | `type == "failure_result"` |
| Message | `payload.result.result_details.result_details[0].message`, written for display to an artist |
| Log | Include `payload.result_type` so support can identify the exact failure |
| Diagnostics | `payload.result.exception` may carry a type and message. Do not parse it |

## Transport limits

Read from the engine's `websocket_direct` implementation, as noted under
[Connecting](#connecting). No test in this repo exercises that transport.

| Limit | Consequence for the host |
|---|---|
| Fire and forget | Outbound fan-out discards send errors. No acks, no backpressure, no delivery guarantee |
| A slow reader is buffered, not dropped | Each connection has its own unbounded outbound queue drained by its own writer task, so a host that stops reading costs the engine memory rather than losing frames, and never stalls another client. Read on a dedicated thread regardless: that queue is the engine's memory, not the host's |
| No replay | No buffer, backlog, or resume cursor. A frame reaches only the connections subscribed at that instant, so subscribe before starting work |
| Topic routing is not filtering | Every subscriber to a topic gets every frame on it, and `event_topic` is shared with the editor. Filter on `request_id` and `payload_type` too |
| No TLS | The token and all traffic cross the socket in the clear. Keep the bind on loopback |
| One token for every client | The [access token](#2-open-the-connection) admits a client to the whole engine. It does not identify the host or limit what it can do |
| No continuity across reconnects | After a drop: reconnect with the token, re-subscribe both topics, re-issue `NukeConnectRequest`, re-read state |

`NukeGetExecutionStateRequest` is the authority whenever running state is uncertain, and
`NukeGetParameterValuesRequest` whenever a parameter's value is.

## Version compatibility

`PROTOCOL_VERSION` is a single integer, not semver. Version 1 is frozen: its surface is the
recorded contract snapshot, and its behavior is pinned by the version 1 handler tests. A host
that offers no versions is handled as version 1.

The version a host negotiates is recorded on its claim. Requests carry no sender, so every
request is handled under the claim holder's version, including requests from a host that was
displaced and kept its socket.

| Version | What a load does | A verb with no `workflow_id`, several loaded |
|---|---|---|
| 1 | Replaces whatever the host loaded | Refused, telling the host to load the workflow it wants |
| 2 | Replaces only an earlier load of the same name | Refused, telling the host to name one with `workflow_id` |

A version 1 host holds at most one workflow of its own. It finds several only after taking the
claim from a version 2 host that loaded them. Its load replaces them all, so that is how it
recovers.

**Version 2 needs an engine that tells listeners which workflow each execution event belongs to**
(`add_listener_to_execution_event` accepts `with_envelope`).
Without that, an event relayed from a worker process can't be credited to the right one of
several loaded workflows. On an older engine the library offers only version 1: a host that offers
`[1, 2]` negotiates 1, and one that offers only `[2]` is refused. `supported_protocol_versions`
on the connect reply says which versions this engine can serve.

Version 2 also adds fields any version may read: `workflow_id` on the execution and
parameter-value requests and on every notification, and `running_workflow_ids` on a claim refusal.
Under version 1 they name the one loaded workflow.

| Change | Version bump | Effect on a host |
|---|---|---|
| New field on a request, result, or event | No | None, if unknown fields are ignored |
| New verb or notification type | No | None, if unknown `payload_type` is ignored |
| New engine artifact class mapped to an existing value type | No | None |
| New value type | Yes | Breaks; a host switches on a closed set |
| Verb, notification, field, or value type removed or renamed | Yes | Breaks; a new version is published |
| Optional field becomes required | Yes | Breaks |
