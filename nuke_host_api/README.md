# Nuke Host API

A versioned API for driving the Griptape Nodes engine from Foundry Nuke.

Studios pin Nuke and rebuild its C++ plugins per version, while the engine releases independently. This library gives the plugin a small, stable set of verbs and value types and absorbs engine changes.

```
griptape-nodes-library.json       library registration
nuke_nodes/
  nuke_library_advanced.py         registers verbs, tears down the event bridge on unload
nuke_host_api/
  protocol.py                      THE FROZEN SURFACE. versions, verbs, host types
  events.py                        request/result/notification payloads
  handlers/                        host verb in, engine request out
    __init__.py                      ROUTES: the only verb -> handler binding
    connect.py                       version negotiation, event stream opening
    workflows.py                     list, describe
    load.py                          load one workflow, describe and read it back
    execution.py                     execute, state, cancel
    values.py                        bulk parameter-value reads and writes, addressed to the loaded workflow
    projects.py                      list, current, switch, describe a project
  engine.py                        engine request narrowing and shared queries
  flow_run.py                      detached flow lifecycle and one run slot per loaded workflow
  shape.py                         workflow_shape -> host-visible parameters
  parameter_values.py              reading a loaded workflow's values, shared by load and values
  dispatch.py                      handler calling convention: request guard, failure wording
  library_version.py               the shipped version, read from the manifest
  execution_bridge.py              engine execution events -> host notifications
  host_claim.py                    which host this engine reports itself driven by, and its version
  notify.py                        the one path that publishes a notification to a host
  value_types.py                   value normalizer
tests/unit/
  test_protocol.py                 verb/notification names resolve to real payload classes
  test_contract_snapshot.py        version 1's recorded surface stays a subset of the current one
  test_multi_workflow.py           version 2 loads, ambiguity, concurrent runs; version 1 switching
  test_value_types.py              value mapping table and descriptor shape
  test_macros.py                   macro resolution, patterns, unresolved tokens
  test_shape.py                    shape parsing, parameter narrowing, runnability
  test_engine.py                   narrowing, event topic, shared queries
  test_flow_run.py                 detached start, run slot, and failure notifications
  test_parameter_values.py         section reading, unavailable reporting, control exclusion
  test_dispatch.py                 request guard, failure wording
  test_library_version.py          manifest read and reload reset
  test_handlers_routes.py          every declared verb is routed exactly once
  test_handlers_connect.py         negotiation, event stream gating, disconnect
  test_host_claim.py               claim grant, reconnect, refusal, takeover, release
  test_notify.py                   a payload leaves as an AppEvent on the IPC path
  test_handlers_workflows.py       discovery and parameter publication
  test_handlers_load.py            argument checks, load ordering, read-back
  test_handlers_execution.py       run guards, input allow-list, state, cancel
  test_handlers_values.py          section selection, unavailable reporting, normalization, set-value allow-list
  test_handlers_projects.py        project narrowing, running-engine refusal, workspace-change detection
  test_execution_bridge.py         subscription symmetry, event translation
tests/integration/
  test_execution_rerun.py          resolved-node reuse and unresolve_first, real engine in-process
  test_parameter_value_shapes.py   single, list, and sequence values off a real engine in-process
  test_host_api.py                 live smoke suite over a running engine's socket
```

`protocol.py` is the file to read first and the file to change most carefully. It is
the only place a name the plugin knows may be introduced or retired.

## Run it

Unit tests need nothing running:

```bash
make test/unit
```

The live smoke suite drives a running engine through the stdlib harness in
`tests/integration/host_api_client.py`:

```bash
make test/integration/host-api
```

It uses `local_socket` rather than the plugin transport, `websocket_direct`.
`INTEGRATION.md` defines transport behavior not covered by the smoke suite.

## The capabilities

### 1. Connect

`NukeConnectRequest` negotiates a protocol version and returns the engine version, the
closed host type set, and the event topic. Offering an unsupported version gets a clean
refusal naming the support window.

`NukeConnectResultSuccess` also carries `engine_id`, `session_id`, and `engine_name`, read from
the versioned handshake reply rather than the result envelope (see `INTEGRATION.md`).
`session_id` is the engine's active session, shared engine state rather than this
connection's own; all three are empty string, never null, when the engine has none to
report, and a connect that cannot name the engine is still a successful handshake.

Finding an engine to connect to happens off the wire, because a host has no connection yet:
a host holds the `websocket_direct` URL as its own setting, defaulted to
`ws://127.0.0.1:18125/`, along with the engine access token it connects with. A completed
handshake that carried the token is the liveness check. The engine's
`engines.json` is app-layer internal and deliberately not part of what a host reads. See
`INTEGRATION.md`.

`NukePingRequest` checks that the engine is alive.

The host claim is advisory and checked only at connect. For claim keys, refusals, takeover
notifications, and lifetime rules, see [NukeConnectRequest](INTEGRATION.md#nukeconnectrequest).
Three choices are deliberate:

- No other verb checks the claim. The transport's access token is the same for every client, so it
  can't tell hosts apart, and the editor would not carry a claim token.
- `force` publishes `NukeHostDisconnectEvent` instead of closing a socket. The transport can only
  close every connection, which would drop the editor too.
- `NukeDisconnectRequest` releases the claim only for the name that holds it. It is the host's
  cooperation standing in for a transport disconnect signal, and a crash still needs `force`.
- A library reload keeps the claim. Any client can trigger a reload with
  `NukeSetCurrentProjectRequest`, and dropping the claim would let a second host in. An idle
  timeout would not help, since the editor's traffic would keep a dead host's claim alive.

### 2. Load a workflow

Two kinds of verb, and which kind a host is holding decides what it must know.

| Addressed by | Verbs | Answers with |
|---|---|---|
| `workflow_id`, from the registry | `NukeListWorkflowsRequest`, `NukeDescribeWorkflowRequest` | what a workflow declares, loaded or not |
| the engine's loaded graph | `NukeGetParameterValuesRequest`, `NukeSetParameterValuesRequest`, `NukeGetExecutionStateRequest`, `NukeCancelExecutionRequest`, `NukeExecuteWorkflowRequest` | what the engine currently holds |

`NukeLoadWorkflowRequest` is the only verb that moves a workflow from the first row to the
second, and the only one that changes what is loaded.

A parameter's live value exists on a loaded node, so a verb reading one cannot take a
`workflow_id` and mean it: for an unloaded workflow there is nothing
to read, and the only way to make one readable is to load it, which replaces the workflow the
host's verbs act on. A read verb that quietly did that would switch the artist's graph under
them. So loading is its own verb, called deliberately, and a host is expected to confirm it with
the artist.

The engine can hold several workflows open, such as editor tabs alongside the host's, and
doesn't pick one for a request that names none. `loaded_workflow` records the one the host
loaded, and every verb but load runs bound to it, so its engine requests name it. With nothing
recorded, or after the workflow is closed elsewhere or lost to an engine restart, verbs report
that nothing is loaded. Load opens the workflow it names with `OpenWorkflowRequest`, which
returns a workflow already open, such as an editor tab, as it is, unsaved edits included, so
Nuke and the editor act on one graph. A workflow the host opened is closed before it is loaded
again, so the reload reopens it from its file. The next load closes the host's previous workflow
only if the host opened it. The parameters every verb reports and accepts come from
`GetWorkflowShapeRequest` on the loaded graph rather than the registry, whose shape is the one
last saved. The execution bridge drops events emitted by any other open workflow, so an
editor run in another tab never reaches the host as a verdict on its own graph.

The engine has no load-and-describe entry point. Loading uses three engine requests plus one per declared parameter: `ListAllWorkflowsRequest` checks the id is registered, `OpenWorkflowRequest` opens the graph, `GetWorkflowShapeRequest` reads its parameters as the graph stands, and values require one `GetParameterValueRequest` each. A `file_path` adds `ImportWorkflowRequest`, which registers an unseen file, a host with a workflow loaded adds two to check that it isn't running, and reloading the host's own workflow adds `CloseWorkflowRequest`.

The reply carries four fields rather than two: `inputs` and `outputs` are exactly
`describe_workflow`'s parameter lists, and `input_values` and `output_values` are exactly
`NukeGetParameterValuesRequest`'s maps. No new shape, and no field with two meanings. A
parameter's declaration and its current value have different lifetimes, so folding a value
into a descriptor would make `default_value` and `value` look like variants of one thing.

`workflow_id` or `file_path`, never both, since they can name different workflows and guessing
is worse than refusing. A `file_path` is imported and registered first, so a host can hand
over a file an artist picked and learn the resulting id from the reply.

Every check this verb makes itself happens before the engine is touched, including reading the
registry to reject an unknown id, so a request refused on its own arguments leaves the loaded
graph intact. A `file_path` is imported and registered before those checks run, so a refusal
there can leave a registry entry behind, never a different graph. The new workflow is opened
before the previous one is closed, so a workflow that fails inside its own file leaves the
previous one loaded too. The exception is a reload of the host's own workflow, which closes it
first so the open builds a fresh copy. If that open fails nothing is loaded, and only that
failure carries `engine_state_cleared: true`.

### 3. Execute workflows

`NukeListWorkflowsRequest` (with `runnable_only` and `templates_only`) and `NukeDescribeWorkflowRequest` for
discovery, `NukeLoadWorkflowRequest` to put one in the engine, then
`NukeExecuteWorkflowRequest`, with `NukeGetExecutionStateRequest` and
`NukeCancelExecutionRequest` against the engine.

No execution identifier. The engine threads none through its execution events, so
any id minted here could not be correlated with the notifications that follow; attributing
events to "whatever started most recently" is silently wrong as soon as anything else
drives the engine, including the editor. An identifier can be added when engine events carry one.

What makes that survivable is refusing to start a second run while one is in progress.
Without the guard, a host could not tell which run any following notification described, or
which one a cancel would stop. `NukeLoadWorkflowRequest` refuses mid-run for the same reason
and a stronger one: it would replace the workflow the run belongs to. Engine flow state leaves gaps during
execute preflight and before the engine reports the flow running, so `flow_run` reserves the slot
before execute's first await and holds it until the run's verdict is published.

The engine's `StartFlowRequest` resolves only when the flow ends, so execute detaches it and
replies at kickoff. Progress uses the notification stream.
`run_outcome` collapses the engine's terminal events into one `NukeExecutionStateEvent`
(`succeeded`, `failed`, or `cancelled`), published once the start answers. A host run that
resolved none of the workflow's declared output nodes is `failed`, since the engine reports a
control chain that stops early as a clean finish. The engine answers the
start mid-cancel, before it reports the cancel, so the run also waits on any cancel this API
sent.

Five engine requests plus one per input forwarded to the engine, plus one when
`unresolve_first` is set, and none of them loads.
`SetParameterValueRequest` applies each declared input to the loaded start node and
`StartFlowRequest` executes, so running a workflow does not rebuild the graph whose knobs a host
has just been setting. The rest is preflight: whether the loaded workflow is running, what it
declares, and which flow to start.

Only a forwarded input can be rejected by the engine. A malformed node and a pair outside the
allow-list are both turned away before any request, so they cost nothing; a declared pair is
forwarded before its outcome is known, so an input the engine refuses has already cost its
request.

`workflow_id` is optional. Empty runs whatever the host loaded. Set, it must be the loaded
workflow, and a mismatch is
refused: honouring it would put loading back inside execute, and ignoring it would run a
workflow the host did not ask for while reporting success. A host that tracks what it loaded
should send it, because that turns a graph swapped out from under it into a refusal.

`unresolve_first` is how a host re-runs a graph it did not change. Control flow unresolves each
control node as it enters it, but a resolved data node is reused, so a second run of the same
inputs hands back the previous run's values from every generative node feeding the chain. Editor
users work around that by editing a prompt to dirty a node; a host has no knob to nudge, so it
sends `UnresolveFlowRequest` for the top-level flow before starting. Opt-in rather than the
default because unresolving discards every cached node in the flow, and a host that set one input
should pay for that subgraph only, which setting the parameter already arranged. A refused
unresolve fails the request rather than starting a run whose outputs would be the previous run's.
`tests/integration/test_execution_rerun.py` pins both halves against a real engine in-process.

`NukeExecuteWorkflowResultSuccess` reports `applied_inputs` and `rejected_inputs`, because a
silently dropped input is worse than a failed execution: the workflow produces plausible
output from the wrong values. Inputs are checked against the parameters `describe_workflow`
declared before they reach the engine, which would otherwise set a parameter on any node in
the loaded graph for a caller this transport never authenticated.

By the same rule, inputs sent to a loaded graph that declares no input parameters are refused
rather than rejected one by one. A graph with no Start Flow or End Flow node declares none.
Rejecting each input there would report the host's own parameter names back at it as if they
were wrong, while the run went ahead on the author's values. The refusal doesn't fire when no
inputs were sent, because then there is nothing to check against the allow-list.

`NukeDescribeWorkflowRequest` carries each parameter's `is_list`, `default_value`, `choices`,
`tooltip`, `settable`, and `hidden` alongside its type. The default is the value a reset-to-default
sends, in the same shape as a descriptor's `value`, with macros resolved. `choices` is what an
`Enumeration_Knob` offers.

`choices` carries the values, and nothing carries whether the engine enforces them. The `Options`
trait can repopulate a dropdown at run time while the value the graph holds stays as it was, so a
value outside `choices` is reachable no matter what this layer promised, and a host has to tolerate
one. A flag saying "closed" would be a promise this protocol cannot keep.

### 4. Read and set declared parameter values

`NukeGetExecutionStateRequest` answers exactly one question: is the engine running, and
which nodes are involved. `NukeGetParameterValuesRequest` answers a different one: what does
every declared start-flow or end-flow parameter currently hold. Each verb has one meaning,
and a host reads every input-side parameter as readily as every output-side one.

`sections` selects `"inputs"`, `"outputs"`, or both (the default, when the list is empty),
so a host reads a start node's parameters, an end node's parameters, or everything in one
call instead of one `GetParameterValueRequest` per parameter. `requested_sections` echoes what
was actually read, so a host can tell a section it did not ask for from a section that came
back empty. `unavailable` reports, rather than silently omits, any declared parameter the engine
would not answer for or whose value has no host form, because an absent entry and an empty one
mean different things when a host is deciding what to show on a knob.

Answered by one engine request per declared parameter rather than the engine's own
`GetAllNodeInfoRequest`, which batches a node's info into one call but keys its parameter
values by internal element id, hands artifacts back display-serialized, and drops any
parameter whose value is `None`. See `parameter_values.py` for the full comparison.

The reading itself lives in `parameter_values.py`, shared with `NukeLoadWorkflowRequest`, so
the values a host is handed at load and the values it reads back later cannot disagree, and
neither can how an unreadable parameter is reported.

`NukeSetParameterValuesRequest` is the write half, for a host that wants to stay live with the
engine as an artist edits a knob rather than only diverging locally until the next
`NukeExecuteWorkflowRequest`. Loaded-state-addressed like the read verb, so it takes no
`workflow_id` either. It takes the same `{node: {parameter: value}}` shape
`NukeExecuteWorkflowRequest.inputs` does, checks it against the same allow-list, built from
`shape.input_parameter_types`, and reports `applied_inputs`/`rejected_inputs` with the same
wording, so a rejection reads the same way whether a host got it from setting a value live or
from starting a run. `parameter_values.unaddressable_inputs_reason` and
`parameter_values.apply_inputs` are the two functions that make that sharing real rather than
two copies of the same allow-list drifting apart; `handlers/execution.py` and
`handlers/values.py` each supply only their own `attempted` text, failure type, and, if they
have one, the one sentence naming an alternative when their own inputs turn out to be
unaddressable. Execute has one: running the graph as it stands needs no inputs at all.
`NukeSetParameterValuesRequest` does not, and leaves `no_inputs_remedy` unset rather than
naming a remedy this same verb refuses.

A request with no pair to act on and nothing to reject is refused outright, since setting
values is all this verb does: unlike execute, where no inputs still means "run the graph as it
stands," nothing to set is nothing to do. That covers an empty `inputs` and one where every
named node maps to an empty parameter dict, such as `{"Start Flow": {}}`; either would
otherwise reach `apply_inputs` and come back a trivial success indistinguishable from a real
one, with nothing applied and nothing rejected. It is also refused while the engine is
executing, the same guard `NukeLoadWorkflowRequest` and `NukeExecuteWorkflowRequest` apply for
a related reason: the engine's own scheduler decides when a node's parameter is actually read,
so a value set mid-run cannot be told apart from one that lands before the node that consumes
it or one that lands after, and answering as if it landed in time would be a claim this layer
cannot verify. A host that wants to stay live with the engine sets values between runs;
`NukeCancelExecutionRequest` is the way out of a run in progress. Both refusals report the
loaded workflow's id, so a host reading `NukeSetParameterValuesResultFailure.workflow_id` can
tell a busy or empty-request refusal against a loaded graph apart from one where nothing is
loaded at all.

### 5. Node execution changes

Five engine execution events collapse into four states (`unresolved`, `running`,
`resolved`, `failed`) delivered as `NukeNodeStateEvent`, so the engine can add a sixth event
type without the host learning anything.

`NukeExecutionNodesEvent` forwards the engine's node lists for progress tracking. The first
non-empty list describes the top-level flow. Later lists describe subflows, but contain no
flow identifier. An empty list marks top-level completion.

Lists contain declared nodes, including nodes on untaken branches. A flow whose start is also
its end emits no non-empty list. Events arrive well before `NukeExecuteWorkflowRequest`
returns, so subscribe before executing. If an event is missed while a run is live,
`NukeGetExecutionStateResultSuccess.involved_nodes` provides the top-level list.

### 6. Parameter value changes

`NukeParameterValueEvent` carries a **normalized descriptor**, not a raw engine value.
The same normalizer that types parameters in `describe_workflow` shapes every live update, so
a host has one value format rather than two.

### 7. Projects

Workflows are registered per workspace, and the current project selects the workspace. `NukeListProjectsRequest`, `NukeGetCurrentProjectRequest`, `NukeSetCurrentProjectRequest`, and `NukeDescribeProjectRequest` wrap the engine's project surface (`retained_mode/events/project_events.py`, handled in `retained_mode/managers/project_manager.py`).

`ProjectTemplate` is a pydantic model with dozens of fields, `ProjectValidationInfo` and
`ProjectTemplateInfo` are engine dataclasses, and `ProjectInfo` additionally carries parsed
macro caches. None of them cross the boundary; every field a host reads is a named primitive,
exactly the way `shape.declared_parameters` narrows a parameter dict.
Project ids are opaque the same way workflow ids are: `NukeListProjectsRequest` hands one
back, a host feeds it to
`NukeSetCurrentProjectRequest` or `NukeDescribeProjectRequest`, and it is never parsed or
constructed. `NukeSetCurrentProjectRequest.project_id: None` asks for the system defaults,
mirroring the engine's own `SetCurrentProjectRequest` exactly rather than inventing a
sentinel string a host would have to know about.

`NukeListProjectsRequest` folds the engine's separate `successfully_loaded` and
`failed_to_load` lists into one, the way `NukeListWorkflowsRequest` reports every workflow
with a single `runnable` flag rather than two lists a host must merge itself. It also folds
two unrelated engine mechanisms, a validation failure and an engine-version incompatibility
declared in a project's adjacent config, into one `available` flag and a human-readable
`unavailable_reason`, because a host disabling a menu entry does not need to know which
mechanism fired.

`NukeSetCurrentProjectRequest` refuses while the engine is executing, with the same wording
`NukeExecuteWorkflowRequest`'s running-guard uses: reloading libraries out from under a live
run is worse than refusing outright, because the very library driving the run could be torn
down and rebuilt mid-flight.

**A successful switch is a hazard to the host's own connection, always, not only when its
`workspace_changed` field is true.** The engine reloads every library, this one included,
whenever the target project's library-affecting config (which libraries to register or
download, the required engine version, or the resolved libraries directory) differs from
the outgoing project's, and that decision is made independently of whether the workspace
directory changed. `workspace_changed` is computed here by reading the engine's live workspace directory
(`GetWorkspaceRequest`) before and after the switch, not by resolving either project's id
through the same offline previewer `NukeDescribeProjectRequest` uses: that resolver answers
none for any id with no readable project file on disk, which includes the system-defaults
sentinel, so comparing resolved paths around a switch onto or off of system defaults would
report a change whenever none happened. `workspace_changed` answers only "did workflows get
re-registered against a new workspace," never "did libraries reload." A reload tears down this library's request handlers and its outbound
event bridge and rebuilds both (`before_library_unregistered` in
`nuke_nodes/nuke_library_advanced.py`), so a host must send `NukeConnectRequest` again and
re-run `NukeListWorkflowsRequest`/`NukeDescribeWorkflowRequest` after every successful
switch, unconditionally. The reply to the switch itself is unaffected by any of this: the
engine performs the reload synchronously while handling the request, before the reply is
built, so the reply reaches the host regardless. If the target project's workspace does not
configure this library at all, the reload removes this library's verbs entirely, and every
request after that, including the reconnect, fails at the engine's own dispatch layer with
an error this layer never shaped, because it no longer owns the verb table to shape one.

All of that is read from the engine's project manager rather than pinned by a test here: this
handler sends `SetCurrentProjectRequest` and compares the engine's live workspace directory
around it, and nothing else. Reconnecting unconditionally is what makes a host correct whether
or not the reload details hold.

### Push, with a recovery path

Notifications are real pushes, not polling: the bridge subscribes in-process, translates,
and `put_event(AppEvent(...))` reaches every connection subscribed to `event_topic`. Three
limits shape how a plugin must use it.

- **Fire and forget.** The Rust fan-out drops send errors on the floor. No acks, no
  backpressure, no delivery guarantee.
- **No replay.** There is no buffer or backlog, so a plugin that connects mid-execution or drops
  its connection has permanently missed those events.
- **Topic routing is not filtering.** `event_topic` is the engine's default response topic,
  shared with the editor and every other library, so a plugin filters on `request_id` and
  `payload_type` as well as subscribing. Replies are isolated: a host picks its own
  `response_topic` and only its subscribers see those.
- **Notifications begin at connect.** The bridge installs on the first `NukeConnectRequest`,
  not at library load, so an engine no host has spoken to pays nothing for a feed nobody
  reads. A host that skips connect gets replies and no events.

The transport a plugin uses is `websocket_direct`, not `local_socket`, and the slow-reader
hazard is why. `local_socket` writes to its clients serially under one lock, so a client that
stops reading long enough to fill its socket buffer is dropped on the first write error and
receives nothing further, replies included, while its read side stays open. Observed by hand
while running the smoke tests, and asserted by no test: a single-threaded client that paused
between requests hit a 60 second reply timeout on a healthy socket, and a wedged client also
delays delivery to the editor. `websocket_direct` gives each connection its own unbounded
queue and writer task, so a slow reader costs engine memory instead of frames and stalls
nobody. A plugin still reads on a dedicated thread that never blocks.

`NukeGetExecutionStateRequest` and `NukeGetParameterValuesRequest` together are the recovery
path: a reconnecting host that missed every notification reads what is running from the
first and what every declared parameter currently holds from the second. Both read straight from
the engine on every call, holding no cache, which is why neither can drift from the
engine's own view. The first also carries the last run's verdict as `last_outcome`, the one
piece of state the library holds, because the engine keeps no record of how a run ended.

**Outputs have exactly one meaning:** the parameters `NukeDescribeWorkflowRequest` declared.
The engine's terminal event reports values for whichever node control flow ended on, which
is often not a declared output node, so `NukeExecutionStateEvent` carries only
`terminal_node` and never outputs. Reading values in that callback would also violate the
engine's instruction that execution event listeners stay cheap and non-blocking.

## Value contract

Closed set, eight members: `GTImage`, `GTMovie`, `GTFile`, `GTText`, `GTInt`, `GTFloat`,
`GTBool`, and `GTUnknown` for a declared type with no knob.

```json
{"value_type": "GTImage",
 "value": {"path": "/proj/outputs/frame_####.png", "format": "png", "first": 1001, "last": 1002},
 "engine_type": "Sequence"}
```

The engine expresses "an image" in at least six shapes, and the artifact vocabulary
belongs to the griptape SDK, which adds and reshapes classes on its own release cadence. Some
types the Nuke library already consumes are not in the SDK at all: `ThreeDUrlArtifact`,
`GLTFUrlArtifact`, and `ImageSequenceArtifact`, the last being really
`ListArtifact[ImageUrlArtifact]`. `ImageUrlArtifact`, `VideoUrlArtifact`,
`BlobArtifact`, and `GenericArtifact` are structurally identical, all carrying a single
`value`, so the class name is the only discriminator. It comes from the engine codec's `$type`
tag, so a library's dataclass is identified the same way as a griptape artifact. One table maps
each known class to its host type and the field that holds its path; an unknown class reads
`value`.

Representative shapes:

```
GTImage    <- ImageUrlArtifact, saved path                 {path, format}
GTImage    <- Sequence                                     {path: ".../frame_####.png", first, last}
GTImage    <- list[ImageUrlArtifact]                       [{path, format}, ...]
GTMovie    <- VideoUrlArtifact                             {path, format}
GTImage    <- bare string, absolute path                   {path, format}
GTText     <- bare string, prose                           "..."
GTInt      <- list[int]                                    [42, 43]
GTImage    <- GenericArtifact wrapping a jpg path          {path, format}
GTImage    <- EXRPartArtifact (openexr library)            {path: its file_path, format}
GTImage    <- macro, project outputs dir                   {path, format}
GTImage    <- macro with sequence slot                     {path: ".../render.####.exr", ...}
GTImage    <- unset ImageUrlArtifact                       null
unavailable <- URL on a media parameter, unsaved bytes, unresolved template
```

Rules:

- **Moves no bytes.** No downloads, no copies, no header sniffing. The engine writes
  wherever it writes; this layer makes the shape predictable.
- **One field.** `value` holds a scalar or a media entry, or an array of them for a list
  parameter. A host reads every type the same way.
- **A sequence is one entry.** A `Sequence` reports its `####` pattern and frame range, the
  form a Read node takes, rather than a path per frame. Setting one rescans that pattern
  through `ScanSequencesRequest`, since a host holds no `Sequence` to send back.
- **Cardinality is declared.** Describe's `is_list` comes from the declared type, and a value's
  shape follows it, so a host knows the shape before a value arrives. Only a wildcard (`any`)
  lets the value decide.
- **Local paths only.** A URL on a media parameter, bytes the engine never saved, and a template
  that did not resolve have no host form in this version. The parameter is reported in
  `unavailable` with a reason rather than guessed at.
- **Does perform pure resolution.** Project macros resolve through
  `GetPathForMacroRequest`, which has no disk writes.
- **Never guesses a format.** Unknown is `null`.
- **A path's extension outranks the declared type, except `GTImage` and `GTMovie`.** Those
  two keep their declared type. Any other declared type holding a path, including `GTText`,
  `GTFile`, and an artifact class this version does not map, classifies from the extension: a
  `str` parameter holding `plate.exr` describes as `GTImage`.
- **Pathless is never media.** An unset value keeps its declared type with a `null` value, and a
  string that is not a path is `GTText`, so `GTImage`, `GTMovie`, and `GTFile` always carry a
  path.
- **Int and float are separate types**, because Nuke's Int_Knob and Double_Knob are separate
  knobs and a knob built from "a number" is neither. A `float` declaration outranks a whole
  number sitting in it, so a knob built from `type` survives the next value; an `int`
  declaration does not outrank a real float value, which would be truncated silently.
- **`engine_type` is diagnostic only** and must never be branched on.

## Versioning

`PROTOCOL_VERSION` is one integer, bumped only by a breaking change.

These rules are in force: version 1's [contract snapshot](#contract-snapshot) is recorded.
Version 2 changes what a load replaces, a change of meaning, so it is a new version rather than an
edit to version 1. The negotiated version is kept on the host claim, and `handlers/load.py` is the
one place that reads it.

Free: adding a field, mapping a new engine artifact class onto an existing host type,
adding a verb or notification type. **Verified**: an unknown request field is ignored, so
additive change safety is real rather than aspirational.

Bumps: removing or renaming a verb, event, field, or host type, or changing the meaning of
one.

`SUPPORTED_PROTOCOL_VERSIONS` is the support window. Studios keep plugin binaries in
service for years, so entries leave on a stated schedule.

### Contract snapshot

Version 1's snapshot is `tests/unit/fixtures/host_api_contract_v1.json`, read by `tests/unit/contract_surface.py` from `main` at 2ba4b87, before version 2. It records observable names, fields, requiredness, enum members, and descriptor keys, and `tests/unit/test_contract_snapshot.py` asserts the frozen surface remains a subset of the current surface:

| Change | Result |
|---|---|
| Add a verb, notification, or field | passes, no version bump |
| Add a value type | passes the subset check, but the policy is a bump: a host switches on a closed set, so a new member is a case an old plugin has no branch for |
| Remove or rename any of them | **fails** |
| Make an optional field required | **fails** |
| Drop a version from the support window | **fails** |

Record the snapshot once; overwriting it would erase the compatibility baseline.

Without that guard, a rename propagated through the tests can leave the suite green.

### Uncovered compatibility risks

- **Semantic drift.** Nothing detects a field that keeps its name and changes meaning. If
  `terminal_node` started reporting the declared output node instead of the node control
  flow ended on, every test passes and plugin behaviour silently changes.
- **Engine semantic drift.** Shape drift is caught, because the unit tests construct real
  engine payloads like `ControlFlowResolvedEvent(end_node_name=...)` and fail if a field is
  renamed. Meaning changes are not.
- **Host-side tolerance.** Additive safety is verified inbound: an unknown request field is
  ignored. The outbound direction depends on the plugin's JSON parser ignoring unknown
  result fields, which cannot be tested from here and must be a plugin review requirement.
- **No replayed wire frames.** The snapshot pins names and shapes, not a recorded byte
  stream deserialized through `EventRequest.from_dict`. That would additionally catch
  serialization-level regressions in the engine's own event plumbing.
- **The support window is a list, not a policy.** Dropping v1 fails the test, but nothing
  encodes how long a version must stay supported. That remains a human decision.

## Engine constraints

1. **Library-internal top-level packages are process-global.** The first library to
    import a given package name owns it for the process lifetime; a later copy silently
    runs the first copy's code. Hence the distinctive `nuke_host_api` name. Two protocol
    versions therefore **cannot** ship as sibling libraries sharing an internal package.
    If the support window ever needs two live implementations they must be separate
    modules inside one library.

2. **`get_request_handlers()` is singleton per request type engine-wide.** Exactly one
    library may own each verb, so two copies of this package cannot both load. It is also
    **orchestrator-process only**: a worker-mode library's handlers are not forwarded and
    requests fail with "No manager found".

3. **Execution event listeners are not cleaned up for you.** The engine deregisters
    request handlers on unload but not execution event listeners. Without
    `before_library_unregistered` calling `execution_bridge.uninstall()`, a reload leaves
    the old bridge subscribed and a host receives every notification twice, then three
    times. Observed by hand, and asserted by no test: notification counts were an exact 3x
    multiple of a single-bridge run with three copies loaded. After wiring teardown, counts are
    stable across repeated runs.

    The subscription is also engine-global: listeners are keyed by event type, not by
    library or node, so an installed bridge translates and re-emits for every workflow the
    engine runs, including ones with no Nuke nodes driven from the editor. Hence installing
    on first connect rather than at load. Latching on without ever counting back down is
    deliberate, because the transport gives Python no disconnect signal; an idle timeout
    would tear the feed down exactly when a host sits quietly waiting on a long render.

4. **`broadcast_app_event` does not reach a host.** It only notifies in-process
    listeners. `put_event(AppEvent(payload=...))` is the path that reaches IPC.

5. **Result shapes vary in type, not key.** `workflow_shape` can be a
    JSON string or null.

6. **A library with zero nodes fails to load** with "no nodes were loaded". Not an issue
    here, since this library already ships nodes.

7. **FAILURE state is sticky by library name** and `UnloadLibraryFromRegistryRequest`
    does not clear it, so a library that failed to register once needs an engine restart
    before it can be registered again.

8. **The engine cannot express colorimetry.** It reports `color_space`
    (`image_artifact_provider.py:37`), but the values come from a PIL mode map: `RGB`,
    `RGBA`, `Grayscale`, `CMYK`. That is channel layout, not a transfer function, so
    nothing can say whether pixels are sRGB or scene-linear. Nuke works scene-linear, so
    untagged 8-bit output is silently wrong and reads as a tool bug.
    A media entry has no colorspace field yet. When the engine can report one, it belongs on
    each entry, since a batch can mix colorspaces.

9. **Two brace systems share one syntax.** Directory macros (`{outputs}`) and workflow
    variables (`{MY_VAR}`) are syntactically identical, and only name resolution separates
    them. Substitution normally runs during `aprocess()` but can be disabled per-parameter
    or engine-wide, so a `"{" in value` test cannot tell a resolvable path from a leftover
    variable. A template that does not resolve is reported in `unavailable`, never as a path.

10. **Nuke inverts the engine's own warning about sequence patterns.**
    `RENDER_SEQUENCE_PATTERN` is documented as presentation-only, "NOT a valid filesystem
    path ... must not be opened". For a Nuke Read node that form is the *operationally
    correct* one, since Nuke expands the padding itself. So an unfilled slot is rendered as
    `####` in the entry's path: safe for a Read knob, not for `open()`. The alternatives were
    both wrong for Nuke, since `FAIL` rejects every sequence and resolving to one frame
    loses the range.

## Known gaps

- **Audio lands in `GTFile`.** v1 covers images and movies. Promoting it to `GTAudio` is a
  version bump, so decide deliberately rather than by omission.
- **No execution identity.** The engine carries no execution id through its
  execution events, so nothing here can correlate concurrent executions. This layer
  deliberately does not paper over it with local state; the fix belongs in the engine.
  Serial execution is enforced instead: a second `NukeExecuteWorkflowRequest` is refused
  while a run is in progress.
- **`NukeCancelExecutionRequest` cancels whatever is running**, because the engine offers
  no way to name a specific execution. Correct while executions are serial, wrong the
  moment they are not. This is the concrete cost of the missing engine-side execution id.
- **Registry entries can be stale.** `NukeListWorkflowsRequest` checks that a workflow's
  file still exists, because the registry keeps entries for deleted files and its own
  `is_saved` flag stays true for them.
- **`library_provided` is only as honest as the workflow file.** The engine reads
  `is_griptape_provided` from a library template's own header and records no providing
  library, so a file can claim it. `library_name` is derived here instead, by matching the
  file against each registered library's `workflows` list and workflow nodes, and a file
  that claims `is_griptape_provided` without any library listing it reports `""`.
- **Parameter metadata exposes only `default_value`, `choices`, `tooltip`, `settable`, and
  `hidden`.**
  The engine also carries slider ranges (`range_slider`, `step`), multi-select dropdowns
  (`multi_options`), `multiline`, and `hide_property` in `ui_options`. Passing that dict through raw
  would bind plugin authors to editor vocabulary, so a Nuke knob's metadata must be narrowed into
  named fields. Such fields require no version bump. Multi-select parameters report no choices, and
  neither `hide_property` nor a hidden parameter group sets `hidden`: a group's own flag lives on an
  element the shape does not emit, so this layer cannot see it.
- **A host addresses inputs by node name.** Node names are editable in the canvas, so
  renaming a start node breaks a host's saved knob mapping. Re-describing on connect is the
  only mitigation.
- **A stuck node locks a host out.** `flow_is_running` is true while the engine reports any
  resolving or control node, and both execute and load refuse while it is. A node that never
  returns, a Nuke subprocess that hangs, leaves that state set and every later execute and load
  refused. The escape is `NukeCancelExecutionRequest`, and whether cancel actually clears a node
  wedged inside `process()` is unverified. If it does not, only an engine restart recovers.
- **Loading switches the host's workflow, and nothing but a host's own UI guards it.**
  `NukeLoadWorkflowRequest` closes, or reopens from its file, the host's previous workflow if the
  host opened it, with any edits an editor user made to it there, even in a tab opened after the
  host's load. The engine
  doesn't yet report who has a workflow open or whether it has unsaved changes
  (griptape-ai/griptape-nodes-engine#6378). A workflow an editor user had open first is left
  open. A host should confirm with the artist before sending it.
- **One workflow per host.** The engine can hold several open, but this layer tracks only the
  one the host loaded last, so a second Nuke node's load replaces the first's.
- **`websocket_direct` ships disabled.** Every machine needs a config edit, and the host needs the
  engine access token, before a plugin can reach an engine. Worth an engine-side default.
- **`NukeGetParameterValuesRequest` and `NukeLoadWorkflowRequest` cost one engine request per
  declared parameter, with no transport-level batching in this layer.** A workflow's declared
  surface is knobs, not hundreds of them, so the cost has not mattered in practice. If it ever
  does, the fix is the engine's own `EventRequestBatch` wire envelope (`INTEGRATION.md`, Frame
  formats), which packs many host verb frames into one WebSocket message; it is a transport
  optimization a host applies itself, not something a handler can opt into on a host's behalf.
- **A project switch cannot say whether it reloaded libraries.** The engine's own
  `SetCurrentProjectRequest` exposes `workspace_changed` (whether workflows were
  re-registered against a new workspace) but no field for whether libraries were reloaded,
  which is gated on a separate, unexposed signal: whether the target project's
  library-affecting config differs from the outgoing project's. `NukeSetCurrentProjectRequest`
  therefore documents that a host must reconnect after every successful switch,
  unconditionally, rather than only when `workspace_changed` is true.
