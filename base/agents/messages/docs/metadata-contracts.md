# Message metadata contracts

The load-bearing wire contracts of `base/agents/messages/` (`kwargs.py` and
`reply_intent.py`) — the places the `meiva_*` metadata vocabulary and reply
routing prefix leave that package and other components (agent, Host,
insights, frontend) depend on them.

Parent: [Message Metadata Contract](kwargs.md).

## Compact summary header

`COMPACT_SUMMARY_HEADER` opens every replacement compact summary. Since the
summary travels as one system note (`compose_summary_message` wraps header and
summary in `CONTEXT_SUMMARY_TAG.wrap`), the header is the note's first line rather than
the message's first characters. The one final migration rewrites stored
summaries that still start with the retired `[system] …` opening.

## Assistant text visibility

Every Agent replies in prefix mode: the system prompt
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
the body in Details, which the user can expand and read. What woke the Agent
decides the marker: the closing text after a peer message, schedule or platform
notice is hidden unless the human needs it, whatever the CLI's own prompt says
about reporting to the user (`_USER_ATTENTION` in
`meiva_meta_harness/agent_host/invocation/composer/guidelines.py`). A complete marker with
no non-blank body is valid and projects to an empty Details item without
triggering a correction; a leading incomplete fragment that can still form
either marker is withheld while streaming (`""`, hidden) but remains invalid if
finalized. Other missing or malformed markers preserve the raw text in Details.
An MMHR `reply_visibility` system note asks once for a reply that did not reach a human who waits for
it. The Host decides that between two turns, by the same rule for every harness
(`_stage_correction` in `meiva_meta_harness/agent_host/invocation/host_runtime/serve/delivery_loop/startup.py`):
either the closing text block has no valid marker, or the whole turn left nothing the user can see
(no visible text and no question). Each request is one `host_inbox` row of kind `reply_visibility`;
count those rows. The Host also writes a warning to its log for a person to read.
Text without a marker is folded into Details exactly like a hidden block, so a block the agent's own
tool call follows (narration between calls) and any reply to a non-human wake (agent message, system note,
heartbeat) never triggers the first kind. A later marked block replaces an earlier unmarked one as the closing text.
The hosted external harnesses receive visibility instructions in their prompt and project the
finalized reply.

`meiva_explicit_visibility` marks new checkpoint output. Meiva Harness chat SSE carries the corresponding `explicit_visibility` field.
Timeline v5 (`agent.db` `user_version = 5`) stores the raw, unmutated `assistant_message` payload alongside objective provenance in `meta_json` (`reply_mode`: `"naive" | "prefix" | "bridge"`, `non_human_wake`, `explicit_visibility`), with no persisted `user_facing` column. Both Python (`base.agents.messages.reply_intent.evaluate_assistant_payload_visibility`, wrapped by `meiva_meta_harness/domain/timeline/visibility.py`) and TypeScript (`ui/web/src/components/timeline/model/visibility.ts`) classify visibility and strip prefixes exclusively at read time; External Bridge rows (`reply_mode = "bridge"`) bypass prefix filtering completely. Historical output without the marker retains
its wake-based projection. A fresh background wake includes a concise silent `Non-human wake.` reminder; the visibility rule remains resident in the system prompt rather than repeating on each inbound message, and wake source no longer decides new text visibility.
The frontend generates the marker constants from
`base/agents/messages/reply_intent.py`.

## Delivery modes and durable attention

`UserDeliveryMode` in `base/api_contracts/conversation/user_delivery.py` owns `naive` and
`prefix`. Every new turn uses `prefix`, which requires an explicit display/Details
prefix; there is no setting that selects another mode. `naive` remains only to
read history recorded before prefix mode, where ordinary text was displayed. Any
other value, including the removed `sdk`, fails validation.

`meiva_user_delivery_mode` records the mode as a plain string on Meiva Harness messages,
so checkpoint serialization needs no custom Enum type. `delivery_mode`
and `source_message_id` travel on chat SSE. Source identity keeps the durable
attention record attached to the same bubble across streaming and compaction.
Historical messages without the field retain their existing metadata semantics.

Visible Meiva Harness/prefix and harness messages are assistant items in the per-agent
timeline, each with one stored sequence. Each agent has one seen position, the newest
publication sequence the user has seen (`publication_read_state.seen_seq`, monotonic); unread
means a publication event past it. The browser advances it through the chat view
(`POST /api/agents/{agent}/view`). A delivery
carries no per-record read state. Ask stores persistent questions
separately; their pending state clears only on answer or explicit close. These records live
independently of `to_user.md`. Pending excerpts are reinjected after compaction.

See [the delivery-mode decision](../../../../docs/decisions/engineering/notifications/2026-11-06-user-delivery-modes.md)
and [meiva.ui — User Interface](../../../../meiva/docs/ui.md).
