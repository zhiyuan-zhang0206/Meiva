# Timeline continuous segments

Compact boundaries add no separator, label, gap, or virtual height to the message stream, and turn grouping runs in one continuous pass across compact summaries and historical checkpoint ranks so adjacent secondary items always fold into a single `TurnBlock` while retaining per-member `(source, rank)` metadata (`data-turn-member-ranks`, `data-turn-member-sources`) for scroll anchors.
Original messages remain readable in order across each boundary. Older pages
load when the reader scrolls into the runway above the loaded rows
([history paging](history-paging.md)), as described below.

Prepend materialization forces `content-visibility: auto` rows above the reading
anchor to render until the anchor stops moving: a single pass under-counts rows
whose estimate gap is smaller than the accumulated growth, and measured
rows stay `visible` because restoring `auto` can revert them to the 80px
estimate (which shifts the view after compensation). The bounded DOM window releases measured rows as a long
conversation scrolls; abandoned landings restore their original visibility
styles. The anchor is the topmost visible real node (standing context is skipped
— older history inserts after it), and its document-space top
(`rect.top + scrollTop`) is invariant under user scrolls: the landing
compensates the anchor's actual displacement since the previous commit, so a
fetch landing after the reader scrolled, or windows landing back-to-back, cannot
double-count (a viewport-space scheme could drag the reading position by the
reader's own travel). Landing is signalled by the item id at the array
front (the first item that is not standing context): once a turn-collapse
boundary sits at the anchor, a prepend can extend that run's front while its
rendered node class stays the same, which DOM identity cannot separate. The
landed lookup tries the anchor's exact item row first and only falls back to its
enclosing collapsed turn — matching both in one selector would let the earlier
turn shadow the row. A zero or negative displacement means the content above was
replaced (compact reset, truncated snapshot), not a landing: the anchor is
abandoned instead of jumping the viewport. A load cycle that ends without a
landing releases the capture, or the pending anchor would block every later request. A landing's compensation write is marked and consumed by the next
scroll event, so it is never read as reader motion by paging or the header
release.

## Restore settling

A bookmark applied on re-entry lands with whatever heights the window has
measured so far; the rows around the anchor finish measuring afterwards, and
each correction moves everything below it. The view therefore keeps re-asserting
the anchor's saved viewport offset while the layout settles instead of trusting
the one-shot landing, and it records no bookmark until a layout change observes
the anchor at that offset -- a window that cannot show its anchor cannot save one
faithfully, so a switch away inside the settle keeps the previous bookmark.
Wheel, key, touch, scrollbar and send hand the position back to the reader and
end the guard; recording then resumes immediately.

## Relationship to Other Nodes

- [Timeline View](timeline-view.md) — the renderer whose segments and anchors this node owns.
