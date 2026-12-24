# Reading a harness CLI's record into timeline drafts

The shared layer in `base/lm/harness/session/transcript/`, the `claude/transcript/` and `codex/transcript/`
parsers, and the `antigravity/transcript/window.py` reader project a CLI's own conversation record
into timeline item drafts. The timeline vocabulary comes from the record ([the decision](../../../../docs/decisions/agents/graph/2026-11-13-timeline-read-from-the-record.md),
which keeps the vocabulary and the projection of
[the transcript decision](../../../../docs/decisions/agents/graph/2026-11-12-transcript-is-the-timeline-source.md); see
[the plan](../../../../future/agent/transcript-timeline-source.md)).

## From record rows to items

`session/transcript/record_file.py` is the half every CLI shares: `RecordFile` reads bounded blocks of a record, whole
lines only, and names a row by its byte offset. Each CLI has a `window.py` for what is its own:
`claude/transcript/window.py`'s `EntryParser` runs `parse_row` over rows in file order with the row's byte offset as
the entry's `seq`; `codex/transcript/window.py`'s runs `parse_rollout_line` the same way (the offset replaces the
rollout's own `ordinal`), and its `session_file` finds `<codex home>/sessions/YYYY/MM/DD/rollout-*<thread id>.jsonl`.
Each names which rows are a person's input and the id our input was sent with: Claude's row `uuid` (derived from the
input key), Codex's `client_id` on the `UserMessage` item, which is the input key itself. Antigravity's `EntryParser`
and desktop bridge share the parser that advances over complete rows in file order. Managed CLI records use the CLI's
brain directory and the desktop bridge uses the app's brain directory.
`meiva_meta_harness/agent_host/history/transcript_timeline/record/harness.py` is where the harness is chosen, by enum,
for the parser and the wire id. Sub-agent files are not read: a CLI sub-agent is one tool call and its result in the
main record. [What the Codex rollout holds](../codex/docs/rollout.md) is stated beside the adapter.

`meiva_meta_harness/agent_host/history/transcript_timeline/` is the shared half: `project_record_rows`
(`record/read.py`) projects one span of rows. `RecordProjector` runs the one `Projector` over those entries and turns
each draft into an item (`items.py`, which also holds reply visibility and the tool-call rendering) named
`h<offset>.<n>`; unmatched input is hidden. A row of a kind a CLI's reader does not know is skipped and reported once
for each kind (`harness_record_row_unread`, by the `UnreadRows` of `record_file.py` that the reading process owns and
hands to every parser it builds), for all three CLIs. A marker that is not a tagged note reaches the page as a
`status:` or an `error:` line, the only two a page shows: the interrupt, compaction and failure markers are written
that way, and a notice the CLI filed (a finished background task, a timer, a sub-agent's start or end) is made a status
line in `items.py`, with its cause kept as the item's source.
([harness turn](../../../../meiva_harness/agent/graph/docs/harness-turn.md)).
Antigravity reads the main full transcript in file order. The adapter ledger (`meiva-inputs.jsonl`, [adapter contract](../antigravity/docs/antigravity.md)) supplies preview candidates. Canonical timeline seals use an explicit native input marker when present. When the runner picks up a chat input, Timeline V2 reads the original inbox content from its durable pickup, including after reconnect and reload. The same source key supports quoting. ACP receipts separately establish provider acceptance. Repeated step indices and equal text leave the record input unassigned. Independently identified live blocks can still attach to their turn. Recovery can preserve readable replies and their source locators while publication waits for attribution evidence. Background handoffs and missing results leave closed call displays.

## The two pieces

- **Entries** (`entries.py`): `HumanInput`, `AgentText`, `Reasoning` (these two carry the CLI's `block` id when the row names one, which the live overlay reconciles with the stream by; the projected item keeps it with the row's unshaped `text`, neither shown), `ToolCall`, `ToolResult`,
  `Notice`, `Interrupt`, `Compaction`, `TokenUsage`, `TurnEnd`, `Failure`, `Anomaly`. Each has
  a stable `key` (idempotency), an `Order(seq, sub)` that gives the entry's place inside the record,
  and an optional `turn`. A kind is in the vocabulary only if two of the three CLIs have a counterpart.
- **The projection** (`projection.py`, `Projector`): pairs a call with its output (whichever arrives first),
  recognises an input we sent (by the id the CLI kept, else by text in send order) and expands
  it into the original inbound messages it carried, and opens and closes turns. It does not account for usage: the calls an external CLI records are read and
  booked by the Host (`provider/recorded_calls.py`, `settlement/model_calls.py`). It does no I/O and reads no clock; an entry whose
  key was projected gives nothing a second time unless it supplies a missing call ID for a previously shown non-opening notice. The update keeps the notice's original position and identity. Its output is `TimelineDraft`s (`drafts.py`) in the
  `TimelineItem` kind vocabulary, `Delivery` conclusions, turn observations and closings
  and `Anomaly` reports. An input of ours that the record shows a second time after it was delivered (Claude Code
  runs again, after `--resume`, an input it had absorbed mid-turn and that was sent again) is reported in
  `Projection.redelivered` and attributed to nothing.
- **The turn ledger** (`TurnLedger` in `projection.py`): the turns of a conversation folded from the
  projection, each with its origin (one of our inputs, or the CLI itself over a finished task, a fired timer or
  a sub-agent's message), the keys of our inputs it consumed (the one that opened it and every one absorbed into it) and its status
  (open, completed, failed, interrupted; a turn the record left for a later one without closing it is
  interrupted). `pending` names the inputs the record shows no turn consumed, which is what an input is
  redelivered by ([the decision](../../../../docs/decisions/2026-12-18-external-cli-owns-its-truth.md)).

Reply visibility (`resolve_agent_reply`) and the rendering of a tool call's payload are not here: they live
above `base/lm` (`base/agents`, `meiva_harness/agent/graph/claim`), so whoever turns a draft into an item applies them.

## Parsers

A parser is a pure function from one raw row to entries, strict about the fields the projection needs. An
unknown row type is an `Anomaly(UNKNOWN_TYPE)` (reported by the projection once for each distinct kind and detail, here the type, among the latest `REPORTED_LIMIT` it remembers, not once for each row), a known type that
lacks a needed field an `Anomaly(MISSING_FIELD)`; neither puts anything on a timeline. Each parser's header lists
the row types it does not read yet. Golden tests run on authored samples
(`transcript/tests/fixtures/<scenario>/`): they keep the CLI's row format and invent every value, so they cannot show that
a newer CLI changed its format; compare a new local recording for that. A Claude scenario also has a `source.json` with the
CLI version whose format it follows and the totals the tests expect.

## Readers

`session/transcript/record_file.py` reads the session's local JSONL, and `position.py` (`rows_after`) splits the bytes
of a block into rows: only complete lines (ending in a newline) are used, so a row the CLI is still writing is read
on a later pass. A complete line that cannot be used (not JSON, not an object, invalid UTF-8, nested too deep) is
not a fault: it is skipped and the read goes on. Every row is scrubbed of what `jsonb` cannot hold (NUL, lone
surrogates) before it is parsed. Nothing is stored: the position of a read lives in the reader's memory only.
A reader that takes a record in pieces folds each piece's projection into one `GrowingLedger`.

## Native records and the vocabulary

| Entry | Claude Code transcript | Codex rollout | Antigravity `transcript_full.jsonl` |
|---|---|---|---|
| `HumanInput` | `user` row whose `uuid` is ours; `attachment/queued_command.source_uuid` for an absorbed one | `UserMessage.client_id`; a second user input of the same turn is a steer | `USER_INPUT` (text inside `<USER_REQUEST>`); the id is the input key the ledger binds to the row (`meiva_input_key`); a row of the earlier first-line `<!-- meiva-input:... -->` comment names its key by that digest |
| `AgentText` | `assistant` text block (one block per row, blocks share `message.id`); `isAbortedMidStream` is incomplete | `AgentMessage` (whole, at completion) | `PLANNER_RESPONSE.content` |
| `Reasoning` | `thinking` block, `thinkingDurationMs` | `Reasoning` item, text empty (encrypted) | `PLANNER_RESPONSE.thinking`, high-thinking tier only |
| `ToolCall` | `tool_use` block | `CommandExecution`, `CollabAgentToolCall` and other items, written at completion | `PLANNER_RESPONSE.tool_calls[k]` (no id; identity is the row offset and call position) |
| `ToolResult` | `tool_result` block of a `user` row (`toolDenialKind`, `toolUseResult.backgroundTaskId`) | the same item as its call | `GENERIC` rows following the call in file order; `RUNNING` means a completed background handoff |
| `Notice` | `user` row with `origin.kind` (`<task-notification>`) | `<subagent_notification>` (pseudo turn id) | `SYSTEM_MESSAGE` (task notification, child message, timer) |
| `Interrupt` | `user` row `[Request interrupted by user...]` | `turn_aborted` | none (a signal) |
| `Compaction` | `system/compact_boundary` | `ContextCompaction` item | `CHECKPOINT` |
| `TokenUsage` | `message.usage` on every row of a message (deduplicated by `message.id`) | `token_usage_record` per sample | token fields of `PLANNER_RESPONSE` and `CHECKPOINT` rows |
| `TurnEnd` | last assistant row of a turn (`stop_reason` end_turn, max_tokens...) | `task_complete` | none (a signal) |
| `Failure` | none observed | `task_complete.error` | `ERROR_MESSAGE.error`; `GENERIC/ERROR` and `GENERIC/INVALID` are failed tool results |

## What does not fit, and who owns it

- **Turn in flight, and "is it running".** No record has it. Owned by the event stream and the process.
- **Cancel.** Antigravity leaves nothing (the cancelled step is a hole); Codex loses the half-streamed text and
  a steer accepted just before the interrupt. Owned by the stream's terminal signal; a reader may turn it into
  an `Interrupt` entry carrying an order at the last position it read.
- **Turn end for Antigravity**, and the exact end of a Claude turn (no end row; the result frame can arrive
  before the last row). Owned by the stream plus the record's closing entry, when the CLI writes one.
- **Which inbound message an Antigravity ordinary turn answers.** An exact ACP
  receipt proves the inbox acceptance. A legacy native marker can also identify
  the specific record row. The adapter ledger's text digest and pre-send file
  boundary propose a preview association and cannot place accepted input within
  the canonical record. Anonymous record input remains unmatched.
- **Errors that kill the process.** No record shows them.
- **Image bytes**, which the record keeps inline (Claude, Codex) or as a path (Antigravity); the projection
  takes images from the table of what we sent.

## Bounds and what is held

The projector's memory has a bound for every structure that could grow with a conversation (see the note above
`SEEN_LIMIT` in `projection.py`). Nothing is held for ever: a call still unanswered when its turn closes, or when the next
turn on its record begins, is abandoned (it no longer keeps the record from a quiet point; its late result is still
paired); a result whose call has not been read is held for a
bounded number of entries (`HOLD_ENTRIES`) and is then released as a top-level
item with an `ORPHAN_RELEASED` anomaly.

## Origins

A row or a queued command may carry `origin.kind`. The parser keeps what the row says (`HumanInput.origin`: the kind, the
cause the harness vocabulary has for it and the notice the row would be) and decides nothing; the projection decides, in
this order, for a user row and a queued command alike: (1) the row's wire id is one of the inputs we sent (`SentInput`):
it is ours and it settles, whatever origin the row names (the records we have of the SDK path show no origin on our own
inputs, so what a CLI tags them with is unknown, and an input that is not settled is sent again, which the CLI would receive
twice); (2) the origin is one `harness_cause` knows (`task-notification`, a timer): a notice; (3) no origin, or `human`
(what a newer CLI puts on what a person typed): an input we did not send, shown as unmatched; (4) any other origin: an
anomaly (`origin/<kind>`) that is reported and puts nothing on the timeline, because nothing can say what it is.
A row of kind (4) that no running turn absorbed still opens a turn the CLI started by itself: a message of a sub-agent
does (`origin.kind` `peer`, on an `isMeta` row with `turnOrigin` `peer`), and the inputs it absorbs belong to it, not to
the closed turn before it. An anomaly is reported once per (type, detail) within the latest `REPORTED_LIMIT` ones the projector remembers, so a restart
reports it again. The sample in the format of a long session (`claude/transcript/tests/fixtures/long_session`) pins
this, and that the bookkeeping rows of such a session are ignored and not reported.

Antigravity supplements the vendor record with verified native reasoning timing facts, because its
transcript omits durations present in the trajectory. The [adapter contract](../antigravity/docs/antigravity.md#native-reasoning-measurements) describes the separate atomic sidecar and its unknown-data behavior. Timeline items and deliveries are still read-time projections.
