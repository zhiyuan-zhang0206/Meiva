# Timeline rendering

`build_timeline_items` projects Meiva Harness checkpoint messages into logical blocks.

Inbound and attach messages render text only: a historical multimodal inbound's
base64 image blocks are dropped (thumbnails ride on `meiva_image_urls`, with 1:1
intrinsic pixel sizes projected onto `TimelineItem.image_dimensions` from
`meiva_image_dimensions` or legacy inlined data URIs so thumbnails reserve their
final frame before decode), while
delivered upload batches (`system:upload`) carry structured file metadata on
`meiva_upload_files` (projected as `TimelineItem.files`, including optional
`width`/`height` for image uploads); an attach's
data-URI images ride on `images` with per-image captions and `image_dimensions`. The system prompt is
item 0, `created_at=None`. A compact item prefixes the payload with the
wall-clock ts when the timestamp policy is on and carries the producing run as
`compact_id`. Signature-only / redacted thinking blocks render nothing. The note timestamp split is its own node: [Note timestamp policy](note-timestamp-policy.md).

## Tool-call block offset

Code items come from the normalized tool_calls view — one provider-agnostic rule (anthropic tool_use content blocks; gemini / openai tool_calls-only shapes). block_idx = <distinct text/thinking block indices> + <ordinal in tool_calls>: a set, so a signature-only thinking block sharing a sibling's index does not inflate the offset. The streaming side computes the same offset (meiva_harness/agent/graph/_callbacks.py); SSE ids equal committed snapshot ids.

## Managed harness previews and recorded history

The Host shows streamed replies and work in an in-memory overlay. Reconnects can
recover its current snapshot while the turn is active. The overlay is expendable:
a dropped preview or a Host restart leaves the recorded conversation intact.
The Host settles input ownership and materializes the conversation from provider
records, so the same records determine history after a live turn or a cold scan.
An interrupted preview disappears if the provider never recorded the text.

The overlay shares Timeline v4 upsert and delta frames so clients can render both
using their normal timeline renderer. A preview item has its own identity and
orders after history while active. Its sequence and revision are local to the
overlay. A preview with an inbox ID places the matching durable input at this
position. The browser excludes preview coordinates from read watermarks and
reconnect cursors. It applies the durable replay and retires the matching overlay
together at the replay's run-state frame.

## Tool calls and outputs: the order of the model's context

The calls of one model message stand together, and their outputs follow in the order of the calls:
`call 1, call 2, output 1, output 2`. Each output names its call in `parent_item_id`. An output row
opens when its call is made, because it shows how long the tool runs.

`base/lm/harness/session/transcript/call_order.py` holds the one rule. A new call goes before the outputs that stand
last if their calls belong to the same model message, or if they still ran when the call was made.
The Host applies it in the live overlay and again when it projects the provider record.
How each harness shows which calls belong together:

| Harness | Live | Record |
|---|---|---|
| Claude Code | the message id in the call's `block` | `message.id`; an output can be recorded between two calls of a message |
| Antigravity | the planner row in the call's `block` | all calls of a planner row precede the outputs |
| Meiva Harness | all calls are sent before the first one ends | the message holds all calls |
| Codex | calls that run at the same time; no message is named | the start and end of each command, in milliseconds |

Codex calls of one message that ran one after the other stay `call, output, call, output`.

A session attached through the Bridge follows the same rule. Its reader names for each new item the
one that it follows and for each output its call (`follows` and `output_of` of `BridgeProjection`,
set by `external_bridge/core/context_order.py`), and the Host puts the row there. For Claude Code and
Antigravity it reads the record, so an output row opens when the call has ended. For Codex it reads
the live events; calls that it reads only from the thread's history have no times and alternate. A
row that the Host already has keeps its place when the Bridge reads the session again.

## Read-time assistant visibility (`reply_mode`, `non_human_wake`, `explicit_visibility`)

`timeline_items` persists raw, unmutated
`assistant_message` payloads and objective provenance metadata (`reply_mode`,
`non_human_wake`, `explicit_visibility`) with no `user_facing` column.
Python (`evaluate_assistant_visibility` / `evaluate_item_visibility`) computes `(display_text, user_facing)`
statelessly at read time using the shared protocol in
`base.agents.messages.reply_intent`. External Bridge assistant items carry complete
text blocks. They honor explicit visibility markers and keep unmarked replies visible.
Reply suggestions use only read-time user-facing replies.

## Reasoning timing

Each thinking block carries its own per-block duration (meiva_reasoning_ms_by_block, keyed by block_idx); the turn-level reasoning tokens attach to the FIRST thinking item only; historical messages keep None rather than an invented value. Provider-native reasoning is folded to canonical thinking blocks on a copy — the stored message stays provider-native.

## Attach caption pairing

Each image's caption is the text block immediately before it (interleaved attach pack) — structural pairing, no text parsing. An attach image without a preceding caption block is an old stored shape and fails the read; the final migration rewrites legacy attach messages. Only data: URLs are exposed; other media never leaks into payload or images.

## Human-message fallback

Tagged framework HumanMessages take explicit branches; anything left — pre-tag history, retired marker types like the old LLM-cancel — renders as a system_marker with source=None, which the frontend renders as a plain Note; an untagged system note is the same case.

## External harness record projection (`activity_pending`)

A CLI's record rows are projected into items by
`mmhr/agent_host/history/transcript_timeline/` (see
[reading a record](../../../../../base/lm/harness/docs/transcript-projection.md)). An unanswered
tool call of a running external turn carries `activity_pending=True` until its result arrives
(`activity_pending=None`). The reply-suggestion excerpt consumes only completed user-facing chat
blocks.

## Tool outcome (`tool_is_error`)

A `tool_call_output` says whether its call failed: an error, a refusal or an interruption.

| Source | Read from |
|---|---|
| Meiva Harness | the output message's `meiva_exec_status`; `failed`, `timed_out` and `cancelled` are failures, `not_run` and `unknown` say nothing |
| Claude Code | the result block's `is_error` (also set for a command that exits nonzero) |
| Codex | the item's `status`, a command's nonzero exit code, an MCP result's `isError` |
| Antigravity | the result row's `status` and `exit_code`, or the exit-code header of a row without that field |

The value is absent while the outcome is unknown: a call still running or moved to the
background, and a row stored before the host recorded it.
