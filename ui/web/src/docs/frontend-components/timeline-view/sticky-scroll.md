# Timeline sticky scroll

## One anchor, one writer

The view anchor (`components/timeline/anchor`) holds the tail, an exact row and
viewport offset, or the tail bounded by an unread row. One writer
(`use-viewport-anchor`) applies it after each commit and through ResizeObserver
on the viewport and log. The same pass handles older pages, compaction, image
size, a streaming reply, and virtual spacer estimates. It also sizes the two bands
around the log before it holds the anchor: the slack below it
([sending and the bottom edge](send-anchor.md)) and the runway above it
([history paging](history-paging.md)), so their changes move nothing on screen.
The runway changes only in a pass that holds a place. The viewport uses
`overflow-anchor: none` so the browser does not also anchor the content.

A phone keyboard, a browser toolbar or a rotation changes the viewport's height
under the reader. When the viewport grows, the browser clamps a position past
the new end of the range. That clamp is not the reader's scroll: the writer
tells the two apart against the range the browser clamped to, before it resizes
either band. The clamp check allows 2 CSS pixels between the reported end and
the actual scroll offset. Rounding both CSSOM heights and aligning the edges
to device pixels can combine into a difference larger than 1 CSS pixel. Without
that allowance the runway can grow under a tail mistaken for reader movement. Opening and closing
the keyboard keeps the last row above the dock for a reader following the tail,
preserves an unread bound or a reader's row, and requests no older page.

A reader's scroll is read back from the DOM. Within 1px of the natural end,
the reader resumes following the tail. Before reaching it, the first readable
row and its offset preserve the reader's exact scroll position. The
pointer-dependent visibility zone for the down arrow is independent of tail
following. Upward wheel and touch intent release the tail before the scroll
event so a concurrent stream cannot pull back the reader. Placements set the
anchor through the same writer, including a quote, a toggle and the down arrow.
The arrow animates the move and releases the unread boundary.

## Opening a conversation

Each agent mounts its own view. A reader who left in history returns to the
saved row and offset. A memory bookmark takes precedence over a per-tab reload
bookmark. Retained rows can open on the saved row while the authority read is in
flight. A missing bookmark row is resolved by id and rank, then source locator,
content or compact coordinate. A row that is not loaded is searched for in older
pages while the rows stay hidden. A row saved with its `seq` is read back to
however far it lies; the search ends when the loaded rows reach past it. A row
without one gets up to 5 older pages (250 items). Either search ends after 10 s
in all. An unreachable bookmark falls back to the tail. A reader who sends, or
uses the down arrow, which shows during the search, ends it and goes to the tail.

A reader who left at the tail keeps a watermark of the last human message or
visible reply, including a partial reply's text. If native compaction archives
a row with a locator, its epoch and message or inbound identity with block
still locate it. A streaming row without a locator uses its source message,
block and kind when available. These stay stable when compaction re-keys the
row and moves it to an older rank.
On return, the entry seen cursor identifies unread deliveries, including those
that arrive during the opening's older-page reads after an initially empty feed.
When the watermark is loaded, the earliest eligible reply bounds placement.
Eligible replies follow the watermark or append non-whitespace text to the
visible partial reply at it, in either the active segment or an archive. They
are either unpublished or unread at entry. A late delivery for an earlier
row or the unchanged watermark still gets acknowledged after placement. The timeline
waits for the qualified snapshot on a tail return. When the conversation's rows
are [retained](../../frontend-data-flow/frontend-data-flow.md#retained-conversations),
they show at the tail while that read is in flight, and the boundary above applies
once it lands. A reader who scrolls, sends, or jumps first stays where they went.
The seen acknowledgement
waits until the opening rows are visible at their destination. A return
interrupted while loading leaves the old watermark and seen cursor available
for the next entry. With no eligible reply the view opens at the tail. A first
visit without a saved place opens at the tail.

The boundary includes the previous human prompt when it belongs to the same
continuous question and answer: the prompt is on the same compact rank and
only reasoning, code, code output, attachments or reply visibility metadata
intervene. An earlier chat, another inbound message, a wake or a lifecycle
marker ends the search. The scan uses the pagination rules for reattached
context, including current-rank compact summaries. A compact summary in an
older rank remains a boundary. If the watermark is missing or the scan
reaches the first loaded row through continuous work, placement uses the
same bounded older-page search as bookmark restore. Pages read to locate the delivery
count toward the five-page limit. At the bound, the best loaded reply can
still serve as the boundary. With no loaded candidate, the opening falls
back to the tail.

The writer opens as far down as the boundary permits. The scroll target is
`max(0, min(dockSafeEnd, boundaryTop - topSafeInset))`. The top clearance is
56px. The resting composer band is outside the viewport. The dock-safe end
is the natural end, which includes the slack for the composer dock's rise. Long
history ending in a short reply aligns to that safe end; long content keeps the
boundary at the top and lets the reply continue below. A conversation that
fits inside the viewport lays out from the top as usual and is never pushed
down to the viewport bottom.
The writer reapplies the bound as the reply grows or layout changes. Manual
scrolling takes over from the boundary.

The rows remain hidden under the loading ring while their opening location
resolves. [Cold fill](history-paging.md) can load older pages when the initial
page does not fill the viewport. A reload from the tail keeps no session
bookmark and uses the normal opening rules.

## Expanded turn headers

An expanded Work, Context or Details `TurnBlock` has an opaque header that
sticks at the 36px lower edge of `HeaderBar` and releases at the end of the
block. The toggle stays clickable there. Closing the block keeps the clicked
offset if the shortened timeline can reach it. A collapse that reaches the
natural end resumes tail following. The header sits above ordinary rows and
below the scrollbar and floating controls. Primary-message and nested card headers stay
in normal flow. A jump to a quote source inside the block adds the measured
title height to the reading offset. Ordinary scroll reads a row only once
some of it clears its expanded turn title.

The block body uses the timeline's single scrollport at its natural height.
The outer and inner virtual windows keep their spacer elements in that flow,
so the sticky header's containing block includes the unmounted rows. See
[the expanded live block](live-block.md) for the live case.

Event timestamps remain visible in message-card headers at narrow widths.
Standing context notes omit timestamps according to their item metadata.

## Relationship to Other Nodes

- [Timeline View](timeline-view.md) — the renderer whose one scroll surface this node owns.
- [Timeline deep collapse](deep-collapse.md) — the turns whose natural-height bodies the live-block rule keeps in place.
- [Sending and the bottom edge](send-anchor.md) — sends, the down arrow, and the slack for the composer dock and pending strip.

The shared Markdown visibility check excludes metadata-only replies from the
unread destination and the saved tail watermark. Candidate content waits for
the lazy Markdown parser before choosing the initial destination.
