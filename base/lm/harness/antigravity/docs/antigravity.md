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
tool names. ACP also loads its native user MCP file. When that file contains a
Host Bridge endpoint, the managed process uses a private Gemini directory with
a filtered MCP file and links to the normal settings and conversation data.
Keeping that data at its native location allows resumed sessions and independent
clients to keep using the same application state. The protocol ends history
playback at the load response. The adapter queues
later frames, including while it reapplies the configured model and reasoning effort
with the combined model ID in `session/set_model` (CLI effort levels accepted by
`resolve_antigravity_cli_model`: `none`, `low`, `medium`, `high`, `xhigh`, `max`;
`none` and `max` stay out of `ANTIGRAVITY_UNCONDITIONAL_EFFORT_LEVELS` so catalog
resolution preserves non-Antigravity model stems such as `qwen3.8-max`).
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
latest request governs the foreground turn boundary, including when the old
request returns `end_turn` after a steer. Request IDs are scoped to a process generation.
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
canonical text of the prompt's text blocks joined with no separator, the `image_count`,
and the total `media_count` (`image`, `audio`, and `resource` blocks; legacy ledger
rows carrying only `image_count` remain valid and fall back to `image_count`); a host
that dies right after the write has still recorded it. An entry ends with a newline: a last line
without one was cut off by a crash or a full disk, so readers skip it and the next write replaces it. The CLI
can remove invisible format characters when writing `USER_INPUT`, as seen with
zero-width spaces in agy 1.6.5. Before hashing either side, the adapter drops
Unicode `Cf` and non-whitespace C0/DEL characters, preserves internal tab, LF and
CR, and strips surrounding whitespace. Existing digests of ordinary prompt
text, bound row digests and input-key markers retain their original values.
The earliest row at or after `min_offset` that
no other input has taken and whose whole request text hashes to the same digest
(a media-only input also compares its `media` count) is a projection candidate
for that input. Equal texts sent in a row take their rows one to one in file
order. The writer appends each association as a `bound` line with its input key,
exact byte offset and a digest of the provider row. Readers resolve a bound
input only at its recorded offset when the row digest matches; a rewritten
record is not repaired or searched for an older association. A locally rejected input or a refused ACP request records a `dropped` line to
retire its place ahead of later identical text. A missing live receipt leaves
the sent entry available for a late record row. Matches are limited to inputs sent within the last 4 MiB
of the transcript. The reader consults the ledger when a `USER_INPUT` row could
match an unbound input. A reader that finds a `sent` line with no `bound` line
(a host that died in between) resolves it the same way for display. The
associated record row is the delivery witness. The adapter emits `InputInContext`
when the transcript shows the matching input entering a model step. The Host can
recover the same association after restart using the journal and transcript.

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
compaction fails. Failures while reopening or retiring the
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

During a foreground turn, ACP text, thinking and tool updates drive the
in-memory timeline overlay as they arrive. The Host applies the reply marker
to each preview block. ACP updates have a session ID, and late history or
background frames can appear in the active preview. The preview has its own
block IDs and expires when the foreground turn ends.

The session reads the transcript for input receipts, checkpoint observation
and the schedule detach check. Its record change signal also wakes the Host
projector while the session is idle, including when a timer or child callback
writes a reply without sending ACP text. The Host derives durable work,
visible replies, notifications and unread state from the transcript and uses
the same projector on recovery. It can combine several notices in one native
reply if agy records them that way.

### Task activity and write admission

The Connect summary identifies which Cascades need task details. On agy 1.6.5
it supplies `backgroundTaskCount`, `hasRunningSubagents`, `notFullyIdle` and
parent metadata. Both Connect step methods expose `taskDetails.id`, title,
description and background start time, plus `metadata.toolCall`. A timer's
Schedule payload exposes its `mode` and `fireTime` while armed and `outcome`
after firing. Commands expose the running `generic.args.CommandLine` and
terminal `runCommand.commandLine` / `exitCode`. Subagent invocation results
give child conversation IDs. Structured agent messages carry the sender and
source metadata.

The ACP adapter and attached Bridge use this observation for timers, commands
and the descendant tree. Omitted zero-valued summary fields are accepted.
A missing snapshot or unresolved activity keeps an ACP peer resident until a
later observation. The work list and lost-work notices contain confirmed items.
Older providers can omit task detail; known descendant activity can be shown
under its owner without a specific task name. A timer's
fire time describes when it is due, and provider step status determines
whether it remains active. Transcript rows still provide durable output and
work history.

Agy 1.6.x can hold `session/prompt` open after its terminal planner reply while
a timer remains armed. The adapter releases the local foreground after the
latest input has a completed planner and a complete, matching IDLE trajectory
contains only timer steps with structured armed schedule data as live work.
Detach sends no cancel.

Agy 1.6.5 accepted same-peer prompts during a due timer wake or a child
callback. The superseded ACP request returned `end_turn` in about 8–12 ms in
the isolated probes. Agy can finish a tool before processing the new input,
then merge or omit the background text. Deliver and compact write without
waiting for timers or background replies. Timer silence leaves the peer in
place.

`session/cancel` can stop a previously detached command and the current
foreground command together. The Connect run can briefly be `CANCELING`.
Afterward, the old command can be `CANCELED` with `exitCode: -1` while its
transcript launch still says `GENERIC/RUNNING`. The live list follows the
Connect step, so the launch row alone cannot keep the peer resident.

After draining frames queued before stdout EOF, a naturally observed exit code
of zero is reported as a clean EOF and other exits as a process error. Once the CLI is gone,
the failed session and its failed turn name the exit code and the last stderr lines, and an answer to a
request the CLI left behind is dropped instead of being reported as the failure. Invalid
JSON-RPC envelopes produce a protocol error in the shared
[ACP transport](../../session/acp/README.md). Notifications with a valid
envelope and an unknown method retain the existing compatibility behavior.

The parent transcript provides its `invoke_subagent` call, result and callback
notices. The parent session and timeline read those rows from the parent
record. See [sub-agent activity](../../docs/subagent-text.md).

Orchestrator can hand a single prompt from planner to executor and back.
The transcript reader skips the hidden mode-change system messages and
keeps each handoff result attached to its tool call. Planner rows from
both roles contribute to the same foreground prompt.

## Usage

The Host books available counters per model call from the native planner
records. The session reports a measured turn total when one bound input has
an uninterrupted planner span with counters through its final reply.
Otherwise its turn usage is uncertain, including steered or interleaved
turns. A single ACP result can include work from another request or a
background wake. The CLI supplies no price.

## Startup timing

The `agy_acp_startup` event reports milliseconds for process spawn, ACP initialization,
session opening (`session/new`, `session/load`), and model selection. `total_ms` sums
those stages and `resumed` identifies a load. Timing starts at process launch and covers
successful transport setup. Concurrent session closes join one cleanup.
If cleanup fails, the next close or open retries cleanup of the remaining
processes before proceeding.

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
| `cancel_settle_seconds` | 5 s | Bounds the wait for a cancel confirmation and the following wait for tracked tools, and bounds each close escalation interval. |
| `max_buffered_events` | 256 | Allows dropping deltas when readers lag while retaining control events. |
| `background_rpc_timeout_seconds` | 1.5 s | Bounds the summary and needed step reads per ACP background observation. |
| `background_rpc_refresh_seconds` | 5 s | Spreads out the single-flight background observations so large trajectories leave the ACP reader and writer independent. |
| `TASK_SNAPSHOT_MAX_BYTES` | 32 MiB | Bounds each background step read. A live task can predate the record tail, so the reader requests all steps when a summary reports pending tasks. |
| `MAX_FRAME_BYTES` | 256 MiB | Allows multi-megabyte tool results and caps memory for an unterminated frame. |
| `MAX_ACP_MEDIA_BYTES` | 20 MiB | Matches `agy` 1.6.4's per-item decoded payload limit (JSON-RPC `-32602` above 20 MiB) for inline images, inline audio, and embedded resources. |

## Reasoning timing

Antigravity reasoning uses the text and timestamps from its native transcript. When
a planner row includes `thinkingDuration`, the timeline uses it to calculate the
reasoning completion time. Otherwise the duration is unknown and the UI can display
plain Worked. Trajectory requests continue to support live status and cancellation.
