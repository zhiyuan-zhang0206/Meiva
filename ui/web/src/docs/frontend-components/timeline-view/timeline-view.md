# Timeline View

`components/timeline/` renders the BackendTimelineItem list (chat / code / output / reasoning / system marker) and is the only item-list surface of a thread. Directory: `index`, `model/segments` (compact grouping), `model/reading-position` (reading position), `model/use-timeline-window` (bounded DOM), `card`, `item`, `buttons`, `markers`, `timestamp`, `reasoning-clock`, `runs` (turn grouping), `run-block`.

## Streaming rows

Memoization, clock ownership and announcements:
[Streaming rows](streaming-rows.md). Buffered, smoothed display of streamed text:
[Stream reveal](stream-reveal.md).

## Returning to an agent

The page keys each mounted timeline by agent and scopes its in-memory place
by page entry plus agent. A reader who left in history returns to their exact
row and offset. A reader who left at the tail returns to the dock-safe end
bounded by any unread content. A first visit with unread content uses the same
placement. Work and detail expansion choices are kept per agent, across a switch
and a reload ([what a tab keeps per Agent](../../frontend-state/scroll-memory.md#what-a-tab-keeps-per-agent)).
A send goes to the tail: see [sending and the bottom edge](send-anchor.md).

The centered down arrow takes the reader to the current tail ([sending and the
bottom edge](send-anchor.md)). Older paging
presents its top loading ring over the blank runway above the rows, and initial source qualification — including gating
the inline first-step `Working for Xs` row until the source is ready — follows
[the loading ring contract](loading-ring.md).

## Scroll ownership and one scrollport

One writer reapplies the [view anchor](sticky-scroll.md) after every commit
and layout change. An expanded `TurnBlock` header sticks below the conversation
bar while its body flows at natural height inside the timeline's single
scrollport. Its header can be toggled in place, including while it is sticky.
Scrolling into the runway above the loaded rows for older history is described in
[Timeline history paging](history-paging.md).

## Continuous segments

Compact boundaries add no separator, label, gap, or virtual height to the message stream, and original messages remain readable in order across each boundary. Prepend materialization, document-space anchor compensation and landing detection — including the no-double-count rule — are in [Timeline continuous segments](continuous-segments.md).

## Cross-compact paging

The reader's own input that shows the runway above the loaded rows requests the
next older page (wheel, touch, keys, a released scrollbar drag); a position the
writer set never does, and a page in flight is never requested twice. The page lands in the
runway with stable prepend compensation. The runway and request ownership are
described in [Timeline history paging](history-paging.md).

## Bounded mounted window

Long histories mount only the viewport plus one viewport of buffer on each side: [Timeline bounded window](bounded-window.md).


## Deep collapse & Unified TurnBlock

Secondary items group into unboxed inline `TurnBlock`s. The expanded header
shows the same status title as the collapsed block, with SDK-call chips beneath
it when recorded calls are available. Item details remain in the body. See
[Timeline deep collapse](deep-collapse.md) for grouping and expansion behavior.

## Answers to questions

The user's answers stand in the conversation as a message of theirs: see
[answers to questions](question-answers.md).

## Column geometry

The scroll surface is full-bleed — the scrollbar sits at the pane edge and the
gutters scroll — while the item column stays capped at 800px and centered inside it. The column clears the floating HeaderBar
with 52px (44px bar + 8px clearance, derived from `BAR_HEIGHT_PX`) so a bar-height change cannot slide the first row underneath it. The
composer dock reserves its resting band below the surface and grows upward as an
overlay (together with the pending strip) when drafts expand or messages queue, separated from the last message row at rest by the
log's fixed bottom padding (`timeline-log`, 24px) + `pt-0.5` (26px) and from the
bottom viewport edge by its own band's `pb-6`, sharing the same column cap with
one `undefined`-means-full-width convention on narrow viewports.


## Uploaded images

The timeline and the composer dock's Pending panel draw attachments with the
same component (`components/content/attachments.tsx`), one element per
attachment: a thumbnail for an image of inline size, a file card otherwise. A
pending row wraps its attachments as 40 px square thumbnails and short file
cards above one truncated body line.

Every message reads in one order: its quote, its attachments in the order they
were added (images and other files mixed), then its body. Attach captions are the exception and keep their per-image pairing,
each image under its own line. Thumbnails
use their natural aspect ratio within the pane and a 256 × 192 px cap; small
images keep their natural size. This avoids the empty vertical space a fixed
4:3 trigger reserved around wide images. The current upload references carry no
reliable dimensions before decode, so initial image layout can change. The
existing reading bookmark compensates parked readers on image load or failure;
following readers retain the resize-driven tail pin.

## Relationship to Other Nodes

- [Frontend Components](../frontend-components.md) — the catalog this node was split out of; the sidebar, composer, and inspector live there.
- [Card chrome](card-chrome.md) — the hover band in the gap under a block (timestamp and Copy) and its pointer gating.
- [System markers](markers.md) — system-marker dispatch.
- [The loading ring](loading-ring.md) — the one ring every loading state draws and the reduced-motion state.
- [The expanded live block](live-block.md) — why an expanded ongoing block holds the top edge instead of the tail.
