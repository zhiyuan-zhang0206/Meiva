# Timeline deep collapse

`runs.classifyItem` classifies items as primary (user-facing agent replies + human inbound, always visible directly in flow without a card-toggle header, and `status:failed` notes, whose card starts expanded; see [markers](markers.md)) / secondary (thinking / code / output, non-user-facing `agent_chat` with `user_facing === false` from background wakes, inter-agent messages, system inbound, compact, system_prompt, and all other rendered system markers including background tasks, errors, retry/status notices, and unrecognized sources), while `isSilentTimelineItem` skips non-rendering items (`compact_done`, `cancelled`, `status:Cancellation requested.`, `compact_request:*`, and hidden `[files]` companions) so they never split a turn or add empty vertical gaps — note markers are no longer among them: every `NoteTag` the agent read now renders. A non-user-facing chat item remains in Details even when it is the latest output. A reply consisting solely of standalone Markdown comments or reference definitions has no visible row when the shared Markdown parser produces no visible content. Code, links, illustrations, math, and text still separate work blocks. All adjacent secondary items — including across compact summaries and historical compact boundaries — merge into one `TurnBlock`. Turns start collapsed until the reader opens them. An opened turn's body flows at its natural height in the timeline — no inner `ScrollArea`, no viewport-relative cap, whether it is historical or the live one (revoking the 2026-11-07 half-viewport rule and its full-height successor). A finished block is as tall as the work really was and the reader scrolls the timeline itself (expanding a turn calls `notifyBlockExpanded` so layout growth never pins the viewport to the tail); the ongoing block follows the scroll rules described in [The expanded live block](live-block.md). Expanded turn headers stick `8px` below HeaderBar (52px from the top) with an opaque, square-cornered surface, `2px` top padding (`pt-0.5`), `10px` bottom padding (`pb-2.5`), `4px` between header rows (`gap-1`), and a non-layout `8px` opaque `::before` ceiling mask covering the `44px..52px` gap below HeaderBar (preserving `10px` total opaque breathing room when sticky). Collapsed headers share the same `2px` top padding (`pt-0.5`), with `2px` bottom padding (`pb-0.5`) and rounded corners, so expanding, collapsing, and collapsing from the sticky state never shift the title line vertically. Each `TurnBlock` isolates its stacking context (`isolate`) so its sticky header (`z-20`) stays above its own detail rows without its `::before` mask covering the preceding primary message's hover chrome (`CARD_FOOTER_CLS` at `z-10`). Hover and keyboard focus highlight the title text inside the narrow `w-fit max-w-full` disclosure button (`[data-testid="turn-toggle"]`) sitting within the full-width sticky header container (`[data-turn-header]`), so only the title text and chevron are clickable — empty space to the right, the expanded action summary, and SDK chips are non-clickable. On hover-capable devices the collapsed chevron appears on hover or keyboard focus. It stays visible while expanded, and on touch devices where hover is unavailable. The chevron reserves its space immediately after the title text. The expanded body uses indentation to group its contents. Primary message headers keep their existing flow. Individual detail headers (`[data-testid="card-toggle"]`) use the same narrow `w-fit max-w-full` button, chevron, and title highlight in normal flow.

Inside an opened `TurnBlock`, live (`Working`) or settled (`Worked`) alike, every
item starts collapsed except the agent's text output (`agent_chat`,
`CardConfig.fixedDefault`). Attachments, peer/external/system
inbound messages (categorized by source into `Shell`, `Watcher`, `Schedule`, or
`System`), system prompts, thinking, code, output, and all non-silent `system_marker`
cards (`Note`, `Memory`, lifecycle, `Background task`, `System notice`,
`Error`) start collapsed and open individually on
click. The live turn has no rule of its own.

Secondary item headers omit token/line count suffixes (`Thought for Xs`, `Ran in Xs`, `System prompt`) and system markers (`Memory`, `Note`, lifecycle) use the same borderless monochrome header chrome without colored accent overrides. A turn's expanded state is a pinned map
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

The collapsed turn strip shows a single status line. Expanded turns show the counts of turns, messages and other items on a separate line beneath the status, followed by SDK-call chips and the detail rows where present. While `turnActive` is true, the trailing `TurnBlock` is the live window (`data-live-activity-window="true"`, using the timeline as its scrollport). Before the first work item arrives the same `TurnBlock` stands there with its header alone, without a disclosure chevron. Its suppression during source and reader loading is owned by [the loading ring](loading-ring.md).

### One Working row

At most one Working row stands in the timeline, and always at its end. It is there
while the agent is active (a turn runs, or a message waits for one) and the timeline
does not end on a reply. This holds for every harness, and for a turn the Host runs as
for one of an attached session. A work block that a later human message follows is
settled, and the row renders below the last message.

The row is one `TurnBlock` from the send to the reply: `groupTimelineSegments` names
the slot after the first of the messages directly above it, so it stays the same
element when the Host takes the message, when the turn opens, when a second message
follows, and when the first step arrives.

No Working row stands under a reply, neither while it streams nor once it is complete.
The next step brings the row back. A completed reply is often the end of the turn, and
a row there would flash until the run state says so.

The disclosure requires a visible detail row. Empty reasoning starts and code
starts without a tool name or content supply timing or a pending status.
Before a reply the active block can show that status as an inline row. A live
execution can also show its status inside a block with details. Completed
output counts as a detail even when stdout and duration are absent. After a visible reply, a
trailing run with only those placeholders adds no row, even while the harness
stays running for background work. The reply and earlier details remain
readable. A new input, a return the parent receives, or fresh parent steps can
present work again. The timeline does not infer a background task or its phase
from the agent's running status.

The work-block timer counts from the submitted message (`docs/decisions/frontend/ui/2026-12-24-work-timer-from-submission.md`). `model/work-span.ts` holds the rule:

- **Server clock.** Runtime events carry their observed `started_at` and `ended_at` in UTC with millisecond precision. Historical rows with unknown timing have null timestamps. Live drafts carry a start and gain an end when done. The runtime pool uses the first valid `server_now` to compute a browser offset.
- **Start.** The block starts when the message that started its first work was submitted (the row's `created_at`, the time the Host received it). Time in the queue counts. Of messages read together the first counts; one that was read before the next was submitted, and got neither work nor a reply, does not. A block whose first item goes on in the same turn (`turn_id`) after a reply starts when that reply was complete, unless a message stands first. Work without a message starts with its first timed step.
- **End.** The block ends when the reply below it began to appear (`started_at`, which the Host keeps from the live row), or, for a reply that nobody saw begin, when it was complete (`created_at`). Without a reply it ends with its last item.
- **Working** counts from the start to now, and **Worked** from the start to the end. The seconds of a running row never go down, also when the Host's time replaces the one of the send or the browser's clock offset is corrected. Worked rounds to the nearest second, because the page learns of a reply a moment after the Host saw it begin; it therefore does not show less than the last Working.
- **Reload.** Both ends come from the Host, so a reload, another device and an old conversation show the same number. The latest timeline page samples the Host clock so a relay host does not set the time base. While the rows above the first loaded block are not loaded, its start is not known: a running block counts from the start of its turn (`turn_started_at`), and a settled one reads "Worked".
- **Several turns.** A block can span multiple turns, including waits between them, when no primary message splits it. Standing context — the system prompt, an untimestamped note, and a `harness_handoff` marker — never sets either end: a switch is stamped when it committed, which can be many hours before the new harness's first turn.
- **Per-item durations.** Thinking, code and execution use the item's own start and end. A tool call's chip reads "Writing tool call for Xs" while live and "Wrote tool call for Xs" when done, for an external harness's tool and a native Code Mode block alike; a native block with neither calls nor timing reads "Tool call". The output has its own row: it opens when the call is written, reads "Running for Xs" while the tool runs and "Ran in Xs" when it returns, followed by the tool of its call ([card chrome](card-chrome.md#tool-output-headers)). Calls that run at the same time read in the order of the model's context, every call and then every output, both while they run and after a reload. A live item measures from its start to the adjusted browser clock. Durations are clamped to zero for clock skew.

The active header reads "Working" for the first second, or for as long as no start is known, then "Working for Xs". It settles to "Worked" / "Worked for Xs". A settled span below one second displays as "Worked for 1s"; detail chips retain sub-second precision.

An active (`turnActive`) `TurnBlock` leads
its title with the working ring in place of the `Layers` icon (see
[the loading ring](loading-ring.md)); the ring turns in phase with every other
working ring on the page, stays in phase when the first step arrives, and gives way to the
`Layers` icon once the turn completes. The title text, disclosure chevron and
expanded summary stay static.

## Relationship to Other Nodes

- [Timeline View](timeline-view.md) — the renderer whose turn grouping and expansion this node owns.


### Work around a browser send

A human message opens the work slot of [the Working row](#one-working-row) from the
moment it is drawn. The slot is keyed to the first human row of its
stretch and sits after the latest one. Before details arrive it displays the
noninteractive Working row.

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
lands, idle settlement waits for the post-idle timeline fetch so the
reply and turn settlement apply in one store update with no blank gap or empty
Context flash. The Worked header goes on from the same start
for both native and external harnesses. Detail that first appears after the reply
is already shown inserts the Worked row above it, which moves the reply down by
one header row; live reasoning overlays normally arrive before the reply, so
this happens only when a harness records reasoning it did not stream.

On a Host-backed conversation, recorded work steps appear between the input and the reply. The same disclosure and auto-expand preference apply, including while reply text is streaming. All recorded steps are available in the block, with only the nearby rows mounted by the timeline window. Host steps without time evidence use the undated header. Imported message bodies alone do not create steps.
