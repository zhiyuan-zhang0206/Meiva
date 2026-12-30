# Antigravity (agy) session bridge

The bridge drives one Google Antigravity CLI conversation through
[Agent Client Protocol v1](https://agentclientprotocol.com/protocol/v1/overview).
It requires `agy` 1.6.2 or later (aligned with `agy` 1.6.4). The minimum version
includes lossless mid-turn steering (first verified on 1.5.14), the native `agy usage`
subcommand (added in 1.5.22, headless `/dev/tty` and stray-conversation fixes through
1.6.2), and default lazy MCP loading in `agy acp` (1.5.26+).

## Conversation and delivery

`agy acp` exchanges newline-delimited JSON-RPC over stdio. The adapter sends
`initialize` and `session/new`, `session/load`, or `session/fork` (advertised in
`agentCapabilities.sessionCapabilities.fork` from `agy` 1.5.23, verified on `agy` 1.6.4). Client-configured MCP servers supplied through
`mcp_scopes` omit `_meta.antigravity.eagerMcpServers` so `agy acp` keeps its 1.5.26+
default lazy tool loading through `call_mcp_tool` instead of injecting every tool
schema into every prompt; note that any future `StdioMcpToolScope` relying on
`authorize` will need to account for `call_mcp_tool` wrapping rather than direct
tool names. The protocol ends history playback at the load response. The adapter queues
later frames, including while it reapplies the configured model and reasoning effort
with the combined model ID in `session/set_model` (CLI effort levels accepted by
`resolve_antigravity_cli_model`: `none`, `low`, `medium`, `high`, `xhigh`, `max`;
`none` and `max` stay out of `ANTIGRAVITY_UNCONDITIONAL_EFFORT_LEVELS` so catalog
resolution preserves non-Antigravity model stems such as `qwen3.8-max`). The first prompt after a
load verifies output against the newly recorded input row and planner rows.
This keeps late historical chunks outside the new prompt and allows the verified
planner counters to supply usage when its ACP result omits usage.
The component default is `gemini-4-neon-high` when the caller supplies no model.
A `-32602` answer to `session/set_model` (a model ID outside the CLI's catalogue)
raises `HarnessConfigurationError`; the host then halts the Agent until its
configuration changes ([availability](../../../../../mmhr/docs/agents/harness/availability.md#halting-on-a-refused-open)).

Each input is one `session/prompt` with ordered text and inline media blocks.
Verified against `agy` 1.6.4 `initialize`, the server advertises
`promptCapabilities: {"image": true, "audio": true, "embeddedContext": true}` (there is no
`video` capability flag; video and PDF travel as embedded `resource` blocks, while top-level
`type: "video"` blocks are silently ignored by `agy` 1.6.4). Exact ACP wire encodings:

- `TextBlock`: `{"type": "text", "text": "<control-chars-stripped>"}`
- `ImageBlock` (`promptCapabilities.image` not `false`): `{"type": "image", "mimeType": "<mime>", "data": "<base64>"}`
- `AudioBlock` (`promptCapabilities.audio === true`): `{"type": "audio", "mimeType": "<mime>", "data": "<base64>"}`
  (when `audio` is not advertised but `embeddedContext` is `true`, falls back to the embedded
  `resource` shape below, which `agy` 1.6.4 also accepts for `audio/*`)
- `VideoBlock` / `FileBlock` (`application/pdf`, `promptCapabilities.embeddedContext === true`):
  `{"type": "resource", "resource": {"uri": "<uri>", "mimeType": "<mime>", "blob": "<base64>"}}`
  (uses the block's `file://` URI when supplied, or a deterministic `urn:meiva:media:<sha256[:16]>` URI)

`agy` 1.6.4 validates base64, PDF (`%PDF-`/`%%EOF`), MP4/QuickTime (ISO BMFF), and WebM (EBML)
payloads up front and rejects decoded payloads above 20 MiB (`MAX_ACP_MEDIA_BYTES = 20 * 1024 * 1024`)
with JSON-RPC `-32602` (`"media exceeds 20MB limit"`). Capability negotiation (`PromptCapabilities`
+ `PromptCapabilities.negotiate`) keeps `image` enabled unless explicitly `false` and treats `audio` and
`embeddedContext` as strict opt-in (`is True`). When a server lacks the required capability or a
media block exceeds `MAX_ACP_MEDIA_BYTES`, blocks carrying a `uri` fall back to a `TextBlock` warning
naming the URI and MIME type (keeping `meiva-inputs.jsonl` hashing aligned with what `agy` records),
while media-only prompts without a fallback `uri` fail fast with `ValueError`. The input is
encoded before the turn holds anything of it, so such an input is rejected with the reason (a
steer is declined) and the CLI and its running turn go on.
In the Agent Host (`host_input.py`), Antigravity uses the existing conservative inline upload budget
(`MAX_IMAGE_BYTES` per file = 5 MiB; per-input total capped at `min(MAX_INPUT_IMAGE_BYTES,
MAX_BLOCK_BYTES * 3 // 8, MAX_SCAN_BYTES // 2)` = 2 MiB) and appends a workspace-path fallback note
for oversized eligible attachments so large videos or PDFs do not OOM ACP JSON-RPC stdio.
A steer sends another prompt within the foreground turn. On 1.5.14 the previous
request can return `end_turn` immediately while its command keeps running. The
latest request governs the foreground turn boundary. Earlier replies contribute
delivery and usage evidence. A reply from another process generation or a
request outside the current turn cannot end the current turn.
When the host reads the record back, one of our inputs joins only an open turn
that one of our inputs opened. A turn opened by any other input (typed into the
CLI, or bound to a key the host no longer knows) takes no steer, so our next
input opens its own turn.

A model call can fail with an error the CLI does not retry, such as a used-up
quota, an unsupported region or an unknown model. On 1.6.3 the CLI then answers
`end_turn`, streams the error as reply text, and writes no transcript row for it.
Only the conversation's steps hold the error. So when the latest request returns
`end_turn`, the adapter reads the steps from the first one since the latest input
that the transcript does not hold (`GetCascadeTrajectorySteps`), unless the
transcript holds a final reply to that input. A reply can reach the transcript
after later steps, so the last row is not a safe start. If the last of these steps is an error and none is a model reply,
the turn fails with the CLI's own `shortError`. A model reply among them means
that the CLI retried the error, or that the prompt was answered and a background
run failed after it. An input of the failed turn that the transcript does not hold is reported
lost after the fault, so the host offers it again. If the steps cannot be read,
the stop is handled as a normal one.

A write emits a weak receipt. ACP has no durable client input ID and the
prompt carries nothing but the input's own text and images. The adapter keeps
the binding outside the prompt, in `logs/meiva-inputs.jsonl` beside the
transcript (guarded by `meiva-inputs.lock`). Before the prompt is written,
`prompt_blocks` strips non-whitespace C0/DEL control bytes (`\x00-\x08`,
`\x0b`, `\x0c`, `\x0e-\x1f`, `\x7f`; tab, LF and CR are preserved) because the
CLI drops control bytes (observed with U+0008 backspace) when recording
`USER_INPUT`. It then appends a `sent` line with the input key, the
transcript's last complete line boundary (`min_offset`), the SHA-256 of the
prompt's text blocks joined with no separator and stripped, the `image_count`,
and the total `media_count` (`image`, `audio`, and `resource` blocks; legacy ledger
rows carrying only `image_count` remain valid and fall back to `image_count`); a host
that dies right after the write has still recorded it. An entry ends with a newline: a last line
without one was cut off by a crash or a full disk, so readers skip it and the next write replaces it. The CLI
writes a `USER_INPUT` row whose request holds the same joined text, so the earliest row at or after `min_offset` that
no other input has taken and whose whole request text hashes to the same digest
(a media-only input also compares its `media` count) is a projection candidate
for that input. Equal texts sent in a row take their rows one to one in file
order. The writer appends each association as a `bound` line with its input key,
exact byte offset and a digest of the provider row. Readers resolve a bound
input only at its recorded offset when the row digest matches; a rewritten
record is not repaired or searched for an older association. When the session
rejects or loses an unbound input, a `dropped` line retires its place ahead of
later identical text. Matches are limited to inputs sent within the last 4 MiB
of the transcript. The reader consults the ledger when a `USER_INPUT` row could
match an unbound input. A reader that finds a `sent` line with no `bound` line
(a host that died in between) resolves it the same way for display. The
associated text is a projection hint. A non-cancelled result confirms its
original ACP prompt request, and the latest result governs the foreground turn
boundary. Untagged user chunks can refresh projection. An older `USER_INPUT`
row with an explicit HTML comment containing the input-key digest still names
that key. An input without delivery evidence has an unknown outcome if a write
may have started. A failed dispatch that never reached the write hands its keys
back to the inbox for requeueing. An earlier, potentially written prompt in the
same batch still resolves through its durable record evidence. When an exact
ACP result ends a prompt but its recorded output is still ambiguous, the turn
settles with the already attributed output and uncertain usage.
A `TextDelta` carries `agy_foreground_record` evidence only after an
ACP message chunk matches a native planner block attributed to the
current foreground input. The source must have a unique block location
among the matching planner rows and no competing background notice,
including rows in a later span. This proof
identifies the provider output. It does not confirm delivery of the input.
Application visibility must still be evaluated for that block.
Restored foreground text can be displayed from the record. Publication after
admission requires separate reply evidence or a verified record opening.

The transcript is the only proof that the model took an input, and it holds the
input before the output it led to. Output frames can wait for the row that names
their owner, so one read of the transcript can release several inputs and their
output together. The adapter releases them in the order of the transcript: an
input is acknowledged (`InputInContext`) right before the first output recorded
after it, and an input that joined a running turn after the output recorded
before it. Every read of the transcript during a turn goes through this one step.

## Interrupt and permission handling

`session/cancel` is a notification. The matching `cancelled` result confirms the
interrupt, closes outstanding foreground tool entries, and keeps the process
available for the next prompt. The adapter reports whether observed tool
processes settle. Prompt writes have a deadline, and cancel can proceed while
stdin is backpressured. A write failure or unconfirmed cancel retires the
process generation and starts owned-session cleanup immediately. An orderly
shutdown requests stdin EOF before signalling the process. Closing the
transport aborts stdin, closes stdout and
stderr, and joins the reader tasks. The process-tree cleanup checks process
identity and covers observed descendants and members of the CLI's private
POSIX session. Broken-generation cleanup also checks same-user processes that
retain the generation's unique inherited environment marker. On macOS the
same check can identify a detached child through an exact kernel pipe pair
with the retained ACP stdout or stderr reader. This covers system executables
whose process environment can omit the marker. The observer checks the owning
user and the process's creation time before signalling. Independent pipes are
outside this match. A residue fence prevents reopening while an observed
process still holds the generation.
Losing the process requires a new ACP handshake and `session/load` before
another prompt.

The client rejects `session/request_permission` with the offered rejection
option, or cancels the permission request when no such option is available.
The tool's `failed` status and the permission label reach the turn report.
The explicit `skip_permissions` setting asks the CLI to auto-approve.

## Compaction and context usage

`AgySession.compact()` sends `session/prompt` on the active conversation with
`[{"type":"text","text":"/compact"}]` and registers the ACP request id. It does not
register a caller input; it waits for both the ACP result and a completed `CHECKPOINT` row
(`status: "DONE"`) parsed as `Compaction`, emits `ContextCompacted` live, and raises
`CompactWhileRunningError` immediately while a turn is active and `HarnessCompactError` on
an ACP error, failed result, missing checkpoint or transport exit. The ACP result and the
transcript checkpoint are independent channels: either can arrive first, and after a
successful ACP result the checkpoint has `compact_boundary_seconds` to appear before the
compaction fails. Failures while waiting for background work, reopening or retiring the
ACP transport, or flushing the request are reported as `HarnessCompactError` (a session
already closed or not started raises `SessionClosedError`). Checkpoint rows already
present when a conversation is first loaded are treated as history and are not replayed
as events; the watcher remembers the identity of every checkpoint row it has seen, so a
replaced or truncated transcript re-baselines without replaying an old prefix when it
regrows.

Every ACP `usage_update` emits `ContextUsage` from `used` and `size` (the window is `None`
when `size` is absent or invalid). `AgySession.context_usage()` returns the last emitted
reading. The session startup gate (`agy` 1.6.2 or later) is the only version check;
`agy` dispatches `/compact` over ACP through the same session. Quota probing runs
`agy [--log-file <path>] usage --output-format json` (`--log-file` is a root flag
that `agy` 1.6.4 rejects when placed after the `usage` subcommand).

## Background updates and record reads

The stdio reader runs for the whole session. In-flight tool results keep the
ownership of the original call even when they arrive after the prompt ends.
ACP v1 update frames carry a session ID. While a detached timer can produce
output, the adapter buffers unkeyed assistant and new tool frames until the
corresponding completed planner rows identify the owner. A Hub notice identifies
a detached task. During overlap, planner rows after the notice stay provisional.
Planner rows without a notice are attributed deterministically to the open
foreground input; a whole span of carried-notice rows is attributed to it only
when the span ends the last input and matches the prompt's ACP usage receipts.
The reader does not search receipt subsets. The completion, cancellation, progress wakeup, or timer wake of a background task
launched within the currently open foreground turn (before its closure boundary)
stays in that foreground turn, including across reactive-IDLE replies and steers
within the same open turn. The task's provider-generated launch row carries the
task ID and step index, and the Hub envelope carries the same task ID. A notice
after the turn's closure boundary retains its native notice. An earlier text block cannot close a turn
while its planner span contradicts complete ACP usage receipts. Closing a
verified foreground records the transcript boundary and the accounted span.
A late timer reply requires a separate task notice after that boundary or
planner evidence excluded from the verified foreground span. A confirmed
cancellation also allows an already registered timer to deliver a separate
terminal planner row added after the cancellation boundary. A planner row
already present at cancellation cannot acquire timer ownership by reaching
DONE afterward.

A completed planner reply whose native ownership is proven can be delivered
before its ACP text arrives. Its notice row identifies the reply for delivery
within the generation. The projector tracks the ACP echoes of delivered
native output and matches them during idle replay. Echo matching in idle
ignores whitespace differences and consumes identical native text in transcript
order. A partial native echo can survive a fully attributed foreground
settlement. Before writing the next prompt, the adapter retires a peer with
an undrained native echo when it has no pending schedules. A pending schedule
keeps its owning peer alive. The next prompt uses the existing projection to
attribute output against the transcript and keep late echoes on their native
turn. Every resumed generation projects the first prompt
against its own transcript markers and planner steps. agy can emit history
after the setup responses, even after the first prompt is written.
Idle replay keeps each completed native span while its child descriptor is
missing, even across other replies or foreground inputs. Graceful retirement
sets aside undelivered child spans by transcript offset. The new peer keeps
its replay fence while idle replay delivers those spans once their descriptors
appear. It keeps the current notice while its terminal row is missing. An idle frame can drain an echo
only against planner evidence present when the frame is scanned. A retained
partial can finish only against that same planner row. When stdout arrives
before the planner evidence, idle replay can still publish the transcript
reply and fence the old peer before the next prompt. An unresolved native notice stays in the projection
across foreground settlement. When a prompt omits ACP usage, a terminal
planner row belonging to its input can still close the prompt before a later
native notice. Available planner usage stays on its own turn, and incomplete
counts are marked uncertain. A current textless terminal row can close a
prompt despite unmatched replay. Cancellation settles proved foreground
evidence immediately, preserving recorded text and usage. A completed ambiguous
prompt settles at the next poll with only attributed foreground output; the
adapter logs `agy_acp_attribution_degraded`, flags usage as uncertain, and
leaves unresolved planner rows quarantined for native attribution. A pending
notice from a degraded input can receive the detached planner steps appended
after closure and across the immediately following input marker; once a
subsequent turn closes cleanly (non-degraded), that degraded boundary no longer
carries the old notice into later turns. Native usage is uncertain when
unresolved earlier steps could belong to that reply. Otherwise an unanswered
detached scheduled-wake notice stays provisional across steer markers within the
same turn until a verified detached terminal precedes a later marker or a
subsequent non-degraded foreground turn closes. Shared ACP text and tool frames
need independent attribution evidence when a timer overlaps the foreground.
Identical tool calls belonging to the same proven owner consume that owner's
earliest unused call in transcript order. Missing input evidence retains the
attribution failure.

The matcher first consumes contiguous text and then joins compatible fragments
across remaining interleaved frames. Identical text for a single owner consumes
that owner's earliest unused row. After terminal ACP and a verified planner
span, the adapter can recover missing foreground text from that span. Foreground
completion is independent of unmatched timer chunks. Outside a prompt (`self._prompt_turn is None`), unkeyed text only signals that the adapter should
inspect the transcript, and `IdleReplies` keeps an incremental cursor over the parent transcript
after the foreground/startup fence (`activity_offset`, plus only in-flight `RUNNING` rows) so
tools launched inside background wakeup turns (`schedule` timed and cron launches, background
`run_command` launches and in-place synchronous completions, `manage_task` `kill`/`status`/`list`,
`invoke_subagent`, `send_message`, `manage_subagents`, and task progress/completion notices) keep
`background_work()` accurate without emitting fake tool events without a turn ID or rescanning
history. Timed `schedule` rows launched while idle register directly in `Schedules.background_timers`
with their real task ID and `scheduled_at`/`until` bounds; killed or completed schedule task IDs are
remembered in a bounded `closed_task_ids` list so stale `RUNNING` rows cannot resurrect them.
Within an open CLI-origin background turn (`agy-background:<offset>`), subsequent `SYSTEM_MESSAGE`
notices attach to the opening notice (`extra_notices`) and blank intermediate `PLANNER_RESPONSE`
rows without `tool_calls` do not close the CLI turn prematurely, keeping live `record_start`
aligned with `agy_ledger` and `agy_background_record`.
A new native task notice or a callback from a child named by the parent’s
subagent descriptors identifies a provider-started turn once its planner reply
is complete. A child created or successfully messaged by the open foreground
prompt can send a notice that belongs to that same prompt. The adapter proves
the sender from the paired tool result and keeps that evidence across steers
until the foreground boundary closes. A transcript boundary captured before loading keeps
historical task replies outside this scan, even if old text frames arrive
after the load response. The adapter emits a harness-origin turn, with the
native notice and reply offsets and planner usage when available. Both buffered
and live starts point the graph to the exact reply row, even when the timeline
reader has already passed it. The graph presents the transcript and applies the
normal reply visibility policy.
A future timer still allows foreground input. Empirically on `agy` 1.6.4, an armed
`schedule(DurationSeconds=...)` call emits `tool_call` with `status: "in_progress"` (no
`tool_call_update` while armed), writes a `GENERIC` `RUNNING` row carrying the task ID
(`<sessionId>/task-<step_index>`), and keeps `session/prompt` open even after the final
`PLANNER_RESPONSE` (`DONE`) and `GetCascadeTrajectory` reporting `CASCADE_RUN_STATUS_IDLE`
until the timer fires (or a newer prompt supersedes the request). The adapter binds the task ID
from that `GENERIC` `RUNNING` row and, once the transcript ends with a terminal
`PLANNER_RESPONSE` (`DONE`) for the latest input, every open tool call is a bound timed
`schedule`, no unbound timer remains, and `GetCascadeTrajectory` confirms
`CASCADE_RUN_STATUS_IDLE` with `numTotalSteps == len(steps)`, matching final `step_index`
(real long transcripts can omit internal steps, so row count can trail `numTotalSteps`),
and live steps restricted solely to those bound `GENERIC` `schedule` steps, releases the foreground turn into
`BackgroundKind.SCHEDULE` without sending `session/cancel` (which kills the timer on `agy`
1.6.4). A subsequent `session/prompt` sent while the timer is armed immediately causes `agy`
1.6.4 to return `end_turn` for the superseded request while keeping the timer alive; the
adapter ignores that late result, keeps tracking the armed timer across turns, and projects the
timer's eventual `SYSTEM_MESSAGE` wakeup and `PLANNER_RESPONSE` (including whitespace-trimmed
leading `\n\n` echo matching) through `IdleReplies`. Note that `agy` 1.6.4 was also observed not
to cancel `TimerCondition: "any"` early on a subsequent user `session/prompt`, so early
cancellation is never assumed without a tool result or notice. A due or triggered timer keeps
the process alive and can hold the start of a new prompt until its reply
silence deadline. While idle, inbound ACP output frames (`agent_message_chunk`,
`agent_thought_chunk`, `tool_call`, `tool_call_update`, `usage_update`) and
newly appended or updated parent transcript rows (`SYSTEM_MESSAGE`,
`PLANNER_RESPONSE`, `GENERIC`, including in-place `GENERATING`/`RUNNING`
transitions) refresh each due or returned detached timer's deadline to
`now + background_reply_seconds`, so multi-step background wakeup turns keep
running without expiring mid-turn. Future timers (`due > now`) are unaffected.
Steering an active prompt continues during that wait. Unanswered
timer notices stay provisional across steer markers so planner rows on
either side can be assigned by the whole-span receipt check and transcript
evidence. A successful
schedule tool result can also represent an early provider cancellation. When
a silence deadline passes without further progress or a verified reply, the transcript
watcher removes expired timers from keepalive and wakes any waiting input even
when the peer has sent no ACP frames. The adapter logs `agy_acp_timer_reply_expired` and lets the
active prompt and its steers settle. Once idle, it detaches and closes the
old ACP process without emitting a session failure or delivering a wake.
Any other pending work on that process is recorded as lost through the
existing background-work path. A waiting or later prompt waits for the
process close, then loads the same conversation on a new ACP generation.
The new stream starts with a pre-load transcript fence and an empty tool and
timer state.

While the old process is still handling the active prompt, a verified timer
reply first matches by task ID. A prompt can release one eligible unidentified
timer when the identity is distinct from expired candidates. A verified late
reply consumes an expired identity when it is distinguishable from live
timers. Cron-like calls retain the existing one-day bound. Timers also
supply the session's silence floor while a prompt is active.

In addition to schedules, `AgySession.background_work()` collects two other
process-owned background classes so idle eviction does not kill live work. At the harness
boundary, Antigravity's raw `invoke_subagent` / `manage_subagents` concept maps into
Meiva's **`descendant`** concept; held schedules, background commands, and active
descendants make the agent **`active`** (never foreground **`working`**). See
[canonical liveness vocabulary](../../../../../docs/conventions/architecture/vocabulary.md#agent-liveness-and-descendant-vocabulary)
and [observability boundaries](../../docs/background-work.md#observability-boundaries).

- **Descendants (provider `invoke_subagent`, `BackgroundKind.AGENT`)**: tracked from `invoke_subagent`
  results (pairing `conversationId` with `Role` / `TypeName` or the parent's
  child descriptor) and reactivated by `send_message` calls to a direct descendant.
  Reconciled authoritatively by `manage_subagents(Action="list")` (`running`
  and `waiting_for_dependents` remain active; `idle` and `errored` clear active
  status while keeping the label; absent IDs are dropped), cleared by
  `manage_subagents(Action="kill" | "kill_all")` and by parent callbacks
  (`BackgroundNotice` from that child, unless the direct descendant still holds
  active non-killed descendants), and bounded by
  `subagent_silence_seconds` (two hours without observed activity, matching
  Codex's `CHILD_SILENCE_SECONDS`). Both ACP and Bridge observe multi-depth
  descendants (covering live steps plus descendant schedules and background commands).
  While tracked direct descendants are active (or
  immediately after a tracked direct descendant sends a callback), a single-flight
  throttled `GetAllCascadeTrajectories` metadata refresh (at most once per
  `subagent_descendant_refresh_seconds`, reusing summaries from earlier
  refreshes) lists each active non-killed descendant below as its own background
  item with its `parent_id`, without opening child transcripts.
- **Background commands (`BackgroundKind.COMMAND`)**: tracked only when a
  `run_command` tool result starts (after optional `Created At:`/`Completed At:`
  headers) with `Tool is running as a background task with task id: …` (never
  matching quoted text inside synchronous command stdout) or via paired parent
  transcript `GENERIC` `RUNNING` launch rows, marking `IsDaemon=true` commands
  with a `[daemon]` prefix and `item_id=task_id`. If a provisionally announced
  `RUNNING` transcript row transitions to a non-`RUNNING` synchronous completion
  without the launch banner, its tracking entry is cleared immediately.
  Reconciled by `manage_task(Action="list")` (filtering to `toolName ==
  "run_command"` and dropping vanished tasks) and `manage_task(Action="status")`
  (`RUNNING` refreshes the bound; non-`RUNNING` clears), cleared by
  `manage_task(Action="kill")` and `Task id "…" finished` notices, refreshed by
  `Background command is still running after …` progress notices, and bounded
  by `background_command_ttl_seconds` (two hours for normal commands) or
  `daemon_command_ttl_seconds` (one day for daemons).

A foreground turn interrupt (`session/cancel`) cancels in-flight foreground
tools without clearing already-backgrounded commands or sub-agents. Process
retirement or restart clears all three collectors. See
[background work](../../docs/background-work.md).

The timer silence floor covers timers in the current input wave. A steer removes
that floor from older timers while preserving their background work; the session
exposes the floor through `silence_floor_monotonic()`.

After draining frames queued before stdout EOF, a naturally observed exit code
of zero is reported as a clean EOF and other exits as a process error. Once the CLI is gone,
the failed session and its failed turn name the exit code and the last stderr lines, and an answer to a
request the CLI left behind is dropped instead of being reported as the failure. An error
in the work beside the reader (transcript watch, stop check, schedule check) retires the transport
in the same way. Invalid
JSON-RPC envelopes produce a protocol error in the shared
[ACP transport](../../session/acp/README.md). Notifications with a valid
envelope and an unknown method retain the existing compatibility behavior.

The parent transcript provides the parent's `invoke_subagent` call and result
and the actual notices delivered to the parent. The adapter uses the parent's
child descriptors to attribute deferred replies. Trusted notices in the parent
record advance the tracked timer state. During a prompt, the watcher retains
unattributed notices by parent row up to `max_buffered_events`. A matching
parent spawn result or child descriptor resolves each retained notice once.
The watcher considers spawn results from
earlier turns for attribution and emits tool events only for the current turn.
It revisits running notice rows on transcript changes so an in-place completion
can wake the parent. Descriptor checks continue while a notice is pending, even
when the parent transcript is unchanged. The parent session and timeline never
open child transcripts. See [sub-agent activity](../../docs/subagent-text.md).

Orchestrator can hand a single prompt from planner to executor and back.
The transcript reader skips the hidden mode-change system messages and
keeps each handoff result attached to its tool call. Planner rows from
both roles contribute to the same foreground prompt.

## Usage

The ACP result reports uncached input, cache read and write, output, and thought
tokens. Meiva sums the three input counters for billed input. In captured
`agy` 1.5.14, 1.5.16, and 1.5.20 receipts, `outputTokens` includes
`thoughtTokens` and matches the transcript output. The adapter keeps both raw
counters for billing. It bills `outputTokens` by default,
including when `totalTokens` is absent or inconsistent. It adds thought tokens
only when `totalTokens` equals uncached input plus cache read, cache write,
output, and a nonzero thought count. A result can omit usage on cancel or steer,
while a later result may cover several planner steps. A single prompt's usage
is authoritative. For a steered turn, the adapter checks ordered receipt spans
against planner rows bounded by its input markers and final streamed answer. A disjoint set of
receipts must cover the owned rows in sequence. A cumulative final receipt
must cover the span, and each available earlier receipt must match a proper
prefix. If a superseded request omitted usage, the terminal cumulative receipt
can still verify a unique span with planner evidence for each foreground
input. Disjoint billing requires every request receipt.
Planner rows attributed to a detached task are excluded. With incomplete
evidence, the completion carries available counters and a usage uncertainty
flag. The graph logs `harness_usage_uncertain` and skips the exact cost row.
The CLI supplies no price.

## Startup timing

The `agy_acp_startup` event reports milliseconds for process spawn, ACP initialization,
session opening (`session/new`, `session/load`), and model selection. `total_ms` sums
those stages and `resumed` identifies a load. Timing starts at process launch and covers
successful transport setup. Before loading a saved conversation, the session counts
complete, valid rows from the open transcript in chunks. The idle replay fence uses that
count when its snapshot matches the digest of the counted bytes. Appends remain visible after
the fence, including when the CLI moves the same prefix into `transcript_full.jsonl`.
Concurrent session closes join the same cleanup, which waits for the startup read and
transport retirement. A cleanup that fails, for example because a process survived, is not
kept: the next close, or the next open after a failed retirement, stops what is left. This local read is outside ACP startup timing.

A setup request (`initialize`, `session/new`, `session/load`, `session/fork`, `session/set_model`)
that ends without an answer fails the open with the method, the exit code, the wait if it ran out, and the last stderr lines.

`agy` starts the MCP servers of a session before it answers the setup request and keeps the mounted
ones as its children. It waits for them for at most 10 s and reports nowhere that one is
absent, exited or failed its handshake (checked on 1.6.4 without a prompt; `GetMcpServerStates` lists none of them).
After each open the adapter therefore compares the configured servers with the
CLI's child processes and logs a warning `agy_mcp_server_unmounted` for each one that does not run.
A server that hangs in its handshake still runs, so it is not reported.

## Bounds

| Setting | Default | Purpose |
|---|---|---|
| `startup_request_seconds` | 30 s | Bounds each initialization, session setup and model selection request, which otherwise could leave the host waiting on a dead stdio peer. |
| `prompt_write_seconds` | 5 s | Bounds stdout-independent stdin backpressure for prompt delivery. |
| `compact_boundary_seconds` | 5 s | Grace after the ACP compact result confirms the request for the new `CHECKPOINT` row to appear in the transcript; after it a confirmed compaction without a new checkpoint raises `HarnessCompactError`. |
| `background_reply_seconds` | 30 s | Silence window for a due or returned detached timer; refreshed on idle ACP output frames and transcript progress, and expires when silent without a verified reply so a hung peer is still recycled. |
| `cancel_settle_seconds` | 5 s | Bounds the wait for a cancel confirmation and the following wait for tracked tools, and bounds each close escalation interval. |
| `max_buffered_events` | 256 | Allows dropping deltas when readers lag while retaining control events. |
| `descendant_rpc_timeout_seconds` | 1.5 s | Bounds the `GetAllCascadeTrajectories` metadata snapshot used to roll up active sub-agent descendants. |
| `max_schedule_timer_seconds` | 86400 s | Caps the wait declared by any one schedule so malformed durations cannot disable stall detection indefinitely. |
| `subagent_silence_seconds` | 7200 s | Caps how long an active Antigravity sub-agent holds the session without a spawn, wake, `manage_subagents(Action="list")` confirmation, or parent callback (mirrors Codex's `CHILD_SILENCE_SECONDS`), preventing orphaned sub-agents from pinning a runtime forever. |
| `subagent_descendant_refresh_seconds` | 5 s | Base interval for single-flight `GetAllCascadeTrajectories` metadata refreshes while direct sub-agents are active. Consecutive unchanged refreshes back off exponentially up to `6x` (30 s, max shift 3: 5 s → 10 s → 20 s → 30 s) so steady-state sub-agents do not trigger polling storms over large historical conversation stores; any sub-agent tool event, callback verification, or state transition immediately resets the interval to `1x`. |
| `background_command_ttl_seconds` | 7200 s | Caps how long a non-daemon background `run_command` task holds the session without a completion notice, still-running progress wakeup, or `manage_task` status/list confirmation. |
| `daemon_command_ttl_seconds` | 86400 s | Caps how long an `IsDaemon=true` background `run_command` task holds the session without confirmation (matches the one-day bound for cron-like schedules so a crashed daemon whose exit notice was missed cannot pin a runtime indefinitely). |
| `MAX_FRAME_BYTES` | 256 MiB | Allows multi-megabyte tool results and caps memory for an unterminated frame. |
| `MAX_ACP_MEDIA_BYTES` | 20 MiB | Matches `agy` 1.6.4's per-item decoded payload limit (JSON-RPC `-32602` above 20 MiB) for inline images, inline audio, and embedded resources. |

## Reasoning timing

Antigravity reasoning uses the text and timestamps from its native transcript. When
a planner row includes `thinkingDuration`, the timeline uses it to calculate the
reasoning completion time. Otherwise the duration is unknown and the UI can display
plain Worked. Trajectory requests continue to support live status and cancellation.
