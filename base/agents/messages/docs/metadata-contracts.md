# Message metadata contracts

The load-bearing wire contracts of `base/agents/messages/` (`kwargs.py` and
`reply_intent.py`) — the places the `meiva_*` metadata vocabulary and reply
routing prefix leave that package and other components (agent, gateway,
insights, frontend) depend on them.

Parent: [Message Metadata Contract](kwargs.md).

## Compact summary header

`COMPACT_SUMMARY_HEADER` opens every replacement compact summary. Since the
summary travels as one system note (`compose_summary_message` wraps header and
summary in `wrap_system_note`), the header is the note's first line rather than
the message's first characters. `is_compact_summary_text` is the one classifier
for it: it accepts the wrapped form and the legacy `[system] …` opening of a
summary stored before the note carried tags, so the context breakdown keeps
bucketing old history correctly.

## Assistant text visibility

In `user_delivery_mode=prefix` (the compatibility default), the system prompt
instructs models to start each assistant text block with `MEIVA_DISPLAY_TO_USER`
or `MEIVA_HIDE_FROM_USER` on its own first line. The parser accepts optional
leading whitespace before either marker and treats any following separator —
a line break (`\n` / `\r\n`), horizontal whitespace (` ` / `\t`), direct body
text with no separator, or a bare/whitespace-only marker — as valid, stripping
the marker plus horizontal whitespace and at most one line break (preserving
indentation on later lines). The marker is parsed only once at the start of the
block; streamed text cannot be retracted or overwritten mid-message, so
outputting a marker a second time does not replace earlier output.
`MEIVA_DISPLAY_TO_USER` puts a non-blank body in the main conversation for
direct answers and meaningful user-facing updates. `MEIVA_HIDE_FROM_USER` puts
the body in Details, which the user can expand and read. A complete marker with
no non-blank body is valid and projects to an empty Details item without
triggering a correction; a leading incomplete fragment that can still form
either marker is withheld while streaming (`""`, hidden) but remains invalid if
finalized. Other missing or malformed markers preserve the raw text in Details.
A `reply_visibility` system note for the model corrects only the closing text block of a turn a human is
waiting on: text without a marker is folded into Details exactly like a hidden block, so a block the agent's own
tool call follows (narration between calls) and any reply to a non-human wake (agent message, system note,
heartbeat) never triggers one. A later marked block replaces an earlier unmarked one as the closing text. The
native driver retries a malformed terminal reply once. The external harness driver sends the correction as a
separate turn with a distinct idempotency key and at most one retry; a human input that arrives during the run
makes it a human run.

`meiva_explicit_visibility` marks new checkpoint output. Native chat SSE carries the corresponding `explicit_visibility` field.
External harness activity snapshots carry the projected body and `user_facing`. Historical output without the marker retains
its wake-based projection. A fresh background wake includes a concise silent `Non-human wake.` reminder; the visibility rule remains resident in the system prompt rather than repeating on each inbound message, and wake source no longer decides new text visibility.
The frontend generates the marker constants from
`base/agents/messages/reply_intent.py`.

## Delivery modes and durable attention

`UserDeliveryMode` in `base/api_contracts/user_delivery.py` owns `naive`, `prefix`
and `sdk`. `MEIVA_USER_DELIVERY_MODE` configures the cluster default; the frozen
per-agent `user_delivery_mode` overlay selects another mode. `naive` displays
ordinary text; `prefix` requires an explicit display/Details prefix. `sdk` is
retired: configuration refuses it, and it survives only as the label of stored
publications and turn rows written before the retirement.

`meiva_user_delivery_mode` records the mode as a plain string on native messages,
so checkpoint serialization needs no custom Enum type. `delivery_mode`
and `source_message_id` travel on chat SSE. Source identity keeps the durable
attention record attached to the same bubble across streaming and compaction.
Historical messages without the field retain their existing metadata semantics.

Visible native/prefix and harness messages create durable `agent_publications`
records. SDK publications may carry reply suggestions for the independent
composer service. Each agent has one seen position, the newest delivery id the user has
seen (`agent_publication_seen`, monotonic); unread means a delivery past it. Opening the agent in a
visible page advances it (`POST /api/keyed/v1/agents/{id}/user-messages/seen`, `up_to_id` bounded by
the agent's newest delivery) and the user-messages feed returns it as `seen_id`
([decision](../../../../docs/decisions/frontend/ui/2026-11-10-restore-unread-dot.md)). A delivery
carries no per-record read state. Ask stores persistent questions
separately; their pending state clears only on answer or explicit close. These records live
independently of `to_user.md`. Pending excerpts are reinjected after compaction,
and the SDK reader retrieves complete records.

Native and harness delivery mirrors attach to loaded Timeline items without
injecting unloaded history or changing item IDs. The unread queue retains those
records across pagination and compaction. SDK publications remain independent
Timeline entries because they have no corresponding assistant-text item.

See [the delivery-mode decision](../../../../docs/decisions/engineering/notifications/2026-11-06-user-delivery-modes.md)
and [meiva.ui — User Interface](../../../../meiva/docs/ui.md).
