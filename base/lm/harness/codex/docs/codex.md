# Codex app-server session bridge

`base/lm/harness/codex/` turns one `codex app-server` process into the
runtime's turn engine, alongside the Claude Agent SDK bridge. It is not an MCP client
and not a provider plugin: the app server runs the agent loop locally, so a turn
is a real agentic loop with tool calls, a resumable thread and a
subscription-backed quota.

**Codex has no ACP server.** No `acp` subcommand, `--acp` rejected, no protocol
symbols in the binary. The ACP packages in the ecosystem are third-party
adapters that lag the CLI, so the bridge speaks the app-server protocol
directly: the uniform surface is this adapter, not a shared wire protocol.

MCP servers a caller names (`CodexConfig.mcp_servers`) go in the `config` of `thread/start` and
`thread/resume`, one `mcp_servers.<name>` key each, so the user's own servers stay and nothing is on
the command line. A Host turn names the
[shared Chrome tools](../../../../../meiva_builtins/mcps/docs/chrome/chrome.md#one-shared-chrome).

## Three responsibilities

1. **Open the thread.** `CodexSession.start()` spawns `codex app-server --listen
   stdio://`, performs `initialize` + `initialized`, then `thread/start` — or
   `thread/resume` with the recorded thread id. A rejected `thread/resume` fails
   fast instead of silently starting a fresh thread. History reads use the
   rollout, and the bridge continues listening for live notifications and server
   requests.
2. **The handoff rides the first input.** The bridge puts the rendered
   sectioned document in front of the first input of a fresh thread; a resumed
   thread gets none. The handoff directs macOS Codex Computer Use to
   paste non-ASCII text and verify the field value. Native `typeText` can drop
   non-ASCII characters in a mixed-script input while plain-text
   paste preserves the full input.
3. **Map notifications back and persist the identity pair.** `events()` is the
   single outbound stream, and the registry writes `agent_id ↔ thread_id`. When
   `turn/start` returns the authoritative Codex `turn.id`, `CodexSession` binds
   the running turn to that id and discards any stale notification state from an
   earlier turn replayed during `thread/resume`.

## Modules

| Module | Owns |
|---|---|
| `session.py` | `CodexSession`, the shell: start / resume / close, ordered inbound queue, one event stream, approvals, interrupt, totals |
| `transport.py` | `StdioAppServer`, the shell of the child's pipes: spawn, write a line, read newline-delimited frames in 64 KiB chunks, correlate a reply |
| `frames.py` | the JSON-RPC wire: frames, the compact one-line encoding, what an inbound line is (`classify`), the reply-to-result rule, the two errors |
| `requests.py` | what the session sends (`initialize`, `thread/*`, `turn/start`, `turn/steer`, `turn/interrupt`) and the frame it answers a server request with |
| `operations.py` | operations outside a turn: the `thread/compact/start` request, pending-compaction state and process-tree gated background commands |
| `turns.py` | what a message means and what a settled turn is: `inbound`, `item`, `binding`, `error_report`, `unclaimed_text`, `TurnRecord`, `settle` |
| `mapping.py` | pure `ThreadItem` → event translation and single-pass `tokenUsage` → `Usage`/`ContextUsage` extraction |
| `config.py` | `CodexConfig` and the command line |
| `transport.py`/`session.py` | the explicit child environment (closed by the process owner); the adapter owns process framing and log redaction of the auth names |

`events.py`, `process.py` and `registry.py` are the shared harness
modules; this package does not restate them.

## Notification mapping

[[base/lm/harness/codex/docs/notification-mapping.md|The notification
mapping]] lists every app-server method the bridge reads and what each one
becomes; `turns.inbound` decides which of them is which, and a method the bridge
does not model maps to nothing because the runtime does not model it.

## Who a notification belongs to

[[base/lm/harness/codex/docs/attribution.md|Who an app-server
notification belongs to]]: the turn id the adapter binds, and why a name it never
bound has no owner.

## Execution policy

The sandbox the child runs in, and the approvals the bridge answers when a caller
turns them on, are [[base/lm/harness/codex/docs/execution-policy.md|Execution
policy]]: `danger-full-access` by default, with the approval path dormant unless a
caller opts into it.

## Configuration

| Field | Default | Reason |
|---|---|---|
| `model` | `None` | inherit the machine's `codex` config; pinning an id the account does not serve fails every turn |
| `service_tier` | `None` | optional Codex service tier id (e.g. fast / ultrafast); omitted when unset |
| `sandbox` | `danger-full-access` | the only sandbox that runs on Ubuntu 24.04 — see the [execution policy](execution-policy.md) node |
| `approval_policy` | `never` | headless: no prompt to park on |
| `approval_decision` | `accept` | only consulted when the policy produces requests |
| `binary` / `extra_args` | `codex` / `()` | the CLI on `PATH`; tests substitute a peer |
| `startup_timeout_seconds` | 120 | `initialize`/`thread/*` are local round trips; a wedged server is a fault |
| `cancel_settle_seconds` | 5 | reaping is milliseconds; 5s tolerates load without hiding a leak |
| `max_buffered_events` | 256 | thread-scoped notification limit during session opening; during a turn launch this limit only makes text deltas droppable |
| `MAX_FRAME_BYTES` (`transport.py`) | `256 MiB` | Full-history responses can carry an entire thread on a single stdout line (such a response is far larger than an ordinary line); `StdioAppServer` reads 64 KiB chunks into a `bytearray` without `StreamReader.readline()`'s separator limit while capping one frame at 256 MiB so an unterminated stream from a wedged child cannot grow memory without bound |

## Foreground input

`deliver()` first waits for a turn of ours that is still starting to become interruptible, then sends the
stable `turn/steer` RPC to the running turn (a turn the server began on its own counts), with
`expectedTurnId` set to that turn. When no turn runs and the session is idle it sends `turn/start`
instead; when a turn it cannot steer (being interrupted, or its id not yet known) is in the way, the
input is refused as `InputRejected`, never started beside it. Both requests carry the Meiva input key as
`clientUserMessageId`, and Codex rejects a steer whose turn is no longer active. Images go as
`image` data URLs (recorded against app-server 0.166.0 between text items, with the `userMessage` echo carrying
our `clientId`). The two
acknowledgements are separate events: the RPC response naming the expected turn is ACK 1
(`InputReceived`, strong), and `item/completed` of a `userMessage` whose `clientId` is the key is ACK 2
(`InputInContext`, attributed to the turn named by the notification). A turn that completes while a
steered input has no ACK 2 declares it `InputLost` before `TurnCompleted`. `-32600 no active turn to
steer`, a missing method and invalid params are `InputRejected` (the rest of the batch is refused with
it); any other RPC error raises. `clientUserMessageId` carries no replay guarantee, so a lost input may
be handed over again, and only after the host proves from the rollout that it is not there
(matching `item_completed.item.client_id`; the rollout format was observed on
app-server 0.166 and is not a published interface). The same file is the source of the agent's timeline, read from disk
when it is asked for ([what the rollout holds](rollout.md)).

A `turn/started` for a turn this session did not start, with `status: inProgress`, while none of ours runs,
is observed as a harness turn (`TurnStarted(origin=HARNESS, cause=UNKNOWN)`): its text, tools and usage are
attributed to it, it completes once, and an input delivered meanwhile is steered into it. Frames are attributed by
provider turn id, so a late command completion of an interrupted turn never lands on the next turn.
Details: [delivery](../../docs/delivery.md).

## Compaction and context usage

`CodexSession.compact()` sends `thread/compact/start` with `{"threadId": thread_id}`. The
empty response acknowledges the request; the compaction turn and its completed
`contextCompaction` item attribute to the pending compaction, emit `ContextCompacted` and
never open, settle or bill a harness turn. It returns only after that item and the
compaction turn complete, refuses with `CompactWhileRunningError` while a turn is active,
and raises `HarnessCompactError` on a rejection, failed turn, missing item or transport
exit. A server that answers the method as unknown (JSON-RPC `-32601`) is reported as
requiring `codex app-server 0.166.0 or later`, the version whose generated schema the
request is verified against.

Each `thread/tokenUsage/updated` notification for a turn this session owns emits
`ContextUsage(used_tokens=tokenUsage.last.totalTokens, window_tokens=tokenUsage.modelContextWindow)`.
`modelContextWindow` may be `null` in the schema and then stays `None`.
`CodexSession.context_usage()` returns the last emitted reading.

## Invariants

Adapter invariants are pinned by tests in `tests/`:

| # | Invariant | Test |
|---|---|---|
| 4 | interrupt ends the turn's foreground commands and leaves background commands and helpers alone | `test_cancel.py::test_interrupt_ends_the_command_the_turn_started`, `test_a_background_command_of_an_earlier_turn_is_left_running`, `test_the_app_servers_own_helpers_are_neither_waited_for_nor_ended` |
| 5 | a turn can finish after two quiet days | `test_cancel.py::test_default_turn_can_finish_after_two_quiet_days` |
| 6 | usage accumulates per turn | `test_session.py::test_usage_accumulates_across_turns` |
| 7 | a resume names the recorded thread and a rejected resume fails fast | `test_session.py::test_resume_uses_the_registry` |
| 8 | steering waits for a correlated execution receipt | `test_delivery.py` |

## Version pinning

The CLI versions the protocol. `codex app-server generate-json-schema --out DIR`
writes the installed binary's exact schema — generate it at build time and diff
it. 0.163.0 removed the legacy `newConversation` / `sendUserTurn` RPCs, so a
client written against older docs fails outright.

Verified against `codex-cli 0.180.0`: **111** client methods, **88** server
notifications, and **10** server requests. The adapter uses the **stable surface
only**; the experimental surface is not adopted. `InitializeCapabilities` in
`0.180.0` supports `optOutNotificationMethods` to suppress exact notification
names on a connection; `initialize_request()` currently keeps `capabilities: {}`
because `turns.inbound` already ignores unmodeled methods cheaply and opting out
of specific methods requires live notification-volume evidence first.
`serviceTier` is passed on `thread/start`, `thread/resume`, and `turn/start`
only when `CodexConfig.service_tier` is non-empty.

See [Session environment](environment.md) for authentication filtering,
explicit environment inputs and construction/reconnect timing.

## Background commands

`unified_exec` commands outlive their turn while the app-server runs and die with it; the host keeps
an agent's app-server resident across turns for this reason. Codex 0.166.0 was recorded starting no
turn of its own when a background command or a child thread finished, and exiting at once on stdin
EOF, ending its commands.
`commands.py` follows `commandExecution` items (`agent` and `unifiedExecStartup` sources)
from `item/started` to `item/completed`; open ones count as pending background work only
while the process tree shows a descendant the app-server did not start with (the app-server does send
`item/completed` when a background command ends after its turn; the check covers an item
whose completion never comes). A turn that ends
interrupted or failed drops its open items (its interrupt ended them,
[what an interrupt stops](../../docs/harness.md#what-an-interrupt-stops)). See [background work](../../docs/background-work.md).

## Sub-agent threads

A child is a thread of the same app-server and an independent line of work: it outlives the
parent's turn, and the turn is not ours to end for it. A working child therefore holds the session.
`subagents.py` learns a child from its starter's `subAgentActivity` item (`started`) or `spawnAgent`
call (unless `agentsStates` already reports it finished, or its own end frame came first, which the
session remembers for the last 64 such threads). A child names its own children the same way, so the
list has every depth, each with its starter. It works until its `turn/completed`, a
`thread/status/changed` that is not `active`, an `error` that will not be retried, a `completed` or
`interrupted` activity item, or a `closeAgent` call; its `turn/started` or an `active` status reopens
it. A working child is `BackgroundKind.AGENT` work, so the idle TTL does not close the app-server it
lives in and the session record names it should the process go anyway. A Bridge also forwards a
child's `commandExecution` items, so a command it left in the background is listed under it.

The hold is bounded: every frame of a known child (including `item/completed`) restarts the
clock, and a child that sent no frame for `CHILD_SILENCE_SECONDS` (7,200 s) is taken as finished. The constant
errs long because releasing a working child kills it, while holding a dead one costs one idle process, and a
quiet child is only one inside a single model or tool call. Once the app-server is gone
(`_on_transport_closed`) the session reports no background work at all, so a dead process cannot keep a
runtime from being evicted; the record keeps what was pending for the lost-work note. See
[background work](../../docs/background-work.md).

The main timeline follows the parent thread. It retains the parent's own collaboration call and result and
the completion reports delivered into its conversation. The live child stream updates lifecycle state,
and timeline reads open the parent's rollout. See [rollout rows](rollout.md#rows).
