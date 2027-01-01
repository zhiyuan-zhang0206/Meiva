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
Before opening a managed thread, the adapter asks the app server for the
effective configuration in the workspace. This lets Codex resolve user and
project settings itself and disable just the entries that point to the Host's
Bridge endpoints.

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
| `turns.py` | what a message means and what a settled turn is: `inbound`, `item`, `error_report`, `TurnRecord`, `settle` |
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

`deliver()` submits one RPC at a time in batch order. Each input selects
`turn/start` when the thread is idle or `turn/steer(expectedTurnId)` when an eligible
turn is running. An autonomous turn can take a steer. An interrupt in progress can
make the current turn ineligible. Each refusal concerns the input that encountered it,
and the next input resolves its own target. The explicit `-32600 no active turn to
steer` response confirms rejection. Other steer RPC failures raise.

Both requests carry the Meiva key as `clientUserMessageId`. Images go as
`image` data URLs, recorded against app-server 0.166.0. A successful RPC or a
matching opening user item establishes strong `InputReceived`. A parent
`item/completed` of a `userMessage` with that `clientId` establishes `InputInContext`
for its native turn. A turn that completes with an unconfirmed input reports
`InputLost` before `TurnCompleted`. The host can submit it again after proving absence from its
[rollout](rollout.md). Live completion carries the latest reply and aggregate usage for diagnostics.
Rollout rows supply the sequence of replies, tool activity and model calls. The desktop
Bridge passes its ordered historical replies to the shared settlement function.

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
whose completion never comes). A missing PID or unavailable before/after tree keeps
the session resident with `BackgroundWork.unverified` while the item is open. Observed
child threads still report confirmed work during this gap. A turn that ends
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
