# Timeline deep collapse

`runs.classifyItem` classifies items as primary (user-facing agent replies + human inbound, always visible directly in flow without a card-toggle header) / secondary (thinking including `llmWaiting` keepalives / code / output, non-user-facing `agent_chat` with `user_facing === false` from background wakes, inter-agent messages, system inbound, compact, system_prompt, and all rendered system markers including background tasks, errors, retry/status notices, and unrecognized sources), while `isSilentTimelineItem` skips non-rendering items (`compact_done`, `cancelled`, `status:Cancellation requested.`, `compact_request:*`, and hidden `[files]` companions) so they never split a turn or add empty vertical gaps — note markers are no longer among them: every `NoteTag` the agent read now renders (user ruling 2026-11-09). A non-user-facing chat item remains in Details even when it is the latest output. A reply consisting solely of standalone Markdown comments or reference definitions has no visible row when the shared Markdown parser produces no visible content. Code, links, illustrations, math, and text still separate work blocks. All adjacent secondary items — including across compact summaries, historical compact boundaries, and live transition buffers — merge into one `TurnBlock`. Turns start collapsed unless the final turn is active and Display → Timeline `display.expand_working_block` is enabled. An opened turn's body flows at its natural height in the timeline — no inner `ScrollArea`, no viewport-relative cap, whether it is historical or the live one (user ruling 2026-11-09, revoking the 2026-11-07 half-viewport rule and its full-height successor). A finished block is as tall as the work really was and the reader scrolls the timeline itself (expanding a turn calls `notifyBlockExpanded` so layout growth never pins the viewport to the tail); the ongoing block follows the scroll rules described in [The expanded live block](live-block.md). Expanded turn headers stick `8px` below HeaderBar (`top-[52px]`) with an opaque, square-cornered surface, `2px` top padding (`pt-0.5`), `10px` bottom padding (`pb-2.5`), `4px` between header rows (`gap-1`), and a non-layout `8px` opaque `::before` ceiling mask covering the `44px..52px` gap below HeaderBar (preserving `10px` total opaque breathing room when sticky). Collapsed headers share the same `2px` top padding (`pt-0.5`), with `2px` bottom padding (`pb-0.5`) and rounded corners, so expanding, collapsing, and collapsing from the sticky state never shift the title line vertically. Each `TurnBlock` isolates its stacking context (`isolate`) so its sticky header (`z-20`) stays above its own detail rows without its `::before` mask covering the preceding primary message's hover chrome (`CARD_FOOTER_CLS` at `z-10`). Hover and keyboard focus highlight the title text inside the narrow `w-fit max-w-full` disclosure button (`[data-testid="turn-toggle"]`) sitting within the full-width sticky header container (`[data-turn-header]`), so only the title text and chevron are clickable — empty space to the right, the expanded action summary, and SDK chips are non-clickable. On hover-capable devices the collapsed chevron appears on hover or keyboard focus. It stays visible while expanded, and on touch devices where hover is unavailable. The chevron reserves its space immediately after the title text. The expanded body uses indentation to group its contents. Primary message headers keep their existing flow. Individual detail headers (`[data-testid="card-toggle"]`) use the same narrow `w-fit max-w-full` button, chevron, and title highlight in normal flow.

Inside an opened `TurnBlock`, live (`Working`) or settled (`Worked`) alike, every
item starts collapsed except the agent's text output (`agent_chat`,
`CardConfig.fixedDefault`; user ruling 2026-11-22). Attachments, peer/external/system
inbound messages (categorized by source into `Shell`, `Watcher`, `Schedule`, or
`System`), system prompts, thinking, code, output, and all non-silent `system_marker`
cards (`Note`, `Memory`, lifecycle, `Background task`, `System notice`,
`Error`, `Unrecognized system_marker`) start collapsed and open individually on
click. The live turn has no rule of its own.

Secondary item headers omit token/line count suffixes (`Thought for Xs`, `Ran in Xs`, `System prompt`) and system markers (`Memory`, `Note`, lifecycle) use the same borderless monochrome header chrome without colored accent overrides (user ruling 2026-11-01). A turn's expanded state is a pinned map
keyed by a reconciled turn key (`useTimelineGroupWindow` matches surviving
members from newest to oldest within the same thread so `virtualKey` and manual
overrides stay stable across both streaming commits and front-of-turn
`prependOlder` / `trimOldestWhileFollowing` mutations, while `data-item-id` and
`data-turn-id` continue reflecting the current first member's `item_id`): a click flips the currently rendered state and pins it, so the choice
survives defaults that flip on their own — including the final turn settling or becoming historical; absence from the map follows
the historical/trailing default. Per-item overrides also pin the state the reader picked, including when the
live turn settles. Pinned state is scoped per thread — item ids are
message indexes local to each thread, so an unscoped map would resurrect another
conversation's choices. Copy joins the timestamp in the same borderless hover band (`CARD_FOOTER_CLS`)
under settled human bubbles, primary agent replies, and expanded copyable
secondary messages inside work blocks (see [card chrome](card-chrome.md));
thinking, tool calls and notes carry none.

## Turn timer and single-line collapsed strip

The collapsed turn strip shows a single status line. Expanded turns show the counts of turns, messages and other items on a separate line beneath the status, followed by SDK-call chips and the detail rows where present. While `turnActive` is true, the trailing `TurnBlock` is the live window (`data-live-activity-window="true"`, using the timeline as its scrollport). Before the first work item arrives, an active qualified source shows an unboxed inline `PendingLiveActivityWindow` (`Working for Xs` header row without a disclosure chevron) when the timeline is empty or ends on a human prompt. Its suppression during source and reader loading is owned by [the loading ring](loading-ring.md).

A queued message keeps the composer in its active state and appears in the
pending strip. The selected timeline shows live activity once V2 receives the
turn's record or draft. Runner pickup makes the message visible. Provider
acceptance remains a separate runtime event.

Work is placed across a pickup by causal order, not by delivery order. A
provider row that the record places before the model read a picked-up message
carries that message's `before_pickup_id`, and the store places it immediately
before the pickup, in sequence order, live and on reload. A live draft that
began before a pickup in its scope stays above that pickup, whether or not the
pickup has been matched to a turn yet. A confirmed reasoning, tool or output
row without `before_pickup_id` (history indexed before record-order facts
existed, or a row whose position is still unknown) keeps the earlier rule: it
moves before a pickup matched to its open turn when it started before that
pickup. A retained terminal at or before an in-turn pickup keeps the prior turn
closed even when it was indexed after the pickup. A late seal's timestamp
remains on the canonical event.

Live Working only ever sits at the bottom of the timeline. Once a human message
leaves the pending strip, any Working row (the live `TurnBlock`, the prompt's
pending slot, or `PendingLiveActivityWindow`) renders below it; nothing above a
picked-up message keeps a live clock.

- When work or a reply sits between the earlier prompt and a message picked up
  mid-turn, that section settles above the message at once: a work block shows
  `Worked`, closed at the pickup timestamp, and a reply still streaming keeps
  growing in place above the message. The Working row below the message starts
  at the same pickup timestamp, and work that later arrives for the message
  takes over that clock without a jump.
- When nothing visible separates the messages (a fast double send before any
  work), nothing settles between them and the Working row below the last
  message keeps the clock it already had, measured from the active turn start;
  it does not restart at the later message.

Additional queued inputs leave the current work block active. `tests/e2e/visual/test_pending_pickup.py` covers arrival and claim on an
empty timeline, after a stale prompt, and after an earlier work block.

The disclosure requires a visible detail row. Model keepalives, empty reasoning
starts, code starts without a tool name or content, and empty output from an
execution start or streaming keepalive supply timing or a pending status.
Before a reply the active block can show that status as an inline row. A live
execution can also show its status inside a block with details. Completed
output counts as a detail even when stdout and duration are absent. After a visible reply, a
trailing run with only those placeholders adds no row, even while the harness
stays running for background work. The reply and earlier details remain
readable. A new input, a return the parent receives, or fresh parent steps can
present work again. The timeline does not infer a background task or its phase
from the agent's running status.

The work-block timer follows server-timestamp definition A (`docs/decisions/2026-12-04-runtime-protocol-time-and-turns.md`, user ruling 2026-12-04):

- **Server clock.** Runtime events carry their observed `started_at` and `ended_at` in UTC with millisecond precision. Historical rows with unknown timing have null timestamps. Live drafts carry a start and gain an end when done. The runtime pool uses the first valid `server_now` to compute a browser offset.
- **Working.** The trailing block measures from its in-turn pickup when present, and from its first timed item otherwise. An empty live block uses the later of the active turn start and the last known timestamp, or whichever of the two is available. When the timeline ends on human messages, the last known timestamp is that of the first message in the trailing run of human messages, so a message sent right after another one does not restart the clock.
- **Owner Chat.** The zero-step window and subsequent work block share the persisted turn start. A settled block needs both persisted endpoints. The latest scoped timeline page samples the Owner clock so a relay host does not set the time base.
- **Opening evidence on history pages.** A retained scoped opening can travel
  alongside a history page as timing metadata without adding a row. A turn open
  before the pickup uses that pickup as its visual boundary. A turn opened
  after an idle pickup uses the actual opening. If the opening is outside the
  retained evidence, the first timed detail supplies the known start.
- **Worked.** The block measures from its first known start to the latest known end or start. Standing context — the system prompt, an untimestamped note, and a `harness_switch` marker — never sets either end: a switch is stamped when it committed, which can be many hours before the new harness's first turn, so a block that holds one starts at its first turn. A verified in-turn pickup closes the preceding section and anchors the next section at pickup, including the wait for the next provider step. A pickup that directly follows another human message has no section to close, so the section already running keeps its start. A block can span multiple turns, including waits between them, when no primary message splits it.
- **Turn boundaries.** The bodyless `turn_opened` and `turn_ended` events contribute timing without adding detail rows or counts. An opening marker immediately before the opening prompt belongs to the work after that prompt. A closing marker extends the final block when no visible reply precedes it. Marker-only blocks occupy no space.
- **Per-item durations.** Thinking, code and execution use the item's own start and end. A tool call's chip reads "Writing tool call for Xs" while live and "Wrote tool call for Xs" when done, for an external harness's tool and a native CodeAct block alike; a native block with neither calls nor timing reads "Tool call". A live item measures from its start to the adjusted browser clock. Durations are clamped to zero for clock skew.
- `tests/e2e/visual/test_working_clock.py` verifies I3 in Playwright using the backend-generated timeline pages and SSE frames. It covers reload, switching agents, reconnect, completion, idle cutoff and gap recovery.

The active header reads "Working for Xs" (or "Working" if no server start timestamp is present) and settles to "Worked" / "Worked for Xs". Positive spans below one second display as "1s" ("Working for 1s" / "Worked for 1s", user ruling 2026-11-21); detail chips retain sub-second precision.

Both `PendingLiveActivityWindow` and active (`turnActive`) `TurnBlock` title spans
share the sidebar's Silver Glint sweep (`.timeline-title-working` sharing
`.agent-title-working` / `agent-title-sweep` and locking `startTime = 0` via
`useSyncedShimmer`), crossing their text in step with the sidebar titles, staying in phase across the handoff and settling back to
static text without shimmer once the turn completes; the leading `Layers` icon,
disclosure chevron, and expanded summary remain unshimmered.

## Relationship to Other Nodes

- [Timeline View](timeline-view.md) — the renderer whose turn grouping and expansion this node owns.


### Work around a browser send

Once a browser-sent human message lands in the authoritative timeline, its work
slot is keyed to that human row and sits after the latest human row of its
stretch. Before details arrive the slot displays one noninteractive Working row
anchored on `active_turn_started_at`.

A reply mounts once its repaired Markdown holds a character that draws as text.
An empty start, whitespace, a pending visibility prefix, or bare syntax such as
`**` or a fence opener leaves the Working row in place. When a reply arrives with
no detail before it, the reply takes over the slot's key and position, so the
Working row and the reply's first text swap in one commit at one vertical
position. A settled direct reply leaves no Worked row, live, after idle, and
after reload. An external harness's live overlay reply and the transcript row
that retires it render in the same slot.

Observable reasoning, tools, and system notes keep the slot as the expandable
Work group, and the reply follows it. The group leaves live Working and settles
to Context or Worked in the same commit as the first drawable reply text, rather
than waiting for idle. When roster status leaves running before the final reply
lands over SSE, idle settlement waits for the post-idle timeline fetch so the
reply and turn settlement apply in one store update with no blank gap or empty
Context flash. The Worked header measures the server-time span of that work
block for both native and external harnesses. Detail that first appears after the reply
is already shown inserts the Worked row above it, which moves the reply down by
one header row; live reasoning overlays normally arrive before the reply, so
this happens only when a harness records reasoning it did not stream.

On an Owner-backed conversation, recorded work steps appear between the input and the reply. The same disclosure and auto-expand preference apply, including while reply text is streaming. All recorded steps are available in the block, with only the nearby rows mounted by the timeline window. Owner steps without time evidence use the undated header. Imported message bodies alone do not create steps.
