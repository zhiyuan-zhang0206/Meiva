# Antigravity (agy) session bridge

The bridge drives one Google Antigravity CLI conversation through
[Agent Client Protocol v1](https://agentclientprotocol.com/protocol/v1/overview).
It requires `agy` 1.5.14 or later. The minimum version is the first verified
here to keep a running tool and both inputs through a mid-turn prompt.
Forking a conversation with ACP `session/fork` requires `agy` 1.5.23 or later
and the `agentCapabilities.sessionCapabilities.fork` capability.

## Conversation and delivery

`agy acp` exchanges newline-delimited JSON-RPC over stdio. The adapter sends
`initialize` and either `session/new`, `session/load`, or `session/fork`. The protocol ends history playback at the load response. The adapter queues
later frames, including while it reapplies the configured model and reasoning effort
with the combined model ID in `session/set_model`. The first prompt after a
load verifies output against the newly recorded input row and planner rows.
This keeps late historical chunks outside the new prompt and allows the verified
planner counters to supply usage when its ACP result omits usage.
The component default is `gemini-4-neon-high` when the caller supplies no model.

Each input is one `session/prompt` with ordered text and base64 image blocks.
A steer sends another prompt within the foreground turn. On 1.5.14 the previous
request can return `end_turn` immediately while its command keeps running. The
latest request governs the foreground turn boundary. Earlier replies contribute
delivery and usage evidence. A reply from another process generation or a
request outside the current turn cannot end the current turn.

A write emits a weak receipt. ACP has no durable client input ID and the
prompt carries nothing but the input's own text and images. The adapter keeps
the binding outside the prompt, in `logs/meiva-inputs.jsonl` beside the
transcript (guarded by `meiva-inputs.lock`). Before the prompt is written it
appends a `sent` line with the input key, the transcript's last complete line
boundary (`min_offset`), the SHA-256 of the prompt's text blocks joined with no
separator and stripped, and the image count; a host that dies right after the
write has still recorded it. The CLI writes a `USER_INPUT` row whose request
holds the same joined text, so the earliest row at or after `min_offset` that
no other input has taken and whose whole request text hashes to the same digest
(an image-only input also compares its `media` count) is a projection candidate
for that input. Equal texts sent in a row take their rows one to one in file
order. The writer appends each association with its input key and a digest
of the provider row. The recorded offset is a locator hint. An older
association is resolved with the corresponding sent request only when
the available record evidence identifies a single row. Recovery can also
translate its last proved coordinate through a byte-proved move. Record
recovery commits that coordinate or its revocation with the record cut.
The runner publishes committed locations beside the input ledger for
standalone readers and transfer. Database-backed record and quote
readers can use the committed locations while local publication is pending. When the session rejects or loses an unbound input, a
`dropped` line retires its place ahead of later identical text. Matches are
limited to inputs sent within the last 4 MiB of the transcript. The reader
consults the ledger when a `USER_INPUT` row could match an unbound input.
A reader that finds a `sent` line
with no `bound` line (a host that died in between) resolves it the same way for
display. A sidecar `bound` line carries the input key and byte offset. The
associated text is a projection hint. A non-cancelled result confirms its
original ACP prompt request, and the latest result governs the foreground
turn boundary. Untagged user chunks can refresh projection. An older
`USER_INPUT` row with an explicit HTML comment containing the input-key
digest carries delivery evidence. Recovery checks those markers in the
transcript and checks exact keys and delivery in the native message queue.
An input without delivery evidence has an unknown outcome if a write may have
started. A failed dispatch that never reached the write hands its keys back to
the inbox for requeueing. An earlier, potentially written prompt in the same
batch still goes through reconciliation. When an exact ACP result ends a
prompt but its recorded output is still ambiguous at the attribution deadline,
the turn settles with the already attributed output and uncertain usage.
A `TextDelta` carries `agy_foreground_record` evidence only after an
ACP message chunk matches a native planner block attributed to the
current foreground input. The source must have a unique block location
among the matching planner rows and no competing background notice,
including rows assigned to the foreground by a later receipt. This proof
identifies the provider output. It does not confirm delivery of the input.
Application visibility must still be evaluated for that block.
Restored foreground text can be displayed from the record. Publication after
admission requires separate reply evidence or a verified record opening.

## Forking

A fork of a local Antigravity source starts its first session with ACP
`session/fork` instead of `session/new` or `session/load`. `initialize` must
report `agentCapabilities.sessionCapabilities.fork` and an `agy` version of
1.5.23 or later; an older CLI fails with an error naming the minimum version.
The request carries the source conversation `sessionId` with the new session's
`cwd`, `mcpServers` and `_meta` setup, and the response's new `sessionId`
becomes the active child conversation immediately, with no replay of inherited
history. Before publishing the child binding the adapter records a receipt
with the child conversation ID, verifies that the child transcript exists and
parses as complete JSONL rows, and anchors the effect floor at its bytes. A
retry after sealing resumes the child; a reserved attempt without a receipt
refuses another fork. As with the other external harnesses, the first clone
must start on the source's machine because the conversation record is local.

## Interrupt and permission handling

`session/cancel` is a notification. The matching `cancelled` result confirms the
interrupt, closes outstanding foreground tool entries, and keeps the process
available for the next prompt. The adapter reports whether observed tool
processes settle. Prompt writes have a deadline, and cancel can proceed while
stdin is backpressured. A write failure or unconfirmed cancel retires the
process generation. Closing the transport aborts stdin, closes stdout and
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
an ACP error, failed result, missing checkpoint or transport exit. Checkpoint rows already
present when a conversation is first loaded are treated as history and are not replayed
as events; a replaced or truncated transcript re-baselines the watcher instead of replaying
or miscounting its checkpoints.

Every ACP `usage_update` emits `ContextUsage` from `used` and `size` (the window is `None`
when `size` is absent or invalid). `AgySession.context_usage()` returns the last emitted
reading. `compact()` requires `agy` 1.5.0 or later, the first release with `agy acp`, which
dispatches `/compact` over ACP; the adapter's existing startup gate already requires
`agy` 1.5.14 or later for lossless steering.

## Background updates and sidecar reads

The stdio reader runs for the whole session. In-flight tool results keep the
ownership of the original call even when they arrive after the prompt ends.
ACP v1 update frames carry a session ID. While a detached timer can produce
output, the adapter buffers unkeyed assistant and new tool frames until the
corresponding completed planner rows identify the owner. A Hub notice identifies
a detached task. During overlap, planner rows after the notice stay provisional
until a unique ordered foreground span matches the prompt's ACP usage receipts.
Assigning a provisional row normally requires a separate terminal planner row
for the detached reply. The session reader searches at most ten provisional rows
for an ordered subset. The completion, cancellation, progress wakeup, or timer wake of a background task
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
settlement. Before writing the next prompt, an undrained native echo requires
the idle peer to retire and the same conversation to load in a new process
generation. Pending tracked background work can still drain the echo or
complete on the old peer. Every resumed generation projects the first prompt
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
evidence immediately, preserving recorded text and usage. At the attribution
deadline, a terminal ACP response with its current input row in the
transcript can settle with only attributed foreground output. The adapter logs
`agy_acp_attribution_degraded`, flags usage as uncertain, and leaves unresolved
planner rows quarantined for native attribution. A pending notice from a
degraded input can receive the detached planner steps appended after closure
and across the immediately following input marker; once a subsequent turn closes
cleanly (non-degraded), that degraded boundary no longer carries the old notice
into later turns. Native usage is uncertain when unresolved
earlier steps could belong to that reply. Otherwise an unanswered detached
scheduled-wake notice stays provisional across steer markers within the same
turn until a verified detached terminal precedes a later marker or a subsequent
non-degraded foreground turn closes. A new input with one terminal can confirm the unique ordered subset
that matches its ACP receipt when every provisional row comes from a carried
notice. Receipt matches must identify exactly one foreground span before text
can corroborate a carried terminal. Equal-usage candidates remain unresolved
regardless of ACP chunk order or planner order. The reader matches text using
the same interleaved chunk matcher as live projection. A sole terminal must
account for all remaining text with its own span. When independent terminals
exist, other planner rows can account for skipped chunks in either order.
Above the subset limit, only the whole span is tested. The notice remains
pending for a separate native reply. A steer can verify multiple foreground
terminals through unique receipt matches scoped to the individual input
markers. Shared ACP text and tool frames need independent attribution
evidence when a timer overlaps the foreground. Identical tool calls belonging
to the same proven owner consume that owner's earliest unused call in transcript
order. Missing input evidence retains
the attribution failure.

The matcher first consumes contiguous text and then joins compatible fragments
across remaining interleaved frames. Identical text for a single owner consumes
that owner's earliest unused row. After terminal ACP and a verified planner
span, the adapter can recover missing foreground text from that span. Foreground
completion is independent of unmatched timer chunks. Outside a prompt,
unkeyed text only signals that the adapter should inspect the transcript.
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
A future timer still allows foreground input. A due or triggered timer keeps
the process alive and can hold the start of a new prompt until its reply
deadline. Steering an active prompt continues during that wait. Unanswered
timer notices stay provisional across steer markers so planner rows on
either side can be assigned by receipt and transcript evidence. A successful
schedule tool result can also represent an early provider cancellation. When
a deadline passes without a verified reply, the adapter removes expired
timers from keepalive and logs `agy_acp_timer_reply_expired`. It lets the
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
supply the foreground watchdog's silence floor while a prompt is active.

In addition to schedules, `AgySession.background_work()` collects two other
process-owned background classes so idle eviction does not kill live work:

- **Sub-agents (`BackgroundKind.AGENT`)**: tracked from `invoke_subagent`
  results (pairing `conversationId` with `Role` / `TypeName` or the parent's
  child descriptor) and reactivated by `send_message` calls to a child.
  Reconciled authoritatively by `manage_subagents(Action="list")` (`running`
  and `waiting_for_dependents` remain active; `idle` and `errored` clear active
  status while keeping the label; absent IDs are dropped), cleared by
  `manage_subagents(Action="kill" | "kill_all")` and by parent callbacks
  (`BackgroundNotice` from that child, unless the direct sub-agent still holds
  active non-killed descendants), and bounded by
  `subagent_silence_seconds` (two hours without observed activity, matching
  Codex's `CHILD_SILENCE_SECONDS`). While tracked sub-agents are active (or
  immediately after a tracked sub-agent sends a callback), a single-flight
  throttled `GetAllCascadeTrajectories` metadata refresh (at most once per
  `subagent_descendant_refresh_seconds`, reusing summaries already fetched by
  watchdog probes) rolls up each direct sub-agent's active non-killed
  descendant count into `BackgroundItem.active_workers_count` (with
  `item_id=conversation_id`) without flattening grandchildren into the parent
  list or opening child transcripts.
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

For an answered turn, the stall watchdog reads the live parent's
`GetCascadeTrajectory` status. An IDLE parent with no live planner step can
remain silent while the process is alive. The probe reads only the parent and
is invalidated by a prompt change, steer, cancellation, or parent activity.
The timer silence floor covers timers in the current input wave. A steer
removes that floor from older timers while preserving their background work.

EOF settlement samples actual background work separately while the answered
parent is idle. Live steps or a tracked schedule can confirm the wait. If the
parent is idle with no live step or tracked schedule, the adapter uses
`GetAllCascadeTrajectories` to follow `trajectoryMetadata.parentConversationId`
through subagents with `killed: false`. In agy 1.5.20, a child summary can stay
IDLE while a command or schedule is running, so the adapter checks detailed
child trajectories for RUNNING or live steps. It checks the last confirmed live
descendant first when its current summary ancestry still reaches the parent
through non-killed subagents. It fills up to four slots with other candidates
when the sticky probe is unavailable or misses, taking RUNNING summaries first
and then the most recent remaining summaries by `lastModifiedTime` or
`createdTime`. Each completed miss frees a slot. The first live descendant
cancels outstanding child reads before the parent idleness recheck.

A transport runs one watchdog probe at a time, with a five-second total budget
that includes endpoint discovery and full HTTP response reads. The probe runs
independently of ACP stdio. Transport closure cancels it and waits for all
in-flight HTTP connections to close. A failed probe leaves ACP able to handle
prompts.

A sample is reused for up to two seconds within the same ACP prompt. The
foreground watchdog receives the original monotonic observation and expiry
times, scoped to the provider session, process generation, turn and accepted
input watermark. Reusing that observation keeps the original deadline. A new
prompt, steer, parent ACP activity, prompt result, cancellation, or schedule
change invalidates the sample. An in-flight result from an invalidated epoch
is discarded. The watchdog remains armed while the parent state is unconfirmed.
Timing refresh updates the timing sidecar independently.

After draining frames queued before stdout EOF, the session seals any matching
positive sample that was still valid at EOF. A naturally observed exit code
of zero then permits the graph to settle that parked turn. Invalid JSON-RPC
envelopes produce a protocol error in the shared [ACP transport](../../session/acp/README.md). Notifications with a valid envelope and
an unknown method retain the existing compatibility behavior.

The parent transcript provides the parent's `invoke_subagent` call and result
and the actual notices delivered to the parent. The adapter uses the parent's
child descriptors to attribute deferred replies. Trusted notices in the parent
record advance the tracked timer state. During a prompt, the watcher retains
unattributed notices by parent row up to `max_buffered_events`. A matching
parent spawn result or child descriptor resolves each retained notice once
and invalidates the wait sample. The watcher considers spawn results from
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
counters for receipt matching and billing. It bills `outputTokens` by default,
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
session opening (`session/new`, `session/load`, or `session/fork`), and model selection. `total_ms` sums
those stages and `resumed` identifies a load. Timing starts at process launch and covers
successful transport setup. Before loading a saved conversation, the session counts
complete, valid rows from the open transcript in chunks. The idle replay fence uses that
count when its snapshot matches the digest of the counted bytes. Appends remain visible after
the fence, including when the CLI moves the same prefix into `transcript_full.jsonl`.
Concurrent session closes join the same cleanup, which waits for the startup read and
transport retirement. This local read is outside ACP startup timing.

## Bounds

| Setting | Default | Purpose |
|---|---|---|
| `startup_request_seconds` | 30 s | Bounds each initialization, session setup and model selection request, which otherwise could leave the host waiting on a dead stdio peer. |
| `prompt_write_seconds` | 5 s | Bounds stdout-independent stdin backpressure for prompt delivery. |
| `background_reply_seconds` | 30 s | Covers provider generation after a detached timer fires. In the measured trace the delay was 5.65 s. |
| `cancel_settle_seconds` | 5 s | Bounds the wait for a cancel confirmation and the following wait for tracked tools, and bounds each close escalation interval. |
| `max_buffered_events` | 256 | Allows dropping deltas when readers lag while retaining control events. |
| `descendant_rpc_concurrency` | 4 | Keeps a slow child from blocking other candidates while bounding simultaneous connections to the local provider. |
| `descendant_rpc_timeout_seconds` | 1.5 s | Gives slow child reads time to finish while leaving room for other candidates and the final parent check inside the five-second budget. Each child also uses the remaining budget as a ceiling. |
| `max_idle_descendant_probes` | 8 | Caps fallback probes of historical IDLE summaries. Older IDLE children outside the window can go unconfirmed. RUNNING summaries and the last confirmed live descendant remain eligible within the wall-clock budget. |
| `background_wait_probe_interval_seconds` | 2 s | Bounds reuse of planner and parked-work samples across wakeups. A confirmed timer can expire sooner. |
| `max_schedule_timer_seconds` | 86400 s | Caps the wait declared by any one schedule so malformed durations cannot disable stall detection indefinitely. |
| `subagent_silence_seconds` | 7200 s | Caps how long an active Antigravity sub-agent holds the session without a spawn, wake, `manage_subagents(Action="list")` confirmation, or parent callback (mirrors Codex's `CHILD_SILENCE_SECONDS`), preventing orphaned sub-agents from pinning a runtime forever. |
| `subagent_descendant_refresh_seconds` | 5 s | Base interval for single-flight `GetAllCascadeTrajectories` metadata refreshes while direct sub-agents are active (and bounds cache reuse from watchdog descendant probes). Consecutive unchanged refreshes back off exponentially up to `6x` (30 s, max shift 3: 5 s → 10 s → 20 s → 30 s) so steady-state sub-agents do not trigger polling storms over large historical conversation stores; any sub-agent tool event, callback verification, or state transition immediately resets the interval to `1x`. |
| `background_command_ttl_seconds` | 7200 s | Caps how long a non-daemon background `run_command` task holds the session without a completion notice, still-running progress wakeup, or `manage_task` status/list confirmation. |
| `daemon_command_ttl_seconds` | 86400 s | Caps how long an `IsDaemon=true` background `run_command` task holds the session without confirmation (matches the one-day bound for cron-like schedules so a crashed daemon whose exit notice was missed cannot pin a runtime indefinitely). |
| `MAX_FRAME_BYTES` | 256 MiB | Allows multi-megabyte tool results and caps memory for an unterminated frame. |

## Native reasoning measurements

The transcript omits `plannerResponse.thinkingDuration` even when the native trajectory supplies it.
`AgyTransport.trajectory()` collects only completed planner measurements into a separate atomic
`logs/meiva-thinking-timing.json` with verified offsets, identity digests and native milliseconds
without rewriting the vendor transcript or storing thought text. `AgySession` also schedules a
single-flight, throttled background trajectory refresh on ACP usage updates, turn completion,
and when `ReadTimelineSink` reads newly persisted unmeasured
`PLANNER_RESPONSE` rows during reactive waiting. Matching requires a unique index,
creation second and thought digest. Duplicate identities remain unknown with a diagnostic. Tool
status spans are not substituted for native reasoning duration: real observations show that
`thinkingDuration` differs from GENERATING-to-DONE time.

Timing is provisional until a snapshot observes the completed step. A missing, corrupt or replaced
sidecar leaves the original conversation readable and its timing unknown. When the transcript grows
by appending new rows at the same path and inode, readers retain
previously verified measurements for offsets `< data.size` and invalidate only entries whose
identity fingerprint collides with a row in the appended tail. Same-size rewrites, truncations, and
inode replacements still invalidate the sidecar. The stored device number is informational because
a remount can change it while the transcript retains its inode. A source revision refresh publishes
only reasoning items at their original IDs; it never replays replies, inputs, tool execution or delivery. The UI
shows plain Worked while any work measurement is absent. Invalid present terminal durations and
corrupt sidecars use existing cluster warning events. Invalid duration diagnostics follow the
collector's existing native-facts and record watermark change gate; historical sidecar parse
diagnostics retain their reader revision gate. Missing or null durations remain silent.
