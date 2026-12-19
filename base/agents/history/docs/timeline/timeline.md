# Timeline rendering

`build_timeline_items` projects Meiva Harness checkpoint messages into logical blocks. The host indexes each committed block and the gateway resolves its body from the recorded checkpoint. Reply suggestions use the same source projection. The Web and CLI read `/api/agents/{id}/timeline/v2`, whose event sequences are independent of checkpoint positions.

Meiva Harness body reads are grouped by agent, epoch and sealed checkpoint. Gateway workers
reuse one dictionary-row pool per Gateway lifespan and run at most four checkpoint
reads concurrently across pages and quotes. Each batch still checks its epoch and
manifest in a read-only transaction and verifies body locators before presenting
them. When the page deadline expires, queued work is canceled and unreturned
bodies report a timeout. Started reads finish under the PostgreSQL statement
budget and release their connection.

A V2 page can include prior turn openings as edge metadata. This lets the
reader place work after a timed human pickup when the provider's opening
falls before the page. Within one page of retained sequence numbers, the
gateway finds the preceding visible event alongside the page. It then
batches exact opening keys for the affected turns. Openings in this metadata have the same epoch and context
as the page activity. They do not change the visible items, scan limits,
or active turn state.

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

Code items come from the normalized tool_calls view — one provider-agnostic rule (anthropic tool_use content blocks; gemini / openai tool_calls-only shapes). block_idx = <distinct text/thinking block indices> + <ordinal in tool_calls>: a set, so a signature-only thinking block sharing a sibling's index does not inflate the offset. The streaming side computes the same offset (agent/graph/_callbacks.py); SSE ids equal committed snapshot ids.

## User-facing polarity (`user_facing`)

Every `TimelineItem` carries `user_facing`. For new `agent_chat` items,
`ai_message_items` uses `meiva_explicit_visibility` to select the first-line
visibility protocol in `base.agents.messages.reply_intent`. The projection
strips valid markers, preserves malformed text in Details, and keeps block
indices stable. Older checkpoints without that flag use their wake-based
projection. Reply suggestions use only user-facing chat.

## Reasoning timing

Each thinking block carries its own per-block duration (meiva_reasoning_ms_by_block, keyed by block_idx); the turn-level reasoning tokens attach to the FIRST thinking item only; historical messages keep None rather than an invented value. Provider-native reasoning is folded to canonical thinking blocks on a copy — the stored message stays provider-native.

## Attach caption pairing

Each image's caption is the text block immediately before it (modern interleaved attach pack) — structural pairing, no text parsing. Legacy attach messages (one caption block then all images) cannot recover per-image lines and fall back to the legacy all-text-then-all-images layout. Only data: URLs are exposed; other media never leaks into payload or images.

## Human-message fallback

Tagged framework HumanMessages take explicit branches; anything left — pre-tag history, retired marker types like the old LLM-cancel — renders as a system_marker with source=None, which the frontend flags as the red UnknownMarkerChip. Fail-loud is deliberate: a red chip on rare historical rows beats a silent mis-render; an untagged system note is the same case.

## External harness record projection (`activity_pending`)

The host indexes a human pickup when the runner hands the input over, so the
pickup's sequence can precede provider rows that the model produced before it
read that input. The provider record is the causal order. When record recovery
seals rows, it saves record-order facts (`pickup_order.py`):

- **Input position.** For each picked-up input whose position the record shows
  (a projected inbound row, a Claude Code merged send, or the Antigravity input
  ledger's bound offset), a `timeline-pickup-input:` fact keeps the record
  offset and block. Saving a new position also marks every row of that binding
  sealed after the pickup but placed earlier in the record.
- **Rows sealed before the position is known.** A row whose input position is
  not yet recorded is marked when it provably began before the pickup: its
  record timestamp lies before the pickup's second (Antigravity stamps whole
  seconds, so the same second proves nothing), or the host observed the block
  start before the pickup. The position, once recorded, settles the rest.

Only provider rows inside a turn are marked, and only against pickups indexed
after that turn opened. A row recovered without a turn (no live observation)
keeps its sequence order. Each mark is a `timeline-before-pickup:` fact for the
earliest such pickup. A V2
provider row then names that input as `before_pickup_id`, looked up in the page
read's own SQL round trip, and the browser places the row immediately before the
pickup. The fact carries no delivery or publication authority. Rows sealed
before a later position backfill keep their earlier page copy in an open browser
until it reloads the window.

External harness timelines are projected on demand from each CLI's session record
(`base/agents/history/transcript_timeline/`, ids `h<offset>.<n>`; see
[reading a record](../../../../lm/harness/docs/transcript-projection.md)). An unanswered
tool call in an open turn carries `activity_pending=True` on its `agent_code` item until
its result lands in the record (`activity_pending=None`). The gateway clears
`activity_pending` when the agent status, re-read after the record RPC returns, is `idling` or
`terminated`: an aborted transcript can end with an unmatched tool call forever.
Running agents retain the record's live activity flags across Claude Code,
Codex and Antigravity. The reply-suggestion excerpt
consumes only completed user-facing chat blocks.

## Runtime timeline reads

The gateway pages by sequence using `before_seq`, `after_seq`, or `around_seq`.
A Meiva Harness event names its source checkpoint and block. An external event names
its provider record binding and verified byte range. The gateway can serve
events from several harness epochs in one page while the current turn keeps its
own context. Unavailable bodies carry their resolution status.

The historical timing backfill reads measured durations from source records.
Meiva Harness checkpoint observations retain reasoning and execution durations.
Provider timing evidence retains measured external reasoning durations.
These observations can fill an indexed event's protocol timestamps when a
source supplies the required time anchors.


## Live Chat pages

Managed Live Chat reads inbox rows and published CLI-origin turns from one snapshot, gives every
row a stable `timeline_key` and one stored per-agent `agent_timeline_row.seq` allocated in the
writer's transaction. The sequence orders inbox rows, publication events and publication-bearing
CLI-origin turns; an inbox row keeps `inbox:<inbox_id>`, a CLI turn keeps
`cli:<after_inbox_id>:<publication_id>`, and each managed row carries `timeline_seq`. A reply-bearing
inbox row also carries `publication_seq`, the sequence of its publication event. A CLI turn is a
top-level `entry_kind: "cli_turn"` row, never nested under an inbox row; it sorts by its write-time
sequence, after any row already written including a pending inbox row, while `after_inbox_id`
remains its usage-attribution anchor.

One opaque `next_cursor` continues the page: managed cursors encode `seq1:<seq>`; an attached
home keeps `attached:<binding>:<signature>:<upper>:<native>:<mmh_seq>`, with one MMH sequence
stream beside the provider-record stream. Request `before` for a descending read or `after` for an
ascending read; a cursor from another home, binding, record signature, direction or a malformed
value is rejected. The page keeps at most `limit` rows and the managed 512 KiB complete-row byte
budget; a cut resumes after the last accepted row, including a CLI turn. Hidden legacy
`harness_turn` rows are skipped before counting. Unread, last-message, the read bound and history
seen flags compare the same stored sequence; `publication_id` remains the publication identity for
quotes, history and links. Prior-message history keeps its separate `before_prior_id` /
`next_before_prior_id` cursor.
